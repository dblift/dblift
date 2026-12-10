"""Stage tested standalone files and attach their exact bytes to a tagged GitHub release."""

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from build_standalone import TARGETS, debian_package_version, sha256
from create_release import VERSION_PATTERN


def payloads(tag):
    if not re.fullmatch(rf"v{VERSION_PATTERN}", tag):
        raise ValueError(f"Expected a DBLift release tag, got {tag!r}")
    version = tag[1:]
    deb_version = debian_package_version({"version": version, "target": "linux-x86_64"})
    prefix = f"dblift-{version}-"
    companions = [prefix + suffix for suffix in ("driver-sources", "debian-sources")]
    return {
        "linux-x86_64": [
            *(Path(stem) / (stem + ".tar.gz") for stem in companions),
            Path(prefix + "linux-x86_64" + TARGETS["linux-x86_64"][2]),
            Path(f"dblift_{deb_version}_amd64.deb"),
        ],
        "windows-x86_64": [Path(prefix + "windows-x86_64" + TARGETS["windows-x86_64"][2])],
    }


def public_name(path):
    # GitHub rewrites ~ in asset names. The package's internal Debian version is unchanged.
    return path.name.replace("~", "")


def check_files(directory, names):
    expected = {file for name in names for file in (name, name + ".sha256")}
    if {path.name for path in directory.iterdir()} != expected:
        raise ValueError(
            f"Expected exactly the qualified release assets and checksums in {directory}"
        )
    digests = {}
    for name in names:
        payload = directory / name
        sidecar = directory / (name + ".sha256")
        for path in (payload, sidecar):
            if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
                raise ValueError(f"Expected a nonempty regular release file: {path}")
        digest = sha256(payload)
        if sidecar.read_text(encoding="ascii") != f"{digest}  {name}\n":
            raise ValueError(f"Release asset checksum mismatch: {name}")
        digests[name] = "sha256:" + digest
        digests[sidecar.name] = "sha256:" + sha256(sidecar)
    return digests


def stage(tag, target, source, output):
    paths = payloads(tag)[target]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        staged = Path(temp) / "staged"
        staged.mkdir()
        for relative in paths:
            for name in (relative, relative.with_name(relative.name + ".sha256")):
                path = source / name
                if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
                    raise ValueError(f"Missing or nonregular tested file: {path}")
                shutil.copyfile(path, staged / name.name)
        names = [p.name for p in paths]
        digests = check_files(staged, names)
        for path in paths:
            name = public_name(path)
            if path.name != name:
                (staged / path.name).rename(staged / name)
                (staged / (path.name + ".sha256")).unlink()
                digest = digests[path.name]
                sidecar = staged / (name + ".sha256")
                sidecar.write_bytes(f"{digest.removeprefix('sha256:')}  {name}\n".encode("ascii"))
        if output.exists():
            names = [public_name(p) for p in paths]
            if output.is_symlink() or check_files(output, names) != check_files(staged, names):
                raise ValueError(f"Different release files are already staged in {output}")
        else:
            staged.rename(output)


def api(endpoint, *args):
    return json.loads(subprocess.check_output(["gh", "api", endpoint, *args], text=True))


def release_at_commit(repo, tag, sha):
    release = api(f"repos/{repo}/releases/tags/{tag}")
    if release["tag_name"] != tag or release["draft"]:
        raise ValueError(f"Expected a published GitHub release for {tag}")
    # GitHub's commit endpoint dereferences both lightweight and annotated tag refs.
    if api(f"repos/{repo}/commits/refs/tags/{tag}", "--jq", "{sha}")["sha"] != sha:
        raise ValueError(f"Tag {tag} does not point at the tested commit {sha}")
    return release


def missing_assets(endpoint, digests):
    pages = api(endpoint + "?per_page=100", "--paginate", "--slurp")
    remaining = set(digests)
    for page in pages:
        for asset in page:
            name = asset["name"]
            if name in digests:
                if asset["state"] != "uploaded" or asset.get("digest") != digests[name]:
                    raise ValueError(f"Existing release asset differs from tested bytes: {name}")
                remaining.remove(name)
    return remaining


def publish(tag, sha, directory, digests, sources):
    repo = os.environ.get("GH_REPO", "")
    if not re.fullmatch(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+", repo) or not re.fullmatch(
        r"[0-9a-f]{40}", sha
    ):
        raise ValueError("Expected GH_REPO=owner/name and a full Git commit SHA")
    release = release_at_commit(repo, tag, sha)
    endpoint = f"repos/{repo}/releases/{release['id']}/assets"
    missing = missing_assets(endpoint, digests)
    if missing and release["immutable"]:
        raise ValueError(f"Release {tag} is immutable and lacks tested assets")
    # An interruption can leave a partial set. Make its checksums and sources available first.
    for name in sorted(missing, key=lambda n: (not n.endswith(".sha256") and n not in sources, n)):
        # Use the release ID rather than performing a new tag-name lookup for each upload.
        asset = api(
            f"https://uploads.github.com/{endpoint}?name={name}",
            "--method",
            "POST",
            "--header",
            "Content-Type: application/octet-stream",
            "--input",
            str(directory / name),
        )
        if (
            asset["name"] != name
            or asset.get("digest") != digests[name]
            or asset["state"] != "uploaded"
        ):
            raise ValueError(f"GitHub did not confirm the tested bytes for {name}")
    if release_at_commit(repo, tag, sha)["id"] != release["id"] or missing_assets(
        endpoint, digests
    ):
        raise ValueError("The target release or its assets changed during publication")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    check = subs.add_parser("check-tag", help="Validate the canonical installer release tag")
    check.add_argument("--tag", required=True)
    for command in ("stage", "verify", "publish"):
        sub = subs.add_parser(command)
        sub.add_argument("--tag", required=True)
        sub.add_argument("--input-dir", type=Path, required=True)
        if command == "stage":
            sub.add_argument("--target", choices=("linux-x86_64", "windows-x86_64"), required=True)
            sub.add_argument("--output-dir", type=Path, required=True)
        if command == "publish":
            sub.add_argument("--sha", required=True)
    args = parser.parse_args(argv)
    if args.command == "check-tag":
        payloads(args.tag)
        return
    if args.command == "stage":
        stage(args.tag, args.target, args.input_dir, args.output_dir)
        return
    paths = [p for group in payloads(args.tag).values() for p in group]
    digests = check_files(args.input_dir, [public_name(path) for path in paths])
    if args.command == "publish":
        publish(
            args.tag,
            args.sha,
            args.input_dir,
            digests,
            {p.name for p in paths if p.parent != Path(".")},
        )
    print(f"Verified {len(digests)} files for {args.tag}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc)) from exc
