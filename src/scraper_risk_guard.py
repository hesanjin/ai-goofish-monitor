"""
爬虫防风控策略辅助函数（纯函数，便于 100% 离线单元测试）：
- 风控错误识别与即时熔断判定（撞 1 次即暂停 24h）
- AI 模式单轮深度分析新商品硬上限解析（防首轮空去重库 + 多页把账号撞出 x5sec）
"""
from __future__ import annotations

import os
from typing import Any, Optional

DEFAULT_AI_MAX_NEW_ITEMS_PER_RUN = 12
MARKET_SAMPLING_TAG = "[行情采样]"

RISK_CONTROL_FAILURE_MARKERS: tuple[str, ...] = (
    "FAIL_SYS_USER_VALIDATE",
    "baxia-dialog",
    "J_MIDDLEWARE_FRAME_WIDGET",
    "x5sec",
)

IMMEDIATE_PAUSE_CONFIG_MARKERS: tuple[str, ...] = (
    "未找到可用的代理地址",
    "未找到可用的登录状态文件",
)


def is_risk_control_reason(reason: str) -> bool:
    """判断失败原因文本是否命中闲鱼风控/滑块验证标记。"""
    text = str(reason or "")
    if not text:
        return False
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in RISK_CONTROL_FAILURE_MARKERS)


def should_pause_immediately(
    reason: str,
    *,
    is_risk_control: bool = False,
) -> bool:
    """判断是否应跳过连续 3 次累计、首次失败即进入熔断暂停。"""
    if is_risk_control or is_risk_control_reason(reason):
        return True
    text = str(reason or "")
    return any(marker in text for marker in IMMEDIATE_PAUSE_CONFIG_MARKERS)


def _is_sampling_task(task_config: Optional[dict[str, Any]]) -> bool:
    if not isinstance(task_config, dict):
        return False
    task_name = str(task_config.get("task_name") or "").strip()
    description = str(task_config.get("description") or "")
    return task_name.startswith(MARKET_SAMPLING_TAG) or MARKET_SAMPLING_TAG in description


def resolve_ai_max_new_items_per_run(
    task_config: Optional[dict[str, Any]],
    *,
    env_value: Optional[str] = None,
) -> int:
    """解析单轮 AI 深度分析的新商品安全上限（0 表示不限制）。

    - 仅作用于 AI 模式且非 [行情采样] 的任务；
    - keyword 模式或 [行情采样] 任务返回 0，不影响列表快照完整性；
    - 优先级：task_config['max_new_items_per_run'] > 环境变量 AI_MAX_NEW_ITEMS_PER_RUN > 默认值 12。
    """
    if not isinstance(task_config, dict):
        return 0
    if _is_sampling_task(task_config):
        return 0

    decision_mode = str(task_config.get("decision_mode") or "ai").strip().lower()
    if decision_mode not in {"ai", ""}:
        return 0

    raw = task_config.get("max_new_items_per_run")
    if raw is None or str(raw).strip() == "":
        raw = env_value if env_value is not None else os.getenv("AI_MAX_NEW_ITEMS_PER_RUN")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_AI_MAX_NEW_ITEMS_PER_RUN

    try:
        parsed = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_AI_MAX_NEW_ITEMS_PER_RUN

    return max(0, parsed)


def compute_effective_item_limit(
    task_config: Optional[dict[str, Any]],
    *,
    debug_limit: int = 0,
    env_value: Optional[str] = None,
) -> int:
    """合并 debug_limit 与 AI 单轮安全上限，返回生效的最小正上限（0 表示不限）。"""
    ai_limit = resolve_ai_max_new_items_per_run(task_config, env_value=env_value)
    candidates = [v for v in (int(debug_limit or 0), ai_limit) if v > 0]
    return min(candidates) if candidates else 0
