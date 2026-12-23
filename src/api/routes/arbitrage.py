"""
选品比价工作台 API 路由

将 CLI 的「加选品词 → 看比价榜/明细 → 护号单次采样 → 转蹲货/移除」能力
暴露为轻量 REST 接口，复用现有 TaskService / ProcessService / SchedulerService。
"""
from __future__ import annotations

import contextlib
import os
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.api.dependencies import (
    get_process_service,
    get_scheduler_service,
    get_task_service,
)
from src.api.routes import websocket
from src.config import STATE_FILE
from src.domain.models.task import Task, TaskUpdate
from src.infrastructure.config.env_manager import env_manager
from src.infrastructure.persistence.sqlite_connection import get_database_path
from src.infrastructure.persistence.storage_names import normalize_keyword_slug
from src.services.arbitrage_hot_catalog import (
    DEFAULT_HOT_SAMPLING_ACCOUNT,
    DEFAULT_SNIPE_ACCOUNT,
    build_catalog_category_map,
    get_catalog_keywords,
    list_catalog_categories,
    resolve_account_state_file,
)
from src.services.arbitrage_hot_planner import (
    HotPlannerSettings,
    SAMPLE_START_LOCK,
    cancel_planned_keyword,
    get_daily_hot_plan,
    load_hot_settings,
    save_hot_settings,
)
from src.services.arbitrage_hot_service import (
    KeywordHotEntry,
    build_hot_leaderboard,
)
from src.services.arbitrage_keyword_expander import (
    DEFAULT_EXPAND_COUNT,
    DEFAULT_EXPAND_MAX_PRICE,
    DEFAULT_EXPAND_MIN_PRICE,
    expand_arbitrage_keywords,
)
from src.services.arbitrage_service import (
    ArbitrageConfig,
    DEFAULT_SAMPLING_COOLDOWN_MINUTES,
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
    build_staggered_sampling_cron,
    build_staggered_snipe_cron,
    get_sampling_cooldown_remaining_minutes,
    list_arbitrage_keywords,
    load_sampling_snapshots,
    write_snipe_criteria_file,
)
from src.services.price_history_service import delete_price_snapshots
from src.services.process_service import ProcessService
from src.services.scheduler_service import SchedulerService
from src.services.task_payloads import serialize_task
from src.services.task_service import TaskService
from src.utils import resolve_task_log_path

router = APIRouter(prefix="/api/arbitrage", tags=["arbitrage"])

# 与每日随机计划器共享同一把进程内启动锁，防止手动采样与自动计划在 await 间隙并发撞车
_sample_start_lock = SAMPLE_START_LOCK


class SeedArbitrageRequest(BaseModel):
    keywords: list[str] = Field(default_factory=list)
    max_pages: int = DEFAULT_SAMPLING_MAX_PAGES
    account_state_file: Optional[str] = None
    cron: Optional[str] = None
    disable_cron: bool = False
    update: bool = False


class SampleOnceRequest(BaseModel):
    keyword: str
    cooldown_minutes: int = Field(
        default=DEFAULT_SAMPLING_COOLDOWN_MINUTES,
        ge=1,
        le=1440,
    )


class PromoteArbitrageRequest(BaseModel):
    keyword: str
    interval_minutes: int = DEFAULT_SNIPE_INTERVAL_MINUTES
    account_state_file: Optional[str] = None
    cron: Optional[str] = None
    force: bool = False
    window_days: int = 3
    min_samples: int = 15
    margin: float = 0.18
    fee: float = 30.0


class ImportHotCatalogRequest(BaseModel):
    categories: Optional[list[str]] = None
    include_niche: bool = False
    account: Optional[str] = None
    max_pages: Optional[int] = None
    update: bool = False


class ExpandKeywordsRequest(BaseModel):
    direction: str
    min_price: int = DEFAULT_EXPAND_MIN_PRICE
    max_price: int = DEFAULT_EXPAND_MAX_PRICE
    exclude_hints: str = ""
    count: int = DEFAULT_EXPAND_COUNT


class HotSettingsUpdateRequest(BaseModel):
    daily_budget: int = 20
    window_start: str = "05:00"
    window_end: str = "01:00"
    min_gap_minutes: int = 12
    rest_days_per_week: int = 1
    max_pages: int = DEFAULT_SAMPLING_MAX_PAGES
    hot_want_threshold: int = 10
    sampling_account: str = DEFAULT_HOT_SAMPLING_ACCOUNT


def _resolve_db_path(task_service: TaskService) -> Optional[str]:
    return getattr(task_service.repository, "db_path", None)


def _resolve_prompts_dir() -> str:
    return os.getenv("ARBITRAGE_PROMPTS_DIR", "prompts")


def _resolve_state_dir() -> str:
    raw = os.getenv("ACCOUNT_STATE_DIR")
    if raw is None:
        raw = env_manager.get_value("ACCOUNT_STATE_DIR", "state") or "state"
    cleaned = str(raw).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
        cleaned = cleaned[1:-1]
    return cleaned or "state"


def _resolve_sample_lock_path(db_path: Optional[str]) -> Path:
    resolved_db = db_path or get_database_path()
    return Path(resolved_db).parent / ".arbitrage_sample.lock"


def _is_cli_sample_lock_held(lock_path: Path) -> bool:
    """非阻塞探测 CLI 是否持有 .arbitrage_sample.lock，避免与终端采样并发撞车。"""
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


def _collect_running_tasks(
    tasks: list[Task],
    process_service: ProcessService,
) -> tuple[bool, list[str], set[int]]:
    running_ids: set[int] = set()
    running_names: list[str] = []
    seen_names: set[str] = set()

    def _record(task_id: Optional[int], name: str) -> None:
        if task_id is not None:
            running_ids.add(task_id)
        if name and name not in seen_names:
            seen_names.add(name)
            running_names.append(name)

    processes = getattr(process_service, "processes", None)
    task_names = getattr(process_service, "task_names", None) or {}
    if isinstance(processes, dict):
        for tid, proc in processes.items():
            if proc is not None and getattr(proc, "returncode", None) is None:
                _record(tid, str(task_names.get(tid) or f"任务 #{tid}"))

    is_running_fn = getattr(process_service, "is_running", None)
    for task in tasks:
        mem_running = bool(
            callable(is_running_fn)
            and task.id is not None
            and is_running_fn(task.id)
        )
        if task.is_running or mem_running:
            _record(task.id, task.task_name)

    return bool(running_ids or running_names), running_names, running_ids


def _validate_account_available(task: Task) -> None:
    bound_file = (task.account_state_file or "").strip()
    if bound_file:
        if not os.path.exists(bound_file):
            raise HTTPException(
                status_code=400,
                detail=f"绑定的闲鱼账号登录态文件不存在（{bound_file}），请先在「账号管理」中导入或重新绑定。",
            )
        return

    if os.path.exists(STATE_FILE):
        return

    state_dir = _resolve_state_dir()
    if os.path.isdir(state_dir):
        if any(name.endswith(".json") for name in os.listdir(state_dir)):
            return

    raise HTTPException(
        status_code=400,
        detail="未检测到可用的闲鱼账号登录态，请先在「账号管理」中导入登录态后再采样。",
    )


def _check_failure_guard(task: Task, process_service: ProcessService) -> None:
    guard = getattr(process_service, "failure_guard", None)
    if guard is None:
        return
    cookie_path = (task.account_state_file or "").strip() or (
        STATE_FILE if os.path.exists(STATE_FILE) else None
    )
    decision = guard.should_skip_start(task.task_name, cookie_path=cookie_path)
    if decision.skip:
        until_text = (
            decision.paused_until.strftime("%Y-%m-%d %H:%M:%S")
            if decision.paused_until
            else "未知"
        )
        raise HTTPException(
            status_code=429,
            detail=(
                f"任务 '{task.task_name}' 正处于连续失败暂停保护期"
                f"（原因：{decision.reason}，暂停至 {until_text}），"
                "更新账号登录态后将自动恢复。"
            ),
        )


def _build_config(
    *,
    window_days: int,
    min_samples: int,
    margin: float,
    fee: float,
) -> ArbitrageConfig:
    if window_days < 1 or window_days > 90:
        raise HTTPException(status_code=400, detail="统计窗口天数须在 1~90 之间。")
    if min_samples < 1 or min_samples > 500:
        raise HTTPException(status_code=400, detail="最小有效样本数须在 1~500 之间。")
    if not (0.0 <= margin < 0.9):
        raise HTTPException(status_code=400, detail="目标毛利率须在 0~0.9 之间。")
    if fee < 0:
        raise HTTPException(status_code=400, detail="摩擦成本不能为负数。")
    return ArbitrageConfig(
        window_days=window_days,
        min_samples=min_samples,
        target_margin=margin,
        friction_fee=fee,
    )


def _find_sampling_task(tasks: list[Task], keyword: str) -> Optional[Task]:
    clean_kw = keyword.strip()
    exact_name = build_sampling_task_name(clean_kw)
    for task in tasks:
        if task.task_name == exact_name:
            return task
    target_slug = normalize_keyword_slug(clean_kw)
    for task in tasks:
        if (
            task.task_name.startswith(MARKET_SAMPLING_PREFIX)
            and normalize_keyword_slug(task.keyword) == target_slug
        ):
            return task
    return None


def _find_snipe_task(tasks: list[Task], keyword: str) -> Optional[Task]:
    clean_kw = keyword.strip()
    exact_name = build_snipe_task_name(clean_kw)
    for task in tasks:
        if task.task_name == exact_name:
            return task
    target_slug = normalize_keyword_slug(clean_kw)
    for task in tasks:
        if (
            task.task_name.startswith(SNIPE_TASK_PREFIX)
            and normalize_keyword_slug(task.keyword) == target_slug
        ):
            return task
    return None


def _serialize_report_row(
    report: KeywordArbitrageReport,
    *,
    sampling_task: Optional[Task],
    snipe_task: Optional[Task],
    running_ids: set[int],
    cooldown_remaining_minutes: int,
    any_task_running: bool,
    include_items: bool = False,
) -> dict[str, Any]:
    sampling_running = bool(
        sampling_task is not None
        and (
            sampling_task.is_running
            or (sampling_task.id is not None and sampling_task.id in running_ids)
        )
    )
    payload: dict[str, Any] = {
        "keyword": report.keyword,
        "snapshot_source": report.snapshot_source,
        "run_count": report.run_count,
        "latest_snapshot_at": report.latest_snapshot_at,
        "raw_item_count": report.raw_item_count,
        "valid_item_count": report.valid_item_count,
        "rejected_count": report.rejected_count,
        "p10": report.p10,
        "p25": report.p25,
        "p40": report.p40,
        "p50": report.p50,
        "p75": report.p75,
        "dispersion_ratio": report.dispersion_ratio,
        "unique_sellers": report.unique_sellers,
        "retail_seller_ratio": report.retail_seller_ratio,
        "dealer_seller_count": report.dealer_seller_count,
        "fresh_24h_ratio": report.fresh_24h_ratio,
        "fresh_72h_ratio": report.fresh_72h_ratio,
        "recommended_min_price": report.recommended_min_price,
        "recommended_max_price": report.recommended_max_price,
        "estimated_net_profit": report.estimated_net_profit,
        "verdict": report.verdict,
        "verdict_reason": report.verdict_reason,
        "urgent_drop_count": len(report.urgent_drops),
        "sampling_task_id": sampling_task.id if sampling_task else None,
        "sampling_task_enabled": sampling_task.enabled if sampling_task else False,
        "sampling_cron": sampling_task.cron if sampling_task else None,
        "sampling_max_pages": sampling_task.max_pages if sampling_task else None,
        "sampling_account_state_file": (
            sampling_task.account_state_file if sampling_task else None
        ),
        "is_sampling_running": sampling_running,
        "cooldown_remaining_minutes": cooldown_remaining_minutes,
        "snipe_task_id": snipe_task.id if snipe_task else None,
        "snipe_enabled": snipe_task.enabled if snipe_task else False,
        "snipe_max_price": snipe_task.max_price if snipe_task else None,
        "snipe_cron": snipe_task.cron if snipe_task else None,
        "snipe_account_state_file": (
            snipe_task.account_state_file if snipe_task else None
        ),
        "any_task_running": any_task_running,
    }
    if include_items:
        payload["valid_items"] = [asdict(item) for item in report.valid_items]
        payload["rejected_items"] = [asdict(item) for item in report.rejected_items]
        payload["urgent_drops"] = [asdict(drop) for drop in report.urgent_drops]
    return payload


async def _reload_scheduler_and_notify(
    task_service: TaskService,
    scheduler_service: SchedulerService,
) -> None:
    tasks = await task_service.get_all_tasks()
    await scheduler_service.reload_jobs(tasks)
    with contextlib.suppress(Exception):
        await websocket.broadcast_message("tasks_updated", {})


@router.get("/leaderboard", response_model=dict)
async def get_arbitrage_leaderboard(
    window_days: int = Query(default=3),
    min_samples: int = Query(default=15),
    margin: float = Query(default=0.18),
    fee: float = Query(default=30.0),
    cooldown_minutes: int = Query(default=DEFAULT_SAMPLING_COOLDOWN_MINUTES, ge=0),
    task_service: TaskService = Depends(get_task_service),
    process_service: ProcessService = Depends(get_process_service),
):
    """获取选品比价排行榜（合并 [行情采样] 任务词与快照词，纯本地 SQLite 只读）。"""
    cfg = _build_config(
        window_days=window_days,
        min_samples=min_samples,
        margin=margin,
        fee=fee,
    )
    db_path = _resolve_db_path(task_service)
    tasks = await task_service.get_all_tasks()
    cli_lock_active = _is_cli_sample_lock_held(_resolve_sample_lock_path(db_path))
    proc_running, running_names, running_ids = _collect_running_tasks(
        tasks, process_service
    )
    any_task_running = proc_running or cli_lock_active

    keywords = list_arbitrage_keywords(tasks=tasks, db_path=db_path)
    reports = build_arbitrage_leaderboard(
        keywords=keywords,
        config=cfg,
        db_path=db_path,
    )

    items: list[dict[str, Any]] = []
    urgent_drops: list[dict[str, Any]] = []
    now = datetime.now()

    for report in reports:
        sampling_task = _find_sampling_task(tasks, report.keyword)
        snipe_task = _find_snipe_task(tasks, report.keyword)
        remain_min = get_sampling_cooldown_remaining_minutes(
            report.keyword,
            cooldown_minutes=cooldown_minutes,
            db_path=db_path,
            now=now,
        )
        items.append(
            _serialize_report_row(
                report,
                sampling_task=sampling_task,
                snipe_task=snipe_task,
                running_ids=running_ids,
                cooldown_remaining_minutes=remain_min,
                any_task_running=any_task_running,
                include_items=False,
            )
        )
        for drop in report.urgent_drops:
            drop_dict = asdict(drop)
            drop_dict["keyword"] = report.keyword
            urgent_drops.append(drop_dict)

    urgent_drops.sort(key=lambda d: (-float(d["drop_pct"]), float(d["current_price"])))

    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "any_task_running": any_task_running,
        "running_task_names": running_names,
        "cli_lock_active": cli_lock_active,
        "cooldown_minutes": cooldown_minutes,
        "config": {
            "window_days": cfg.window_days,
            "min_samples": cfg.min_samples,
            "margin": cfg.target_margin,
            "fee": cfg.friction_fee,
        },
        "items": items,
        "urgent_drops": urgent_drops,
    }


@router.get("/detail", response_model=dict)
async def get_arbitrage_detail(
    keyword: str = Query(..., description="目标关键词（通过 Query 传参支持包含 / 或 . 的型号词）"),
    window_days: int = Query(default=3),
    min_samples: int = Query(default=15),
    margin: float = Query(default=0.18),
    fee: float = Query(default=30.0),
    cooldown_minutes: int = Query(default=DEFAULT_SAMPLING_COOLDOWN_MINUTES, ge=0),
    task_service: TaskService = Depends(get_task_service),
    process_service: ProcessService = Depends(get_process_service),
):
    """获取单个关键词深度诊断：含前 20 条有效低价样本与剔除噪音样本。"""
    clean_kw = keyword.strip()
    if not clean_kw:
        raise HTTPException(status_code=400, detail="关键词不能为空。")

    cfg = _build_config(
        window_days=window_days,
        min_samples=min_samples,
        margin=margin,
        fee=fee,
    )
    db_path = _resolve_db_path(task_service)
    tasks = await task_service.get_all_tasks()
    cli_lock_active = _is_cli_sample_lock_held(_resolve_sample_lock_path(db_path))
    proc_running, _, running_ids = _collect_running_tasks(tasks, process_service)
    any_task_running = proc_running or cli_lock_active

    report = analyze_keyword_arbitrage(clean_kw, config=cfg, db_path=db_path)
    sampling_task = _find_sampling_task(tasks, clean_kw)
    snipe_task = _find_snipe_task(tasks, clean_kw)
    remain_min = get_sampling_cooldown_remaining_minutes(
        clean_kw,
        cooldown_minutes=cooldown_minutes,
        db_path=db_path,
    )
    return _serialize_report_row(
        report,
        sampling_task=sampling_task,
        snipe_task=snipe_task,
        running_ids=running_ids,
        cooldown_remaining_minutes=remain_min,
        any_task_running=any_task_running,
        include_items=True,
    )


def _pick_next_free_slot(
    used_crons: set[str],
    cron_builder: Callable[[int], str],
    *,
    max_search: int = 64,
) -> int:
    """寻找第一个未与现有任务 Cron 重复的错峰槽位，防止删除早期任务后再新增时撞车。"""
    for slot in range(max_search):
        if cron_builder(slot) not in used_crons:
            return slot
    return len(used_crons)


@router.post("/expand-keywords", response_model=dict)
async def expand_arbitrage_keywords_api(
    payload: ExpandKeywordsRequest,
    task_service: TaskService = Depends(get_task_service),
):
    """调用已配置的 AI 模型按方向批量生成精确单规格选品候选词（仅返回建议，不写库不抓取）。"""
    db_path = _resolve_db_path(task_service)
    tasks = await task_service.get_all_tasks()
    existing_keywords = list_arbitrage_keywords(tasks=tasks, db_path=db_path)
    try:
        items = await expand_arbitrage_keywords(
            payload.direction,
            min_price=payload.min_price,
            max_price=payload.max_price,
            exclude_hints=payload.exclude_hints,
            count=payload.count,
            existing_keywords=existing_keywords,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "direction": payload.direction.strip(),
        "items": [asdict(item) for item in items],
        "total": len(items),
    }


@router.post("/seed", response_model=dict)
async def seed_arbitrage_keywords(
    payload: SeedArbitrageRequest,
    task_service: TaskService = Depends(get_task_service),
    scheduler_service: SchedulerService = Depends(get_scheduler_service),
):
    """批量幂等创建错峰或随机计划器 [行情采样] 任务，完成后自动重载调度器。"""
    deduped_keywords: list[str] = []
    seen_slugs: set[str] = set()
    for raw_kw in payload.keywords:
        kw = str(raw_kw or "").strip()
        if not kw:
            continue
        slug = normalize_keyword_slug(kw)
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        deduped_keywords.append(kw)

    if not deduped_keywords:
        raise HTTPException(status_code=400, detail="请至少输入一个有效的选品关键词。")

    db_path = _resolve_db_path(task_service)
    effective_account = (payload.account_state_file or "").strip() or None
    if payload.disable_cron and effective_account is None:
        hot_settings = load_hot_settings(db_path=db_path)
        account_ref = hot_settings.sampling_account or DEFAULT_HOT_SAMPLING_ACCOUNT
        with contextlib.suppress(ValueError):
            effective_account = resolve_account_state_file(
                account_ref,
                state_dir=_resolve_state_dir(),
                require_exists=True,
            )

    existing_tasks = await task_service.get_all_tasks()
    used_sampling_crons = {
        t.cron
        for t in existing_tasks
        if t.task_name.startswith(MARKET_SAMPLING_PREFIX) and t.cron
    }

    # 整批预检：全部合法后再写入，避免半截入库
    planned_ops: list[tuple[str, Optional[Task], Any]] = []
    for kw in deduped_keywords:
        existing = _find_sampling_task(existing_tasks, kw)
        if existing is not None and not payload.update:
            planned_ops.append(("skip", existing, kw))
            continue

        effective_cron = (
            None
            if payload.disable_cron
            else (payload.cron or (existing.cron if existing is not None else None))
        )
        slot = (
            _pick_next_free_slot(used_sampling_crons, build_staggered_sampling_cron)
            if (not payload.disable_cron and effective_cron is None)
            else 0
        )
        try:
            task_create = build_sampling_task_create(
                kw,
                slot_index=slot,
                max_pages=payload.max_pages,
                account_state_file=effective_account,
                cron=effective_cron,
                disable_cron=payload.disable_cron,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if task_create.cron:
            used_sampling_crons.add(task_create.cron)

        planned_ops.append(
            ("update" if existing is not None else "create", existing, task_create)
        )

    created: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    skipped: list[str] = []

    for op, existing, item in planned_ops:
        if op == "skip":
            skipped.append(str(item))
            continue
        if op == "create":
            saved = await task_service.create_task(item)
            created.append(serialize_task(saved, scheduler_service))
        else:
            assert existing is not None and existing.id is not None
            task_update = TaskUpdate(
                enabled=item.enabled,
                description=item.description,
                max_pages=item.max_pages,
                cron=item.cron,
                account_state_file=item.account_state_file,
                account_strategy=item.account_strategy,
                keyword_rules=item.keyword_rules,
            )
            saved = await task_service.update_task(existing.id, task_update)
            updated.append(serialize_task(saved, scheduler_service))

    if created or updated:
        await _reload_scheduler_and_notify(task_service, scheduler_service)
        if payload.disable_cron and hasattr(
            scheduler_service, "ensure_today_hot_plan_scheduled"
        ):
            scheduler_service.ensure_today_hot_plan_scheduled()

    mode_hint = (
        "（已加入每日随机采样池，若今日已排期则明日 04:30 起自动随机采样）"
        if payload.disable_cron
        else ""
    )
    return {
        "message": (
            f"新增 {len(created)} 个，更新 {len(updated)} 个，跳过 {len(skipped)} 个选品采样任务{mode_hint}。"
        ),
        "created": created,
        "updated": updated,
        "skipped": skipped,
    }


@router.post("/sample-once", response_model=dict)
async def trigger_arbitrage_sample_once(
    payload: SampleOnceRequest,
    task_service: TaskService = Depends(get_task_service),
    process_service: ProcessService = Depends(get_process_service),
):
    """护号单次采样：前置检查账号/启用/熔断，校验三重并发锁（409）与 30 分钟冷却锁（429）。"""
    clean_kw = str(payload.keyword or "").strip()
    if not clean_kw:
        raise HTTPException(status_code=400, detail="关键词不能为空。")

    db_path = _resolve_db_path(task_service)
    lock_path = _resolve_sample_lock_path(db_path)

    async with _sample_start_lock:
        tasks = await task_service.get_all_tasks()
        sampling_task = _find_sampling_task(tasks, clean_kw)
        if sampling_task is None or sampling_task.id is None:
            raise HTTPException(
                status_code=404,
                detail=f"未找到关键词 '{clean_kw}' 的采样任务，请先添加选品词。",
            )

        if not sampling_task.enabled:
            raise HTTPException(
                status_code=400,
                detail=f"采样任务 '{sampling_task.task_name}' 已停用，请先在「任务管理」中启用。",
            )

        _validate_account_available(sampling_task)

        if _is_cli_sample_lock_held(lock_path):
            raise HTTPException(
                status_code=409,
                detail="检测到终端命令行正在执行采样任务，严禁并发访问闲鱼，请等待完成后重试。",
            )

        any_running, running_names, _ = _collect_running_tasks(tasks, process_service)
        if any_running:
            names_text = "、".join(running_names) if running_names else "未知任务"
            raise HTTPException(
                status_code=409,
                detail=f"检测到已有任务正在运行（{names_text}），为保护闲鱼账号已禁止并发采样。",
            )

        remain_min = get_sampling_cooldown_remaining_minutes(
            sampling_task.keyword,
            cooldown_minutes=payload.cooldown_minutes,
            db_path=db_path,
        )
        if remain_min > 0:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"关键词 '{sampling_task.keyword}' 刚刚采样过，"
                    f"处于 {payload.cooldown_minutes} 分钟防刷冷却期（还需约 {remain_min} 分钟）。"
                ),
            )

        _check_failure_guard(sampling_task, process_service)

        started = await process_service.start_task(
            sampling_task.id,
            sampling_task.task_name,
        )
        if not started:
            raise HTTPException(
                status_code=500,
                detail=f"启动采样任务 '{sampling_task.task_name}' 失败，请检查运行日志。",
            )

    return {
        "message": f"已启动真人节奏行情采样：{sampling_task.task_name}（零详情页）",
        "task_id": sampling_task.id,
        "task_name": sampling_task.task_name,
        "keyword": sampling_task.keyword,
    }


@router.post("/promote", response_model=dict)
async def promote_arbitrage_keyword(
    payload: PromoteArbitrageRequest,
    task_service: TaskService = Depends(get_task_service),
    scheduler_service: SchedulerService = Depends(get_scheduler_service),
):
    """落盘确定性蹲货标准文件，创建或幂等更新错峰 [蹲货狙击] 任务并热重载调度器。"""
    clean_kw = str(payload.keyword or "").strip()
    if not clean_kw:
        raise HTTPException(status_code=400, detail="关键词不能为空。")

    cfg = _build_config(
        window_days=payload.window_days,
        min_samples=payload.min_samples,
        margin=payload.margin,
        fee=payload.fee,
    )
    db_path = _resolve_db_path(task_service)
    prompts_dir = _resolve_prompts_dir()
    report = analyze_keyword_arbitrage(clean_kw, config=cfg, db_path=db_path)

    existing_tasks = await task_service.get_all_tasks()
    existing_snipe = _find_snipe_task(existing_tasks, clean_kw)
    sampling_task = _find_sampling_task(existing_tasks, clean_kw)
    snipe_tasks = [
        t for t in existing_tasks if t.task_name.startswith(SNIPE_TASK_PREFIX)
    ]
    used_snipe_crons = {
        t.cron
        for t in snipe_tasks
        if t.cron and (existing_snipe is None or t.id != existing_snipe.id)
    }

    if payload.account_state_file is not None:
        resolved_account = payload.account_state_file.strip() or None
    elif existing_snipe is not None:
        resolved_account = existing_snipe.account_state_file
    elif sampling_task is not None:
        resolved_account = sampling_task.account_state_file
    else:
        resolved_account = None

    criteria_path = build_snipe_criteria_path(report.keyword, prompts_dir=prompts_dir)
    try:
        if payload.cron:
            resolved_slot = 0
        elif existing_snipe is not None:
            candidate_slot = next(
                (idx for idx, t in enumerate(snipe_tasks) if t.id == existing_snipe.id),
                0,
            )
            candidate_cron = build_staggered_snipe_cron(
                candidate_slot,
                interval_minutes=payload.interval_minutes,
            )
            resolved_slot = (
                candidate_slot
                if candidate_cron not in used_snipe_crons
                else _pick_next_free_slot(
                    used_snipe_crons,
                    lambda s: build_staggered_snipe_cron(
                        s, interval_minutes=payload.interval_minutes
                    ),
                )
            )
        else:
            resolved_slot = _pick_next_free_slot(
                used_snipe_crons,
                lambda s: build_staggered_snipe_cron(
                    s, interval_minutes=payload.interval_minutes
                ),
            )
        task_create = build_snipe_task_create(
            report,
            criteria_file=criteria_path,
            slot_index=resolved_slot,
            interval_minutes=payload.interval_minutes,
            account_state_file=resolved_account,
            cron=payload.cron,
            force=payload.force,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    written_path = write_snipe_criteria_file(report, prompts_dir=prompts_dir)

    if existing_snipe is None:
        saved = await task_service.create_task(task_create)
        action = "created"
    else:
        assert existing_snipe.id is not None
        # 直接走 TaskService.update_task 刷新最新 P40 描述与价格区间，绕开 PATCH 路由里的 LLM 重生成
        task_update = TaskUpdate(
            enabled=task_create.enabled,
            description=task_create.description,
            analyze_images=task_create.analyze_images,
            max_pages=task_create.max_pages,
            personal_only=task_create.personal_only,
            min_price=task_create.min_price,
            max_price=task_create.max_price,
            cron=task_create.cron,
            ai_prompt_base_file=task_create.ai_prompt_base_file,
            ai_prompt_criteria_file=written_path,
            account_state_file=task_create.account_state_file,
            account_strategy=task_create.account_strategy,
            free_shipping=task_create.free_shipping,
            new_publish_option=task_create.new_publish_option,
            decision_mode=task_create.decision_mode,
            keyword_rules=task_create.keyword_rules,
        )
        saved = await task_service.update_task(existing_snipe.id, task_update)
        action = "updated"

    await _reload_scheduler_and_notify(task_service, scheduler_service)

    return {
        "message": (
            f"已{'创建' if action == 'created' else '更新'}蹲货任务：{saved.task_name}"
            f"（收货上限 ¥{saved.max_price}）"
        ),
        "action": action,
        "criteria_file": written_path,
        "task": serialize_task(saved, scheduler_service),
    }


@router.delete("/keyword", response_model=dict)
async def remove_arbitrage_keyword(
    keyword: str = Query(..., description="要移除的候选词（通过 Query 传参避免特殊字符 404）"),
    task_service: TaskService = Depends(get_task_service),
    process_service: ProcessService = Depends(get_process_service),
    scheduler_service: SchedulerService = Depends(get_scheduler_service),
):
    """停止并删除 [行情采样] 任务；若无同名蹲货任务在用，同步清理历史快照防僵尸行。"""
    clean_kw = keyword.strip()
    if not clean_kw:
        raise HTTPException(status_code=400, detail="关键词不能为空。")

    db_path = _resolve_db_path(task_service)
    tasks = await task_service.get_all_tasks()
    sampling_task = _find_sampling_task(tasks, clean_kw)
    _, snapshot_source = load_sampling_snapshots(clean_kw, db_path=db_path)
    has_snapshots = snapshot_source != "empty"

    if sampling_task is None and not has_snapshots:
        raise HTTPException(
            status_code=404,
            detail=f"未找到关键词 '{clean_kw}' 的采样任务或行情快照。",
        )

    target_slug = normalize_keyword_slug(clean_kw)
    if sampling_task is None:
        other_in_use = any(
            normalize_keyword_slug(t.keyword) == target_slug for t in tasks
        )
        if other_in_use:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"关键词 '{clean_kw}' 的采样任务已移除，但仍有同名 [蹲货狙击] 或监控任务在用，"
                    "请先在「任务管理」中删除关联任务后再清理快照。"
                ),
            )

    deleted_sampling_task = False
    if sampling_task is not None and sampling_task.id is not None:
        # 先停进程再删库，避免残留子进程在删完快照后回写僵尸行
        await process_service.stop_task(sampling_task.id)
        deleted_sampling_task = await task_service.delete_task(sampling_task.id)
        await _reload_scheduler_and_notify(task_service, scheduler_service)
        cancel_planned_keyword(
            clean_kw,
            db_path=db_path,
            scheduler_service=scheduler_service,
        )
        with contextlib.suppress(OSError):
            log_file_path = resolve_task_log_path(
                sampling_task.id, sampling_task.task_name
            )
            if os.path.exists(log_file_path):
                os.remove(log_file_path)

    remaining_tasks = await task_service.get_all_tasks()
    still_in_use = any(
        normalize_keyword_slug(t.keyword) == target_slug for t in remaining_tasks
    )

    deleted_snapshots = 0
    if not still_in_use:
        deleted_snapshots = delete_price_snapshots(clean_kw, db_path=db_path)

    return {
        "message": (
            f"已移除选品词 '{clean_kw}'"
            + (
                "（保留快照供在跑蹲货任务继续使用）。"
                if still_in_use
                else f"（同步清理 {deleted_snapshots} 条行情快照）。"
            )
        ),
        "keyword": clean_kw,
        "deleted_sampling_task": deleted_sampling_task,
        "deleted_snapshots": deleted_snapshots,
        "snapshots_preserved_for_snipe": still_in_use,
    }


@router.post("/hot/import", response_model=dict)
async def import_digital_hot_catalog(
    payload: ImportHotCatalogRequest,
    task_service: TaskService = Depends(get_task_service),
    scheduler_service: SchedulerService = Depends(get_scheduler_service),
):
    """一键幂等导入电子数码词库（默认核心 20 词，支持按子品类或 include_niche 导入次红海词库）。"""
    try:
        catalog_pairs = get_catalog_keywords(
            payload.categories,
            include_niche=payload.include_niche,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    db_path = _resolve_db_path(task_service)
    hot_settings = load_hot_settings(db_path=db_path)
    account_ref = (
        (payload.account or "").strip()
        or hot_settings.sampling_account
        or DEFAULT_HOT_SAMPLING_ACCOUNT
    )
    effective_max_pages = (
        payload.max_pages if payload.max_pages is not None else hot_settings.max_pages
    )

    try:
        resolved_account_file = resolve_account_state_file(
            account_ref,
            state_dir=_resolve_state_dir(),
            require_exists=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    existing_tasks = await task_service.get_all_tasks()
    planned_ops: list[tuple[str, Optional[Task], Any]] = []
    for _, kw in catalog_pairs:
        existing = _find_sampling_task(existing_tasks, kw)
        if existing is not None and not payload.update:
            planned_ops.append(("skip", existing, kw))
            continue

        try:
            task_create = build_sampling_task_create(
                kw,
                max_pages=effective_max_pages,
                account_state_file=resolved_account_file,
                disable_cron=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        planned_ops.append(
            ("update" if existing is not None else "create", existing, task_create)
        )

    created: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    skipped: list[str] = []

    for op, existing, item in planned_ops:
        if op == "skip":
            skipped.append(str(item))
            continue
        if op == "create":
            saved = await task_service.create_task(item)
            created.append(serialize_task(saved, scheduler_service))
        else:
            assert existing is not None and existing.id is not None
            task_update = TaskUpdate(
                enabled=item.enabled,
                description=item.description,
                max_pages=item.max_pages,
                cron=None,
                account_state_file=item.account_state_file,
                account_strategy="fixed",
                keyword_rules=item.keyword_rules,
            )
            saved = await task_service.update_task(existing.id, task_update)
            updated.append(serialize_task(saved, scheduler_service))

    if created or updated:
        await _reload_scheduler_and_notify(task_service, scheduler_service)
        if hasattr(scheduler_service, "ensure_today_hot_plan_scheduled"):
            scheduler_service.ensure_today_hot_plan_scheduled()

    return {
        "message": (
            f"已导入数码热销词库：新增 {len(created)} 个，更新 {len(updated)} 个，跳过 {len(skipped)} 个"
            f"（绑定账号 {resolved_account_file}，无固定 Cron）。"
        ),
        "account_state_file": resolved_account_file,
        "categories": list_catalog_categories(),
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "total_selected": len(catalog_pairs),
    }


@router.get("/hot/settings", response_model=dict)
async def get_hot_planner_settings(
    task_service: TaskService = Depends(get_task_service),
):
    """读取电子数码热销每日随机计划器设置。"""
    db_path = _resolve_db_path(task_service)
    settings = load_hot_settings(db_path=db_path)
    return {
        "settings": settings.to_dict(),
        "categories": list_catalog_categories(),
    }


@router.put("/hot/settings", response_model=dict)
async def update_hot_planner_settings(
    payload: HotSettingsUpdateRequest,
    task_service: TaskService = Depends(get_task_service),
):
    """更新电子数码热销每日随机计划器设置（严格校验参数范围与采样账号存在性）。"""
    db_path = _resolve_db_path(task_service)
    new_settings = HotPlannerSettings(
        daily_budget=payload.daily_budget,
        window_start=payload.window_start,
        window_end=payload.window_end,
        min_gap_minutes=payload.min_gap_minutes,
        rest_days_per_week=payload.rest_days_per_week,
        max_pages=payload.max_pages,
        hot_want_threshold=payload.hot_want_threshold,
        sampling_account=payload.sampling_account,
    )
    try:
        saved = save_hot_settings(
            new_settings,
            db_path=db_path,
            state_dir=_resolve_state_dir(),
            check_account_exists=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "message": "热销采样计划设置已保存。",
        "settings": saved.to_dict(),
    }


@router.get("/hot/plan", response_model=dict)
async def get_hot_daily_plan(
    plan_date: Optional[str] = Query(default=None, description="计划日期 YYYY-MM-DD（默认今日）"),
    task_service: TaskService = Depends(get_task_service),
):
    """查询当日（或指定日期）电子数码热销随机采样计划及执行状态。"""
    if plan_date is not None:
        try:
            datetime.strptime(plan_date.strip(), "%Y-%m-%d")
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="plan_date 格式无效，请使用 YYYY-MM-DD。"
            ) from exc
        plan_date = plan_date.strip()

    db_path = _resolve_db_path(task_service)
    return get_daily_hot_plan(plan_date, db_path=db_path)


def _serialize_hot_row(
    entry: KeywordHotEntry,
    *,
    sampling_task: Optional[Task],
    snipe_task: Optional[Task],
    running_ids: set[int],
    cooldown_remaining_minutes: int,
) -> dict[str, Any]:
    report = entry.report
    is_sampling_running = bool(
        sampling_task is not None
        and sampling_task.id is not None
        and (sampling_task.is_running or sampling_task.id in running_ids)
    )
    return {
        "keyword": entry.keyword,
        "category": entry.category,
        "run_count": entry.run_count,
        "run_span_hours": entry.run_span_hours,
        "accumulating": entry.accumulating,
        "accumulating_reason": entry.accumulating_reason,
        "want_sample_count": entry.want_sample_count,
        "want_data_missing": entry.want_data_missing,
        "heat_median": entry.heat_median,
        "hot_item_ratio": entry.hot_item_ratio,
        "growth_per_day": entry.growth_per_day,
        "growing_item_ratio": entry.growing_item_ratio,
        "comparable_item_count": entry.comparable_item_count,
        "new_listing_72h": entry.new_listing_72h,
        "vanish_rate": entry.vanish_rate,
        "hot_score": entry.hot_score,
        "hot_unprofitable": entry.hot_unprofitable,
        "profit_warning": entry.profit_warning,
        # 联动套利行情字段
        "verdict": report.verdict,
        "verdict_reason": report.verdict_reason,
        "latest_snapshot_at": report.latest_snapshot_at,
        "raw_item_count": report.raw_item_count,
        "valid_item_count": report.valid_item_count,
        "p25": report.p25,
        "p40": report.p40,
        "p50": report.p50,
        "dispersion_ratio": report.dispersion_ratio,
        "recommended_min_price": report.recommended_min_price,
        "recommended_max_price": report.recommended_max_price,
        "estimated_net_profit": report.estimated_net_profit,
        # 关联任务态
        "sampling_task_id": sampling_task.id if sampling_task else None,
        "sampling_enabled": sampling_task.enabled if sampling_task else False,
        "is_sampling_running": is_sampling_running,
        "cooldown_remaining_minutes": cooldown_remaining_minutes,
        "snipe_task_id": snipe_task.id if snipe_task else None,
        "snipe_enabled": snipe_task.enabled if snipe_task else False,
        "snipe_max_price": snipe_task.max_price if snipe_task else None,
        "snipe_cron": snipe_task.cron if snipe_task else None,
        "snipe_account_state_file": (
            snipe_task.account_state_file if snipe_task else None
        ),
    }


@router.get("/hot/leaderboard", response_model=dict)
async def get_hot_leaderboard(
    category: Optional[str] = Query(default=None, description="按电子数码子品类过滤"),
    window_days: int = Query(default=3, ge=1, le=90),
    min_samples: int = Query(default=15, ge=1, le=500),
    margin: float = Query(default=0.18, ge=0.0, lt=0.9),
    fee: float = Query(default=30.0, ge=0.0),
    hot_want_threshold: Optional[int] = Query(default=None, ge=1, le=10000),
    cooldown_minutes: int = Query(default=DEFAULT_SAMPLING_COOLDOWN_MINUTES, ge=0),
    task_service: TaskService = Depends(get_task_service),
    process_service: ProcessService = Depends(get_process_service),
):
    """电子数码热销/增长排行榜（纯本地 SQLite 只读，联动 P40 锚点与净利评级）。"""
    cfg = _build_config(
        window_days=window_days,
        min_samples=min_samples,
        margin=margin,
        fee=fee,
    )
    db_path = _resolve_db_path(task_service)
    hot_settings = load_hot_settings(db_path=db_path)
    effective_threshold = (
        hot_want_threshold
        if hot_want_threshold is not None
        else hot_settings.hot_want_threshold
    )

    tasks = await task_service.get_all_tasks()
    keywords = list_arbitrage_keywords(tasks=tasks, db_path=db_path)
    category_map = build_catalog_category_map()

    entries = build_hot_leaderboard(
        keywords,
        category_map=category_map,
        config=cfg,
        hot_want_threshold=effective_threshold,
        db_path=db_path,
    )

    clean_category = str(category or "").strip()
    if clean_category and clean_category.lower() != "all":
        entries = [
            e
            for e in entries
            if (e.category or "自定义") == clean_category
        ]

    any_running, running_names, running_ids = _collect_running_tasks(
        tasks, process_service
    )
    cli_lock_active = _is_cli_sample_lock_held(_resolve_sample_lock_path(db_path))
    snipe_task_count = sum(
        1 for t in tasks if t.task_name.startswith(SNIPE_TASK_PREFIX)
    )

    items: list[dict[str, Any]] = []
    for entry in entries:
        sampling_task = _find_sampling_task(tasks, entry.keyword)
        snipe_task = _find_snipe_task(tasks, entry.keyword)
        remain_min = get_sampling_cooldown_remaining_minutes(
            entry.keyword,
            cooldown_minutes=cooldown_minutes,
            db_path=db_path,
        )
        items.append(
            _serialize_hot_row(
                entry,
                sampling_task=sampling_task,
                snipe_task=snipe_task,
                running_ids=running_ids,
                cooldown_remaining_minutes=remain_min,
            )
        )

    eligible_count = sum(1 for item in items if not item["accumulating"])
    accumulating_count = sum(1 for item in items if item["accumulating"])
    unprofitable_count = sum(1 for item in items if item["hot_unprofitable"])

    return {
        "items": items,
        "categories": list_catalog_categories(),
        "selected_category": clean_category if clean_category and clean_category.lower() != "all" else None,
        "eligible_count": eligible_count,
        "accumulating_count": accumulating_count,
        "hot_unprofitable_count": unprofitable_count,
        "snipe_task_count": snipe_task_count,
        "default_snipe_account": DEFAULT_SNIPE_ACCOUNT,
        "settings": hot_settings.to_dict(),
        "any_task_running": any_running or cli_lock_active,
        "running_task_names": running_names,
        "cli_lock_active": cli_lock_active,
        "config": {
            "window_days": cfg.window_days,
            "min_samples": cfg.min_samples,
            "margin": cfg.target_margin,
            "fee": cfg.friction_fee,
            "hot_want_threshold": effective_threshold,
            "cooldown_minutes": cooldown_minutes,
        },
    }
