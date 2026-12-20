"""
行情采样模式识别与拟人列表阅读单元测试（纯离线，不发起任何网络请求）。
"""
import asyncio
import pytest

from src.scraper import (
    MARKET_SAMPLING_TAG,
    _is_market_sampling_task,
    _simulate_human_page_reading,
)


class _FakePage:
    def __init__(self, *, fail_evaluate: bool = False):
        self.fail_evaluate = fail_evaluate
        self.scroll_deltas: list[int] = []

    async def evaluate(self, script: str, delta: int):
        if self.fail_evaluate:
            raise RuntimeError("page evaluate failed")
        self.scroll_deltas.append(delta)


@pytest.mark.parametrize(
    ("task_config", "expected"),
    [
        ({"task_name": f"{MARKET_SAMPLING_TAG} iPhone SE3", "description": ""}, True),
        ({"task_name": "普通任务", "description": f"用于 {MARKET_SAMPLING_TAG} 基线收集"}, True),
        ({"task_name": "  [行情采样] Switch OLED  "}, True),
        ({"task_name": "[蹲货狙击] iPhone SE3", "description": "高性价比个人机"}, False),
        ({"task_name": "MacBook Air M1", "description": ""}, False),
        ({}, False),
        (None, False),
    ],
)
def test_is_market_sampling_task(task_config, expected):
    assert _is_market_sampling_task(task_config) is expected


def test_simulate_human_page_reading_with_next_page():
    page = _FakePage()
    sleeps: list[tuple[float, float]] = []
    rand_values = iter([3, 420, 580, 610])

    async def fake_sleep(min_s: float, max_s: float):
        sleeps.append((min_s, max_s))

    asyncio.run(
        _simulate_human_page_reading(
            page,
            has_next_page=True,
            sleep_fn=fake_sleep,
            randint_fn=lambda a, b: next(rand_values),
        )
    )

    assert page.scroll_deltas == [420, 580, 610]
    assert sleeps == [(1.8, 3.5), (1.8, 3.5), (1.8, 3.5), (5.0, 9.0)]


def test_simulate_human_page_reading_last_page_and_evaluate_resilience():
    page = _FakePage(fail_evaluate=True)
    sleeps: list[tuple[float, float]] = []
    rand_values = iter([2, 400, 500])

    async def fake_sleep(min_s: float, max_s: float):
        sleeps.append((min_s, max_s))

    asyncio.run(
        _simulate_human_page_reading(
            page,
            has_next_page=False,
            sleep_fn=fake_sleep,
            randint_fn=lambda a, b: next(rand_values),
        )
    )

    # evaluate 失败不会抛出异常，且仍按拟人节奏等待，末页不额外加翻页长停顿
    assert page.scroll_deltas == []
    assert sleeps == [(1.8, 3.5), (1.8, 3.5)]
