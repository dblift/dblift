"""Visible migration presentation through the source CLI entry point."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[3]

_TERMINAL_PROBE = """
import runpy
import sys

sys.stdout.isatty = lambda: {}
sys.stderr.isatty = lambda: {}
runpy.run_module('dblift.cli.main', run_name='__main__')
"""

_PROGRESS_PROBE = """
import json
import runpy
from pathlib import Path
import rich.progress

class RecordingProgress(rich.progress.Progress):
    def __exit__(self, *args):
        Path('progress.json').write_text(json.dumps([
            {'total': task.total, 'completed': task.completed} for task in self.tasks
        ]))
        return super().__exit__(*args)

rich.progress.Progress = RecordingProgress
runpy.run_module('dblift.cli.main', run_name='__main__')
"""


def _project(tmp_path: Path, sql: str = "CREATE TABLE items (id INTEGER PRIMARY KEY);\n") -> Path:
    scripts = tmp_path / "migrations"
    scripts.mkdir()
    (scripts / "V1__create_items.sql").write_text(sql, encoding="utf-8")
    return tmp_path


def _run(
    project: Path,
    command: str,
    *options: str,
    track_progress: bool = False,
    tty: tuple[bool, bool] | None = None,
    ci: bool = False,
    setup_args: tuple[str, ...] = ("--db-url", "sqlite:///app.db", "--scripts", "migrations"),
) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("DBLIFT_")}
    env.pop("CI", None)
    env.update(
        PYTHONPATH=str(_ROOT),
        DBLIFT_DISABLE_CLI_EXTENSIONS="1",
        NO_COLOR="1",
        COLUMNS="120",
    )
    if ci:
        env["CI"] = "true"
    entry = ["-m", "dblift.cli.main"]
    if track_progress:
        entry = ["-c", _PROGRESS_PROBE]
    if tty is not None:
        env["TERM"] = "xterm"
        env["DBLIFT_NO_PROGRESS"] = "1"
        entry = ["-c", _TERMINAL_PROBE.format(*tty)]
    return subprocess.run(
        [
            sys.executable,
            *entry,
            *setup_args,
            "--log-dir",
            str(project / "logs"),
            command,
            *options,
        ],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _payload(process: subprocess.CompletedProcess[str]) -> dict:
    output = process.stdout.lstrip()
    payload, end = json.JSONDecoder().raw_decode(output)
    assert output[end:].strip() == "", process.stdout
    assert isinstance(payload, dict)
    return payload


def _table_exists(project: Path) -> bool:
    with sqlite3.connect(project / "app.db") as connection:
        return (
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='items'"
            ).fetchone()[0]
            == 1
        )


def _history_outcomes(project: Path) -> list[tuple[str, int]]:
    with sqlite3.connect(project / "app.db") as connection:
        return connection.execute(
            "SELECT version, success FROM dblift_schema_history ORDER BY installed_rank"
        ).fetchall()


def _opening(process: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(
        process.stdout.strip().splitlines()[:5] + process.stderr.strip().splitlines()[:5]
    )


@pytest.mark.parametrize(
    ("settings", "label"),
    [
        (
            {"url": "postgresql://tester:dummy@staging.example/ledger"},
            "postgresql staging.example/ledger",
        ),
        ({"url": "postgresql:///ledger", "host": "staging.example"}, ""),
        ({"url": "postgresql://tester@db.example/ledger", "port": 6432}, ""),
        ({"url": "postgresql://tester@db.example", "database": "staging"}, ""),
        ({"url": "postgresql://tester:dummy@staging.example/ledger?host=prod.example"}, ""),
        (
            {
                "url": "postgresql://tester:dummy@staging.example/ledger",
                "options": {"host": "prod"},
            },
            "",
        ),
        ({"type": "sqlserver", "database": "ledger", "instance": "PROD"}, ""),
        ({"type": "oracle", "database": "STAGING", "service_name": "PROD"}, ""),
        (
            {
                "type": "cosmosdb",
                "database": "STAGING",
                "database_name": "PROD",
                "account_key": "dummy",
                "account_endpoint": "https://example.invalid",
            },
            "",
        ),
        ({"url": "duckdb:///prod.db", "path": "staging.db"}, ""),
    ],
)
def test_interactive_target_requires_an_unambiguous_connection(settings, label):
    from dblift.cli.presentation import _target_label
    from dblift.config.database_config import BaseDatabaseConfig
    from dblift.config.dblift_config import DbliftConfig

    config = BaseDatabaseConfig.create(
        {"host": "staging.example", "username": "tester", "password": "dummy", **settings}
    )
    assert _target_label(DbliftConfig(database=config)).split(" (schema ", 1)[0] == label


def test_interactive_info_shows_target_and_pending_migration(tmp_path: Path) -> None:
    process = _run(_project(tmp_path), "info", tty=(True, True))

    assert process.returncode == 0, process.stderr
    output = process.stdout + process.stderr
    assert "DBLIFT COMMAND: INFO" not in output
    assert "DBLIFT DATABASE MIGRATION LOG" not in output
    assert "app.db" in _opening(process)
    assert "create_items" in output
    assert "pending" in output.lower()


@pytest.mark.parametrize("show_sql", [False, True])
def test_interactive_preview_respects_show_sql(tmp_path: Path, show_sql: bool) -> None:
    project = _project(tmp_path)
    flags = ("--show-sql",) if show_sql else ()

    process = _run(project, "migrate", "--dry-run", *flags, tty=(True, True))

    assert process.returncode == 0, process.stderr
    output = process.stdout + process.stderr
    assert "DBLIFT COMMAND: MIGRATE" not in output
    assert "DBLIFT DATABASE MIGRATION LOG" not in output
    first_lines = _opening(process)
    assert "DRY RUN" in first_lines
    assert "app.db" in first_lines
    assert "would be applied" in output.lower()
    assert ("CREATE TABLE items (id INTEGER PRIMARY KEY)" in output) == show_sql
    assert not _table_exists(project)


def test_interactive_apply_uses_one_result_and_keeps_file_logging(tmp_path: Path) -> None:
    project = _project(tmp_path)
    process = _run(project, "migrate", tty=(True, True))

    assert process.returncode == 0, process.stderr
    output = process.stdout + process.stderr
    assert "DBLIFT COMMAND: MIGRATE" not in output
    assert "DBLIFT DATABASE MIGRATION LOG" not in output
    assert "Command MIGRATE completed successfully" not in output
    assert "Successfully applied migration V1__create_items.sql" not in output
    assert "app.db" in _opening(process)
    assert "applied" in output.lower()
    logs = "\n".join(log.read_text() for log in (project / "logs").glob("*.log"))
    assert "DBLIFT COMMAND: MIGRATE" in logs
    assert "Command MIGRATE completed successfully" in logs
    assert "Successfully applied migration V1__create_items.sql" in logs
    assert _table_exists(project)


def test_interactive_initialized_noop_has_one_line(tmp_path: Path) -> None:
    project = _project(tmp_path)
    setup = _run(project, "migrate")
    assert setup.returncode == 0, setup.stderr

    process = _run(project, "migrate", tty=(True, True))

    assert process.returncode == 0, process.stderr
    lines = [line for line in (process.stdout + process.stderr).splitlines() if line.strip()]
    assert len(lines) == 1, lines
    assert "app.db" in lines[0]
    assert "no pending migrations" in lines[0].lower()


def test_interactive_migrate_preserves_warnings_and_errors(tmp_path: Path) -> None:
    project = _project(tmp_path, "DROP TABLE missing_items;\n")
    preview = _run(project, "migrate", "--dry-run", tty=(True, True))
    assert preview.returncode == 0, preview.stderr
    assert "WARNING:" in preview.stderr
    assert "drop-table" in preview.stderr

    failure = _run(project, "migrate", tty=(True, True))
    assert failure.returncode == 1
    assert "no such table: missing_items" in failure.stderr


@pytest.mark.parametrize(
    "tty, ci, flags",
    [
        ((False, True), False, ()),
        ((True, False), False, ()),
        ((True, True), True, ()),
        ((True, True), False, ("--quiet",)),
        ((True, True), False, ("--log-level", "debug")),
    ],
    ids=["redirect-stdout", "redirect-stderr", "ci", "quiet", "debug"],
)
def test_explicit_output_modes_keep_existing_migrate_banner(
    tmp_path: Path, tty: tuple[bool, bool], ci: bool, flags: tuple[str, ...]
) -> None:
    process = _run(_project(tmp_path), "migrate", *flags, tty=tty, ci=ci)

    assert process.returncode == 0, process.stderr
    assert "DBLIFT COMMAND: MIGRATE" in process.stdout
    assert "Command MIGRATE completed successfully" in process.stdout


def test_text_migrate_success_has_one_header_footer_and_applies_sql(tmp_path: Path) -> None:
    project = _project(tmp_path)

    process = _run(project, "migrate")

    assert process.returncode == 0, process.stderr
    assert process.stdout.count("DBLIFT COMMAND: MIGRATE") == 1
    assert process.stdout.count("Command MIGRATE completed successfully") == 1
    assert process.stderr.count("Successfully applied migration V1__create_items.sql") == 1
    assert _table_exists(project)


@pytest.mark.parametrize("tty", [(False, False), (True, True)], ids=["redirected", "interactive"])
def test_json_migrate_success_has_one_payload_and_applies_sql(
    tmp_path: Path, tty: tuple[bool, bool]
) -> None:
    project = _project(tmp_path)

    process = _run(project, "migrate", "--format", "json", tty=tty)

    assert process.returncode == 0, process.stderr
    payload = _payload(process)
    assert payload["success"] is True
    assert payload["dry_run"] is False
    assert payload["current_schema_version"] == "1"
    assert payload["migrations_applied"] == ["1"]
    assert "Command MIGRATE completed successfully" not in process.stdout
    assert _table_exists(project)


def test_empty_text_and_json_migrate_keep_success_and_one_completion(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / "migrations" / "V1__create_items.sql").unlink()

    text = _run(project, "migrate")
    machine = _run(project, "migrate", "--format", "json")

    assert text.returncode == machine.returncode == 0
    assert text.stdout.count("No pending migrations found") == 1
    assert text.stdout.count("Command MIGRATE completed successfully") == 1
    assert machine.stderr.count("No pending migrations found") == 1
    payload = _payload(machine)
    assert payload["success"] is True
    assert payload["migrations"] == payload["migrations_applied"] == []
    assert not _table_exists(project)


def test_dry_run_warning_and_sql_stay_visible_without_database_effect(tmp_path: Path) -> None:
    project = _project(tmp_path, "DROP TABLE items;\n")

    process = _run(project, "migrate", "--dry-run", "--show-sql")

    assert process.returncode == 0, process.stderr
    assert process.stdout.count("Dry run — 1 migration(s) would be applied") == 1
    assert process.stdout.count("Command MIGRATE completed successfully") == 1
    assert process.stderr.count("V1__create_items.sql [UNSAFE]") == 1
    assert "WARNING:" in process.stderr
    assert "drop-table" in process.stderr
    assert process.stderr.count("SQL Statements:") == 1
    assert process.stderr.count("-- V1__create_items.sql") == 1
    assert "\nDROP TABLE items\n" in process.stderr.split("SQL Statements:", 1)[1]
    assert not _table_exists(project)


def test_json_dry_run_show_sql_has_one_payload_and_no_effect(tmp_path: Path) -> None:
    project = _project(tmp_path)

    process = _run(project, "migrate", "--dry-run", "--show-sql", "--format", "json")

    assert process.returncode == 0, process.stderr
    payload = _payload(process)
    assert payload["success"] is True
    assert payload["dry_run"] is True
    assert payload["dry_run_count"] == 1
    assert payload["migrations_applied"] == []
    assert payload["show_sql"] is True
    assert payload["sql"][0]["statements"] == ["CREATE TABLE items (id INTEGER PRIMARY KEY)"]
    assert process.stderr.count("DRY RUN: Would execute the following migrations:") == 1
    assert not _table_exists(project)


def test_real_show_sql_and_undo_keep_one_completion_each(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / "migrations" / "U1__drop_items.sql").write_text(
        "DROP TABLE items;\n", encoding="utf-8"
    )

    migrated = _run(project, "migrate", "--show-sql")
    assert migrated.returncode == 0, migrated.stderr
    assert migrated.stdout.count("Command MIGRATE completed successfully") == 1
    assert migrated.stderr.count("SQL Statements:") == 1
    assert migrated.stderr.count("CREATE TABLE items (id INTEGER PRIMARY KEY)") == 1
    assert _table_exists(project)

    undone = _run(project, "undo", "--show-sql")
    assert undone.returncode == 0, undone.stderr
    assert undone.stdout.count("DBLIFT COMMAND: UNDO") == 1
    assert undone.stdout.count("Command UNDO completed successfully") == 1
    assert undone.stderr.count("Successfully undone migration V1__create_items.sql") == 1
    assert undone.stderr.count("DROP TABLE items") == 1
    assert not _table_exists(project)


def test_undo_preview_retains_target_and_show_sql_alone_rolls_back(tmp_path: Path) -> None:
    project = _project(tmp_path)
    scripts = project / "migrations"
    (scripts / "V2__create_extra.sql").write_text("CREATE TABLE extra (id INTEGER);\n")
    (scripts / "U2__drop_extra.sql").write_text("DROP TABLE extra;\n")
    assert _run(project, "migrate").returncode == 0

    preview = _run(project, "undo", "--target-version", "1", "--dry-run", "--show-sql")
    assert preview.returncode == 0, preview.stderr
    assert "DROP TABLE extra" in preview.stdout + preview.stderr

    with sqlite3.connect(project / "app.db") as database:
        assert database.execute("SELECT * FROM extra").fetchall() == []

    rollback = _run(project, "undo", "--target-version", "1", "--show-sql")
    assert rollback.returncode == 0, rollback.stderr
    assert "DROP TABLE extra" in rollback.stdout + rollback.stderr

    with sqlite3.connect(project / "app.db") as database:
        with pytest.raises(sqlite3.OperationalError, match="no such table: extra"):
            database.execute("SELECT * FROM extra")
    assert _table_exists(project)


def test_interactive_info_hints_when_default_migrations_directory_is_missing(tmp_path: Path):
    process = _run(tmp_path, "info", tty=(True, True), setup_args=("--db-url", "sqlite:///app.db"))

    assert process.returncode == 1
    assert "Hint:" in process.stderr
    assert "--scripts" in process.stderr


@pytest.mark.parametrize("machine", [False, True], ids=["redirected", "json"])
@pytest.mark.parametrize("case", ["missing-url", "default-directory", "explicit-directory"])
def test_info_setup_errors_preserve_automation_output(
    tmp_path: Path, machine: bool, case: str
) -> None:
    options = ("--format", "json") if machine else ()
    setup_args = () if case == "missing-url" else ("--db-url", "sqlite:///app.db")
    if case == "explicit-directory":
        setup_args += ("--scripts", "absent")

    process = _run(tmp_path, "info", *options, tty=(machine, machine), setup_args=setup_args)
    if case == "missing-url":
        assert process.returncode == 1
        error = "Error: Database URL is required"
        assert process.stdout == ""
    elif case == "default-directory":
        assert process.returncode == 1
        message = "Info operation failed: Migration scripts directory not found: migrations"
        error = f"ERROR: {message}"
        if machine:
            assert _payload(process)["error"] == message
    else:
        assert process.returncode == 2
        error = "-c: error: Migration scripts directory not found: absent"
        assert process.stdout == ""

    stderr = re.sub(r"\x1b\[[0-9;]*m", "", process.stderr)
    assert stderr.endswith(f"{error}\n")
    assert "Hint:" not in stderr
    if case == "missing-url":
        assert process.stderr == f"{error}\n"


@pytest.mark.parametrize(
    "options, error, shows_hint",
    [
        ({}, "missing", True),
        ({"quiet": True}, "missing", False),
        ({"format": "json"}, "missing", False),
        ({}, "unrelated", False),
        ({}, None, False),
    ],
    ids=["missing-scripts", "quiet", "json", "unrelated", "no-result"],
)
def test_show_directory_hint(monkeypatch, capsys, options, error, shows_hint):
    from dblift.cli.presentation import show_directory_hint
    from dblift.core.logger.results import OperationResult

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    messages = {
        "missing": "Info operation failed: Migration scripts directory not found: migrations",
        "unrelated": "Database connection failed",
    }
    result = OperationResult(success=False, error_message=messages[error]) if error else None

    show_directory_hint(Namespace(**options), result)

    stderr = capsys.readouterr().err
    if shows_hint:
        assert "project directory" in stderr
        assert "--scripts PATH" in stderr
    else:
        assert stderr == ""


def test_invalid_database_url_keeps_its_own_error(tmp_path: Path) -> None:
    (tmp_path / "dblift.yaml").write_text(
        'database:\n  url: "Database configuration is required"\n'
    )
    process = _run(tmp_path, "info", tty=(True, True), setup_args=())
    assert process.returncode == 1
    assert "Unsupported database type" in process.stderr
    assert "Hint:" not in process.stderr


def test_show_query_results_renders_one_table_without_show_sql(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        "CREATE TABLE items (id INTEGER PRIMARY KEY);\n"
        "INSERT INTO items VALUES (7);\n"
        "SELECT id FROM items;\n",
    )

    process = _run(project, "migrate", "--show-query-results")

    assert process.returncode == 0, process.stderr
    assert process.stdout.count("Command MIGRATE completed successfully") == 1
    assert len(re.findall(r"│\s*7\s*│", process.stderr)) == 1
    assert "SQL Statements:" not in process.stderr
    assert _table_exists(project)


def test_json_query_and_callback_results_keep_one_table_each(tmp_path: Path) -> None:
    project = _project(
        tmp_path,
        "CREATE TABLE items (id INTEGER PRIMARY KEY);\n"
        "INSERT INTO items VALUES (7);\nSELECT id FROM items;\n",
    )
    (project / "migrations" / "beforeMigrate__query.sql").write_text(
        "SELECT 11 AS callback_value;", encoding="utf-8"
    )

    process = _run(project, "migrate", "--show-query-results", "--format", "json")

    assert process.returncode == 0, process.stderr
    payload = _payload(process)
    assert payload["success"] is True
    assert payload["migrations_applied"] == ["1"]
    assert len(re.findall(r"│\s*7\s*│", process.stderr)) == 1
    assert len(re.findall(r"│\s*11\s*│", process.stderr)) == 1
    assert process.stderr.count("Query executed successfully, 1 rows returned") == 1
    assert "SQL Statements:" not in process.stderr
    assert _table_exists(project)


@pytest.mark.parametrize("fail_second", [False, True], ids=["success", "second-fails"])
def test_cli_progress_counts_only_completed_scripts(tmp_path: Path, fail_second: bool) -> None:
    project = _project(tmp_path)
    (project / "migrations" / "V2__insert.sql").write_text(
        "INSERT INTO absent VALUES (7);" if fail_second else "INSERT INTO items VALUES (7);",
        encoding="utf-8",
    )
    (project / "migrations" / "V3__last.sql").write_text(
        "INSERT INTO items VALUES (8);", encoding="utf-8"
    )

    process = _run(project, "migrate", track_progress=True)

    assert process.returncode == (1 if fail_second else 0), process.stderr
    assert json.loads((project / "progress.json").read_text()) == [
        {"total": 3, "completed": 1 if fail_second else 3}
    ]
    assert (
        process.stdout.count(
            "Command MIGRATE failed" if fail_second else "Command MIGRATE completed successfully"
        )
        == 1
    )
    assert _history_outcomes(project) == (
        [("1", 1), ("2", 0)] if fail_second else [("1", 1), ("2", 1), ("3", 1)]
    )


@pytest.mark.parametrize("raw_executor", [False, True], ids=["api", "raw-executor"])
def test_batched_client_events_do_not_delay_explicit_logger_progress(
    tmp_path: Path, raw_executor: bool, capsys
) -> None:
    from unittest.mock import patch

    from rich.progress import Progress
    from sqlalchemy import create_engine

    from dblift.api import DBLiftClient
    from dblift.core.logger import ConsoleLog

    project = _project(tmp_path, "CREATE TABLE items (id INTEGER PRIMARY KEY); SELECT 7 AS value;")
    engine = create_engine("sqlite:///:memory:")
    completed = []
    original_exit = Progress.__exit__

    def record_exit(progress, *args):
        completed.extend((task.total, task.completed) for task in progress.tasks)
        return original_exit(progress, *args)

    with patch.object(Progress, "__exit__", record_exit):
        with DBLiftClient.from_sqlalchemy(
            engine, migrations_dir=project / "migrations", logger=ConsoleLog("host")
        ) as client:
            client.events.start_batch()
            result = (
                client.executor.migrate(project / "migrations", show_query_results=True)
                if raw_executor
                else client.migrate(show_query_results=True)
            )
            assert result.success
            assert completed == [(1, 1)]
            client.events.stop_batch()
    engine.dispose()
    assert len(re.findall(r"│\s*7\s*│", capsys.readouterr().err)) == 1


def test_cli_presentation_restores_nested_binding_after_preflight_failure(tmp_path: Path) -> None:
    from sqlalchemy import create_engine

    from dblift.api import DBLiftClient
    from dblift.cli.presentation import command_presentation
    from dblift.core.migration.commands.base_command import PreflightConnectionError

    engine = create_engine("sqlite:///:memory:")
    with DBLiftClient.from_sqlalchemy(engine, migrations_dir=tmp_path) as client:
        execution = client.executor.execution_engine
        assert "_presentation" not in vars(execution)
        with command_presentation(client):
            outer = execution._presentation
            with pytest.raises(PreflightConnectionError, match="unavailable"):
                with command_presentation(client):
                    assert execution._presentation is not outer
                    raise PreflightConnectionError("unavailable")
            assert execution._presentation is outer
        assert "_presentation" not in vars(execution)
        assert client.migrate().success
    engine.dispose()


@pytest.mark.parametrize(
    ("statement", "sql_preview"),
    [
        ("INSERT INTO absent VALUES (7)", "INSERT INTO absent"),
        ("SELECT id FROM absent", "SELECT id"),
    ],
    ids=["write", "query"],
)
def test_execution_failure_text_keeps_error_and_failed_footer(
    tmp_path: Path, statement: str, sql_preview: str
) -> None:
    project = _project(
        tmp_path,
        f"CREATE TABLE items (id INTEGER PRIMARY KEY);\n{statement};\n",
    )

    process = _run(project, "migrate")

    assert process.returncode == 1
    assert process.stdout.count("Command MIGRATE failed") == 1
    assert "Failed to execute statement 2 in V1__create_items.sql" in process.stdout
    assert "no such table: absent" in process.stderr
    assert [line for line in process.stderr.splitlines() if line.startswith("ERROR: SQL:")] == [
        f"ERROR: SQL: {sql_preview}"
    ]
    assert "Command MIGRATE completed successfully" not in process.stdout
    assert _history_outcomes(project) == [("1", 0)]
    assert not _table_exists(project)


@pytest.mark.parametrize(
    ("statement", "sql_preview"),
    [
        ("INSERT INTO absent VALUES (7)", "INSERT INTO absent"),
        ("SELECT id FROM absent", "SELECT id"),
    ],
    ids=["write", "query"],
)
def test_execution_failure_json_has_one_error_payload(
    tmp_path: Path, statement: str, sql_preview: str
) -> None:
    project = _project(
        tmp_path,
        f"CREATE TABLE items (id INTEGER PRIMARY KEY);\n{statement};\n",
    )

    process = _run(project, "migrate", "--format", "json")

    assert process.returncode == 1
    payload = _payload(process)
    assert payload["success"] is False
    assert "no such table: absent" in payload["error"]
    assert payload["migrations_applied"] == []
    assert [line for line in process.stderr.splitlines() if line.startswith("ERROR: SQL:")] == [
        f"ERROR: SQL: {sql_preview}"
    ]
    assert "Command MIGRATE failed" not in process.stdout
    assert _history_outcomes(project) == [("1", 0)]
    assert not _table_exists(project)


def test_failed_callback_keeps_one_sql_preview_and_error_cause(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / "migrations" / "beforeMigrate__fail.sql").write_text(
        "SELECT id FROM absent;\n", encoding="utf-8"
    )

    process = _run(project, "migrate")

    assert process.returncode == 1
    assert process.stdout.count("Command MIGRATE failed") == 1
    assert "Callback beforeMigrate__fail.sql failed" in process.stdout
    assert "Error executing query: no such table: absent" in process.stderr
    assert [line for line in process.stderr.splitlines() if line.startswith("ERROR: SQL:")] == [
        "ERROR: SQL: SELECT id"
    ]
    assert not _table_exists(project)


def test_callback_without_execution_service_keeps_sql_preview() -> None:
    from dblift.core.migration.executor.execution_engine import ExecutionEngine
    from dblift.core.migration.sql.statement_reader import StatementReader
    from tests.unit._migration_factory import make_migration

    provider = MagicMock()
    provider.execute_query.side_effect = sqlite3.OperationalError("no such table: absent")
    log = MagicMock()
    analyzer = StatementReader("sqlite", logger=log, analysis_mode="execution")
    engine = ExecutionEngine(provider, analyzer, log, sql_execution_service=None)
    callback = make_migration(
        script_name="beforeMigrate__fail.sql", content="SELECT id FROM absent", dialect="sqlite"
    )

    with pytest.raises(sqlite3.OperationalError, match="no such table: absent"):
        engine.execute_callback(callback)

    log.error.assert_any_call("Error executing callback SQL statement: no such table: absent")
    assert [call.args[0] for call in log.error.call_args_list].count("SQL: SELECT id") == 1
    provider.execute_query.assert_called_once_with("SELECT id FROM absent")


def test_info_json_pending_and_applied_statuses(tmp_path: Path) -> None:
    project = _project(tmp_path)

    before = _run(project, "info", "--format", "json")
    migrated = _run(project, "migrate")
    after = _run(project, "info", "--format", "json")

    assert before.returncode == migrated.returncode == after.returncode == 0
    pending = _payload(before)
    applied = _payload(after)
    assert pending["success"] is applied["success"] is True
    assert pending["current_schema_version"] is None
    assert applied["current_schema_version"] == "1"
    assert [row["status"] for row in pending["migrations"]] == ["PENDING"]
    assert [row["status"] for row in applied["migrations"]] == ["SUCCESS"]


def test_info_text_keeps_pending_table_and_one_footer(tmp_path: Path) -> None:
    project = _project(tmp_path)

    process = _run(project, "info")

    assert process.returncode == 0, process.stderr
    assert process.stdout.count("DBLIFT COMMAND: INFO") == 1
    assert process.stdout.count("Command INFO completed successfully") == 1
    assert process.stdout.count("Total migrations: 1") == 1
    assert "Pending" in process.stdout
    assert "V1__create_items.sql" not in process.stderr
    assert process.stderr.count("Pending Migrations: 1") == 1


def test_existing_render_helpers_and_logger_exports_keep_their_identity() -> None:
    from dblift.core import logger
    from dblift.core.logger import log, results
    from dblift.core.logger.formatters.formatter import OutputFormatter
    from dblift.core.logger.formatters.htmlformatter import HtmlFormatter
    from dblift.core.migration.commands.base_command import _props_text, _render_main_header_panel

    assert logger.Log is log.Log
    assert logger.NullLog is log.NullLog
    assert logger.MigrateResult is results.MigrateResult
    assert logger.OutputFormatter is OutputFormatter
    assert logger.JsonFormatter is log.JsonFormatter
    assert logger.HtmlFormatter is HtmlFormatter
    assert _props_text("Schema: main").plain == "Schema: main"
    rendered = _render_main_header_panel("DBLIFT DATABASE MIGRATION LOG\nSchema: main")
    assert rendered.count("DBLIFT DATABASE MIGRATION LOG") == 1
    assert "Schema: main" in rendered
