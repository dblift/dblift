"""Compare installed wheel payloads independently of ZIP ordering and timestamps."""

import subprocess
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/standalone_wheel_contents.py"


def make_wheel(path, members, year=2025):
    with ZipFile(path, "w") as wheel:
        for name, data in members:
            entry = ZipInfo(name, (year, 1, 1, 0, 0, 0))
            if year == 2026:
                entry.compress_type = ZIP_DEFLATED
            wheel.writestr(entry, data)
    return path


def test_repackaged_identical_wheel_matches(tmp_path):
    members = [("dblift/__init__.py", b"code"), ("dblift.dist-info/RECORD", b"metadata")]
    built = make_wheel(tmp_path / "built.whl", members)
    published = make_wheel(tmp_path / "published.whl", reversed(members), 2026)
    assert built.read_bytes() != published.read_bytes()
    assert SCRIPT.is_file(), "installer release only records container hashes"
    digest = subprocess.check_output([sys.executable, SCRIPT, built], text=True).strip()
    subprocess.run([sys.executable, SCRIPT, published, "--expect", digest], check=True)


@pytest.mark.parametrize("change", ["alter", "add", "remove", "duplicate"])
def test_published_wheel_drift_is_rejected(tmp_path, change):
    members = [("a", b"x"), ("b", b"y")]
    built = make_wheel(tmp_path / "built.whl", members)
    digest = subprocess.check_output([sys.executable, SCRIPT, built], text=True).strip()
    if change == "alter":
        members[0] = ("a", b"z")
    elif change == "add":
        members.append(("c", b"z"))
    elif change == "remove":
        members.pop()
    else:
        members.append(("a", b"x"))
    published = tmp_path / "published.whl"
    if change == "duplicate":
        with pytest.warns(UserWarning, match="Duplicate name"):
            make_wheel(published, members)
    else:
        make_wheel(published, members)
    result = subprocess.run(
        [sys.executable, SCRIPT, published, "--expect", digest], capture_output=True, text=True
    )
    assert result.returncode != 0 and "wheel" in result.stderr.lower()
