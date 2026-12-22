"""
电子数码热销内置词库与账号解析（HOT-3）。
默认起步 20 词（4 个子品类 × 5 词），导入时固定绑定 account_1，由每日随机计划器调度。
"""
from __future__ import annotations

import os
from typing import Any, Iterable, Optional

from src.services.price_history_service import normalize_keyword_slug

DEFAULT_HOT_SAMPLING_ACCOUNT = "account_1"
DEFAULT_SNIPE_ACCOUNT = "account_2"

DIGITAL_HOT_CATALOG: dict[str, tuple[str, ...]] = {
    "手机": (
        "iphone se3 128g",
        "iphone 12 128g",
        "iphone 13 128g",
        "iphone 14 128g",
        "iphone 15 128g",
    ),
    "相机 / 镜头": (
        "索尼 a7m3",
        "佳能 r6",
        "富士 xt30",
        "索尼 zv-e10",
        "大疆 pocket 3",
    ),
    "游戏机": (
        "switch oled",
        "switch lite",
        "ps5 光驱版",
        "ps5 数字版",
        "steam deck 512g",
    ),
    "耳机 / 平板": (
        "airpods pro 2",
        "airpods 3",
        "索尼 wh-1000xm5",
        "ipad air 5 64g",
        "ipad 9 64g",
    ),
}


def list_catalog_categories() -> list[dict[str, Any]]:
    """返回内置电子数码词库的子品类结构列表。"""
    return [
        {
            "category": category,
            "keywords": list(keywords),
            "count": len(keywords),
        }
        for category, keywords in DIGITAL_HOT_CATALOG.items()
    ]


def get_catalog_keywords(
    categories: Optional[Iterable[str]] = None,
) -> list[tuple[str, str]]:
    """按可选子品类过滤返回 [(category, keyword), ...]；传入未知子品类时抛 ValueError。"""
    if categories is None:
        selected = list(DIGITAL_HOT_CATALOG.keys())
    else:
        raw_list = [str(c or "").strip() for c in categories if str(c or "").strip()]
        if not raw_list:
            selected = list(DIGITAL_HOT_CATALOG.keys())
        else:
            unknown = [c for c in raw_list if c not in DIGITAL_HOT_CATALOG]
            if unknown:
                valid = "、".join(DIGITAL_HOT_CATALOG.keys())
                raise ValueError(
                    f"未知子品类：{', '.join(unknown)}（可选：{valid}）"
                )
            selected = []
            seen: set[str] = set()
            for c in raw_list:
                if c not in seen:
                    seen.add(c)
                    selected.append(c)

    result: list[tuple[str, str]] = []
    for category in selected:
        for kw in DIGITAL_HOT_CATALOG[category]:
            result.append((category, kw))
    return result


def build_catalog_category_map() -> dict[str, str]:
    """返回 keyword -> category 映射。"""
    mapping: dict[str, str] = {}
    for category, keywords in DIGITAL_HOT_CATALOG.items():
        for kw in keywords:
            mapping[kw] = category
    return mapping


def build_catalog_slug_category_map() -> dict[str, str]:
    """返回 normalize_keyword_slug(keyword) -> category 映射。"""
    return {
        normalize_keyword_slug(kw): category
        for kw, category in build_catalog_category_map().items()
    }


def get_keyword_category(keyword: str) -> Optional[str]:
    """根据关键词查所属电子数码子品类（不区分大小写与空格）。"""
    return build_catalog_slug_category_map().get(normalize_keyword_slug(keyword))


def resolve_account_state_file(
    account_ref: Optional[str],
    *,
    state_dir: str,
    require_exists: bool = True,
) -> str:
    """将账号名（如 account_1）或 state_dir 内路径解析为登录态文件路径，禁止路径穿越并校验存在。"""
    from pathlib import Path

    cleaned = str(account_ref or "").strip()
    if not cleaned:
        raise ValueError("必须指定热销采样绑定的闲鱼账号（例如 account_1）。")

    raw_path = Path(cleaned)
    if ".." in raw_path.parts:
        raise ValueError(
            f"账号路径无效（{cleaned}），仅允许选择账号目录（{state_dir}）内的 .json 登录态文件。"
        )

    base_dir = Path(state_dir).resolve()
    if os.path.sep in cleaned or "/" in cleaned:
        candidate_path = raw_path.resolve()
    elif cleaned.endswith(".json"):
        candidate_path = (base_dir / cleaned).resolve()
    else:
        candidate_path = (base_dir / f"{cleaned}.json").resolve()

    if base_dir not in candidate_path.parents or candidate_path.suffix.lower() != ".json":
        raise ValueError(
            f"账号路径无效（{cleaned}），仅允许选择账号目录（{state_dir}）内的 .json 登录态文件。"
        )

    candidate = os.path.join(state_dir, candidate_path.name)
    if require_exists and not candidate_path.exists():
        raise ValueError(
            f"账号 '{cleaned}' 对应的登录态文件不存在（{candidate}），"
            "请先在「账号管理」中导入该账号后再操作。"
        )
    return candidate
