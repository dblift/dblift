"""The driver source companion must correspond to its wheel and checked sources."""

import hashlib
import json
import os
import subprocess
import tarfile
from pathlib import Path
from zipfile import ZipFile

import pytest


@pytest.fixture
def source_build(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import build_standalone_driver_sources as builder

    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    wheel = wheel_dir / "dblift-1.2.3-py3-none-any.whl"
    with ZipFile(wheel, "w") as package:
        prefix = "dblift-1.2.3.dist-info/"
        package.writestr(prefix + "METADATA", "Name: dblift\nVersion: 1.2.3\n")
        package.writestr(prefix + "licenses/LICENSE", "DBLift license")
    filename = "example.tar.gz"
    digest = hashlib.sha256(b"upstream input").hexdigest()
    inputs = {
        "wheels": {"driver==1 --hash=sha256:abc": [filename]},
        "files": {filename: {"url": "https://upstream.example/source", "sha256": digest}},
    }
    (tmp_path / "driver-sources.json").write_text(json.dumps(inputs), encoding="utf-8")
    (tmp_path / "SOURCES.md").write_text("Provenance", encoding="utf-8")
    (tmp_path / "relink-freetds-linux.sh").write_bytes(b"#!/bin/sh\necho relinking\n")
    (tmp_path / "relink-freetds-windows.py").write_bytes(b"# Windows rebuild recipe\n")
    monkeypatch.setattr(builder, "NOTICES", tmp_path)
    monkeypatch.setattr(builder, "TARGETS", ["linux-x86_64"])
    monkeypatch.setattr(
        builder,
        "native_notice_files",
        lambda target: {"audited-wheels.txt": b"driver==1 --hash=sha256:abc\n"},
    )
    monkeypatch.setattr(builder, "download", lambda url, path: path.write_bytes(b"upstream input"))
    return builder, wheel, tmp_path / "out"


def test_source_archive_binds_verified_bytes_to_driver_and_release_wheels(source_build):
    builder, wheel, output = source_build
    archive = builder.build(wheel.parent, output)
    assert archive.name == "dblift-1.2.3-driver-sources.tar.gz"
    assert archive.with_suffix(".gz.sha256").read_text().split() == [
        hashlib.sha256(archive.read_bytes()).hexdigest(),
        archive.name,
    ]
    with tarfile.open(archive) as tar:
        manifest = json.load(tar.extractfile("manifest.json"))
        assert manifest["wheel"] == wheel.name
        assert manifest["wheel_sha256"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
        (pin,) = manifest["targets"]["linux-x86_64"]
        (name,) = manifest["wheels"][pin]
        data = tar.extractfile(f"sources/{name}").read()
        assert data == b"upstream input"
        digest = hashlib.sha256(data).hexdigest()
        assert digest == manifest["files"][name]["sha256"]
        assert tar.extractfile("SHA256SUMS").read().decode() == f"{digest}  sources/{name}\n"
    assert builder.build(wheel.parent, output) == archive


def test_source_hash_mismatch_leaves_no_source_archive(source_build, monkeypatch):
    builder, wheel, output = source_build
    monkeypatch.setattr(builder, "download", lambda url, path: path.write_bytes(b"changed input"))
    with pytest.raises(ValueError, match="Driver source SHA-256 mismatch: example.tar.gz"):
        builder.build(wheel.parent, output)
    assert list(output.iterdir()) == []


def test_source_archive_rejects_wheel_drift_before_fetching(source_build, monkeypatch):
    builder, wheel, output = source_build
    monkeypatch.setattr(
        builder,
        "native_notice_files",
        lambda target: {"audited-wheels.txt": b"driver==2 --hash=sha256:def\n"},
    )
    with pytest.raises(ValueError, match="differs from audited wheel locks"):
        builder.build(wheel.parent, output)
    assert not output.exists()


@pytest.mark.skipif(os.name != "posix", reason="permission bits and umask require POSIX")
def test_source_archive_retries_across_umasks_without_widening_output_permissions(source_build):
    builder, wheel, output = source_build
    old = os.umask(0o077)
    try:
        archive = builder.build(wheel.parent, output)
        assert archive.stat().st_mode & 0o077 == 0
        assert archive.parent.stat().st_mode & 0o077 == 0
        os.umask(0o022)
        assert builder.build(wheel.parent, output) == archive
    finally:
        os.umask(old)


def test_source_archive_retry_rejects_stale_checksum_file(source_build):
    builder, wheel, output = source_build
    archive = builder.build(wheel.parent, output)
    stale = archive.parent / "stale.sha256"
    stale.write_text("stale", encoding="utf-8")
    with pytest.raises(ValueError, match="Different driver source archive"):
        builder.build(wheel.parent, output)
    assert stale.read_bytes() == b"stale"


def test_source_archive_carries_the_linux_freetds_relink_recipe(source_build):
    builder, wheel, output = source_build
    recipe = builder.NOTICES / "relink-freetds-linux.sh"
    with tarfile.open(builder.build(wheel.parent, output)) as archive:
        assert recipe.name in archive.getnames(), "source archive lacks the Linux relink recipe"
        assert archive.extractfile(recipe.name).read() == recipe.read_bytes()


@pytest.mark.skipif(os.name != "posix", reason="shell recipe and symlink require POSIX")
def test_relink_recipe_rejects_dangling_output_symlink(tmp_path):
    output = tmp_path / "replacement"
    output.symlink_to(tmp_path / "missing")
    script = (
        Path(__file__).resolve().parents[2]
        / "scripts/standalone-native-notices/relink-freetds-linux.sh"
    )
    result = subprocess.run(["sh", script, tmp_path, output], text=True, capture_output=True)
    assert result.returncode != 0
    assert "Output already exists" in result.stderr
    assert output.is_symlink() and not output.exists()


@pytest.mark.skipif(os.name != "posix", reason="shell recipe requires POSIX")
def test_relink_recipe_rejects_missing_output_parent_before_building(tmp_path):
    output = tmp_path / "missing" / "another" / "replacement"
    script = (
        Path(__file__).resolve().parents[2]
        / "scripts/standalone-native-notices/relink-freetds-linux.sh"
    )
    result = subprocess.run(["sh", script, tmp_path, output], text=True, capture_output=True)
    assert result.returncode != 0
    assert "Missing output directory parent" in result.stderr


def test_source_archive_carries_the_windows_freetds_relink_recipe(source_build):
    builder, wheel, output = source_build
    recipe = builder.NOTICES / "relink-freetds-windows.py"
    recipe.write_bytes(b"# Windows CPython 3.11 x64 relink recipe\n")
    with tarfile.open(builder.build(wheel.parent, output)) as archive:
        assert recipe.name in archive.getnames(), "source archive lacks the Windows relink recipe"
        assert archive.extractfile(recipe.name).read() == recipe.read_bytes()


def test_windows_relink_rejects_bad_source_before_building(tmp_path):
    import runpy

    code = runpy.run_path(
        str(
            Path(__file__).resolve().parents[2]
            / "scripts/standalone-native-notices/relink-freetds-windows.py"
        )
    )
    cached = tmp_path / "cache"
    cached.mkdir()
    (tmp_path / "freetds-1.5.19.tar.gz").write_bytes(b"corrupt download")
    with pytest.raises(ValueError, match="SHA-256 mismatch: freetds-1.5.19.tar.gz"):
        code["stage_sources"](tmp_path, cached)
