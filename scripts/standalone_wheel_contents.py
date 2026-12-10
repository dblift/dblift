"""Identify the files in a wheel independently of ZIP timestamps and compression."""

import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile


def contents_digest(path: Path) -> str:
    members = {}
    with ZipFile(path) as wheel:
        for entry in wheel.infolist():
            if entry.filename in members:
                raise ValueError(f"Duplicate wheel member: {entry.filename}")
            with wheel.open(entry) as member:
                members[entry.filename] = hashlib.file_digest(member, "sha256").hexdigest()
    manifest = json.dumps(members, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(manifest).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("--expect", help="Fail unless the wheel contents match this digest")
    args = parser.parse_args()
    digest = contents_digest(args.wheel)
    if args.expect is not None and digest != args.expect:
        parser.error(f"Wheel contents differ: expected {args.expect}, found {digest}")
    print(digest)
