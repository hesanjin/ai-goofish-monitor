"""
电子数码热销/增长榜 API 集成测试（HOT-3 / HOT-4 / HOT-5，全程 0 闲鱼网络请求）。
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import dependencies as deps
from src.api.routes import arbitrage
from src.failure_guard import FailureGuard
from src.infrastructure.persistence.sqlite_task_repository import SqliteTaskRepository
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

    # 3. 首次全量导入（20 词，默认绑定 account_1，无固定 cron）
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
