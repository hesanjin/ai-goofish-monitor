#!/usr/bin/env python3
"""
闲鱼实物标准品「行情采样 → 比价定价 → 晋升蹲货」命令行工作台。

内置三道护号防风控护栏：
1. 串行锁：检测到任意运行中任务即拒绝并发启动；多词手动采样强制词间随机休眠 60~90 秒。
2. 冷却锁：同一关键词 30 分钟内已采样过默认拒绝重复拉起，防止手滑高频刷接口。
3. 错峰调度：批量 seed / promote 自动错开定时任务分钟位，在线自动走 /api/tasks/ 热刷新调度器。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator, Optional

import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.domain.models.task import Task, TaskCreate
from src.infrastructure.persistence.sqlite_task_repository import SqliteTaskRepository
from src.services.arbitrage_service import (
    ArbitrageConfig,
    DEFAULT_SAMPLING_MAX_PAGES,
    DEFAULT_SNIPE_INTERVAL_MINUTES,
    KeywordArbitrageReport,
    MARKET_SAMPLING_PREFIX,
    SNIPE_TASK_PREFIX,
    analyze_keyword_arbitrage,
    build_arbitrage_leaderboard,
    build_sampling_task_create,
    build_sampling_task_name,
    build_snipe_criteria_path,
    build_snipe_task_create,
    build_snipe_task_name,
    get_latest_sampling_time,
    write_snipe_criteria_file,
)

DEFAULT_API_BASE_URL = f"http://127.0.0.1:{os.getenv('SERVER_PORT', '8000')}"
DEFAULT_COOLDOWN_MINUTES = 30
DEFAULT_BETWEEN_MIN_SECONDS = 60.0
DEFAULT_BETWEEN_MAX_SECONDS = 90.0


def _is_api_online(api_url: str, timeout: float = 1.5) -> bool:
    try:
        resp = requests.get(f"{api_url.rstrip('/')}/health", timeout=timeout)
        return resp.status_code == 200
    except Exception:
        return False


def _load_all_tasks(db_path: Optional[str]) -> list[Task]:
    repo = SqliteTaskRepository(db_path=db_path)
    return asyncio.run(repo.find_all())


def _upsert_task(
    task_create: TaskCreate,
    *,
    existing_task: Optional[Task],
    db_path: Optional[str],
    api_url: Optional[str],
) -> tuple[str, str]:
    """创建或更新任务：Web 服务在线时走 /api/tasks/ 自动热重载调度器，离线回退直写 SQLite。"""
    use_api = bool(api_url and db_path is None and _is_api_online(api_url))

    if use_api and api_url:
        base = api_url.rstrip("/")
        if existing_task is None:
            resp = requests.post(
                f"{base}/api/tasks/",
                json=task_create.model_dump(mode="json"),
                timeout=10,
            )
            resp.raise_for_status()
            return "created", "api"

        # 更新已有 AI 任务时不传 description，避免触发 PATCH 路由里耗时的 LLM criteria 重生成
        patch_payload = {
            "enabled": task_create.enabled,
            "max_pages": task_create.max_pages,
            "personal_only": task_create.personal_only,
            "min_price": task_create.min_price,
            "max_price": task_create.max_price,
            "cron": task_create.cron,
            "ai_prompt_base_file": task_create.ai_prompt_base_file,
            "ai_prompt_criteria_file": task_create.ai_prompt_criteria_file,
            "account_state_file": task_create.account_state_file,
            "account_strategy": task_create.account_strategy,
            "free_shipping": task_create.free_shipping,
            "new_publish_option": task_create.new_publish_option,
            "analyze_images": task_create.analyze_images,
        }
        if task_create.decision_mode == "keyword":
            patch_payload["keyword_rules"] = task_create.keyword_rules
        resp = requests.patch(
            f"{base}/api/tasks/{existing_task.id}",
            json=patch_payload,
            timeout=10,
        )
        resp.raise_for_status()
        return "updated", "api"

    repo = SqliteTaskRepository(db_path=db_path)
    if existing_task is None:
        task = Task(**task_create.model_dump(), is_running=False)
        asyncio.run(repo.save(task))
        return "created", "sqlite"

    updated = existing_task.model_copy(
        update={
            "enabled": task_create.enabled,
            "description": task_create.description,
            "analyze_images": task_create.analyze_images,
            "max_pages": task_create.max_pages,
            "personal_only": task_create.personal_only,
            "min_price": task_create.min_price,
            "max_price": task_create.max_price,
            "cron": task_create.cron,
            "ai_prompt_base_file": task_create.ai_prompt_base_file,
            "ai_prompt_criteria_file": task_create.ai_prompt_criteria_file,
            "account_state_file": task_create.account_state_file,
            "account_strategy": task_create.account_strategy,
            "free_shipping": task_create.free_shipping,
            "new_publish_option": task_create.new_publish_option,
            "decision_mode": task_create.decision_mode,
            "keyword_rules": task_create.keyword_rules,
        }
    )
    asyncio.run(repo.save(updated))
    return "updated", "sqlite"


def _fmt_price(val: Optional[float | int]) -> str:
    return f"¥{val:.0f}" if val is not None else "—"


def _fmt_pct(val: Optional[float]) -> str:
    return f"{val * 100:.0f}%" if val is not None else "—"


def format_leaderboard_markdown(reports: list[KeywordArbitrageReport]) -> str:
    verdict_badge = {
        "GO": "🟢 GO",
        "WATCH": "🟡 WATCH",
        "MIXED_SKU": "⚠️ MIXED_SKU",
        "SKIP": "🔴 SKIP",
    }
    lines = [
        "# 闲鱼实物标准品选品比价榜",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | 共评估 {len(reports)} 个关键词",
        "",
    ]
    if not reports:
        lines.append("暂无已采样数据。请先运行 `seed` 和 `sample-once` 采集行情快照。")
        return "\n".join(lines)

    lines.extend(
        [
            "| 结论 | 关键词 | 有效/原始 | P25 / P40锚点 / P50 | 离散度 | 散户比 | 72h上新 | 建议蹲货区间 | 预估净利 | 说明 |",
            "|---|---|---:|---|---:|---:|---:|---|---:|---|",
        ]
    )
    all_drops = []
    for r in reports:
        badge = verdict_badge.get(r.verdict, r.verdict)
        price_band = f"{_fmt_price(r.p25)} / **{_fmt_price(r.p40)}** / {_fmt_price(r.p50)}"
        disp = f"{r.dispersion_ratio:.2f}" if r.dispersion_ratio is not None else "—"
        buy_range = (
            f"¥{r.recommended_min_price}~¥{r.recommended_max_price}"
            if r.recommended_min_price is not None and r.recommended_max_price is not None
            else "—"
        )
        profit = _fmt_price(r.estimated_net_profit)
        lines.append(
            f"| {badge} | {r.keyword} | {r.valid_item_count}/{r.raw_item_count} | "
            f"{price_band} | {disp} | {_fmt_pct(r.retail_seller_ratio)} | "
            f"{_fmt_pct(r.fresh_72h_ratio)} | {buy_range} | {profit} | {r.verdict_reason} |"
        )
        for drop in r.urgent_drops:
            all_drops.append((r.keyword, drop))

    lines.append("")
    lines.append("## 个人急出主动降价抄底清单")
    lines.append("")
    if not all_drops:
        lines.append("暂无满足条件的个人主动降价标的（需要同一词至少 2 轮跨时段采样快照）。")
    else:
        lines.extend(
            [
                "| 关键词 | 现价 | 最高价 → 现价 (跌幅) | 卖家 | 标题 | 链接 |",
                "|---|---:|---|---|---|---|",
            ]
        )
        for kw, d in all_drops:
            title_short = d.title.replace("|", " ").strip()[:36]
            lines.append(
                f"| {kw} | ¥{d.current_price:.0f} | "
                f"¥{d.peak_price:.0f} → ¥{d.current_price:.0f} (-{d.drop_pct * 100:.1f}%) | "
                f"{d.seller} | {title_short} | {d.link} |"
            )

    return "\n".join(lines)


def format_inspect_markdown(report: KeywordArbitrageReport, *, max_rejected: int = 20) -> str:
    lines = [
        f"# 单品行情深度诊断：{report.keyword}",
        "",
        f"- **结论**：`{report.verdict}` — {report.verdict_reason}",
        f"- **快照来源**：`{report.snapshot_source}`（共 {report.run_count} 轮采样，最新：{report.latest_snapshot_at or '无'}）",
        f"- **样本清洗**：原始去重 {report.raw_item_count} 条 → 有效 **{report.valid_item_count}** 条（剔除噪音 {report.rejected_count} 条）",
        f"- **有效价格分位**：P10 {_fmt_price(report.p10)} | P25 {_fmt_price(report.p25)} | **P40锚点 {_fmt_price(report.p40)}** | P50 {_fmt_price(report.p50)} | P75 {_fmt_price(report.p75)}",
        f"- **价格离散度 (P75-P25)/P50**：{f'{report.dispersion_ratio:.2f}' if report.dispersion_ratio is not None else '—'}（>0.45 触发多规格混杂熔断）",
        f"- **卖家结构**：唯一卖家 {report.unique_sellers} 人，散户比 **{_fmt_pct(report.retail_seller_ratio)}**，疑似多件贩子 {report.dealer_seller_count} 人",
        f"- **上新活跃度**：24h 内 {_fmt_pct(report.fresh_24h_ratio)} | 72h 内 {_fmt_pct(report.fresh_72h_ratio)}",
        f"- **建议蹲货区间**：{f'¥{report.recommended_min_price} ~ ¥{report.recommended_max_price}' if report.recommended_max_price else '—'}（预估净利 {_fmt_price(report.estimated_net_profit)}）",
        "",
    ]

    if report.urgent_drops:
        lines.append("## 个人急出主动降价单")
        lines.append("")
        for d in report.urgent_drops:
            lines.append(
                f"- **¥{d.current_price:.0f}**（由 ¥{d.peak_price:.0f} 降 -{d.drop_pct * 100:.1f}%）"
                f" | {d.seller} | {d.title[:50]} | {d.link}"
            )
        lines.append("")

    lines.append(f"## 噪音清洗剔除明细（展示前 {min(len(report.rejected_items), max_rejected)}/{len(report.rejected_items)} 条）")
    lines.append("")
    if not report.rejected_items:
        lines.append("无被剔除样本。")
    else:
        lines.append("| 剔除原因 | 标价 | 卖家 | 标题 |")
        lines.append("|---|---:|---|---|")
        for item in report.rejected_items[:max_rejected]:
            clean_title = item.title.replace("|", " ").strip()[:45]
            lines.append(
                f"| {item.reason} | ¥{item.price:.0f} | {item.seller or '-'} | {clean_title} |"
            )
    return "\n".join(lines)


def cmd_seed(args: argparse.Namespace) -> int:
    existing_tasks = _load_all_tasks(args.db_path)
    existing_by_name = {t.task_name: t for t in existing_tasks}
    sampling_slot = sum(1 for t in existing_tasks if t.task_name.startswith(MARKET_SAMPLING_PREFIX))

    for raw_kw in args.keywords:
        kw = raw_kw.strip()
        if not kw:
            continue
        task_name = build_sampling_task_name(kw)
        existing = existing_by_name.get(task_name)
        if existing and not args.update:
            print(f"[跳过] 采样任务已存在：{task_name}（cron: {existing.cron}），如需覆盖请加 --update")
            continue

        slot = sampling_slot
        if existing is None:
            sampling_slot += 1
        effective_cron = args.cron or (existing.cron if existing is not None else None)
        task_create = build_sampling_task_create(
            kw,
            slot_index=slot,
            max_pages=args.pages,
            account_state_file=args.account,
            cron=effective_cron,
        )
        action, channel = _upsert_task(
            task_create,
            existing_task=existing,
            db_path=args.db_path,
            api_url=args.api_url,
        )
        print(
            f"[OK] {action} ({channel}): {task_create.task_name} | "
            f"pages={task_create.max_pages} | cron='{task_create.cron}' | "
            f"account={task_create.account_state_file or 'auto'}"
        )
    return 0


@contextlib.contextmanager
def _acquire_serial_sample_lock(lock_path: Path) -> Iterator[bool]:
    """跨终端进程级非阻塞互斥锁，彻底杜绝两个采样进程同时操作同一闲鱼账号。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+", encoding="utf-8")
    acquired = False
    try:
        try:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        except ImportError:
            acquired = True
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(Exception):
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def run_sample_once(
    keywords: list[str],
    *,
    db_path: Optional[str] = None,
    cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES,
    between_min: float = DEFAULT_BETWEEN_MIN_SECONDS,
    between_max: float = DEFAULT_BETWEEN_MAX_SECONDS,
    force: bool = False,
    lock_file: Optional[Path] = None,
    now_fn: Callable[[], datetime] = datetime.now,
    sleep_fn: Callable[[float], None] = time.sleep,
    runner_fn: Optional[Callable[[list[str]], int]] = None,
) -> int:
    """安全串行执行单次采样（含进程互斥锁 + 运行中并发锁 + 同词 30 分钟冷却锁 + 词间真人休息）。"""
    resolved_lock = lock_file or (
        Path(db_path).parent / ".arbitrage_sample.lock"
        if db_path
        else REPO_ROOT / "data" / ".arbitrage_sample.lock"
    )
    with _acquire_serial_sample_lock(resolved_lock) as locked:
        if not locked:
            print(
                "[风控拦截] 检测到已有另一个采样进程正在运行，严禁并发调用闲鱼，已拒绝启动。",
                file=sys.stderr,
            )
            return 2

        all_tasks = _load_all_tasks(db_path)
        running_tasks = [t.task_name for t in all_tasks if t.is_running]
        if running_tasks:
            print(
                f"[风控拦截] 检测到已有任务正在运行（{', '.join(running_tasks)}），"
                "为避免同账号并发触发闲鱼风控，已拒绝启动。",
                file=sys.stderr,
            )
            return 2

        tasks_by_name = {t.task_name: t for t in all_tasks}
        executed_count = 0

        for raw_kw in keywords:
            kw = raw_kw.strip()
            if not kw:
                continue
            task_name = build_sampling_task_name(kw)
            if task_name not in tasks_by_name:
                print(
                    f"[错误] 未找到采样任务 '{task_name}'，请先执行："
                    f"python scripts/arbitrage_cli.py seed \"{kw}\"",
                    file=sys.stderr,
                )
                return 1

            if not force and cooldown_minutes > 0:
                last_time = get_latest_sampling_time(kw, db_path=db_path)
                if last_time is not None:
                    elapsed = now_fn() - last_time
                    cooldown_delta = timedelta(minutes=cooldown_minutes)
                    if elapsed < cooldown_delta:
                        remain_min = max(1, int((cooldown_delta - elapsed).total_seconds() // 60) + 1)
                        print(
                            f"[风控冷却] 关键词 '{kw}' 在 {last_time.strftime('%H:%M:%S')} 刚采样过，"
                            f"距今不足 {cooldown_minutes} 分钟（还需约 {remain_min} 分钟），跳过执行。",
                            file=sys.stderr,
                        )
                        return 3

            if executed_count > 0:
                wait_seconds = random.uniform(max(1.0, between_min), max(between_min, between_max))
                print(f"[拟人冷却] 词间串行休息 {wait_seconds:.1f} 秒后再采样下一个词...")
                sleep_fn(wait_seconds)

            cmd = [sys.executable, str(REPO_ROOT / "spider_v2.py"), "--task-name", task_name]
            print(f"[开始采样] 串行执行：{task_name}（零详情页 / 拟人滚动）")
            if runner_fn is not None:
                code = runner_fn(cmd)
            else:
                completed = subprocess.run(cmd, cwd=str(REPO_ROOT), check=False)
                code = completed.returncode

            if code != 0:
                print(
                    f"[终止] 采样任务 '{task_name}' 异常退出（code={code}），立即停止后续词保护账号。",
                    file=sys.stderr,
                )
                return code
            executed_count += 1

    return 0


def cmd_sample_once(args: argparse.Namespace) -> int:
    return run_sample_once(
        args.keywords,
        db_path=args.db_path,
        cooldown_minutes=args.cooldown_min,
        between_min=args.between_min,
        between_max=args.between_max,
        force=args.force,
    )


def _build_config_from_args(args: argparse.Namespace) -> ArbitrageConfig:
    return ArbitrageConfig(
        window_days=args.window_days,
        min_samples=args.min_samples,
        target_margin=args.margin,
        friction_fee=args.fee,
    )


def cmd_report(args: argparse.Namespace) -> int:
    cfg = _build_config_from_args(args)
    reports = build_arbitrage_leaderboard(config=cfg, db_path=args.db_path)
    markdown = format_leaderboard_markdown(reports)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(markdown, encoding="utf-8")
        print(f"[OK] 报表已写入：{out_path}")
    else:
        print(markdown)
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    cfg = _build_config_from_args(args)
    report = analyze_keyword_arbitrage(args.keyword, config=cfg, db_path=args.db_path)
    print(format_inspect_markdown(report, max_rejected=args.max_rejected))
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    cfg = _build_config_from_args(args)
    report = analyze_keyword_arbitrage(args.keyword, config=cfg, db_path=args.db_path)

    existing_tasks = _load_all_tasks(args.db_path)
    snipe_name = build_snipe_task_name(report.keyword)
    existing = next((t for t in existing_tasks if t.task_name == snipe_name), None)
    snipe_slot = sum(1 for t in existing_tasks if t.task_name.startswith(SNIPE_TASK_PREFIX))

    # 先做纯内存校验（含轮询防风控下限与准入评级），全部通过再落盘 criteria 文件
    target_criteria_path = build_snipe_criteria_path(
        report.keyword,
        prompts_dir=args.prompts_dir,
    )
    try:
        task_create = build_snipe_task_create(
            report,
            criteria_file=target_criteria_path,
            slot_index=snipe_slot if existing is None else max(0, snipe_slot - 1),
            interval_minutes=args.interval_min,
            account_state_file=args.account,
            cron=args.cron,
            force=args.force,
        )
    except ValueError as exc:
        print(f"[拒绝晋升] {exc}", file=sys.stderr)
        return 1

    write_snipe_criteria_file(report, prompts_dir=args.prompts_dir)

    action, channel = _upsert_task(
        task_create,
        existing_task=existing,
        db_path=args.db_path,
        api_url=args.api_url,
    )
    print(
        f"[OK] {action} ({channel}): {task_create.task_name}\n"
        f"     收货区间：¥{task_create.min_price} ~ ¥{task_create.max_price}（锚点 P40 ¥{report.p40:.0f}，预估净利 ~¥{report.estimated_net_profit}）\n"
        f"     风控策略：max_pages={task_create.max_pages} | personal_only={task_create.personal_only} | "
        f"free_shipping={task_create.free_shipping} | analyze_images={task_create.analyze_images} | cron='{task_create.cron}'\n"
        f"     标准文件：{task_create.ai_prompt_criteria_file}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="闲鱼实物标准品选品、定价与防风控蹲货 CLI",
    )
    parser.add_argument("--db-path", default=None, help="指定 SQLite 数据库路径（默认 data/app.sqlite3）")
    parser.add_argument("--api-url", default=DEFAULT_API_BASE_URL, help="本地 Web 后台地址（在线时自动热重载调度器）")

    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="批量创建错峰 [行情采样] 任务")
    p_seed.add_argument("keywords", nargs="+", help="一个或多个精确单规格关键词")
    p_seed.add_argument("--pages", type=int, default=DEFAULT_SAMPLING_MAX_PAGES, help="采样页数（默认 2 页，1~5）")
    p_seed.add_argument("--account", default=None, help="绑定的登录态文件路径（如 state/account_1.json）")
    p_seed.add_argument("--cron", default=None, help="自定义 Cron（默认早晚错峰）")
    p_seed.add_argument("--update", action="store_true", help="若任务已存在则覆盖更新")
    p_seed.set_defaults(func=cmd_seed)

    p_sample = sub.add_parser("sample-once", help="按真人节奏串行执行一次行情采样（带 30 分钟防刷冷却锁）")
    p_sample.add_argument("keywords", nargs="+", help="要采样的关键词（多词自动串行且词间休眠 60~90 秒）")
    p_sample.add_argument("--cooldown-min", type=int, default=DEFAULT_COOLDOWN_MINUTES, help="同词最小采样冷却分钟数（默认 30）")
    p_sample.add_argument("--between-min", type=float, default=DEFAULT_BETWEEN_MIN_SECONDS, help="多词间最小休息秒数（默认 60）")
    p_sample.add_argument("--between-max", type=float, default=DEFAULT_BETWEEN_MAX_SECONDS, help="多词间最大休息秒数（默认 90）")
    p_sample.add_argument("--force", action="store_true", help="忽略冷却时间强制执行（谨慎使用）")
    p_sample.set_defaults(func=cmd_sample_once)

    def _add_analysis_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--window-days", type=int, default=3, help="行情统计窗口天数（默认 3 天）")
        p.add_argument("--min-samples", type=int, default=15, help="GO 评级最小有效样本数（默认 15）")
        p.add_argument("--margin", type=float, default=0.18, help="目标毛利率（默认 0.18）")
        p.add_argument("--fee", type=float, default=30.0, help="预估双向邮费与摩擦成本（默认 ¥30）")

    p_report = sub.add_parser("report", help="输出所有已采样词的 Markdown 选品比价榜与急出抄底清单")
    _add_analysis_args(p_report)
    p_report.add_argument("--output", default=None, help="可选：将 Markdown 报表写入指定文件")
    p_report.set_defaults(func=cmd_report)

    p_inspect = sub.add_parser("inspect", help="查看单个关键词的深度定价诊断与噪音清洗明细")
    p_inspect.add_argument("keyword", help="目标关键词")
    _add_analysis_args(p_inspect)
    p_inspect.add_argument("--max-rejected", type=int, default=20, help="最多展示的剔除噪音条数（默认 20）")
    p_inspect.set_defaults(func=cmd_inspect)

    p_promote = sub.add_parser("promote", help="将达标词晋升为错峰 [蹲货狙击] 任务并落盘确定性 AI 标准")
    p_promote.add_argument("keyword", help="目标关键词")
    _add_analysis_args(p_promote)
    p_promote.add_argument("--account", default=None, help="绑定的登录态文件路径")
    p_promote.add_argument("--interval-min", type=int, default=DEFAULT_SNIPE_INTERVAL_MINUTES, help="轮询间隔分钟（15~60，默认 20）")
    p_promote.add_argument("--cron", default=None, help="自定义 Cron")
    p_promote.add_argument("--prompts-dir", default="prompts", help="生成标准文件目录（默认 prompts）")
    p_promote.add_argument("--force", action="store_true", help="即使非 GO 评级也强制生成蹲货任务")
    p_promote.set_defaults(func=cmd_promote)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
