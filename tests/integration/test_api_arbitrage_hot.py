"""
电子数码热销/增长榜 API 集成测试（HOT-3 / HOT-4 / HOT-5 + 次红海词库 & AI 拓词，全程 0 闲鱼网络请求）。
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import dependencies as deps
from src.api.routes import arbitrage
from src.failure_guard import FailureGuard
from src.infrastructure.persistence.sqlite_task_repository import SqliteTaskRepository
from src.services.arbitrage_keyword_expander import ExpandedKeywordItem
from src.services.task_service import TaskService
from tests.conftest import FakeProcessService, FakeSchedulerService


@pytest.fixture()
def hot_context(tmp_path, monkeypatch):
    db_path = tmp_path / "hot_api.sqlite3"
    prompts_dir = tmp_path / "prompts"
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    account1 = state_dir / "account_1.json"
    account1.write_text('{"cookies": [{"name": "a1"}]}', encoding="utf-8")
    account2 = state_dir / "account_2.json"
    account2.write_text('{"cookies": [{"name": "a2"}]}', encoding="utf-8")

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

    app = FastAPI()
    app.include_router(arbitrage.router)
    app.dependency_overrides[deps.get_task_service] = lambda: task_service
    app.dependency_overrides[deps.get_process_service] = lambda: process_service
    app.dependency_overrides[deps.get_scheduler_service] = lambda: scheduler_service

    client = TestClient(app)
    return {
        "client": client,
        "db_path": str(db_path),
        "state_dir": state_dir,
        "account1": str(account1),
        "account2": str(account2),
        "task_service": task_service,
        "process_service": process_service,
        "scheduler_service": scheduler_service,
    }


def test_hot_import_catalog_idempotent_account_validation_and_no_fixed_cron(hot_context):
    client = hot_context["client"]

    # 1. 不存在的账号 -> 400
    bad_acc = client.post("/api/arbitrage/hot/import", json={"account": "account_999"})
    assert bad_acc.status_code == 400
    assert "不存在" in bad_acc.json()["detail"]

    # 2. 未知子品类 -> 400
    bad_cat = client.post("/api/arbitrage/hot/import", json={"categories": ["不存在品类"]})
    assert bad_cat.status_code == 400
    assert "未知子品类" in bad_cat.json()["detail"]

    # 3. 首次默认导入（核心 20 词，默认绑定 account_1，无固定 cron）
    resp = client.post("/api/arbitrage/hot/import", json={})
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_selected"] == 20
    assert len(data["created"]) == 20
    assert len(data["skipped"]) == 0
    assert data["account_state_file"].endswith("account_1.json")
    for task in data["created"]:
        assert task["cron"] is None
        assert task["account_strategy"] == "fixed"
        assert task["account_state_file"].endswith("account_1.json")
        assert task["max_pages"] == 2

    # 4. 重复导入幂等跳过全部 20 词
    resp2 = client.post("/api/arbitrage/hot/import", json={})
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert len(data2["created"]) == 0
    assert len(data2["updated"]) == 0
    assert len(data2["skipped"]) == 20

    # 5. 指定单个子品类 + update=True 覆盖更新页数
    resp3 = client.post(
        "/api/arbitrage/hot/import",
        json={"categories": ["手机"], "max_pages": 3, "update": True},
    )
    assert resp3.status_code == 200
    data3 = resp3.json()
    assert data3["total_selected"] == 5
    assert len(data3["updated"]) == 5
    for task in data3["updated"]:
        assert task["max_pages"] == 3
        assert task["cron"] is None
        assert task["account_strategy"] == "fixed"

    # 6. 导入次红海子品类（5 词）
    resp_niche = client.post(
        "/api/arbitrage/hot/import",
        json={"categories": ["运动手表 / 穿戴"]},
    )
    assert resp_niche.status_code == 200
    assert resp_niche.json()["total_selected"] == 5
    assert len(resp_niche.json()["created"]) == 5


def test_hot_settings_and_plan_endpoints(hot_context):
    client = hot_context["client"]

    # 1. 默认设置读取
    res_get = client.get("/api/arbitrage/hot/settings")
    assert res_get.status_code == 200
    body = res_get.json()
    assert body["settings"]["daily_budget"] == 20
    assert body["settings"]["window_start"] == "05:00"
    assert body["settings"]["window_end"] == "01:00"
    assert body["settings"]["min_gap_minutes"] == 12
    assert body["settings"]["rest_days_per_week"] == 1
    assert body["settings"]["sampling_account"] == "account_1"
    assert len(body["categories"]) == 8

    # 2. 更新非法设置（不存在账号 / 窗口过短）-> 400
    bad_acc = client.put(
        "/api/arbitrage/hot/settings",
        json={"sampling_account": "ghost_acc"},
    )
    assert bad_acc.status_code == 400

    bad_win = client.put(
        "/api/arbitrage/hot/settings",
        json={"window_start": "10:00", "window_end": "12:00", "sampling_account": "account_1"},
    )
    assert bad_win.status_code == 400

    # 3. 合法更新保存
    res_put = client.put(
        "/api/arbitrage/hot/settings",
        json={
            "daily_budget": 35,
            "window_start": "06:00",
            "window_end": "00:30",
            "min_gap_minutes": 15,
            "rest_days_per_week": 2,
            "max_pages": 2,
            "hot_want_threshold": 12,
            "sampling_account": "account_1",
        },
    )
    assert res_put.status_code == 200
    saved = res_put.json()["settings"]
    assert saved["daily_budget"] == 35
    assert saved["high_budget_warning"] is True
    assert saved["hot_want_threshold"] == 12

    # 4. 查询计划（空库返回 generated=False，非法日期返回 400）
    bad_date = client.get("/api/arbitrage/hot/plan", params={"plan_date": "2026/12/22"})
    assert bad_date.status_code == 400

    plan_res = client.get("/api/arbitrage/hot/plan", params={"plan_date": "2026-12-22"})
    assert plan_res.status_code == 200
    plan_data = plan_res.json()
    assert plan_data["plan_date"] == "2026-12-22"
    assert plan_data["items"] == []


def test_hot_leaderboard_empty_accumulating_ranked_and_category_filter(hot_context):
    import json
    from datetime import datetime, timedelta
    from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
    from src.infrastructure.persistence.sqlite_connection import sqlite_connection
    from src.infrastructure.persistence.storage_names import normalize_keyword_slug

    client = hot_context["client"]
    db_path = hot_context["db_path"]

    # 1. 空库
    empty_res = client.get("/api/arbitrage/hot/leaderboard")
    assert empty_res.status_code == 200
    empty_data = empty_res.json()
    assert empty_data["items"] == []
    assert empty_data["eligible_count"] == 0
    assert empty_data["accumulating_count"] == 0
    assert empty_data["default_snipe_account"] == "account_2"
    assert len(empty_data["categories"]) == 8

    # 2. 导入「手机」和「游戏机」共 10 词，尚无快照 -> 全部处于积累中
    imp = client.post(
        "/api/arbitrage/hot/import",
        json={"categories": ["手机", "游戏机"]},
    )
    assert imp.status_code == 200
    acc_res = client.get("/api/arbitrage/hot/leaderboard")
    assert acc_res.status_code == 200
    acc_data = acc_res.json()
    assert len(acc_data["items"]) == 10
    assert acc_data["eligible_count"] == 0
    assert acc_data["accumulating_count"] == 10
    assert all(item["accumulating"] is True for item in acc_data["items"])

    # 3. 写入两轮跨时段伪快照：iphone 13 128g（高热高增 GO）与 switch oled（平缓 GO）
    bootstrap_sqlite_storage(db_path, legacy_config_file=None)
    t1 = datetime(2026, 12, 20, 8, 0, 0)
    t2 = t1 + timedelta(hours=24)

    def _seed_kw(kw: str, base_price: int, w1: int, w2: int):
        with sqlite_connection(db_path) as conn:
            for i in range(16):
                item_id = f"{normalize_keyword_slug(kw)}_{i}"
                for run_id, ts, want in [("r1", t1, w1), ("r2", t2, w2)]:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO price_snapshots (
                            keyword_slug, keyword, task_name, snapshot_time, snapshot_day,
                            run_id, item_id, title, price, price_display, tags_json,
                            region, seller, publish_time, link, want_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            normalize_keyword_slug(kw),
                            kw,
                            f"[行情采样] {kw}",
                            ts.isoformat(timespec="seconds"),
                            ts.date().isoformat(),
                            run_id,
                            item_id,
                            f"{kw} 个人自用 无拆修 #{i}",
                            float(base_price + i * 20),
                            f"¥{base_price + i * 20}",
                            json.dumps([], ensure_ascii=False),
                            "上海",
                            f"个人卖家_{i}",
                            ts.strftime("%Y-%m-%d %H:%M"),
                            f"https://www.goofish.com/item?id={item_id}",
                            want,
                        ),
                    )
            conn.commit()

    _seed_kw("iphone 13 128g", 2400, 12, 32)
    _seed_kw("switch oled", 1500, 5, 7)

    ranked_res = client.get("/api/arbitrage/hot/leaderboard", params={"window_days": 7})
    assert ranked_res.status_code == 200
    ranked = ranked_res.json()
    assert ranked["eligible_count"] == 2
    assert ranked["accumulating_count"] == 8
    assert ranked["items"][0]["keyword"] == "iphone 13 128g"
    assert ranked["items"][0]["category"] == "手机"
    assert ranked["items"][0]["accumulating"] is False
    assert ranked["items"][0]["hot_score"] > ranked["items"][1]["hot_score"]
    assert ranked["items"][1]["keyword"] == "switch oled"
    assert ranked["items"][1]["category"] == "游戏机"

    # 4. 子品类过滤：仅保留「手机」（5 词，其中 1 个已出榜，4 个积累中）
    phone_res = client.get(
        "/api/arbitrage/hot/leaderboard",
        params={"category": "手机", "window_days": 7},
    )
    assert phone_res.status_code == 200
    phone_data = phone_res.json()
    assert phone_data["selected_category"] == "手机"
    assert len(phone_data["items"]) == 5
    assert phone_data["eligible_count"] == 1
    assert phone_data["accumulating_count"] == 4
    assert all(item["category"] == "手机" for item in phone_data["items"])
    # 过滤不改变全局分位计算出来的 hot_score
    assert phone_data["items"][0]["hot_score"] == ranked["items"][0]["hot_score"]


def test_delete_keyword_cancels_pending_hot_plan_slot(hot_context):
    import random
    from src.services.arbitrage_hot_planner import (
        HotPlannerSettings,
        generate_daily_hot_plan,
        resolve_operational_plan_date,
        save_hot_settings,
    )

    client = hot_context["client"]
    db_path = hot_context["db_path"]

    save_hot_settings(
        HotPlannerSettings(rest_days_per_week=0, sampling_account="account_1"),
        db_path=db_path,
    )
    imp = client.post("/api/arbitrage/hot/import", json={"categories": ["手机"]})
    assert imp.status_code == 200

    op_date = resolve_operational_plan_date()
    plan = generate_daily_hot_plan(op_date, db_path=db_path, rng=random.Random(3))
    assert len(plan["items"]) == 5
    target_kw = plan["items"][0]["keyword"]

    del_res = client.delete("/api/arbitrage/keyword", params={"keyword": target_kw})
    assert del_res.status_code == 200

    plan_after = client.get("/api/arbitrage/hot/plan", params={"plan_date": op_date}).json()
    by_kw = {i["keyword"]: i for i in plan_after["items"]}
    assert by_kw[target_kw]["status"] == "skipped"
    assert "移除" in (by_kw[target_kw]["note"] or "")


def test_expand_keywords_endpoint_and_seed_with_disable_cron(hot_context, monkeypatch):
    client = hot_context["client"]

    # 先以 disable_cron=True 导入一个词，验证自动复用 hot_settings.sampling_account 且无固定 Cron
    seed_res = client.post(
        "/api/arbitrage/seed",
        json={"keywords": ["佳明 255"], "disable_cron": True},
    )
    assert seed_res.status_code == 200
    created_task = seed_res.json()["created"][0]
    assert created_task["cron"] is None
    assert created_task["account_state_file"].endswith("account_1.json")

    async def fake_expand(direction, **kwargs):
        existing = set(kwargs.get("existing_keywords") or [])
        return [
            ExpandedKeywordItem(
                keyword="佳明 255",
                category="运动手表",
                reason="跑者吃灰多",
                estimated_price_range="¥1300~1600",
                already_exists="佳明 255" in existing,
            ),
            ExpandedKeywordItem(
                keyword="文石 leaf3",
                category="电纸书",
                reason="标准品易验货",
                estimated_price_range="¥950~1200",
                already_exists="文石 leaf3" in existing,
            ),
        ]

    monkeypatch.setattr(arbitrage, "expand_arbitrage_keywords", fake_expand)

    resp = client.post(
        "/api/arbitrage/expand-keywords",
        json={"direction": "容易吃灰的数码标品", "min_price": 500, "max_price": 2000, "count": 6},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 2
    assert body["items"][0]["already_exists"] is True
    assert body["items"][1]["already_exists"] is False
