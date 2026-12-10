"""Stage and deliver only the installers qualified by the standalone release build."""

import hashlib
import json
import shutil
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

TAG = "v2.3.4rc1"
SHA = "a" * 40
REPO = "owner/dblift"
API = f"repos/{REPO}"
SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
ROOT = "dblift-2.3.4rc1-"
SOURCES = [ROOT + suffix + ".tar.gz" for suffix in ("driver-sources", "debian-sources")]
LINUX = ROOT + "linux-x86_64.tar.gz"
DEB = "dblift_2.3.4~rc1-1_amd64.deb"
WINDOWS = ROOT + "windows-x86_64.zip"
PAYLOADS = [*SOURCES, LINUX, DEB, WINDOWS]
PUBLIC_DEB = DEB.replace("~", "")


@pytest.fixture
def cli(monkeypatch):
    assert (
        SCRIPTS / "standalone_release_assets.py"
    ).is_file(), "the standalone build has no release asset staging and verification entry point"
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import standalone_release_assets

    return standalone_release_assets.main


@pytest.fixture
def built(tmp_path):
    root = tmp_path / "standalone-dist"
    root.mkdir()
    for name in PAYLOADS:
        base = root / name.removesuffix(".tar.gz") if name in SOURCES else root
        base.mkdir(exist_ok=True)
        payload = base / name
        payload.write_bytes(("qualified " + name).encode())
        digest = hashlib.sha256(payload.read_bytes()).hexdigest()
        (base / (name + ".sha256")).write_text(f"{digest}  {name}\n", encoding="ascii")
    (root / (ROOT + "macos-arm64.tar.gz")).write_bytes(b"internal rehearsal")
    return root


@pytest.fixture
def assembled(cli, built, tmp_path):
    merged = tmp_path / "combined"
    merged.mkdir()
    for target in ["linux-x86_64", "windows-x86_64"]:
        stage = tmp_path / target
        cli(
            [
                "stage",
                "--tag",
                TAG,
                "--target",
                target,
                "--input-dir",
                str(built),
                "--output-dir",
                str(stage),
            ]
        )
        shutil.copytree(stage, merged, dirs_exist_ok=True)
    return merged


def test_stage_then_verify_exact_release_set(cli, assembled):
    cli(["verify", "--input-dir", str(assembled), "--tag", TAG])
    assert {p.name for p in assembled.iterdir()} == {
        n for name in [*SOURCES, LINUX, PUBLIC_DEB, WINDOWS] for n in (name, name + ".sha256")
    }


def test_stage_rejects_bad_source_checksum_without_partial_output(cli, built, tmp_path):
    (built / DEB).write_bytes(b"changed after testing")
    destination = tmp_path / "stage"
    with pytest.raises(ValueError, match="checksum"):
        cli(
            [
                "stage",
                "--tag",
                TAG,
                "--target",
                "linux-x86_64",
                "--input-dir",
                str(built),
                "--output-dir",
                str(destination),
            ]
        )
    assert not destination.exists()


@pytest.mark.parametrize("damaged", ["extra", "missing", "digest", "symlink"])
def test_verify_fails_closed(cli, assembled, damaged, tmp_path):
    if damaged == "extra":
        (assembled / "unexpected.zip").touch()
    elif damaged == "missing":
        (assembled / WINDOWS).unlink()
    elif damaged == "digest":
        (assembled / (LINUX + ".sha256")).write_text("wrong")
    else:
        real = tmp_path / PUBLIC_DEB
        (assembled / PUBLIC_DEB).rename(real)
        (assembled / PUBLIC_DEB).symlink_to(real)
    with pytest.raises(ValueError):
        cli(["verify", "--tag", TAG, "--input-dir", str(assembled)])


class GitHub:
    """Emulate the GitHub API at the gh command boundary; never contact a release."""

    def __init__(self):
        self.sha = SHA
        self.release = {"tag_name": TAG, "id": 12, "draft": False, "immutable": False}
        self.assets = {}
        self.uploads = []
        self.fail_after = None

    def command(self, argv, **kwargs):
        assert argv[:2] == ["gh", "api"]
        endpoint = argv[2]
        if endpoint == f"{API}/commits/refs/tags/{TAG}":
            data = {"sha": self.sha}
        elif endpoint == f"{API}/releases/tags/{TAG}":
            data = self.release
        elif endpoint.startswith(f"{API}/releases/12/assets"):
            assert "--paginate" in argv and "--slurp" in argv
            data = [list(self.assets.values())]
        else:
            url = urlsplit(endpoint)
            assert url.netloc == "uploads.github.com"
            assert url.path == f"/{API}/releases/12/assets"
            (name,) = parse_qs(url.query)["name"]
            if self.fail_after == len(self.uploads):
                raise RuntimeError("interrupted upload")
            assert name not in self.assets, "attempted to overwrite an existing release asset"
            content = Path(argv[argv.index("--input") + 1]).read_bytes()
            data = {
                "name": name,
                "state": "uploaded",
                "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
            }
            self.uploads.append(name)
            self.assets[name] = data
        return json.dumps(data)


@pytest.fixture
def github(monkeypatch):
    import subprocess

    result = GitHub()
    monkeypatch.setenv("GH_REPO", REPO)
    monkeypatch.setattr(subprocess, "check_output", result.command)
    return result


def publish(cli, assembled):
    cli(["publish", "--tag", TAG, "--sha", SHA, "--input-dir", str(assembled)])


def test_publish_preserves_verified_assets_and_recovers_a_partial_delivery(cli, assembled, github):
    github.fail_after = 4
    with pytest.raises(RuntimeError, match="interrupted"):
        publish(cli, assembled)
    github.fail_after = None
    publish(cli, assembled)
    publish(cli, assembled)
    names = [p.name for p in assembled.iterdir()]
    assert sorted(github.uploads) == sorted(names)
    assert min(github.uploads.index(p) for p in [WINDOWS, LINUX, PUBLIC_DEB]) > max(
        github.uploads.index(p) for p in names if p.endswith(".sha256") or p in SOURCES
    )


@pytest.mark.parametrize(
    "change", ["conflict", "no-digest", "wrong-sha", "wrong-tag", "draft", "immutable"]
)
def test_publish_preflights_before_any_upload(cli, assembled, github, change):
    if change in ("conflict", "no-digest"):
        github.assets[WINDOWS] = {
            "name": WINDOWS,
            "state": "uploaded",
            "digest": "sha256:wrong" if change == "conflict" else None,
        }
    elif change == "wrong-sha":
        github.sha = "f" * 40
    elif change == "wrong-tag":
        github.release["tag_name"] = "v9.9.9"
    else:
        github.release[change] = True
    with pytest.raises(ValueError):
        publish(cli, assembled)
    assert not github.uploads


def test_prerelease_deb_stages_github_safe_name_after_verifying_original(cli, built, tmp_path):
    stage = tmp_path / "stage"
    cli(
        [
            "stage",
            "--tag",
            TAG,
            "--target",
            "linux-x86_64",
            "--input-dir",
            str(built),
            "--output-dir",
            str(stage),
        ]
    )
    public = DEB.replace("~", "")
    assert (stage / public).is_file(), "GitHub rewrites ~ in prerelease Debian asset names"
    assert (stage / public).read_bytes() == (built / DEB).read_bytes()
    digest = hashlib.sha256((built / DEB).read_bytes()).hexdigest()
    assert (stage / (public + ".sha256")).read_text() == f"{digest}  {public}\n"
    assert not (stage / DEB).exists()


def test_stage_can_retry_but_keeps_different_existing_bytes(cli, built, tmp_path):
    output = tmp_path / "stage"
    args = [
        "stage",
        "--target",
        "windows-x86_64",
        "--input-dir",
        str(built),
        "--output-dir",
        str(output),
        "--tag",
        TAG,
    ]
    cli(args)
    cli(args)
    (built / WINDOWS).write_bytes(b"a different qualified rebuild")
    digest = hashlib.sha256((built / WINDOWS).read_bytes()).hexdigest()
    (built / (WINDOWS + ".sha256")).write_text(f"{digest}  {WINDOWS}\n")
    with pytest.raises(ValueError, match="already staged"):
        cli(args)
    assert (output / WINDOWS).read_bytes() != (built / WINDOWS).read_bytes()


def test_publish_detects_disappearing_asset_at_final_verification(
    cli, assembled, github, monkeypatch
):
    original = github.command

    def dropping_asset(args, **kwargs):
        if args[2].startswith(f"{API}/releases/12/assets") and github.uploads:
            del github.assets[WINDOWS]
        return original(args, **kwargs)

    monkeypatch.setattr("subprocess.check_output", dropping_asset)
    with pytest.raises(ValueError, match="changed during publication"):
        publish(cli, assembled)


def test_already_verified_immutable_release_needs_no_upload(cli, assembled, github):
    publish(cli, assembled)
    github.release["immutable"] = True
    publish(cli, assembled)
    assert len(github.uploads) == len(PAYLOADS) * 2


@pytest.mark.parametrize("tag", ["v01.2.3", "v1.02.3", "v1.2.03", "v1.2.3rc01", "v５.2.1"])
def test_assets_refuse_noncanonical_tags_before_reading_an_input_directory(cli, tmp_path, tag):
    with pytest.raises(ValueError, match="Expected a DBLift release tag"):
        cli(["verify", "--input-dir", str(tmp_path / "absent"), "--tag", tag])


@pytest.mark.parametrize("tag", ["v0.0.0", "v1.0.0rc0", "v0.12.34b10"])
def test_check_tag_accepts_canonical_zeroes_and_multi_digit_numbers(cli, tag):
    cli(["check-tag", "--tag", tag])
