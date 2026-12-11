# coding=utf-8
"""
调度器模块

根据统一推送槽位列表（PUSH_SLOTS / config.yaml 的 schedule.push_slots）
解析当前时间应执行的行为：
- 命中槽位窗口（HH:MM - HH:59）时：采集 + 分析 + 推送（对应 current 或 daily），每槽位每日仅一次
- 未命中任何槽位时：仅采集入库
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Tuple

from trendradar.core.push_slots import PushSlot


@dataclass
class ResolvedSchedule:
    """解析后的当前调度结果"""

    period_key: Optional[str]       # 命中的槽位 key，None=默认仅采集
    period_name: Optional[str]      # 槽位展示名称
    day_plan: str                   # 固定为 "push_slots" 或 "disabled"
    collect: bool                   # 是否执行数据采集
    analyze: bool                   # 是否执行 AI 分析
    push: bool                      # 是否发送推送通知
    report_mode: str                # 报告模式 (current / daily)
    once_analyze: bool              # AI 分析是否该槽位每日仅一次
    once_push: bool                 # 推送通知是否该槽位每日仅一次
    business_date: Optional[str] = None  # 解析槽位时冻结的本地业务日期 YYYY-MM-DD
    frequency_file: Optional[str] = None


class Scheduler:
    """
    基于推送槽位（HH:MM:mode）的统一调度器。

    每个槽位自动展开为 HH:MM 至 HH:59 的容错窗口，并开启 once 去重。
    """

    def __init__(
        self,
        schedule_config: Dict[str, Any],
        storage_backend: Any,
        get_time_func: Callable[[], datetime],
        fallback_report_mode: str = "current",
    ):
        self.enabled: bool = bool(schedule_config.get("enabled", True))
        self.slots: Tuple[PushSlot, ...] = tuple(schedule_config.get("push_slots", ()))
        self.storage = storage_backend
        self.get_time = get_time_func
        self.fallback_report_mode = fallback_report_mode

    def resolve(self) -> ResolvedSchedule:
        """解析当前时间对应的调度行为，并冻结本地业务日期。"""
        now = self.get_time()
        business_date = now.strftime("%Y-%m-%d")

        if not self.enabled:
            return ResolvedSchedule(
                period_key=None,
                period_name=None,
                day_plan="disabled",
                collect=True,
                analyze=True,
                push=True,
                report_mode=self.fallback_report_mode,
                once_analyze=False,
                once_push=False,
                business_date=business_date,
            )

        weekday_names = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "日"}
        now_hhmm = now.strftime("%H:%M")

        slot = self._find_active_slot(now_hhmm)

        if slot is not None:
            period_display = f"{slot.name} ({slot.start}-{slot.end})"
            resolved = ResolvedSchedule(
                period_key=slot.key,
                period_name=slot.name,
                day_plan="push_slots",
                collect=True,
                analyze=True,
                push=True,
                report_mode=slot.mode,
                once_analyze=True,
                once_push=True,
                business_date=business_date,
            )
        else:
            period_display = "默认配置（未命中任何推送槽位）"
            resolved = ResolvedSchedule(
                period_key=None,
                period_name=None,
                day_plan="push_slots",
                collect=True,
                analyze=False,
                push=False,
                report_mode="current",
                once_analyze=False,
                once_push=False,
                business_date=business_date,
            )

        print(f"[调度] 星期{weekday_names.get(now.isoweekday(), '?')}，已配置槽位数: {len(self.slots)}")
        print(f"[调度] 当前时间段: {period_display}")

        actions = []
        if resolved.collect:
            actions.append("采集")
        if resolved.analyze:
            actions.append("分析")
        if resolved.push:
            actions.append(f"推送(模式:{resolved.report_mode})")
        print(f"[调度] 行为: {', '.join(actions) if actions else '无'}")

        return resolved

    def _find_active_slot(self, now_hhmm: str) -> Optional[PushSlot]:
        for slot in self.slots:
            if slot.start <= now_hhmm <= slot.end:
                return slot
        return None

    def already_executed(self, period_key: str, action: str, date_str: str) -> bool:
        """检查指定槽位的某个 action 今天是否已执行。"""
        return self.storage.has_period_executed(date_str, period_key, action)

    def record_execution(self, period_key: str, action: str, date_str: str) -> None:
        """记录槽位的 action 执行。"""
        self.storage.record_period_execution(date_str, period_key, action)
