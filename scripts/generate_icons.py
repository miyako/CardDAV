#!/usr/bin/env python3
"""Embed assets/logo.png as base64 into assets/logo.svg and copy both images
into the component's Resources."""
import argparse
import base64
import json
from pathlib import Path
import struct
import sys
import zlib

ROOT = Path(__file__).resolve().parents[1]
COLORTYPES = {0, 2, 3, 4, 6}


def validate_png(png):
    """Require a well-formed PNG: IHDR first, IDAT present, IEND last, valid CRCs."""
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("logo.png is not a PNG")
    position = 8
    kinds = []
    while position < len(png):
        if position + 12 > len(png):
            raise ValueError("logo.png is truncated")
        length = struct.unpack(">I", png[position:position + 4])[0]
        kind = png[position + 4:position + 8]
        payload = png[position + 8:position + 8 + length]
        if len(payload) != length or position + 12 + length > len(png):
            raise ValueError("logo.png is truncated")
        checksum = struct.unpack(">I", png[position + 8 + length:position + 12 + length])[0]
        if checksum != zlib.crc32(kind + payload) & 0xffffffff:
            raise ValueError("logo.png has a corrupt " + kind.decode("latin-1") + " chunk")
        if not kinds and kind == b"IHDR":
            width, height, depth, colortype, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", payload)
            if (width, height, depth, colortype, compression, filtering, interlace) != (512, 512, 8, 6, 0, 0, 0):
                raise ValueError("logo.png must be a non-interlaced 512x512 8-bit RGBA PNG")
        kinds.append(kind)
        position += length + 12
    if not kinds or kinds[0] != b"IHDR" or kinds[-1] != b"IEND" or b"IDAT" not in kinds:
        raise ValueError("logo.png must start with IHDR, contain IDAT and end with IEND")


def generate(root, check=False):
    root = Path(root)
    config = json.loads((root / "template.json").read_text())
    directory = root / "component" / config["repository"] / "Resources"
    png = (root / "assets" / "logo.png").read_bytes()
    validate_png(png)
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="64" height="64" viewport-fill-opacity="0">\n'
           '  <image x="0" y="0" width="64" height="64" xlink:href="data:image/png;base64,'
           + base64.b64encode(png).decode("ascii") + '"/>\n</svg>\n').encode("ascii")
    outputs = ((root / "assets" / "logo.svg", svg),
               (directory / "logo.png", png),
               (directory / "logo.svg", svg))
    for path, content in outputs:
        if path.is_symlink():
            raise ValueError("icon destination must not be a symlink: " + str(path))
        if check:
            if not path.is_file() or path.read_bytes() != content:
                raise ValueError("icon is missing or stale: " + str(path))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        generate(args.root, args.check)
    except (ValueError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
