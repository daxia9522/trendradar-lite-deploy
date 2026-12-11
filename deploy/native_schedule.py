"""Read-only native schedule inspection and conservative timer preparation.

Only the hourly/daily + weekly timer shapes and PUSH_SLOTS schedule model are
supported. Unsupported installations remain usable for non-schedule
configuration: ``prepare`` returns {} when no schedule key changed. Inspection
never invokes systemctl; callers own file transactions and daemon reloads.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Support the native launcher's sibling imports and direct importlib loading.
_DEPLOY_DIR = str(Path(__file__).resolve().parent)
if _DEPLOY_DIR not in sys.path:
    sys.path.insert(0, _DEPLOY_DIR)
from delivery_windows import (
    DEFAULT_PUSH_SLOTS,
    DeliveryWindowError,
    format_push_slots,
    load_yaml_schedule_defaults,
    parse_push_slots,
    validate_effective_schedule,
)

DEFAULT_SCHEDULE = {
    "TZ": "Asia/Shanghai",
    "CRAWLER_MINUTE": "5",
    "PUSH_SLOTS": DEFAULT_PUSH_SLOTS,
    "WEEKLY_WEEKDAY": "6",
    "WEEKLY_HOUR": "12",
    "WEEKLY_MINUTE": "30",
}
SCHEDULE_KEYS = tuple(DEFAULT_SCHEDULE)
_CONTROL_KEYS = ("TIMEZONE", "SCHEDULE_ENABLED", "CONFIG_PATH")
TIMER_NAMES = ("trendradar-lite.timer", "trendradar-weekly.timer")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_TIME = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
_ZONE = r"[A-Za-z0-9_+./-]+"
_DAILY = re.compile(rf"\*-\*-\* (\*|[01][0-9]|2[0-3]):([0-5][0-9]):00(?: ({_ZONE}))?", re.ASCII)
_WEEKLY = re.compile(rf"({'|'.join(WEEKDAYS)}) \*-\*-\* ({_TIME}):00(?: ({_ZONE}))?", re.ASCII)


class ScheduleError(ValueError):
    """A schedule is unsupported or requires explicit normalization."""


def _plain(value: object) -> str:
    return "" if value is None else str(value).strip()


def _no_symlink(path: Path) -> None:
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise ScheduleError(f"Symlink is not supported: {candidate}")


def _read(path: Path) -> bytes | None:
    _no_symlink(path)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _check_dropins(unit_dir: Path) -> None:
    names = ("timer.d", "trendradar-.timer.d", *(name + ".d" for name in TIMER_NAMES))
    for name in names:
        path = unit_dir / name
        _no_symlink(path)
        if path.exists() and (not path.is_dir() or any(path.glob("*.conf"))):
            raise ScheduleError(f"Timer drop-ins are not supported: {path}")


def _timer_lines(data: bytes, name: str) -> tuple[list[str], list[int], list[str]]:
    text = data.decode("utf-8")
    lines = text.splitlines(keepends=True)
    section = None
    timer_sections = 0
    indices, calendars = [], []
    for index, raw in enumerate(lines):
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.endswith("\\"):
            raise ScheduleError(f"Unit continuations are not supported: {name}")
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            timer_sections += section == "Timer"
            continue
        if "=" not in line or section is None:
            raise ScheduleError(f"Malformed unit directive in {name}")
        key, value = (part.strip() for part in line.split("=", 1))
        if section == "Timer":
            if key == "OnCalendar":
                if not value:
                    raise ScheduleError(f"OnCalendar resets are not supported: {name}")
                indices.append(index)
                calendars.append(value)
            elif key.startswith("On") or key == "DeferReactivation":
                raise ScheduleError(f"Custom timer trigger {key} is not supported: {name}")
            elif key == "Unit" and value != name.removesuffix(".timer") + ".service":
                raise ScheduleError(f"Custom timer target is not supported: {name}")
    if timer_sections != 1 or not calendars:
        raise ScheduleError(f"Expected one [Timer] section with OnCalendar: {name}")
    return lines, indices, calendars


def _replace_calendars(data: bytes, name: str, calendars: list[str]) -> bytes:
    lines, indices, _ = _timer_lines(data, name)
    newline = "\r\n" if lines[indices[0]].endswith("\r\n") else "\n"
    replacement = "".join(f"OnCalendar={value}{newline}" for value in dict.fromkeys(calendars))
    remove = set(indices)
    return "".join(
        replacement if i == indices[0] else line
        for i, line in enumerate(lines)
        if i == indices[0] or i not in remove
    ).encode("utf-8")


def _fresh_timer(name: str, calendars: list[str]) -> bytes:
    title = "TrendRadar Lite weekly report" if name == TIMER_NAMES[1] else "TrendRadar Lite collection and delivery"
    return (
        f"[Unit]\nDescription=Run {title}\n\n[Timer]\n"
        + "".join(f"OnCalendar={value}\n" for value in dict.fromkeys(calendars))
        + "Persistent=true\nAccuracySec=1min\n\n[Install]\nWantedBy=timers.target\n"
    ).encode("utf-8")


def _validate(values: dict) -> dict[str, str]:
    result = {key: _plain(values.get(key)) for key in SCHEDULE_KEYS}
    for key, low, high in (
        ("CRAWLER_MINUTE", 0, 59),
        ("WEEKLY_WEEKDAY", 0, 6),
        ("WEEKLY_HOUR", 0, 23),
        ("WEEKLY_MINUTE", 0, 59),
    ):
        value = result[key]
        if not re.fullmatch(r"[0-9]{1,2}", value, re.ASCII) or not low <= int(value) <= high:
            raise ScheduleError(f"{key} must be between {low} and {high}")
        result[key] = str(int(value))
    try:
        slots = parse_push_slots(result["PUSH_SLOTS"])
    except DeliveryWindowError as exc:
        raise ScheduleError(str(exc)) from exc
    result["PUSH_SLOTS"] = format_push_slots(slots)
    zone = result["TZ"]
    if not re.fullmatch(_ZONE, zone, re.ASCII) or zone.startswith("/") or ".." in zone.split("/"):
        raise ScheduleError("TZ must be an IANA timezone name")
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ScheduleError(f"Unknown timezone: {zone}") from exc
    if _plain(values.get("TIMEZONE")) and _plain(values["TIMEZONE"]) != zone:
        raise ScheduleError("TIMEZONE overrides TZ; make them agree before changing the schedule")
    return result


class NativeSchedule:
    """Inspect eagerly without subprocesses; prepare bytes without writing."""

    def __init__(self, app_dir: Path, unit_dir: Path, values: dict, runner=None):
        self.app_dir = Path(app_dir)
        self.unit_dir = Path(unit_dir)
        self.initial = dict(values)
        self.suggested = dict(DEFAULT_SCHEDULE)
        self.warnings: list[str] = []
        self.supported = True
        self.runner = runner if runner is not None else subprocess.run
        self._normalization_required = False
        self._original: dict[Path, bytes | None] = {}
        self._config_original: dict[Path, bytes | None] = {}
        self._calendars: dict[str, list[str]] = {}
        self._yaml_slots: str = DEFAULT_PUSH_SLOTS
        self._yaml_enabled: bool = True
        self._yaml_explicit_slots: bool = False
        self._inspect()

    def _warn(self, message: str, *, unsupported=False):
        self.warnings.append(message)
        self._normalization_required = True
        if unsupported:
            self.supported = False

    def _resolve_target_config(self, raw_path: str) -> Path:
        default_cfg = self.app_dir / "config" / "config.yaml"
        if not raw_path or Path(raw_path) in {Path("config/config.yaml"), default_cfg}:
            return default_cfg
        target = Path(raw_path)
        return target if target.is_absolute() else (self.app_dir / target)

    def _inspect_config(self):
        config_path = self.app_dir / "config" / "config.yaml"
        configured_path = _plain(self.initial.get("CONFIG_PATH"))
        target_cfg = self._resolve_target_config(configured_path)
        self._config_original = {config_path: _read(config_path)}
        if target_cfg != config_path:
            self._config_original[target_cfg] = _read(target_cfg)
            raise ScheduleError("Custom CONFIG_PATH is not supported")
        config_data = self._config_original[config_path]
        if config_data is None:
            raise ScheduleError("Missing config.yaml; defaults are not an active schedule")
        try:
            yaml_tz, yaml_enabled, yaml_slots, explicit_yaml = load_yaml_schedule_defaults(config_path)
        except DeliveryWindowError as exc:
            raise ScheduleError(str(exc)) from exc
        self._yaml_enabled = yaml_enabled
        self._yaml_explicit_slots = explicit_yaml
        self._yaml_slots = format_push_slots(yaml_slots)
        self.suggested["TZ"] = yaml_tz or DEFAULT_SCHEDULE["TZ"]
        self.suggested["PUSH_SLOTS"] = self._yaml_slots
        enabled_env = _plain(self.initial.get("SCHEDULE_ENABLED"))
        if enabled_env:
            if enabled_env.lower() not in {"true", "1"}:
                raise ScheduleError("Only enabled schedule is supported")
        elif not yaml_enabled:
            raise ScheduleError("Only enabled schedule is supported")

    def _inspect_timer(self, name: str, data: bytes):
        _, _, calendars = _timer_lines(data, name)
        self._calendars[name] = calendars
        if name == TIMER_NAMES[0]:
            minutes, times, zones = [], [], []
            for calendar in calendars:
                if calendar == "hourly":
                    minutes.append(0)
                    zones.append(None)
                    continue
                match = _DAILY.fullmatch(calendar)
                if not match:
                    raise ScheduleError(f"Unsupported daily OnCalendar: {calendar}")
                hour, minute, zone = match.groups()
                zones.append(zone)
                if hour == "*":
                    minutes.append(int(minute))
                else:
                    times.append(f"{hour}:{minute}")
            if len(minutes) != 1 or len(set(times)) != len(times):
                raise ScheduleError("Ambiguous hourly/daily timer; expected one hourly trigger and unique delivery triggers")
            if len(set(zones)) > 1:
                raise ScheduleError("Mixed timezone expressions in daily timer are not supported")
            self.suggested["CRAWLER_MINUTE"] = str(minutes[0])
        else:
            if len(calendars) != 1 or not (match := _WEEKLY.fullmatch(calendars[0])):
                raise ScheduleError("Unsupported weekly OnCalendar; expected one explicit weekday/time")
            weekday, time_val, _zone = match.groups()
            hour, minute = time_val.split(":")
            self.suggested.update(
                WEEKLY_WEEKDAY=str(WEEKDAYS.index(weekday)),
                WEEKLY_HOUR=str(int(hour)),
                WEEKLY_MINUTE=str(int(minute)),
            )

    def _inspect(self):
        try:
            self._inspect_config()
        except (OSError, UnicodeError, ScheduleError) as exc:
            self._warn(str(exc), unsupported=True)
        try:
            _check_dropins(self.unit_dir)
            for name in TIMER_NAMES:
                path = self.unit_dir / name
                data = _read(path)
                self._original[path] = data
                if data is not None:
                    self._inspect_timer(name, data)
            missing = [path.name for path, data in self._original.items() if data is None]
            if len(missing) == 1:
                self._warn(f"只找到一个 timer，缺少 {missing[0]}；不自动修复不完整安装", unsupported=True)
            elif len(missing) == 2:
                self._warn("两个 timer 均不存在；建议值不代表已生效。明确确认规范化后可以创建定时器")
        except (OSError, UnicodeError, ScheduleError) as exc:
            self._warn(str(exc), unsupported=True)

        # Environment takes precedence over inferred file values.
        for key in SCHEDULE_KEYS:
            if key == "PUSH_SLOTS":
                if "PUSH_SLOTS" in self.initial:
                    self.suggested["PUSH_SLOTS"] = _plain(self.initial["PUSH_SLOTS"])
            elif _plain(self.initial.get(key)):
                self.suggested[key] = _plain(self.initial[key])
        if _plain(self.initial.get("TIMEZONE")):
            if _plain(self.initial.get("TZ")) and _plain(self.initial["TZ"]) != _plain(self.initial["TIMEZONE"]):
                self._warn("TIMEZONE 会覆盖 TZ；程序与定时器的时区配置不一致")
            self.suggested["TZ"] = _plain(self.initial["TIMEZONE"])
        missing_keys = [
            key for key in SCHEDULE_KEYS
            if key != "PUSH_SLOTS" and not _plain(self.initial.get(key))
        ]
        if missing_keys:
            self.warnings.append("env 缺少时间字段；以下字段只有推定值，尚未保存：" + ", ".join(missing_keys))
        try:
            resolved = _validate({**self.initial, **self.suggested})
        except ScheduleError as exc:
            self._warn(str(exc))
            return
        self._check_mismatches(resolved)

    def _check_mismatches(self, values: dict):
        zone = values["TZ"]
        daily = self._calendars.get(TIMER_NAMES[0], [])
        if daily:
            actual_minute = None
            actual_times = set()
            for item in daily:
                if item == "hourly":
                    actual_minute = 0
                    self._warn("日常 timer 使用服务器时区（hourly），未显式指定 TZ；规范化将固定时区")
                    continue
                match = _DAILY.fullmatch(item)
                if not match:
                    return
                hour, minute, actual_zone = match.groups()
                if actual_zone != zone:
                    self._warn(f"日常 timer 时区不一致：{actual_zone or '服务器本地时区'} / {zone}")
                if hour == "*":
                    actual_minute = int(minute)
                else:
                    actual_times.add(f"{hour}:{minute}")
            if actual_minute != int(values["CRAWLER_MINUTE"]):
                self._warn("CRAWLER_MINUTE 与已安装 timer 不一致")
            expected = {slot.time for slot in parse_push_slots(values["PUSH_SLOTS"])}
            # An hourly trigger covers an exact delivery at its own minute.
            uncovered = {t for t in expected if int(t[-2:]) != actual_minute} - actual_times
            if uncovered or actual_times - expected:
                self._warn("已安装的日常推送时刻与 env/config 不一致")
        weekly = self._calendars.get(TIMER_NAMES[1], [])
        if weekly and (match := _WEEKLY.fullmatch(weekly[0])):
            day, time_val, actual_zone = match.groups()
            expected_time = f"{int(values['WEEKLY_HOUR']):02d}:{int(values['WEEKLY_MINUTE']):02d}"
            if day != WEEKDAYS[int(values["WEEKLY_WEEKDAY"])] or time_val != expected_time or actual_zone != zone:
                self._warn("已安装的周报 timer 与 env 时间或时区不一致")

    def describe(self) -> list[str]:
        lines = [
            "调度配置：" + ("已识别" if self.supported else "不支持自动编辑时间"),
            "此处仅检查文件，尚未查询定时器的启用/运行状态。",
        ]
        for name in TIMER_NAMES:
            calendars = self._calendars.get(name)
            lines.append(f"{name}: " + ("; ".join(calendars) if calendars else "不存在或无法识别"))
        lines.append("推定值（不代表已生效）：" + ", ".join(f"{key}={value}" for key, value in self.suggested.items()))
        lines.extend("警告：" + warning for warning in self.warnings)
        return lines

    def check_conflict(self, values: dict) -> None:
        """Validate live config snapshot and disabled+empty conflicts."""
        initial_cfg = _plain(self.initial.get("CONFIG_PATH"))
        effective_cfg = _plain(values.get("CONFIG_PATH")) if "CONFIG_PATH" in values else initial_cfg
        if effective_cfg != initial_cfg:
            raise ScheduleError("Changing CONFIG_PATH is not supported via native save")
        for path, original in self._config_original.items():
            if _read(path) != original:
                raise ScheduleError(f"Schedule files changed since inspection; reopen the menu: {path}")
        target_cfg = self._resolve_target_config(effective_cfg)
        if not target_cfg.is_file():
            raise ScheduleError(f"Config file not found: {target_cfg}")
        try:
            _tz, yaml_enabled, yaml_slots_t, explicit_yaml = load_yaml_schedule_defaults(target_cfg)
        except (DeliveryWindowError, OSError, UnicodeError) as exc:
            raise ScheduleError(str(exc)) from exc
        yaml_slots_str = format_push_slots(yaml_slots_t)

        enabled_raw = _plain(values.get("SCHEDULE_ENABLED")).lower()
        if enabled_raw in ("true", "1"):
            enabled = True
        elif enabled_raw in ("false", "0"):
            enabled = False
        else:
            enabled = yaml_enabled
        if "PUSH_SLOTS" in values:
            raw_slots = _plain(values["PUSH_SLOTS"])
            explicit_empty = not raw_slots
        else:
            raw_slots = yaml_slots_str
            explicit_empty = explicit_yaml and not raw_slots
        try:
            slots = parse_push_slots(raw_slots)
            validate_effective_schedule(enabled, slots, explicit_empty=explicit_empty)
        except DeliveryWindowError as exc:
            raise ScheduleError(str(exc)) from exc

    def prepare(self, values: dict, normalize: bool = False) -> dict[Path, bytes]:
        """Return both proposed timer files, or {} for unrelated/no-op saves."""
        self.check_conflict(values)
        changed = any(
            (
                (key in values) != (key in self.initial)
                or _plain(values.get(key)) != _plain(self.initial.get(key))
            )
            if key == "PUSH_SLOTS"
            else (key in values and _plain(values[key]) != _plain(self.initial.get(key)))
            for key in (*SCHEDULE_KEYS, *_CONTROL_KEYS)
        )
        if not changed and not normalize:
            return {}
        if not self.supported:
            raise ScheduleError(
                "Unsupported native schedule; mail/AI settings may still be saved without changing schedule keys: "
                + "; ".join(self.warnings)
            )
        if self._normalization_required and not normalize:
            raise ScheduleError("Explicit normalize=True is required: " + "; ".join(self.warnings))
        # Separate persisted env overrides from effective timer slots:
        # if PUSH_SLOTS is absent in values, inherit YAML slots rather than initial env.
        combined = {**self.initial, **self.suggested, **values}
        if "PUSH_SLOTS" not in values:
            combined["PUSH_SLOTS"] = self._yaml_slots
        resolved = _validate(combined)
        for key in ("SCHEDULE_ENABLED", "CONFIG_PATH"):
            if key in values and _plain(values[key]) != _plain(self.initial.get(key)):
                raise ScheduleError(f"Changing {key} is not supported by native schedule editing")
        _check_dropins(self.unit_dir)
        for path, original in {**self._original, **self._config_original}.items():
            if _read(path) != original:
                raise ScheduleError(f"Schedule files changed since inspection; reopen the menu: {path}")
        zone = resolved["TZ"]
        slots = parse_push_slots(resolved["PUSH_SLOTS"])
        calendars = {
            TIMER_NAMES[0]: [f"*-*-* *:{int(resolved['CRAWLER_MINUTE']):02d}:00 {zone}"]
                            + [f"*-*-* {slot.time}:00 {zone}" for slot in slots],
            TIMER_NAMES[1]: [
                f"{WEEKDAYS[int(resolved['WEEKLY_WEEKDAY'])]} *-*-* "
                f"{int(resolved['WEEKLY_HOUR']):02d}:{int(resolved['WEEKLY_MINUTE']):02d}:00 {zone}"
            ],
        }
        result = {}
        for name in TIMER_NAMES:
            path = self.unit_dir / name
            original = self._original[path]
            result[path] = (
                _fresh_timer(name, calendars[name]) if original is None
                else _replace_calendars(original, name, calendars[name])
            )
        return result
