import argparse

import pytest

from dblift.cli._parser_setup import create_parser


def test_root_help_shows_first_migration_workflow_before_options(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "80")
    with pytest.raises(SystemExit) as exit_info:
        create_parser().parse_args(["--help"])
    assert exit_info.value.code == 0

    expected = ["dblift info", "dblift migrate --dry-run --show-sql", "dblift migrate"]
    commands = []
    for line in capsys.readouterr().out.splitlines()[:20]:
        if line.strip() in {"options:", "optional arguments:"}:
            break
        command = line.partition("#")[0].strip()
        if command in expected:
            commands.append(command)

    assert commands == expected


def test_migrate_help_shows_sql_preview_without_applying_migrations(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "80")
    with pytest.raises(SystemExit) as exit_info:
        create_parser().parse_args(["migrate", "--help"])
    assert exit_info.value.code == 0

    help_text = " ".join(capsys.readouterr().out.split()).lower()
    assert "dblift migrate --dry-run --show-sql" in help_text
    assert "without applying migrations" in help_text or "applies nothing" in help_text


def test_undo_help_shows_safe_rollback_example_before_options(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "80")
    with pytest.raises(SystemExit) as exit_info:
        create_parser().parse_args(["undo", "--help"])
    assert exit_info.value.code == 0

    example = "dblift undo --target-version 1 --dry-run --show-sql"
    first_lines = capsys.readouterr().out.splitlines()[:20]
    assert example in [line.strip() for line in first_lines]
    guidance = " ".join(" ".join(first_lines).lower().split())
    assert "target version" in guidance
    assert "kept" in guidance or "retained" in guidance or "stays applied" in guidance
    assert "global --dry-run" in guidance
    assert "prevents execution" in guidance
    assert "--show-sql alone" in guidance
    assert "still" in guidance and "rollback" in guidance


def test_root_help_preserves_extension_usage_and_commands_without_help_text(monkeypatch, capsys):
    def register_extension(parser):
        parser.usage = "%(prog)s --tenant NAME COMMAND"
        subparsers = next(
            action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
        )
        subparsers.add_parser("team-sync", aliases=["tsync"])

    monkeypatch.setattr("dblift.cli.extensions.load_command_extensions", register_extension)
    with pytest.raises(SystemExit) as exit_info:
        create_parser().parse_args(["--help"])
    assert exit_info.value.code == 0

    help_text = capsys.readouterr().out
    assert "--tenant NAME COMMAND" in help_text
    assert "team-sync" in help_text
    assert "tsync" in help_text
