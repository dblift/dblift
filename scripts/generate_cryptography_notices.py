"""Generate the Rust dependency notices from a pinned standalone cryptography wheel."""

import argparse
import json
import tarfile
import tempfile
from pathlib import Path
from zipfile import ZipFile

from build_standalone import SCRIPT_DIR, TARGETS, sha256
from standalone_sources import download

NOTICES = SCRIPT_DIR / "standalone-native-notices"
NOTICE_PREFIXES = ("LICENSE", "COPYING", "NOTICE", "COPYRIGHT", "ACKNOWLEDGEMENT", "ACKNOWLEDGMENT")


def pinned_components(wheel):
    manifest = json.loads((NOTICES / "manifest.json").read_text(encoding="utf-8"))
    pins = {pin for target in TARGETS for pin in manifest[target]["wheels"]}
    name, version, *_ = wheel.name.split("-")
    if name != "cryptography" or f"{name}=={version} --hash=sha256:{sha256(wheel)}" not in pins:
        raise ValueError(f"Expected an audited cryptography wheel: {wheel.name}")
    with ZipFile(wheel) as archive:
        sbom = json.loads(
            archive.read(f"cryptography-{version}.dist-info/sboms/cryptography-rust.cyclonedx.json")
        )
    return [
        component
        for component in sbom["components"]
        if component["scope"] == "required" and not component["bom-ref"].startswith("path+")
    ]


def generate(wheel):
    components = pinned_components(wheel)
    if not components:
        raise ValueError("No required external Rust crates in the cryptography wheel SBOM")
    inventory = []
    texts = {}
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "source.crate"
        for component in sorted(components, key=lambda c: (c["name"], c["version"])):
            name, version = component["name"], component["version"]
            if not component["bom-ref"].startswith(
                "registry+https://github.com/rust-lang/crates.io-index#"
            ):
                raise ValueError(f"Unknown source for required Rust dependency: {name}")
            crate = f"{name}-{version}"
            (digest,) = [h["content"] for h in component["hashes"] if h["alg"] == "SHA-256"]
            download(f"https://static.crates.io/crates/{name}/{crate}.crate", source)
            if sha256(source) != digest:
                raise ValueError(f"Crate SHA-256 mismatch: {crate}")
            inventory.append(f"{digest}  {crate}.crate")
            with tarfile.open(source, "r:gz") as archive:
                members = [
                    member
                    for member in archive
                    if member.isfile()
                    and Path(member.name).name.upper().startswith(NOTICE_PREFIXES)
                ]
                if not members:
                    raise ValueError(f"No notice files in {crate}")
                for member in sorted(members, key=lambda m: m.name):
                    data = archive.extractfile(member).read()
                    texts.setdefault(data, []).append(member.name)

    # Identical upstream license texts may be shared by many crates.
    parts = ["cryptography Rust dependencies\n\n" + "\n".join(inventory) + "\n"]
    for data, paths in texts.items():
        parts.extend(["\n" + "\n".join(paths) + "\n\n", data.decode("utf-8")])
    return "".join(parts).encode("utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.write_bytes(generate(args.wheel))
