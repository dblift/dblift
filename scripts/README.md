# dblift OSS Scripts

This directory intentionally contains only the scripts used by the public
repository workflow.

## Local Quality Gate

```bash
./scripts/check_code_quality.sh
```

This runs the same formatting, import ordering, flake8 (line length and import
position included), mypy, AST-pattern and public-docstring checks used by CI,
plus the structural-debt ratchet and the per-function complexity ceiling
(`.complexity-ceiling.json`: existing hotspots are listed at their exact value
and may only shrink). All but the last two scan every file under `dblift/` at
zero tolerance. Run it from the repository root: a script whose
default root is missing exits non-zero instead of passing on an empty scan.

## Cutting a release

### 1. Prepare the release PR

Start from a clean checkout. Set `version` to the intended version, for example
`X.Y.Z` or `X.Y.Zrc1` with the actual release numbers. Use the same shell for
the commands below.

```bash
git fetch origin
git switch -c "release/$version" origin/develop
python scripts/create_release.py --prepare-only --dry-run "$version"
python scripts/create_release.py --prepare-only "$version"
git diff -- CHANGELOG.md pyproject.toml dblift/__init__.py
```

Review the dated changelog section, its comparison links, and both version
fields. Add any missing user-facing release notes to that section. Run
`pytest tests/unit -n auto` and `./scripts/check_code_quality.sh`. Commit the
three reviewed files, push the release branch, and open its PR against
`develop`. Merge after independent review and green CI.

### 2. Promote to main

Create `promote/$version` from the merged `origin/develop`. Open its PR against
`main` and review the entire diff, including the installed-artifact checks.
After it merges, set `promotion_pr` to that PR number. These commands select
the exact merge for tagging even if another commit subsequently lands on main.

```bash
git fetch origin main --tags
set -euo pipefail
release_sha=$(gh pr view "$promotion_pr" --json state,baseRefName,mergeCommit \
  --jq 'select(.state == "MERGED" and .baseRefName == "main") | .mergeCommit.oid')
test -n "$release_sha"
git merge-base --is-ancestor "$release_sha" origin/main
```

### 3. Authorize publication

Publishing the GitHub Release starts PyPI publication and distribution of the
Linux and Windows installers. This repository permits attaching assets after
publication. The workflow checks this setting before publishing to PyPI.
Verify the version on the selected commit and
prepare release notes from its changelog. With the release approved, create
the annotated tag, push that tag, and publish the release. Set `release_notes`
to the path of the approved Markdown notes first.

```bash
set -euo pipefail
test -s "$release_notes"
test "$(git show "${release_sha}:pyproject.toml" | python3 -c \
  'import sys,tomllib; print(tomllib.loads(sys.stdin.read())["project"]["version"])')" = "$version"
flags=(--verify-tag)
case "$version" in *[a-z]*) flags+=(--prerelease);; esac
git tag -a "v$version" "$release_sha" -m "Release $version"
git push origin "refs/tags/v$version"
gh release create "v$version" "${flags[@]}" \
  --title "DBLift $version" --notes-file "$release_notes"
```

If the tag already exists, verify its commit before resuming. If the release
is already published, follow the recovery procedure below.

### 4. Verify delivery

Follow **Publish to PyPI** in Actions. It tests the selected commit, publishes
the wheel and source distribution, and builds the native installers from the
published universal wheel. Linux, macOS and Windows each run their native
smoke tests. Each installer build checks the published wheel contents against
the tagged build. On an authorized release run, Linux and Windows stage the tested
files in downloadable Actions artifacts. The release-attachment job runs
after the entire native matrix succeeds.

The GitHub Release should contain five payloads, each with a matching
`.sha256` file. Check the Linux x86-64 tarball, Debian amd64 package,
Windows x64 ZIP, driver sources, and Debian runtime sources. macOS remains a
CI build pending Developer ID signing and notarization.

For a prerelease such as `v2.3.4rc1`, the public Debian filename is
`dblift_2.3.4rc1-1_amd64.deb`. Its embedded package version is
`2.3.4~rc1-1`, so APT sorts it before the final release. The public
checksum refers to the downloadable filename. The Debian source companion
records the original build filename and the same package digest.

```bash
gh release view "v$version" --json assets --jq '.assets[].name'
downloads=$(mktemp -d)
gh release download "v$version" --dir "$downloads" --pattern 'dblift*'
python scripts/standalone_release_assets.py verify --tag "v$version" --input-dir "$downloads"
```

Check the version on PyPI and verify the public download links before enabling
that version on the website. Release asset digests are available in the
[GitHub release assets API](https://docs.github.com/en/rest/releases/assets).

### Recovery

If attachment fails after native builds succeed, rerun the failed job in the
same Actions run with `gh run rerun "$run_id" --failed`. It reuses the staged files, accepts existing assets with
matching digests and resumes missing uploads. A conflicting digest requires
investigation. Keep the original artifacts and inspect the release tag,
build run and existing asset before deciding how to recover.

If a new build is necessary, dispatch **Publish to PyPI** from the workflow
revision at the existing release tag, with `release_tag` set to that tag and
`publish_installers` enabled.

```bash
gh workflow run publish-pypi.yml --ref "v$version" \
  -f release_tag="v$version" -f publish_installers=true
```

Keep the original run when recovering partial uploads because rebuilding can
produce different bytes. The default manual dispatch supports PyPI-only recovery. Ordinary PR and standalone rehearsal runs keep
their installer files on the runners.

## Checking the Upgrade Path

```bash
scripts/check_upgrade_path.sh '<pip requirement for the old version>'
```

`check_upgrade_path.sh` — migrates a SQLite database with a published
release, continues with this tree, and checks the published release still
reads the history; run by `.github/workflows/upgrade-path.yml`.

## Building the standalone CLI

The standalone packages include the CLI, its Python runtime, SQLite, PostgreSQL,
MySQL, Oracle Thin, and SQL Server. Oracle Thin connects without an Oracle
Instant Client. The MySQL driver includes RSA support for
`caching_sha2_password` authentication. PyInstaller runs natively on the
selected architecture with CPython 3.11 and the dependency wheels pinned by
SHA-256 in `standalone-<target>.requirements.txt`.

| Target | Builder | Archive |
| --- | --- | --- |
| `linux-x86_64` | Debian 12 x86_64 with binutils and dpkg-deb | `dblift-<version>-linux-x86_64.tar.gz`, `dblift_<debian-version>_amd64.deb` |
| `macos-arm64` | Apple Silicon macOS 14 or later with Xcode command-line tools | `dblift-<version>-macos-arm64.tar.gz` |
| `windows-x86_64` | Windows x64 | `dblift-<version>-windows-x86_64.zip` |

Put the one DBLift wheel to package in `wheel/`. The builder checks its name
and metadata, hashes the wheel, and installs it with the pinned dependencies
in a fresh virtual environment. Linux build example from the repository root:

```bash
mkdir -p output
docker run --rm --platform linux/amd64 \
  -v "$PWD:/src:ro" -v "$PWD/wheel:/wheel:ro" -v "$PWD/output:/out" \
  python:3.11-slim-bookworm@sha256:a83ba18aef0f865b1a4a611c2cf460fe446f2795673bbb9fe43be570439e3b39 \
  bash -euc '
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends binutils
    python /src/scripts/build_standalone.py --wheel-dir /wheel --output-dir /out --target linux-x86_64
    python /src/tests/smoke/smoke_standalone.py --wheel-dir /wheel --archive-dir /out --target linux-x86_64
  '
```

On macOS or Windows, run the same two Python scripts with the corresponding
target and local directories. The smoke runner checks the archive SHA-256,
native library hashes and wheel identity before running the extracted CLI
against SQLite in a fresh project directory. It also checks that each bundled
server driver returns its expected connection error on an unused loopback
port. On Windows the PostgreSQL probe also accepts its observed timeout.

To exercise the migration against a disposable server database, set
`DBLIFT_STANDALONE_SMOKE_DB_URL` with that database's URL and
`DBLIFT_STANDALONE_SMOKE_DIALECT` to `postgresql`, `mysql`, `oracle`, or
`sqlserver`. The live smoke applies and undoes a migration named
`V1__create_example.sql`.

The Linux archive also has a separate runtime check that runs without Python.
Use the archive name and version from the build:

```bash
docker run --rm --platform linux/amd64 --network none \
  -v "$PWD:/src:ro" -v "$PWD/output:/out:ro" \
  debian:bookworm-slim@sha256:734a72b3d6142a71993b4bc580ca01d8ca687f77a2c422d96a961d3376b179bc \
  bash -euc '
    if command -v python >/dev/null 2>&1 || command -v python3 >/dev/null 2>&1; then
      echo "The smoke runtime must not contain python or python3." >&2
      exit 1
    fi
    cd /out
    archive="$1"
    sha256sum -c "$archive.sha256"
    bash /src/tests/smoke/standalone-linux.sh "$archive" "$2"
  ' _ '<archive filename>' '<wheel version>'
```

The Linux build also writes a Debian package and its SHA-256. To rehearse a
local installation, run these commands as root in a fresh Debian 12 amd64
container from the output directory (example for 5.2.0):

```bash
sha256sum -c dblift_5.2.0-1_amd64.deb.sha256
apt-get install ./dblift_5.2.0-1_amd64.deb
dblift --version
```

APT installs the frozen payload under `/usr/lib/dblift` and exposes its CLI on
`PATH`. The workflow runs a SQLite migration and undo through that installed
command with networking disabled, then purges the package.

Keep the root executable and the accompanying `_internal` directory together.
The archive includes the release wheel's license, Python and dependency
notices, and the native library inventory. The Python package supports
additional engines through its driver extras.

The GitHub workflow builds and tests each native archive on its runner and
records the filename, version and SHA-256 in the job summary. The release path
uses the published wheel for that version. A manual rehearsal builds a local
wheel for the selected Git ref. The workflow does not upload the standalone
archives to Actions artifacts or Releases. Those are public distribution
surfaces, and notices and corresponding-source obligations for the exact
bundled native libraries remain to be reviewed. The archive includes the
reviewed native notices and upstream source references for the identified
Psycopg Binary and pymssql components in `licenses/native/`. A wheel update
requires refreshing this directory's provenance in
`scripts/standalone-native-notices/`. In particular, the `pymssql` wheels
statically link FreeTDS. Complete the release's source and relinking materials
before redistributing these archives.

The macOS build uses an ad-hoc signature for local execution. Before release,
qualify Gatekeeper with a downloaded, appropriately signed and notarized
archive. Also verify the Windows executable's signing and SmartScreen
behavior from a downloaded archive before offering it publicly.
