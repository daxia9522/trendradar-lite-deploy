"""Dependency-free parsing, validation and config reading for push slots.

A push slot has the form ``H:MM:mode`` or ``HH:MM:mode`` where ``mode`` is
``current`` or ``daily`` (normalized to ``HH:MM``). Each slot opens a window
from ``HH:MM`` through ``HH:59``, so two slots cannot share an hour. An empty
slot list is allowed (collection only).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence


DEFAULT_PUSH_SLOTS = "07:00:current,12:00:current,21:00:daily"
VALID_SLOT_MODES = frozenset({"current", "daily"})
DISABLED_EMPTY_SLOTS_ERROR = (
    "SCHEDULE_ENABLED=false（或 schedule.enabled=false）与显式空推送槽位冲突："
    "禁用调度会每次采集都推送，请启用调度并保持空槽位，或移除空槽位。"
)
_TIME_RE = re.compile(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]", re.ASCII)
_SLOT_RE = re.compile(r"([01]?[0-9]|2[0-3]):([0-5][0-9]):(current|daily)", re.ASCII)


@dataclass(frozen=True)
class PushSlot:
    time: str  # HH:MM (ASCII)
    mode: str  # current | daily

    @property
    def hour(self) -> str:
        return self.time[:2]

    @property
    def start(self) -> str:
        return self.time

    @property
    def end(self) -> str:
        return f"{self.time[:2]}:59"

    @property
    def key(self) -> str:
        return f"slot_{self.time.replace(':', '')}_{self.mode}"

    @property
    def name(self) -> str:
        if self.mode == "daily":
            return "全天汇总"
        hour = int(self.time[:2])
        if 5 <= hour <= 10:
            return "早间速览"
        if 11 <= hour <= 14:
            return "午间速览"
        if 15 <= hour <= 20:
            return "傍晚速览"
        return "晚间速览"

    def format(self) -> str:
        return f"{self.time}:{self.mode}"


class DeliveryWindowError(ValueError):
    """Value-free error; callers may translate the stable code for their UI."""

    def __init__(self, code: str):
        self.code = code
        messages = {
            "overlap": "Delivery slots must use different hours; each window ends at HH:59",
            "format": "PUSH_SLOTS must be comma-separated HH:MM:current or HH:MM:daily entries",
            "config_schedule": "config.yaml contains unsupported or invalid schedule fields",
            "disabled_empty_slots": DISABLED_EMPTY_SLOTS_ERROR,
        }
        super().__init__(messages.get(code, messages["format"]))


def resolve_config_path(config_path: str | None = None, env: Mapping[str, str] | None = None) -> str:
    """Resolve effective config.yaml path consistently across loader, AI tasks and CLI doctor."""
    if config_path is None:
        raw = (os.environ if env is None else env).get("CONFIG_PATH", "")
    else:
        raw = str(config_path)
    stripped = raw.strip() if isinstance(raw, str) else ""
    return stripped or "config/config.yaml"


def is_valid_time(value: str) -> bool:
    return bool(isinstance(value, str) and _TIME_RE.fullmatch(value.strip()))


def parse_push_slots(raw: str | Sequence[str] | None) -> tuple[PushSlot, ...]:
    """Parse ``PUSH_SLOTS`` string or YAML list into normalized PushSlot objects."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return ()
        items = [part.strip() for part in stripped.split(",")]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = []
        for entry in raw:
            if not isinstance(entry, str):
                raise DeliveryWindowError("format")
            items.append(entry.strip())
    else:
        raise DeliveryWindowError("format")

    slots: list[PushSlot] = []
    seen_hours: set[str] = set()
    for item in items:
        match = _SLOT_RE.fullmatch(item)
        if not match:
            raise DeliveryWindowError("format")
        hour_raw, minute_raw, mode = match.groups()
        hour = hour_raw.zfill(2)
        if hour in seen_hours:
            raise DeliveryWindowError("overlap")
        seen_hours.add(hour)
        slots.append(PushSlot(time=f"{hour}:{minute_raw}", mode=mode))
    return tuple(slots)


def format_push_slots(slots: Sequence[PushSlot]) -> str:
    return ",".join(slot.format() for slot in slots)


def resolve_push_slots(
    values: Mapping[str, str],
    *,
    default: str | Sequence[str] = DEFAULT_PUSH_SLOTS,
) -> tuple[PushSlot, ...]:
    """Resolve ``PUSH_SLOTS`` from an env mapping (absent -> default, empty -> ())."""
    raw: str | Sequence[str] = values["PUSH_SLOTS"] if "PUSH_SLOTS" in values else default
    return parse_push_slots(raw)


def delivery_times(
    values: Mapping[str, str],
    *,
    default: str | Sequence[str] = DEFAULT_PUSH_SLOTS,
) -> tuple[str, ...]:
    """Return HH:MM launch times for all resolved push slots."""
    return tuple(slot.time for slot in resolve_push_slots(values, default=default))


def validate_effective_schedule(
    enabled: bool,
    slots: Sequence[PushSlot],
    *,
    explicit_empty: bool,
) -> None:
    """Reject disabling scheduling when push slots were explicitly set empty."""
    if not enabled and explicit_empty and not slots:
        raise DeliveryWindowError("disabled_empty_slots")


# ---------------------------------------------------------------------------
# Strict dependency-free reader for top-level `app` and `schedule` in config.yaml
# ---------------------------------------------------------------------------

def _strip_yaml_comment_preserve_ws(line: str) -> str:
    """Strip inline YAML comments inside a selected section without trimming whitespace."""
    quote = None
    escaped = False
    for pos, char in enumerate(line):
        if escaped:
            escaped = False
        elif char == "\\" and quote == '"':
            escaped = True
        elif char in "\"'":
            if quote == char:
                quote = None
            elif quote is None:
                quote = char
        elif char == "#" and quote is None and (pos == 0 or line[pos - 1].isspace()):
            return line[:pos]
    if quote:
        raise DeliveryWindowError("config_schedule")
    return line


def _strip_yaml_comment(line: str) -> str:
    return _strip_yaml_comment_preserve_ws(line).rstrip()


def _parse_yaml_scalar(value: str):
    if value.startswith(('"', "'")):
        if len(value) < 2 or value[-1] != value[0]:
            raise DeliveryWindowError("config_schedule")
        if "\\" in value or value[0] in value[1:-1]:
            raise DeliveryWindowError("config_schedule")
        return value[1:-1]
    if value in ("true", "false"):
        return value == "true"
    if re.fullmatch(r"0|[1-9][0-9]*", value, re.ASCII):
        return int(value)
    return value


def _split_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    quote = None
    depth = 0
    for char in inner:
        if quote:
            cur.append(char)
            if char == quote:
                quote = None
        else:
            if char in ("'", '"'):
                quote = char
                cur.append(char)
            elif char in ("[", "{"):
                depth += 1
                cur.append(char)
            elif char in ("]", "}"):
                depth -= 1
                if depth < 0:
                    raise DeliveryWindowError("config_schedule")
                cur.append(char)
            elif char == "," and depth == 0:
                token = "".join(cur).strip()
                if not token:
                    raise DeliveryWindowError("config_schedule")
                items.append(token)
                cur = []
            else:
                cur.append(char)
    if quote or depth != 0:
        raise DeliveryWindowError("config_schedule")
    token = "".join(cur).strip()
    if token:
        items.append(token)
    elif items:
        raise DeliveryWindowError("config_schedule")
    return items


def _parse_inline_list(value: str) -> list[str]:
    inner = value[1:-1].strip()
    if not inner:
        return []
    result: list[str] = []
    for token in _split_flow_items(inner):
        if token.startswith(("[", "{")):
            raise DeliveryWindowError("config_schedule")
        parsed = _parse_yaml_scalar(token)
        if not isinstance(parsed, str):
            raise DeliveryWindowError("config_schedule")
        result.append(parsed)
    return result


def _parse_inline_mapping(value: str) -> dict:
    inner = value[1:-1]
    if "\t" in inner:
        raise DeliveryWindowError("config_schedule")
    inner = inner.strip()
    if not inner:
        return {}
    mapping: dict = {}
    for token in _split_flow_items(inner):
        if ":" not in token:
            raise DeliveryWindowError("config_schedule")
        key_raw, val_raw = token.split(":", 1)
        if "\t" in key_raw or "\t" in val_raw:
            raise DeliveryWindowError("config_schedule")
        key = _parse_yaml_scalar(key_raw.strip())
        if not isinstance(key, str) or not key or key in mapping:
            raise DeliveryWindowError("config_schedule")
        val = val_raw.strip()
        if val.startswith("[") and val.endswith("]"):
            mapping[key] = _parse_inline_list(val)
        elif val.startswith(("[", "{")):
            raise DeliveryWindowError("config_schedule")
        else:
            mapping[key] = _parse_yaml_scalar(val)
    return mapping


def _normalize_top_key(head: str) -> str | None:
    stripped = head.strip()
    if stripped in ("app", "schedule"):
        return stripped
    if stripped in ('"app"', "'app'"):
        return "app"
    if stripped in ('"schedule"', "'schedule'"):
        return "schedule"
    return None


def read_yaml_app_and_schedule(text: str) -> tuple[dict, dict]:
    """Parse only top-level ``app`` and ``schedule`` sections from config.yaml.

    Unrelated top-level sections (including inline ones containing apostrophes)
    are skipped raw without scanning their quotes. Inside ``app``/``schedule``,
    tabs, duplicate keys, unknown nesting, or malformed syntax raise
    ``DeliveryWindowError("config_schedule")``.
    """
    sections: dict[str, dict] = {}
    section: str | None = None
    section_indent: int | None = None
    list_key: str | None = None
    list_indent: int | None = None
    root_indent: int | None = None

    for raw in text.splitlines():
        if not raw.strip():
            continue
        stripped_leading = raw.lstrip(" \t")
        if stripped_leading.startswith("#"):
            continue
        indent_prefix = raw[: len(raw) - len(stripped_leading)]
        if root_indent is None:
            if "\t" in indent_prefix:
                raise DeliveryWindowError("config_schedule")
            root_indent = len(indent_prefix)
        # Detect top-level keys (at root_indent) BEFORE quote scanning so unrelated
        # sections with apostrophes (e.g. "platforms: {name: People's Daily}") never fail.
        if "\t" not in indent_prefix and len(indent_prefix) == root_indent:
            list_key = None
            list_indent = None
            section_indent = None
            body = raw[root_indent:]
            if ":" not in body:
                section = None
                continue
            head, tail = body.split(":", 1)
            top_key = _normalize_top_key(head)
            if top_key is None:
                section = None
                continue
            if "\t" in head or "\t" in _strip_yaml_comment_preserve_ws(tail):
                raise DeliveryWindowError("config_schedule")
            if top_key in sections:
                raise DeliveryWindowError("config_schedule")
            cleaned_tail = _strip_yaml_comment(tail).strip()
            if not cleaned_tail:
                section = top_key
                sections[section] = {}
            elif cleaned_tail.startswith("{") and cleaned_tail.endswith("}"):
                sections[top_key] = _parse_inline_mapping(cleaned_tail)
                section = None
            else:
                raise DeliveryWindowError("config_schedule")
            continue

        if section is None:
            continue

        if "\t" in indent_prefix:
            raise DeliveryWindowError("config_schedule")
        indent = len(indent_prefix)
        if indent < root_indent:
            raise DeliveryWindowError("config_schedule")
        # Reject tabs anywhere in the non-comment part before trailing whitespace is trimmed.
        raw_no_comment = _strip_yaml_comment_preserve_ws(raw)
        if "\t" in raw_no_comment:
            raise DeliveryWindowError("config_schedule")
        line = raw_no_comment.rstrip()
        if not line.strip():
            continue
        stripped = line[indent:]

        if list_key is not None:
            if stripped.startswith("- ") and (list_indent is None or indent == list_indent):
                if section_indent is not None and indent < section_indent:
                    raise DeliveryWindowError("config_schedule")
                list_indent = indent
                item_raw = stripped[2:]
                item = _parse_yaml_scalar(item_raw.strip())
                if not isinstance(item, str):
                    raise DeliveryWindowError("config_schedule")
                sections[section][list_key].append(item)
                continue
            if stripped.startswith("-"):
                raise DeliveryWindowError("config_schedule")
            list_key = None
            list_indent = None

        if section_indent is None:
            section_indent = indent
        elif indent != section_indent:
            raise DeliveryWindowError("config_schedule")

        if ":" not in stripped:
            raise DeliveryWindowError("config_schedule")
        key_raw, raw_val_with_ws = stripped.split(":", 1)
        key = key_raw.strip()
        raw_val = raw_val_with_ws.strip()
        if not key or key in sections[section]:
            raise DeliveryWindowError("config_schedule")

        if not raw_val:
            sections[section][key] = []
            list_key = key
            list_indent = None
        elif raw_val.startswith("[") and raw_val.endswith("]"):
            sections[section][key] = _parse_inline_list(raw_val)
        elif raw_val.startswith(("[", "{")):
            raise DeliveryWindowError("config_schedule")
        else:
            sections[section][key] = _parse_yaml_scalar(raw_val)

    return sections.get("app", {}), sections.get("schedule", {})


def validate_schedule_section(schedule: object) -> tuple[bool, tuple[PushSlot, ...] | None]:
    """Validate the ``schedule`` mapping from config.yaml.

    Returns ``(enabled, slots_or_None)`` where ``slots_or_None`` is ``None`` if
    ``push_slots`` is omitted in YAML (caller falls back to DEFAULT_PUSH_SLOTS).
    """
    if schedule is None:
        schedule = {}
    if not isinstance(schedule, dict):
        raise DeliveryWindowError("config_schedule")
    if set(schedule) - {"enabled", "push_slots"}:
        raise DeliveryWindowError("config_schedule")
    enabled = schedule.get("enabled", True)
    if not isinstance(enabled, bool):
        raise DeliveryWindowError("config_schedule")
    if "push_slots" not in schedule:
        return enabled, None
    return enabled, parse_push_slots(schedule["push_slots"])


def load_yaml_schedule_defaults(
    config_path: Path,
) -> tuple[str, bool, tuple[PushSlot, ...], bool]:
    """Read ``(timezone, enabled, default_slots, explicit_yaml_slots)`` from config.yaml.

    Uses strict PyYAML loader when PyYAML is available (e.g. app & Docker), and
    falls back to the dependency-free reader during pre-install native setup.
    """
    text = config_path.read_text(encoding="utf-8")
    try:
        from trendradar.ai_config import load_yaml_config
        data = load_yaml_config(text)
        if not isinstance(data, dict):
            raise DeliveryWindowError("config_schedule")
        app = data.get("app") or {}
        schedule = data.get("schedule")
        if not isinstance(app, dict):
            raise DeliveryWindowError("config_schedule")
    except ImportError:
        app, schedule = read_yaml_app_and_schedule(text)
    except DeliveryWindowError:
        raise
    except Exception:
        raise DeliveryWindowError("config_schedule") from None

    tz = str(app.get("timezone", "") or "").strip() or "Asia/Shanghai"
    enabled, slots = validate_schedule_section(schedule)
    explicit_yaml_slots = slots is not None
    if slots is None:
        slots = parse_push_slots(DEFAULT_PUSH_SLOTS)
    return tz, enabled, slots, explicit_yaml_slots
