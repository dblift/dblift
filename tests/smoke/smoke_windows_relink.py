"""Exercise the frozen Windows CLI with an identifiable FreeTDS source change."""

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from build_standalone import native_notice_files, sha256  # noqa: E402
from build_standalone_driver_sources import NOTICES, download
from smoke_standalone import capture_cli, extract_archive, read_archive, unused_loopback_port

ORIGINAL = "Unable to connect: TDS server is unavailable or does not exist"
PATCHED = "DBLift FreeTDS relink probe: TDS server is unavailable"
TARGET = "windows-x86_64"


def write_probe_patch(sources, patch):
    with (
        tarfile.open(sources / "freetds-1.5.19.tar.gz") as tar,
        patch.open("w", encoding="utf-8", newline="\n") as output,
    ):
        for name in ("src/dblib/dblib.c", "src/tds/util.c"):
            original = tar.extractfile(f"freetds-1.5.19/{name}").read().decode("utf-8")
            if original.count(ORIGINAL) != 1:
                raise ValueError(f"Unexpected FreeTDS connection diagnostic in {name}")
            changed = original.replace(ORIGINAL, PATCHED)
            output.writelines(
                difflib.unified_diff(
                    original.splitlines(keepends=True),
                    changed.splitlines(keepends=True),
                    fromfile=f"a/{name}",
                    tofile=f"b/{name}",
                )
            )


def check_driver(cli, project, env, expected, unexpected):
    result = capture_cli(cli, project, env, "--log-level", "debug", "db", "check-connection")
    diagnostic = re.search(
        r"^pymssql\.exceptions\.OperationalError: \(20009,.*$", result.stderr, re.M
    )
    if (
        result.returncode <= 0
        or not diagnostic
        or f"{expected} (127.0.0.1)" not in diagnostic[0]
        or unexpected in result.stderr
    ):
        raise ValueError(f"The frozen CLI did not report the expected FreeTDS message: {expected}")
    print(f"Verified frozen SQL Server driver diagnostic: {expected}", flush=True)


def smoke(archive_dir):
    archive = read_archive(archive_dir, TARGET)
    manifest = json.loads((NOTICES / "driver-sources.json").read_text(encoding="utf-8"))
    pins = native_notice_files(TARGET)["audited-wheels.txt"].decode().splitlines()
    (driver,) = [pin for pin in pins if pin.startswith("pymssql==")]
    with tempfile.TemporaryDirectory(prefix="dblift-relink-") as folder:
        work = Path(folder).resolve()
        sources = work / "sources"
        sources.mkdir()
        for name in manifest["wheels"][driver]:
            entry = manifest["files"][name]
            path = sources / name
            download(entry["url"], path)
            if sha256(path) != entry["sha256"]:
                raise ValueError(f"Driver source SHA-256 mismatch: {name}")

        patch = work / "probe.patch"
        write_probe_patch(sources, patch)
        bundle = work / "archive"
        extract_archive(archive, bundle)
        cli = bundle / "dblift.exe"
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("DBLIFT_")
            and key.upper() not in {"PYTHONPATH", "PYTHONHOME", "TDSHOST", "TDSPORT"}
        }
        port = unused_loopback_port()
        env.update(
            DBLIFT_DB_URL=f"mssql+pymssql://standalone:standalone@127.0.0.1:{port}/standalone",
            DBLIFT_DB_CONNECTION_TIMEOUT="3",
            HOME=str(work),
            USERPROFILE=str(work),
        )
        check_driver(cli, work, env, ORIGINAL, PATCHED)
        replacement = work / "replacement"
        subprocess.run(
            [sys.executable, NOTICES / "relink-freetds-windows.py", sources, replacement, patch],
            check=True,
        )
        for name in ("_mssql", "_pymssql"):
            module = f"{name}.cp311-win_amd64.pyd"
            installed = bundle / "_internal" / "pymssql" / module
            if not installed.is_file():
                raise ValueError(f"Missing frozen driver module: {module}")
            shutil.copyfile(replacement / "pymssql" / module, installed)
        check_driver(cli, work, env, PATCHED, ORIGINAL)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-dir", type=Path, required=True)
    smoke(parser.parse_args().archive_dir)
