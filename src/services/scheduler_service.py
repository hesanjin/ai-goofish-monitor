"""
调度服务
负责管理定时任务的调度
"""
import os
from datetime import datetime
from typing import Callable, List, Optional
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from src.core.cron_utils import build_cron_trigger
from src.domain.models.task import Task
from src.services.arbitrage_hot_planner import (
    DAILY_PLAN_GENERATION_HOUR,
    DAILY_PLAN_GENERATION_MINUTE,
    SHANGHAI_TZ,
    execute_planned_sample,
    generate_daily_hot_plan,
    get_daily_hot_plan,
    mark_missed_plan_items_skipped,
    resolve_operational_plan_date,
)
from src.services.price_history_service import normalize_keyword_slug
from src.services.process_service import ProcessService

HOT_PLAN_DAILY_JOB_ID = "hot_plan_daily_generator"
HOT_PLAN_ITEM_JOB_PREFIX = "hot_plan_item:"
DEFAULT_SCHEDULE_JITTER_SEC = 14400


def _parse_jitter_env(
    raw_value: Optional[str],
    fallback: int = DEFAULT_SCHEDULE_JITTER_SEC,
) -> Optional[int]:
    """解析 SCHEDULE_JITTER_SEC：未设置/非法/负数回退默认 14400 秒；显式 0 表示关闭随机延迟。"""
    text = (raw_value or "").strip()
    if not text:
        return fallback
    try:
        parsed = int(text)
    except ValueError:
        return fallback
    if parsed < 0:
        return fallback
    return None if parsed == 0 else parsed


def _resolve_task_jitter(task: Task) -> Optional[int]:
    default_jitter = _parse_jitter_env(os.getenv("SCHEDULE_JITTER_SEC"))
    task_jitter = getattr(task, "jitter_sec", None)
    if task_jitter is None or task_jitter == "":
        return default_jitter
    try:
        parsed = int(task_jitter)
    except (TypeError, ValueError):
        return default_jitter
    if parsed < 0:
        return default_jitter
    return None if parsed == 0 else parsed


class SchedulerService:
    """调度服务"""

    def __init__(self, process_service: ProcessService):
        self.scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
        self.process_service = process_service
        self._hot_task_service_factory: Optional[Callable[[], object]] = None
        self._hot_db_path: Optional[str] = None

    def start(self):
        """启动调度器"""
        if not self.scheduler.running:
            self.scheduler.start()
            print("调度器已启动")

    def stop(self):
        """停止调度器"""
        if self.scheduler.running:
            self.scheduler.shutdown()
            print("调度器已停止")

    def get_next_run_time(self, task_id: int):
        job = self.scheduler.get_job(f"task_{task_id}")
        if job is None:
            return None

        next_run_time = getattr(job, "next_run_time", None)
        if next_run_time is not None:
            return next_run_time

        trigger = getattr(job, "trigger", None)
        if trigger is None or not hasattr(trigger, "get_next_fire_time"):
            return None

        try:
            now = datetime.now(self.scheduler.timezone)
            return trigger.get_next_fire_time(None, now)
        except Exception:
            return None

    async def reload_jobs(self, tasks: List[Task]):
        """重新加载所有常规定时任务（保留每日随机热销计划器 job）。"""
        print("正在重新加载定时任务...")
        for job in list(self.scheduler.get_jobs()):
            if str(job.id).startswith("task_"):
                self.scheduler.remove_job(job.id)

        for task in tasks:
            if task.enabled and task.cron:
                try:
                    jitter = _resolve_task_jitter(task)
                    trigger = build_cron_trigger(
                        task.cron,
                        timezone=self.scheduler.timezone,
                        jitter=jitter,
                    )
                    self.scheduler.add_job(
                        self._run_task,
                        trigger=trigger,
                        args=[task.id, task.task_name],
                        id=f"task_{task.id}",
                        name=f"Scheduled: {task.task_name}",
                        replace_existing=True
                    )
                    print(f"  -> 已为任务 '{task.task_name}' 添加定时规则: '{task.cron}'")
                except ValueError as e:
                    print(f"  -> [警告] 任务 '{task.task_name}' 的 Cron 表达式无效: {e}")

        print("定时任务加载完成")

    def configure_hot_planner(
        self,
        task_service_factory: Callable[[], object],
        *,
        db_path: Optional[str] = None,
    ) -> None:
        """注册每日 04:30 随机计划生成 job，并水合当日剩余一次性采样 job。"""
        self._hot_task_service_factory = task_service_factory
        self._hot_db_path = db_path
        trigger = CronTrigger(
            hour=DAILY_PLAN_GENERATION_HOUR,
            minute=DAILY_PLAN_GENERATION_MINUTE,
            timezone=self.scheduler.timezone,
        )
        self.scheduler.add_job(
            self._generate_and_schedule_daily_hot_plan,
            trigger=trigger,
            id=HOT_PLAN_DAILY_JOB_ID,
            name="Hot Arbitrage Daily Random Planner (04:30)",
            replace_existing=True,
        )
        self.ensure_today_hot_plan_scheduled()

    def _hot_item_job_id(self, plan_date: str, keyword: str) -> str:
        return f"{HOT_PLAN_ITEM_JOB_PREFIX}{plan_date}:{normalize_keyword_slug(keyword)}"

    def schedule_hot_plan_item(
        self,
        plan_date: str,
        keyword: str,
        run_at: datetime,
    ) -> None:
        """为单条热销采样计划注册一次性 DateTrigger job。"""
        run_dt = run_at.astimezone(SHANGHAI_TZ) if run_at.tzinfo else run_at.replace(tzinfo=SHANGHAI_TZ)
        self.scheduler.add_job(
            self._run_hot_plan_item,
            trigger=DateTrigger(run_date=run_dt, timezone=self.scheduler.timezone),
            args=[plan_date, keyword],
            id=self._hot_item_job_id(plan_date, keyword),
            name=f"Hot Sample: {keyword} ({plan_date})",
            replace_existing=True,
            misfire_grace_time=300,
        )

    def remove_hot_plan_item_job(self, plan_date: str, keyword: str) -> bool:
        """移除单条热销采样一次性 job。"""
        job_id = self._hot_item_job_id(plan_date, keyword)
        if self.scheduler.get_job(job_id) is not None:
            self.scheduler.remove_job(job_id)
            return True
        return False

    def remove_hot_plan_jobs(self, plan_date: str) -> int:
        """移除指定日期所有尚未触发的热销采样一次性 job。"""
        prefix = f"{HOT_PLAN_ITEM_JOB_PREFIX}{plan_date}:"
        removed = 0
        for job in list(self.scheduler.get_jobs()):
            if str(job.id).startswith(prefix):
                self.scheduler.remove_job(job.id)
                removed += 1
        return removed

    def ensure_today_hot_plan_scheduled(self, *, now: Optional[datetime] = None) -> dict:
        """水合或生成当前运行日热销随机计划：已过期的标为 skipped，未过期的挂载一次性 job。"""
        current_dt = (
            now.astimezone(SHANGHAI_TZ)
            if now and now.tzinfo
            else (now.replace(tzinfo=SHANGHAI_TZ) if now else datetime.now(SHANGHAI_TZ))
        )
        today_str = resolve_operational_plan_date(current_dt)
        plan = generate_daily_hot_plan(today_str, db_path=self._hot_db_path, now=current_dt)
        mark_missed_plan_items_skipped(today_str, now=current_dt, db_path=self._hot_db_path)
        plan = get_daily_hot_plan(today_str, db_path=self._hot_db_path)

        for item in plan["items"]:
            if item["status"] != "planned":
                continue
            try:
                planned_dt = datetime.fromisoformat(item["planned_at"])
            except ValueError:
                continue
            self.schedule_hot_plan_item(today_str, item["keyword"], planned_dt)
        return plan

    async def _generate_and_schedule_daily_hot_plan(self) -> None:
        self.ensure_today_hot_plan_scheduled()

    async def _run_hot_plan_item(self, plan_date: str, keyword: str) -> None:
        if self._hot_task_service_factory is None:
            return
        task_service = self._hot_task_service_factory()
        await execute_planned_sample(
            plan_date,
            keyword,
            task_service=task_service,
            process_service=self.process_service,
            scheduler_service=self,
            db_path=self._hot_db_path,
        )

    async def _run_task(self, task_id: int, task_name: str):
        """执行定时任务"""
        print(f"定时任务触发: 正在为任务 '{task_name}' 启动爬虫...")
        await self.process_service.start_task(task_id, task_name)
