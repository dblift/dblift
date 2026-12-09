"""Exercise notice regeneration without network access."""

import hashlib
import io
import json
import tarfile
from pathlib import Path
from zipfile import ZipFile

import pytest


@pytest.fixture
def notice_inputs(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import generate_cryptography_notices as generator

    crate = tmp_path / "example-2.crate"
    with tarfile.open(crate, "w:gz") as tar:
        for name in [
            "example-2/LICENSE-UNICODE",
            "example-2/subdir/NOTICE",
            "example-2/ACKNOWLEDGEMENTS",
        ]:
            content = b"Upstream notice text\n"
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            tar.addfile(entry, io.BytesIO(content))
    digest = hashlib.sha256(crate.read_bytes()).hexdigest()
    required = {
        "name": "example",
        "version": "2",
        "scope": "required",
        "bom-ref": "registry+https://github.com/rust-lang/crates.io-index#example@2",
        "hashes": [{"alg": "SHA-256", "content": digest}],
    }
    components = [
        {**required, "name": "cryptography-crypto", "bom-ref": "path+file:///cryptography-crypto"},
        {**required, "name": "build-helper", "scope": "excluded"},
        required,
    ]
    wheel = tmp_path / "cryptography-1-cp311-abi3-win_amd64.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr(
            "cryptography-1.dist-info/sboms/cryptography-rust.cyclonedx.json",
            json.dumps({"components": components}),
        )
    pin = f"cryptography==1 --hash=sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}"
    (tmp_path / "manifest.json").write_text(json.dumps({"test": {"wheels": [pin]}}))
    monkeypatch.setattr(generator, "NOTICES", tmp_path)
    monkeypatch.setattr(generator, "TARGETS", ["test"])

    def download(url, destination):
        assert url == "https://static.crates.io/crates/example/example-2.crate"
        destination.write_bytes(crate.read_bytes())

    monkeypatch.setattr(generator, "download", download)
    return generator, wheel, crate


def test_notices_bind_each_required_upstream_file_to_its_text(notice_inputs):
    generator, wheel, _ = notice_inputs
    content = generator.generate(wheel)
    assert b"example-2/LICENSE-UNICODE" in content and b"example-2/subdir/NOTICE" in content
    assert b"example-2/ACKNOWLEDGEMENTS" in content
    assert content.count(b"Upstream notice text\n") == 1
    assert b"build-helper" not in content and b"cryptography-crypto" not in content


@pytest.mark.parametrize("changed", ["wheel", "crate"])
def test_generator_rejects_input_drift(notice_inputs, changed):
    generator, wheel, crate = notice_inputs
    (wheel if changed == "wheel" else crate).write_bytes(b"changed")
    with pytest.raises(ValueError, match="audited cryptography wheel|Crate SHA-256 mismatch"):
        generator.generate(wheel)
