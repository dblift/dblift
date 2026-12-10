"""The standalone build consumes one release wheel, and smoke verifies its archive."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.smoke import smoke_standalone

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("wheel_count", [0, 2])
def test_build_rejects_missing_or_ambiguous_wheel(tmp_path, wheel_count):
    for i in range(wheel_count):
        (tmp_path / f"dblift-{i}.0.0-py3-none-any.whl").touch()
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/build_standalone.py"),
            "--wheel-dir",
            str(tmp_path),
            "--output-dir",
            str(tmp_path / "out"),
            "--target",
            "linux-x86_64",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Expected exactly one DBLift release wheel" in result.stderr
    assert not (tmp_path / "out").exists()


def test_smoke_rejects_archive_with_wrong_digest(tmp_path):
    name = "dblift-5.2.0-linux-x86_64.tar.gz"
    (tmp_path / name).write_bytes(b"not the released archive")
    (tmp_path / f"{name}.sha256").write_text(f"{'0' * 64}  {name}\n", encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tests/smoke/smoke_standalone.py"),
            "--archive-dir",
            str(tmp_path),
            "--target",
            "linux-x86_64",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Archive SHA-256 mismatch" in result.stderr


@pytest.mark.parametrize("inventory_change", ["none", "missing", "duplicate", "non-native"])
def test_smoke_requires_a_complete_native_library_inventory(
    tmp_path, monkeypatch, inventory_change
):
    from build_standalone import write_notices

    target = "windows-x86_64"
    version = "5.2.0"
    bundle = tmp_path / "bundle"
    internal = bundle / "_internal"
    internal.mkdir(parents=True)
    (internal / "libpq.dll").write_bytes(b"postgres driver")
    (internal / "driver.pyd").write_bytes(b"python extension")
    (internal / "data.txt").write_bytes(b"runtime data")
    (bundle / "LICENSE").write_text("DBLift license", encoding="utf-8")
    (bundle / "build-identity.json").write_text(
        json.dumps(
            {
                "target": target,
                "version": version,
                "wheel": f"dblift-{version}-py3-none-any.whl",
                "wheel_sha256": "0" * 64,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    write_notices(sys.executable, bundle, target)
    (bundle / "licenses" / "Python-LICENSE.txt").write_text("Python license", encoding="utf-8")
    archive = tmp_path / f"dblift-{version}-{target}.zip"
    inventory = bundle / "licenses" / "native-library-sha256.txt"
    entries = inventory.read_text(encoding="utf-8").splitlines()
    assert {line.split("  ", 1)[1] for line in entries} == {
        "_internal/driver.pyd",
        "_internal/libpq.dll",
    }

    if inventory_change == "none":
        assert smoke_standalone.verify_bundle(bundle, archive, target, None) == version
        return
    if inventory_change == "missing":
        entries.pop()
    elif inventory_change == "duplicate":
        entries.append(entries[0])
    else:
        entries.append(f"{smoke_standalone.sha256(internal / 'data.txt')}  _internal/data.txt")
    inventory.write_text("\n".join(entries) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Native library inventory"):
        smoke_standalone.verify_bundle(bundle, archive, target, None)


@pytest.mark.parametrize(
    ("returncode", "diagnostic", "expected"),
    [
        (1, "psycopg.OperationalError: connection failed: Connection refused", True),
        (
            1,
            "psycopg.OperationalError: No connection could be made because the target machine "
            "actively refused it.",
            True,
        ),
        (1, "psycopg.OperationalError: unrecognized socket error: 0x0000274D/10061", True),
        (1, "psycopg.OperationalError: [WinError 10061]", True),
        (1, "psycopg.OperationalError: port 10061 failed: Operation timed out", False),
        (1, "ImportError: no pq wrapper available", False),
        (1, "Connection failed: host unreachable", False),
        (1, "Connection refused", False),
        (0, "psycopg.OperationalError: connection failed: Connection refused", False),
    ],
)
def test_native_postgres_probe_requires_driver_refusal(
    monkeypatch, tmp_path, returncode, diagnostic, expected
):
    def capture(cli, project, env, *args):
        assert env["PSYCOPG_IMPL"] == "binary"
        url = urlsplit(env["DBLIFT_DB_URL"])
        assert url.scheme == "postgresql+psycopg"
        assert url.hostname == "127.0.0.1"
        assert parse_qs(url.query)["hostaddr"] == ["127.0.0.1"]
        assert parse_qs(url.query)["connect_timeout"] == ["3"]
        assert "PGHOSTADDR" not in env
        assert "pgservice" not in env
        assert args == ("--log-level", "debug", "db", "check-connection")
        return subprocess.CompletedProcess(args, returncode, "", diagnostic)

    monkeypatch.setattr(smoke_standalone, "capture_cli", capture)
    env = {"PGHOSTADDR": "198.51.100.1", "pgservice": "external"}
    if expected:
        smoke_standalone.probe_postgres_driver(tmp_path / "dblift", tmp_path, env)
    else:
        with pytest.raises(ValueError, match="PostgreSQL driver did not report the expected"):
            smoke_standalone.probe_postgres_driver(tmp_path / "dblift", tmp_path, env)


def test_smoke_relays_frozen_utf8_output_when_parent_has_legacy_encoding(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    smoke_path = ROOT / "tests" / "smoke" / "smoke_standalone.py"
    driver = """
import os
import runpy
import sys
from pathlib import Path

main = runpy.run_path(sys.argv[1])["main"]
capture_cli = main.__globals__["capture_cli"]

def check_archive(*args):
    result = capture_cli(
        sys.executable, Path.cwd(), os.environ.copy(), "-I", "-X", "utf8",
        "-c", "print(chr(0x2705))"
    )
    result.check_returncode()

main.__globals__["smoke"] = check_archive
sys.argv = [sys.argv[1], "--archive-dir", ".", "--target", "windows-x86_64"]
main()
"""
    result = subprocess.run(
        [sys.executable, "-c", driver, str(smoke_path)],
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode("utf-8").strip() == "✅"


@pytest.mark.parametrize(("host_platform", "accepted"), [("win32", True), ("darwin", False)])
def test_driver_probe_handles_observed_windows_timeout(
    tmp_path, monkeypatch, host_platform, accepted
):
    monkeypatch.setattr(smoke_standalone.sys, "platform", host_platform)
    monkeypatch.setattr(
        smoke_standalone,
        "capture_cli",
        lambda *args: subprocess.CompletedProcess(
            args, 1, "", "psycopg.errors.ConnectionTimeout: connection timeout expired\n"
        ),
    )
    if accepted:
        smoke_standalone.probe_postgres_driver(tmp_path / "dblift", tmp_path, {})
    else:
        with pytest.raises(ValueError, match="PostgreSQL driver did not"):
            smoke_standalone.probe_postgres_driver(tmp_path / "dblift", tmp_path, {})


def test_sqlite_schema_check_closes_database_handle(tmp_path, monkeypatch):
    database = tmp_path / "smoke.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE standalone_probe (id INTEGER PRIMARY KEY)")
        monkeypatch.setattr(smoke_standalone.sqlite3, "connect", lambda path: connection)
        assert smoke_standalone.sqlite_table_exists(database, "standalone_probe")
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")
    finally:
        connection.close()


@pytest.mark.parametrize("target", smoke_standalone.TARGETS)
def test_sql_driver_wheels_are_locked_on_each_standalone_target(target):
    lock = ROOT / "scripts" / f"standalone-{target}.requirements.txt"
    names = {
        line.split("==", 1)[0].split("[", 1)[0].lower()
        for line in lock.read_text(encoding="utf-8").splitlines()
        if " --hash=sha256:" in line
    }
    missing = {"oracledb", "pymysql", "pymssql", "cryptography"} - names
    assert not missing, f"{target} lacks locked SQL driver wheels: {sorted(missing)}"


def test_sqlite_archive_smoke_checks_the_bundled_sql_drivers(monkeypatch, tmp_path):
    expected = {
        "postgresql+psycopg",
        "mysql+pymysql",
        "oracle+oracledb",
        "mssql+pymssql",
    }
    diagnostics = {
        "postgresql+psycopg": "psycopg.OperationalError: connection failed: Connection refused",
        "mysql+pymysql": "pymysql.err.OperationalError: (2003, 'Connection refused')",
        "oracle+oracledb": "oracledb.exceptions.OperationalError: DPY-6005: cannot connect",
        "mssql+pymssql": "pymssql.exceptions.OperationalError: (20009, b'DB-Lib message')",
    }
    probed = set()
    tables = {"dblift_schema_history"}

    def capture(cli, project, env, *arguments):
        url = urlsplit(env["DBLIFT_DB_URL"])
        assert url.hostname == "127.0.0.1"
        assert url.port is not None
        assert arguments == ("--log-level", "debug", "db", "check-connection")
        probed.add(url.scheme)
        output = diagnostics[url.scheme]
        if sys.platform == "darwin" and url.scheme == "mssql+pymssql":
            assert env["DYLD_PRINT_LIBRARIES"] == "1"
            for name in ("libssl.3.dylib", "libcrypto.3.dylib"):
                vendor_lib = cli.resolve().parent / "_internal/pymssql/.dylibs" / name
                output += f"\ndyld[123]: <uuid> {vendor_lib}"
        return subprocess.CompletedProcess(arguments, 1, "", output)

    def run(cli, project, env, *arguments):
        if arguments == ("--version",):
            return "dblift version 5.2.0"
        if arguments == ("migrate", "--dry-run", "--show-sql"):
            return "CREATE TABLE standalone_example"
        if arguments == ("migrate",):
            tables.add("standalone_example")
        if arguments == ("undo",):
            tables.remove("standalone_example")
            return "Successfully undone migration V1__create_example.sql"
        return ""

    monkeypatch.delenv("DBLIFT_STANDALONE_SMOKE_DB_URL", raising=False)
    monkeypatch.delenv("DBLIFT_STANDALONE_SMOKE_DIALECT", raising=False)
    monkeypatch.setattr(smoke_standalone, "capture_cli", capture)
    monkeypatch.setattr(smoke_standalone, "run_cli", run)
    monkeypatch.setattr(smoke_standalone, "sqlite_table_exists", lambda _, name: name in tables)

    smoke_standalone.exercise_cli(tmp_path, tmp_path / "dblift", "5.2.0")
    assert probed == expected


def test_build_copies_freetds_notice_into_native_notices(tmp_path, monkeypatch):
    from build_standalone import write_notices

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    bundle = tmp_path / "bundle"
    bundle.mkdir()

    write_notices(sys.executable, bundle, "macos-arm64")

    notice = bundle / "licenses" / "native" / "FreeTDS-COPYING_LIB.txt"
    assert notice.is_file(), "the package must carry the FreeTDS notice even when statically linked"
    assert "GNU LIBRARY GENERAL PUBLIC LICENSE" in notice.read_text(encoding="utf-8")
    assert (notice.parent / "SOURCES.md").is_file()
    audited_wheels = (notice.parent / "audited-wheels.txt").read_text(encoding="utf-8")
    assert "pymssql==2.4.5 --hash=sha256:" in audited_wheels
    assert "psycopg-binary==3.3.9 --hash=sha256:" in audited_wheels


@pytest.mark.parametrize("change", ["version", "normalized-duplicate"])
def test_build_refuses_to_reuse_native_notices_for_a_changed_wheel(tmp_path, monkeypatch, change):
    import build_standalone

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for path in (ROOT / "scripts" / "standalone-native-notices").glob("*"):
        destination = scripts / "standalone-native-notices" / path.name
        destination.parent.mkdir(exist_ok=True)
        destination.write_bytes(path.read_bytes())
    target = "macos-arm64"
    lock = scripts / f"standalone-{target}.requirements.txt"
    audited = (ROOT / "scripts" / lock.name).read_text(encoding="utf-8")
    if change == "version":
        changed = audited.replace("pymssql==2.4.5", "pymssql==2.4.6")
    else:
        wheel = next(line for line in audited.splitlines() if line.startswith("psycopg-binary=="))
        changed = audited + "  " + wheel.replace("psycopg-binary==", "PsYcOpG.Binary ==") + "\n"
    lock.write_text(changed, encoding="utf-8")
    monkeypatch.setattr(build_standalone, "SCRIPT_DIR", scripts)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    bundle = tmp_path / "bundle"
    bundle.mkdir()

    with pytest.raises(ValueError, match="Native notices do not match the locked wheels"):
        build_standalone.write_notices(sys.executable, bundle, target)


@pytest.mark.parametrize("target", smoke_standalone.TARGETS)
def test_almalinux_pymssql_notices_are_only_bundled_on_linux(target):
    from build_standalone import native_notice_files

    names = set(native_notice_files(target))
    assert ("AlmaLinux-pcre2-10.32-3.el8_6-LICENCE" in names) == (target == "linux-x86_64")


def test_linux_bundle_includes_the_debian_notice_for_its_gcc_runtime(tmp_path, monkeypatch):
    from build_standalone import write_notices

    bundle = tmp_path / "bundle"
    internal = bundle / "_internal"
    internal.mkdir(parents=True)
    (internal / "libgcc_s.so.1").write_bytes(b"runtime library")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)

    def package_versions(command, *, text):
        assert "libgcc-s1" in command
        return "libgcc-s1:amd64 12.2.0-14+deb12u1\n"

    monkeypatch.setattr(subprocess, "check_output", package_versions)
    copied = []
    monkeypatch.setattr("shutil.copyfile", lambda source, dest: copied.append((source, dest)))

    write_notices(sys.executable, bundle, "linux-x86_64")

    debian = bundle / "licenses/Debian"
    assert (Path("/usr/share/doc/libgcc-s1/copyright"), debian / "libgcc-s1.txt") in copied
    assert (Path("/usr/share/common-licenses/GPL-3"), debian / "GPL-3") in copied
    assert (debian / "packages.txt").read_text() == "libgcc-s1:amd64 12.2.0-14+deb12u1\n"


def test_linux_native_notices_include_the_licenses_of_statically_linked_libffi_and_libyaml():
    import hashlib

    from build_standalone import native_notice_files

    notices = native_notice_files("linux-x86_64")
    for name, digest in (
        (
            "libffi-3.4.6-LICENSE",
            "67894089811f93fca47a76f85e017da6f8582d4ba0905963c6e0f1ad6df7a195",
        ),
        (
            "libyaml-0.2.6-License",
            "c40112449f254b9753045925248313e9270efa36d226b22d82d4cc6c43c57f29",
        ),
    ):
        assert name in notices, f"static dependency notice missing: {name}"
        assert hashlib.sha256(notices[name]).hexdigest() == digest


@pytest.mark.parametrize("target", ["linux-x86_64", "macos-arm64", "windows-x86_64"])
def test_frozen_cryptography_carries_its_rust_dependency_notices(target):
    import hashlib

    from build_standalone import native_notice_files

    notices = native_notice_files(target)
    name = "cryptography-rust-NOTICES.txt"
    assert name in notices, "the standalone archive lacks cryptography's Rust dependency notices"
    assert hashlib.sha256(notices[name]).hexdigest() == (
        "b3e85cd5d770582c116104ff5b04fac5919cfe033eec72a9b0b2a0637663f05d"
    )


@pytest.mark.parametrize("target", ["macos-arm64", "windows-x86_64"])
def test_pyyaml_ships_the_bundled_libyaml_notice(target):
    from build_standalone import native_notice_files

    linux = native_notice_files("linux-x86_64")
    notices = native_notice_files(target)
    name = "libyaml-0.2.6-License"
    assert name in notices, "the frozen PyYAML extension lacks its libyaml notice"
    assert notices[name] == linux[name]


def test_windows_cffi_carries_its_vendored_libffi_notice():
    import hashlib

    from build_standalone import native_notice_files

    notices = native_notice_files("windows-x86_64")
    notice = notices["cffi-windows-libffi-NOTICE"]
    license_text, headers = notice.split(b"\nffi.c\n", 1)
    assert hashlib.sha256(license_text).hexdigest() == (
        "40a537c7d74baeed3831304e92d1664ababd7ad8a3cf29f11a257c9e47145248"
    )
    for contributor in (b"Ranjit Mathew", b"Bo Thorsen", b"Roger Sayle"):
        assert contributor in headers
