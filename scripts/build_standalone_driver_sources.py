"""Build the source companion for the audited standalone driver wheels."""

import argparse
import errno
import filecmp
import json
import subprocess
import tempfile
from pathlib import Path

from build_standalone import (
    SCRIPT_DIR,
    TARGETS,
    make_archive,
    native_notice_files,
    read_release_wheel,
    record_checksum,
    sha256,
)

NOTICES = SCRIPT_DIR / "standalone-native-notices"


def download(url, destination):
    subprocess.run(
        [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--location",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--retry",
            "3",
            "--max-time",
            "180",
            "--output",
            destination,
            url,
        ],
        check=True,
    )


def build(wheel_dir, output_dir):
    wheel, version, _ = read_release_wheel(wheel_dir)
    manifest = json.loads((NOTICES / "driver-sources.json").read_text(encoding="utf-8"))
    targets = {
        target: native_notice_files(target)["audited-wheels.txt"].decode().splitlines()
        for target in TARGETS
    }
    if set(manifest["wheels"]) != {pin for pins in targets.values() for pin in pins}:
        raise ValueError("Driver source manifest differs from audited wheel locks")
    if not all(manifest["wheels"].values()) or set(manifest["files"]) != {
        name for names in manifest["wheels"].values() for name in names
    }:
        raise ValueError("Driver source manifest has missing or unused files")

    basename = f"dblift-{version}-driver-sources"
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir) as temporary:
        workspace = Path(temporary)
        bundle = workspace / "bundle"
        sources = bundle / "sources"
        sources.mkdir(parents=True)
        checksums = []
        for name, entry in sorted(manifest["files"].items()):
            if not name or Path(name).name != name or name in {".", ".."}:
                raise ValueError(f"Invalid source filename: {name}")
            path = sources / name
            download(entry["url"], path)
            digest = sha256(path)
            if digest != entry["sha256"]:
                raise ValueError(f"Driver source SHA-256 mismatch: {name}")
            checksums.append(f"{digest}  sources/{name}\n")

        manifest.update(wheel=wheel.name, wheel_sha256=sha256(wheel), targets=targets)
        (bundle / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        for name in ("SOURCES.md", "relink-freetds-linux.sh", "relink-freetds-windows.py"):
            (bundle / name).write_bytes((NOTICES / name).read_bytes())
        (bundle / "SHA256SUMS").write_text("".join(checksums), encoding="utf-8")

        # Publish the archive and checksum as one directory after verification.
        staged = workspace / basename
        staged.mkdir()
        archive = staged / f"{basename}.tar.gz"
        # The source tar carries ordinary data files, independent of the build umask.
        for member in bundle.rglob("*"):
            member.chmod(0o755 if member.is_dir() else 0o644)
        make_archive(bundle, archive)
        record_checksum(archive)
        destination = output_dir / basename
        try:
            staged.rename(destination)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            existing = list(destination.iterdir())
            if {path.name for path in existing} != {path.name for path in staged.iterdir()} or any(
                path.is_symlink()
                or not path.is_file()
                or not filecmp.cmp(staged / path.name, path, shallow=False)
                for path in existing
            ):
                raise ValueError(
                    f"Different driver source archive already exists: {destination}"
                ) from exc
    return destination / archive.name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    print(build(args.wheel_dir, args.output_dir))
