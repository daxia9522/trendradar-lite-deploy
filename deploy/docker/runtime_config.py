"""Docker runtime configuration: one private-file snapshot, never shell evaluation.

Public menu API: detect_format(bytes), parse_runtime_env(bytes),
read_runtime_env(path), validate_runtime_values(mapping). Formats are *syntax*,
not deployment targets: unmarked files use EnvDocument's ``linux`` literal
syntax; only the historical docker marker enables Compose's $$ decoding.

In external-file mode the application's environment is rebuilt from scratch.
Only BASE_ENV_KEYS survive from the image/process; application keys use the
explicit APP_KEYS / APP_PREFIXES policy below. Unknown file keys fail closed.
Deleting a key therefore falls back to application/YAML defaults, never to an
old process secret. The runtime path, executable settings and Docker/local
storage identity cannot be reconfigured by the file. Legacy env-only mode is
retained when (and only when) TRENDRADAR_RUNTIME_ENV is absent.
"""
from __future__ import annotations

import errno
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Use exactly the literal parser behind read_env / EnvDocument, on bytes from
# our single securely opened descriptor (their path I/O would reopen the file).
from deploy.envfile import ConfigError, _records
from deploy.delivery_windows import (
    DEFAULT_PUSH_SLOTS,
    DISABLED_EMPTY_SLOTS_ERROR,
    DeliveryWindowError,
    delivery_times,
    load_yaml_schedule_defaults,
    parse_push_slots,
    validate_effective_schedule,
)
from deploy.ai_settings import (GROUP_KEY_FIELDS, GROUP_KEY_FILE_FIELDS, GROUP_ENDPOINT_FIELDS, LEGACY_AI_ERROR,
                               retired_ai_errors)

RUNTIME_ENV_KEY = "TRENDRADAR_RUNTIME_ENV"
DOCKER_MARKER = b"# TrendRadar env format: docker\n"
MAX_ENV_BYTES = 1024 * 1024
BASE_ENV_KEYS = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR",
    "PYTHONPATH", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE",
    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONHASHSEED",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "LITELLM_LOCAL_MODEL_COST_MAP",
})
APP_PREFIXES = ("AI_", "EMAIL_", "S3_", "STORAGE_", "SCHEDULE_", "SCHEDULER_", "PLATFORMS_")
APP_KEYS = frozenset({
    *GROUP_KEY_FIELDS, *GROUP_KEY_FILE_FIELDS, *GROUP_ENDPOINT_FIELDS,
    "TZ", "TIMEZONE", "DEBUG", "CONFIG_PATH", "FREQUENCY_WORDS_PATH",
    "SORT_BY_POSITION_FIRST", "MAX_NEWS_PER_KEYWORD", "LOCAL_RETENTION_DAYS",
    "REMOTE_RETENTION_DAYS", "PULL_ENABLED", "PULL_DAYS", "CRAWLER_MINUTE",
    "PUSH_SLOTS",
    "WEEKLY_WEEKDAY", "WEEKLY_HOUR", "WEEKLY_MINUTE", "DOCKER_CONTAINER",
})
ERRORS = {
    "path": "runtime configuration path is invalid",
    "missing": "runtime configuration file is missing",
    "unreadable": "runtime configuration file cannot be read",
    "symlink": "runtime configuration path must not contain symbolic links",
    "not_regular": "runtime configuration must be a regular file",
    "permissions": "runtime configuration file or a traversed directory is writable by others",
    "too_large": "runtime configuration file is too large",
    "empty": "runtime configuration has no assignments",
    "format": "runtime configuration is not valid UTF-8 literal assignments",
    "unsupported": "runtime configuration contains an unsupported environment key",
    "locked": "runtime configuration cannot change Docker/local storage identity",
    "schedule": "runtime configuration contains invalid schedule settings",
    "delivery_overlap": "delivery slots must use different hours; each window ends at HH:59",
    "disabled_empty_slots": DISABLED_EMPTY_SLOTS_ERROR,
    "invalid_schedule_enabled": "SCHEDULE_ENABLED must be true/false/1/0 or empty",
    "value": "runtime configuration contains an invalid application setting",
    "retired_ai": LEGACY_AI_ERROR,
}


class RuntimeConfigError(ConfigError):
    """Fixed, value-free diagnostics; .code is suitable for log deduplication."""

    def __init__(self, code: str):
        self.code = code if code in ERRORS else "format"
        super().__init__(ERRORS[self.code])


def detect_format(content: bytes) -> str:
    """Return the shared EnvDocument syntax name, from the same snapshot bytes."""
    return "docker" if content.startswith(DOCKER_MARKER) else "linux"


def parse_runtime_env(content: bytes, *, config_root: Path | None = None) -> dict[str, str]:
    # This is the common final-byte contract for both menu save and runtime
    # reads. Count bytes (including comments), not decoded text or assignments.
    if len(content) > MAX_ENV_BYTES:
        raise RuntimeConfigError("too_large")
    try:
        records = _records(content.decode("utf-8"), detect_format(content))
    except (UnicodeError, ConfigError):
        raise RuntimeConfigError("format") from None
    values = {key: value for _, key, value in records if key is not None}
    if not values:
        raise RuntimeConfigError("empty")
    validate_runtime_values(values, config_root=config_root)
    return values


def _read_private_file(path: Path, *, max_bytes: int | None = None, require_private: bool = True) -> bytes:
    """Walk directories with O_NOFOLLOW, then open/fstat/read one inode.

    A directory mount sees atomic replacements on the *next* call; a concurrent
    replacement leaves this call on its original complete descriptor snapshot.
    O_NONBLOCK also prevents a malicious FIFO from hanging before fstat.
    The scheduler reuses this for non-secret state with its own byte limit;
    require_private=False permits historical 0644 state, not config files.
    With require_private=True every traversed directory must also be sealed:
    group/world-writable directories are rejected unless they carry the sticky
    bit (system paths such as /tmp), because a writable runtime/ directory lets
    another local user swap in a fresh 0600 file below the 0700 file check.
    """
    limit = MAX_ENV_BYTES if max_bytes is None else max_bytes
    descriptors: list[int] = []

    def sealed(descriptor: int) -> bool:
        # os.stat(".", dir_fd=) resolves the pinned inode like fstat, without
        # an extra os.fstat call: the inode cannot be swapped under an open
        # O_DIRECTORY descriptor, so the mode read here reflects the traversed
        # directory itself.
        info = os.stat(".", dir_fd=descriptor, follow_symlinks=False)
        return not (stat.S_IMODE(info.st_mode) & 0o022) or bool(info.st_mode & stat.S_ISVTX)

    try:
        absolute = Path(os.path.abspath(path))
        directory = os.open(absolute.anchor, os.O_RDONLY | os.O_DIRECTORY)
        descriptors.append(directory)
        for component in absolute.parts[1:-1]:
            info = os.stat(component, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                raise RuntimeConfigError("symlink")
            directory = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            descriptors.append(directory)
            if require_private and not sealed(directory):
                raise RuntimeConfigError("permissions")
        descriptor = os.open(absolute.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        descriptors.append(descriptor)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeConfigError("not_regular")
        if require_private and stat.S_IMODE(info.st_mode) & ~0o600:
            raise RuntimeConfigError("permissions")
        if info.st_size > limit:
            raise RuntimeConfigError("too_large")
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            content = stream.read(limit + 1)
        if len(content) > limit:
            raise RuntimeConfigError("too_large")
        return content
    except RuntimeConfigError:
        raise
    except FileNotFoundError:
        raise RuntimeConfigError("missing") from None
    except OSError as error:
        code = "symlink" if error.errno == errno.ELOOP else "unreadable"
        raise RuntimeConfigError(code) from None
    except (ValueError, TypeError):
        raise RuntimeConfigError("path") from None
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def read_runtime_env(path: str | Path) -> dict[str, str]:
    """Read and validate one required private runtime file; never return fallback."""
    if not str(path).strip():
        raise RuntimeConfigError("path")
    return parse_runtime_env(_read_private_file(Path(path)))


def is_application_key(key: str) -> bool:
    return key in APP_KEYS or key.startswith(APP_PREFIXES)


def _integer(values: Mapping[str, str], key: str, default: int, low: int, high: int) -> int:
    raw = values.get(key)
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str):
        raise RuntimeConfigError("schedule")
    stripped = raw.strip()
    if not re.fullmatch(r"[0-9]{1,9}", stripped, re.ASCII):
        raise RuntimeConfigError("schedule")
    value = int(stripped)
    if not low <= value <= high:
        raise RuntimeConfigError("schedule")
    return value


def _validate_ascii_int(raw: str, low: int, high: int, error_code: str) -> None:
    if not raw:
        return
    if not isinstance(raw, str):
        raise RuntimeConfigError(error_code)
    stripped = raw.strip()
    if not re.fullmatch(r"[0-9]{1,9}", stripped, re.ASCII):
        raise RuntimeConfigError(error_code)
    if not low <= int(stripped) <= high:
        raise RuntimeConfigError(error_code)


@dataclass(frozen=True)
class ScheduleSettings:
    timezone: ZoneInfo
    crawler_minute: int
    push_times: frozenset[str]
    weekly_weekday: int
    weekly_hour: int
    weekly_minute: int
    poll_seconds: int
    max_attempts: int

    @property
    def timing_signature(self) -> tuple:
        # Poll/retry tuning and secrets are not schedule changes.
        return (self.timezone.key, self.crawler_minute, self.push_times,
                self.weekly_weekday, self.weekly_hour, self.weekly_minute)


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _resolve_yaml_defaults(
    values: Mapping[str, str],
    *,
    config_root: Path | None = None,
) -> tuple[str, bool, tuple[str, ...], bool]:
    """Read (tz, enabled, default_slot_strings, explicit_yaml_slots) from CONFIG_PATH or config/config.yaml."""
    root = PROJECT_ROOT if config_root is None else Path(config_root)
    default_config = root / "config" / "config.yaml"
    # Weekly report always reads config/config.yaml; setup must ensure it exists as a regular file.
    if config_root is not None and not default_config.is_file():
        raise RuntimeConfigError("schedule")
    raw_path = str(values.get("CONFIG_PATH", "") or "").strip()
    if not raw_path:
        config_path = default_config
    else:
        candidate = Path(raw_path)
        if candidate.is_absolute():
            if config_root is not None:
                # Map container runtime path (/app/...) into the mounted target project root.
                try:
                    rel = candidate.relative_to(PROJECT_ROOT)
                except ValueError:
                    raise RuntimeConfigError("schedule") from None
                config_path = root / rel
            else:
                config_path = candidate
        else:
            config_path = root / candidate
        if config_root is not None:
            try:
                resolved_root = root.resolve(strict=True)
                resolved_cfg = config_path.resolve(strict=True)
                resolved_cfg.relative_to(resolved_root / "config")
            except (OSError, ValueError):
                raise RuntimeConfigError("schedule") from None
    if not config_path.is_file():
        raise RuntimeConfigError("schedule")
    try:
        tz, enabled, slots, explicit_yaml = load_yaml_schedule_defaults(config_path)
    except (DeliveryWindowError, OSError, UnicodeError):
        raise RuntimeConfigError("schedule") from None
    return tz, enabled, tuple(slot.format() for slot in slots), explicit_yaml


def _validate_app_booleans_runtime(values: Mapping[str, str]) -> None:
    for key in ("AI_ANALYSIS_ENABLED", "AI_FILTER_ENABLED", "DEBUG", "SORT_BY_POSITION_FIRST", "SCHEDULE_ENABLED",
                "STORAGE_TXT_ENABLED", "STORAGE_HTML_ENABLED", "PULL_ENABLED"):
        # Match loader._get_env_bool without rewriting the literal environment:
        # whitespace-only means YAML fallback, not an explicit false override.
        if values.get(key, "").strip().lower() not in ("", "true", "false", "1", "0"):
            raise RuntimeConfigError("invalid_schedule_enabled" if key == "SCHEDULE_ENABLED" else "value")


def schedule_settings(
    values: Mapping[str, str],
    *,
    config_root: Path | None = None,
) -> ScheduleSettings:
    yaml_tz, yaml_enabled, yaml_slots, explicit_yaml = _resolve_yaml_defaults(values, config_root=config_root)
    tz = values.get("TIMEZONE") or values.get("TZ") or yaml_tz
    if values.get("TIMEZONE") and values.get("TZ") and values["TIMEZONE"] != values["TZ"]:
        raise RuntimeConfigError("schedule")
    try:
        timezone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise RuntimeConfigError("schedule") from None
    try:
        times = delivery_times(values, default=yaml_slots)
    except DeliveryWindowError as exc:
        raise RuntimeConfigError("delivery_overlap" if exc.code == "overlap" else "schedule") from None
    enabled_raw = str(values.get("SCHEDULE_ENABLED", "") or "").strip().lower()
    if enabled_raw not in ("", "true", "false", "1", "0"):
        raise RuntimeConfigError("value")
    effective_enabled = (enabled_raw in ("true", "1")) if enabled_raw else yaml_enabled
    explicit_empty = (not times) if "PUSH_SLOTS" in values else (explicit_yaml and not times)
    try:
        validate_effective_schedule(
            effective_enabled,
            parse_push_slots(values["PUSH_SLOTS"]) if "PUSH_SLOTS" in values else parse_push_slots(yaml_slots),
            explicit_empty=explicit_empty,
        )
    except DeliveryWindowError as exc:
        raise RuntimeConfigError("disabled_empty_slots" if exc.code == "disabled_empty_slots" else "schedule") from None
    return ScheduleSettings(
        timezone, _integer(values, "CRAWLER_MINUTE", 5, 0, 59), frozenset(times),
        _integer(values, "WEEKLY_WEEKDAY", 6, 0, 6),
        _integer(values, "WEEKLY_HOUR", 12, 0, 23),
        _integer(values, "WEEKLY_MINUTE", 30, 0, 59),
        max(10, _integer(values, "SCHEDULER_POLL_SECONDS", 20, 1, 86400)),
        _integer(values, "SCHEDULER_MAX_ATTEMPTS", 3, 1, 100),
    )


def validate_runtime_values(
    values: Mapping[str, str],
    *,
    config_root: Path | None = None,
) -> None:
    """Validate without side effects; does not require AI or mail credentials."""
    if retired_ai_errors(values):
        raise RuntimeConfigError("retired_ai")
    for key, value in values.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or not is_application_key(key):
            raise RuntimeConfigError("unsupported")
        if not isinstance(value, str) or any(char in value for char in ("\0", "\r", "\n")):
            raise RuntimeConfigError("value")
    if values.get("DOCKER_CONTAINER", "true") != "true" or values.get("STORAGE_BACKEND", "local") != "local":
        raise RuntimeConfigError("locked")
    _validate_app_booleans_runtime(values)
    schedule_settings(values, config_root=config_root)
    for key, low, high in (("EMAIL_SMTP_PORT", 1, 65535),):
        if values.get(key):
            _validate_ascii_int(values[key], low, high, "value")


@dataclass(frozen=True)
class RuntimeSnapshot:
    env: Mapping[str, str] = field(repr=False)
    settings: ScheduleSettings
    external: bool


def load_runtime_config(base_env: Mapping[str, str] | None = None) -> RuntimeSnapshot:
    """Build a complete child environment; never modify os.environ.

    Explicitly empty TRENDRADAR_RUNTIME_ENV is an error, not env-only mode.
    Executable and control variables can only originate from the caller/image.
    """
    base = dict(os.environ if base_env is None else base_env)
    external = RUNTIME_ENV_KEY in base
    if external:
        values = read_runtime_env(base[RUNTIME_ENV_KEY])
        environment = {key: value for key, value in base.items() if key in BASE_ENV_KEYS}
        environment.update(values)
        environment[RUNTIME_ENV_KEY] = base[RUNTIME_ENV_KEY]
    else:
        environment = base
    if retired_ai_errors(environment):
        raise RuntimeConfigError("retired_ai")
    _validate_app_booleans_runtime(environment)
    if environment.get("EMAIL_SMTP_PORT"):
        _validate_ascii_int(environment["EMAIL_SMTP_PORT"], 1, 65535, "value")
    # Resolve business schedules (including YAML timezone) before defaulting TZ.
    settings = schedule_settings(environment)
    if external:
        environment.setdefault("TZ", environment.get("TIMEZONE") or settings.timezone.key)
    environment.update(DOCKER_CONTAINER="true", STORAGE_BACKEND="local")
    return RuntimeSnapshot(MappingProxyType(environment), settings, external)
