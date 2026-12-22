"""
电子数码热销每日随机计划器与配置管理（HOT-4）。

核心护号特性：
- 每天 04:30（Asia/Shanghai）随机生成当日采样计划，落在 05:00–次日 01:00 窗口内
- 任意两次采样间隔 ≥ min_gap_minutes（默认 12 分钟），避免规律整点与并发
- 每周随机休息 rest_days_per_week 天（默认 1 天），全天不采样
- 计划持久化至 SQLite（arbitrage_hot_plan），重启不重复生成、不补跑已错过的点
- 触发时命中并发锁自动随机顺延 6–12 分钟重试（最多 2 次），超限则跳过
- 触发失败保护（验证码 / 登录失效）时自动熔断暂停当日剩余全部计划
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from src.config import STATE_FILE
from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.infrastructure.persistence.sqlite_connection import (
    get_database_path,
    sqlite_connection,
)
from src.services.arbitrage_hot_catalog import (
    DEFAULT_HOT_SAMPLING_ACCOUNT,
    get_keyword_category,
    resolve_account_state_file,
)
from src.services.arbitrage_hot_service import DEFAULT_HOT_WANT_THRESHOLD
from src.services.arbitrage_service import (
    DEFAULT_SAMPLING_COOLDOWN_MINUTES,
    DEFAULT_SAMPLING_MAX_PAGES,
    MARKET_SAMPLING_PREFIX,
    get_latest_sampling_time,
    get_sampling_cooldown_remaining_minutes,
)
from src.services.price_history_service import normalize_keyword_slug

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

# 与手动 POST /api/arbitrage/sample-once 共享同一把进程内异步启动锁，杜绝自动计划与手动点击并发撞车
SAMPLE_START_LOCK = asyncio.Lock()

HOT_SETTINGS_METADATA_KEY = "arbitrage_hot_settings"
HOT_PLAN_GENERATED_PREFIX = "arbitrage_hot_plan_generated:"
HOT_REST_WEEK_PREFIX = "arbitrage_hot_rest_week:"

MIN_WINDOW_MINUTES = 240  # 至少保留 4 小时窗口
MIN_GAP_MINUTES_FLOOR = 5
MAX_GAP_MINUTES_CEIL = 120
MAX_COLLISION_RETRIES = 2
COLLISION_DEFER_MIN_MINUTES = 6
COLLISION_DEFER_MAX_MINUTES = 12
HIGH_BUDGET_WARNING_THRESHOLD = 30
DAILY_PLAN_GENERATION_HOUR = 4
DAILY_PLAN_GENERATION_MINUTE = 30

_HHMM_RE = re.compile(r"^(\d{2}):(\d{2})$")


@dataclass
class HotPlannerSettings:
    daily_budget: int = 20
    window_start: str = "05:00"
    window_end: str = "01:00"
    min_gap_minutes: int = 12
    rest_days_per_week: int = 1
    max_pages: int = DEFAULT_SAMPLING_MAX_PAGES
    hot_want_threshold: int = DEFAULT_HOT_WANT_THRESHOLD
    sampling_account: str = DEFAULT_HOT_SAMPLING_ACCOUNT

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["high_budget_warning"] = self.daily_budget > HIGH_BUDGET_WARNING_THRESHOLD
        return data


def _now_shanghai(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(SHANGHAI_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=SHANGHAI_TZ)
    return now.astimezone(SHANGHAI_TZ)


def resolve_operational_plan_date(now: Optional[datetime] = None) -> str:
    """解析当前归属的计划运行日（每日 04:30 切日，00:00~04:29 仍归属前一日跨午夜窗口）。"""
    current = _now_shanghai(now)
    if (current.hour, current.minute) < (
        DAILY_PLAN_GENERATION_HOUR,
        DAILY_PLAN_GENERATION_MINUTE,
    ):
        return (current.date() - timedelta(days=1)).isoformat()
    return current.date().isoformat()


def parse_hhmm(value: str) -> tuple[int, int]:
    text = str(value or "").strip()
    match = _HHMM_RE.match(text)
    if not match:
        raise ValueError(f"时间格式无效（{text}），请使用 HH:MM 格式，例如 05:00。")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间超出范围（{text}），小时须在 00~23、分钟须在 00~59。")
    return hour, minute


def compute_window_minutes(window_start: str, window_end: str) -> int:
    """计算窗口时长（分钟），支持跨午夜（例如 05:00 到 01:00 = 1200 分钟）。"""
    sh, sm = parse_hhmm(window_start)
    eh, em = parse_hhmm(window_end)
    start_total = sh * 60 + sm
    end_total = eh * 60 + em
    if end_total <= start_total:
        end_total += 24 * 60
    return end_total - start_total


def validate_hot_settings(
    settings: HotPlannerSettings,
    *,
    state_dir: Optional[str] = None,
    check_account_exists: bool = False,
) -> HotPlannerSettings:
    if not (1 <= int(settings.daily_budget) <= 60):
        raise ValueError("每日采样预算（daily_budget）须在 1~60 之间。")
    sh, sm = parse_hhmm(settings.window_start)
    eh, em = parse_hhmm(settings.window_end)
    start_total = sh * 60 + sm
    end_total = eh * 60 + em
    cutoff_total = DAILY_PLAN_GENERATION_HOUR * 60 + DAILY_PLAN_GENERATION_MINUTE
    if start_total < cutoff_total:
        raise ValueError("采样窗口开始时间须不早于每日 04:30（计划生成时刻）。")
    if end_total <= start_total and end_total > cutoff_total - 10:
        raise ValueError("跨午夜采样窗口结束时间须不晚于次日 04:20（避免跨过次日 04:30 切日时刻）。")
    window_minutes = compute_window_minutes(settings.window_start, settings.window_end)
    if window_minutes < MIN_WINDOW_MINUTES:
        raise ValueError("采样时间窗口至少需保留 4 小时（240 分钟）。")
    if not (MIN_GAP_MINUTES_FLOOR <= int(settings.min_gap_minutes) <= MAX_GAP_MINUTES_CEIL):
        raise ValueError(
            f"最小采样间隔（min_gap_minutes）须在 {MIN_GAP_MINUTES_FLOOR}~{MAX_GAP_MINUTES_CEIL} 分钟之间。"
        )
    if not (0 <= int(settings.rest_days_per_week) <= 2):
        raise ValueError("每周随机休息天数（rest_days_per_week）须在 0~2 之间。")
    if not (1 <= int(settings.max_pages) <= 5):
        raise ValueError("单次采样页数（max_pages）须在 1~5 之间。")
    if not (1 <= int(settings.hot_want_threshold) <= 10000):
        raise ValueError("高热度「想要」阈值（hot_want_threshold）须在 1~10000 之间。")
    account = str(settings.sampling_account or "").strip()
    if not account:
        raise ValueError("热销采样账号（sampling_account）不能为空。")
    if check_account_exists and state_dir is not None:
        resolve_account_state_file(account, state_dir=state_dir, require_exists=True)

    return HotPlannerSettings(
        daily_budget=int(settings.daily_budget),
        window_start=settings.window_start.strip(),
        window_end=settings.window_end.strip(),
        min_gap_minutes=int(settings.min_gap_minutes),
        rest_days_per_week=int(settings.rest_days_per_week),
        max_pages=int(settings.max_pages),
        hot_want_threshold=int(settings.hot_want_threshold),
        sampling_account=account,
    )


def load_hot_settings(*, db_path: Optional[str] = None) -> HotPlannerSettings:
    bootstrap_sqlite_storage(db_path, legacy_config_file=None if db_path else "config.json")
    with sqlite_connection(db_path) as conn:
        row = conn.execute(
            "SELECT value FROM app_metadata WHERE key = ?",
            (HOT_SETTINGS_METADATA_KEY,),
        ).fetchone()
    if row is None:
        return HotPlannerSettings()
    try:
        raw = json.loads(row["value"])
    except (TypeError, ValueError):
        return HotPlannerSettings()
    if not isinstance(raw, dict):
        return HotPlannerSettings()

    defaults = HotPlannerSettings()
    merged = HotPlannerSettings(
        daily_budget=int(raw.get("daily_budget", defaults.daily_budget)),
        window_start=str(raw.get("window_start", defaults.window_start)),
        window_end=str(raw.get("window_end", defaults.window_end)),
        min_gap_minutes=int(raw.get("min_gap_minutes", defaults.min_gap_minutes)),
        rest_days_per_week=int(raw.get("rest_days_per_week", defaults.rest_days_per_week)),
        max_pages=int(raw.get("max_pages", defaults.max_pages)),
        hot_want_threshold=int(raw.get("hot_want_threshold", defaults.hot_want_threshold)),
        sampling_account=str(raw.get("sampling_account", defaults.sampling_account)),
    )
    try:
        return validate_hot_settings(merged)
    except ValueError:
        return defaults


def save_hot_settings(
    settings: HotPlannerSettings,
    *,
    db_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    check_account_exists: bool = False,
) -> HotPlannerSettings:
    validated = validate_hot_settings(
        settings,
        state_dir=state_dir,
        check_account_exists=check_account_exists,
    )
    bootstrap_sqlite_storage(db_path, legacy_config_file=None if db_path else "config.json")
    payload = json.dumps(asdict(validated), ensure_ascii=False)
    with sqlite_connection(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, ?)",
            (HOT_SETTINGS_METADATA_KEY, payload),
        )
        conn.commit()
    return validated


def _iso_week_key(target_date: date) -> str:
    iso = target_date.isocalendar()
    return f"{HOT_REST_WEEK_PREFIX}{iso.year}-W{iso.week:02d}"


def get_or_create_week_rest_days(
    target_date: date,
    rest_days_per_week: int,
    *,
    db_path: Optional[str] = None,
    rng: Optional[random.Random] = None,
) -> list[str]:
    """为 target_date 所在自然周生成并持久化随机休息日列表（重启幂等）。"""
    count = max(0, min(2, int(rest_days_per_week)))
    if count == 0:
        return []

    week_key = _iso_week_key(target_date)
    bootstrap_sqlite_storage(db_path, legacy_config_file=None if db_path else "config.json")
    with sqlite_connection(db_path) as conn:
        row = conn.execute(
            "SELECT value FROM app_metadata WHERE key = ?",
            (week_key,),
        ).fetchone()
        if row is not None:
            try:
                stored = json.loads(row["value"])
                if isinstance(stored, list) and len(stored) == count:
                    return [str(d) for d in stored]
            except (TypeError, ValueError):
                pass

        monday = target_date - timedelta(days=target_date.weekday())
        week_days = [(monday + timedelta(days=i)).isoformat() for i in range(7)]
        generator = rng or random.Random()
        picked = sorted(generator.sample(week_days, count))
        conn.execute(
            "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, ?)",
            (week_key, json.dumps(picked, ensure_ascii=False)),
        )
        conn.commit()
        return picked


def _generate_random_spaced_offsets(
    count: int,
    *,
    window_minutes: int,
    min_gap_minutes: int,
    rng: random.Random,
) -> list[int]:
    """在 [0, window_minutes] 内均匀随机采样 count 个时间偏移，严格保证相邻间隔 >= min_gap_minutes。"""
    if count <= 0:
        return []
    max_fit = window_minutes // min_gap_minutes + 1
    actual = min(count, max_fit)
    slack = window_minutes - (actual - 1) * min_gap_minutes
    raw_points = sorted(rng.randint(0, slack) for _ in range(actual))
    return [raw_points[i] + i * min_gap_minutes for i in range(actual)]


def _load_planner_eligible_keywords(
    *,
    tasks: Optional[Iterable[Any]] = None,
    db_path: Optional[str] = None,
) -> list[str]:
    """读取启用且无固定 Cron 的 [行情采样] 关键词。"""
    candidates: list[str] = []
    seen_slugs: set[str] = set()

    def _consider(task_name: Any, keyword: Any, enabled: Any, cron: Any) -> None:
        if not bool(enabled):
            return
        name = str(task_name or "").strip()
        if not name.startswith(MARKET_SAMPLING_PREFIX):
            return
        if str(cron or "").strip():
            # 带固定 Cron 的手工任务由常规 Cron 调度，不重复进入每日随机计划器
            return
        kw = str(keyword or "").strip()
        if not kw:
            return
        slug = normalize_keyword_slug(kw)
        if slug in seen_slugs:
            return
        seen_slugs.add(slug)
        candidates.append(kw)

    if tasks is not None:
        for task in tasks:
            if isinstance(task, dict):
                _consider(
                    task.get("task_name"),
                    task.get("keyword"),
                    task.get("enabled", True),
                    task.get("cron"),
                )
            else:
                _consider(
                    getattr(task, "task_name", ""),
                    getattr(task, "keyword", ""),
                    getattr(task, "enabled", True),
                    getattr(task, "cron", None),
                )
        return candidates

    bootstrap_sqlite_storage(db_path, legacy_config_file=None if db_path else "config.json")
    with sqlite_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT task_name, keyword, enabled, cron FROM tasks ORDER BY id ASC"
        ).fetchall()
    for row in rows:
        _consider(row["task_name"], row["keyword"], row["enabled"], row["cron"])
    return candidates


def _format_plan_row(row: Any) -> dict[str, Any]:
    keyword = str(row["keyword"])
    return {
        "id": row["id"],
        "plan_date": str(row["plan_date"]),
        "keyword": keyword,
        "category": get_keyword_category(keyword),
        "planned_at": str(row["planned_at"]),
        "status": str(row["status"]),
        "retry_count": int(row["retry_count"] or 0),
        "note": row["note"],
        "updated_at": str(row["updated_at"]),
    }


def get_daily_hot_plan(
    plan_date: Optional[str] = None,
    *,
    db_path: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """查询指定日期（默认当前运行日）的随机采样计划及执行摘要。"""
    resolved_date = plan_date or resolve_operational_plan_date(now)
    bootstrap_sqlite_storage(db_path, legacy_config_file=None if db_path else "config.json")
    gen_key = f"{HOT_PLAN_GENERATED_PREFIX}{resolved_date}"

    with sqlite_connection(db_path) as conn:
        meta_row = conn.execute(
            "SELECT value FROM app_metadata WHERE key = ?",
            (gen_key,),
        ).fetchone()
        rows = conn.execute(
            """
            SELECT *
            FROM arbitrage_hot_plan
            WHERE plan_date = ?
            ORDER BY planned_at ASC, id ASC
            """,
            (resolved_date,),
        ).fetchall()

    items = [_format_plan_row(r) for r in rows]
    is_rest_day = meta_row is not None and str(meta_row["value"]) == "rest_day"
    generated = meta_row is not None

    counts = {"total": len(items), "planned": 0, "done": 0, "skipped": 0, "paused": 0}
    pause_reason: Optional[str] = None
    for item in items:
        st = item["status"]
        if st in counts:
            counts[st] += 1
        if st == "paused" and not pause_reason and item.get("note"):
            pause_reason = str(item["note"])

    return {
        "plan_date": resolved_date,
        "generated": generated,
        "is_rest_day": is_rest_day,
        "paused": counts["paused"] > 0 and counts["planned"] == 0,
        "pause_reason": pause_reason,
        "summary": counts,
        "items": items,
    }


def generate_daily_hot_plan(
    plan_date: Optional[str] = None,
    *,
    tasks: Optional[Iterable[Any]] = None,
    settings: Optional[HotPlannerSettings] = None,
    db_path: Optional[str] = None,
    rng: Optional[random.Random] = None,
    now: Optional[datetime] = None,
    force_regenerate: bool = False,
) -> dict[str, Any]:
    """生成指定日期的随机采样计划（幂等：同一天已生成则直接返回既有计划）。"""
    current_dt = _now_shanghai(now)
    resolved_date_str = plan_date or resolve_operational_plan_date(current_dt)
    target_date = date.fromisoformat(resolved_date_str)
    gen_key = f"{HOT_PLAN_GENERATED_PREFIX}{resolved_date_str}"

    bootstrap_sqlite_storage(db_path, legacy_config_file=None if db_path else "config.json")
    if not force_regenerate:
        with sqlite_connection(db_path) as conn:
            existing_meta = conn.execute(
                "SELECT value FROM app_metadata WHERE key = ?",
                (gen_key,),
            ).fetchone()
        if existing_meta is not None:
            return get_daily_hot_plan(resolved_date_str, db_path=db_path)

    cfg = settings or load_hot_settings(db_path=db_path)
    generator = rng or random.Random()

    rest_days = get_or_create_week_rest_days(
        target_date,
        cfg.rest_days_per_week,
        db_path=db_path,
        rng=generator,
    )
    if resolved_date_str in rest_days:
        with sqlite_connection(db_path) as conn:
            if force_regenerate:
                conn.execute(
                    "DELETE FROM arbitrage_hot_plan WHERE plan_date = ?",
                    (resolved_date_str,),
                )
            conn.execute(
                "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, 'rest_day')",
                (gen_key,),
            )
            conn.commit()
        return get_daily_hot_plan(resolved_date_str, db_path=db_path)

    candidates = _load_planner_eligible_keywords(tasks=tasks, db_path=db_path)
    if not candidates:
        return get_daily_hot_plan(resolved_date_str, db_path=db_path)

    window_minutes = compute_window_minutes(cfg.window_start, cfg.window_end)
    max_fit = window_minutes // cfg.min_gap_minutes + 1
    target_count = min(len(candidates), cfg.daily_budget, max_fit)

    # 优先覆盖最久未采样的词，同优先级用随机打散
    scored_candidates: list[tuple[float, float, str]] = []
    for kw in candidates:
        last_dt = get_latest_sampling_time(kw, db_path=db_path)
        ts_score = last_dt.timestamp() if last_dt is not None else 0.0
        scored_candidates.append((ts_score, generator.random(), kw))
    scored_candidates.sort(key=lambda item: (item[0], item[1]))
    selected_keywords = [kw for _, _, kw in scored_candidates[:target_count]]
    generator.shuffle(selected_keywords)

    offsets = _generate_random_spaced_offsets(
        len(selected_keywords),
        window_minutes=window_minutes,
        min_gap_minutes=cfg.min_gap_minutes,
        rng=generator,
    )
    sh, sm = parse_hhmm(cfg.window_start)
    window_start_dt = datetime(
        target_date.year,
        target_date.month,
        target_date.day,
        sh,
        sm,
        tzinfo=SHANGHAI_TZ,
    )
    now_iso = current_dt.isoformat(timespec="seconds")

    with sqlite_connection(db_path) as conn:
        if force_regenerate:
            conn.execute(
                "DELETE FROM arbitrage_hot_plan WHERE plan_date = ?",
                (resolved_date_str,),
            )
        for kw, offset in zip(selected_keywords, offsets):
            planned_dt = window_start_dt + timedelta(minutes=offset)
            conn.execute(
                """
                INSERT OR IGNORE INTO arbitrage_hot_plan (
                    plan_date, keyword, planned_at, status, retry_count, note, updated_at
                ) VALUES (?, ?, ?, 'planned', 0, NULL, ?)
                """,
                (
                    resolved_date_str,
                    kw,
                    planned_dt.isoformat(timespec="seconds"),
                    now_iso,
                ),
            )
        conn.execute(
            "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, 'generated')",
            (gen_key,),
        )
        conn.commit()

    return get_daily_hot_plan(resolved_date_str, db_path=db_path)


def mark_missed_plan_items_skipped(
    plan_date: Optional[str] = None,
    *,
    now: Optional[datetime] = None,
    db_path: Optional[str] = None,
) -> int:
    """重启或水合计划时，将已过期的 planned 项直接标为 skipped（不补跑）。"""
    current_dt = _now_shanghai(now)
    resolved_date = plan_date or resolve_operational_plan_date(current_dt)
    bootstrap_sqlite_storage(db_path, legacy_config_file=None if db_path else "config.json")

    updated = 0
    now_iso = current_dt.isoformat(timespec="seconds")
    with sqlite_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, planned_at
            FROM arbitrage_hot_plan
            WHERE plan_date = ? AND status = 'planned'
            """,
            (resolved_date,),
        ).fetchall()
        for row in rows:
            try:
                planned_dt = _now_shanghai(datetime.fromisoformat(str(row["planned_at"])))
            except ValueError:
                continue
            if planned_dt < current_dt:
                conn.execute(
                    """
                    UPDATE arbitrage_hot_plan
                    SET status = 'skipped', note = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    ("错过计划时间（重启不补跑）", now_iso, row["id"]),
                )
                updated += 1
        if updated:
            conn.commit()
    return updated


def cancel_planned_keyword(
    keyword: str,
    *,
    plan_date: Optional[str] = None,
    reason: str = "候选词已移除",
    db_path: Optional[str] = None,
    scheduler_service: Any = None,
    now: Optional[datetime] = None,
) -> int:
    """移除候选词时同步取消当日未执行的 planned 计划项及调度 job。"""
    current_dt = _now_shanghai(now)
    resolved_date = plan_date or resolve_operational_plan_date(current_dt)
    target_slug = normalize_keyword_slug(keyword)
    now_iso = current_dt.isoformat(timespec="seconds")

    bootstrap_sqlite_storage(db_path, legacy_config_file=None if db_path else "config.json")
    cancelled_keywords: list[str] = []
    with sqlite_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, keyword
            FROM arbitrage_hot_plan
            WHERE plan_date = ? AND status = 'planned'
            """,
            (resolved_date,),
        ).fetchall()
        for row in rows:
            if normalize_keyword_slug(str(row["keyword"])) == target_slug:
                conn.execute(
                    """
                    UPDATE arbitrage_hot_plan
                    SET status = 'skipped', note = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (reason, now_iso, row["id"]),
                )
                cancelled_keywords.append(str(row["keyword"]))
        if cancelled_keywords:
            conn.commit()

    if scheduler_service is not None and hasattr(scheduler_service, "remove_hot_plan_item_job"):
        for kw in cancelled_keywords or [keyword]:
            with contextlib.suppress(Exception):
                scheduler_service.remove_hot_plan_item_job(resolved_date, kw)
    return len(cancelled_keywords)


def pause_remaining_plan(
    plan_date: str,
    reason: str,
    *,
    db_path: Optional[str] = None,
    scheduler_service: Any = None,
    now: Optional[datetime] = None,
) -> int:
    """触发风控/失败熔断后，暂停当日剩余全部 planned 项并取消对应调度 job。"""
    current_dt = _now_shanghai(now)
    now_iso = current_dt.isoformat(timespec="seconds")
    note = f"触发失败保护暂停今日计划：{reason}"

    bootstrap_sqlite_storage(db_path, legacy_config_file=None if db_path else "config.json")
    with sqlite_connection(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE arbitrage_hot_plan
            SET status = 'paused', note = ?, updated_at = ?
            WHERE plan_date = ? AND status = 'planned'
            """,
            (note, now_iso, plan_date),
        )
        conn.commit()

    if scheduler_service is not None and hasattr(scheduler_service, "remove_hot_plan_jobs"):
        with contextlib.suppress(Exception):
            scheduler_service.remove_hot_plan_jobs(plan_date)
    return int(cursor.rowcount or 0)


def _compute_window_end_dt(plan_date: str, settings: HotPlannerSettings) -> datetime:
    target_date = date.fromisoformat(plan_date)
    sh, sm = parse_hhmm(settings.window_start)
    window_start_dt = datetime(
        target_date.year,
        target_date.month,
        target_date.day,
        sh,
        sm,
        tzinfo=SHANGHAI_TZ,
    )
    window_minutes = compute_window_minutes(settings.window_start, settings.window_end)
    return window_start_dt + timedelta(minutes=window_minutes)


def _is_cli_lock_held(db_path: Optional[str]) -> bool:
    lock_path = Path(db_path or get_database_path()).parent / ".arbitrage_sample.lock"
    if not lock_path.exists():
        return False
    try:
        import fcntl
    except ImportError:
        return False
    try:
        with open(lock_path, "a+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                with contextlib.suppress(Exception):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return False
    except OSError:
        return False


def _has_any_running_task(tasks: Iterable[Any], process_service: Any) -> bool:
    processes = getattr(process_service, "processes", None)
    if isinstance(processes, dict):
        for proc in processes.values():
            if proc is not None and getattr(proc, "returncode", None) is None:
                return True
    is_running_fn = getattr(process_service, "is_running", None)
    for task in tasks:
        tid = getattr(task, "id", None)
        if getattr(task, "is_running", False):
            return True
        if callable(is_running_fn) and tid is not None and is_running_fn(tid):
            return True
    return False


def _update_plan_item(
    plan_date: str,
    keyword: str,
    *,
    status: str,
    note: Optional[str] = None,
    planned_at: Optional[str] = None,
    retry_count: Optional[int] = None,
    now_iso: str,
    db_path: Optional[str] = None,
) -> None:
    with sqlite_connection(db_path) as conn:
        if planned_at is not None and retry_count is not None:
            conn.execute(
                """
                UPDATE arbitrage_hot_plan
                SET status = ?, planned_at = ?, retry_count = ?, note = ?, updated_at = ?
                WHERE plan_date = ? AND keyword = ?
                """,
                (status, planned_at, retry_count, note, now_iso, plan_date, keyword),
            )
        else:
            conn.execute(
                """
                UPDATE arbitrage_hot_plan
                SET status = ?, note = ?, updated_at = ?
                WHERE plan_date = ? AND keyword = ?
                """,
                (status, note, now_iso, plan_date, keyword),
            )
        conn.commit()


async def execute_planned_sample(
    plan_date: str,
    keyword: str,
    *,
    task_service: Any,
    process_service: Any,
    scheduler_service: Any = None,
    db_path: Optional[str] = None,
    rng: Optional[random.Random] = None,
    now: Optional[datetime] = None,
    cooldown_minutes: int = DEFAULT_SAMPLING_COOLDOWN_MINUTES,
) -> dict[str, Any]:
    """执行一条到期的每日随机采样计划（共享并发启动锁，含撞车顺延、窗口护栏、同词冷却与失败熔断）。"""
    resolved_db = db_path or getattr(getattr(task_service, "repository", None), "db_path", None)
    current_dt = _now_shanghai(now)
    now_iso = current_dt.isoformat(timespec="seconds")

    async with SAMPLE_START_LOCK:
        bootstrap_sqlite_storage(resolved_db, legacy_config_file=None if resolved_db else "config.json")
        with sqlite_connection(resolved_db) as conn:
            row = conn.execute(
                """
                SELECT *
                FROM arbitrage_hot_plan
                WHERE plan_date = ? AND keyword = ?
                """,
                (plan_date, keyword),
            ).fetchone()
        if row is None or str(row["status"]) != "planned":
            return {"status": str(row["status"]) if row else "missing", "note": "无需执行"}

        retry_count = int(row["retry_count"] or 0)
        tasks = await task_service.get_all_tasks()
        target_slug = normalize_keyword_slug(keyword)
        sampling_task = next(
            (
                t
                for t in tasks
                if str(getattr(t, "task_name", "")).startswith(MARKET_SAMPLING_PREFIX)
                and normalize_keyword_slug(getattr(t, "keyword", "")) == target_slug
            ),
            None,
        )
        if sampling_task is None or sampling_task.id is None or not sampling_task.enabled:
            note = "采样任务不存在或已停用"
            _update_plan_item(
                plan_date, keyword, status="skipped", note=note, now_iso=now_iso, db_path=resolved_db
            )
            return {"status": "skipped", "note": note}

        # 1. 失败保护熔断检查（验证码 / 登录失效 -> 暂停今日全部剩余计划）
        guard = getattr(process_service, "failure_guard", None)
        cookie_path = (sampling_task.account_state_file or "").strip() or (
            STATE_FILE if os.path.exists(STATE_FILE) else None
        )
        if guard is not None:
            decision = guard.should_skip_start(sampling_task.task_name, cookie_path=cookie_path)
            if decision.skip:
                paused_count = pause_remaining_plan(
                    plan_date,
                    decision.reason or "连续失败保护",
                    db_path=resolved_db,
                    scheduler_service=scheduler_service,
                    now=current_dt,
                )
                return {
                    "status": "paused",
                    "note": f"触发失败保护暂停今日计划：{decision.reason}",
                    "paused_count": paused_count,
                }

        # 2. 账号文件存在性检查
        bound_file = (sampling_task.account_state_file or "").strip()
        if bound_file and not os.path.exists(bound_file):
            paused_count = pause_remaining_plan(
                plan_date,
                f"绑定账号登录态文件缺失（{bound_file}）",
                db_path=resolved_db,
                scheduler_service=scheduler_service,
                now=current_dt,
            )
            return {"status": "paused", "note": "账号文件缺失", "paused_count": paused_count}

        # 3. 并发撞车检查 -> 随机顺延 6~12 分钟（最多重试 2 次且不得越过今日窗口结束时间）
        if _is_cli_lock_held(resolved_db) or _has_any_running_task(tasks, process_service):
            if retry_count < MAX_COLLISION_RETRIES:
                generator = rng or random.Random()
                delay_min = generator.randint(COLLISION_DEFER_MIN_MINUTES, COLLISION_DEFER_MAX_MINUTES)
                new_dt = current_dt + timedelta(minutes=delay_min)
                settings = load_hot_settings(db_path=resolved_db)
                window_end_dt = _compute_window_end_dt(plan_date, settings)
                if new_dt > window_end_dt:
                    note = "并发顺延后超出今日采样窗口（避开深夜时段），今日跳过"
                    _update_plan_item(
                        plan_date, keyword, status="skipped", note=note, now_iso=now_iso, db_path=resolved_db
                    )
                    return {"status": "skipped", "note": note}

                new_iso = new_dt.isoformat(timespec="seconds")
                next_retry = retry_count + 1
                note = f"并发冲突顺延 {delay_min} 分钟（第 {next_retry}/{MAX_COLLISION_RETRIES} 次）"
                _update_plan_item(
                    plan_date,
                    keyword,
                    status="planned",
                    planned_at=new_iso,
                    retry_count=next_retry,
                    note=note,
                    now_iso=now_iso,
                    db_path=resolved_db,
                )
                if scheduler_service is not None and hasattr(scheduler_service, "schedule_hot_plan_item"):
                    scheduler_service.schedule_hot_plan_item(plan_date, keyword, new_dt)
                return {"status": "deferred", "note": note, "rescheduled_at": new_iso, "retry_count": next_retry}

            note = f"连续并发冲突超过 {MAX_COLLISION_RETRIES} 次，今日跳过"
            _update_plan_item(
                plan_date, keyword, status="skipped", note=note, now_iso=now_iso, db_path=resolved_db
            )
            return {"status": "skipped", "note": note}

        # 4. 同词冷却保护（与 scraper.py 写入快照使用同源本地时钟，避免 UTC 容器下 8 小时时差失效）
        cooldown_now: Optional[datetime] = None
        if now is not None:
            cooldown_now = now.astimezone().replace(tzinfo=None) if now.tzinfo else now
        remain_min = get_sampling_cooldown_remaining_minutes(
            sampling_task.keyword,
            cooldown_minutes=cooldown_minutes,
            db_path=resolved_db,
            now=cooldown_now,
        )
        if remain_min > 0:
            note = f"同词处于冷却期（剩余约 {remain_min} 分钟），跳过本轮"
            _update_plan_item(
                plan_date, keyword, status="skipped", note=note, now_iso=now_iso, db_path=resolved_db
            )
            return {"status": "skipped", "note": note}

        # 5. 启动采样任务
        started = await process_service.start_task(sampling_task.id, sampling_task.task_name)
        if started:
            note = "已按计划启动采样"
            _update_plan_item(
                plan_date, keyword, status="done", note=note, now_iso=now_iso, db_path=resolved_db
            )
            return {"status": "done", "note": note}

        # 启动失败时复查失败保护是否触发
        if guard is not None:
            decision = guard.should_skip_start(sampling_task.task_name, cookie_path=cookie_path)
            if decision.skip:
                paused_count = pause_remaining_plan(
                    plan_date,
                    decision.reason or "连续失败保护",
                    db_path=resolved_db,
                    scheduler_service=scheduler_service,
                    now=current_dt,
                )
                return {"status": "paused", "note": decision.reason, "paused_count": paused_count}

        note = "采样进程未能启动"
        _update_plan_item(
            plan_date, keyword, status="skipped", note=note, now_iso=now_iso, db_path=resolved_db
        )
        return {"status": "skipped", "note": note}
