"""The Linux runtime source companion must account for every bundled Debian package."""

import hashlib
import json
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest


def test_checked_source_descriptors_cover_bundled_debian_packages(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    from build_standalone import DEBIAN_LIBRARIES

    manifest = scripts / "standalone-native-notices" / "debian-sources.json"
    assert manifest.is_file(), "bundled Debian runtimes lack checked source package descriptors"
    packages = json.loads(manifest.read_text(encoding="utf-8"))
    assert set(packages) == set(DEBIAN_LIBRARIES)
    sonames = {
        "libbz2-1.0": ["libbz2.so.1.0"],
        "libffi8": ["libffi.so.8"],
        "libgcc-s1": ["libgcc_s.so.1"],
        "liblzma5": ["liblzma.so.5"],
        "libsqlite3-0": ["libsqlite3.so.0"],
        "libssl3": ["libssl.so.3", "libcrypto.so.3"],
        "libuuid1": ["libuuid.so.1"],
        "zlib1g": ["libz.so.1"],
    }
    for binary, entry in packages.items():
        pins = entry["runtime_sha256"]
        assert set(pins) == {f"_internal/{name}" for name in sonames[binary]}
        assert all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in pins.values())
        assert re.fullmatch(r"[0-9a-f]{64}", entry["dsc_sha256"])
        assert entry["source"] and entry["source_version"] and entry["version"]


@pytest.fixture
def source_inputs(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    if not shutil.which("ar"):
        pytest.skip("reading a Debian package requires ar")
    import build_standalone_debian_sources as builder
    from build_standalone import make_archive, record_checksum

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "licenses/Debian").mkdir(parents=True)
    (tree / "licenses/Debian/packages.txt").write_text("libfoo1:amd64 1.0-2+b1\n")
    identity = {"version": "1.2.3rc1", "target": "linux-x86_64"}
    (tree / "build-identity.json").write_text(json.dumps(identity))
    (tree / "_internal").mkdir()
    library = tree / "_internal/libfoo.so.1"
    library.write_bytes(b"frozen runtime")
    runtime_hash = hashlib.sha256(library.read_bytes()).hexdigest()
    (tree / "licenses/native-library-sha256.txt").write_text(
        f"{runtime_hash}  _internal/libfoo.so.1\n"
    )
    archive = artifacts / "dblift-1.2.3rc1-linux-x86_64.tar.gz"
    make_archive(tree, archive)
    record_checksum(archive)
    data = tmp_path / "data.tar.xz"
    with tarfile.open(data, "w:xz") as package:
        package.add(tree, arcname="./usr/lib/dblift")
    deb = artifacts / "dblift_1.2.3~rc1-1_amd64.deb"
    subprocess.run(["ar", "rc", deb, data], check=True)
    record_checksum(deb)
    upstream = b"upstream tar"
    src_digest = hashlib.sha256(upstream).hexdigest()
    dsc_name = "foo_1.0-2.dsc"
    src_name = "foo_1.0.orig.tar.gz"
    dsc = (
        "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\n"
        "Format: 3.0 (quilt)\nSource: foo\nVersion: 1.0-2\n"
        f"Checksums-Sha256:\n {src_digest} {len(upstream)} {src_name}\n"
        "\n-----BEGIN PGP SIGNATURE-----\nexample\n-----END PGP SIGNATURE-----\n"
    ).encode()
    lock = {
        "libfoo1": {
            "source": "foo",
            "runtime_sha256": {"_internal/libfoo.so.1": runtime_hash},
            "source_version": "1.0-2",
            "version": "1.0-2+b1",
            "dsc_url": f"https://example.org/pool/{dsc_name}",
            "dsc_sha256": hashlib.sha256(dsc).hexdigest(),
        }
    }
    manifest = tmp_path / "debian-sources.json"
    manifest.write_text(json.dumps(lock))
    monkeypatch.setattr(builder, "MANIFEST", manifest)
    monkeypatch.setattr(builder, "DEBIAN_LIBRARIES", ("libfoo1",))
    files = {dsc_name: dsc, src_name: upstream}
    monkeypatch.setattr(
        builder, "download", lambda url, path: path.write_bytes(files[url.rsplit("/", 1)[-1]])
    )
    return builder, artifacts, tmp_path / "output", files, lock


def test_debian_source_kit_binds_checked_inputs_to_both_linux_artifacts(source_inputs):
    builder, artifacts, output, files, lock = source_inputs
    result = builder.build(artifacts, output)
    assert result.name == "dblift-1.2.3rc1-debian-sources.tar.gz"
    with tarfile.open(result) as tar:
        manifest = json.load(tar.extractfile("manifest.json"))
        assert manifest["packages"] == lock
        assert manifest["artifacts"] == {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in artifacts.iterdir()
            if not path.name.endswith(".sha256")
        }
        sums = tar.extractfile("SHA256SUMS").read().decode().splitlines()
        for name, content in files.items():
            path = f"sources/foo/{name}"
            assert tar.extractfile(path).read() == content
            assert f"{hashlib.sha256(content).hexdigest()}  {path}" in sums
    assert builder.build(artifacts, output) == result


@pytest.mark.parametrize(
    "change", ["descriptor", "component", "binary-version", "source-version", "sidecar"]
)
def test_debian_source_kit_rejects_changed_inputs_before_emitting_an_archive(source_inputs, change):
    builder, artifacts, output, files, lock = source_inputs
    if change == "descriptor":
        files["foo_1.0-2.dsc"] += b"changed"
    elif change == "component":
        files["foo_1.0.orig.tar.gz"] = b"corrupt tar!"
    elif change == "binary-version":
        lock["libfoo1"]["version"] = "1.0-2"
    elif change == "source-version":
        lock["libfoo1"]["source_version"] = "1.0-3"
    else:
        (artifacts / "dblift_1.2.3~rc1-1_amd64.deb.sha256").write_text("wrong digest")
    builder.MANIFEST.write_text(json.dumps(lock))
    with pytest.raises(ValueError):
        builder.build(artifacts, output)
    assert not list(output.glob("*"))


def test_debian_source_kit_rejects_a_different_runtime_inventory_in_deb(source_inputs, tmp_path):
    builder, artifacts, output, _, _ = source_inputs
    from build_standalone import record_checksum

    (tmp_path / "tree/licenses/Debian/packages.txt").write_text("libfoo1:amd64 1.0-3\n")
    data = tmp_path / "data.tar.xz"
    with tarfile.open(data, "w:xz") as package:
        package.add(tmp_path / "tree", arcname="./usr/lib/dblift")
    (deb,) = artifacts.glob("*.deb")
    subprocess.run(["ar", "r", deb, data], check=True)
    record_checksum(deb)
    with pytest.raises(ValueError, match="inventories differ"):
        builder.build(artifacts, output)
    assert not list(output.glob("*"))


@pytest.mark.parametrize(
    "field", [b"Checksums-Sha256:\n", b"Checksums-Sha256:\n " + b"f" * 64 + b" 0 ../escape\n"]
)
def test_debian_source_kit_requires_a_nonempty_safe_source_list(source_inputs, field):
    builder, artifacts, output, files, lock = source_inputs
    name = "foo_1.0-2.dsc"
    files[name] = re.sub(b"Checksums-Sha256:\n [^\n]+\n", field, files[name])
    lock["libfoo1"]["dsc_sha256"] = hashlib.sha256(files[name]).hexdigest()
    builder.MANIFEST.write_text(json.dumps(lock))
    with pytest.raises(ValueError):
        builder.build(artifacts, output)
    assert not list(output.glob("*"))


def test_debian_source_kit_rejects_runtime_from_another_binary_build(source_inputs):
    builder, artifacts, output, _, lock = source_inputs
    # Both archives carry the same self-consistent inventory and package versions.
    lock["libfoo1"]["runtime_sha256"]["_internal/libfoo.so.1"] = hashlib.sha256(
        b"runtime from the pinned Debian binary"
    ).hexdigest()
    builder.MANIFEST.write_text(json.dumps(lock))
    with pytest.raises(ValueError, match="runtime"):
        builder.build(artifacts, output)
    assert not list(output.glob("*"))


def test_debian_source_kit_checks_library_bytes_even_if_inventory_still_matches(
    source_inputs, tmp_path
):
    builder, artifacts, output, _, _ = source_inputs
    from build_standalone import make_archive, record_checksum

    library = tmp_path / "tree/_internal/libfoo.so.1"
    library.write_bytes(b"different library, unchanged inventory")
    (archive,) = artifacts.glob("*.tar.gz")
    make_archive(tmp_path / "tree", archive)
    record_checksum(archive)
    with pytest.raises(ValueError, match="runtime differs"):
        builder.build(artifacts, output)
    assert not list(output.glob("*"))
