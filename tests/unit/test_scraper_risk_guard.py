"""
爬虫风控即时熔断与 AI 单轮新商品硬上限单元测试（纯离线）。
"""
from __future__ import annotations

import pytest

from src.scraper_risk_guard import (
    DEFAULT_AI_MAX_NEW_ITEMS_PER_RUN,
    compute_effective_item_limit,
    is_risk_control_reason,
    resolve_ai_max_new_items_per_run,
    should_pause_immediately,
)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("FAIL_SYS_USER_VALIDATE", True),
        ("检测到 baxia-dialog 弹窗", True),
        ("J_MIDDLEWARE_FRAME_WIDGET blocked", True),
        ("cookie x5sec risk triggered", True),
        ("Page.goto: Timeout 30000ms exceeded", False),
        ("", False),
    ],
)
def test_is_risk_control_reason(reason: str, expected: bool):
    assert is_risk_control_reason(reason) is expected


def test_should_pause_immediately_for_risk_and_missing_config():
    assert should_pause_immediately("普通错误", is_risk_control=True) is True
    assert should_pause_immediately("FAIL_SYS_USER_VALIDATE") is True
    assert should_pause_immediately("未找到可用的登录状态文件，无法继续执行任务。") is True
    assert should_pause_immediately("未找到可用的代理地址，无法继续执行任务。") is True
    assert should_pause_immediately("TimeoutError: network slow") is False


def test_resolve_ai_max_new_items_per_run_defaults_and_overrides():
    ai_task = {"task_name": "[蹲货狙击] iphone se3 128g", "decision_mode": "ai"}
    assert resolve_ai_max_new_items_per_run(ai_task, env_value="") == DEFAULT_AI_MAX_NEW_ITEMS_PER_RUN
    assert resolve_ai_max_new_items_per_run(ai_task, env_value="8") == 8
    assert resolve_ai_max_new_items_per_run(ai_task, env_value="0") == 0
    assert resolve_ai_max_new_items_per_run(ai_task, env_value="invalid") == DEFAULT_AI_MAX_NEW_ITEMS_PER_RUN

    # 任务级配置优先于环境变量
    task_override = {**ai_task, "max_new_items_per_run": 6}
    assert resolve_ai_max_new_items_per_run(task_override, env_value="20") == 6

    # keyword 模式与 [行情采样] 任务不受 AI 单轮上限截断
    kw_task = {"task_name": "关键词监控", "decision_mode": "keyword"}
    assert resolve_ai_max_new_items_per_run(kw_task, env_value="8") == 0

    sampling_task = {"task_name": "[行情采样] iphone se3 128g", "decision_mode": "ai"}
    assert resolve_ai_max_new_items_per_run(sampling_task, env_value="8") == 0


def test_compute_effective_item_limit_respects_debug_limit():
    ai_task = {"task_name": "普通AI任务", "decision_mode": "ai"}
    assert compute_effective_item_limit(ai_task, debug_limit=0, env_value="12") == 12
    assert compute_effective_item_limit(ai_task, debug_limit=5, env_value="12") == 5
    assert compute_effective_item_limit(ai_task, debug_limit=20, env_value="12") == 12
    assert compute_effective_item_limit(ai_task, debug_limit=5, env_value="0") == 5

    kw_task = {"task_name": "关键词任务", "decision_mode": "keyword"}
    assert compute_effective_item_limit(kw_task, debug_limit=0, env_value="12") == 0
    assert compute_effective_item_limit(kw_task, debug_limit=3, env_value="12") == 3
