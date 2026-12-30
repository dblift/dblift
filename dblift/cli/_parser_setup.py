"""Parser setup functions for the dblift CLI.

Extracted from cli/main.py to reduce file size.
Contains the 7 argparse configuration functions.
"""

import argparse
import io
import sys
from importlib import import_module
from typing import Any, Dict, List, Optional, Tuple, cast

from dblift.cli._help import ROOT_DESCRIPTION, HelpParser
from dblift.cli.db_utils import setup_db_utils_parser
from dblift.core.constants import DBLIFT_SCHEMA_SNAPSHOTS_TABLE, DEFAULT_HISTORY_TABLE


def _native_dialect_choices() -> List[str]:
    """Sorted native dialect names from the plugin registry (ADR-26 E5).

    Replaces the hardcoded ``--dialect`` choices list so the CLI surface
    tracks the registered plugins automatically — dropping a plugin folder
    adds its dialect here with no string literal in framework code.
    """
    # Route through ``api.*`` (not ``dblift.db.provider_registry`` directly): cli/ is
    # banned from importing the registry by .flake8 banned-modules (I251).
    from dblift.api._cli_support import ProviderRegistry

    return sorted(
        p.name
        for p in ProviderRegistry.list_plugins()
        if ProviderRegistry.is_native_dialect(p.name)
    )


def _lintable_dialect_choices() -> List[str]:
    """The native dialects ``validate-sql`` can read offline: those whose quirks give a
    ``lint_placeholder_url`` (the configuration a lint-only run needs)."""
    from dblift.api._cli_support import ProviderRegistry

    return [
        name
        for name in _native_dialect_choices()
        if ProviderRegistry.get_quirks(name).lint_placeholder_url
    ]


def parse_with_selective_errors(
    parser: argparse.ArgumentParser,
) -> Tuple[Optional[argparse.Namespace], List[str], bool]:
    """
    Parse arguments, capturing stderr and filtering out only "unrecognized arguments" messages.
    Other validation errors (invalid choices, missing required args, etc.) are shown.

    Returns:
        tuple: (args, unknown_args, has_error) where has_error indicates a real validation error
    """
    # Capture stderr during parsing
    old_stderr = sys.stderr
    captured_stderr = io.StringIO()
    sys.stderr = captured_stderr

    args = None
    unknown_args: List[str] = []
    parse_exception = None

    try:
        args, unknown_args = parser.parse_known_args()
    except (argparse.ArgumentError, SystemExit, Exception) as e:
        parse_exception = e
    finally:
        sys.stderr = old_stderr

    # Get captured error messages
    error_output = captured_stderr.getvalue()

    # Filter stderr: only show messages that are NOT about unrecognized arguments
    if error_output:
        lines = error_output.strip().split("\n")
        filtered_lines = []

        for line in lines:
            # Skip lines about unrecognized arguments (these are expected in multi-command mode)
            if "unrecognized arguments:" in line.lower():
                continue
            # Skip usage lines that appear with unrecognized args errors
            if line.startswith("usage:") and any(
                "unrecognized arguments:" in ln.lower() for ln in lines
            ):
                continue
            # Show all other error messages (invalid choices, type errors, etc.)
            filtered_lines.append(line)

        # Print filtered errors
        if filtered_lines:
            print("\n".join(filtered_lines), file=sys.stderr)
            return args, unknown_args, True  # Has real validation error

    # If there was a parse exception but no error output, it might be a silent error
    if parse_exception and not error_output:
        return args, unknown_args, True

    return args, unknown_args, False  # No validation errors


def _make_history_table_parent() -> argparse.ArgumentParser:
    """Parent parser for the ``--table`` history-table override.

    Inherited by migrate, undo, clean, validate, info, diff, repair,
    import-flyway, and baseline. Defining it once via ``parents=[...]``
    makes the duplication visible to the type-checker and removes the
    ``for subparser in [...]`` loop that used to add it imperatively.
    """
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument(
        "--table",
        dest="table_name",
        help=f"Custom schema history table name (default: {DEFAULT_HISTORY_TABLE})",
    )
    return p


def collect_option_strings(parser: argparse.ArgumentParser) -> "set[str]":
    """Every option string the parser accepts, walking root and subcommands.

    Which flags exist depends on what is installed, so callers that need to
    know whether a flag is really reachable must ask the built parser rather
    than assume. Used to decide where to emit a registry flag, and by
    ``dblift config --list`` to avoid advertising one that is not there.
    """
    found: "set[str]" = set()

    def _collect(p: argparse.ArgumentParser) -> None:
        for action in p._actions:
            found.update(action.option_strings)
            choices = getattr(action, "choices", None)
            if isinstance(choices, dict):
                for sub in choices.values():
                    if isinstance(sub, argparse.ArgumentParser):
                        _collect(sub)

    _collect(parser)
    return found


def _add_registry_flags(parser: argparse.ArgumentParser) -> None:
    """Emit a --flag for every registry property that lacks one.

    Skips properties that are cli_exempt, nested (database.*), or
    already covered by a legacy flag recorded in cli_aliases. Ensures any NEW
    persistent property added to the registry automatically gets a CLI flag,
    so the CLI surface can never silently drift from config/env again.
    """
    from dblift.config.property_registry import PROPERTY_REGISTRY

    deferred_specs = {"max_snapshots", "snapshot_table"}

    # Collect option strings across the WHOLE tree (root + every subparser), not
    # just the root parser. Many registry properties (e.g. --tags,
    # --target-version, --snapshot-table) intentionally live only on specific
    # subcommands; a root-only ``existing`` set would treat them as missing and
    # emit a duplicate root flag, colliding with the subparser dest. This helper
    # therefore runs AFTER subparsers are registered so the tree walk sees them.
    existing = collect_option_strings(parser)
    for spec in PROPERTY_REGISTRY:
        if spec.cli_exempt or "." in spec.name:
            continue
        if spec.name in deferred_specs:
            continue
        if spec.cli_aliases:
            continue  # legacy flag (e.g. --table, --strict) already provides the surface
        if spec.cli in existing:
            continue
        if spec.type == "bool":
            parser.add_argument(
                spec.cli, dest=spec.name, action="store_true", default=None, help=spec.help
            )
        elif spec.type == "int":
            parser.add_argument(spec.cli, dest=spec.name, type=int, default=None, help=spec.help)
        elif spec.type == "float":
            parser.add_argument(spec.cli, dest=spec.name, type=float, default=None, help=spec.help)
        else:
            parser.add_argument(spec.cli, dest=spec.name, default=None, help=spec.help)


def _make_snapshot_table_parent() -> argparse.ArgumentParser:
    """Parent parser for explicit snapshot storage commands."""
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument(
        "--snapshot-table",
        dest="snapshot_table",
        help=f"Custom schema snapshot table name (default: {DBLIFT_SCHEMA_SNAPSHOTS_TABLE})",
    )
    return p


def _make_strict_parent() -> argparse.ArgumentParser:
    """Parent parser for the ``--strict`` flag (not exposed by import-flyway)."""
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument(
        "--strict",
        dest="strict_mode",
        action="store_true",
        default=None,
        help="Enable strict mode - fail if any previously applied migration is missing "
        "and require migrations to be applied in strict version order",
    )
    return p


def _make_filter_parent() -> argparse.ArgumentParser:
    """Parent parser for tag/version/placeholder filters.

    Inherited by migrate, undo, validate, info, diff.
    """
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--tags", help="Execute migrations with specified tags (comma-separated list)")
    p.add_argument(
        "--exclude-tags", help="Skip migrations with specified tags (comma-separated list)"
    )
    p.add_argument("--versions", help="Execute only specific versions (comma-separated list)")
    p.add_argument("--exclude-versions", help="Skip specific versions (comma-separated list)")
    _add_placeholders_option(p)
    return p


def _add_analysis_mode_option(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--analysis-mode",
        choices=["full", "execution"],
        default="full",
        help=(
            "full (default) reads each statement to track objects, classify it and keep "
            "its safeguards; execution only splits and runs the SQL and skips that "
            "analysis. full needs sqlglot: install dblift[analysis]"
        ),
    )


def _add_placeholders_option(p: argparse.ArgumentParser) -> None:
    """Add ``--placeholders``, shared by the filter parent and ``validate-sql``."""
    p.add_argument(
        "--placeholders",
        nargs="+",
        action="append",
        help="SQL placeholders for variable substitution in migration scripts. "
        "Format: key1=value1,key2=value2 or key1=value1 key2=value2. "
        "Can be repeated: --placeholders k1=v1 --placeholders k2=v2",
    )


# NOTE: ``--target-version`` is intentionally NOT extracted into a parent
# parser. Its help text is genuinely command-specific (migrate / undo /
# validate / info each describe a different intent) and unifying it would
# degrade `--help` output. Each subparser adds it explicitly in
# ``_add_diff_and_target_options`` so the user-facing string stays
# accurate. See Bugbot review on PR-09.


def _add_baseline_options(baseline_parser: argparse.ArgumentParser) -> None:
    """Configure arguments specific to the baseline command.

    ``--table`` is inherited via the history-table parent parser in
    :func:`create_parser`; this function now only adds baseline-exclusive
    flags.
    """
    # Note: no ``--version`` alias here. ``cli/main.py`` classifies ``--version``
    # as a global-only arg and intercepts it before subparsers see it — the
    # top-level ``--version`` flag prints the tool version and exits. Adding
    # ``--version`` here would be silently dead: ``dblift baseline --version
    # 1.0.0`` would print the dblift version instead of baselining.
    baseline_parser.add_argument(
        "--baseline-version",
        dest="baseline_version",
        help="Version to baseline the database at",
        required=True,
    )
    baseline_parser.add_argument(
        "--baseline-description", help="Description for the baseline version"
    )


def _add_diff_and_target_options(
    migrate_parser: argparse.ArgumentParser,
    undo_parser: argparse.ArgumentParser,
    validate_parser: argparse.ArgumentParser,
    clean_parser: argparse.ArgumentParser,
    info_parser: argparse.ArgumentParser,
) -> None:
    """Configure migrate/undo/validate/clean/info subcommand-specific options.

    ``--target-version`` is added per-command (rather than via a shared
    parent parser) because each command has a meaningfully different
    help string for the same flag — bugbot review on PR-09 flagged that
    a shared parent loses this user-facing context. The shared
    declaration would save 3 lines but degrade ``--help`` output.
    """
    migrate_parser.add_argument("--target-version", help="Target version to migrate to")
    undo_parser.add_argument("--target-version", help="Target version to roll back to")
    validate_parser.add_argument("--target-version", help="Validate migrations up to this version")
    info_parser.add_argument(
        "--target-version",
        help="Label scripts above this version as Above target",
    )
    # Migrate specific options
    migrate_parser.add_argument(
        "--check-drift",
        action="store_true",
        default=None,
        help="Check the live schema against the stored snapshot before migration "
        "(requires a client supporting schema drift checks)",
    )
    migrate_parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Only validate migrations without applying them",
    )
    migrate_parser.add_argument(
        "--mark-as-executed",
        action="store_true",
        default=None,
        help=(
            "Mark migrations as executed without running them "
            "(for migration applied outside dblift)"
        ),
    )
    migrate_parser.add_argument(
        "--show-sql",
        action="store_true",
        help="Show SQL statements in command output and reports",
    )
    migrate_parser.add_argument(
        "--show-query-results",
        action="store_true",
        help="Show rows returned by SELECT statements in command output and reports",
    )
    for _analysing_parser in (migrate_parser, undo_parser, info_parser):
        _add_analysis_mode_option(_analysing_parser)
    undo_parser.add_argument(
        "--show-sql",
        action="store_true",
        help="Show SQL statements in command output and reports",
    )
    undo_parser.add_argument(
        "--show-query-results",
        action="store_true",
        help="Show rows returned by SELECT statements in command output and reports",
    )
    clean_parser.add_argument(
        "--show-query-results",
        action="store_true",
        help="Show rows returned by SELECT statements in command output and reports",
    )
    clean_parser.add_argument(
        "--clean-enabled",
        dest="clean_disabled",
        action="store_false",
        default=None,
        help="Allow destructive clean execution. Without this flag, clean is disabled by default.",
    )
    clean_parser.add_argument(
        "--clean-disabled",
        dest="clean_disabled",
        action="store_true",
        default=None,
        help="Disable destructive clean execution (default).",
    )


def _register_premium_stub_parsers(parser: argparse.ArgumentParser) -> None:
    """Add stub subparsers for paid commands with no registered extension.

    Must run AFTER ``load_command_extensions`` so real entry-point parsers
    always win: with the paid runtime installed the manifest entries are
    already in ``subparsers.choices`` and no stub is created. The stub
    swallows any arguments via ``REMAINDER`` (and disables ``-h``) so every
    invocation shape — ``dblift diff``, ``dblift diff --anything``,
    ``dblift diff --help`` — reaches the upsell message instead of an
    argparse usage error.
    """
    from dblift.cli.premium_manifest import premium_commands_missing_from

    subparser_actions = [
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    ]
    if not subparser_actions:
        return
    subparsers = subparser_actions[0]
    for cmd in premium_commands_missing_from(subparsers.choices):
        stub = subparsers.add_parser(
            cmd.name,
            help=f"{cmd.summary} [{cmd.edition}]",
            add_help=False,
        )
        stub.add_argument("stub_args", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)


def _register_default_validate_sql_parser(
    parser: argparse.ArgumentParser, db_parent: argparse.ArgumentParser
) -> None:
    """Add the built-in ``validate-sql`` parser unless an installed extension added one.

    Runs after ``load_command_extensions``: an extension that registers the
    name keeps it, exactly as with the stubs.
    """
    subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    if "validate-sql" in subparsers.choices:
        return
    command = subparsers.add_parser(
        "validate-sql",
        help="Check migration SQL files, without connecting, for statements that destroy "
        "data, break the deployed application or lock tables",
        parents=[db_parent],
    )
    command.add_argument(
        "--files",
        nargs="+",
        metavar="FILE",
        help="Check these files instead of the V and R scripts of the migration directories",
    )
    command.add_argument(
        "--dialect",
        choices=_lintable_dialect_choices(),
        help="SQL dialect to read the files in (default: the configured database type)",
    )
    command.add_argument(
        "--format",
        choices=["console", "json"],
        default="console",
        help="Output format (default: console)",
    )
    _add_placeholders_option(command)


def create_parser(
    exit_on_error: bool = True, suppress_errors: bool = False
) -> argparse.ArgumentParser:
    """Create and configure the argument parser for DBLift CLI."""
    # Shared parent for the 4 db-connection flags. It is attached both to the
    # root parser (so `dblift --db-url ... migrate` keeps working) and to the
    # migrate/info/validate/undo subparsers (so the flags are documented in
    # their --help output, not just the root's). ``default=argparse.SUPPRESS``
    # is required for that dual attachment: argparse's subparser dispatch
    # (``_SubParsersAction.__call__``) always parses the subcommand's
    # remaining args into a *fresh* namespace and then copies every one of its
    # dests onto the outer namespace — so a subparser-local default of ``None``
    # would silently overwrite a value already parsed at the root level
    # (e.g. `dblift --db-url X migrate` with no --db-url after "migrate").
    # SUPPRESS keeps the dest off the subnamespace entirely when the flag
    # isn't repeated after the subcommand, so the root-parsed value survives.
    #
    # Side effect: because this same parent is used on the root parser too,
    # ``database_url``/``database_username``/``database_password``/
    # ``database_schema`` may be entirely ABSENT from ``args`` (not merely
    # ``None``) for ANY subcommand — not just migrate/info/validate/undo —
    # whenever the flag isn't passed anywhere on the command line. Any new
    # code reading these must use ``hasattr``/``getattr(..., None)`` (as
    # ``cli/_config_helpers.py`` already does); a bare ``args.database_url``
    # will raise ``AttributeError`` when unset. See
    # tests/unit/cli/test_parser_invariants.py::
    # test_db_flags_absent_from_namespace_when_unset_for_non_db_subcommand.
    db_parent = argparse.ArgumentParser(add_help=False)
    db_parent.add_argument(
        "--db-url", dest="database_url", default=argparse.SUPPRESS, help="Database URL"
    )
    db_parent.add_argument(
        "--db-username",
        dest="database_username",
        default=argparse.SUPPRESS,
        help="Database username",
    )
    db_parent.add_argument(
        "--db-password",
        dest="database_password",
        default=argparse.SUPPRESS,
        help="Database password",
    )
    db_parent.add_argument(
        "--db-schema", dest="database_schema", default=argparse.SUPPRESS, help="Database schema"
    )
    parser_kwargs: Dict[str, Any] = {
        "description": ROOT_DESCRIPTION,
        "formatter_class": argparse.RawDescriptionHelpFormatter,
        "parents": [db_parent],
    }
    if not exit_on_error:
        parser_kwargs["exit_on_error"] = False
    parser = HelpParser(**parser_kwargs)
    parser.help_usage = "%(prog)s [options] COMMAND [command options]"
    parser._positionals.title = "Commands"
    if suppress_errors:

        def silent_error(message: str) -> None:
            pass

        parser.error = silent_error  # type: ignore[method-assign,assignment]
    parser.add_argument("--version", action="store_true", help="Show version and exit")
    parser.add_argument("--config", help="Path to config file")
    parser.add_argument(
        "--env",
        dest="env",
        metavar="NAME",
        help=(
            "Named environment from the config file's environments: section "
            "(overrides DBLIFT_ENV / resolve.branch_map selection)"
        ),
    )
    parser.add_argument(
        "--scripts",
        action="append",
        dest="scripts_list",
        help=(
            "Path to migration scripts directory (can be specified multiple "
            "times). Subdirectories are scanned by default; set "
            "migrations.recursive=false in YAML or pass --no-recursive to opt out."
        ),
    )
    # Allow CLI override of recursive scan for --scripts. A
    # ``None`` default means "defer to config"; explicit ``--recursive`` /
    # ``--no-recursive`` win over the config value and the hard-coded default.
    recursive_group = parser.add_mutually_exclusive_group()
    recursive_group.add_argument(
        "--recursive",
        dest="recursive_flag",
        action="store_const",
        const=True,
        default=None,
        help="Scan --scripts directory recursively (default; overrides config).",
    )
    recursive_group.add_argument(
        "--no-recursive",
        dest="recursive_flag",
        action="store_const",
        const=False,
        help=(
            "Do not scan --scripts subdirectories (overrides config). "
            "Equivalent to migrations.recursive=false in YAML."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=None,
        help="Preview migrations without applying them",
    )
    parser.add_argument(
        "--installed-by",
        dest="installed_by",
        help="Value recorded in the installed_by column (default: database username)",
    )
    # No defaults on --log-dir/--log-format, for the reason given at --log-level
    # below: a non-None default would always beat DBLIFT_LOG_DIR / DBLIFT_LOG_FORMAT
    # and the config file. No log file is written unless a directory or file is
    # requested; _configure_logging() falls back to "text" for the format.
    parser.add_argument(
        "--log-dir",
        default=None,
        help="Directory for log files (default: no log file is written)",
    )
    parser.add_argument(
        "--log-format", default=None, help="Log format (text, json, html; default: text)"
    )
    parser.add_argument(
        "--log-level",
        # No default here: a non-None default is indistinguishable from an
        # explicit choice once merged with config-file/env values (CLI > env >
        # file precedence), so it would always win and silently discard
        # DBLIFT_LOG_LEVEL / a config file's log_level. _configure_logging()
        # falls back to LogLevel.INFO when nothing sets a level.
        default=None,
        type=lambda value: {"warning": "warn"}.get(value.lower(), value.lower()),
        choices=["debug", "info", "warn", "error"],
        help="Log level (case-insensitive, 'warning' means warn; default: info)",
    )
    parser.add_argument("--log-file", help="Log file name")
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help=(
            "Suppress info/debug log lines on console; success "
            "(NOTICE), warnings, and errors still shown. File/JSON/HTML "
            "logs are unaffected."
        ),
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="Disable Rich progress bars and status spinners (useful in CI logs).",
    )
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser] = parser.add_subparsers(
        dest="command", required=False, parser_class=HelpParser
    )
    # Shared subparser parents — each declares a cohesive cluster of args
    # that several subcommands inherit via ``parents=[...]``. Defining
    # each option exactly once here eliminates the ``for subparser in [...]``
    # loops that used to imperatively add them, and makes the inheritance
    # visible to argparse (so no subparser can accidentally redefine one
    # of these dests — structurally enforced by
    # ``tests/unit/cli/test_parser_invariants.py``).
    _history = _make_history_table_parent()
    _strict = _make_strict_parent()
    _filter = _make_filter_parent()
    # Create all subcommand parsers
    migrate_parser = subparsers.add_parser(
        "migrate",
        help="Apply migrations",
        parents=[_history, _strict, _filter, db_parent],
    )
    info_parser = subparsers.add_parser(
        "info",
        help="Show migration information",
        parents=[_history, _strict, _filter, db_parent],
    )
    validate_parser = subparsers.add_parser(
        "validate",
        help="Validate migration scripts for consistency and, once applied, "
        "against history (SQL is not parsed)",
        parents=[_history, _strict, _filter, db_parent],
    )
    undo_parser = subparsers.add_parser(
        "undo",
        help="Rollback migrations",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_history, _strict, _filter, db_parent],
    )
    clean_parser = subparsers.add_parser(
        "clean",
        help="Clean database schema (requires --clean-enabled or clean_disabled: false)",
        parents=[_history, _strict],
    )
    baseline_parser = subparsers.add_parser(
        "baseline",
        help="Baseline an existing database",
        parents=[_history],
    )
    repair_parser = subparsers.add_parser(
        "repair",
        help="Repair the schema history table",
        parents=[_history, _strict],
    )
    import_flyway_parser = subparsers.add_parser(
        "import-flyway",
        help="Import Flyway schema history",
        parents=[_history],  # import-flyway intentionally does not expose --strict
    )
    import_flyway_parser.add_argument(
        "--flyway-table",
        default="flyway_schema_history",
        help="Source Flyway schema history table name (default: flyway_schema_history)",
    )
    # Configure arguments via extracted functions
    _add_baseline_options(baseline_parser)
    _add_diff_and_target_options(
        migrate_parser, undo_parser, validate_parser, clean_parser, info_parser
    )
    # info --format option (JSON output for scripting)
    info_parser.add_argument(
        "--format",
        choices=["table", "json"],
        default="table",
        help="Output format (default: table)",
    )
    # validate / migrate --format option (JSON output for scripting and agents)
    for _machine_parser in (validate_parser, migrate_parser):
        _machine_parser.add_argument(
            "--format",
            choices=["console", "json"],
            default="console",
            help="Output format (default: console)",
        )
    # DB utility commands
    db_parser = subparsers.add_parser("db", help="Database utility commands")
    db_subparsers = db_parser.add_subparsers(dest="db_command", required=True)
    setup_db_utils_parser(db_subparsers)
    # Configuration introspection: `dblift config --list` prints every persistent
    # property and its three surfaces (config key / env var / CLI flag). Distinct
    # from the global `--config <path>` option — a subcommand named ``config`` and
    # an optional ``--config`` flag do not collide in argparse.
    config_parser = subparsers.add_parser("config", help="Inspect dblift configuration")
    config_parser.add_argument(
        "--list",
        action="store_true",
        help="List all properties and how to set them (config key / env var / CLI flag)",
    )
    # `dblift mcp` serves the read-only commands as MCP tools over stdio. It is a
    # zero-config command: the server loads the project config per tool call.
    # `--read-only` and `--tools` restrict which registered tools are served,
    # `--resources` does the same for resources (a separate flag because
    # `--tools` is documented to leave them alone), and `--offline` keeps the
    # connection-bound ones served but refusing; the handler reports each on
    # stderr (stdout is the protocol).
    mcp_parser = subparsers.add_parser(
        "mcp",
        help="Serve dblift commands as MCP tools over stdio (requires dblift[mcp])",
    )
    mcp_parser.add_argument(
        "--read-only",
        action="store_true",
        help=(
            "Serve only tools that declare themselves read-only; an add-on tool "
            "registered read_only=False is skipped (its declaration is trusted; "
            "use --tools for an allowlist)"
        ),
    )
    mcp_parser.add_argument(
        "--tools",
        metavar="NAME[,NAME...]",
        help=(
            "Serve only the named tools, built-in or add-on; every other tool is "
            "skipped, and an unknown name — or an empty list — refuses to start"
        ),
    )
    mcp_parser.add_argument(
        "--resources",
        metavar="NAME[,NAME...]",
        help=(
            "Serve only the named resources (history, pending — the "
            "dblift:// URI is accepted too); every other resource is "
            "skipped, and an unknown name — or an empty list — refuses to start"
        ),
    )
    mcp_parser.add_argument(
        "--offline",
        action="store_true",
        help=(
            "Refuse every tool and resource that would open a database "
            "connection, without connecting; tools that run from the "
            "project's files still answer"
        ),
    )
    mcp_parser.add_argument(
        "--mode",
        choices=("author", "review"),
        default="author",
        help=(
            "'review' serves a review session: tools that write a file the "
            "caller names are skipped (as with --read-only) and the server "
            "instructions say the session is for review. Default 'author' "
            "applies no restriction"
        ),
    )
    import_module("dblift.cli.extensions").load_command_extensions(parser)
    cast(HelpParser, migrate_parser).help_usage = "%(prog)s [options]"
    preview = (
        "Use dblift migrate --dry-run --show-sql to preview SQL without applying migrations. "
        "The global --dry-run flag prevents execution. --show-sql alone prints SQL and still "
        "runs migrations."
    )
    migrate_parser.description = (
        f"{preview} {migrate_parser.description}" if migrate_parser.description else preview
    )
    cast(HelpParser, undo_parser).help_usage = "%(prog)s [options]"
    undo_preview = (
        "Preview rolling back from V2 to V1\n"
        "  dblift undo --target-version 1 --dry-run --show-sql\n\n"
        "The target version stays applied. The global --dry-run flag prevents execution.\n"
        "--show-sql alone prints SQL and still runs the rollback."
    )
    undo_parser.description = (
        f"{undo_preview}\n\n{undo_parser.description}" if undo_parser.description else undo_preview
    )
    _register_default_validate_sql_parser(parser, db_parent)
    # Stubs fill whatever gaps the extensions left — never the reverse.
    _register_premium_stub_parsers(parser)
    # Emit registry-derived flags LAST, after every subparser (built-in and
    # extension) is registered, so the tree walk in _add_registry_flags can see
    # subcommand-only flags and skip them instead of shadowing them on the root.
    _add_registry_flags(parser)
    if suppress_errors:
        all_subparsers = [
            migrate_parser,
            info_parser,
            validate_parser,
            undo_parser,
            clean_parser,
            baseline_parser,
            repair_parser,
            import_flyway_parser,
            db_parser,
        ]

        for subparser in all_subparsers:
            subparser.error = silent_error  # type: ignore[method-assign,assignment]

        # Also suppress errors on extension parsers added by load_command_extensions
        for action in parser._actions:
            if hasattr(action, "choices") and isinstance(action.choices, dict):
                for choice_parser in action.choices.values():
                    if choice_parser not in all_subparsers:
                        choice_parser.error = silent_error

    return parser
