import asyncio
import subprocess
from pathlib import Path

from src.domain.models.task import Task
from src.services.process_service import ProcessService
from src.services.scheduler_service import SchedulerService, _parse_jitter_env


REPO_ROOT = Path(__file__).resolve().parents[2]
RISK_GUARD_SCRIPT = REPO_ROOT / "risk-guard.sh"


def _build_sample_task(task_id: int = 0, cron: str = "5 9,21 * * *") -> Task:
    return Task(
        id=task_id,
        task_name="[行情采样] iphone se3 64g",
        enabled=True,
        keyword="iphone se3 64g",
        description="sampling",
        analyze_images=False,
        max_pages=2,
        personal_only=False,
        cron=cron,
        ai_prompt_base_file="prompts/base_prompt.txt",
        ai_prompt_criteria_file="",
        decision_mode="keyword",
        keyword_rules=["iphone"],
    )


def test_parse_jitter_env_supports_zero_and_defaults():
    assert _parse_jitter_env(None) == 14400
    assert _parse_jitter_env("") == 14400
    assert _parse_jitter_env("invalid") == 14400
    assert _parse_jitter_env("-10") == 14400
    assert _parse_jitter_env("0") is None
    assert _parse_jitter_env("180") == 180


def test_scheduler_reload_jobs_honors_zero_and_positive_jitter(monkeypatch):
    async def run_scenario():
        scheduler = SchedulerService(ProcessService())
        task = _build_sample_task()

        monkeypatch.setenv("SCHEDULE_JITTER_SEC", "0")
        await scheduler.reload_jobs([task])
        job_zero = scheduler.scheduler.get_job("task_0")
        assert job_zero is not None
        assert job_zero.trigger.jitter is None

        monkeypatch.setenv("SCHEDULE_JITTER_SEC", "180")
        await scheduler.reload_jobs([task])
        job_small = scheduler.scheduler.get_job("task_0")
        assert job_small is not None
        assert job_small.trigger.jitter == 180

    asyncio.run(run_scenario())


def _run_risk_guard_dry(log_dir: Path, state_file: Path) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "GUARD_DRY": "1",
        "GUARD_LOGDIR": str(log_dir),
        "GUARD_STATE": str(state_file),
        "GUARD_TASK_ENABLED": "3",
        "GUARD_RUNNING": "0",
    }
    return subprocess.run(
        ["bash", str(RISK_GUARD_SCRIPT)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def test_risk_guard_ignores_singleton_lock_conflict(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    state_file = tmp_path / "risk-guard.state"
    log_file = log_dir / "iphone_se3_64g_0.log"

    # 第 1 次运行建立基线
    log_file.write_text(
        "-> 任务 '[行情采样] iphone se3 64g' 已加入执行队列。\n"
        "任务 '[行情采样] iphone se3 64g' 正常结束，本次运行共处理了 29 个新商品。\n",
        encoding="utf-8",
    )
    _run_risk_guard_dry(log_dir, state_file)

    # 第 2 次运行出现 SingletonLock 冲突
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(
            "-> 任务 '[行情采样] iphone se3 64g' 已加入执行队列。\n"
            "本次尝试失败: Error: BrowserType.launch_persistent_context: Failed to create a ProcessSingleton "
            "for your profile directory.\n"
            "  - Failed to create /app/data/browser-profile/SingletonLock: File exists (17)\n"
            "任务 '[行情采样] iphone se3 64g' 正常结束，本次运行共处理了 0 个新商品。\n"
        )

    res = _run_risk_guard_dry(log_dir, state_file)
    assert "本地浏览器Profile锁冲突(不算风控)" in res.stdout
    assert "全部任务 enabled=0" not in res.stdout
    state_text = state_file.read_text(encoding="utf-8")
    assert "guard_disabled=0" in state_text


def test_risk_guard_prioritizes_real_risk_over_singleton_lock_and_keeps_generic_abnormal(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    state_file = tmp_path / "risk-guard.state"
    log_file = log_dir / "iphone_se3_64g_0.log"

    log_file.write_text(
        "-> 任务 '[行情采样] iphone se3 64g' 已加入执行队列。\n"
        "任务 '[行情采样] iphone se3 64g' 正常结束，本次运行共处理了 10 个新商品。\n",
        encoding="utf-8",
    )
    _run_risk_guard_dry(log_dir, state_file)

    # 同一轮日志同时含 SingletonLock 和 RGV587 真风控信号 -> 必须按 risk 暂停
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(
            "-> 任务 '[行情采样] iphone se3 64g' 已加入执行队列。\n"
            "本次尝试失败: Failed to create /app/data/browser-profile/SingletonLock: File exists (17)\n"
            "检测到风控或验证触发: RGV587\n"
            "任务 '[行情采样] iphone se3 64g' 正常结束，本次运行共处理了 0 个新商品。\n"
        )

    res_risk = _run_risk_guard_dry(log_dir, state_file)
    assert "检测到真风控信号,已全部暂停" in res_risk.stdout
    assert "kind=risk" in state_file.read_text(encoding="utf-8")

    # 普通非锁冲突的「本次尝试失败」仍应归为 abnormal
    state_file2 = tmp_path / "risk-guard-2.state"
    log_dir2 = tmp_path / "logs2"
    log_dir2.mkdir()
    log_file2 = log_dir2 / "zv_e10_3.log"
    log_file2.write_text(
        "-> 任务 '[行情采样] 索尼 zv-e10' 已加入执行队列。\n"
        "任务 '[行情采样] 索尼 zv-e10' 正常结束，本次运行共处理了 10 个新商品。\n",
        encoding="utf-8",
    )
    _run_risk_guard_dry(log_dir2, state_file2)
    with log_file2.open("a", encoding="utf-8") as fh:
        fh.write(
            "-> 任务 '[行情采样] 索尼 zv-e10' 已加入执行队列。\n"
            "本次尝试失败: TimeoutError: Page.goto: Timeout 30000ms exceeded.\n"
            "任务 '[行情采样] 索尼 zv-e10' 正常结束，本次运行共处理了 0 个新商品。\n"
        )
    res_abn = _run_risk_guard_dry(log_dir2, state_file2)
    assert "运行异常结束,已全部暂停" in res_abn.stdout
    assert "kind=abnormal" in state_file2.read_text(encoding="utf-8")
