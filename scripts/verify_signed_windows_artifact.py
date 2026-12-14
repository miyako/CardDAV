#!/usr/bin/env python3
"""Verify the exact central Windows signing artifact before packaging or release.

The reusable service miyako/4d-windows-signing signs the approved unsigned
carddav.exe through Azure Trusted Signing and uploads an artifact containing
evidence.json, original/carddav.exe and signed/carddav.exe. This module binds
that artifact to the current workflow run, the pinned service revision, the
central policy revision and the exact PE bytes before anything is staged.
"""

import hashlib
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

REPOSITORY = "miyako/CardDAV"
REPOSITORY_ID = "1447637442"
OWNER_ID = "1725068"
CALLER_WORKFLOW = "miyako/CardDAV/.github/workflows/publish.yml@refs/heads/main"
CENTRAL_WORKFLOW = (
    "miyako/4d-windows-signing/.github/workflows/sign-windows.yml"
    "@64b109de5473650452815bffe045dc2006abfaf4"
)
CENTRAL_POLICY = "miyako/4d-windows-signing@refs/heads/main"
PUBLISHER_SUBJECT = (
    "CN=株式会社フォーディー・ジャパン, O=株式会社フォーディー・ジャパン, "
    "L=渋谷区, S=Tokyo-to, C=JP"
)
PROFILE_EKU = "1.3.6.1.4.1.311.97.463203905.194164305.189419576.777365369"
SIGNER_ROOT_SHA256 = "5367f20c7ade0e2bca790915056d086b720c33c1fa2a2661acf787e3292e1270"
TIMESTAMP_ROOT_SHA256 = SIGNER_ROOT_SHA256


def _fail(message):
    raise ValueError(message)


def _normalize_digest(value):
    match = re.fullmatch(r"(?:sha256:)?([0-9a-fA-F]{64})", str(value or ""))
    if match is None:
        _fail("SHA-256 digest is missing or malformed")
    return match.group(1).lower()


def _get_json(api_url, token, endpoint):
    request = urllib.request.Request(
        api_url.rstrip("/") + endpoint,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def _verify_run(run, expected):
    if not isinstance(run, dict) or not isinstance(run.get("repository"), dict):
        _fail("GitHub run metadata is malformed")
    if (
        str(run.get("id")) != expected["run_id"]
        or run.get("run_attempt") != int(expected["run_attempt"])
        or run.get("event") != "workflow_dispatch"
        or run.get("path") != ".github/workflows/publish.yml"
        or run.get("head_branch") != "main"
        or run.get("head_sha") != expected["head_sha"]
        or str((run.get("repository") or {}).get("id")) != REPOSITORY_ID
    ):
        _fail("Current run is not the expected manual main Publish run")


def _verify_artifact_metadata(artifact, expected):
    if not isinstance(artifact, dict) or not isinstance(
        artifact.get("workflow_run"), dict
    ):
        _fail("Signed artifact metadata is malformed")
    workflow_run = artifact.get("workflow_run") or {}
    if (
        str(artifact.get("id")) != expected["artifact_id"]
        or artifact.get("expired")
        or artifact.get("name")
        != f"windows-signed-{expected['run_id']}-{expected['run_attempt']}"
        or _normalize_digest(artifact.get("digest"))
        != _normalize_digest(expected["artifact_digest"])
        or str(workflow_run.get("id")) != expected["run_id"]
        or workflow_run.get("head_sha") != expected["head_sha"]
        or str(workflow_run.get("repository_id")) != REPOSITORY_ID
    ):
        _fail("Signed artifact metadata does not match this run and reusable-workflow output")


def _is_pe(data):
    if len(data) < 64 or data[:2] != b"MZ":
        return False
    offset = int.from_bytes(data[0x3C:0x40], "little")
    if offset + 26 > len(data) or data[offset:offset + 4] != b"PE\0\0":
        return False
    machine = int.from_bytes(data[offset + 4:offset + 6], "little")
    optional_magic = int.from_bytes(data[offset + 24:offset + 26], "little")
    return machine == 0x8664 and optional_magic == 0x20B


def _verify_artifact_files(root, expected):
    root = Path(root)
    if not root.is_dir():
        _fail("Signed artifact download directory is missing")
    if any(path.is_symlink() for path in root.rglob("*")):
        _fail("Signed artifact contains a symbolic link")
    actual = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    if actual != {
        "evidence.json",
        "original/carddav.exe",
        "signed/carddav.exe",
    }:
        _fail(f"Signed artifact has an unexpected file layout: {sorted(actual)}")

    evidence = json.loads((root / "evidence.json").read_text(encoding="utf-8"))
    if not isinstance(evidence, dict) or not isinstance(evidence.get("source"), dict):
        _fail("Central evidence source metadata is malformed")
    source = evidence["source"]
    if (
        evidence.get("schema_version") != 1
        or source.get("repository") != REPOSITORY
        or str(source.get("repository_id")) != REPOSITORY_ID
        or str(source.get("owner_id")) != OWNER_ID
        or source.get("workflow_ref") != CALLER_WORKFLOW
        or source.get("service_workflow_ref") != CENTRAL_WORKFLOW
        or source.get("ref") != "refs/heads/main"
        or source.get("event") != "workflow_dispatch"
        or source.get("commit") != expected["head_sha"]
        or str(source.get("run_id")) != expected["run_id"]
        or str(source.get("run_attempt")) != expected["run_attempt"]
        or str(source.get("artifact_id")) != expected["unsigned_artifact_id"]
        or _normalize_digest(source.get("artifact_sha256"))
        != _normalize_digest(expected["unsigned_artifact_digest"])
        or source.get("policy_ref") != CENTRAL_POLICY
        or not re.fullmatch(r"[0-9a-f]{40}", str(source.get("policy_sha", "")))
    ):
        _fail("Central evidence does not bind the expected caller, run, policy or unsigned artifact")

    files = evidence.get("files")
    if not isinstance(files, list) or len(files) != 1:
        _fail("Central evidence does not contain exactly one approved PE file")
    item = files[0]
    if not isinstance(item, dict) or not isinstance(item.get("signature"), dict):
        _fail("Central PE signature evidence is malformed")
    if item.get("path") != "carddav.exe":
        _fail("Central evidence names an unexpected executable")

    original = (root / "original/carddav.exe").read_bytes()
    signed = (root / "signed/carddav.exe").read_bytes()
    original_hash = hashlib.sha256(original).hexdigest()
    signed_hash = hashlib.sha256(signed).hexdigest()
    signature = item["signature"]
    if (
        not _is_pe(original)
        or not _is_pe(signed)
        or _normalize_digest(item.get("original_sha256")) != original_hash
        or _normalize_digest(item.get("signed_sha256")) != signed_hash
        or original_hash == signed_hash
        or signature.get("valid") is not True
        or signature.get("timestamped") is not True
        or signature.get("subject") != PUBLISHER_SUBJECT
        or signature.get("profile_eku") != PROFILE_EKU
        or str(signature.get("signer_root_sha256", "")).lower() != SIGNER_ROOT_SHA256
        or str(signature.get("timestamp_root_sha256", "")).lower() != TIMESTAMP_ROOT_SHA256
    ):
        _fail("Signed executable bytes or central Authenticode evidence failed verification")
    return evidence


def verify_release_artifact(work):
    """Verify the downloaded artifact against this run and return the evidence."""
    expected = {
        "run_id": os.environ["GITHUB_RUN_ID"],
        "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "head_sha": os.environ["GITHUB_SHA"],
        "artifact_id": os.environ["SIGNED_ARTIFACT_ID"],
        "artifact_digest": os.environ["SIGNED_ARTIFACT_DIGEST"],
        "unsigned_artifact_id": os.environ["UNSIGNED_ARTIFACT_ID"],
        "unsigned_artifact_digest": os.environ["UNSIGNED_ARTIFACT_DIGEST"],
    }
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY:
        _fail("Workflow is running in an unexpected repository")
    if os.environ.get("GITHUB_WORKFLOW_REF") != CALLER_WORKFLOW:
        _fail("Workflow is not running from the allowlisted main workflow")
    token = os.environ["GH_TOKEN"]
    api_url = os.environ["GITHUB_API_URL"]
    run = _get_json(
        api_url,
        token,
        f"/repos/{REPOSITORY}/actions/runs/{expected['run_id']}",
    )
    _verify_run(run, expected)
    artifact = _get_json(
        api_url,
        token,
        f"/repos/{REPOSITORY}/actions/artifacts/{expected['artifact_id']}",
    )
    _verify_artifact_metadata(artifact, expected)
    return _verify_artifact_files(work, expected)


def main():
    try:
        evidence = verify_release_artifact(sys.argv[1])
        item = evidence["files"][0]
        print(
            "Verified signed Windows executable:",
            f"sha256={item['signed_sha256']}",
            f"publisher={item['signature']['subject']}",
            f"policy={evidence['source']['policy_sha']}",
        )
    except (KeyError, OSError, ValueError, json.JSONDecodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
