"""Fetch and package verified source files for the standalone CLI."""

import errno
import filecmp
import subprocess

from build_standalone import make_archive, record_checksum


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


def write_source_archive(bundle, output_dir, basename, label):
    workspace = bundle.parent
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
                f"Different {label} source archive already exists: {destination}"
            ) from exc
    return destination / archive.name
