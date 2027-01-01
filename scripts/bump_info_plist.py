#!/usr/bin/env python3
"""Read CFBundleShortVersionString from Info.plist, bump by mode, write back.

Usage:
    python scripts/bump_info_plist.py --mode patch|minor|major [--info Info.plist]

Writes GITHUB_OUTPUT: version=<new_version>
"""
import argparse
import os
from pathlib import Path
import plistlib
import re
import sys

SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
MODES = ("patch", "minor", "major")


def fail(msg):
    print(f"bump_info_plist: {msg}", file=sys.stderr)
    raise SystemExit(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=MODES, default="patch")
    parser.add_argument("--info", default="Info.plist")
    args = parser.parse_args()

    info_path = Path(args.info)
    if not info_path.is_file() or info_path.is_symlink():
        fail(f"missing Info.plist: {info_path}")

    with info_path.open("rb") as f:
        info = plistlib.load(f)

    current = info.get("CFBundleShortVersionString", "")
    m = SEMVER.fullmatch(current)
    if not m:
        fail(f"CFBundleShortVersionString must be x.y.z, got {current!r}")

    major, minor, patch = int(m[1]), int(m[2]), int(m[3])
    if args.mode == "major":
        version = f"{major + 1}.0.0"
    elif args.mode == "minor":
        version = f"{major}.{minor + 1}.0"
    else:
        version = f"{major}.{minor}.{patch + 1}"

    info["CFBundleShortVersionString"] = version
    info["CFBundleVersion"] = version
    with info_path.open("wb") as f:
        plistlib.dump(info, f, fmt=plistlib.FMT_XML, sort_keys=False)

    print(f"Bumped {current} -> {version}")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a") as f:
            f.write(f"version={version}\n")
            f.write(f"tag={version}\n")


if __name__ == "__main__":
    main()
