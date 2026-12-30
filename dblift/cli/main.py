"""Main CLI module for dblift."""

import argparse
import signal
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, List, Optional, Set

from dblift.cli._command_handlers import (  # noqa: F401
    _AVAILABLE_COMMANDS,
    _COMMAND_HANDLERS,
    PREMIUM_STUB_COMMANDS,
    CliCommandContext,
    _validate_migrate_options,
    _validate_target_version_option,
    execute_single_command,
    exit_license_required,
)
from dblift.cli._config_helpers import (  # noqa: F401
    _GLOBAL_BOOLEAN_FLAGS,
    _build_args_namespace,
    _close_logs,
    _collect_placeholders,
    _configure_logging,
    _ensure_connection,
    _extract_commands_from_argv,
    _load_and_merge_config,
    _resolve_scripts_directories,
    _validate_db_config,
    _validate_log_format_for_cli,
    _validate_log_level_for_cli,
)
from dblift.cli._constants import EXIT_LICENSE_REQUIRED
from dblift.cli._output import CommandOutput, from_args
from dblift.cli._parser_setup import create_parser, parse_with_selective_errors
from dblift.cli.extensions import load_terminal_commands
from dblift.cli.handlers._shared import ConfigOnlyClient, reported_exception_name
from dblift.cli.premium_manifest import premium_root_flags_missing_from, render_upsell
from dblift.cli.presentation import show_directory_hint, start_interactive_output
from dblift.config.property_registry import PROPERTY_REGISTRY
from dblift.core.exceptions import InvalidTargetVersionError
from dblift.core.logger import LogFactory
from dblift.core.logger.console import (
    PresentationUnavailableError,
    get_stderr_console,
    install_rich_traceback,
    module_available,
    require_presentation_extras,
    rich_available,
)
from dblift.core.migration.commands import base_command
from dblift.core.migration.commands.base_command import _render_main_header_panel
from dblift.core.premium_manifest import ENTERPRISE_DISTRIBUTION, PRO_DISTRIBUTION
from dblift.core.seams.capabilities import CapabilityDeniedError
from dblift.core.seams.feature_loading import load_feature_extensions
from dblift.core.seams.license_info import get_license_info
from dblift.core.seams.tier_resolver import resolve_tier

# Add project root to Python path when running as a script
# This allows imports to work when running: python3 cli/main.py
# Get the project root (parent of cli directory)
_script_dir = Path(__file__).parent.absolute()
_project_root = _script_dir.parent.absolute()
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

# argv tokens that are owned by the top-level parser only. Used by phase 1 to
# split the user-supplied argv between global flags and subcommand args. Lives
# at module level so the list is plain data, not entangled with parsing
# orchestration.
#
# Includes:
#  - tool-level flags (--version, log/db config),
#  - flags shared with subparsers that must be classified as global so they
#    are not swallowed by the next positional,
#  - console-output toggles introduced by the Rich rollout (top-level only).
_GLOBAL_ONLY_ARGS: List[str] = [
    "--version",
    "--log-dir",
    "--log-format",
    "--log-level",
    "--log-file",
    "--db-url",
    "--db-username",
    "--db-password",
    "--db-schema",
    # --config/--scripts/--dry-run are defined on the top-level parser AND on most
    # subparsers. Classifying them as global lets `dblift --config F db check-connection`
    # work: without this, --config ends up in subcommand_args and the `db` parser
    # consumes its value as the `db_command` positional.
    "--config",
    # --env selects the active environments: block; like --config it is
    # configuration selection, root-only, and takes a value.
    "--env",
    "--scripts",
    "--dry-run",
    # --recursive / --no-recursive live on the top-level parser
    # (mutually exclusive group in _parser_setup.py). Without marking them
    # global, they leak into subcommand_args and the subparser rejects them
    # as "unrecognized arguments".
    "--recursive",
    "--no-recursive",
    # Console-output toggles (Rich rollout). Top-level only — must
    # be classified as global so subparsers do not see them, and
    # registered as boolean in _GLOBAL_BOOLEAN_FLAGS so the
    # extractor does not treat the next token (the command name)
    # as their value.
    "--quiet",
    "-q",
    "--no-progress",
    # Root-only value flags. They live only on the root parser, so — like the
    # other root-only value flags above — they must be classified global or the
    # argv preprocessor relocates them past the subcommand token and the
    # subparser rejects them as "unrecognized arguments". Covered by
    # tests/unit/cli/test_global_only_args_completeness.py.
    "--installed-by",
    "--max-snapshots",
]


def _root_only_long_flags(parser: argparse.ArgumentParser) -> Set[str]:
    """Long flags defined only on the root parser, not on any subparser.

    Paid extensions register their own root-only value flags on the parser
    (``load_feature_extensions`` runs before the parser is built). Those flags
    live only on the root parser, so — exactly like the static root-only flags
    in ``_GLOBAL_ONLY_ARGS`` — the argv preprocessor must classify them as
    global, or it relocates them past the subcommand token and the subparser
    rejects them as "unrecognized arguments". Deriving them from the built
    parser keeps the classification correct without the OSS core having to name
    each extension flag. Mirrors the invariant asserted by
    tests/unit/cli/test_global_only_args_completeness.py.
    """
    root = {o for a in parser._actions for o in a.option_strings if o.startswith("--")}
    sub: Set[str] = set()
    for action in parser._actions:
        choices = getattr(action, "choices", None)
        if isinstance(choices, dict):
            for sub_parser in choices.values():
                if isinstance(sub_parser, argparse.ArgumentParser):
                    sub.update(
                        o
                        for a in sub_parser._actions
                        for o in a.option_strings
                        if o.startswith("--")
                    )
    return root - sub - {"--help"}


def _root_only_boolean_flags(parser: argparse.ArgumentParser) -> Set[str]:
    """Root-only long flags that take no value (``store_true``/``store_const``).

    The argv preprocessor must know these so it does NOT run its value-lookahead
    on them — otherwise the token after a boolean flag (typically a command
    name) gets swallowed into the global bucket and the command is lost. The
    static ``_GLOBAL_BOOLEAN_FLAGS`` covers OSS flags; this derives the same for
    dynamically-discovered paid-extension boolean root flags.
    """
    root_only = _root_only_long_flags(parser)
    return {o for a in parser._actions if a.nargs == 0 for o in a.option_strings if o in root_only}


# Tool-level flag aliases for subcommands that take their own version-like
# argument. Used by the footgun guard in phase 1 to redirect
# `dblift baseline --version 1.0.0` to the correct flag instead of
# short-circuiting through the global tool-version print.
_SUBCOMMAND_VERSION_ALIASES = {
    "baseline": "--baseline-version",
    "migrate": "--target-version",
    "undo": "--target-version",
    "validate": "--target-version",
}


@dataclass
class _CliContext:
    """Orchestration state passed between main()'s four phases.

    Built in :func:`_parse_argv_and_load_config`, finalised by
    :func:`_setup_logging_and_output`, and consumed by
    :func:`_dispatch_command`. Each field documents the phase that populates
    it so a maintainer adding a new field knows where to wire the assignment.
    """

    # Phase 1 — argv extraction and config load.
    commands: List[str]
    global_arguments: List[str]
    subcommand_args: List[str]
    args: Any  # argparse.Namespace; loose-typed so we don't pin the test surface.
    parser: Any  # argparse.ArgumentParser
    log: Any  # core.logger Log — bootstrap instance (re-assigned by phase 3).
    config: Optional[Any]  # config.DbliftConfig | None (None for `db` subcommands)

    # Optional paid extension metadata. Populated from the
    # ``dblift.core.seams.license_info`` seam: ``None`` in a pure OSS install (no
    # provider registered), a license-info dict when a higher tier registers one.
    license_info: Optional[Any] = None


def _resolve_core_version() -> Optional[str]:
    """Return the installed ``dblift`` core distribution version.

    In a dev checkout, ``importlib.metadata.version("dblift")`` scans
    ``sys.path`` for ANY distribution metadata matching the name "dblift" —
    it does not verify that metadata belongs to the code actually executing,
    so a stale or shadowing install elsewhere on ``sys.path`` can win over the
    running source. The bundled ``__init__.py`` at the project root is the
    freshest, least ambiguous ground truth for "what version is this code",
    so it is tried first. Under a frozen build, though, the filesystem layout
    is unreliable, so the walk is skipped entirely and ``importlib.metadata``
    is used instead.
    """
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as _version

    if not getattr(sys, "frozen", False):
        try:
            init_file = _project_root / "__init__.py"
            if init_file.exists():
                with open(init_file, "r", encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("__version__"):
                            parts = line.split("=", 1)
                            if len(parts) == 2:
                                return parts[1].strip().strip('"').strip("'")
        except Exception:
            pass

    try:
        return _version("dblift")
    except PackageNotFoundError:
        return None


def _resolve_manifest_version() -> Optional[str]:
    """Return the ``version`` field of a ``DISTRIBUTION-MANIFEST.json`` sitting
    next to the running entry point, if one is present.

    An archive/frozen distribution ships this file at its root, stamped at
    build time with the version of the code it actually bundles. Unlike
    ``importlib.metadata``, it cannot be shadowed by an unrelated distribution
    that happens to be installed elsewhere on the host — so when present, it
    is the most authoritative source for "what version is this". A real
    ``pip install`` never ships this file, so this is a no-op there.
    """
    import json

    manifest_file = _project_root / "DISTRIBUTION-MANIFEST.json"
    try:
        with open(manifest_file, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        if isinstance(manifest, dict):
            version = manifest.get("version")
            if isinstance(version, str) and version:
                return version
    except (OSError, ValueError):
        pass
    return None


def _format_version() -> str:
    """Render the ``--version`` output.

    The published ``dblift`` wheel is the OSS *core*. The paid tiers ship as
    separate distributions (``dblift-pro`` / ``dblift-enterprise``) bundled into
    the compiled binary, each on its own release lifecycle — so their versions
    need not match the core's. Report the most-derived installed tier as the
    headline (that is the product the user actually runs) and, when a paid tier
    is present, list every component so a bare number is never ambiguous. In a
    plain OSS install only the core is present, so the output stays a single
    ``dblift version X`` line — unchanged from before.

    An archive/frozen distribution's ``DISTRIBUTION-MANIFEST.json``, when
    present, overrides the headline: it is stamped at build time and immune to
    whatever unrelated ``dblift``/``dblift-pro``/``dblift-enterprise``
    metadata happens to be installed on the host running it.

    The breakdown lines apply that same preference at the component level: a
    directly-importable package's own ``__version__`` attribute is tried
    before ``importlib.metadata.version``, for consistency with how the
    headline already avoids stale host-installed metadata.
    """
    import importlib
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as _version

    def _get(dist: str) -> Optional[str]:
        try:
            module = importlib.import_module(dist.replace("-", "_"))
            module_version = getattr(module, "__version__", None)
            if isinstance(module_version, str) and module_version:
                return module_version
        except Exception:
            # A broken install shouldn't crash --version; fall back to metadata.
            pass
        try:
            return _version(dist)
        except PackageNotFoundError:
            return None

    core = _resolve_core_version()
    pro = _get(PRO_DISTRIBUTION)
    enterprise = _get(ENTERPRISE_DISTRIBUTION)

    # Headline = manifest version (bundled distribution) if present, else the
    # most-derived installed tier (the product actually running).
    product = _resolve_manifest_version() or enterprise or pro or core
    lines = [f"dblift version {product}"]
    # Component manifest only when a paid tier is present; OSS stays one line.
    if pro or enterprise:
        lines.append(f"  core (OSS):  {core}")
        if pro:
            lines.append(f"  pro:         {pro}")
        if enterprise:
            lines.append(f"  enterprise:  {enterprise}")
    return "\n".join(lines)


@contextmanager
def _sigterm_unwinds() -> Iterator[None]:
    """Make SIGTERM unwind the stack (``finally`` blocks run) and exit 143.

    Without it SIGTERM kills the process in place, leaving a held migration
    lock behind. Only installed on the main thread; the previous handler is
    restored on exit.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _exit(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, _exit)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def main() -> None:
    """Main entry point for DBLift CLI application.

    Reads as a three-phase pipeline:

    1. Parse ``argv``, build the args namespace, load config, validate db
       config. Three terminal-action short-circuits live here (``--version``
       print, no-command help, extension terminal commands).
    2. Configure logging and build the :class:`CommandOutput`. Handles the
       ``db`` subcommand short-circuit before the logger is reconfigured.
    3. Dispatch the requested command(s) inside a try/except so any
       uncaught error gets logged and the logs are flushed.
    """
    install_rich_traceback()
    load_feature_extensions()

    ctx = _parse_argv_and_load_config(sys.argv[1:])
    command_output = _setup_logging_and_output(ctx)
    with _sigterm_unwinds():
        exit_code = _dispatch_command(ctx, command_output)
    # Preserve the pre-refactor exit contract: return None on success so
    # the outer `sys.exit(main())` in the launcher script does not see a
    # raised SystemExit on the happy path. Tests that ``@patch("sys.exit")``
    # rely on the success path falling through instead of raising.
    if exit_code != 0:
        sys.exit(exit_code)


def _apply_config_backed_defaults(args: Any, config: Optional[Any]) -> None:
    """Fill unset CLI arguments from the loaded configuration.

    ``dblift config`` advertises an environment variable for every registry
    property and ``DbliftConfig.from_env_dict`` reads them, but the command
    handlers take their values from the argparse namespace, so anything the
    handlers own was inert unless it arrived as a flag. ``DBLIFT_DRY_RUN=true
    dblift migrate`` applied every migration for real, exit 0, silently.

    Precedence stays CLI over environment over file: a value already present
    on the namespace is never replaced. Only names the namespace already
    carries are considered, so a subcommand never gains a flag its own parser
    did not declare. ``database.*`` is skipped — it has its own DBLIFT_DB_*
    allowlist with aliasing this walk does not model, and its argparse dests
    do not match the dotted registry names.
    """
    if config is None:
        return

    for spec in PROPERTY_REGISTRY:
        if "." in spec.name:
            continue
        if not hasattr(args, spec.name):
            continue
        # "Unset" means None: every flag backed by a property defaults to None.
        # Neither falsiness nor "equals the default" will do: ``--clean-enabled``
        # sets ``clean_disabled`` False and ``--clean-disabled`` sets it True, the
        # default, and both are explicit choices about a destructive command.
        if getattr(args, spec.name) is not None:
            continue
        value = getattr(config, spec.name, None)
        if value in (None, "", (), []) or value == spec.default:
            continue
        setattr(args, spec.name, value)


def _require_presentation_extras(commands: List[str], args: argparse.Namespace) -> None:
    """Exit before any side effect if the request needs a missing presentation extra.

    The base install runs migrations without Rich or Jinja2; only output that is
    drawn with them (tables, the HTML report) needs the ``cli`` extra.
    """
    tables = (
        commands[0] == "config"
        or ("info" in commands and not from_args(args).is_machine_format)
        or bool(vars(args).get("show_query_results"))
    )
    formats = [f.strip() for f in str(vars(args).get("log_format") or "").lower().split(",")]
    html = "html" in formats
    try:
        if tables:
            require_presentation_extras("This output", "rich")
        if html:
            require_presentation_extras("The HTML report", "jinja2")
    except PresentationUnavailableError as exc:
        CommandOutput("console").error(f"error: {exc}")
        sys.exit(1)


def _sqlglot_available() -> bool:
    return module_available("sqlglot")


# Commands that read statements with sqlglot: migrate, undo and info unless they run in
# execution mode, validate-sql always (it has no execution mode). ``migrate --validate-only``
# parses nothing, and the other commands never read statements.
_ANALYSING_COMMANDS = frozenset({"migrate", "undo", "info"})


def _require_analysis_extras(commands: List[str], args: argparse.Namespace) -> None:
    """Exit before any callback, file write or connection if a command needs sqlglot
    (the ``analysis`` extra) and it is missing."""
    full = vars(args).get("analysis_mode") == "full" and not vars(args).get("validate_only")
    lint = "validate-sql" in commands
    if not ((full and _ANALYSING_COMMANDS.intersection(commands)) or lint):
        return
    if _sqlglot_available():
        return
    hint = (
        "install dblift[analysis]"
        if lint
        else "install dblift[analysis], or pass --analysis-mode execution to skip the analysis"
    )
    CommandOutput("console").error(
        f"error: {'validate-sql' if lint else '--analysis-mode full'} needs sqlglot, "
        f"which is not installed: {hint}."
    )
    sys.exit(1)


def _reject_unregistered_root_flags(argv: List[str], parser: argparse.ArgumentParser) -> None:
    """Exit with the install guidance when a root flag has no registering parser.

    A root flag that only an extension package registers would otherwise fail
    in argparse as an unrecognized argument. It is never accepted silently:
    without a registered owner it gets the same message as a command stub.
    """
    registered = {opt for action in parser._actions for opt in action.option_strings}
    for flag in premium_root_flags_missing_from(registered):
        if any(arg == flag.name or arg.startswith(flag.name + "=") for arg in argv):
            CommandOutput("console").error(render_upsell(flag))
            sys.exit(EXIT_LICENSE_REQUIRED)


def _parse_argv_and_load_config(argv: List[str]) -> _CliContext:
    """Phase 1: extract commands, build args namespace, load config.

    Handles three terminal-action short-circuits via :func:`sys.exit` so
    the rest of the pipeline can assume ``ctx.commands[0]`` is the
    intended subcommand and ``ctx.args`` is a valid namespace:

    * ``--version``: print the tool version and exit ``0``.
    * No commands and no ``args.command``: print help and exit ``0``.
    * Extension terminal commands: dispatch and exit with their return code.
    """
    terminal_commands = load_terminal_commands()
    available_commands = list(dict.fromkeys(_AVAILABLE_COMMANDS + list(terminal_commands)))
    # Union the static root-only classification with root-only flags derived
    # from the built parser, so paid-extension root flags (e.g. an
    # override-the-license-file flag) are classified as global without the OSS
    # core naming them. Boolean extension flags must also feed the splitter's
    # boolean set, or its value-lookahead swallows the following command token.
    # See _root_only_long_flags / _root_only_boolean_flags.
    _parser = create_parser()
    _reject_unregistered_root_flags(argv, _parser)
    global_only_args = list(_GLOBAL_ONLY_ARGS) + sorted(
        _root_only_long_flags(_parser) - set(_GLOBAL_ONLY_ARGS)
    )
    global_boolean_flags = set(_GLOBAL_BOOLEAN_FLAGS) | _root_only_boolean_flags(_parser)
    commands, global_arguments, subcommand_args = _extract_commands_from_argv(
        argv, available_commands, global_only_args, global_boolean_flags
    )

    # Flyway users type ``dblift baseline --version 1.0.0``
    # expecting to set the baseline version. Our ``--version`` flag is
    # global and short-circuits everything with the tool-version print —
    # the positional after it is silently dropped. Worse, for ``migrate``
    # / ``undo`` argparse then errors with "unrecognized arguments: 1.0.0"
    # which hides the real problem. Intercept the footgun *before* argparse
    # runs and point at the correct flag.
    if "--version" in global_arguments and commands:
        hint_cmd = commands[0]
        if hint_cmd in _SUBCOMMAND_VERSION_ALIASES:
            hint_flag = _SUBCOMMAND_VERSION_ALIASES[hint_cmd]
            CommandOutput("console").error(
                f"error: --version is the global tool-version flag. "
                f"To specify a version for '{hint_cmd}', use {hint_flag}."
            )
            sys.exit(2)

    if commands and commands[0] in terminal_commands:
        args = _build_terminal_args(commands[0], global_arguments, subcommand_args)
        if args.version:
            print(_format_version())  # lint: allow-print  --version terminal action
            sys.exit(0)
        sys.exit(terminal_commands[commands[0]](args))

    # Premium-command stubs short-circuit here — before argparse builds the
    # namespace and before any config/database work — because the stub's only
    # behaviour is the upsell message: subcommand flags the OSS parser doesn't
    # know (e.g. ``diff --snapshot-model``) must not fail as usage errors, and
    # a missing database config must not bury the message. Chained invocations
    # (stub not in first position) are covered by the gap-fill handlers in
    # cli/_command_handlers.py instead.
    if commands and commands[0] in PREMIUM_STUB_COMMANDS:
        CommandOutput("console").error(render_upsell(PREMIUM_STUB_COMMANDS[commands[0]]))
        sys.exit(EXIT_LICENSE_REQUIRED)

    args, _unknown_args = _build_args_namespace(commands, global_arguments, subcommand_args)

    if hasattr(args, "version") and args.version:
        print(_format_version())  # lint: allow-print  --version terminal action
        sys.exit(0)

    if not commands and not args.command:
        create_parser().print_help()
        sys.exit(0)
    if not commands and hasattr(args, "command"):
        commands = [args.command]

    _require_presentation_extras(commands, args)
    _require_analysis_extras(commands, args)

    # `dblift config --list` is offline self-documentation: it reads only the
    # property registry, so it short-circuits here — before any config/db load —
    # exactly like the `db` subcommand path below. Listing is the command's only
    # behaviour today, so it runs whether or not --list was passed.
    if commands and commands[0] == "config":
        from dblift.cli.commands.config_command import run_config_command

        sys.exit(run_config_command(args))

    # A handler marked ``_dblift_zero_config_command`` needs no project
    # config at all (e.g. a paid `license` command checking
    # ~/.dblift/license.key — nothing to do with a database). Unlike the
    # `config`/`db` short-circuits above, OSS can't spell the command name
    # here: only core/premium_manifest.py may name a paid-edition command.
    # So this is driven purely by a handler attribute, read generically off
    # whatever's registered for the command — same pattern as
    # ``_dblift_config_only_client``/``_dblift_skip_secret_resolution``.
    # Single-command only: firing on ``commands[0]`` unconditionally would
    # silently drop the rest of a chained invocation (e.g. `dblift license
    # migrate`) instead of running it. A chained zero-config command falls
    # through to the normal config-requiring pipeline instead — consistent
    # with how ``_build_command_client`` already gates its own
    # single-command-only optimization the same way.
    if len(commands) == 1 and _command_handler_attr(
        commands[0], "_dblift_zero_config_command", False
    ):
        handler = _COMMAND_HANDLERS[commands[0]]
        # Terminal-style commands (e.g. `mcp`) replay these root flags per call.
        args.global_arguments = global_arguments
        success, _payload = handler(CliCommandContext(args=args))
        sys.exit(0 if success else 1)

    log = LogFactory.get_log("Dblift")
    parser = create_parser()
    # Validate log format before any config load so bogus --log-format fails with argparse
    # UX (and so db/* commands are covered — _validate_db_config skips early for "db").
    _validate_log_format_for_cli(args, parser)
    # Attach the full command list so config loading can distinguish
    # single-command config-only flows from chained invocations.
    args.commands_list = commands
    config = None if commands[0] == "db" else _load_and_merge_config(args, log)
    _apply_config_backed_defaults(args, config)
    # The format may now come from the environment or the config file.
    _validate_log_format_for_cli(args, parser)
    if config is not None:
        _validate_log_level_for_cli(args, config, parser)
    _validate_db_config(args, config, parser, commands)

    return _CliContext(
        commands=commands,
        global_arguments=global_arguments,
        subcommand_args=subcommand_args,
        args=args,
        parser=parser,
        log=log,
        config=config,
        license_info=get_license_info(args),
    )


def _build_terminal_args(
    command: str, global_arguments: List[str], terminal_args: List[str]
) -> Any:
    """Parse top-level flags for terminal extensions that own their arguments."""
    args = create_parser().parse_args(global_arguments)
    args.command = command
    args.terminal_args = terminal_args
    return args


def _command_handler_attr(command: Optional[str], attr_name: str, default: Any = None) -> Any:
    if not command:
        return default
    handler = _COMMAND_HANDLERS.get(command)
    if handler is None:
        return default
    return getattr(handler, attr_name, default)


def _connect_if_needed(
    client: object,
    log: object,
    command: str,
    args: Any,
    *,
    raise_on_license_denial: bool = False,
) -> None:
    """Connect before ``command`` unless its handler opts out for these ``args``.

    A handler may declare ``_dblift_pre_connection_check(args, license_tier)``,
    run first so a refusal (``CapabilityDeniedError``) happens before any
    credential is used, and ``_dblift_needs_connection(args) -> bool`` or
    ``_dblift_needs_connection_with_client(args, client) -> bool``. Returning
    False skips the connection for an invocation that runs from files.
    """
    check = _command_handler_attr(command, "_dblift_pre_connection_check")
    if callable(check):
        try:
            check(args, resolve_tier(args))
        except CapabilityDeniedError as e:
            if raise_on_license_denial:
                raise
            exit_license_required(e, log)
    needs_connection = _command_handler_attr(command, "_dblift_needs_connection_with_client")
    if callable(needs_connection) and not needs_connection(args, client):
        return
    needs_connection = _command_handler_attr(command, "_dblift_needs_connection")
    if callable(needs_connection) and not needs_connection(args):
        return
    _ensure_connection(client, log, command)


def _build_command_client(ctx: "_CliContext") -> Any:
    """Build the client the command handlers receive.

    Handlers marked ``_dblift_config_only_client`` (offline commands such as
    validate-sql, plan) get a config-only stand-in — no provider, no
    connection. Everything else gets the resolved client class: the
    ``dblift.client`` seam lets paid tiers substitute their DBLiftClient
    subclass so tier-provided handlers receive the methods they call.
    """
    from dblift.core.seams.client_factory import resolve_client_class

    config_only = len(ctx.commands) == 1 and bool(
        _command_handler_attr(ctx.commands[0], "_dblift_config_only_client", False)
    )
    if config_only:
        return ConfigOnlyClient(config=ctx.config)
    options = {k: v for k, v in vars(ctx.args).items() if k == "analysis_mode"}
    if vars(ctx.args).get("validate_only"):
        # Validation reads no SQL analysis, so it must run without sqlglot (see the guard above).
        options["analysis_mode"] = "execution"
    return resolve_client_class().from_config(ctx.config, logger=ctx.log, **options)


def _propagate_license_banner(log: Any, license_info: Optional[Any]) -> None:
    """Set ``license_info`` on every sub-logger's formatter so the banner
    renders. No-op when ``license_info`` is falsy (pure OSS: no provider
    registered on the ``dblift.core.seams.license_info`` seam)."""
    if not license_info:
        return
    loggers = getattr(log, "logs", [log])
    for sub_log in loggers:
        if hasattr(sub_log, "formatter"):
            sub_log.formatter.license_info = license_info


def _setup_logging_and_output(ctx: _CliContext) -> CommandOutput:
    """Phase 3: configure logging, build :class:`CommandOutput`.

    Handles the ``db`` subcommand short-circuit at the top: ``db`` commands
    run directly via ``args.func`` and exit, without needing the full
    logging configuration / banner setup that the migration workflow
    requires.

    Side effects: reassigns ``ctx.log`` to the fully-configured logger.
    """
    # Handle db utility commands (single command only, no chaining)
    if ctx.commands[0] == "db":
        if not hasattr(ctx.args, "db_command") or not ctx.args.db_command:
            if ctx.parser._subparsers is not None:
                for action in ctx.parser._subparsers._actions:
                    if action.dest == "command":
                        if hasattr(action, "choices") and isinstance(action.choices, dict):
                            db_parser = action.choices.get("db")
                            if db_parser:
                                db_parser.print_help()
            sys.exit(1)
        if hasattr(ctx.args, "func"):
            sys.exit(ctx.args.func(ctx.args))
        from_args(ctx.args).error(f"Unknown db command: {ctx.args.db_command}")
        sys.exit(1)

    assert ctx.config is not None
    ctx.log = _configure_logging(ctx.args, ctx.config, ctx.parser)
    # Propagate the license banner (if a higher tier registered a provider on
    # the seam) onto the reconfigured loggers' formatters. No-op in a pure OSS
    # install where ``ctx.license_info`` is ``None``.
    _propagate_license_banner(ctx.log, ctx.license_info)

    _apply_configured_output_format(ctx)

    # Banner routing is centralised in :class:`dblift.cli._output.CommandOutput`
    # (ADR-0008 supersedes ADR-0005's suppression approach). Machine
    # mode routes the banner to stderr; human mode keeps it on stdout.
    return from_args(ctx.args)


def _apply_configured_output_format(ctx: _CliContext) -> None:
    """Use handler-provided config defaults before top-level banner routing."""
    if len(ctx.commands) != 1 or getattr(ctx.args, "format", None):
        return
    resolver = _command_handler_attr(ctx.commands[0], "_dblift_configured_output_format")
    if not callable(resolver):
        return
    output_format = resolver(ctx.args, ctx.config)
    if output_format:
        ctx.args.format = output_format


def _effective_scripts_dir_for_log(client: Any, fallback: Optional[Path]) -> Any:
    """Return the directory ``client`` will actually scan, for debug logging.

    ``_resolve_scripts_directories`` computes ``scripts_dir`` locally
    (resolving relative paths against the config file's parent directory),
    but that value is never handed to the client — ``_build_command_client``
    builds it straight from ``ctx.config``, which re-resolves the migrations
    directory independently (relative paths are resolved against the
    current working directory at scan time). The two can disagree, so the
    debug line must reflect the client's own resolution, not the local one.
    Falls back to the locally-computed value for clients without
    ``_get_scripts_dir`` (e.g. config-only stand-ins).
    """
    get_scripts_dir = getattr(client, "_get_scripts_dir", None)
    if not callable(get_scripts_dir):
        return fallback
    try:
        return get_scripts_dir().resolve()
    except (OSError, RuntimeError, TypeError):
        return fallback


def _close_client(client: Any, log: Any) -> None:
    """Release the client's provider; a failing close never changes the exit code."""
    close = getattr(client, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as e:
        log.debug(f"Error closing client: {e}")


def _session_banner(ctx: _CliContext, command_output: CommandOutput, compact: bool) -> None:
    """Emit the session banner once, retaining license information in interactive output."""
    assert ctx.config is not None
    from dblift.core.logger._formatters import TextFormatter

    database_name = getattr(ctx.config.database, "database_name", None) or getattr(
        ctx.config.database, "database", None
    )
    schema_name = ctx.config.database.schema
    formatter = TextFormatter()
    formatter.license_info = ctx.license_info
    main_header = formatter.format_header(schema_name, database_name)

    if main_header and (not compact or ctx.license_info):
        command_output.banner(_render_main_header_panel(main_header))
    # Always mark the header as printed so that _print_main_header_once()
    # in base_command does not re-emit it (it also has no format awareness).
    if main_header:
        base_command._console_main_header_printed = True  # type: ignore[attr-defined]
        for command in ctx.commands:
            handler = _COMMAND_HANDLERS.get(command)
            if handler is None:
                continue
            command_module = sys.modules.get(handler.__module__)
            if command_module is not None:
                command_module._console_main_header_printed = True  # type: ignore[attr-defined]


def _dispatch_command(ctx: _CliContext, command_output: CommandOutput) -> int:
    """Phase 4: build full workflow context and run the command loop.

    Returns the process exit code (``0`` success, ``1`` failure). Any
    uncaught exception is logged and the logs are flushed before the
    code is returned.
    """
    assert ctx.config is not None
    compact = start_interactive_output(
        ctx.commands, ctx.args, ctx.config, command_output, licensed_banner=bool(ctx.license_info)
    )
    scripts_dir, additional_scripts_dirs, recursive, dir_recursive_map = (
        _resolve_scripts_directories(ctx.args, ctx.config, ctx.parser, ctx.commands)
    )

    client = _build_command_client(ctx)
    ctx.log.debug(f"scripts_dir: {_effective_scripts_dir_for_log(client, scripts_dir)}")
    ctx.log.debug(
        f"config.migrations.directories: {getattr(ctx.config.migrations, 'directories', None)}"
    )

    placeholders = _collect_placeholders(ctx.args, ctx.config)
    if placeholders:
        ctx.log.debug(f"Using placeholders: {len(placeholders)} configured")

    if getattr(ctx.config, "strict_mode", False) or getattr(ctx.args, "strict_mode", False):
        ctx.config.strict_mode = True
        ctx.log.info(
            "Strict mode is enabled. All migrations will be validated against strict rules."
        )

    try:
        any_command_failed = False
        _session_banner(ctx, command_output, compact)

        for cmd_index, command in enumerate(ctx.commands):
            if len(ctx.commands) > 1 and cmd_index > 0:
                print("\n" + "=" * 80)  # lint: allow-print  multi-command separator
            if len(ctx.commands) > 1:
                cmd_argv = [sys.argv[0]] + ctx.global_arguments + [command] + ctx.subcommand_args
                original_argv_cmd = sys.argv.copy()
                sys.argv = cmd_argv
                try:
                    cmd_parser = create_parser(exit_on_error=False, suppress_errors=True)
                    cmd_args, cmd_unknown, has_error = parse_with_selective_errors(cmd_parser)
                    if has_error:
                        # argparse exits 2 on usage errors; preserve that for multi-command
                        # mode too.
                        sys.exit(2)
                    if cmd_args is None:
                        cmd_args = ctx.args
                finally:
                    sys.argv = original_argv_cmd
            else:
                cmd_args = ctx.args

            if command in ("migrate", "undo", "validate", "info"):
                _validate_target_version_option(
                    command,
                    cmd_args,
                    ctx.parser,
                    ctx.log,
                    scripts_dir,
                    additional_scripts_dirs,
                    recursive,
                    dir_recursive_map,
                )
            _connect_if_needed(client, ctx.log, command, cmd_args)
            if command == "migrate":
                _validate_migrate_options(cmd_args, ctx.parser)

            if client is None:
                raise ValueError("Client is required for this command")
            success, result = execute_single_command(
                client=client,
                command=command,
                args=cmd_args,
                log=ctx.log,
                scripts_dir=scripts_dir,
                additional_scripts_dirs=additional_scripts_dirs,
                recursive=recursive,
                placeholders=placeholders,
                dir_recursive_map=dir_recursive_map,
                compact=compact,
            )
            if not success:
                show_directory_hint(cmd_args, result)
                any_command_failed = True
                break

        _close_logs(ctx.log)
        return 1 if any_command_failed else 0

    except SystemExit:
        # CapabilityDeniedError (and other intentional exits) re-raise
        # SystemExit with a dedicated code; flush logs then propagate.
        _close_logs(ctx.log)
        raise
    except InvalidTargetVersionError as e:
        ctx.log.error(str(e))
        _close_logs(ctx.log)
        return 2
    except ConnectionError as e:
        # A connection or schema-history preflight failure: report it as
        # ``ConnectionError: ...``, the text the JSON output and MCP use.
        ctx.log.error(f"{reported_exception_name(e)}: {e}")
        _close_logs(ctx.log)
        return 1
    except Exception as e:
        ctx.log.error(f"Unexpected error: {str(e)}")
        ctx.log.error_with_exception("Command execution failed", e)
        _close_logs(ctx.log)
        return 1
    finally:
        _close_client(client, ctx.log)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        sys.exit(e.code)
    except KeyboardInterrupt:
        # No args available here — fall back to a default CommandOutput.
        CommandOutput("console").error("\nOperation cancelled by user")
        sys.exit(130)
    except Exception as e:
        if rich_available():
            console = get_stderr_console()
            console.print(f"Unexpected error: {e}", style="log.error")
            console.print_exception(show_locals=False, word_wrap=False)
        else:
            import traceback

            print(f"Unexpected error: {e}", file=sys.stderr)  # lint: allow-print
            traceback.print_exc()
        sys.exit(1)
