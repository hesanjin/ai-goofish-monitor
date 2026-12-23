"""
电子数码热销内置词库与账号解析（HOT-3 + 次红海高散户扩展）。
- 核心红海词库（core）：4 个子品类 × 5 词 = 20 词（默认导入范围，兼容每日 20 预算）
- 次红海高散户词库（niche）：4 个子品类 × 5 词 = 20 词（吃灰数码 / 运动穿戴 / 桌面外设 / 副厂镜头）
导入时固定绑定采样账号（默认 account_1），无固定 Cron，由每日随机计划器调度。
"""
from __future__ import annotations

import os
from typing import Any, Iterable, Optional

from src.services.price_history_service import normalize_keyword_slug

DEFAULT_HOT_SAMPLING_ACCOUNT = "account_1"
DEFAULT_SNIPE_ACCOUNT = "account_2"

CORE_DIGITAL_CATALOG: dict[str, tuple[str, ...]] = {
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

NICHE_DIGITAL_CATALOG: dict[str, tuple[str, ...]] = {
    "吃灰数码 / 电纸书": (
        "kindle oasis 3 32g",
        "文石 leaf3",
        "掌阅 ocean3 plus",
        "大疆 action 4",
        "insta360 x3",
    ),
    "运动手表 / 穿戴": (
        "佳明 255",
        "佳明 265",
        "高驰 pace 3",
        "apple watch s9 45mm",
        "apple watch ultra 2",
    ),
    "苹果 / 桌面外设": (
        "apple pencil 2",
        "ipad 妙控键盘 11寸",
        "hhkb hybrid",
        "罗技 mx master 3s",
        "keychron q1",
    ),
    "副厂镜头 / 摄影配件": (
        "适马 30 1.4 索尼",
        "唯卓仕 85 1.8 索尼",
        "腾龙 28-75 g2",
        "神牛 v1 索尼",
        "大疆 mic 2",
    ),
}

DIGITAL_HOT_CATALOG: dict[str, tuple[str, ...]] = {
    **CORE_DIGITAL_CATALOG,
    **NICHE_DIGITAL_CATALOG,
}


def list_catalog_categories() -> list[dict[str, Any]]:
    """返回内置电子数码词库的子品类结构列表（含 core / niche 分层标识）。"""
    result: list[dict[str, Any]] = []
    for category, keywords in CORE_DIGITAL_CATALOG.items():
        result.append(
            {
                "category": category,
                "tier": "core",
                "keywords": list(keywords),
                "count": len(keywords),
            }
        )
    for category, keywords in NICHE_DIGITAL_CATALOG.items():
        result.append(
            {
                "category": category,
                "tier": "niche",
                "keywords": list(keywords),
                "count": len(keywords),
            }
        )
    return result


def get_catalog_keywords(
    categories: Optional[Iterable[str]] = None,
    *,
    include_niche: bool = False,
) -> list[tuple[str, str]]:
    """按可选子品类过滤返回 [(category, keyword), ...]；传入未知子品类时抛 ValueError。

    - 未显式指定 categories 时，默认返回 core 核心词库（20 词）；
    - 传入 include_niche=True 时返回 core + niche 全部词库（40 词）；
    - 显式指定 categories 时支持任意 core / niche 子品类组合。
    """
    default_selected = (
        list(DIGITAL_HOT_CATALOG.keys())
        if include_niche
        else list(CORE_DIGITAL_CATALOG.keys())
    )
    if categories is None:
        selected = default_selected
    else:
        raw_list = [str(c or "").strip() for c in categories if str(c or "").strip()]
        if not raw_list:
            selected = default_selected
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
