"""Façade re-exporting OSS CLI command handlers."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Callable, Dict, List, NoReturn, Optional, Tuple

from dblift.cli._constants import EXIT_LICENSE_REQUIRED, LICENSE_REQUIRED_FALLBACK_MESSAGE
from dblift.cli.extensions import load_command_handlers, load_terminal_commands
from dblift.cli.handlers._shared import CliCommandContext, _extract_version_filters
from dblift.cli.handlers.baseline import _handle_baseline
from dblift.cli.handlers.clean import _handle_clean
from dblift.cli.handlers.import_flyway import _handle_import_flyway
from dblift.cli.handlers.info import _handle_info
from dblift.cli.handlers.mcp import _handle_mcp
from dblift.cli.handlers.migrate import _handle_migrate
from dblift.cli.handlers.repair import _handle_repair
from dblift.cli.handlers.undo import _handle_undo
from dblift.cli.handlers.validate import _handle_validate
from dblift.cli.handlers.validate_sql import _handle_validate_sql
from dblift.cli.premium_manifest import PremiumCommand, premium_stub_index, render_upsell
from dblift.cli.presentation import command_presentation
from dblift.core.exceptions import InvalidTargetVersionError
from dblift.core.logger import Log
from dblift.core.migration.target_version import available_versions, validate_target_version
from dblift.core.seams.capabilities import CapabilityDeniedError
from dblift.core.seams.tier_resolver import resolve_tier

_COMMAND_HANDLERS: Dict[str, Callable[[CliCommandContext], Tuple[bool, Any]]] = {
    "migrate": _handle_migrate,
    "undo": _handle_undo,
    "clean": _handle_clean,
    "validate": _handle_validate,
    "info": _handle_info,
    "baseline": _handle_baseline,
    "repair": _handle_repair,
    "import-flyway": _handle_import_flyway,
    "mcp": _handle_mcp,
}

_extension_handlers = load_command_handlers()
_builtin_conflicts = set(_extension_handlers) & set(_COMMAND_HANDLERS)
if _builtin_conflicts:
    raise ValueError(
        f"Extension command handler(s) conflict with builtins: {sorted(_builtin_conflicts)}"
    )
_COMMAND_HANDLERS.update(_extension_handlers)
# Built-in default an installed extension may replace (same gap-fill rule as the stubs).
_COMMAND_HANDLERS.setdefault("validate-sql", _handle_validate_sql)
del _extension_handlers, _builtin_conflicts


def _make_premium_stub_handler(
    cmd: "PremiumCommand",
) -> Callable[[CliCommandContext], Tuple[bool, Any]]:
    """Build a handler that reports the upsell message and fails.

    Only reachable in chained invocations (``dblift migrate diff``): a stub
    in first position short-circuits in ``cli/main.py`` before any config
    or database work, with the dedicated ``EXIT_LICENSE_REQUIRED`` code.
    """

    def _handle_premium_stub(ctx: CliCommandContext) -> Tuple[bool, Any]:
        ctx.log.error(render_upsell(cmd))
        return False, None

    return _handle_premium_stub


# Gap-fill AFTER extension merge so entry-point registrations always win:
# with the paid runtime installed, the real handlers already own these
# names and PREMIUM_STUB_COMMANDS is empty.
PREMIUM_STUB_COMMANDS: Dict[str, "PremiumCommand"] = premium_stub_index(_COMMAND_HANDLERS)
for _stub_cmd in PREMIUM_STUB_COMMANDS.values():
    _COMMAND_HANDLERS[_stub_cmd.name] = _make_premium_stub_handler(_stub_cmd)

_AVAILABLE_COMMANDS = (
    list(_COMMAND_HANDLERS.keys()) + ["db", "config"] + list(load_terminal_commands())
)


def exit_license_required(error: CapabilityDeniedError, log: Any) -> NoReturn:
    """Report a capability rejection and exit with ``EXIT_LICENSE_REQUIRED``.

    Capability rejections map to the same exit code as premium stubs so
    scripts/CI can branch on entitlement without parsing stderr.
    """
    message = str(error).strip() or LICENSE_REQUIRED_FALLBACK_MESSAGE
    log.error(message)
    raise SystemExit(EXIT_LICENSE_REQUIRED) from error


def execute_single_command(
    client: Any,
    command: str,
    args: Any,
    log: Any,
    scripts_dir: Optional[Path],
    additional_scripts_dirs: List[Path],
    recursive: bool,
    placeholders: Dict[str, Any],
    dir_recursive_map: Dict[Path, bool],
    compact: bool = False,
) -> tuple[bool, Any]:
    """Execute a single command using the DBLift client."""
    handler = _COMMAND_HANDLERS.get(command)
    if handler is None:
        raise ValueError(f"Unknown command: {command}")
    ctx = CliCommandContext(
        client=client,
        args=args,
        log=log,
        scripts_dir=scripts_dir,
        additional_scripts_dirs=additional_scripts_dirs,
        recursive=recursive,
        placeholders=placeholders,
        dir_recursive_map=dir_recursive_map,
        # Resolve the license tier through the seam so paid-feature gates
        # (``require_tier(FEATURE, ctx.license_tier)``) see the real tier. In a
        # pure-OSS install no resolver is registered and this is ``None``.
        license_tier=resolve_tier(args),
    )
    try:
        with command_presentation(client, compact=compact):
            return handler(ctx)
    except CapabilityDeniedError as e:
        exit_license_required(e, log)


def _validate_target_version_option(
    command: str,
    cmd_args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    log: Log,
    scripts_dir: Optional[Path],
    additional_scripts_dirs: List[Path],
    recursive: bool,
    dir_recursive_map: Dict[Path, bool],
) -> None:
    """Refuse a ``--target-version`` that is no script's version, before connecting."""
    target_version = cmd_args.target_version
    if target_version is None or scripts_dir is None:
        return
    target_version = str(target_version)
    versions = available_versions(
        log, scripts_dir, recursive, additional_scripts_dirs, dir_recursive_map
    )
    try:
        validate_target_version(target_version, versions, allow_zero=command == "undo")
    except InvalidTargetVersionError as error:
        # ``undo`` may also target an applied version whose script is gone; the
        # client checks that against the history once it is connected.
        if command == "undo" and target_version.strip()[:1].isdigit():
            return
        parser.error(str(error))


def _validate_migrate_options(cmd_args: Any, parser: Any) -> None:
    """Validate conflicting options for the migrate command."""
    target_version, versions, exclude_versions, tags, exclude_tags = _extract_version_filters(
        cmd_args
    )
    if vars(cmd_args).get("check_drift") and cmd_args.validate_only:
        parser.error("Cannot specify both --check-drift and --validate-only")
    if target_version and versions:
        parser.error("Cannot specify both --target-version and --versions")
    if versions and exclude_versions:
        versions_list = [v.strip() for v in versions.split(",")]
        exclude_versions_list = [v.strip() for v in exclude_versions.split(",")]
        if any(v in exclude_versions_list for v in versions_list):
            parser.error("Cannot include and exclude the same version")
    if tags and exclude_tags:
        tags_list = [t.strip() for t in tags.split(",")]
        exclude_tags_list = [t.strip() for t in exclude_tags.split(",")]
        if any(t in exclude_tags_list for t in tags_list):
            parser.error("Cannot include and exclude the same tag")
