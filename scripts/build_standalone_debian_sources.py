"""Build the matching Debian source packages for a tested Linux CLI archive and .deb."""

import argparse
import hashlib
import json
import re
import subprocess
import tarfile
import tempfile
from email import message_from_string
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from build_standalone import DEBIAN_LIBRARIES, SCRIPT_DIR, debian_package_version, sha256
from standalone_sources import download, write_source_archive

MANIFEST = SCRIPT_DIR / "standalone-native-notices/debian-sources.json"
PACKAGES = "licenses/Debian/packages.txt"
IDENTITY = "build-identity.json"
NATIVE_INVENTORY = "licenses/native-library-sha256.txt"


def read_inventory(stream, runtime_hashes, prefix=""):
    inventory = {}
    required = {IDENTITY, PACKAGES, NATIVE_INVENTORY} | runtime_hashes.keys()
    with tarfile.open(fileobj=stream, mode="r|*") as tar:
        for member in tar:
            path = member.name.removeprefix("./")
            if not path.startswith(prefix) or (name := path[len(prefix) :]) not in required:
                continue
            if not member.isfile() or name in inventory:
                raise ValueError(f"Invalid or duplicate runtime inventory file: {path}")
            content = tar.extractfile(member)
            if name in runtime_hashes:
                digest = hashlib.file_digest(content, "sha256").hexdigest()
                if digest != runtime_hashes[name]:
                    raise ValueError(f"Bundled runtime differs from pinned Debian binary: {path}")
                inventory[name] = digest
            else:
                inventory[name] = content.read()
    if inventory.keys() != required:
        raise ValueError("Incomplete Linux runtime inventory")
    return inventory


def linux_inputs(artifact_dir, packages):
    runtime_hashes = {}
    for name, entry in packages.items():
        pins = entry.get("runtime_sha256", {})
        if not pins or runtime_hashes.keys() & pins.keys():
            raise ValueError(f"Missing or repeated Debian runtime pins for {name}")
        runtime_hashes.update(pins)
    (archive,) = artifact_dir.glob("dblift-*-linux-x86_64.tar.gz")
    with archive.open("rb") as stream:
        inventory = read_inventory(stream, runtime_hashes)
    identity = json.loads(inventory[IDENTITY])
    version = identity["version"]
    deb_version = debian_package_version(identity)
    if archive.name != f"dblift-{version}-linux-x86_64.tar.gz":
        raise ValueError("Linux archive name differs from its build identity")
    deb = artifact_dir / f"dblift_{deb_version}_amd64.deb"
    checksums = {}
    for path in [archive, deb]:
        digest = sha256(path)
        if path.with_name(path.name + ".sha256").read_text().split() != [digest, path.name]:
            raise ValueError(f"Standalone artifact SHA-256 mismatch: {path.name}")
        checksums[path.name] = digest

    listing = subprocess.check_output(["ar", "t", deb], text=True).splitlines()
    (data_member,) = [name for name in listing if name.startswith("data.tar")]
    with tempfile.TemporaryFile() as stream:
        subprocess.run(["ar", "p", deb, data_member], check=True, stdout=stream)
        stream.seek(0)
        if read_inventory(stream, runtime_hashes, "usr/lib/dblift/") != inventory:
            raise ValueError("Debian package and Linux archive runtime inventories differ")
    expected = sorted(f"{name}:amd64 {entry['version']}" for name, entry in packages.items())
    if (
        set(packages) != set(DEBIAN_LIBRARIES)
        or sorted(inventory[PACKAGES].decode().splitlines()) != expected
    ):
        raise ValueError("Debian runtime package versions differ from checked source descriptors")
    return version, checksums


def fetch_source(entry, sources):
    url = entry["dsc_url"]
    descriptor = Path(urlsplit(url).path).name
    directory = sources / entry["source"]
    directory.mkdir()
    path = directory / descriptor
    download(url, path)
    if sha256(path) != entry["dsc_sha256"]:
        raise ValueError(f"Debian source descriptor SHA-256 mismatch: {descriptor}")

    signed = path.read_text(encoding="utf-8").split("\n\n", 1)[1]
    fields = message_from_string(signed.partition("\n-----BEGIN PGP SIGNATURE-----")[0])
    if fields["Source"] != entry["source"] or fields["Version"] != entry["source_version"]:
        raise ValueError(f"Debian source identity differs from pin: {descriptor}")
    components = fields.get("Checksums-Sha256", "").strip().splitlines()
    if not components:
        raise ValueError(f"Debian source descriptor has no SHA-256 components: {descriptor}")
    for line in components:
        digest, size, name = line.split()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_~-]*", name) or (directory / name).exists():
            raise ValueError(f"Invalid or repeated Debian source filename: {name}")
        component = directory / name
        download(urljoin(url, name), component)
        if component.stat().st_size != int(size) or sha256(component) != digest:
            raise ValueError(f"Debian source component differs from descriptor: {name}")


def build(artifact_dir, output_dir):
    packages = json.loads(MANIFEST.read_text(encoding="utf-8"))
    version, artifacts = linux_inputs(artifact_dir, packages)
    basename = f"dblift-{version}-debian-sources"
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir) as temporary:
        bundle = Path(temporary) / "bundle"
        sources = bundle / "sources"
        sources.mkdir(parents=True)
        for entry in packages.values():
            fetch_source(entry, sources)
        manifest = {"artifacts": artifacts, "packages": packages}
        (bundle / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        checksums = "".join(
            f"{sha256(path)}  {path.relative_to(bundle).as_posix()}\n"
            for path in sorted(sources.glob("*/*"))
        )
        (bundle / "SHA256SUMS").write_text(checksums, encoding="utf-8")
        return write_source_archive(bundle, output_dir, basename, "Debian")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    print(build(args.artifact_dir, args.output_dir))
