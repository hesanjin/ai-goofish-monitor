import fcntl
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import dependencies as deps
from src.api.routes import arbitrage
from src.failure_guard import FailureGuard
from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.infrastructure.persistence.sqlite_connection import sqlite_connection
from src.infrastructure.persistence.sqlite_task_repository import SqliteTaskRepository
from src.infrastructure.persistence.storage_names import normalize_keyword_slug
from src.services.task_service import TaskService
from tests.conftest import FakeProcessService, FakeSchedulerService


def _insert_snapshots(db_path: str, rows: list[dict]) -> None:
    bootstrap_sqlite_storage(db_path, legacy_config_file=None)
    with sqlite_connection(db_path) as conn:
        for row in rows:
            keyword = row["keyword"]
            snapshot_time = row["snapshot_time"]
            conn.execute(
                """
                INSERT INTO price_snapshots (
                    keyword_slug, keyword, task_name, snapshot_time, snapshot_day,
                    run_id, item_id, title, price, price_display, tags_json, region,
                    seller, publish_time, link
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalize_keyword_slug(keyword),
                    keyword,
                    row["task_name"],
                    snapshot_time,
                    snapshot_time[:10],
                    row.get("run_id", "run-1"),
                    str(row["item_id"]),
                    row["title"],
                    float(row["price"]),
                    f"¥{row['price']}",
                    json.dumps(row.get("tags", []), ensure_ascii=False),
                    row.get("region", "上海"),
                    row.get("seller", "个人卖家"),
                    row.get("publish_time", snapshot_time[:16].replace("T", " ")),
                    row.get("link", f"https://www.goofish.com/item?id={row['item_id']}"),
                ),
            )
        conn.commit()


def _make_go_snapshots(
    keyword: str,
    *,
    count: int = 24,
    snapshot_time: str = "2026-12-19T09:00:00",
    run_id: str = "r1",
) -> list[dict]:
    rows = []
    for i in range(count):
        rows.append(
            {
                "keyword": keyword,
                "task_name": f"[行情采样] {keyword}",
                "snapshot_time": snapshot_time,
                "run_id": run_id,
                "item_id": f"{normalize_keyword_slug(keyword)}_{i}",
                "title": f"国行 {keyword} 个人自用成色好 #{i}",
                "price": 1200 + i * 15,
                "seller": f"user_{i}",
            }
        )
    # 夹杂 2 条噪音方便验证双 Tab
    rows.append(
        {
            "keyword": keyword,
            "task_name": f"[行情采样] {keyword}",
            "snapshot_time": snapshot_time,
            "run_id": run_id,
            "item_id": f"{normalize_keyword_slug(keyword)}_noise_box",
            "title": f"{keyword} 原装空盒 仅包装盒",
            "price": 45,
            "seller": "box_seller",
        }
    )
    rows.append(
        {
            "keyword": keyword,
            "task_name": f"[行情采样] {keyword}",
            "snapshot_time": snapshot_time,
            "run_id": run_id,
            "item_id": f"{normalize_keyword_slug(keyword)}_noise_broken",
            "title": f"{keyword} 进水不开机 零件机",
            "price": 320,
            "seller": "broken_seller",
        }
    )
    return rows


@pytest.fixture()
def arb_context(tmp_path, monkeypatch):
    db_path = tmp_path / "app.sqlite3"
    prompts_dir = tmp_path / "prompts"
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    account_file = state_dir / "acc_1.json"
    account_file.write_text('{"cookies": []}', encoding="utf-8")

    monkeypatch.setenv("ARBITRAGE_PROMPTS_DIR", str(prompts_dir))
    monkeypatch.setenv("ACCOUNT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(arbitrage, "STATE_FILE", str(tmp_path / "missing_state.json"))

    repository = SqliteTaskRepository(db_path=str(db_path), legacy_config_file=None)
    task_service = TaskService(repository)
    process_service = FakeProcessService()
    process_service.failure_guard = FailureGuard(
        path=str(tmp_path / "failure-guard.json"),
        threshold=2,
        pause_seconds=3600,
    )
    scheduler_service = FakeSchedulerService()

    async def mark_started(task_id: int):
        await task_service.update_task_status(task_id, True)

    async def mark_stopped(task_id: int):
        task = await task_service.get_task(task_id)
        if task:
            await task_service.update_task_status(task_id, False)

    process_service.set_lifecycle_hooks(on_started=mark_started, on_stopped=mark_stopped)

    app = FastAPI()
    app.include_router(arbitrage.router)
    app.dependency_overrides[deps.get_task_service] = lambda: task_service
    app.dependency_overrides[deps.get_process_service] = lambda: process_service
    app.dependency_overrides[deps.get_scheduler_service] = lambda: scheduler_service

    client = TestClient(app)
    return {
        "client": client,
        "db_path": str(db_path),
        "prompts_dir": prompts_dir,
        "state_dir": state_dir,
        "account_file": str(account_file),
        "task_service": task_service,
        "process_service": process_service,
        "scheduler_service": scheduler_service,
    }


def test_seed_leaderboard_detail_with_slash_keyword_and_dynamic_recalc(arb_context):
    client = arb_context["client"]
    db_path = arb_context["db_path"]

    # 1. 批量添加含 "/" 与 "." 的候选词，校验错峰与幂等跳过
    resp = client.post(
        "/api/arbitrage/seed",
        json={
            "keywords": ["索尼 24-70 f/2.8", "iphone se3 128g", "iphone se3 128g"],
            "max_pages": 2,
            "account_state_file": arb_context["account_file"],
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["created"]) == 2
    assert body["created"][0]["cron"] != body["created"][1]["cron"]
    assert arb_context["scheduler_service"].reload_calls == 1

    # 再次 seed 不传 update 全部跳过
    resp_dup = client.post(
        "/api/arbitrage/seed",
        json={"keywords": ["索尼 24-70 f/2.8"], "max_pages": 2},
    )
    assert resp_dup.status_code == 200
    assert resp_dup.json()["skipped"] == ["索尼 24-70 f/2.8"]

    # 超范围页数校验
    resp_bad = client.post(
        "/api/arbitrage/seed",
        json={"keywords": ["test"], "max_pages": 8},
    )
    assert resp_bad.status_code == 400

    # 2. 尚未采样前，两个新词也应合并出现在 leaderboard（WATCH 状态）
    lb_empty = client.get("/api/arbitrage/leaderboard")
    assert lb_empty.status_code == 200
    assert len(lb_empty.json()["items"]) == 2
    assert all(item["verdict"] == "WATCH" for item in lb_empty.json()["items"])
    assert all(item["sampling_task_id"] is not None for item in lb_empty.json()["items"])

    # 3. 写入真实多样本快照后，验证含 "/" 的 detail 查询、Top20 有效低价排序、剔除噪音及动态毛利重算
    _insert_snapshots(db_path, _make_go_snapshots("索尼 24-70 f/2.8", count=24))
    detail_default = client.get(
        "/api/arbitrage/detail",
        params={"keyword": "索尼 24-70 f/2.8", "margin": 0.18, "fee": 30},
    )
    assert detail_default.status_code == 200
    d1 = detail_default.json()
    assert d1["verdict"] == "GO"
    assert d1["valid_item_count"] == 24
    assert d1["rejected_count"] == 2
    assert len(d1["valid_items"]) == 20
    assert d1["valid_items"][0]["price"] <= d1["valid_items"][-1]["price"]
    assert len(d1["rejected_items"]) == 2

    # 调高目标毛利后推荐上限应同步下降
    detail_strict = client.get(
        "/api/arbitrage/detail",
        params={"keyword": "索尼 24-70 f/2.8", "margin": 0.30, "fee": 60},
    )
    assert detail_strict.status_code == 200
    assert detail_strict.json()["recommended_max_price"] < d1["recommended_max_price"]


def test_sample_once_guards_concurrency_cooldown_account_and_failure_guard(arb_context, tmp_path):
    client = arb_context["client"]
    db_path = arb_context["db_path"]

    # 未 seed 的词 -> 404
    r404 = client.post("/api/arbitrage/sample-once", json={"keyword": "not exist"})
    assert r404.status_code == 404

    # 创建采样词（绑定真实账号文件）
    client.post(
        "/api/arbitrage/seed",
        json={
            "keywords": ["iphone se3 128g", "switch oled"],
            "account_state_file": arb_context["account_file"],
        },
    )

    # 1. 30 分钟冷却锁 -> 429
    recent_time = (datetime.now() - timedelta(minutes=8)).isoformat(timespec="seconds")
    _insert_snapshots(
        db_path,
        _make_go_snapshots("iphone se3 128g", count=5, snapshot_time=recent_time),
    )
    r_cool = client.post(
        "/api/arbitrage/sample-once",
        json={"keyword": "iphone se3 128g", "cooldown_minutes": 30},
    )
    assert r_cool.status_code == 429
    assert "冷却期" in r_cool.json()["detail"]

    # 2. CLI 文件锁占用 -> 409
    lock_path = Path(db_path).parent / ".arbitrage_sample.lock"
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            r_cli_lock = client.post(
                "/api/arbitrage/sample-once",
                json={"keyword": "switch oled"},
            )
            assert r_cli_lock.status_code == 409
            assert "终端命令行" in r_cli_lock.json()["detail"]
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    # 3. 绑定账号文件缺失 -> 400
    client.post(
        "/api/arbitrage/seed",
        json={
            "keywords": ["switch oled"],
            "account_state_file": str(tmp_path / "missing_acc.json"),
            "update": True,
        },
    )
    r_no_acc = client.post("/api/arbitrage/sample-once", json={"keyword": "switch oled"})
    assert r_no_acc.status_code == 400
    assert "登录态" in r_no_acc.json()["detail"]

    # 恢复有效账号后触发 FailureGuard 熔断 -> 429
    client.post(
        "/api/arbitrage/seed",
        json={
            "keywords": ["switch oled"],
            "account_state_file": arb_context["account_file"],
            "update": True,
        },
    )
    guard = arb_context["process_service"].failure_guard
    guard.record_failure("[行情采样] switch oled", "cookie expired", cookie_path=arb_context["account_file"])
    guard.record_failure("[行情采样] switch oled", "cookie expired", cookie_path=arb_context["account_file"])
    r_guard = client.post("/api/arbitrage/sample-once", json={"keyword": "switch oled"})
    assert r_guard.status_code == 429
    assert "暂停保护期" in r_guard.json()["detail"]

    # 清除 FailureGuard 后成功启动，并立刻触发运行中并发锁 -> 409
    guard.record_success("[行情采样] switch oled")
    r_ok = client.post("/api/arbitrage/sample-once", json={"keyword": "switch oled"})
    assert r_ok.status_code == 200
    assert len(arb_context["process_service"].started) == 1

    # 冷却参数不允许 <= 0 绕过防刷保护 -> 422
    r_bad_cool = client.post(
        "/api/arbitrage/sample-once",
        json={"keyword": "iphone se3 128g", "cooldown_minutes": 0},
    )
    assert r_bad_cool.status_code == 422

    # 任意任务运行中，其他词也不允许并发启动 -> 409
    r_busy = client.post(
        "/api/arbitrage/sample-once",
        json={"keyword": "iphone se3 128g"},
    )
    assert r_busy.status_code == 409
    assert "正在运行" in r_busy.json()["detail"]

    # 排行榜应返回 any_task_running=True
    lb = client.get("/api/arbitrage/leaderboard").json()
    assert lb["any_task_running"] is True


def test_promote_force_gate_idempotent_update_and_delete_snapshot_protection(arb_context):
    client = arb_context["client"]
    db_path = arb_context["db_path"]

    # 1. 创建冷门词（仅 8 条样本 -> WATCH，但已有分位）
    client.post(
        "/api/arbitrage/seed",
        json={
            "keywords": ["ricoh gr3x", "iphone se3 128g"],
            "account_state_file": arb_context["account_file"],
        },
    )
    _insert_snapshots(db_path, _make_go_snapshots("ricoh gr3x", count=8))
    _insert_snapshots(db_path, _make_go_snapshots("iphone se3 128g", count=20))

    # 非 GO 词未传 force=true -> 400
    r_block = client.post("/api/arbitrage/promote", json={"keyword": "ricoh gr3x"})
    assert r_block.status_code == 400

    # 非法轮询间隔 -> 400
    r_bad_int = client.post(
        "/api/arbitrage/promote",
        json={"keyword": "iphone se3 128g", "interval_minutes": 5},
    )
    assert r_bad_int.status_code == 400

    # 勾选 force=true 允许强转蹲货（占 slot 0）
    r_force = client.post(
        "/api/arbitrage/promote",
        json={"keyword": "ricoh gr3x", "force": True, "interval_minutes": 20},
    )
    assert r_force.status_code == 200
    assert r_force.json()["action"] == "created"
    assert Path(r_force.json()["criteria_file"]).exists()
    ricoh_initial_cron = r_force.json()["task"]["cron"]

    # GO 词正常转蹲货（占 slot 1）
    r_go = client.post(
        "/api/arbitrage/promote",
        json={"keyword": "iphone se3 128g", "interval_minutes": 20, "margin": 0.18},
    )
    assert r_go.status_code == 200
    first_max = int(r_go.json()["task"]["max_price"])
    se3_cron = r_go.json()["task"]["cron"]
    assert ricoh_initial_cron != se3_cron

    # 更新第 1 个蹲货任务（slot 0）时，必须保留其原有 slot 0 错峰，不能与 slot 1 撞车
    r_force_update = client.post(
        "/api/arbitrage/promote",
        json={"keyword": "ricoh gr3x", "force": True, "interval_minutes": 20},
    )
    assert r_force_update.status_code == 200
    assert r_force_update.json()["action"] == "updated"
    assert r_force_update.json()["task"]["cron"] == ricoh_initial_cron
    assert r_force_update.json()["task"]["cron"] != se3_cron

    # 第二次 promote 幂等更新价格线与描述
    r_go_update = client.post(
        "/api/arbitrage/promote",
        json={"keyword": "iphone se3 128g", "interval_minutes": 30, "margin": 0.25},
    )
    assert r_go_update.status_code == 200
    assert r_go_update.json()["action"] == "updated"
    assert int(r_go_update.json()["task"]["max_price"]) < first_max

    # 排行榜应返回 snipe_task_id、snipe_max_price 与 snipe_account_state_file
    lb_items = {
        row["keyword"]: row
        for row in client.get("/api/arbitrage/leaderboard").json()["items"]
    }
    assert lb_items["iphone se3 128g"]["snipe_task_id"] is not None
    assert lb_items["iphone se3 128g"]["snipe_max_price"] == r_go_update.json()["task"]["max_price"]
    assert lb_items["iphone se3 128g"]["snipe_account_state_file"] == arb_context["account_file"]

    # 2. 移除仍有同名 [蹲货狙击] 的候选词 -> 删除采样任务但保留 price_snapshots
    r_del_protected = client.delete(
        "/api/arbitrage/keyword",
        params={"keyword": "iphone se3 128g"},
    )
    assert r_del_protected.status_code == 200
    assert r_del_protected.json()["deleted_sampling_task"] is True
    assert r_del_protected.json()["snapshots_preserved_for_snipe"] is True
    assert r_del_protected.json()["deleted_snapshots"] == 0

    # 采样任务已删且蹲货任务仍在用快照时，再次移除应返回 409 提示先删蹲货任务
    r_del_conflict = client.delete(
        "/api/arbitrage/keyword",
        params={"keyword": "iphone se3 128g"},
    )
    assert r_del_conflict.status_code == 409
    assert "蹲货狙击" in r_del_conflict.json()["detail"]

    # 3. 移除无蹲货任务的纯废弃词 -> 连同快照一起清理干净
    client.post("/api/arbitrage/seed", json={"keywords": ["sony zv-e10"]})
    _insert_snapshots(db_path, _make_go_snapshots("sony zv-e10", count=6))
    r_del_clean = client.delete(
        "/api/arbitrage/keyword",
        params={"keyword": "sony zv-e10"},
    )
    assert r_del_clean.status_code == 200
    assert r_del_clean.json()["deleted_sampling_task"] is True
    assert r_del_clean.json()["snapshots_preserved_for_snipe"] is False
    assert r_del_clean.json()["deleted_snapshots"] == 8

    # 再次删除同一废弃词 -> 404，且排行榜中彻底消失无僵尸行
    r_del_again = client.delete(
        "/api/arbitrage/keyword",
        params={"keyword": "sony zv-e10"},
    )
    assert r_del_again.status_code == 404
    remaining_kws = [
        row["keyword"]
        for row in client.get("/api/arbitrage/leaderboard").json()["items"]
    ]
    assert "sony zv-e10" not in remaining_kws

    # 4. 仅剩历史 [蹲货狙击] 截断快照的僵尸词（无任何存活任务）也能被彻底清除
    _insert_snapshots(
        db_path,
        [
            {
                "keyword": "orphan snipe kw",
                "task_name": "[蹲货狙击] orphan snipe kw",
                "snapshot_time": "2026-12-19T09:00:00",
                "run_id": "old-snipe",
                "item_id": "orphan_1",
                "title": "残留蹲货快照商品",
                "price": 500,
                "seller": "u1",
            }
        ],
    )
    r_del_orphan = client.delete(
        "/api/arbitrage/keyword",
        params={"keyword": "orphan snipe kw"},
    )
    assert r_del_orphan.status_code == 200
    assert r_del_orphan.json()["deleted_snapshots"] == 1


def test_seed_avoids_cron_collision_after_deleting_earlier_task(arb_context):
    client = arb_context["client"]

    # 先创建 A（slot 0）和 B（slot 1）
    r1 = client.post("/api/arbitrage/seed", json={"keywords": ["kw a", "kw b"]})
    assert r1.status_code == 200
    cron_a = r1.json()["created"][0]["cron"]
    cron_b = r1.json()["created"][1]["cron"]
    assert cron_a != cron_b

    # 删除 A 后再新增 C，C 应复用空出的 slot 0 而不会与 B 撞在同一分钟
    r_del = client.delete("/api/arbitrage/keyword", params={"keyword": "kw a"})
    assert r_del.status_code == 200

    r2 = client.post("/api/arbitrage/seed", json={"keywords": ["kw c"]})
    assert r2.status_code == 200
    cron_c = r2.json()["created"][0]["cron"]
    assert cron_c != cron_b
    assert cron_c == cron_a


