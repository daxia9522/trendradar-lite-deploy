# coding=utf-8
"""TrendRadar command-line interface and operational diagnostics."""

import argparse
from contextlib import contextmanager
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Tuple, Optional

try:
    import fcntl
except ImportError:
    fcntl = None


@contextmanager
def _process_run_lock(lock_path: Path):
    """非阻塞进程互斥锁，防止手动执行与定时任务并发写日库/R2。"""
    if fcntl is None:
        yield True
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            locked = False
        yield locked
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


from trendradar.context import AppContext
from trendradar import __version__
from trendradar.core import load_config
from trendradar.core.execution_policy import FORCE_RUN_ENV
from trendradar.daily_flow.runner import DailyRunner


def _record_doctor_result(results: List[Tuple[str, str, str]], status: str, item: str, detail: str) -> None:
    """记录并打印 doctor 检查结果"""
    icon_map = {
        "pass": "✅",
        "warn": "⚠️",
        "fail": "❌",
    }
    icon = icon_map.get(status, "•")
    results.append((status, item, detail))
    print(f"{icon} {item}: {detail}")


def _save_doctor_report(
    results: List[Tuple[str, str, str]],
    pass_count: int,
    warn_count: int,
    fail_count: int,
    config_path: Optional[str],
) -> None:
    """保存 doctor 体检报告到 JSON 文件"""
    report = {
        "version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "config_path": config_path or os.environ.get("CONFIG_PATH", "config/config.yaml"),
        "summary": {
            "pass": pass_count,
            "warn": warn_count,
            "fail": fail_count,
            "ok": fail_count == 0,
        },
        "checks": [
            {"status": status, "item": item, "detail": detail}
            for status, item, detail in results
        ],
    }

    try:
        output_dir = Path("output") / "meta"
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / "doctor_report.json"
        output_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"体检报告已保存: {output_path}")
    except Exception as e:
        print(f"⚠️ 体检报告保存失败: {e}")


def _run_doctor(config_path: Optional[str] = None) -> bool:
    """运行环境体检"""
    print("=" * 60)
    print(f"TrendRadar v{__version__} 环境体检")
    print("=" * 60)

    results: List[Tuple[str, str, str]] = []
    config = None

    # 1) Python 版本检查
    py_ok = sys.version_info >= (3, 10)
    py_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if py_ok:
        _record_doctor_result(results, "pass", "Python版本", f"{py_version} (满足 >= 3.10)")
    else:
        _record_doctor_result(results, "fail", "Python版本", f"{py_version} (不满足 >= 3.10)")

    # 2) 关键文件检查
    from trendradar.core.push_slots import resolve_config_path
    config_path = resolve_config_path(config_path)

    required_files = [
        (config_path, "主配置文件"),
        ("config/frequency_words.txt", "关键词文件"),
    ]

    for path_str, desc in required_files:
        if Path(path_str).exists():
            _record_doctor_result(results, "pass", desc, f"已找到: {path_str}")
        else:
            _record_doctor_result(results, "fail", desc, f"缺失: {path_str}")

    # 3) 配置加载检查
    try:
        config = load_config(config_path)
        _record_doctor_result(results, "pass", "配置加载", f"加载成功: {config_path}")
    except Exception as e:
        _record_doctor_result(results, "fail", "配置加载", f"加载失败: {e}")

    # 后续检查依赖配置对象
    if config:
        # 4) 调度配置检查
        try:
            ctx = AppContext(config)
            schedule = ctx.create_scheduler().resolve()
            detail = f"调度解析成功（report_mode={schedule.report_mode}）"
            _record_doctor_result(results, "pass", "调度配置", detail)
        except Exception as e:
            _record_doctor_result(results, "fail", "调度配置", f"解析失败: {e}")

        # 5) AI 配置检查（按功能场景区分严重级别）
        ai_analysis_enabled = config.get("AI_ANALYSIS", {}).get("ENABLED", False)
        ai_filter_enabled = config.get("AI_FILTER", {}).get("ENABLED", False)
        if ai_analysis_enabled:
            try:
                from trendradar.ai.client import AIClient
                ai_client = AIClient(config.get("AI", {}))
                valid, message = ai_client.validate_config()
                if valid:
                    _record_doctor_result(results, "pass", "AI分析配置", f"模型: {config.get('AI', {}).get('MODEL', '')}")
                    for warning in ai_client.configuration_warnings():
                        _record_doctor_result(results, "warn", "AI分析备用配置", warning)
                else:
                    _record_doctor_result(results, "fail", "AI分析配置", message)
            except Exception as e:
                _record_doctor_result(results, "fail", "AI分析配置", f"校验异常: {e}")
        else:
            _record_doctor_result(results, "warn", "AI分析配置", "未启用 AI 分析，跳过校验")

        if ai_filter_enabled:
            try:
                from trendradar.ai.client import AIClient
                filter_client = AIClient(config.get("AI_FILTER", {}).get("CLIENT", {}))
                valid, message = filter_client.validate_config()
                if valid:
                    _record_doctor_result(results, "pass", "AI筛选配置", f"模型: {filter_client.model}")
                    for warning in filter_client.configuration_warnings():
                        _record_doctor_result(results, "warn", "AI筛选备用配置", warning)
                else:
                    _record_doctor_result(results, "fail", "AI筛选配置", message)
            except Exception as e:
                _record_doctor_result(results, "fail", "AI筛选配置", f"校验异常: {e}")
        else:
            _record_doctor_result(results, "warn", "AI筛选配置", "未启用 AI 筛选，跳过校验")

        # 6) 存储配置检查
        try:
            storage_cfg = config.get("STORAGE", {})
            backend = storage_cfg.get("BACKEND", "auto")
            remote = storage_cfg.get("REMOTE", {})
            missing_remote_keys = [
                k for k in ("BUCKET_NAME", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "ENDPOINT_URL")
                if not remote.get(k)
            ]

            if backend == "remote" and missing_remote_keys:
                _record_doctor_result(
                    results, "fail", "存储配置",
                    f"remote 模式缺少配置: {', '.join(missing_remote_keys)}"
                )
            elif backend == "auto" and os.environ.get("GITHUB_ACTIONS") == "true" and missing_remote_keys:
                _record_doctor_result(
                    results, "warn", "存储配置",
                    "GitHub Actions + auto 模式未完整配置远程存储，可能导致数据丢失"
                )
            else:
                sm = AppContext(config).get_storage_manager()
                _record_doctor_result(results, "pass", "存储配置", f"当前后端: {sm.backend_name}")
        except Exception as e:
            _record_doctor_result(results, "fail", "存储配置", f"检查失败: {e}")

        # 7) 通知渠道配置检查
        channel_details = []
        channel_issues = []
        # GA3：仅邮件
        email_ready = all(
            [
                config.get("EMAIL_FROM"),
                config.get("EMAIL_PASSWORD"),
                config.get("EMAIL_TO"),
            ]
        )
        if email_ready:
            channel_details.append("邮件")
        elif any([config.get("EMAIL_FROM"), config.get("EMAIL_PASSWORD"), config.get("EMAIL_TO")]):
            channel_issues.append("邮件配置不完整（需要 from/password/to 同时配置）")

        if channel_issues and not channel_details:
            _record_doctor_result(results, "fail", "通知配置", "；".join(channel_issues))
        elif channel_issues and channel_details:
            detail = f"可用渠道: {', '.join(channel_details)}；问题: {'；'.join(channel_issues)}"
            _record_doctor_result(results, "warn", "通知配置", detail)
        elif channel_details:
            _record_doctor_result(results, "pass", "通知配置", f"可用渠道: {', '.join(channel_details)}")
        else:
            _record_doctor_result(results, "warn", "通知配置", "未配置任何通知渠道")

        # 8) 输出目录可写检查
        try:
            output_dir = Path("output")
            output_dir.mkdir(parents=True, exist_ok=True)
            probe_file = output_dir / ".doctor_write_probe"
            probe_file.write_text("ok", encoding="utf-8")
            probe_file.unlink(missing_ok=True)
            _record_doctor_result(results, "pass", "输出目录", f"可写: {output_dir}")
        except Exception as e:
            _record_doctor_result(results, "fail", "输出目录", f"不可写: {e}")

    pass_count = sum(1 for status, _, _ in results if status == "pass")
    warn_count = sum(1 for status, _, _ in results if status == "warn")
    fail_count = sum(1 for status, _, _ in results if status == "fail")

    _save_doctor_report(results, pass_count, warn_count, fail_count, config_path)

    print("-" * 60)
    print(f"体检结果: ✅ {pass_count} 项通过  ⚠️ {warn_count} 项警告  ❌ {fail_count} 项失败")
    print("=" * 60)

    if fail_count == 0:
        print("体检通过。")
        return True

    print("体检未通过，请先修复失败项。")
    return False


def _create_test_html_file(ctx: AppContext) -> Optional[str]:
    """创建邮件测试用 HTML 文件"""
    try:
        now = ctx.get_time()
        output_dir = Path("output") / "html" / ctx.format_date()
        output_dir.mkdir(parents=True, exist_ok=True)
        html_path = output_dir / f"notification_test_{ctx.format_time()}.html"
        html_content = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8"><title>TrendRadar 通知测试</title></head>
<body>
<h2>TrendRadar 通知连通性测试</h2>
<p>测试时间：{now.strftime('%Y-%m-%d %H:%M:%S')} ({ctx.timezone})</p>
<p>这是一条测试消息，用于验证邮件渠道是否可达。</p>
</body>
</html>"""
        html_path.write_text(html_content, encoding="utf-8")
        return str(html_path)
    except Exception as e:
        print(f"[测试通知] 创建测试 HTML 失败: {e}")
        return None


def _run_test_notification(config: Dict) -> bool:
    """发送一封测试邮件，直接报告本次投递结果。"""
    from trendradar.notification import NotificationDispatcher

    ctx = AppContext(config)

    try:
        if not all(config.get(key) for key in ("EMAIL_FROM", "EMAIL_PASSWORD", "EMAIL_TO")):
            print("邮件配置不完整，请先在 config.yaml 或环境变量中配置。")
            return False

        dispatcher = NotificationDispatcher(
            config=config,
            get_time_func=ctx.get_time,
        )

        html_file_path = _create_test_html_file(ctx)

        print("=" * 60)
        print("邮件连通性测试")
        print("=" * 60)

        result = dispatcher.send_report(
            report_type="通知连通性测试",
            html_file_path=html_file_path,
        )

        if not result.configured:
            print("邮件配置不完整，请先在 config.yaml 或环境变量中配置。")
            return False

        print("-" * 60)
        if result.unknown:
            print("⚠️ SMTP 提交结果未知，不自动重发；请先核对服务商投递记录。")
            return False
        if result.partially_delivered:
            print("⚠️ 邮件部分投递，不自动重发，请检查拒收原因。")
            return False
        if result.sent:
            print("✅ 邮件测试成功")
        else:
            print("❌ 邮件测试失败")
        return result.sent
    finally:
        ctx.cleanup()


def main() -> int:
    """主程序入口"""
    # 解析命令行参数
    parser = argparse.ArgumentParser(
        description="TrendRadar - 热点新闻聚合与分析工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
调度状态命令:
  --show-schedule        显示当前调度状态（时间段、行为开关）
运行命令:
  --force-run            手动强制执行 AI 分析和推送，忽略时间窗口与 once 去重
诊断命令:
  --doctor               运行环境与配置体检
  --test-notification    发送一封测试邮件

示例:
  python -m trendradar                    # 正常运行
  python -m trendradar --force-run        # 手动强制运行并推送
  python -m trendradar --show-schedule    # 查看当前调度状态
  python -m trendradar --doctor           # 运行一键体检
  python -m trendradar --test-notification # 测试邮件连通性
"""
    )
    parser.add_argument(
        "--force-run",
        action="store_true",
        help="手动强制执行 AI 分析和推送，忽略时间窗口与 once 去重"
    )
    parser.add_argument(
        "--show-schedule",
        action="store_true",
        help="显示当前调度状态"
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="运行环境与配置体检"
    )
    parser.add_argument(
        "--test-notification",
        action="store_true",
        help="发送一封测试邮件"
    )

    args = parser.parse_args()

    debug_mode = False
    try:
        if args.force_run:
            os.environ[FORCE_RUN_ENV] = "1"
            print("[手动运行] 已启用强制模式：忽略分析/推送时间窗口与 once 去重")

        # 处理 doctor 命令（不依赖完整运行流程）
        if args.doctor:
            ok = _run_doctor()
            if not ok:
                raise SystemExit(1)
            return 0

        # 先加载配置
        config = load_config()

        # 处理状态查看命令
        if args.show_schedule:
            ok = _handle_status_commands(config)
            return 0 if ok else 1

        # 处理通知测试命令
        if args.test_notification:
            ok = _run_test_notification(config)
            if not ok:
                raise SystemExit(1)
            return 0

        # 复用已加载的配置，避免重复加载
        data_dir = Path(config.get("STORAGE", {}).get("LOCAL", {}).get("DATA_DIR", "output"))
        lock_path = data_dir / "meta" / ".run.lock"
        with _process_run_lock(lock_path) as acquired:
            if not acquired:
                print(f"⚠️ 检测到另一个 TrendRadar 进程正在运行（锁文件: {lock_path}），本次跳过执行")
                return 0
            analyzer = DailyRunner(config=config)

            # 获取 debug 配置
            debug_mode = analyzer.ctx.config.get("DEBUG", False)
            analyzer.run()
        return 0
    except FileNotFoundError as e:
        print(f"❌ 配置文件错误: {e}")
        print("\n请确保以下文件存在:")
        print("  • config/config.yaml")
        print("  • config/frequency_words.txt")
        print("\n参考项目文档进行正确配置")
        return 1
    except Exception as e:
        print(f"❌ 程序运行错误: {e}")
        if debug_mode:
            raise
        return 1


def _handle_status_commands(config: Dict) -> bool:
    """处理状态查看命令 - 显示当前调度状态"""
    from trendradar.context import AppContext

    ctx = AppContext(config)
    ok = True

    print("=" * 60)
    print(f"TrendRadar v{__version__} 调度状态")
    print("=" * 60)

    try:
        scheduler = ctx.create_scheduler()
        schedule = scheduler.resolve()

        now = ctx.get_time()
        date_str = ctx.format_date()

        print(f"\n⏰ 当前时间: {now.strftime('%Y-%m-%d %H:%M:%S')} ({ctx.timezone})")
        print(f"📅 当前日期: {date_str}")

        print(f"\n📋 调度信息:")
        print(f"  调度模式: {'已启用 (push_slots)' if scheduler.enabled else '已禁用（每次运行均分析并推送）'}")
        if scheduler.enabled:
            if scheduler.slots:
                slots_str = ", ".join(f"{s.time}:{s.mode}" for s in scheduler.slots)
                print(f"  推送槽位: {slots_str}")
            else:
                print(f"  推送槽位: 无（仅采集）")
        if schedule.period_key:
            print(f"  当前槽位: {schedule.period_name or schedule.period_key} ({schedule.period_key})")
        elif not scheduler.enabled:
            print(f"  当前槽位: 调度已禁用（按默认报告模式执行）")
        else:
            print(f"  当前槽位: 无（仅采集）")

        print(f"\n🔧 行为开关:")
        print(f"  采集数据: {'✅ 是' if schedule.collect else '❌ 否'}")
        print(f"  AI 分析:  {'✅ 是' if schedule.analyze else '❌ 否'}")
        print(f"  推送通知: {'✅ 是' if schedule.push else '❌ 否'}")
        print(f"  报告模式: {schedule.report_mode}")

        if schedule.period_key:
            from trendradar.daily_flow.publication import PublicationBeacon
            biz_date = schedule.business_date or date_str
            print(f"\n🔁 一次性控制:")
            if schedule.once_push:
                beacon = PublicationBeacon(ctx.get_storage_manager().data_dir)
                expected_window = f"{biz_date}:{schedule.period_key}"
                already_pushed = beacon.load().get("window") == expected_window
                print(f"  槽位推送（含AI分析）: 仅一次 {'(今日已发送 ⚠️)' if already_pushed else '(今日未发送 ✅)'}")
            else:
                print(f"  槽位推送（含AI分析）: 不限次数")

    except Exception as e:
        ok = False
        print(f"\n❌ 获取调度状态失败: {e}")

    print("\n" + "=" * 60)

    # 清理资源
    ctx.cleanup()
    return ok
