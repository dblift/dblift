#!/usr/bin/env python3
"""
Prepare version and changelog changes for a release PR:

    python scripts/create_release.py --prepare-only [--dry-run] X.Y.Z

This mode updates both version markers, rolls Unreleased into a dated changelog
section, and updates its comparison links. Commit the result on the release
branch and follow the promotion and publication steps in scripts/README.md.

The legacy invocation without --prepare-only also commits and tags locally.
--push additionally pushes main and the tag to origin.
"""

import argparse
import datetime
import re
import subprocess
import sys
import tomllib
from pathlib import Path

# PyPI wheel versions use ASCII numbers without leading zeroes.
VERSION_NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION_PATTERN = (
    rf"{VERSION_NUMBER}\.{VERSION_NUMBER}\.{VERSION_NUMBER}(?:(?:a|b|rc){VERSION_NUMBER})?"
)


def run_command(cmd, dry_run=False):
    """Run a shell command."""
    print(f"Running: {cmd}")
    if dry_run:
        return "Dry run", 0

    result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"Error executing command: {cmd}")
        print(f"Output: {result.stdout}")
        print(f"Error: {result.stderr}")
        return result.stderr, result.returncode
    return result.stdout.strip(), result.returncode


def changelog_update(version, previous=None):
    path = Path("CHANGELOG.md")
    content = path.read_text(encoding="utf-8")
    heading = r"^## \[Unreleased\]$"
    if len(re.findall(heading, content, flags=re.MULTILINE)) != 1:
        raise ValueError("Expected one ## [Unreleased] heading in CHANGELOG.md")
    if previous is not None:
        # The release PR rolls both comparison links forward from the current tag.
        if re.search(rf"^(?:## )?\[{re.escape(version)}\](?: -|:)", content, re.MULTILINE):
            raise ValueError(f"Version {version} already appears in CHANGELOG.md")
        link = (
            rf"^\[Unreleased\]: (?P<base>https://\S+/compare/)v{re.escape(previous)}\.\.\.develop$"
        )
        content, count = re.subn(
            link,
            rf"[Unreleased]: \g<base>v{version}...develop\n"
            rf"[{version}]: \g<base>v{previous}...v{version}",
            content,
            flags=re.MULTILINE,
        )
        if count != 1:
            raise ValueError(f"Expected one Unreleased comparison from v{previous} to develop")

    sections = "\n\n".join(
        ("## [Unreleased]", "### Added", "### Changed", "### Fixed", "### Removed")
    )
    release = f"## [{version}] - {datetime.date.today().isoformat()}"
    return {path: re.sub(heading, f"{sections}\n\n{release}", content, flags=re.MULTILINE)}


def version_updates(version):
    project = Path("pyproject.toml")
    marker = Path("dblift/__init__.py")
    metadata = project.read_text(encoding="utf-8")
    package = marker.read_text(encoding="utf-8")
    previous = tomllib.loads(metadata).get("project", {}).get("version")
    if not isinstance(previous, str) or not re.fullmatch(VERSION_PATTERN, previous):
        raise ValueError("Expected a DBLift version in [project] in pyproject.toml")
    if previous == version:
        raise ValueError(f"Project version is already {version}")

    # Restrict the replacement to the project table; tools can have their own version keys.
    section = re.search(r"^\[project\][ \t]*\n.*?(?=^\[|\Z)", metadata, re.MULTILINE | re.DOTALL)
    assignment = rf"""^(version[ \t]*=[ \t]*)(['"]){re.escape(previous)}\2"""
    if section is None or not re.search(assignment, section[0], re.MULTILINE):
        raise ValueError("Cannot locate the [project] version assignment")
    updated = re.sub(assignment, rf"\g<1>\g<2>{version}\g<2>", section[0], flags=re.MULTILINE)
    metadata = metadata[: section.start()] + updated + metadata[section.end() :]

    assignment = rf"""^(__version__[ \t]*=[ \t]*)(['"]){re.escape(previous)}\2"""
    package, count = re.subn(assignment, rf"\g<1>\g<2>{version}\g<2>", package, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"Expected __version__ = {previous!r} in {marker}")
    return previous, {project: metadata, marker: package}


def write_updates(updates, dry_run):
    originals = {}
    try:
        for path, content in updates.items():
            if dry_run:
                print(f"Would update {path}")
                continue
            originals[path] = path.read_text(encoding="utf-8")
            path.write_text(content, encoding="utf-8")
            print(f"Updated {path}")
    except OSError:
        for path, original in reversed(originals.items()):
            if path.read_text(encoding="utf-8") != original:
                path.write_text(original, encoding="utf-8")
        raise


def update_version_in_files(version, dry_run=False):
    """Update both DBLift version markers after checking that they agree."""
    try:
        _, updates = version_updates(version)
        write_updates(updates, dry_run)
    except FileNotFoundError as error:
        print(f"Error: {error.filename} not found")
        return False
    except (OSError, ValueError) as error:
        print(f"Error: {error}")
        return False
    return True


def update_changelog(version, dry_run=False):
    """Roll Unreleased notes into the dated section for a version."""
    try:
        write_updates(changelog_update(version), dry_run)
    except (OSError, ValueError) as error:
        print(f"Error: {error}")
        return False
    return True


def create_git_commit(version, dry_run=False):
    """
    Create a git commit with the version changes.
    """
    commit_message = f"Bump version to {version}"
    output, returncode = run_command(f'git commit -am "{commit_message}"', dry_run)

    if returncode != 0:
        print(f"Error creating commit: {output}")
        return False

    print(f"Created commit: {output}")
    return True


def create_git_tag(version, dry_run=False):
    """
    Create a git tag for the new version.
    """
    tag_name = f"v{version}"
    tag_message = f"Release version {version}"

    output, returncode = run_command(f'git tag -a {tag_name} -m "{tag_message}"', dry_run)

    if returncode != 0:
        print(f"Error creating tag: {output}")
        return False

    print(f"Created tag: {tag_name}")
    return True


def push_to_github(version, dry_run=False):
    """
    Push changes and tag to GitHub.
    """
    # Push commits
    output, returncode = run_command("git push origin main", dry_run)
    if returncode != 0:
        print(f"Error pushing commits: {output}")
        return False

    # Push tag
    tag_name = f"v{version}"
    output, returncode = run_command(f"git push origin {tag_name}", dry_run)
    if returncode != 0:
        print(f"Error pushing tag: {output}")
        return False

    print("Successfully pushed changes and tag to GitHub")
    return True


def extract_version_changelog(version):
    """
    Extract the changelog for the specified version to use in GitHub release.
    """
    changelog_path = Path("CHANGELOG.md")
    if not changelog_path.exists():
        return None

    with open(changelog_path, "r") as f:
        content = f.read()

    # Find the section for this version (Keep a Changelog: ## [x.y.z] - date)
    # Body until the next version heading at column 0 (``## [``)
    pattern = rf"## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}\n" r"(.*?)(?=^## \[|\Z)"
    match = re.search(pattern, content, re.DOTALL | re.MULTILINE)

    if not match:
        return None

    # Extract and clean up the section
    section = match.group(1).strip()
    return section


def validate_version(version):
    """
    Validate that the version is ``x.y.z`` or a PEP 440 pre-release of it.
    """
    if not re.fullmatch(VERSION_PATTERN, version):
        print(
            "Error: Version must be in the format 'x.y.z' (e.g., '1.2.3') "
            "or a pre-release 'x.y.zaN', 'x.y.zbN', 'x.y.zrcN' (e.g., '5.0.0a1')"
        )
        return False
    return True


def check_git_status():
    """
    Check if the git working directory is clean.
    """
    output, _ = run_command("git status --porcelain")
    if output:
        print("Error: Git working directory is not clean. Please commit or stash your changes.")
        print(output)
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description="Create a new release for dblift")
    parser.add_argument("version", help="The version number to release (e.g., 0.4.0)")
    parser.add_argument("--dry-run", action="store_true", help="Don't make any actual changes")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--prepare-only", action="store_true", help="Update release files for review in a PR"
    )
    modes.add_argument(
        "--push", action="store_true", help="Push changes to GitHub after creating the release"
    )

    args = parser.parse_args()
    version = args.version
    dry_run = args.dry_run

    # Validate the version format
    if not validate_version(version):
        sys.exit(1)

    # Check if git is clean
    if not args.prepare_only and not dry_run and not check_git_status():
        sys.exit(1)

    print(f"Creating release for version {version}" + (" (DRY RUN)" if dry_run else ""))

    try:
        previous, updates = version_updates(version)
        updates.update(changelog_update(version, previous if args.prepare_only else None))
        write_updates(updates, dry_run)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Error: {error}\n")

    if args.prepare_only:
        return 0

    # Create git commit
    if not create_git_commit(version, dry_run):
        sys.exit(1)

    # Create git tag
    if not create_git_tag(version, dry_run):
        sys.exit(1)

    # Extract changelog section for this version
    if not dry_run:
        changelog_section = extract_version_changelog(version)
        if changelog_section:
            print("\nChangelog for this release:")
            print(changelog_section)

            # Save to a file for GitHub release
            with open("RELEASE_NOTES.md", "w") as f:
                f.write(changelog_section)
            print("\nSaved release notes to RELEASE_NOTES.md")

    # Push to GitHub if requested
    if args.push:
        if not push_to_github(version, dry_run):
            sys.exit(1)

        print(f"\nRelease {version} has been created and pushed to GitHub")
        print("Publish a GitHub Release for the pushed tag to start the PyPI workflow.")
    else:
        print(f"\nRelease {version} has been created locally")
        print("To push it to GitHub, run:")
        print(f"  git push origin main && git push origin v{version}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
