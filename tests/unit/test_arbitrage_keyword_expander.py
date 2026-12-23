"""
次红海内置词库分层与 AI 选品拓词单元测试（100% 离线，无真实 LLM / 网络请求）。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from src.services.arbitrage_hot_catalog import (
    get_catalog_keywords,
    get_keyword_category,
    list_catalog_categories,
)
from src.services.arbitrage_keyword_expander import (
    expand_arbitrage_keywords,
    parse_expanded_keywords_response,
)


def test_hot_catalog_tiers_and_default_core_compatibility():
    categories = list_catalog_categories()
    assert len(categories) == 8
    core_cats = [c for c in categories if c["tier"] == "core"]
    niche_cats = [c for c in categories if c["tier"] == "niche"]
    assert len(core_cats) == 4
    assert len(niche_cats) == 4

    # 默认无参仅返回 core 20 词（兼容既有每日 20 预算）
    default_pairs = get_catalog_keywords()
    assert len(default_pairs) == 20

    # include_niche=True 返回 core + niche 全部 40 词
    all_pairs = get_catalog_keywords(include_niche=True)
    assert len(all_pairs) == 40

    # 支持显式指定次红海子品类
    watch_pairs = get_catalog_keywords(["运动手表 / 穿戴"])
    assert len(watch_pairs) == 5
    assert get_keyword_category("佳明 255") == "运动手表 / 穿戴"


def test_parse_expanded_keywords_strips_think_and_fences_and_dedups():
    raw = """<think>先筛选容易吃灰、易验货的标准品...</think>
```json
[
  {"keyword": "佳明 255", "category": "运动手表", "reason": "跑者换代抛售多", "estimated_price_range": "¥1300~1600"},
  {"keyword": "  佳明   255 ", "category": "运动手表", "reason": "重复词应去重", "estimated_price_range": "¥1300~1600"},
  {"keyword": "文石 leaf3", "category": "电纸书", "reason": "吃灰率高易验货", "estimated_price_range": "¥950~1200"},
  {"keyword": "a", "category": "非法过短", "reason": "过滤", "estimated_price_range": ""}
]
```"""
    items = parse_expanded_keywords_response(
        raw,
        existing_slugs=["佳明 255"],
        max_count=10,
    )
    assert len(items) == 2
    assert items[0].keyword == "佳明 255"
    assert items[0].already_exists is True
    assert items[1].keyword == "文石 leaf3"
    assert items[1].already_exists is False


def test_parse_expanded_keywords_rejects_truncated_think_and_invalid_json():
    with pytest.raises(ValueError, match="截断"):
        parse_expanded_keywords_response("<think>思考未结束")

    with pytest.raises(ValueError, match="JSON"):
        parse_expanded_keywords_response("这不是 JSON 文本")

    with pytest.raises(ValueError, match="未生成有效"):
        parse_expanded_keywords_response("[]")


def test_expand_arbitrage_keywords_with_injected_llm_caller_and_validation():
    captured_prompts: list[str] = []

    async def fake_llm(prompt: str) -> str:
        captured_prompts.append(prompt)
        return json.dumps(
            {
                "items": [
                    {
                        "keyword": "kindle oasis 3 32g",
                        "category": "电纸书",
                        "reason": "停产经典款，个人吃灰出货多",
                        "estimated_price_range": "¥1200~1550",
                    },
                    {
                        "keyword": "大疆 mic 2",
                        "category": "摄影配件",
                        "reason": "自媒体配件标品，好验货",
                        "estimated_price_range": "¥1100~1400",
                    },
                ]
            },
            ensure_ascii=False,
        )

    items = asyncio.run(
        expand_arbitrage_keywords(
            "容易吃灰的数码标品",
            min_price=500,
            max_price=2000,
            exclude_hints="避开二手手机",
            count=6,
            existing_keywords=["大疆 mic 2"],
            llm_caller=fake_llm,
        )
    )
    assert len(items) == 2
    assert items[0].already_exists is False
    assert items[1].already_exists is True
    assert "避开二手手机" in captured_prompts[0]
    assert "¥500 ~ ¥2000" in captured_prompts[0]

    with pytest.raises(ValueError, match="探索方向"):
        asyncio.run(expand_arbitrage_keywords("", llm_caller=fake_llm))
    with pytest.raises(ValueError, match="价位带"):
        asyncio.run(
            expand_arbitrage_keywords("数码", min_price=2000, max_price=1000, llm_caller=fake_llm)
        )
    with pytest.raises(ValueError, match="生成数量"):
        asyncio.run(expand_arbitrage_keywords("数码", count=1, llm_caller=fake_llm))
