#!/usr/bin/env python3
"""Dependency-free native terminal menu and opt-in web/Docker setup."""

from __future__ import annotations

import argparse
import getpass
import hmac
import html
import os
import re
import secrets
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Also works when loaded by importlib and when invoked from another directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from envfile import ConfigError, read_env
from delivery_windows import (
    DEFAULT_PUSH_SLOTS,
    DeliveryWindowError,
    format_push_slots,
    is_valid_time,
    parse_push_slots,
)
from ai_settings import (AI_FILE_HELP, AI_SETUP_HELP, GROUP_KEY_FIELDS, GROUP_KEY_FILE_FIELDS, GROUP_ENDPOINT_FIELDS,
                         RETIRED_AI_ENV_KEYS, retired_ai_errors)


SECRET_FIELDS = {"EMAIL_PASSWORD", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY",
                 *GROUP_KEY_FIELDS, *GROUP_KEY_FILE_FIELDS, *GROUP_ENDPOINT_FIELDS, *RETIRED_AI_ENV_KEYS}
APP_BOOLEAN_KEYS = ("DEBUG", "SORT_BY_POSITION_FIRST", "SCHEDULE_ENABLED", "AI_ANALYSIS_ENABLED",
                    "AI_FILTER_ENABLED", "STORAGE_TXT_ENABLED", "STORAGE_HTML_ENABLED", "PULL_ENABLED")
BOOLEAN_KEYS = APP_BOOLEAN_KEYS
NATIVE_ONLY_FIELDS = frozenset(GROUP_KEY_FILE_FIELDS)
FIELDS = [
    ("EMAIL_FROM", "发件邮箱", True, "news@example.com"),
    ("EMAIL_PASSWORD", "邮箱密码或授权码", True, ""),
    ("EMAIL_TO", "收件邮箱", True, "多个地址用逗号分隔"),
    ("EMAIL_SMTP_SERVER", "SMTP 服务器", False, "留空则按发件邮箱自动识别"),
    ("EMAIL_SMTP_PORT", "SMTP 端口", False, "留空则按发件邮箱自动识别"),
    ("AI_ANALYSIS_ENABLED", "启用日报 AI 分析", False, "true / false / 1 / 0；留空沿用 YAML"),
    ("AI_FILTER_ENABLED", "启用 AI 筛选", False, "true / false / 1 / 0；留空沿用 YAML"),
    ("GEMINI_API_KEY", "Gemini 连接组 Key", False, "由 model_groups 中的 api_key_env 引用；不回显"),
    ("CF_API_KEY", "CF 连接组 Key", False, "由 model_groups 中的 api_key_env 引用；不回显"),
    ("CF_API_BASE", "CF 连接组地址", False, "由 api_base_env 引用的完整 HTTP(S) 地址，不自动拼 /v1；不回显"),
    ("GEMINI_API_KEY_FILE", "Gemini 连接组密钥文件路径", False, "native 可选；须在 YAML 使用 api_key_file_env 引用本变量；不读取文件"),
    ("CF_API_KEY_FILE", "CF 连接组密钥文件路径", False, "native 可选；须在 YAML 使用 api_key_file_env 引用本变量；不读取文件"),
    ("PLATFORMS_API_URL", "采集主接口", False, "HTTP(S) URL"),
    ("PLATFORMS_API_FALLBACK_URLS", "采集备用接口", False, "多个 HTTP(S) URL 用逗号分隔"),
    ("TZ", "时区", True, "Asia/Shanghai"),
    ("CRAWLER_MINUTE", "每小时采集分钟", False, "0-59"),
    ("PUSH_SLOTS", "推送槽位", False, f"HH:MM:current 或 HH:MM:daily，逗号分隔；如 {DEFAULT_PUSH_SLOTS}；留空仅采集"),
    ("WEEKLY_WEEKDAY", "周报星期", False, "0=周一，6=周日"),
    ("WEEKLY_HOUR", "周报小时", False, "0-23"),
    ("WEEKLY_MINUTE", "周报分钟", False, "0-59"),
    ("STORAGE_BACKEND", "主数据库模式", False, "local / remote / auto；Docker 固定 local"),
    ("S3_BUCKET_NAME", "R2/S3 存储桶", False, "远程主存储使用的桶名"),
    ("S3_ENDPOINT_URL", "R2/S3 服务地址", False, "远程主存储 HTTP(S) 地址，不嵌入密钥"),
    ("S3_ACCESS_KEY_ID", "R2/S3 Access Key ID", False, "远程主存储凭据；不回显"),
    ("S3_SECRET_ACCESS_KEY", "R2/S3 Secret Access Key", False, "远程主存储凭据；不回显"),
    ("S3_REGION", "R2/S3 区域", False, "可选，R2 通常为 auto"),
]


def _fields_for(deployment: str) -> list[tuple[str, str, bool, str]]:
    """Return fields supported by the selected deployment target."""
    if deployment == "docker":
        return [field for field in FIELDS if field[0] not in NATIVE_ONLY_FIELDS]
    return FIELDS


def render(
    values: dict[str, str],
    errors: list[str] | None = None,
    saved: bool = False,
    deployment: str = "linux",
) -> str:
    sections = {"邮件推送": [], "AI 分析": [], "执行时间": [], "高级配置": [], "存储配置": []}
    for key, label, required, hint in _fields_for(deployment):
        value = "" if key in SECRET_FIELDS else values.get(key, "")
        placeholder = "已保存，留空保持不变，:clear 清空" if key in SECRET_FIELDS and values.get(key) else hint
        input_type = "password" if key in SECRET_FIELDS else "text"
        helper = ""
        if key == "PUSH_SLOTS":
            helper = (
                f'<small class=hint>模板（可直接复制修改）：<code>{html.escape(DEFAULT_PUSH_SLOTS)}</code>'
                '（<code>current</code>=当前热榜，<code>daily</code>=全天汇总；支持 7:30 简写，同小时不可重复）</small>'
            )
            if key not in values:
                placeholder = "未设置（沿用 config.yaml）；输入 :clear 设为仅采集，或粘贴上面模板修改"
                value = ""
            elif not values[key]:
                placeholder = "已显式清空（仅采集不推送）；输入 :inherit 恢复沿用 YAML，或粘贴模板重新启用"
                value = ""
            else:
                value = values[key]
                placeholder = "输入槽位，:clear 设为仅采集，或 :inherit 恢复沿用 YAML"
        if url_field_never_renders(key, value):
            # The raw value stays server-side only; blank submits keep the draft.
            value = ""
            placeholder = "已设置，含凭据，不回显；留空保持不变，输入 :clear 清空"
        if boolean_field_never_renders(key, value):
            value = ""
            placeholder = "无效布尔值，内容隐藏；留空保持不变，输入 :clear 清空"
        field = (
            f'<label><span>{html.escape(label)}{" *" if required else ""}</span>'
            f'{helper}'
            f'<input name="{key}" type="{input_type}" '
            f'value="{html.escape(value)}" placeholder="{html.escape(placeholder)}"'
            f'{" required" if required and not values.get(key) else ""}></label>'
        )
        section = _section_of(key)
        sections[section].append(field)
    section_html = "".join(
        f'<section><h2>{title}</h2>{"".join(fields)}</section>'
        for title, fields in sections.items()
    )
    notice = "<div class=ok>配置已保存，可以关闭此页面。</div>" if saved else ""
    error = ""
    errors = list(dict.fromkeys([*(errors or []), *retired_ai_errors(values)]))
    if errors:
        error = "<div class=error>" + "<br>".join(html.escape(item) for item in errors) + "</div>"
    return f"""<!doctype html>
<html lang="zh-CN"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TrendRadar Lite 配置</title>
<style>
body{{font:16px system-ui,sans-serif;max-width:760px;margin:32px auto;padding:0 18px;color:#17202a;background:#f5f7fa}}
main{{background:white;padding:28px;border:1px solid #d9e0e7;border-radius:8px;box-shadow:0 2px 8px #0001}}
h1{{font-size:24px;margin-top:0}} h2{{font-size:17px;margin:0 0 13px}} p{{color:#52606d}} form{{display:grid;gap:24px}}
section{{display:grid;gap:13px}} label{{display:grid;gap:6px;font-weight:600}} input{{font:inherit;padding:10px;border:1px solid #b8c2cc;border-radius:5px}}
.hint{{font-weight:400;font-size:13px;color:#52606d}} .hint code{{background:#eef2f6;padding:2px 6px;border-radius:4px;user-select:all}}
button{{font:inherit;padding:11px 16px;background:#1769aa;color:white;border:0;border-radius:5px;cursor:pointer}}
.ok{{padding:12px;background:#e3f6e8;color:#176b35;margin:14px 0}} .error{{padding:12px;background:#fde8e8;color:#a11;margin:14px 0}}
</style><main><h1>TrendRadar Lite 配置</h1>
<p>邮件配置为必填，SMTP 服务器和端口可留空自动识别。AI 分析可选，密码和密钥不会回显。</p>
<p>{AI_SETUP_HELP}</p><p>{AI_FILE_HELP if deployment != 'docker' else ''}</p>
{notice}{error}<form method="post">{section_html}<button type="submit">保存配置并继续安装</button>
<button name="_action" value="preview">查看待保存变更</button>
<button name="_action" value="cancel" formnovalidate>取消并退出</button></form></main></html>"""


def validate(values: dict[str, str], deployment: str = "linux", *, check_delivery_windows: bool = True) -> list[str]:
    fields = _fields_for(deployment)
    errors = [f"请填写：{label}" for key, label, required, _hint in fields if required and not values.get(key)]
    errors.extend(retired_ai_errors(values))
    if bool(values.get("EMAIL_SMTP_SERVER")) != bool(values.get("EMAIL_SMTP_PORT")):
        errors.append("EMAIL_SMTP_SERVER 和 EMAIL_SMTP_PORT 必须同时填写，或同时留空")
    for key, *_ in fields:
        if key not in APP_BOOLEAN_KEYS:
            errors.extend(validate_field(key, values.get(key, "")))
    errors.extend(validate_app_booleans(values))
    if values.get("TIMEZONE") and values.get("TZ") and values["TIMEZONE"] != values["TZ"]:
        errors.append("TIMEZONE 与 TZ 冲突；请在时间菜单确认统一时区后保存")
    return errors


def validate_app_booleans(values: dict[str, str]) -> list[str]:
    """Check preserved/hidden app switches too, without requiring menu fields."""
    return [error for key in APP_BOOLEAN_KEYS
            for error in validate_field(key, values.get(key, ""))]


def validate_field(key: str, value: str) -> list[str]:
    # Never interpolate entered values: these diagnostics may reach logs.
    if any(char in value for char in ("\n", "\r", "\0")):
        return [f"{key} 不能包含换行或 NUL"]
    if not value:
        return []
    if key in RETIRED_AI_ENV_KEYS:
        return retired_ai_errors({key: value})
    if key == "PUSH_SLOTS":
        try:
            parse_push_slots(value)
        except DeliveryWindowError as error:
            if error.code == "overlap":
                return ["PUSH_SLOTS 中任意两个推送槽位不能位于同一小时（每个窗口持续至该小时 :59）"]
            return ["PUSH_SLOTS 格式无效，请使用逗号分隔的 HH:MM:current 或 HH:MM:daily（例如 07:00:current,12:00:current,21:00:daily）"]
        return []
    if key == "WEEKLY_TIME":
        return [] if is_valid_time(value) else ["WEEKLY_TIME 必须使用 HH:MM 格式"]
    ranges = {
        "EMAIL_SMTP_PORT": (1, 65535),
        "CRAWLER_MINUTE": (0, 59),
        "WEEKLY_WEEKDAY": (0, 6),
        "WEEKLY_HOUR": (0, 23),
        "WEEKLY_MINUTE": (0, 59),
    }
    if key in ranges:
        minimum, maximum = ranges[key]
        try:
            number = int(value)
        except ValueError:
            return [f"{key} 必须是整数"]
        if not minimum <= number <= maximum:
            return [f"{key} 必须在 {minimum}-{maximum} 之间"]
    if key in BOOLEAN_KEYS and value.strip().lower() not in ("", "true", "false", "1", "0"):
        return [f"{key} 必须是 true/false/1/0，或留空"]
    if key == "STORAGE_BACKEND" and value not in ("local", "remote", "auto"):
        return ["STORAGE_BACKEND 必须是 local、remote 或 auto"]
    if key in (*GROUP_ENDPOINT_FIELDS, "PLATFORMS_API_URL", "PLATFORMS_API_FALLBACK_URLS", "S3_ENDPOINT_URL"):
        urls = value.split(",") if key.endswith("FALLBACK_URLS") else [value]
        for url in urls:
            try:
                parsed = urllib.parse.urlsplit(url.strip())
                valid = parsed.scheme in ("http", "https") and bool(parsed.hostname)
                if key in GROUP_ENDPOINT_FIELDS:
                    valid = (valid and parsed.username is None and parsed.password is None
                             and not parsed.fragment and not any(char.isspace() or ord(char) < 32 for char in url))
                parsed.port
            except ValueError:
                valid = False
            if not valid:
                return [f"{key} 必须是有效的 HTTP(S) 地址"]
    if key in ("TZ", "TIMEZONE"):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            return [f"{key} 必须是有效的 IANA 时区（例如 Asia/Shanghai）"]
    return []


def _section_of(key: str) -> str:
    if key.startswith("S3_") or key == "STORAGE_BACKEND":
        return "存储配置"
    if key in ("PLATFORMS_API_URL", "PLATFORMS_API_FALLBACK_URLS"):
        return "高级配置"
    if key.startswith("EMAIL_"):
        return "邮件推送"
    if key.startswith("AI_") or key in (*GROUP_KEY_FIELDS, *GROUP_KEY_FILE_FIELDS, *GROUP_ENDPOINT_FIELDS):
        return "AI 分析"
    return "执行时间"


def _prompt_field(
    key: str, label: str, required: bool, hint: str, current: dict[str, str]
) -> str:
    """Prompt one field on a terminal; empty input keeps the current value."""
    is_secret = key in SECRET_FIELDS
    has_current = bool(current.get(key))
    if is_secret and has_current:
        note = "已保存，回车保持不变"
    elif is_secret:
        note = hint
    elif has_current:
        note = f"当前 {display_value(key, current[key])}，回车保持不变"
    else:
        note = hint
    label_text = f"{label}{' *' if required else ''}"
    prompt = f"  {label_text}" + (f"（{note}）" if note else "") + ": "
    entered = getpass.getpass(prompt) if is_secret else input(prompt)
    if key not in GROUP_KEY_FIELDS:
        entered = entered.strip()
    if entered == CLEAR_SENTINEL:
        return ""
    if entered == ":cancel":
        return current.get(key, "")
    # Preserve the local storage default when prompting a newly exposed field.
    fallback = current.get(key, "") or ("local" if key == "STORAGE_BACKEND" else "")
    return entered if entered else fallback


MENU_SECTIONS = {
    "1": ("邮件推送", [field[0] for field in FIELDS if field[0].startswith("EMAIL_")]),
    "2": ("AI 开关与连接组变量", ["AI_ANALYSIS_ENABLED", "AI_FILTER_ENABLED", *GROUP_KEY_FIELDS, *GROUP_KEY_FILE_FIELDS, *GROUP_ENDPOINT_FIELDS]),
    "3": ("采集与推送时间", ["CRAWLER_MINUTE", "PUSH_SLOTS", "WEEKLY_WEEKDAY", "WEEKLY_TIME", "TZ"]),
    "4": ("高级配置", ["PLATFORMS_API_URL", "PLATFORMS_API_FALLBACK_URLS"]),
    "6": ("存储配置", ["STORAGE_BACKEND", "S3_BUCKET_NAME", "S3_ENDPOINT_URL",
                      "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "S3_REGION"]),
}
FIELD_MAP = {field[0]: field for field in FIELDS}
FIELD_MAP["WEEKLY_TIME"] = ("WEEKLY_TIME", "周报时间", False, "HH:MM")


def display_value(key: str, value: str) -> str:
    if key in SECRET_FIELDS:
        return "<已设置，隐藏>" if value else "<未设置>"
    if key in BOOLEAN_KEYS:
        if validate_field(key, value):
            return "<无效布尔值，内容隐藏>"
        normalized = value.strip().lower()
        if not normalized:
            return "<使用程序配置>" if key in APP_BOOLEAN_KEYS else "已停用"
        return "已启用" if normalized in ("true", "1") else "已停用"
    if key == "WEEKLY_WEEKDAY" and value in tuple(str(day) for day in range(7)):
        return f"周{'一二三四五六日'[int(value)]}（{value}）"
    if "URL" in key:
        # URLs may embed bearer credentials in their authority or query.
        try:
            if any(urllib.parse.urlsplit(part.strip()).query or "@" in urllib.parse.urlsplit(part.strip()).netloc
                   for part in value.split(",") if part.strip()):
                return "<已设置，含敏感 URL，隐藏>"
        except ValueError:
            return "<已设置，URL 无法解析，隐藏>"
    if not value and key in ("PLATFORMS_API_URL", "PLATFORMS_API_FALLBACK_URLS"):
        return "<使用程序配置>"
    return value or "<未设置>"


CREDENTIAL_URL_FIELDS = ("PLATFORMS_API_URL", "PLATFORMS_API_FALLBACK_URLS", "S3_ENDPOINT_URL")
CLEAR_SENTINEL = ":clear"


def carries_credentials(value: str) -> bool:
    """True when a URL value embeds secrets in userinfo or query parameters."""
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            split = urllib.parse.urlsplit(part)
        except ValueError:
            return True
        if split.query or "@" in split.netloc:
            return True
    return False


def url_field_never_renders(key: str, value: str) -> bool:
    """Public URL inputs may carry bearer credentials; never echo those back."""
    return key in CREDENTIAL_URL_FIELDS and carries_credentials(value)


def boolean_field_never_renders(key: str, value: str) -> bool:
    """A secret accidentally pasted into a switch must not reach a preview."""
    return key in BOOLEAN_KEYS and bool(validate_field(key, value))


def changes_between(before: dict[str, str], after: dict[str, str]) -> dict[str, str]:
    changed = {}
    for key in set(before) | set(after):
        if key == "PUSH_SLOTS":
            if (key in before) != (key in after) or before.get(key, "") != after.get(key, ""):
                changed[key] = after.get(key, "")
        elif before.get(key, "") != after.get(key, ""):
            changed[key] = after.get(key, "")
    return changed


def _display_field_in(key: str, mapping: dict[str, str]) -> str:
    if key == "PUSH_SLOTS":
        if key not in mapping:
            return "<未设置（沿用 config.yaml）>"
        if not mapping[key]:
            return "<已显式清空（仅采集不推送）>"
        return mapping[key]
    return display_value(key, mapping.get(key, ""))


def change_lines(before: dict[str, str], after: dict[str, str]) -> list[str]:
    lines = []
    for key, value in sorted(changes_between(before, after).items()):
        if key in SECRET_FIELDS:
            operation = "将清空" if not value else "将替换" if before.get(key) else "将新增"
            shown = f"{operation}（内容隐藏）"
        else:
            shown = f"{_display_field_in(key, before)} → {_display_field_in(key, after)}"
        lines.append(f"{key}: {shown}")
    return lines


def print_changes(before: dict[str, str], after: dict[str, str]) -> None:
    print("\n[待保存变更]", flush=True)
    print("\n".join(f"  {line}" for line in change_lines(before, after)) or "没有待保存变更。", flush=True)


def _native_value(key: str, values: dict[str, str]) -> str:
    if key == "WEEKLY_TIME":
        hour, minute = values.get("WEEKLY_HOUR", ""), values.get("WEEKLY_MINUTE", "")
        return f"{int(hour):02d}:{int(minute):02d}" if hour.isdigit() and minute.isdigit() else ""
    return values.get(key, "")


def edit_native_field(key: str, values: dict[str, str]) -> None:
    _, label, required, hint = FIELD_MAP[key]
    current = _native_value(key, values)
    while True:
        if key == "PUSH_SLOTS":
            print(f"  模板（可直接复制修改）: {DEFAULT_PUSH_SLOTS}", flush=True)
            print("  说明: current=当前热榜, daily=全天汇总; 支持 7:30 简写; 同小时不可重复", flush=True)
            prompt = (
                f"{label} [{_display_field_in(key, values)}]"
                f"（回车保留，:cancel 取消，:clear 设为仅采集，:inherit 恢复沿用 config.yaml）: "
            )
            entered = input(prompt).strip()
            if entered in ("", ":cancel"):
                return
            if entered == ":inherit":
                values.pop("PUSH_SLOTS", None)
                return
            if entered == ":clear":
                values["PUSH_SLOTS"] = ""
                return
            errors = validate_field(key, entered)
            if errors:
                print("\n".join(errors), flush=True)
                continue
            values[key] = format_push_slots(parse_push_slots(entered))
            return
        note = "1 启用 / 2 禁用" if key in ("AI_ANALYSIS_ENABLED", "AI_FILTER_ENABLED") else hint
        prompt = f"{label} [{display_value(key, current)}]（{note}；回车保留，:cancel 取消"
        prompt += "）: " if required else "，:clear 清空）: "
        entered = getpass.getpass(prompt) if key in SECRET_FIELDS else input(prompt)
        if key not in SECRET_FIELDS:
            entered = entered.strip()
        if entered in ("", ":cancel"):
            return
        if entered == ":clear":
            if required:
                print("必填字段不能清空。", flush=True)
                continue
            entered = ""
        if key in ("AI_ANALYSIS_ENABLED", "AI_FILTER_ENABLED"):
            entered = {"1": "true", "2": "false"}.get(entered, entered.lower())
        errors = validate_field(key, entered)
        if errors:
            print("\n".join(errors), flush=True)
            continue
        if key == "WEEKLY_TIME":
            parts = entered.split(":") if entered else ("", "")
            values["WEEKLY_HOUR"], values["WEEKLY_MINUTE"] = (str(int(v)) if v else "" for v in parts)
        else:
            values[key] = entered
        if key == "TZ" and values.get("TIMEZONE") and values["TIMEZONE"] != entered:
            print("旧 TIMEZONE 会覆盖 TZ。统一后才能应用时间配置。", flush=True)
            if input("同时将 TIMEZONE 统一为此时区？[y/N]: ").strip().lower() == "y":
                values["TIMEZONE"] = entered
        return


def configure_terminal(output: Path, *, application=None, install: bool = False) -> bool:
    from native_config import NativeApplication, SCHEDULE_KEYS
    app = application or NativeApplication(output, install=install)
    before = app.document.values
    values = dict(before)
    if app.document.original is None:
        # Defaults are a proposal in memory only, never a pre-created config file.
        values.update(read_env(app.app_dir / ".env.example"))
    normalize = False
    print("TrendRadar Lite 原生终端配置（仅保存时写磁盘；不会自动测试邮件、AI 或采集）", flush=True)
    print(f"配置文件：{app.document.path}", flush=True)
    for warning in app.schedule.warnings:
        print(f"警告：{warning}", flush=True)
    while True:
        print("\n1 邮件推送\n2 AI 开关与连接组变量\n3 采集与推送时间\n4 高级配置\n5 查看待保存变更\n6 存储配置\ns 保存并应用\nq 放弃修改并退出", flush=True)
        choice = input("选择: ").strip().lower()
        if choice in MENU_SECTIONS:
            title, keys = MENU_SECTIONS[choice]
            if choice == "3":
                for line in app.schedule.describe():
                    print(line, flush=True)
            while True:
                print(f"\n[{title}]", flush=True)
                if choice == "2":
                    print(AI_SETUP_HELP, flush=True)
                    print(AI_FILE_HELP, flush=True)
                if choice == "3":
                    print("n 将检测到的时间补全为明确配置（保存时需确认规范化）；0 返回", flush=True)
                for index, key in enumerate(keys, 1):
                    if key == "PUSH_SLOTS":
                        pending = " [待保存]" if ((key in values) != (key in before) or values.get(key, "") != before.get(key, "")) else ""
                        shown_val = _display_field_in(key, values)
                    else:
                        pending = " [待保存]" if _native_value(key, values) != _native_value(key, before) else ""
                        shown_val = display_value(key, _native_value(key, values))
                    print(f"{index} {FIELD_MAP[key][1]}: {shown_val}{pending}", flush=True)
                selection = input("字段编号（0 返回）: ").strip().lower()
                if selection in ("0", "", "q"):
                    break
                if selection == "n" and choice == "3":
                    if not app.schedule.supported:
                        print("此自定义时间配置不支持自动迁移，请手工处理。", flush=True)
                        continue
                    for key, value in app.schedule.suggested.items():
                        if key in SCHEDULE_KEYS and key != "PUSH_SLOTS" and not values.get(key):
                            values[key] = value
                    if values.get("TIMEZONE") and values.get("TZ") != values["TIMEZONE"]:
                        values["TZ"] = values["TIMEZONE"]
                    normalize = True
                    print("已加入待保存变更，尚未写磁盘。", flush=True)
                elif selection.isdigit() and 1 <= int(selection) <= len(keys):
                    edit_native_field(keys[int(selection) - 1], values)
                else:
                    print("请输入有效字段编号。", flush=True)
        elif choice == "5":
            print_changes(before, values)
            if normalize:
                print("另有待应用变更：将两个 timer 规范化为明确的 TZ 和推送分钟。", flush=True)
        elif choice == "q":
            if changes_between(before, values) or normalize:
                if input("放弃全部未保存修改？[y/N]: ").strip().lower() != "y":
                    continue
            print("已退出，未保存修改。", flush=True)
            return False
        elif choice == "s":
            schedule_changed = normalize or any(key in changes_between(before, values) for key in SCHEDULE_KEYS)
            check_values = dict(values)
            if schedule_changed:
                for key, suggestion in app.schedule.suggested.items():
                    if key == "PUSH_SLOTS":
                        continue
                    elif key not in values or (not values[key] and not before.get(key)):
                        check_values[key] = suggestion
            # Existing missing TZ is legacy state, not permission to silently normalize it.
            if not schedule_changed:
                check_values.setdefault("TZ", values.get("TIMEZONE") or "Asia/Shanghai")
                check_values.pop("TIMEZONE", None)
            # NativeSchedule.prepare validates resolved YAML/env times before
            # any writes; stock defaults here would misclassify custom YAML.
            # An unrelated mail/AI save must not normalize a legacy schedule.
            errors = validate(check_values, check_delivery_windows=False)
            if errors:
                print("\n".join(errors), flush=True)
                continue
            if schedule_changed and app.schedule.warnings:
                print("时间配置将规范化：每个推送槽位窗口从触发时间持续至该小时 :59，timer 显式使用 TZ。", flush=True)
                for warning in app.schedule.warnings:
                    print(f"警告：{warning}", flush=True)
                if input("确认规范化时间配置？[y/N]: ").strip().lower() != "y":
                    continue
                normalize = True
            if normalize:
                for key in SCHEDULE_KEYS:
                    if key in check_values:
                        values[key] = check_values[key]
            print_changes(before, values)
            if input("确认保存并应用？[y/N]: ").strip().lower() != "y":
                continue
            try:
                removed = ("PUSH_SLOTS",) if ("PUSH_SLOTS" in before and "PUSH_SLOTS" not in values) else ()
                result = app.save(values, normalize=normalize, remove=removed)
            except (ConfigError, OSError) as error:
                print(str(error) if isinstance(error, ConfigError) else "保存失败，未完成应用；请检查文件权限与私有备份。", flush=True)
                continue
            print(result, flush=True)
            return True
        else:
            print("请输入有效菜单选项。", flush=True)


def detect_ssh_target(user: str, host: str, ssh_port: int) -> tuple[str, str, int]:
    connection = os.environ.get("SSH_CONNECTION", "").split()
    if not host and len(connection) == 4:
        host = connection[2]
    if ssh_port == 0 and len(connection) == 4 and connection[3].isdigit():
        ssh_port = int(connection[3])
    login_user = user or os.environ.get("SUDO_USER") or os.environ.get("USER") or getpass.getuser()
    return login_user, host or "server", ssh_port or 22


def ssh_tunnel_command(user: str, host: str, ssh_port: int, setup_port: int) -> str:
    port_option = f" -p {ssh_port}" if ssh_port != 22 else ""
    return f"ssh{port_option} -L {setup_port}:127.0.0.1:{setup_port} {user}@{host}"


MAX_FORM_BYTES = 64 * 1024
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
CSRF_FIELD = "_csrf"
REJECTED_PAGE = "请求已拒绝：请在浏览器中重新打开终端提示的 http://127.0.0.1 配置地址后再提交。"


class RequestGuard:
    """Per-session defenses for the unauthenticated setup page.

    Loopback binding stops neither another site's page from submitting a form
    to 127.0.0.1 nor DNS rebinding from reading this page (and its token) under
    a foreign name. Every request must name a loopback or explicitly bound
    host; a POST must also come from this origin and echo the session token.
    """

    def __init__(self, bind_host: str):
        self.token = secrets.token_urlsafe(32)
        self.hosts = LOOPBACK_HOSTS | ({bind_host.lower()} - {"", "0.0.0.0", "::"})

    def trusted(self, headers) -> bool:
        host = (headers.get("Host") or "").lower()
        try:
            if urllib.parse.urlsplit("//" + host).hostname not in self.hosts:
                return False
        except ValueError:
            return False
        origin = headers.get("Origin")
        return origin is None or origin.lower() == "http://" + host

    def token_matches(self, form: dict[str, list[str]]) -> bool:
        return hmac.compare_digest(form.get(CSRF_FIELD, [""])[0].encode(), self.token.encode())

    def stamp(self, page: str) -> str:
        field = f'<input type="hidden" name="{CSRF_FIELD}" value="{html.escape(self.token)}">'
        return page.replace('<form method="post">', '<form method="post">' + field)


def read_form(headers, stream) -> dict[str, list[str]]:
    """Parse one bounded urlencoded body; raises ValueError/UnicodeError."""
    length = int(headers.get("Content-Length", "0"))
    if not 0 <= length <= MAX_FORM_BYTES:
        raise ValueError
    return urllib.parse.parse_qs(stream.read(length).decode("utf-8"), keep_blank_values=True)


def serve(
    output: Path,
    host: str,
    port: int,
    public_port: int,
    ssh_user: str,
    ssh_host: str,
    ssh_port: int,
    *,
    application,
) -> bool:
    document = application.document
    current = dict(document.values)
    if document.original is None:
        current.update(read_env(application.app_dir / ".env.example"))
    done = threading.Event()
    saved = False
    guard = RequestGuard(host)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def send_page(self, body: str, status: int = 200) -> None:
            encoded = guard.stamp(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def page(self, values, errors=None, saved=False):
            page = render(values, errors, saved)
            if application.schedule.warnings:
                notice = "<p>时间配置警告：" + "；".join(html.escape(x) for x in application.schedule.warnings) + "</p>"
                notice += '<label><input type="checkbox" name="_normalize_schedule" value="yes">确认规范化时间配置（每个推送槽位窗口从触发时间持续至该小时 :59，timer 显式使用 TZ）</label>'
                page = page.replace('<form method="post">', '<form method="post">' + notice)
            return page

        def do_GET(self) -> None:
            if not guard.trusted(self.headers):
                self.send_page(REJECTED_PAGE, 403)
                return
            self.send_page(self.page(current))

        def do_POST(self) -> None:
            nonlocal current, saved
            if not guard.trusted(self.headers):
                self.send_page(REJECTED_PAGE, 403)
                return
            try:
                form = read_form(self.headers, self.rfile)
            except (ValueError, UnicodeError):
                self.send_page(self.page(current, ["请求格式无效"]), 400)
                return
            if not guard.token_matches(form):
                self.send_page(REJECTED_PAGE, 403)
                return
            action = form.get("_action", ["save"])[0]
            if action == "cancel":
                self.send_page("已取消，未保存修改；安装不会继续启动服务。")
                done.set()
                return
            submitted = dict(current)
            submitted.update({
                key: form[key][0] if key in SECRET_FIELDS else form[key][0].strip()
                for key, *_rest in _fields_for("linux") if key in form and key != "PUSH_SLOTS"
            })
            if "PUSH_SLOTS" in form:
                entered_slots = form["PUSH_SLOTS"][0].strip()
                if entered_slots == ":inherit":
                    submitted.pop("PUSH_SLOTS", None)
                elif entered_slots == CLEAR_SENTINEL:
                    submitted["PUSH_SLOTS"] = ""
                elif entered_slots:
                    if not validate_field("PUSH_SLOTS", entered_slots):
                        submitted["PUSH_SLOTS"] = format_push_slots(parse_push_slots(entered_slots))
                    else:
                        submitted["PUSH_SLOTS"] = entered_slots
                elif "PUSH_SLOTS" in current:
                    # Empty submit when PUSH_SLOTS was already set means explicit empty (collect-only).
                    submitted["PUSH_SLOTS"] = ""
                else:
                    # Unset (inheriting config.yaml) + blank submit -> keep inheriting.
                    submitted.pop("PUSH_SLOTS", None)
            for key in (*CREDENTIAL_URL_FIELDS, *BOOLEAN_KEYS):
                if key not in form and key not in BOOLEAN_KEYS:
                    continue
                entered = form.get(key, [""])[0].strip()
                if entered == CLEAR_SENTINEL:
                    submitted[key] = ""
                elif not entered and (url_field_never_renders(key, current.get(key, ""))
                                      or boolean_field_never_renders(key, current.get(key, ""))):
                    # Redacted input submitted unchanged: keep the server-side draft.
                    submitted[key] = current[key]
            for key in SECRET_FIELDS - RETIRED_AI_ENV_KEYS:
                if form.get(key) == [CLEAR_SENTINEL]:
                    submitted[key] = ""
                elif key in submitted and not submitted[key] and current.get(key):
                    submitted[key] = current[key]
            normalize = form.get("_normalize_schedule") == ["yes"]
            check_values = dict(submitted)
            from native_config import SCHEDULE_KEYS
            if normalize:
                for key, suggestion in application.schedule.suggested.items():
                    if key == "PUSH_SLOTS":
                        continue
                    elif not submitted.get(key) and not document.values.get(key):
                        submitted[key] = suggestion
                if submitted.get("TIMEZONE") and submitted.get("TZ"):
                    submitted["TIMEZONE"] = submitted["TZ"]
                check_values = dict(submitted)
            elif not any(
                ((key in submitted) != (key in document.values) or submitted.get(key, "") != document.values.get(key, ""))
                if key == "PUSH_SLOTS"
                else submitted.get(key, "") != document.values.get(key, "")
                for key in SCHEDULE_KEYS
            ):
                if not check_values.get("TZ"):
                    check_values["TZ"] = submitted.get("TIMEZONE") or "Asia/Shanghai"
                check_values.pop("TIMEZONE", None)
            # Native schedules use YAML/env resolution in prepare, not stock defaults.
            # Retain redacted drafts across errors/GET/blank retries. Nothing
            # reaches disk until an explicit, valid save.
            current = submitted
            errors = validate(check_values, check_delivery_windows=False)
            if errors:
                self.send_page(self.page(submitted, errors), 400)
                return
            if action == "preview":
                notice = '<pre>[待保存变更]\n' + html.escape("\n".join(change_lines(document.values, current)) or "没有待保存变更。") + '</pre>'
                self.send_page(self.page(current).replace('<form method="post">', notice + '<form method="post">'))
                return
            try:
                removed = ("PUSH_SLOTS",) if ("PUSH_SLOTS" in document.values and "PUSH_SLOTS" not in submitted) else ()
                application.save(submitted, normalize=normalize, remove=removed)
            except (ConfigError, OSError) as error:
                message = str(error) if isinstance(error, ConfigError) else "保存或应用失败，请检查文件权限及私有备份"
                self.send_page(self.page(submitted, [message]), 409)
                return
            saved = True
            self.send_page(self.page(submitted, saved=True))
            done.set()

    server = HTTPServer((host, port), Handler)
    setup_port = public_port or server.server_port
    user, target_host, target_port = detect_ssh_target(ssh_user, ssh_host, ssh_port)
    command = ssh_tunnel_command(user, target_host, target_port, setup_port)
    print(f"配置页面：http://127.0.0.1:{setup_port}/", flush=True)
    print("远程 VPS 请在本机终端直接复制执行：", flush=True)
    print(command, flush=True)
    print("保持该终端运行，再用本机浏览器打开配置页面。", flush=True)
    try:
        while not done.is_set():
            server.handle_request()
    finally:
        server.server_close()
    return saved


def main() -> int:
    parser = argparse.ArgumentParser(description="TrendRadar Lite configuration wizard")
    from native_config import config_home
    parser.add_argument("--output", type=Path, default=config_home() / "trendradar-lite/env")
    parser.add_argument("--unit-dir", type=Path, default=config_home() / "systemd/user")
    parser.add_argument("--install", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--public-port", type=int, default=0)
    parser.add_argument("--ssh-user", default="")
    parser.add_argument("--ssh-host", default="")
    parser.add_argument("--ssh-port", type=int, default=0)
    parser.add_argument("--deployment", choices=("linux", "docker"), default="linux")
    parser.add_argument("--runtime-config", action="store_true", help="Docker runtime/env 分组配置（字面量格式）")
    parser.add_argument(
        "--mode",
        choices=("auto", "terminal", "web"),
        default="auto",
        help="Linux 默认终端菜单；Docker runtime 根据 TTY 选择菜单或网页；web 显式开启网页",
    )
    parser.add_argument("--terminal", action="store_true", help="等价于 --mode terminal")
    parser.add_argument("--web", action="store_true", help="等价于 --mode web")
    args = parser.parse_args()
    if args.runtime_config:
        if args.deployment != "docker":
            parser.error("--runtime-config 仅用于 --deployment docker")
        from docker.docker_configure import main as docker_runtime_main
        return docker_runtime_main(args)
    if args.deployment == "docker":
        parser.error("--deployment docker 必须同时指定 --runtime-config；旧 Docker 配置向导已退役")
    mode = args.mode
    if args.terminal:
        mode = "terminal"
    if args.web:
        mode = "web"
    if mode == "auto":
        mode = "terminal"
    if mode == "terminal":
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            print("原生菜单需要交互式 TTY；未写入配置。请在终端运行 trendradar，或显式使用 --web。", file=sys.stderr)
            return 2
        try:
            from native_config import NativeApplication
            app = NativeApplication(args.output, unit_dir=args.unit_dir, install=args.install)
            saved = configure_terminal(args.output, application=app)
        except (EOFError, KeyboardInterrupt):
            print(
                "终端配置不可用：标准输入已结束或无法交互。"
                "已取消，未保存尚未确认的修改。",
                file=sys.stderr,
                flush=True,
            )
            return 2
        except (ConfigError, OSError) as error:
            print(str(error) if isinstance(error, ConfigError) else "无法读取配置文件", file=sys.stderr)
            return 2
        return 0 if saved else 2
    try:
        from native_config import NativeApplication
        application = NativeApplication(args.output, unit_dir=args.unit_dir, install=args.install)
        saved = serve(
            args.output,
            args.host,
            args.port,
            args.public_port,
            args.ssh_user,
            args.ssh_host,
            args.ssh_port,
            application=application,
        )
    except (EOFError, KeyboardInterrupt, ConfigError, OSError) as error:
        print(str(error) if isinstance(error, ConfigError) else "网页配置已中止，未完成保存", file=sys.stderr)
        return 2
    return 0 if saved else 2


if __name__ == "__main__":
    raise SystemExit(main())
