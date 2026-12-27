"""Top-level DBLift configuration: loading, merging and validation."""

import fnmatch
import functools
import json
import logging
import os
import re
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple, Type, Union, cast

import yaml

from dblift.config.database_config import (
    BaseDatabaseConfig,
    _file_dialect,
    _infer_type_from_url_scheme,
    _url_scheme,
)
from dblift.config.errors import ConfigurationError
from dblift.config.file_path_anchoring import (
    URL_SCHEME,
    anchor_file_data,
    anchor_log_file,
    default_migrations_directory,
    file_url,
    left_relative,
    retain_log_file_fallback,
)
from dblift.config.secrets import SecretsConfig, resolve_secret_refs
from dblift.config.secrets._registry import is_secret_uri
from dblift.core.constants import (
    DBLIFT_SCHEMA_SNAPSHOTS_TABLE,
    DEFAULT_HISTORY_TABLE,
    ENV_PREFIX,
)
from dblift.core.exceptions import InvalidTargetVersionError
from dblift.core.utils.path_checks import path_exists

_log = logging.getLogger(__name__)

ENV_PLACEHOLDER_PATTERN = re.compile(r"\$\{([^}:]+)(?::-(.*?))?\}")

# Exceptions raised by YAML loading + the merge step (KeyError / TypeError on
# malformed dict shapes). Volontairement étroit : on ne capture pas
# Exception/RuntimeError pour ne pas masquer un bug de logique.
_CONFIG_LOAD_EXC: Tuple[Type[Exception], ...] = (
    yaml.YAMLError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    IndexError,
)
_PAID_RAW_CONFIG_KEYS: Tuple[str, ...] = (
    "data_sets",
    "datasets",
    "snapshot",
    "validation",
    "zero_downtime",
)

# Top-level keys that define the multi-environment layer. They are consumed by
# environment selection/merge and stripped from the effective config before any
# other consumer (typed sections, paid passthrough, validation) sees the data.
_ENVIRONMENT_SECTION_KEYS: Tuple[str, ...] = ("environments", "resolve")

#: Environment variable naming the active environment (overridable via
#: ``resolve.env_var``). Deliberately NOT a registry property: like
#: ``--config``, it selects configuration rather than being configuration.
DEFAULT_ENV_SELECTOR_VAR = f"{ENV_PREFIX}ENV"

#: Prefix for the ``DBLIFT_DB_*`` environment-variable overrides consumed below.
_DB_ENV_PREFIX = f"{ENV_PREFIX}DB_"

# Every top-level key ``DbliftConfig.from_dict`` (and its supporting helpers)
# actually reads. File loading is permissive by construction — an unrecognized
# key is silently dropped rather than rejected — so this set exists to let
# ``db validate-config`` flag likely typos (e.g. ``migratoins_dir``) that would
# otherwise run unnoticed. Keep in sync with the ``data.get(...)`` reads in
# :meth:`DbliftConfig.from_dict`.
KNOWN_TOP_LEVEL_CONFIG_KEYS: FrozenSet[str] = frozenset(
    (
        "database",
        "migrations",
        "logging",
        "log_dir",
        "log_file",
        "log_format",
        "log_level",
        "baseline_version",
        "target_version",
        "dry_run",
        "undo",
        "installed_by",
        "extra_params",
        "tags",
        "exclude_tags",
        "versions",
        "exclude_versions",
        "mark_as_executed",
        "strict_mode",
        "clean_disabled",
        "placeholders",
        "history_table",
        "snapshot_table",
        "max_snapshots",
        "secrets",
    )
    + _ENVIRONMENT_SECTION_KEYS
    + _PAID_RAW_CONFIG_KEYS
)


#: Entry-point group through which an installed extension declares the
#: top-level configuration sections it owns.
CONFIG_KEYS_ENTRY_POINT_GROUP = "dblift.config_keys"


@functools.lru_cache(maxsize=None)
def extension_config_keys() -> FrozenSet[str]:
    """Return the top-level config sections declared by installed extensions.

    Each ``dblift.config_keys`` entry point resolves to a no-arg callable
    returning an iterable of section names. Loaded once per process; an entry
    point that fails to load or call is logged as a warning and skipped.
    """
    keys: Set[str] = set()
    for entry_point in metadata.entry_points(group=CONFIG_KEYS_ENTRY_POINT_GROUP):
        try:
            keys.update(str(key) for key in entry_point.load()())
        except Exception as exc:  # a broken extension must not break validation
            _log.warning(
                "%s '%s' failed to load: %s", CONFIG_KEYS_ENTRY_POINT_GROUP, entry_point.name, exc
            )
    return frozenset(keys)


def unrecognized_top_level_keys(data: Dict[str, Any]) -> List[str]:
    """Return the top-level keys in *data* that the config schema doesn't recognize, sorted.

    Used by ``db validate-config`` to warn about likely typos instead of
    silently ignoring the key, as plain config loading does. Sections declared
    by installed extensions (see :func:`extension_config_keys`) are recognized.
    """
    if not isinstance(data, dict):
        return []
    known = KNOWN_TOP_LEVEL_CONFIG_KEYS | extension_config_keys()
    return sorted(key for key in data if key not in known)


# ``validate-sql`` only needs a dialect-typed DbliftConfig; connection is never opened.
# Placeholder database URLs satisfy :meth:`DbliftConfig.validate_complete_data` and are never
# used to connect in the validate-sql code path.
def _validate_sql_lint_filler(dialect: str) -> Dict[str, Any]:
    """Minimal ``database:`` block for validate-sql (lint-only) when no real DB is configured.

    Dialect normalisation + placeholder URL come from the
    plugin registry / quirks. The earlier hardcoded
    ``_VALIDATE_SQL_DIALECT_TO_DB``, ``_VALIDATE_SQL_PLACEHOLDER_URL``,
    and ``_VALIDATE_SQL_DB_TO_DIALECT`` dicts are gone; adding a new
    dialect with offline-lint support = override
    ``lint_placeholder_url`` in its plugin quirks.py.
    """
    from dblift.db.provider_registry import ProviderRegistry

    db_type = ProviderRegistry.canonical_dialect_name((dialect or "").strip().lower())
    if not db_type:
        return {}
    quirks = ProviderRegistry.get_quirks(db_type)
    placeholder = quirks.lint_placeholder_url
    if not placeholder:
        return {}
    return {
        "database": {
            "type": db_type,
            "url": placeholder,
            "username": "dblift_validate_sql",
            "password": "dblift_validate_sql",
        }
    }


def _validate_sql_effective_dialect(args: Any, config_data: Dict[str, Any]) -> Optional[str]:
    """Resolve validate-sql dialect from CLI or config without defaulting."""
    cli_dialect = getattr(args, "dialect", None)
    if isinstance(cli_dialect, str) and cli_dialect.strip():
        return cli_dialect.strip().lower()

    return _database_section_dialect(config_data)


def _database_section_dialect(config_data: Dict[str, object]) -> Optional[str]:
    """Canonical dialect named by the ``database`` section (``type`` or URL scheme), if any."""
    database_config = config_data.get("database")
    if isinstance(database_config, dict):
        from dblift.db.provider_registry import ProviderRegistry

        # Reuse the same URL-scheme inference ``BaseDatabaseConfig`` applies when
        # building a real database config, so a ``database.url``-only config (no
        # explicit ``type:``) resolves a dialect here too.
        inferred = dict(database_config)
        inferred["type"] = str(inferred.get("type") or "").strip().lower()
        _infer_type_from_url_scheme(inferred)
        db_type = str(inferred.get("type") or "").strip().lower()
        if db_type:
            return ProviderRegistry.canonical_dialect_name(db_type) or db_type

    return None


def _placeholder_tokens(raw_placeholders: Any) -> List[str]:
    if not raw_placeholders:
        return []
    # `--placeholders` uses ``nargs="+"`` + ``action="append"``, so argparse yields a
    # list-of-lists: ``[["k1=v1", "k2=v2"], ["k3=v3"]]``. Flatten one level so each
    # element becomes a single ``key=value`` (or comma-joined) token.
    values = raw_placeholders if isinstance(raw_placeholders, list) else [raw_placeholders]
    flat: List[Any] = []
    for value in values:
        if isinstance(value, list):
            flat.extend(value)
        else:
            flat.append(value)
    tokens: List[str] = []
    for value in flat:
        tokens.extend(part.strip() for part in str(value).split(",") if part.strip())
    return tokens


@dataclass
class ConfigEnvDiagnostics:
    """Optional diagnostics collected while reading DBLIFT_* environment vars."""

    ignored_db_vars: List[str] = field(default_factory=list)
    invalid_int_vars: List[str] = field(default_factory=list)
    invalid_structured_vars: List[str] = field(default_factory=list)


def _resolve_env_placeholders(data: Any) -> Any:
    """Recursively resolve ${VAR} or ${VAR:-default} placeholders using environment variables."""

    if isinstance(data, dict):
        return {key: _resolve_env_placeholders(value) for key, value in data.items()}

    if isinstance(data, list):
        return [_resolve_env_placeholders(item) for item in data]

    if isinstance(data, str):

        def replace(match: re.Match[str]) -> str:
            """Return the environment value for a placeholder, or its default."""
            var_name = match.group(1)
            default = match.group(2)
            env_value = os.environ.get(var_name)
            if env_value is not None:
                return env_value
            return default if default is not None else ""

        return ENV_PLACEHOLDER_PATTERN.sub(replace, data)

    return data


def select_environment(
    config_data: Dict[str, Any],
    explicit: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Return the active environment name, or ``None`` when none is selected.

    Precedence: *explicit* (``--env`` / API keyword) > the selector environment
    variable (``DBLIFT_ENV`` by default, overridable via ``resolve.env_var``) >
    ``resolve.branch_map`` matched (``fnmatch``-style) against the branch name
    read from ``resolve.branch_var``. A selected name that is not declared
    under ``environments:`` raises :class:`ConfigurationError` listing the
    configured names — including when no ``environments:`` section exists.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    environments = config_data.get("environments")
    resolve = config_data.get("resolve") or {}
    if not isinstance(resolve, dict):
        resolve = {}

    selector_var = resolve.get("env_var") or DEFAULT_ENV_SELECTOR_VAR
    name: Optional[str] = explicit or environ.get(selector_var) or None

    if not name:
        branch_var = resolve.get("branch_var")
        branch_map = resolve.get("branch_map") or {}
        branch = environ.get(branch_var) if branch_var else None
        if branch and isinstance(branch_map, dict):
            for pattern, target in branch_map.items():
                if fnmatch.fnmatchcase(branch, str(pattern)):
                    name = str(target)
                    break

    if not name:
        return None

    if not isinstance(environments, dict) or name not in environments:
        known = sorted(environments) if isinstance(environments, dict) else []
        raise ConfigurationError(
            f"Unknown environment '{name}'. Configured environments: "
            f"{', '.join(known) if known else '(none — add an environments: section)'}"
        )
    return name


def apply_environment(config_data: Dict[str, Any], environment: Optional[str]) -> Dict[str, Any]:
    """Return the effective config: root sections with the environment merged in.

    Root-level sections are the shared base; ``environments.<environment>`` is
    deep-merged over them (dicts merge recursively, scalars and lists replace).
    The ``environments:`` / ``resolve:`` keys are always stripped from the
    result — with or without an active environment — so no downstream consumer
    (typed sections, paid passthrough, validation) ever sees the selector layer.
    """
    effective = {k: v for k, v in config_data.items() if k not in _ENVIRONMENT_SECTION_KEYS}
    if environment is None:
        return effective
    block = (config_data.get("environments") or {}).get(environment)
    if block is None:
        return effective
    if not isinstance(block, dict):
        raise ConfigurationError(
            f"environments.{environment} must be a mapping of config sections, "
            f"got {type(block).__name__}"
        )
    return DbliftConfig.merge_config_data(effective, block)


def _refuse_empty_target_version(data: Mapping[str, object]) -> None:
    """Refuse ``target_version: ''`` (root or any environment) as ``--target-version ""`` is.

    The config merge drops empty values, so an empty target would otherwise read as unset.
    """
    environments = data.get("environments")
    blocks = (
        [data, *(b for b in environments.values() if isinstance(b, dict))]
        if isinstance(environments, dict)
        else [data]
    )
    if any(block.get("target_version") == "" for block in blocks):
        raise InvalidTargetVersionError("", None)


def refuse_empty_migrations_path(value: object, key: str) -> None:
    """Refuse an empty path: an unset ``${VAR}`` is not the working directory."""
    if value is None or value == "":
        raise ConfigurationError(
            f"{key} is empty (an unset ${{VAR}} placeholder resolves to an empty string)"
        )


def refuse_unresolved_reference(value: object, key: str, locator: Optional[str] = None) -> None:
    """Refuse a ``scheme://`` value no secrets provider handles and *locator* does not accept.

    It is a mistyped or unregistered reference, never a relative path to open.
    """
    found = URL_SCHEME.match(value) if isinstance(value, str) else None
    if found and not is_secret_uri(str(value)) and not (locator and re.match(locator, str(value))):
        raise ConfigurationError(
            f"{key}: unresolved reference {value!r} "
            f"(no secrets provider handles scheme {found.group(1)!r})"
        )


def _refuse_unusable_migrations_paths(migrations: object, prefix: str = "") -> None:
    """Refuse an empty or unresolved ``directory`` or ``directories`` entry of a raw mapping."""
    if not isinstance(migrations, Mapping):
        return
    entries = migrations.get("directories")
    keyed = []
    if "directory" in migrations and not (isinstance(entries, list) and entries):
        keyed.append((f"{prefix}migrations.directory", migrations["directory"]))
    for index, entry in enumerate(entries if isinstance(entries, list) else []):
        if isinstance(entry, Mapping):
            entry = entry.get("path") or entry.get("directory")
        elif isinstance(entry, DirectoryConfig):
            entry = entry.path
        keyed.append((f"{prefix}migrations.directories[{index}]", entry))
    for key, value in keyed:
        refuse_empty_migrations_path(value, key)
        refuse_unresolved_reference(value, key)


def refuse_unusable_database_locators(database: object) -> None:
    """Refuse an unresolved or file-less file locator of a (merged) ``database`` section."""
    if not isinstance(database, Mapping):
        return
    dialect = _file_dialect(str(database.get("type") or ""))
    url = database.get("url")
    if not url:  # a URL supersedes ``path`` and ``database`` of a file-based dialect
        for key in ("path", "database"):
            if isinstance(database.get(key), str) and (dialect or key == "path"):
                locator = dialect[1] if dialect else None
                refuse_unresolved_reference(database[key], f"database.{key}", locator)
    found = file_url(url) if isinstance(url, str) else None
    if found:
        refuse_empty_migrations_path(found[1], "database.url (the file part)")
        refuse_unresolved_reference(found[1], "database.url", found[2])
    elif dialect:  # a bare ``scheme://`` url is read as the file path itself
        refuse_unresolved_reference(url, "database.url", dialect[1])


_DATABASE_LOCATORS = ("path", "database", "url")
# ``warn`` is the spelling ``--log-level`` documents; it means WARNING.
_LOG_LEVEL_ALIASES = {"WARN": "WARNING"}


def _file_sources(
    file_data: Mapping[str, object], environment: Optional[str]
) -> List[Tuple[str, Mapping[str, object]]]:
    """The selected environment block (if any) then the root, each with its key prefix."""
    environments = file_data.get("environments")
    block = environments.get(environment) if isinstance(environments, dict) else None
    sources: List[Tuple[str, Mapping[str, object]]] = [("", file_data)]
    if environment and isinstance(block, dict):
        sources.insert(0, (f"environments.{environment}.", block))
    return sources


def _effective_database(
    sources: List[Tuple[str, Mapping[str, object]]],
) -> Dict[str, Tuple[str, object]]:
    """Each ``database`` key that sets ``type`` or a file locator, as ``(full key, value)``."""
    effective: Dict[str, Tuple[str, object]] = {}
    for prefix, source in sources:
        database = source.get("database")
        if isinstance(database, Mapping):
            for key in ("type", *_DATABASE_LOCATORS):
                if key in database:
                    effective.setdefault(key, (f"{prefix}database.{key}", database[key]))
    return effective


def _refuse_unanchored_database_files(sources: List[Tuple[str, Mapping[str, object]]]) -> None:
    """Refuse a relative database file the anchoring left as written (a '?' in the folder)."""
    effective = _effective_database(sources)
    dialect = _file_dialect(str(effective.get("type", ("", ""))[1] or ""))
    locator = dialect[1] if dialect else None
    files: List[Tuple[str, object, Optional[str]]] = [
        (key, effective[key][1], locator)
        for key in ("path", "database")
        if key in effective and (dialect or key == "path")
    ]
    url = effective.get("url", ("", None))[1]
    found = file_url(url) if isinstance(url, str) else None
    if found:
        files.append(("url", found[1], found[2]))
    for key, name, pattern in files:
        if isinstance(name, str) and left_relative(name, pattern):
            raise ConfigurationError(
                f"{effective[key][0]}: the configuration folder path contains '?', which a "
                f"SQLAlchemy URL reads as the start of a query string, so the relative file "
                f"{name!r} cannot be resolved against it; use an absolute path or a "
                "configuration folder without '?'"
            )


def refuse_empty_database_locator(
    file_data: Mapping[str, object], environment: Optional[str], merged: Mapping[str, object]
) -> None:
    """Refuse an empty file locator of the file that leaves *merged* without that locator.

    That is: no locator at all, or the root value silently taking over from an empty value of the
    selected environment. The config merge drops empty values, so the key is read from the file.
    """
    database = merged.get("database")
    sources = _file_sources(file_data, environment)
    effective = _effective_database(sources)
    if not isinstance(database, Mapping) or not _file_dialect(
        str(database.get("type") or effective.get("type", ("", ""))[1] or "")
    ):
        return
    root = file_data.get("database") if len(sources) > 1 else None
    for key in _DATABASE_LOCATORS:
        if key not in effective or effective[key][1]:
            continue
        inherited = root.get(key) if isinstance(root, Mapping) else None
        if not any(database.get(k) for k in _DATABASE_LOCATORS) or (
            inherited and database.get(key) == inherited
        ):
            refuse_empty_migrations_path(effective[key][1], effective[key][0])


def refuse_unusable_file_paths(file_data: Mapping[str, object], environment: Optional[str]) -> None:
    """Refuse an empty or unresolved path of the effective file config (selected block, else root).

    Covers the migrations directories and the database files. Runs on the raw file data,
    as the config merge drops empty values. Other environments are not read.
    """
    sources = _file_sources(file_data, environment)

    def effective(key: str) -> Optional[Tuple[str, Dict[str, object]]]:
        for prefix, source in sources:
            migrations = source.get("migrations")
            if isinstance(migrations, Mapping) and key in migrations:
                return prefix, {key: migrations[key]}
        return None

    listed = effective("directories")
    if listed:
        _refuse_unusable_migrations_paths(listed[1], listed[0])
    # ``directories`` wins over ``directory`` once it lists anything.
    if not (listed and listed[1]["directories"]):
        single = effective("directory")
        if single:
            _refuse_unusable_migrations_paths(single[1], single[0])
    _refuse_unanchored_database_files(sources)


def _extract_paid_raw_config(data: Dict[str, Any]) -> Dict[str, Any]:
    paid_raw: Dict[str, Any] = {}
    for key in _PAID_RAW_CONFIG_KEYS:
        value = data.get(key)
        if value is not None:
            paid_raw[key] = value
    return paid_raw


def load_config(config_file_path: Optional[str], args: Optional[Any] = None) -> "DbliftConfig":
    """
    Load configuration from a file and override with command line arguments

    Args:
        config_file_path: Path to the configuration file
        args: Optional command line arguments

    Returns:
        DbliftConfig object with merged configuration
    """
    config_data: Dict[str, Any] = {}
    file_data: Mapping[str, object] = {}

    # If a config path was provided explicitly, it must exist and be loadable. Silently
    # falling back to defaults hides typos in --config and produces surprising downstream errors.
    if config_file_path:
        try:
            if not path_exists(config_file_path):
                raise FileNotFoundError(f"Config file not found: {config_file_path}")
            file_data = DbliftConfig.load_config_data_from_yaml(config_file_path)
            config_data = DbliftConfig.merge_config_data(config_data, file_data)
        except (FileNotFoundError, InvalidTargetVersionError, ConfigurationError):
            raise
        except _CONFIG_LOAD_EXC as e:
            raise RuntimeError(f"Error loading config file {config_file_path}: {e}") from e

    # Multi-environment layer: select the active environment (--env >
    # DBLIFT_ENV / resolve.env_var > resolve.branch_map > none) and merge its
    # block over the root sections BEFORE env vars and CLI args, so the
    # effective precedence is: defaults -> root sections -> active environment
    # -> environment variables -> CLI flags. The environments:/resolve: keys
    # are stripped here in every case.
    explicit_env = getattr(args, "env", None) if args else None
    active_environment = select_environment(config_data, explicit=explicit_env)
    refuse_unusable_file_paths(file_data, active_environment)
    config_data = apply_environment(config_data, active_environment)

    # Override with environment variables.
    # Env vars are partial overrides — merge them directly into the already-typed
    # config so that the type/URL from the file are inherited when missing from env.
    # Using config.merge() is correct here: it fills any absent field from current
    # config.database before calling create(), so a lone DBLIFT_DB_SCHEMA never
    # triggers an "Unsupported database type" crash.
    env_dict = DbliftConfig.from_env_dict()
    log_file_override = env_dict.get("log_file")
    if env_dict:
        config_data = DbliftConfig.merge_config_data(config_data, env_dict)

    # Override with command line arguments if provided
    if args:
        args_dict = DbliftConfig.from_args_dict(args)
        log_file_override = args_dict.get("log_file", log_file_override)
        if args_dict:
            config_data = DbliftConfig.merge_config_data(config_data, args_dict)

    log_file_fallback = anchor_log_file(config_data, config_file_path, bool(log_file_override))

    # ``validate-sql`` does not need a real database, but static linting does
    # need an explicit SQL dialect or a database type from config.
    if args and getattr(args, "command", None) == "validate-sql":
        dialect = _validate_sql_effective_dialect(args, config_data)
        if not dialect:
            raise ConfigurationError(
                "validate-sql requires --dialect for offline validation "
                "when no database type is configured."
            )
        filler = _validate_sql_lint_filler(dialect)
        if filler:
            # A section naming another database is not this run's: drop it whole, so its
            # type, locators and schema cannot mix with the lint section built for the dialect.
            section_dialect = _database_section_dialect(config_data)
            if section_dialect and section_dialect != filler["database"]["type"]:
                config_data = {k: v for k, v in config_data.items() if k != "database"}
            config_data = deep_merge_dicts(filler, config_data)

    if not config_data:
        raise ConfigurationError(
            "No configuration source provided. Pass --config, --db-url, or set DBLIFT_DB_URL."
        )

    command = getattr(args, "command", None) if args else None
    commands_list = getattr(args, "commands_list", None) if args else None
    if commands_list is None and command:
        commands_list = [command]
    is_offline_cmd = bool(
        command in ("validate-sql", "plan") and commands_list and len(commands_list) == 1
    )
    refuse_empty_database_locator(file_data, active_environment, config_data)
    config = DbliftConfig.from_dict(config_data, resolve_secrets=not is_offline_cmd)
    retain_log_file_fallback(config, log_file_fallback)
    if active_environment:
        setattr(config, "_active_environment", active_environment)
    if config_file_path:
        setattr(config, "_config_file_path", config_file_path)
    if args:
        installed_by = getattr(args, "installed_by", None)
        if installed_by:
            config.database.installed_by = installed_by
        elif not config.database.installed_by and config.database.username:
            config.database.installed_by = config.database.username
    return config


def deep_merge_dicts(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge two dictionaries.

    The override takes precedence for non-empty, non-None values.
    """
    result = base.copy()
    for k, v in override.items():
        if isinstance(v, dict) and k in result and isinstance(result[k], dict):
            result[k] = deep_merge_dicts(result[k], v)
        elif v not in (None, ""):
            result[k] = v
        # else: skip empty/None override, keep base value
    return result


@dataclass
class DirectoryConfig:
    """Configuration for a single migration directory with optional recursive setting."""

    path: str
    recursive: bool = True  # Whether to scan subdirectories for this directory

    @classmethod
    def from_dict(cls, data: Union[str, Dict[str, Any]]) -> "DirectoryConfig":
        """Create DirectoryConfig from either a string (path) or dict (path + recursive)."""
        if isinstance(data, str):
            return cls(path=data, recursive=True)
        elif isinstance(data, dict):
            # Accept 'directory' as an alias for 'path' — it mirrors the
            # top-level migrations.directory field name, so it's a natural
            # key for users to reach for here. Without this, an entry keyed
            # on 'directory' silently resolves to an empty path and finds
            # nothing.
            return cls(
                path=str(data.get("path") or data.get("directory") or ""),
                recursive=data.get("recursive", True),
            )
        else:
            raise ValueError(f"Invalid directory config format: {data}")

    def to_dict(self) -> Union[str, Dict[str, Any]]:
        """Convert to dictionary format."""
        if self.recursive is True:
            # For backward compatibility, return just the path string if recursive is True
            return self.path
        else:
            # Return dict format if recursive is False
            return {"path": self.path, "recursive": self.recursive}


def _check_drift_flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise ConfigurationError("migrations.check_drift must be a boolean")
    return value


class MigrationsConfig:
    """Configuration for migrations."""

    def __init__(
        self,
        directory: str = "migrations",
        directories: Optional[List[Union[str, DirectoryConfig]]] = None,
        table: str = "schema_version",
        recursive: bool = True,
        script_encoding: str = "utf-8",
        detect_encoding: bool = False,
        check_drift: bool = False,
    ) -> None:
        """Initialize MigrationsConfig.

        Args:
            directory: Main migrations directory (deprecated, use directories)
            directories: Migration directories (can be strings or DirectoryConfig objects)
            table: Schema history table name
            recursive: Global recursive setting (used as default for directories without
                explicit recursive)
            script_encoding: Encoding for reading migration script files
            detect_encoding: Detect migration script encoding before reading
            check_drift: Require a schema drift check before migration
        """
        self.directory = directory
        self.directories = directories if directories is not None else []
        self.table = table
        self.recursive = recursive
        self.script_encoding = script_encoding
        self.detect_encoding = detect_encoding
        self.check_drift = _check_drift_flag(check_drift)

    def get_directory_configs(self) -> List[DirectoryConfig]:
        """Get normalized list of DirectoryConfig objects."""
        configs = []

        # If 'directories' is explicitly provided, use only those (ignore 'directory' field)
        if self.directories:
            # Handle 'directories' field
            for dir_entry in self.directories:
                if isinstance(dir_entry, DirectoryConfig):
                    configs.append(dir_entry)
                elif isinstance(dir_entry, str):
                    configs.append(DirectoryConfig(path=dir_entry, recursive=self.recursive))
                elif isinstance(dir_entry, dict):
                    configs.append(DirectoryConfig.from_dict(dir_entry))
                else:
                    raise ValueError(f"Invalid directory entry format: {dir_entry}")
        else:
            # Handle legacy 'directory' field (only if 'directories' not provided)
            if self.directory and self.directory != "migrations":
                configs.append(DirectoryConfig(path=self.directory, recursive=self.recursive))
            elif self.directory == "migrations" and not self.directories:
                # Use default only if nothing else is configured
                configs.append(DirectoryConfig(path="migrations", recursive=self.recursive))

        # If no directories configured at all, use default
        if not configs:
            configs.append(DirectoryConfig(path="migrations", recursive=self.recursive))

        return configs


@dataclass
class LoggingConfig:
    """Configuration for logging."""

    level: str = "INFO"
    file: Optional[str] = None
    directory: Optional[str] = None


@dataclass
class DbliftConfig:
    """Main configuration class for dblift."""

    database: BaseDatabaseConfig
    migrations: MigrationsConfig = field(default_factory=MigrationsConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    baseline_version: Optional[str] = None
    target_version: Optional[str] = None
    dry_run: bool = False
    undo: bool = False
    installed_by: Optional[str] = None
    extra_params: Optional[Dict[str, Any]] = None

    # Migration selection criteria
    tags: Optional[str] = None
    exclude_tags: Optional[str] = None
    versions: Optional[str] = None
    exclude_versions: Optional[str] = None

    # Migration execution options
    mark_as_executed: bool = False

    # Migration validation options
    strict_mode: bool = False  # When enabled, enforces Flyway-compatible strict validation rules

    # Destructive operation guardrails
    clean_disabled: bool = True

    # SQL Placeholders for variable substitution in migrations
    placeholders: Optional[Dict[str, str]] = None

    # Migration history configuration
    history_table: str = DEFAULT_HISTORY_TABLE
    snapshot_table: str = DBLIFT_SCHEMA_SNAPSHOTS_TABLE
    max_snapshots: int = (
        1  # Maximum number of snapshots to keep (oldest are deleted when limit exceeded)
    )

    # Secrets providers configuration
    secrets: SecretsConfig = field(default_factory=SecretsConfig)

    # Logging fields for CLI overrides
    log_file: Optional[str] = None
    log_format: Optional[str] = None
    log_level: Optional[str] = None
    log_dir: Optional[str] = None

    def merge(self, other_config: Dict[str, Any]) -> None:
        """Merge another configuration into this one.

        Args:
            other_config: Configuration dictionary to merge
        """
        other_config = dict(other_config)
        if "migrations_dir" in other_config:
            raise ConfigurationError(
                "Root configuration key 'migrations_dir' was removed; use 'migrations.directory'"
            )

        if "database" in other_config:
            raw_db = other_config["database"]
            # YAML ``database: null`` — do not replace the current database with empty config.
            if raw_db is not None and isinstance(raw_db, dict):
                from dblift.config.config_builder import ConfigBuilder

                db_overrides = {
                    key: value for key, value in raw_db.items() if value not in (None, "")
                }
                self.database = ConfigBuilder.merge_database_overrides(self.database, db_overrides)

        if "migrations" in other_config:
            migrations = other_config["migrations"]
            if isinstance(migrations, dict):
                self.migrations.directory = migrations.get("directory", self.migrations.directory)
                self.migrations.table = migrations.get("table", self.migrations.table)
                self.migrations.script_encoding = migrations.get(
                    "script_encoding", self.migrations.script_encoding
                )
                self.migrations.check_drift = _check_drift_flag(
                    migrations.get("check_drift", self.migrations.check_drift)
                )
                self.migrations.detect_encoding = migrations.get(
                    "detect_encoding", self.migrations.detect_encoding
                )

                # Update directories if provided
                # Support both old format (list of strings) and new format
                # (list of dicts with path/recursive)
                if "directories" in migrations:
                    dirs = migrations.get("directories", [])
                    normalized_dirs: List[Union[str, DirectoryConfig]] = []
                    for dir_entry in dirs:
                        if isinstance(dir_entry, str):
                            normalized_dirs.append(dir_entry)
                        elif isinstance(dir_entry, dict):
                            normalized_dirs.append(DirectoryConfig.from_dict(dir_entry))
                        else:
                            raise ValueError(f"Invalid directory entry format: {dir_entry}")
                    self.migrations.directories = normalized_dirs

                if "recursive" in migrations:
                    self.migrations.recursive = migrations.get("recursive", True)

        if "history_table" in other_config and other_config["history_table"]:
            self.history_table = other_config["history_table"]
        if "snapshot_table" in other_config and other_config["snapshot_table"]:
            self.snapshot_table = other_config["snapshot_table"]
        if "max_snapshots" in other_config:
            self.max_snapshots = other_config["max_snapshots"]

        if "logging" in other_config:
            logging_raw = other_config["logging"]
            if isinstance(logging_raw, dict):
                self.logging.level = logging_raw.get("level", self.logging.level)
                self.logging.file = logging_raw.get("file", self.logging.file)
                self.logging.directory = logging_raw.get("directory", self.logging.directory)
        if "log_dir" in other_config:
            self.log_dir = other_config.get("log_dir", self.log_dir)

        # Fields that must use ``key in other_config`` so falsy values (False, 0) are not dropped.
        for scalar_key in (
            "strict_mode",
            "clean_disabled",
        ):
            if scalar_key in other_config:
                setattr(self, scalar_key, other_config[scalar_key])

        if "secrets" in other_config:
            raw = other_config["secrets"]
            if isinstance(raw, dict):
                self.secrets = SecretsConfig.from_dict(raw)

        for cli_log_key in ("log_file", "log_format", "log_level"):
            if cli_log_key in other_config:
                setattr(self, cli_log_key, other_config[cli_log_key])

        # Update other fields if present
        self.baseline_version = other_config.get("baseline_version", self.baseline_version)
        self.target_version = other_config.get("target_version", self.target_version)
        self.dry_run = other_config.get("dry_run", self.dry_run)
        self.undo = other_config.get("undo", self.undo)
        self.installed_by = other_config.get("installed_by", self.installed_by)
        self.extra_params = other_config.get("extra_params", self.extra_params)
        self.tags = other_config.get("tags", self.tags)
        self.exclude_tags = other_config.get("exclude_tags", self.exclude_tags)
        self.versions = other_config.get("versions", self.versions)
        self.exclude_versions = other_config.get("exclude_versions", self.exclude_versions)
        self.mark_as_executed = other_config.get("mark_as_executed", self.mark_as_executed)
        self.placeholders = other_config.get("placeholders", self.placeholders)

    @classmethod
    def from_dict(cls, data: Dict[str, Any], resolve_secrets: bool = True) -> "DbliftConfig":
        """Create a DbliftConfig instance from a dictionary.

        Args:
            data: Configuration dictionary
            resolve_secrets: When False, skip secret-URI resolution (used for
                offline commands such as static SQL lint that never open a DB connection
                and must not require secret-manager credentials to be available).

        Returns:
            A DbliftConfig instance
        """
        data = _resolve_env_placeholders(data or {})
        if "migrations_dir" in data:
            raise ConfigurationError(
                "Root configuration key 'migrations_dir' was removed; use 'migrations.directory'"
            )
        paid_raw_config = _extract_paid_raw_config(data)

        if resolve_secrets:
            # Two-phase secret resolution:
            # Phase 1 — resolve the secrets block itself (bootstraps provider credentials).
            #   e.g. secrets.vault.token: "aws-secrets://prod/vault-token" uses AWS ambient
            #   credentials to fetch the Vault token before any Vault lookups happen.
            secrets_raw = data.get("secrets")
            secrets_config_initial = SecretsConfig.from_dict(
                secrets_raw if isinstance(secrets_raw, dict) else {}
            )
            secrets_raw_resolved = resolve_secret_refs(
                secrets_raw if isinstance(secrets_raw, dict) else {}, secrets_config_initial
            )
            secrets_config = SecretsConfig.from_dict(secrets_raw_resolved)
            # Phase 2 — resolve the full config tree using bootstrapped credentials.
            data = resolve_secret_refs(data, secrets_config)
            # Rebuild once more so DbliftConfig.secrets holds the fully resolved values.
            secrets_final = data.get("secrets")
            secrets_config = SecretsConfig.from_dict(
                secrets_final if isinstance(secrets_final, dict) else {}
            )
        else:
            secrets_raw = data.get("secrets")
            secrets_config = SecretsConfig.from_dict(
                secrets_raw if isinstance(secrets_raw, dict) else {}
            )

        refuse_unusable_database_locators(data.get("database"))
        cls.validate_complete_data(data)
        database_data = dict(data.get("database", {}))
        db_type = str(database_data.get("type") or "").strip().lower()
        url = str(database_data.get("url") or "").strip()
        if url and not db_type:
            from dblift.db.provider_registry import ProviderRegistry

            db_type = ProviderRegistry.canonical_dialect_name(_url_scheme(url)) or ""
            if not db_type:
                from dblift.config.secrets._registry import is_secret_uri as _is_secret_uri_inline

                if _is_secret_uri_inline(url):
                    database_data["_allow_incomplete"] = True
                # Non-secret unparseable URLs are left as-is so _apply_url_overrides
                # raises a focused URL error immediately rather than producing a
                # silently broken config.
        # When secrets are not resolved (offline commands like plan/validate-sql),
        # a secret URI in database.url must not be validated as a database URL — the
        # type may already be known from database.type but the URL is still raw.
        # This covers the case where database.type is set explicitly, which skips
        # the `if url and not db_type` block above.
        if not resolve_secrets and url:
            from dblift.config.secrets._registry import is_secret_uri as _is_secret_uri

            if _is_secret_uri(url):
                database_data["_allow_incomplete"] = True
        if url:
            from dblift.db.provider_registry import ProviderRegistry

            if ProviderRegistry.get_quirks(db_type).url_optional_when_file_path_given:
                database_data.pop("path", None)
                database_data.pop("database", None)

        # Create database config
        try:
            database_config = BaseDatabaseConfig.create(database_data)
        except ValueError as e:
            raise ConfigurationError(str(e)) from e

        # Extract migrations config
        migrations = data.get("migrations", {})
        _refuse_unusable_migrations_paths(migrations)
        migrations_dir = migrations.get("directory", "migrations")

        migrations_table = migrations.get("table", "schema_version")
        migrations_script_encoding = migrations.get("script_encoding", "utf-8")
        migrations_detect_encoding = migrations.get("detect_encoding", False)

        # Normalize migrations_dir
        if not os.path.isabs(migrations_dir) and not migrations_dir.startswith("./"):
            migrations_dir = f"./{migrations_dir}"

        # Extract logging config
        logging = data.get("logging", {})
        log_level = logging.get("level", "INFO")
        log_file = logging.get("file") or data.get("log_file")
        # Normalize log_file if present
        if log_file and not os.path.isabs(log_file) and not log_file.startswith("./"):
            log_file = f"./{log_file}"

        log_directory = logging.get("directory")
        if (
            log_directory
            and not os.path.isabs(log_directory)
            and not str(log_directory).startswith("./")
        ):
            log_directory = f"./{log_directory}"

        root_log_dir = data.get("log_dir")
        if (
            root_log_dir
            and not os.path.isabs(root_log_dir)
            and not str(root_log_dir).startswith("./")
        ):
            root_log_dir = f"./{str(root_log_dir)}"

        # Validate log level (case-insensitive)
        valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        log_level_upper = log_level.upper() if isinstance(log_level, str) else log_level
        log_level_upper = _LOG_LEVEL_ALIASES.get(log_level_upper, log_level_upper)
        if log_level_upper not in valid_levels:
            raise ValueError(f"Invalid log level: {log_level}. Must be one of {valid_levels}")
        log_level = log_level_upper  # Normalize to uppercase

        # Extract additional migration directories and recursive flag
        migrations_directories = migrations.get("directories", [])
        migrations_recursive = migrations.get("recursive", True)

        config = cls(
            database=database_config,
            migrations=MigrationsConfig(
                directory=migrations_dir,
                directories=migrations_directories,
                table=migrations_table,
                recursive=migrations_recursive,
                script_encoding=migrations_script_encoding,
                detect_encoding=migrations_detect_encoding,
                check_drift=migrations.get("check_drift", False),
            ),
            logging=LoggingConfig(level=log_level, file=log_file, directory=log_directory),
            baseline_version=data.get("baseline_version"),
            target_version=data.get("target_version"),
            dry_run=data.get("dry_run", False),
            undo=data.get("undo", False),
            installed_by=data.get("installed_by"),
            extra_params=data.get("extra_params"),
            tags=data.get("tags"),
            exclude_tags=data.get("exclude_tags"),
            versions=data.get("versions"),
            exclude_versions=data.get("exclude_versions"),
            mark_as_executed=data.get("mark_as_executed", False),
            strict_mode=data.get("strict_mode", False),
            clean_disabled=data.get("clean_disabled", True),
            placeholders=data.get("placeholders"),
            history_table=data.get("history_table", DEFAULT_HISTORY_TABLE),
            snapshot_table=data.get("snapshot_table", DBLIFT_SCHEMA_SNAPSHOTS_TABLE),
            max_snapshots=data.get("max_snapshots", 1),
            log_file=data.get("log_file"),
            log_format=data.get("log_format"),
            log_level=data.get("log_level"),
            secrets=secrets_config,
        )
        config.log_dir = root_log_dir
        if paid_raw_config:
            setattr(config, "_paid_config_data", paid_raw_config)
        return config

    @staticmethod
    def merge_config_data(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
        """Merge raw config dictionaries before constructing typed config objects."""
        merged = deep_merge_dicts(base or {}, override or {})
        # Flat and nested spellings are aliases: a newer source wins independently for
        # each destination field, regardless of the spelling the older source used.
        logging_override = override.get("logging")
        section = logging_override if isinstance(logging_override, dict) else {}
        for flat, nested in (("log_file", "file"), ("log_dir", "directory")):
            if override.get(flat):
                if isinstance(merged.get("logging"), dict):
                    merged["logging"] = {k: v for k, v in merged["logging"].items() if k != nested}
            elif section.get(nested):
                merged.pop(flat, None)
        base_db = base.get("database") if base else None
        override_db = override.get("database") if override else None
        if (
            isinstance(base_db, dict)
            and isinstance(override_db, dict)
            and override_db.get("path")
            and not override_db.get("url")
        ):
            dialect = _database_section_dialect(override) or _database_section_dialect(base)
            if dialect and _file_dialect(dialect):
                merged["database"].pop("url", None)
                merged["database"].setdefault("type", dialect)
        return merged

    @classmethod
    def validate_complete_data(cls, data: Dict[str, Any]) -> None:
        """Validate that merged raw config data can produce a usable database config."""
        database = data.get("database")
        if not isinstance(database, dict) or not database:
            raise ConfigurationError(
                "Database configuration is required. Provide database.type and connection settings."
            )

        from dblift.db.provider_registry import ProviderRegistry

        db_type = str(database.get("type") or "").strip().lower()
        url = str(database.get("url") or "").strip()
        if not db_type and url:
            db_type = ProviderRegistry.canonical_dialect_name(_url_scheme(url)) or ""

        if not db_type:
            if url:
                return
            raise ConfigurationError("Database type is required in configuration")

        _quirks = ProviderRegistry.get_quirks(db_type)
        # Cloud-account auth validation: account_endpoint + account_key (or
        # use_managed_identity). Gated on the ``requires_cloud_account_auth``
        # quirks capability (CosmosDB sets it True) rather than a hardcoded
        # dialect name. ``is_nosql`` is deliberately not reused — it is too
        # generic, so future NoSQL dialects don't inherit Azure-specific rules.
        if _quirks.requires_cloud_account_auth:
            has_endpoint = bool(database.get("account_endpoint") or database.get("url"))
            if not has_endpoint:
                raise ConfigurationError("Cosmos DB configuration requires account_endpoint or url")
            raw_mi = database.get("use_managed_identity")
            use_managed_identity = (
                raw_mi.lower() in ("1", "true", "yes") if isinstance(raw_mi, str) else bool(raw_mi)
            )
            if not use_managed_identity and not database.get("account_key"):
                raise ConfigurationError(
                    "Cosmos DB configuration requires account_key "
                    "unless use_managed_identity is true"
                )
            if not (database.get("database_name") or database.get("database")):
                raise ConfigurationError(
                    "Cosmos DB configuration requires database_name or database"
                )
            return

        if _quirks.url_optional_when_file_path_given:
            if not (database.get("path") or database.get("database") or url):
                raise ConfigurationError(
                    f"'{db_type}' configuration requires path, database, or url"
                )
            return

        if not _quirks.has_connection_identifier(database):
            raise ConfigurationError(_quirks.missing_connection_identifier_hint)

    @classmethod
    def from_env_dict(cls, diagnostics: Optional[ConfigEnvDiagnostics] = None) -> Dict[str, Any]:
        """Load config from environment variables and map to config fields.

        Convention: DBLIFT_DB_<SUFFIX> maps to database.<suffix.lower()>.
        Special cases: USER -> username, OPTIONS and SESSION_VARS accept JSON or k=v CSV.
        Top-level keys: DBLIFT_SNAPSHOT_TABLE, DBLIFT_HISTORY_TABLE, DBLIFT_MAX_SNAPSHOTS.
        Pass ``diagnostics`` to collect ignored/coercion issues without changing
        the default silent-merge behavior.
        """
        env = os.environ
        db: Dict[str, Any] = {}

        # Explicit allowlist: only recognised DBLIFT_DB_* suffixes are accepted.
        # Unknown suffixes (e.g. from CI tooling) are silently ignored so they
        # cannot pollute or shadow legitimate config fields.
        #
        # Names whose env-var suffix differs from the config field name
        _DB_ALIASES: Dict[str, str] = {
            "USER": "username",
            "USERNAME": "username",
            "SESSION_VARS": "session_variables",
        }
        # Suffixes that require structured (JSON / k=v CSV) parsing into a dict
        _STRUCTURED = {"OPTIONS", "SESSION_VARS", "EXTRA_PARAMS", "PROPERTIES"}
        # Suffixes whose value must be coerced to int
        _INT_FIELDS = {"PORT", "CONNECTION_TIMEOUT"}
        # Suffixes whose value must be coerced to bool ("true"/"1"/"yes" → True)
        _BOOL_FIELDS = {
            "ENCRYPT",
            "TRUST_SERVER_CERTIFICATE",
            "INTEGRATED_SECURITY",
            "USE_MANAGED_IDENTITY",
            "FAIL_ON_FIXED_DBO",
        }
        # All accepted suffixes — union of every category plus plain string fields
        _ALLOWED = (
            _STRUCTURED
            | _INT_FIELDS
            | _BOOL_FIELDS
            | {
                "URL",
                "USER",
                "USERNAME",
                "PASSWORD",
                "SCHEMA",
                "HOST",
                "PATH",
                "DATABASE",
                "TYPE",
                "INSTANCE",
                # CosmosDB: account_endpoint / account_key map 1:1 by lowercasing.
                "ACCOUNT_ENDPOINT",
                "ACCOUNT_KEY",
                "DATABASE_NAME",
                "CONTAINER_NAME",
            }
        )

        for var_name, var_value in env.items():
            if not var_name.startswith(_DB_ENV_PREFIX) or not var_value:
                continue
            suffix = var_name[len(_DB_ENV_PREFIX) :]
            if suffix not in _ALLOWED:
                if diagnostics is not None:
                    diagnostics.ignored_db_vars.append(var_name)
                continue
            field = _DB_ALIASES.get(suffix, suffix.lower())
            if suffix in _STRUCTURED:
                try:
                    db[field] = json.loads(var_value)
                except json.JSONDecodeError:
                    # Intentional: not valid JSON; fall back to k=v CSV parsing
                    parsed = {}
                    for pair in var_value.split(","):
                        if "=" in pair:
                            k, v = pair.split("=", 1)
                            parsed[k.strip()] = v.strip()
                    if parsed:
                        db[field] = parsed
                    elif diagnostics is not None:
                        diagnostics.invalid_structured_vars.append(var_name)
            elif suffix in _INT_FIELDS:
                try:
                    db[field] = int(var_value)
                except ValueError:
                    if diagnostics is not None:
                        diagnostics.invalid_int_vars.append(var_name)
                    pass  # leave invalid; create() will raise with context
            elif suffix in _BOOL_FIELDS:
                db[field] = var_value.lower() in ("1", "true", "yes")
            else:
                db[field] = var_value

        # Only emit "database" when env actually contributed something. Packing
        # an empty ``{"database": {}}`` would make ``if env_dict:`` truthy at
        # every caller and trigger a no-op ``config.merge()`` that still runs
        # ``BaseDatabaseConfig.create()`` and could alter an otherwise-correct
        # file-loaded config (see Cursor finding 2026-04-22).
        config: Dict[str, Any] = {}
        if db:
            config["database"] = db

        from dblift.config.property_registry import PROPERTY_REGISTRY

        for spec in PROPERTY_REGISTRY:
            if "." in spec.name:
                continue  # nested database.* fields are handled by the DBLIFT_DB_* loop above
            raw = env.get(spec.env)
            if not raw:
                continue
            if spec.coerce is not None:
                try:
                    config[spec.name] = spec.coerce(raw)
                except (ValueError, TypeError):
                    if diagnostics is not None:
                        diagnostics.invalid_int_vars.append(spec.env)
            else:
                config[spec.name] = raw
        return config

    @classmethod
    def from_args_dict(cls, args: Any) -> Dict[str, Any]:
        """Return config dict from command line arguments (for merging)."""
        if hasattr(args, "items"):
            args = dict(args or {})
        else:
            args = {
                key: getattr(args, key)
                for key in dir(args)
                if not key.startswith("_") and not callable(getattr(args, key))
            }
        db_cfg = {}
        aliases = {
            "url": ("db_url", "database_url"),
            "type": ("db_type", "database_type"),
            "username": ("db_username", "database_username"),
            "password": ("db_password", "database_password"),
            "schema": ("db_schema", "database_schema"),
            "options": ("db_options", "database_options"),
            "session_variables": ("db_session_vars", "database_session_vars"),
            "account_endpoint": ("account_endpoint", "db_account_endpoint"),
            "account_key": ("account_key", "db_account_key"),
            "database": ("database", "db_database"),
            "database_name": ("database_name", "db_database_name"),
            "container_name": ("container_name", "db_container_name"),
            "use_managed_identity": ("use_managed_identity", "db_use_managed_identity"),
        }
        for db_field, names in aliases.items():
            for name in names:
                value = args.get(name)
                if value not in (None, ""):
                    db_cfg[db_field] = value
                    break

        if db_cfg.get("url") and not db_cfg.get("type"):
            url_val = str(db_cfg["url"])
            from dblift.config.secrets._registry import is_secret_uri as _is_secret_uri_args

            if not _is_secret_uri_args(url_val):
                from dblift.db.provider_registry import ProviderRegistry

                inferred_type = (
                    ProviderRegistry.canonical_dialect_name(_url_scheme(url_val.strip())) or ""
                )
                if inferred_type:
                    db_cfg["type"] = inferred_type

        config: Dict[str, Any] = {}
        if db_cfg:
            config["database"] = db_cfg

        from dblift.config.property_registry import PROPERTY_REGISTRY

        # Registry covers the persistent scalar properties; undo is arg-only
        # (subcommand-driven) and not modeled in the registry.
        _arg_only_keys = ("undo",)
        registry_keys = [spec.name for spec in PROPERTY_REGISTRY if "." not in spec.name]
        # Every flag backed by a property defaults to None, so None means "not
        # given" and the environment and the file keep their value. Any other
        # value was typed by the user and wins, even when it equals the property
        # default: ``--clean-disabled`` is True, which is also the default.
        for key in (*registry_keys, *_arg_only_keys):
            if key not in args or args[key] in (None, ""):
                continue
            config[key] = args[key]

        placeholders: Dict[str, str] = {}
        for placeholder in _placeholder_tokens(args.get("placeholders")):
            if "=" in placeholder:
                key, value = placeholder.split("=", 1)
                placeholders[key.strip()] = value.strip()
        if placeholders:
            config["placeholders"] = placeholders

        for arg, key in (
            ("migrations_dir", "directory"),
            ("migrations_table", "table"),
            ("check_drift", "check_drift"),
        ):
            if args.get(arg):
                config.setdefault("migrations", {})[key] = args[arg]

        return config

    @classmethod
    def from_all_sources(cls, cli_args: Dict[str, Any]) -> "DbliftConfig":
        """Load config from file, env, and CLI args.

        Precedence is args > env > file > defaults.
        """
        # Load from file if specified
        config_file = cli_args.get("config_file")
        file_config = {}
        if config_file:
            file_config = cls._load_yaml_file(config_file)
        # Load from env
        env_config = cls.from_env_dict()
        # Load from args
        args_config = cls.from_args_dict(cli_args)
        # Merge precedence: args > env > file.
        merged = cls.merge_config_data(file_config, env_config)
        merged = cls.merge_config_data(merged, args_config)
        return cls.from_dict(merged)

    @classmethod
    def from_file(cls, config_file: Union[str, Path]) -> "DbliftConfig":
        """Load configuration from a YAML file.

        Args:
            config_file: Path to the configuration file

        Returns:
            A DbliftConfig instance

        Raises:
            FileNotFoundError: If the config file does not exist
            yaml.YAMLError: If the config file is not valid YAML
        """
        try:
            with open(config_file, "r") as f:
                config_data = yaml.safe_load(f)
                config_data = _resolve_env_placeholders(config_data)
                if not config_data:
                    raise yaml.YAMLError("Empty or invalid YAML file")
                config = cls.from_dict(config_data)
                setattr(config, "_config_file_path", str(config_file))
                return config
        except FileNotFoundError:
            raise FileNotFoundError(f"Config file not found: {config_file}")
        except yaml.YAMLError as e:
            raise yaml.YAMLError(f"Invalid YAML in config file: {e}")

    @classmethod
    def load_config_data_from_yaml(cls, config_file: Union[str, Path]) -> Dict[str, Any]:
        """Load YAML as a dict with env placeholders resolved (for merge onto defaults).

        When building config, merging this dict preserves keys omitted from the file
        (e.g. no ``database:`` section keeps :meth:`default` database settings).
        """
        with open(config_file, "r") as f:
            data = yaml.safe_load(f)
        if not data:
            return {}
        resolved = _resolve_env_placeholders(data)
        if not isinstance(resolved, dict):
            return {}
        _refuse_empty_target_version(resolved)
        anchor_file_data(resolved, Path(config_file).resolve().parent)
        default_migrations_directory(resolved, Path(config_file).resolve().parent)
        return resolved

    def to_dict(self) -> Dict[str, Any]:
        """Return the configuration as a plain dictionary."""
        result = {
            "database": self.database.to_dict(),
            "migrations": {
                "directory": self.migrations.directory,
                "table": self.migrations.table,
                "recursive": self.migrations.recursive,
                "script_encoding": self.migrations.script_encoding,
                "detect_encoding": self.migrations.detect_encoding,
                "check_drift": self.migrations.check_drift,
            },
            "logging": {
                "level": self.logging.level,
                "file": self.logging.file,
                **(
                    {"directory": self.logging.directory}
                    if getattr(self.logging, "directory", None)
                    else {}
                ),
            },
            "baseline_version": self.baseline_version,
            "target_version": self.target_version,
            "dry_run": self.dry_run,
            "undo": self.undo,
            "installed_by": self.installed_by,
            "mark_as_executed": self.mark_as_executed,
            "strict_mode": self.strict_mode,
            "clean_disabled": self.clean_disabled,
            "history_table": self.history_table,
            "snapshot_table": self.snapshot_table,
            "max_snapshots": self.max_snapshots,
        }

        # Include optional fields if they have values
        if self.extra_params:
            result["extra_params"] = self.extra_params

        # Include additional migration directories if available
        if self.migrations.directories:
            from typing import cast

            migrations_dict = cast(Dict[str, Any], result["migrations"])
            migrations_dict["directories"] = self.migrations.directories

        if self.tags:
            result["tags"] = self.tags

        if self.exclude_tags:
            result["exclude_tags"] = self.exclude_tags

        if self.versions:
            result["versions"] = self.versions

        if self.exclude_versions:
            result["exclude_versions"] = self.exclude_versions

        if self.placeholders:
            result["placeholders"] = self.placeholders

        if self.log_dir:
            result["log_dir"] = self.log_dir

        return result

    @classmethod
    def from_args(cls, args: Any) -> "DbliftConfig":
        """Create a DbliftConfig instance from argparse.Namespace or dict-like args.
        Args:
            args: argparse.Namespace or dict with CLI arguments
        Returns:
            DbliftConfig instance
        """
        # Convert Namespace to dict if needed
        if hasattr(args, "__dict__"):
            args_dict = vars(args)
        else:
            args_dict = dict(args)
        return cls.from_all_sources(args_dict)

    @staticmethod
    def _load_yaml_file(path: Union[str, Path]) -> Dict[str, Any]:
        with open(path, "r") as f:
            data = yaml.safe_load(f) or {}
        return cast(Dict[str, Any], data)
