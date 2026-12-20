"""
arbitrage_cli.py 全链路离线集成测试（临时 SQLite + Mock 执行器，0 闲鱼网络请求）。
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

from scripts import arbitrage_cli
from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.infrastructure.persistence.sqlite_connection import sqlite_connection
from src.infrastructure.persistence.sqlite_task_repository import SqliteTaskRepository
from src.infrastructure.persistence.storage_names import normalize_keyword_slug


def _seed_fake_snapshots(db_path: str, keyword: str, snapshot_time: str = "2026-12-20T09:00:00") -> None:
    bootstrap_sqlite_storage(db_path)
    with sqlite_connection(db_path) as conn:
        for i in range(16):
            conn.execute(
                """
                INSERT OR REPLACE INTO price_snapshots (
                    keyword_slug, keyword, task_name, snapshot_time, snapshot_day,
                    run_id, item_id, title, price, price_display, tags_json,
                    region, seller, publish_time, link
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalize_keyword_slug(keyword),
                    keyword,
                    f"[行情采样] {keyword}",
                    snapshot_time,
                    snapshot_time[:10],
                    "run_1",
                    f"it_{i}",
                    f"国行 {keyword} 个人自用 #{i}",
                    1200 + i * 15,
                    f"¥{1200 + i * 15}",
                    json.dumps([], ensure_ascii=False),
                    "北京",
                    f"seller_{i}",
                    "2026-12-20 08:00",
                    f"https://www.goofish.com/item?id=it_{i}",
                ),
            )
        conn.commit()


def test_cli_seed_report_inspect_and_promote_offline(tmp_path: Path, capsys):
    db_path = str(tmp_path / "cli.sqlite3")
    prompts_dir = tmp_path / "prompts"
    report_out = tmp_path / "report.md"

    # 1. seed 幂等批量创建错峰采样任务
    code = arbitrage_cli.main(
        [
            "--db-path",
            db_path,
            "seed",
            "iphone se3 128g",
            "switch oled 日版",
            "--pages",
            "2",
            "--account",
            "state/account_1.json",
        ]
    )
    assert code == 0
    repo = SqliteTaskRepository(db_path=db_path)
    tasks = asyncio.run(repo.find_all())
    assert len(tasks) == 2
    assert tasks[0].cron != tasks[1].cron
    assert tasks[0].free_shipping is False

    # 重复 seed 默认跳过不重复建任务
    code = arbitrage_cli.main(["--db-path", db_path, "seed", "iphone se3 128g"])
    assert code == 0
    assert len(asyncio.run(repo.find_all())) == 2

    # 2. 注入本地采样快照并测试 report 与 inspect
    _seed_fake_snapshots(db_path, "iphone se3 128g")

    code = arbitrage_cli.main(
        ["--db-path", db_path, "report", "--output", str(report_out)]
    )
    assert code == 0
    md_text = report_out.read_text(encoding="utf-8")
    assert "🟢 GO" in md_text
    assert "iphone se3 128g" in md_text

    code = arbitrage_cli.main(["--db-path", db_path, "inspect", "iphone se3 128g"])
    assert code == 0
    inspect_out = capsys.readouterr().out
    assert "单品行情深度诊断" in inspect_out
    assert "GO" in inspect_out

    # 3. promote 落盘确定性 criteria 并创建错峰蹲货任务
    code = arbitrage_cli.main(
        [
            "--db-path",
            db_path,
            "promote",
            "iphone se3 128g",
            "--account",
            "state/account_1.json",
            "--prompts-dir",
            str(prompts_dir),
            "--interval-min",
            "20",
        ]
    )
    assert code == 0
    all_tasks = asyncio.run(repo.find_all())
    snipe = next(t for t in all_tasks if t.task_name == "[蹲货狙击] iphone se3 128g")
    assert snipe.decision_mode == "ai"
    assert snipe.analyze_images is False
    assert snipe.free_shipping is False
    assert snipe.max_pages == 1
    assert snipe.new_publish_option == "最新"
    assert Path(snipe.ai_prompt_criteria_file).exists()


def test_cli_sample_once_enforces_cooldown_and_concurrency_locks(tmp_path: Path):
    db_path = str(tmp_path / "guard.sqlite3")
    assert arbitrage_cli.main(["--db-path", db_path, "seed", "iphone se3", "sony zve10"]) == 0

    executed_cmds: list[list[str]] = []
    slept_seconds: list[float] = []

    # 1. 首次正常串行执行 2 个词，词间必须休息 60~90 秒
    code = arbitrage_cli.run_sample_once(
        ["iphone se3", "sony zve10"],
        db_path=db_path,
        cooldown_minutes=30,
        between_min=60,
        between_max=90,
        now_fn=lambda: datetime(2026, 12, 20, 10, 0, 0),
        sleep_fn=slept_seconds.append,
        runner_fn=lambda cmd: (executed_cmds.append(cmd), 0)[1],
    )
    assert code == 0
    assert len(executed_cmds) == 2
    assert len(slept_seconds) == 1
    assert 60 <= slept_seconds[0] <= 90

    # 2. 注入 10 分钟前的快照 -> 30 分钟冷却锁必须拒绝重跑（返回码 3）
    _seed_fake_snapshots(db_path, "iphone se3", snapshot_time="2026-12-20T09:50:00")
    executed_cmds.clear()
    code = arbitrage_cli.run_sample_once(
        ["iphone se3"],
        db_path=db_path,
        cooldown_minutes=30,
        now_fn=lambda: datetime(2026, 12, 20, 10, 0, 0),
        runner_fn=lambda cmd: (executed_cmds.append(cmd), 0)[1],
    )
    assert code == 3
    assert executed_cmds == []

    # 3. 模拟已有任务处于 is_running=1 -> 并发锁必须拒绝启动（返回码 2）
    with sqlite_connection(db_path) as conn:
        conn.execute("UPDATE tasks SET is_running = 1 WHERE task_name = '[行情采样] sony zve10'")
        conn.commit()
    code = arbitrage_cli.run_sample_once(
        ["iphone se3"],
        db_path=db_path,
        force=True,
        runner_fn=lambda cmd: (executed_cmds.append(cmd), 0)[1],
    )
    assert code == 2
    assert executed_cmds == []

    # 4. 模拟另一进程持有跨终端文件互斥锁 -> 并发锁必须拒绝启动（返回码 2）
    with sqlite_connection(db_path) as conn:
        conn.execute("UPDATE tasks SET is_running = 0")
        conn.commit()
    lock_file = tmp_path / ".arbitrage_sample.lock"
    with arbitrage_cli._acquire_serial_sample_lock(lock_file) as locked:
        assert locked is True
        code = arbitrage_cli.run_sample_once(
            ["iphone se3"],
            db_path=db_path,
            lock_file=lock_file,
            force=True,
            runner_fn=lambda cmd: (executed_cmds.append(cmd), 0)[1],
        )
        assert code == 2
        assert executed_cmds == []


def test_cli_promote_invalid_interval_leaves_no_orphan_criteria_file(tmp_path: Path):
    db_path = str(tmp_path / "promo_err.sqlite3")
    prompts_dir = tmp_path / "prompts"
    _seed_fake_snapshots(db_path, "iphone se3 128g")

    code = arbitrage_cli.main(
        [
            "--db-path",
            db_path,
            "promote",
            "iphone se3 128g",
            "--prompts-dir",
            str(prompts_dir),
            "--interval-min",
            "5",
        ]
    )
    assert code == 1
    assert not prompts_dir.exists()
