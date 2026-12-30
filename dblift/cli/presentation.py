"""Compose CLI presentation without making library operations depend on the CLI."""

import os
import re
import sys
from argparse import Namespace
from contextlib import contextmanager
from dataclasses import fields
from pathlib import Path
from typing import Iterator

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from dblift.cli._output import CommandOutput, from_args
from dblift.config.database_config import BaseDatabaseConfig
from dblift.config.dblift_config import DbliftConfig
from dblift.core.logger.results import OperationResult
from dblift.core.migration.ui.command_presentation import CommandPresentation

SCRIPTS_HINT = "Run from the project directory containing migrations/ or specify --scripts PATH."


def _interactive_terminal() -> bool:
    return sys.stdout.isatty() and sys.stderr.isatty() and "CI" not in os.environ


def setup_hint(args: Namespace, hint: str) -> str:
    """Return a terminal-only suffix for a CLI setup error."""
    if not _interactive_terminal() or from_args(args).is_machine_format:
        return ""
    if any(vars(args).get(option) for option in ("quiet", "log_level", "log_format")):
        return ""
    return f"\nHint: {hint}"


def show_directory_hint(args: Namespace, result: object) -> None:
    """Explain a migration command's missing-directory failure on the terminal."""
    if not isinstance(result, OperationResult):
        return
    if re.match(
        r"(?:\w+ operation failed: )?(?:Migration|Additional) scripts directory not found: ",
        result.error_message or "",
    ):
        hint = setup_hint(args, SCRIPTS_HINT)
        if hint:
            sys.stderr.write(hint.lstrip("\n") + "\n")


def start_interactive_output(
    commands: list[str],
    args: Namespace,
    config: DbliftConfig,
    output: CommandOutput,
    *,
    licensed_banner: bool,
) -> bool:
    """Identify a single, unfiltered human operation on an interactive terminal."""
    if commands not in (["info"], ["migrate"]) or output.is_machine_format:
        return False
    if not _interactive_terminal():
        return False
    detailed_options = (
        "quiet",
        "no_progress",
        "log_level",
        "log_format",
        "validate_only",
        "mark_as_executed",
        "target_version",
        "versions",
        "exclude_versions",
        "tags",
        "exclude_tags",
    )
    if any(vars(args).get(option) for option in detailed_options):
        return False
    if config.log_level or str(config.logging.level).lower() != "info":
        return False

    target = _target_label(config)
    if not target:
        return False
    mode = "INFO" if commands == ["info"] else "DRY RUN" if args.dry_run else "MIGRATE"
    # A clean migrate has one status event. Join it to its target without buffering any output.
    end = " — " if mode == "MIGRATE" and not licensed_banner else "\n"
    sys.stderr.write(f"{mode} · {target}{end}")
    sys.stderr.flush()
    return True


def _target_label(config: DbliftConfig) -> str:
    db = config.database
    if any((db.extra_params, db.properties, db.options, db.session_variables)):
        return ""
    # A plugin-specific locator can select a different instance, service or account.
    common = {field.name for field in fields(BaseDatabaseConfig)} | {"path"}
    values = vars(db)
    if any(values[key] for key in values.keys() - common):
        return ""
    path = values.get("path")
    if db.url and not _url_matches_target(db, path):
        return ""
    if path:
        target = _file_target(path, db.database)
        if not target:
            return ""
    elif db.host and db.database:
        host = f"{db.host}:{db.port}" if db.port else db.host
        target = f"{host}/{db.database}"
    else:
        return ""
    # Opaque DSNs can contain credentials or connection options. Only display identifiers.
    parts = [str(part) for part in (db.type, target, db.schema) if part]
    if any(not re.fullmatch(r"[\w ./\\:-]+", part) or "://" in part for part in parts):
        return ""
    schema = f" (schema {db.schema})" if db.schema else ""
    return f"{db.type} {target}{schema}"


def _url_matches_target(db: BaseDatabaseConfig, path: str | None) -> bool:
    """An explicit URL can omit or override components supplied in separate fields."""
    try:
        url = make_url(db.url)
    except (ArgumentError, ValueError):
        return False
    target = (None, None, path) if path else (db.host, db.port, db.database)
    return not url.query and (url.host, url.port, url.database) == target


def _file_target(path: str, database: str | None) -> str:
    """Show the file only when all configured names agree on a local path."""
    if (database and path != database) or (":" in path and path != ":memory:"):
        return ""
    location = Path(path)
    return str(
        location.relative_to(Path.cwd()) if location.is_relative_to(Path.cwd()) else location
    )


@contextmanager
def command_presentation(client: object, *, compact: bool = False) -> Iterator[None]:
    """Bind this operation's adapter and restore it on every return or exception."""
    engine = getattr(getattr(client, "executor", None), "execution_engine", None)
    if engine is None:
        yield
        return
    previous = vars(engine).get("_presentation")
    was_bound = "_presentation" in vars(engine)
    engine._presentation = CommandPresentation()
    engine._presentation.compact = compact
    try:
        yield
    finally:
        if was_bound:
            engine._presentation = previous
        else:
            del engine._presentation
