#!/usr/bin/env python3
"""Verify and stage the centrally signed Windows executable for release.

Consumes the downloaded central signing artifact (evidence.json plus
original/ and signed/ executables), re-verifies every binding against the
current workflow run and pinned service revision, then replaces the unsigned
build artifact, records the signature evidence beside it and rebinds the
build manifest to the signed bytes. Assembly, packaging and host acceptance
then consume the staged signed executable like any other build output.
"""
import argparse
import json
import os
import shutil
import sys
from pathlib import Path

import verify_signed_windows_artifact as verifier
from build_provenance import record_signed, verify
from ci_config import ROOT, load_config


def stage(root, work):
    root = Path(root).resolve()
    work = Path(work)
    evidence = verifier.verify_release_artifact(work)
    config = load_config(root, initialized=True,
                         repository=os.environ.get("GITHUB_REPOSITORY"))
    cli = config["cli"]
    if evidence["files"][0]["path"] != cli + ".exe":
        raise ValueError("policy-approved executable does not match the configured CLI")
    target = "windows-x64"
    output = root / "build" / target
    executable = output / (cli + ".exe")
    if any(path.is_symlink() for path in [executable, *executable.parents]):
        raise ValueError("CLI build output must not traverse symlinks")
    if not executable.is_file():
        raise ValueError("unsigned Windows build artifact is missing")
    verify(root, target, executable)
    manifest = json.loads(
        (executable.with_name("build-manifest.json")).read_text(encoding="utf-8"))
    if manifest.get("binary_sha256") != evidence["files"][0]["original_sha256"]:
        raise ValueError("unsigned build manifest does not match the centrally signed original")
    shutil.copyfile(work / "signed" / (cli + ".exe"), executable)
    executable.chmod(0o755)
    evidence_path = executable.with_name(cli + ".exe.signing-evidence.json")
    shutil.copyfile(work / "evidence.json", evidence_path)
    record_signed(root, target, executable, evidence_path)
    verify(root, target, executable)
    return {
        "executable": executable.relative_to(root).as_posix(),
        "signed_sha256": evidence["files"][0]["signed_sha256"],
        "original_sha256": evidence["files"][0]["original_sha256"],
        "signature_evidence": evidence_path.relative_to(root).as_posix(),
        "publisher": evidence["files"][0]["signature"]["subject"],
        "policy_sha": evidence["source"]["policy_sha"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True,
                        help="downloaded central signed artifact directory")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    try:
        print(json.dumps(stage(args.root, args.work), indent=2))
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"staging failed: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
