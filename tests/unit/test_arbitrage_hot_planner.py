"""
HOT-4 单元测试：电子数码热销每日随机计划器、设置校验、冲突顺延与失败熔断。
"""
from __future__ import annotations

import asyncio
import random
from datetime import date, datetime, timedelta

import pytest

from src.domain.models.task import Task
from src.failure_guard import FailureGuard
from src.infrastructure.persistence.sqlite_task_repository import SqliteTaskRepository
from src.services.arbitrage_hot_planner import (
    HotPlannerSettings,
    SHANGHAI_TZ,
    execute_planned_sample,
    generate_daily_hot_plan,
    get_daily_hot_plan,
    get_or_create_week_rest_days,
    load_hot_settings,
    mark_missed_plan_items_skipped,
    save_hot_settings,
    validate_hot_settings,
)
from src.services.arbitrage_service import build_sampling_task_create
from src.services.scheduler_service import (
    HOT_PLAN_DAILY_JOB_ID,
    SchedulerService,
)
from src.services.task_service import TaskService
from tests.conftest import FakeProcessService


def _create_hot_tasks(db_path: str, account_file: str, count: int = 25) -> TaskService:
    repo = SqliteTaskRepository(db_path=db_path, legacy_config_file=None)
    service = TaskService(repo)

    async def _seed():
        for i in range(count):
            tc = build_sampling_task_create(
                f"digital_item_{i:02d}",
                max_pages=2,
                account_state_file=account_file,
                disable_cron=True,
            )
            await service.create_task(tc)

    asyncio.run(_seed())
    return service


def test_daily_plan_window_gap_budget_and_restart_idempotency(tmp_path):
    db_path = str(tmp_path / "planner.db")
    acc = tmp_path / "account_1.json"
    acc.write_text("{}", encoding="utf-8")
    _create_hot_tasks(db_path, str(acc), count=25)

    settings = HotPlannerSettings(
        daily_budget=20,
        window_start="05:00",
        window_end="01:00",
        min_gap_minutes=12,
        rest_days_per_week=0,
    )
    save_hot_settings(settings, db_path=db_path)

    plan_date = "2026-12-22"
    rng = random.Random(20261222)
    plan = generate_daily_hot_plan(plan_date, db_path=db_path, rng=rng)

    assert plan["is_rest_day"] is False
    assert plan["generated"] is True
    assert len(plan["items"]) == 20

    window_start = datetime(2026, 12, 22, 5, 0, tzinfo=SHANGHAI_TZ)
    window_end = datetime(2026, 12, 23, 1, 0, tzinfo=SHANGHAI_TZ)

    times = [datetime.fromisoformat(item["planned_at"]) for item in plan["items"]]
    assert times == sorted(times)
    for dt in times:
        assert window_start <= dt <= window_end
    for prev_dt, curr_dt in zip(times, times[1:]):
        assert (curr_dt - prev_dt) >= timedelta(minutes=12)

    # 重启幂等：即使换随机种子再次生成，也不会覆盖当日既有计划
    plan_again = generate_daily_hot_plan(
        plan_date, db_path=db_path, rng=random.Random(999999)
    )
    assert [i["planned_at"] for i in plan_again["items"]] == [
        i["planned_at"] for i in plan["items"]
    ]
    assert [i["keyword"] for i in plan_again["items"]] == [
        i["keyword"] for i in plan["items"]
    ]

    # 重启水合不补跑：在中间时刻调用 mark_missed_plan_items_skipped，已过期的标 skipped
    mid_time = times[5] + timedelta(minutes=1)
    skipped_count = mark_missed_plan_items_skipped(
        plan_date, now=mid_time, db_path=db_path
    )
    assert skipped_count == 6
    after = get_daily_hot_plan(plan_date, db_path=db_path)
    assert after["summary"]["skipped"] == 6
    assert after["summary"]["planned"] == 14


def test_rest_day_produces_no_plan_and_is_stable_across_restarts(tmp_path):
    db_path = str(tmp_path / "rest.db")
    acc = tmp_path / "account_1.json"
    acc.write_text("{}", encoding="utf-8")
    _create_hot_tasks(db_path, str(acc), count=5)

    save_hot_settings(HotPlannerSettings(rest_days_per_week=1), db_path=db_path)
    rest_days = get_or_create_week_rest_days(
        date(2026, 12, 22), 1, db_path=db_path, rng=random.Random(42)
    )
    assert len(rest_days) == 1
    # 同周再次查询保持一致
    assert (
        get_or_create_week_rest_days(
            date(2026, 12, 23), 1, db_path=db_path, rng=random.Random(999)
        )
        == rest_days
    )

    plan = generate_daily_hot_plan(rest_days[0], db_path=db_path, rng=random.Random(1))
    assert plan["is_rest_day"] is True
    assert plan["items"] == []
    assert plan["summary"]["total"] == 0


def test_collision_deferral_and_failure_circuit_breaker(tmp_path):
    db_path = str(tmp_path / "exec.db")
    acc = tmp_path / "account_1.json"
    acc.write_text("{}", encoding="utf-8")
    task_service = _create_hot_tasks(db_path, str(acc), count=3)
    save_hot_settings(
        HotPlannerSettings(daily_budget=3, rest_days_per_week=0), db_path=db_path
    )

    plan_date = "2026-12-22"
    plan = generate_daily_hot_plan(plan_date, db_path=db_path, rng=random.Random(7))
    kw0 = plan["items"][0]["keyword"]
    kw1 = plan["items"][1]["keyword"]
    kw2 = plan["items"][2]["keyword"]

    process_service = FakeProcessService()
    guard = FailureGuard(
        path=str(tmp_path / "guard.json"),
        threshold=1,
        pause_seconds=3600,
    )
    process_service.failure_guard = guard

    # 1. 模拟已有任务运行中 -> 冲突顺延 6~12 分钟（最多 2 次，第 3 次跳过）
    from types import SimpleNamespace

    process_service.processes = {999: SimpleNamespace(returncode=None)}
    t0 = datetime(2026, 12, 22, 10, 0, tzinfo=SHANGHAI_TZ)
    res1 = asyncio.run(
        execute_planned_sample(
            plan_date,
            kw0,
            task_service=task_service,
            process_service=process_service,
            db_path=db_path,
            rng=random.Random(10),
            now=t0,
        )
    )
    assert res1["status"] == "deferred"
    assert res1["retry_count"] == 1
    dt1 = datetime.fromisoformat(res1["rescheduled_at"])
    assert timedelta(minutes=6) <= (dt1 - t0) <= timedelta(minutes=12)

    res2 = asyncio.run(
        execute_planned_sample(
            plan_date,
            kw0,
            task_service=task_service,
            process_service=process_service,
            db_path=db_path,
            rng=random.Random(11),
            now=dt1,
        )
    )
    assert res2["status"] == "deferred"
    assert res2["retry_count"] == 2

    dt2 = datetime.fromisoformat(res2["rescheduled_at"])
    res3 = asyncio.run(
        execute_planned_sample(
            plan_date,
            kw0,
            task_service=task_service,
            process_service=process_service,
            db_path=db_path,
            rng=random.Random(12),
            now=dt2,
        )
    )
    assert res3["status"] == "skipped"

    # 2. 释放并发锁，但触发失败保护（验证码/登录失效）-> 当日剩余全部计划（kw1, kw2）熔断暂停
    process_service.processes.clear()
    guard.record_failure(f"[行情采样] {kw1}", "风控验证码拦截", cookie_path=str(acc))

    res_pause = asyncio.run(
        execute_planned_sample(
            plan_date,
            kw1,
            task_service=task_service,
            process_service=process_service,
            db_path=db_path,
            now=dt2 + timedelta(minutes=15),
        )
    )
    assert res_pause["status"] == "paused"
    assert res_pause["paused_count"] == 2

    final_plan = get_daily_hot_plan(plan_date, db_path=db_path)
    assert final_plan["paused"] is True
    assert final_plan["summary"]["skipped"] == 1
    assert final_plan["summary"]["paused"] == 2
    assert final_plan["summary"]["planned"] == 0
    by_kw = {i["keyword"]: i for i in final_plan["items"]}
    assert by_kw[kw1]["status"] == "paused"
    assert by_kw[kw2]["status"] == "paused"


def test_settings_validation_bounds(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "account_1.json").write_text("{}", encoding="utf-8")

    # 窗口不足 4 小时 -> 报错
    with pytest.raises(ValueError, match="4 小时"):
        validate_hot_settings(
            HotPlannerSettings(window_start="09:00", window_end="11:00")
        )
    # 预算超上限 -> 报错
    with pytest.raises(ValueError, match="1~60"):
        validate_hot_settings(HotPlannerSettings(daily_budget=61))
    # 间隔低于安全底线 -> 报错
    with pytest.raises(ValueError, match="5~120"):
        validate_hot_settings(HotPlannerSettings(min_gap_minutes=3))
    # 休息日超范围 -> 报错
    with pytest.raises(ValueError, match="0~2"):
        validate_hot_settings(HotPlannerSettings(rest_days_per_week=3))
    # 窗口早于 04:30 或跨过次日 04:20 -> 报错
    with pytest.raises(ValueError, match="04:30"):
        validate_hot_settings(
            HotPlannerSettings(window_start="03:00", window_end="23:00")
        )
    with pytest.raises(ValueError, match="04:20"):
        validate_hot_settings(
            HotPlannerSettings(window_start="05:00", window_end="04:25")
        )
    # 路径穿越账号 -> 报错
    with pytest.raises(ValueError, match="路径无效"):
        validate_hot_settings(
            HotPlannerSettings(sampling_account="../state/account_1.json"),
            state_dir=str(state_dir),
            check_account_exists=True,
        )
    # 账号不存在 -> 报错
    with pytest.raises(ValueError, match="不存在"):
        validate_hot_settings(
            HotPlannerSettings(sampling_account="missing_acc"),
            state_dir=str(state_dir),
            check_account_exists=True,
        )

    # 合法配置保存并读取（budget > 30 带高预算警告标志）
    db_path = str(tmp_path / "settings.db")
    saved = save_hot_settings(
        HotPlannerSettings(daily_budget=35, sampling_account="account_1"),
        db_path=db_path,
        state_dir=str(state_dir),
        check_account_exists=True,
    )
    loaded = load_hot_settings(db_path=db_path)
    assert loaded.daily_budget == 35
    assert loaded.to_dict()["high_budget_warning"] is True
    assert saved.sampling_account == "account_1"


def test_scheduler_reload_preserves_hot_planner_jobs(tmp_path):
    db_path = str(tmp_path / "sched.db")
    acc = tmp_path / "account_1.json"
    acc.write_text("{}", encoding="utf-8")
    task_service = _create_hot_tasks(db_path, str(acc), count=3)
    save_hot_settings(
        HotPlannerSettings(daily_budget=3, rest_days_per_week=0), db_path=db_path
    )

    scheduler = SchedulerService(FakeProcessService())
    scheduler.configure_hot_planner(lambda: task_service, db_path=db_path)
    assert scheduler.scheduler.get_job(HOT_PLAN_DAILY_JOB_ID) is not None

    # 重载常规 cron 任务后，每日 04:30 随机计划器 job 仍保持存在
    cron_task = Task(
        id=99,
        task_name="常规任务",
        enabled=True,
        keyword="test",
        max_pages=1,
        personal_only=True,
        cron="15 10 * * *",
        ai_prompt_base_file="prompts/base_prompt.txt",
        ai_prompt_criteria_file="",
    )
    asyncio.run(scheduler.reload_jobs([cron_task]))
    assert scheduler.scheduler.get_job(HOT_PLAN_DAILY_JOB_ID) is not None
    assert scheduler.scheduler.get_job("task_99") is not None


def test_cross_midnight_operational_date_and_window_end_deferral_cap(tmp_path):
    from types import SimpleNamespace
    from src.api.routes import arbitrage as arbitrage_routes
    from src.services.arbitrage_hot_planner import (
        SAMPLE_START_LOCK,
        cancel_planned_keyword,
        resolve_operational_plan_date,
    )

    # 1. 共享同一把进程内采样启动锁
    assert arbitrage_routes._sample_start_lock is SAMPLE_START_LOCK

    # 2. 00:00~04:29 仍归属前一日运行日，04:30 起切日
    assert (
        resolve_operational_plan_date(datetime(2026, 12, 23, 0, 15, tzinfo=SHANGHAI_TZ))
        == "2026-12-22"
    )
    assert (
        resolve_operational_plan_date(datetime(2026, 12, 23, 4, 29, tzinfo=SHANGHAI_TZ))
        == "2026-12-22"
    )
    assert (
        resolve_operational_plan_date(datetime(2026, 12, 23, 4, 30, tzinfo=SHANGHAI_TZ))
        == "2026-12-23"
    )

    # 3. 00:55 发生并发冲突顺延 6~12 分钟会越过 01:00 窗口上限 -> 直接跳过不进入深夜
    db_path = str(tmp_path / "midnight.db")
    acc = tmp_path / "account_1.json"
    acc.write_text("{}", encoding="utf-8")
    task_service = _create_hot_tasks(db_path, str(acc), count=2)
    save_hot_settings(
        HotPlannerSettings(
            daily_budget=2,
            window_start="05:00",
            window_end="01:00",
            rest_days_per_week=0,
        ),
        db_path=db_path,
    )
    plan = generate_daily_hot_plan("2026-12-22", db_path=db_path, rng=random.Random(1))
    kw0 = plan["items"][0]["keyword"]
    kw1 = plan["items"][1]["keyword"]

    process_service = FakeProcessService()
    process_service.processes = {999: SimpleNamespace(returncode=None)}
    late_res = asyncio.run(
        execute_planned_sample(
            "2026-12-22",
            kw0,
            task_service=task_service,
            process_service=process_service,
            db_path=db_path,
            rng=random.Random(1),
            now=datetime(2026, 12, 23, 0, 55, tzinfo=SHANGHAI_TZ),
        )
    )
    assert late_res["status"] == "skipped"
    assert "超出今日采样窗口" in late_res["note"]

    # 4. 取消候选词的待执行计划项与调度 job
    scheduler = SchedulerService(FakeProcessService())
    scheduler.schedule_hot_plan_item(
        "2026-12-22", kw1, datetime(2026, 12, 23, 0, 40, tzinfo=SHANGHAI_TZ)
    )
    cancelled = cancel_planned_keyword(
        kw1,
        plan_date="2026-12-22",
        db_path=db_path,
        scheduler_service=scheduler,
    )
    assert cancelled == 1
    assert scheduler.scheduler.get_job(scheduler._hot_item_job_id("2026-12-22", kw1)) is None
    updated_plan = get_daily_hot_plan("2026-12-22", db_path=db_path)
    by_kw = {i["keyword"]: i for i in updated_plan["items"]}
    assert by_kw[kw1]["status"] == "skipped"

