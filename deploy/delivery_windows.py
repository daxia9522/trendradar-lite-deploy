"""Re-export push slot parsing/validation from ``trendradar.core.push_slots``."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_MOD_NAME = "_trendradar_push_slots"
_MOD = sys.modules.get(_MOD_NAME)
if _MOD is None:
    _CORE_PATH = Path(__file__).resolve().parent.parent / "trendradar" / "core" / "push_slots.py"
    _SPEC = importlib.util.spec_from_file_location(_MOD_NAME, _CORE_PATH)
    assert _SPEC is not None and _SPEC.loader is not None
    _MOD = importlib.util.module_from_spec(_SPEC)
    sys.modules[_MOD_NAME] = _MOD
    _SPEC.loader.exec_module(_MOD)

DEFAULT_PUSH_SLOTS = _MOD.DEFAULT_PUSH_SLOTS
VALID_SLOT_MODES = _MOD.VALID_SLOT_MODES
DISABLED_EMPTY_SLOTS_ERROR = _MOD.DISABLED_EMPTY_SLOTS_ERROR
PushSlot = _MOD.PushSlot
DeliveryWindowError = _MOD.DeliveryWindowError
resolve_config_path = _MOD.resolve_config_path
is_valid_time = _MOD.is_valid_time
parse_push_slots = _MOD.parse_push_slots
format_push_slots = _MOD.format_push_slots
resolve_push_slots = _MOD.resolve_push_slots
delivery_times = _MOD.delivery_times
validate_effective_schedule = _MOD.validate_effective_schedule
read_yaml_app_and_schedule = _MOD.read_yaml_app_and_schedule
validate_schedule_section = _MOD.validate_schedule_section
load_yaml_schedule_defaults = _MOD.load_yaml_schedule_defaults

__all__ = [
    "DEFAULT_PUSH_SLOTS",
    "VALID_SLOT_MODES",
    "DISABLED_EMPTY_SLOTS_ERROR",
    "PushSlot",
    "DeliveryWindowError",
    "resolve_config_path",
    "is_valid_time",
    "parse_push_slots",
    "format_push_slots",
    "resolve_push_slots",
    "delivery_times",
    "validate_effective_schedule",
    "read_yaml_app_and_schedule",
    "validate_schedule_section",
    "load_yaml_schedule_defaults",
]
