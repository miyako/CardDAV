"""Content identity for same-source CLI builds, independent of checkout directory."""
import hashlib
import json
from pathlib import Path
import re
import subprocess

import verify_signed_windows_artifact


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def source_digest(root):
    root = Path(root).resolve()
    files = [root / "template.json", root / "package.json"]
    files += sorted(path for path in (root / "cli").rglob("*")
                    if path.is_file() and path.relative_to(root / "cli").parts[0] not in {"target", "build"})
    digest = hashlib.sha256()
    for path in files:
        if any(parent.is_symlink() for parent in [path, *path.parents]):
            raise ValueError("CLI source inputs must not traverse symlinks")
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def commit(root):
    result = subprocess.run(["git", "rev-parse", "--show-toplevel", "HEAD"], cwd=root, capture_output=True, text=True)
    if result.returncode:
        return None  # Disposable Use-this-template validation fixtures may have no .git.
    lines = result.stdout.splitlines()
    if len(lines) != 2 or Path(lines[0]).resolve() != Path(root).resolve():
        return None
    return lines[1]


def record(root, target, executable, tested, toolchain):
    status = {"schema": 1, "target": target, "source_sha256": source_digest(root),
              "commit": commit(root), "binary_sha256": sha256(executable),
              "execution": "passed" if tested else "not_run", "toolchain": toolchain}
    executable.with_name("build-manifest.json").write_text(json.dumps(status, indent=2) + "\n")
    return status


def record_signed(root, target, executable, evidence_path):
    """Rebind the build manifest to the centrally signed executable.

    The original build provenance (source digest, commit, toolchain, execution
    evidence) is preserved; the Authenticode transformation recorded by the
    central service is added explicitly so assembly and packaging can bind the
    signed bytes to their signing evidence without losing build identity.
    """
    manifest = executable.with_name("build-manifest.json")
    if not manifest.is_file() or manifest.is_symlink():
        raise ValueError("missing build-manifest.json; rebuild all targets from the current source")
    status = json.loads(manifest.read_text(encoding="utf-8"))
    if status.get("schema") != 1 or status.get("target") != target:
        raise ValueError("build manifest does not match the signed target: " + target)
    evidence = json.loads(Path(evidence_path).read_text(encoding="utf-8"))
    source = evidence.get("source") if isinstance(evidence, dict) else None
    files = evidence.get("files") if isinstance(evidence, dict) else None
    if (not isinstance(source, dict) or not isinstance(files, list) or len(files) != 1
            or not isinstance(files[0], dict) or files[0].get("path") != executable.name):
        raise ValueError("signing evidence does not match the staged executable")
    original = status.get("binary_sha256")
    signed = sha256(executable)
    if (source.get("service_workflow_ref") != verify_signed_windows_artifact.CENTRAL_WORKFLOW
            or source.get("policy_ref") != verify_signed_windows_artifact.CENTRAL_POLICY
            or not re.fullmatch(r"[0-9a-f]{40}", str(source.get("policy_sha", "")))
            or files[0].get("original_sha256") != original or files[0].get("signed_sha256") != signed
            or original == signed):
        raise ValueError("signing evidence does not bind the original and signed executables")
    evidence_path = Path(evidence_path)
    status["signing"] = {
        "schema": 1,
        "service_workflow_ref": source["service_workflow_ref"],
        "policy_ref": source["policy_ref"],
        "policy_sha": source["policy_sha"],
        "original_binary_sha256": original,
        "signature_evidence": evidence_path.name,
        "signature_evidence_sha256": sha256(evidence_path),
    }
    status["binary_sha256"] = signed
    manifest.write_text(json.dumps(status, indent=2) + "\n")
    return status


def _verify_signing(status, executable):
    signing = status.get("signing")
    evidence_name = executable.with_name(executable.name + ".signing-evidence.json")
    if not isinstance(signing, dict):
        if evidence_name.exists():
            raise ValueError("stale signing evidence without a signing manifest: " + str(evidence_name))
        return
    if signing.get("schema") != 1 or evidence_name.is_symlink() or not evidence_name.is_file():
        raise ValueError("signing manifest requires regular adjacent signature evidence")
    if (
        signing.get("service_workflow_ref") != verify_signed_windows_artifact.CENTRAL_WORKFLOW
        or signing.get("policy_ref") != verify_signed_windows_artifact.CENTRAL_POLICY
        or not re.fullmatch(r"[0-9a-f]{40}", str(signing.get("policy_sha", "")))
        or signing.get("signature_evidence") != evidence_name.name
        or not re.fullmatch(r"[0-9a-f]{64}", str(signing.get("signature_evidence_sha256", "")))
        or not re.fullmatch(r"[0-9a-f]{64}", str(signing.get("original_binary_sha256", "")))
        or signing.get("original_binary_sha256") == status.get("binary_sha256")
    ):
        raise ValueError("signing manifest does not bind the central service and original build")
    if sha256(evidence_name) != signing["signature_evidence_sha256"]:
        raise ValueError("signature evidence does not match the signing manifest digest")
    evidence = json.loads(evidence_name.read_text(encoding="utf-8"))
    files = evidence.get("files") if isinstance(evidence, dict) else None
    source = evidence.get("source") if isinstance(evidence, dict) else None
    signature = files[0].get("signature") if isinstance(files, list) and len(files) == 1 else None
    if (
        not isinstance(source, dict) or not isinstance(signature, dict)
        or source.get("service_workflow_ref") != signing["service_workflow_ref"]
        or source.get("policy_ref") != signing["policy_ref"]
        or source.get("policy_sha") != signing["policy_sha"]
        or files[0].get("path") != executable.name
        or files[0].get("original_sha256") != signing["original_binary_sha256"]
        or files[0].get("signed_sha256") != status.get("binary_sha256")
        or signature.get("valid") is not True or signature.get("timestamped") is not True
    ):
        raise ValueError("signature evidence does not match the signed build manifest")


def verify(root, target, executable):
    manifest = executable.with_name("build-manifest.json")
    if not manifest.is_file() or manifest.is_symlink():
        raise ValueError("missing build-manifest.json; rebuild all targets from the current source")
    status = json.loads(manifest.read_text())
    if (status.get("target") != target or status.get("source_sha256") != source_digest(root)
            or status.get("commit") != commit(root) or status.get("binary_sha256") != sha256(executable)):
        raise ValueError("stale or mixed-source CLI build manifest: " + target)
    _verify_signing(status, executable)
    return status
