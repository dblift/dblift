"""A release preparation PR must be reviewable before tagging or publication."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/create_release.py"


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def prepare(repo, version, *flags):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--prepare-only", version, *flags],
        cwd=repo,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "dblift").mkdir()
    (tmp_path / "dblift/__init__.py").write_text('__version__ = "1.0.0"\n')
    (tmp_path / "pyproject.toml").write_text(
        '[tool.fixture]\nversion = "1.0.0"\n\n[project]\nname = "dblift"\nversion = "1.0.0"\n'
    )
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- Standalone CLI\n\n"
        "## [1.0.0] - 2026-01-01\n\nInitial release.\n\n"
        "[Unreleased]: https://github.com/dblift/dblift/compare/v1.0.0...develop\n"
    )
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", ".")
    git(
        tmp_path,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "fixture",
    )
    return tmp_path


@pytest.mark.parametrize("version", ["1.1.0", "1.1.0rc1"])
def test_prepare_only_updates_review_files_without_creating_a_commit_or_tag(repo, version):
    head = git(repo, "rev-parse", "HEAD")
    result = prepare(repo, version)
    assert result.returncode == 0, result.stderr + result.stdout
    assert git(repo, "rev-parse", "HEAD") == head and not git(repo, "tag")
    assert git(repo, "diff", "--name-only").splitlines() == [
        "CHANGELOG.md",
        "dblift/__init__.py",
        "pyproject.toml",
    ]
    assert not git(repo, "ls-files", "--others", "--exclude-standard")
    assert (repo / "pyproject.toml").read_text() == (
        f'[tool.fixture]\nversion = "1.0.0"\n\n[project]\nname = "dblift"\nversion = "{version}"\n'
    )
    assert (repo / "dblift/__init__.py").read_text() == f'__version__ = "{version}"\n'
    changelog = (repo / "CHANGELOG.md").read_text()
    assert f"## [{version}] - " in changelog
    assert f"compare/v{version}...develop" in changelog
    assert f"[{version}]: https://github.com/dblift/dblift/compare/v1.0.0...v{version}" in changelog
    assert changelog.index(f"## [{version}]") < changelog.index("- Standalone CLI")


@pytest.mark.parametrize(
    ("path", "old", "bad"),
    [
        ("CHANGELOG.md", "compare/v1.0.0...develop", "compare/v0.9.0...develop"),
        ("dblift/__init__.py", '__version__ = "1.0.0"', '__version__ = "0.9.0"'),
    ],
)
def test_bad_input_stays_untouched_and_can_be_fixed_for_retry(repo, path, old, bad):
    file = repo / path
    original = file.read_text()
    file.write_text(original.replace(old, bad))
    before = git(repo, "diff")
    assert prepare(repo, "1.1.0").returncode != 0
    assert git(repo, "diff") == before
    file.write_text(original)
    assert prepare(repo, "1.1.0").returncode == 0


def test_prepare_preview_and_incompatible_push_do_not_write(repo):
    assert prepare(repo, "1.1.0", "--dry-run").returncode == 0
    assert prepare(repo, "1.1.0", "--push").returncode != 0
    assert not git(repo, "status", "--porcelain")
    assert not git(repo, "tag")


@pytest.mark.parametrize(
    "version", ["01.2.3", "1.02.3", "1.2.03", "1.2.3rc01", "５.2.1", "1.2.3a１"]
)
def test_prepare_refuses_noncanonical_versions_before_any_file_change(repo, version):
    result = prepare(repo, version)
    assert result.returncode != 0
    assert not git(repo, "status", "--porcelain")
