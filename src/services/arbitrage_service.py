"""
实物二手标准品套利分析服务：
- 严格隔离 [行情采样] 快照，防止限价蹲货快照污染市场基线
- 实物噪音清洗（配件词豁免 / 异常故障词与否定豁免 / 商家与多规格引流识别 / 自定义黑名单 / 双侧离群截断）
- 分位数定价（P25/P40/P50/P75）、规格混杂度熔断、散户占比与上新活跃度
- 个人急出连续降价抄底单检测
"""
from __future__ import annotations

import json
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from src.core.cron_utils import validate_cron_expression
from src.domain.models.task import TaskCreate
from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.infrastructure.persistence.sqlite_connection import sqlite_connection
from src.infrastructure.persistence.storage_names import (
    build_result_filename,
    normalize_keyword_slug,
)
from src.services.price_history_service import parse_price_value
from src.services.result_blacklist_service import (
    match_blacklist_keywords,
    normalize_blacklist_keywords,
)

MARKET_SAMPLING_PREFIX = "[行情采样]"
SNIPE_TASK_PREFIX = "[蹲货狙击]"
SAMPLING_SILENT_RULE = "__ARBITRAGE_SAMPLE_SILENT__"
DEALER_REJECTION_PREFIX = "疑似商家:"

DEFAULT_SAMPLING_MAX_PAGES = 2
DEFAULT_SNIPE_MAX_PAGES = 1
DEFAULT_SAMPLING_STAGGER_MINUTES = 12
DEFAULT_SNIPE_STAGGER_MINUTES = 7
DEFAULT_SNIPE_INTERVAL_MINUTES = 20
MIN_SAFE_SNIPE_INTERVAL_MINUTES = 15
MAX_SAFE_SNIPE_INTERVAL_MINUTES = 60
DEFAULT_SNIPE_ACTIVE_HOURS = "8-23"
DEFAULT_SAMPLING_COOLDOWN_MINUTES = 30
DEFAULT_VALID_ITEMS_LIMIT = 20

DEFAULT_HARD_ACCESSORY_TERMS: tuple[str, ...] = (
    "空盒",
    "纯盒",
    "单盒",
    "仅包装盒",
    "纯包装盒",
    "卡托",
    "屏幕总成",
    "拆机主板",
    "裸主板",
    "单主板",
    "后盖总成",
    "贴纸",
)

# 仅当标题不像整机售卖且非“送/带/贴”附赠语境时，才判定为纯配件贴
SOFT_ACCESSORY_TERMS: tuple[str, ...] = (
    "手机壳",
    "防摔壳",
    "保护壳",
    "硅胶壳",
    "钢化膜",
    "水凝膜",
    "保护套",
    "收纳包",
    "充电线",
    "数据线",
    "充电头",
    "支架",
    "肩带",
)

_DEVICE_OWNERSHIP_HINTS = (
    "国行",
    "美版",
    "日版",
    "港版",
    "自用",
    "箱说全",
    "电池",
    "成色",
    "单机身",
    "整机",
    "全套",
    "机身",
    "主机",
)

_NEGATION_PHRASES: tuple[str, ...] = (
    "无任何",
    "没有任何",
    "不需要",
    "不用",
    "无需",
    "不需",
    "不要",
    "不是",
    "并非",
    "绝非",
    "没有",
    "告别",
    "拒绝",
    "杜绝",
    "无",
    "没",
    "非",
    "不",
    "零",
    "免",
)
_NEGATION_PREFIX = "".join(f"(?<!{re.escape(p)})" for p in _NEGATION_PHRASES)
_GIFT_PREFIX = r"(?<![送附赠带含配贴装有加])"

# 需防否定词误杀（如“无进水”“没有隐藏ID”“不需要卡贴”“非监管机”）的残次/风险词
DEFAULT_NEGATABLE_DEFECT_TERMS: tuple[str, ...] = (
    "进水",
    "漏液",
    "花屏",
    "烧屏",
    "拆机",
    "扩容",
    "有锁",
    "卡贴",
    "配置锁",
    "隐藏id",
    "监管机",
    "妖机",
    "暗病",
    "不开机",
)

# 明确非整机售卖 / 异常交易词（排除“完美主义者勿拍”这类常见个人免责文案）
DEFAULT_NON_SALE_TERMS: tuple[str, ...] = (
    "出租",
    "日租",
    "周租",
    "免押",
    "押金",
    "定金",
    "专拍",
    "补差价",
    "求购",
    "高价收",
    "高价回收",
    "专业回收",
    "上门回收",
    "尸体",
    "坏的",
    "仅展示",
    "置换",
    "无面容",
    "无指纹",
    "报废",
    "零件机",
)

# 高置信度职业商家/贩子昵称特征词
DEALER_SELLER_NAME_KEYWORDS: tuple[str, ...] = (
    "数码",
    "科技",
    "手机社",
    "手机店",
    "通讯",
    "电讯",
    "工作室",
    "严选",
    "优选",
    "专卖",
    "商行",
    "贸易",
    "批发",
    "回收",
    "二手店",
    "电玩",
    "旗舰店",
    "直营",
    "官方店",
    "数码馆",
    "手机馆",
    "好物社",
    "优品",
)

# 高置信度职业商家/批量出货标题话术特征词（排除“同城自提”“实体店”等个人常用表达）
DEALER_TITLE_KEYWORDS: tuple[str, ...] = (
    "批量出",
    "批量",
    "大量现货",
    "现货秒发",
    "私聊客服",
    "联系客服",
    "下单送",
    "店铺质保",
    "批发价",
    "支持分期",
    "实体门店",
)

_MULTI_UNIT_DEALER_RE = re.compile(
    r"(?:一共|共有|还有|现货|库存|多台)\s*(?:有\s*)?[2-9]\d*\s*台"
)

# 仅匹配常见存储容量（ROM: 32G~512G / 1T~2T），避免误把 5G 网络或 8G/16G 内存当成存储规格
_STORAGE_CAPACITY_RE = re.compile(
    r"(?<![a-z0-9])(32|64|128|256|512)\s*gb?(?![a-z0-9])"
    r"|(?<![a-z0-9])(1|2)\s*tb?(?![a-z0-9])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ArbitrageConfig:
    window_days: int = 3
    min_samples: int = 15
    target_margin: float = 0.18
    friction_fee: float = 30.0
    platform_fee_rate: float = 0.006
    min_anchor_price: float = 300.0
    min_net_profit: float = 80.0
    min_retail_ratio: float = 0.60
    max_dispersion_ratio: float = 0.45
    min_drop_pct: float = 0.08
    bait_floor_ratio: float = 0.28


@dataclass(frozen=True)
class ValidMarketItem:
    item_id: str
    title: str
    price: float
    seller: str
    publish_time: str = ""
    region: str = ""
    link: str = ""


@dataclass(frozen=True)
class RejectedItem:
    item_id: str
    title: str
    price: float
    seller: str
    reason: str
    link: str = ""


@dataclass(frozen=True)
class UrgentPriceDrop:
    item_id: str
    title: str
    seller: str
    initial_price: float
    peak_price: float
    current_price: float
    drop_amount: float
    drop_pct: float
    drop_steps: int
    observation_count: int
    first_seen_at: str
    last_seen_at: str
    link: str = ""


@dataclass(frozen=True)
class KeywordArbitrageReport:
    keyword: str
    snapshot_source: str
    run_count: int
    latest_snapshot_at: Optional[str]
    raw_item_count: int
    valid_item_count: int
    rejected_count: int
    p10: Optional[float]
    p25: Optional[float]
    p40: Optional[float]
    p50: Optional[float]
    p75: Optional[float]
    dispersion_ratio: Optional[float]
    unique_sellers: int
    retail_seller_ratio: Optional[float]
    dealer_seller_count: int
    fresh_24h_ratio: Optional[float]
    fresh_72h_ratio: Optional[float]
    recommended_min_price: Optional[int]
    recommended_max_price: Optional[int]
    estimated_net_profit: Optional[int]
    verdict: str
    verdict_reason: str
    valid_items: list[ValidMarketItem] = field(default_factory=list)
    rejected_items: list[RejectedItem] = field(default_factory=list)
    urgent_drops: list[UrgentPriceDrop] = field(default_factory=list)


def _percentile(sorted_values: list[float], q: float) -> Optional[float]:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return round(float(sorted_values[0]), 2)
    q_clamped = max(0.0, min(1.0, float(q)))
    pos = (len(sorted_values) - 1) * q_clamped
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(float(sorted_values[lo]), 2)
    weight = pos - lo
    value = sorted_values[lo] * (1.0 - weight) + sorted_values[hi] * weight
    return round(float(value), 2)


def _parse_datetime_safe(value: Optional[str]) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text or text in {"未知时间", "-", "N/A"}:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(text)
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    except ValueError:
        return None


def _is_sampling_task_name(task_name: Optional[str]) -> bool:
    return str(task_name or "").strip().startswith(MARKET_SAMPLING_PREFIX)


def _load_blacklist_keywords(keyword: str, db_path: Optional[str] = None) -> list[str]:
    bootstrap_sqlite_storage(db_path)
    filename = build_result_filename(keyword)
    with sqlite_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT blacklist_keywords_json
            FROM result_blacklist_rules
            WHERE result_filename = ?
            """,
            (filename,),
        ).fetchone()
    if row is None:
        return []
    try:
        payload = json.loads(row["blacklist_keywords_json"] or "[]")
    except json.JSONDecodeError:
        return []
    return normalize_blacklist_keywords(payload)


def load_sampling_snapshots(
    keyword: str,
    *,
    db_path: Optional[str] = None,
) -> tuple[list[dict[str, Any]], str]:
    """加载指定关键词的市场行情快照，严格优先仅取 [行情采样] 任务记录。"""
    bootstrap_sqlite_storage(db_path)
    slug = normalize_keyword_slug(keyword)
    with sqlite_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT *
            FROM price_snapshots
            WHERE keyword_slug = ?
            ORDER BY snapshot_time ASC, id ASC
            """,
            (slug,),
        ).fetchall()

        untruncated_task_names = {
            str(r["task_name"])
            for r in conn.execute(
                """
                SELECT task_name
                FROM tasks
                WHERE (max_price IS NULL OR TRIM(max_price) = '')
                """
            ).fetchall()
        }
        truncated_task_names = {
            str(r["task_name"])
            for r in conn.execute(
                """
                SELECT task_name
                FROM tasks
                WHERE max_price IS NOT NULL AND TRIM(max_price) != ''
                """
            ).fetchall()
        }

    all_snapshots = [
        {
            "snapshot_time": row["snapshot_time"],
            "snapshot_day": row["snapshot_day"],
            "run_id": row["run_id"],
            "task_name": row["task_name"],
            "keyword": row["keyword"],
            "item_id": str(row["item_id"]),
            "title": row["title"] or "",
            "price": parse_price_value(row["price"]),
            "price_display": row["price_display"] or "",
            "tags": json.loads(row["tags_json"] or "[]"),
            "region": row["region"] or "",
            "seller": (row["seller"] or "").strip(),
            "publish_time": row["publish_time"] or "",
            "link": row["link"] or "",
            "want_count": row["want_count"] if "want_count" in row.keys() else None,
        }
        for row in rows
        if parse_price_value(row["price"]) is not None
    ]

    if not all_snapshots:
        return [], "empty"

    sampling_rows = [s for s in all_snapshots if _is_sampling_task_name(s["task_name"])]
    if sampling_rows:
        return sampling_rows, "sampling"

    untruncated_rows = [
        s
        for s in all_snapshots
        if s["task_name"] in untruncated_task_names
        or (
            s["task_name"] not in truncated_task_names
            and not str(s["task_name"]).strip().startswith(SNIPE_TASK_PREFIX)
        )
    ]
    if untruncated_rows:
        return untruncated_rows, "fallback_untruncated"

    return [], "only_truncated_snipe"


def list_sampled_keywords(*, db_path: Optional[str] = None) -> list[str]:
    """列出 SQLite 中已有行情快照的全部关键词（优先包含采样快照的词）。"""
    bootstrap_sqlite_storage(db_path)
    with sqlite_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT keyword_slug, keyword, MAX(snapshot_time) AS latest_time
            FROM price_snapshots
            GROUP BY keyword_slug
            ORDER BY latest_time DESC, keyword_slug ASC
            """
        ).fetchall()
    return [str(row["keyword"]) for row in rows if row["keyword"]]


def get_latest_sampling_time(
    keyword: str,
    *,
    db_path: Optional[str] = None,
) -> Optional[datetime]:
    """获取某关键词最近一次 [行情采样] 快照时间（用于防高频冷却锁）。"""
    snapshots, source = load_sampling_snapshots(keyword, db_path=db_path)
    if source != "sampling" or not snapshots:
        return None
    latest_text = max(str(s.get("snapshot_time") or "") for s in snapshots)
    return _parse_datetime_safe(latest_text)


def get_sampling_cooldown_remaining_minutes(
    keyword: str,
    *,
    cooldown_minutes: int = DEFAULT_SAMPLING_COOLDOWN_MINUTES,
    db_path: Optional[str] = None,
    now: Optional[datetime] = None,
) -> int:
    """计算同词采样冷却剩余分钟数（0 表示当前可立即采样）。"""
    if cooldown_minutes <= 0:
        return 0
    last_time = get_latest_sampling_time(keyword, db_path=db_path)
    if last_time is None:
        return 0
    current = now or datetime.now()
    elapsed = current - last_time
    cooldown_delta = timedelta(minutes=cooldown_minutes)
    if elapsed >= cooldown_delta:
        return 0
    remaining_seconds = (cooldown_delta - elapsed).total_seconds()
    return max(1, int(math.ceil(remaining_seconds / 60.0)))


def list_arbitrage_keywords(
    *,
    tasks: Optional[Iterable[Any]] = None,
    db_path: Optional[str] = None,
) -> list[str]:
    """合并 tasks 表中的 [行情采样] 词与 price_snapshots 中的已采样词（按 slug 去重）。"""
    merged: list[str] = []
    seen_slugs: set[str] = set()

    def _add(raw_keyword: Any) -> None:
        kw = str(raw_keyword or "").strip()
        if not kw:
            return
        slug = normalize_keyword_slug(kw)
        if slug in seen_slugs:
            return
        seen_slugs.add(slug)
        merged.append(kw)

    if tasks is not None:
        for task in tasks:
            task_name = getattr(task, "task_name", None)
            keyword = getattr(task, "keyword", None)
            if isinstance(task, dict):
                task_name = task.get("task_name")
                keyword = task.get("keyword")
            if _is_sampling_task_name(task_name):
                _add(keyword)
    else:
        bootstrap_sqlite_storage(db_path)
        with sqlite_connection(db_path) as conn:
            rows = conn.execute(
                """
                SELECT task_name, keyword
                FROM tasks
                ORDER BY id ASC
                """
            ).fetchall()
        for row in rows:
            if _is_sampling_task_name(row["task_name"]):
                _add(row["keyword"])

    for kw in list_sampled_keywords(db_path=db_path):
        _add(kw)

    return merged


def _has_unnegated_term(text: str, term: str) -> bool:
    """判断风险词在文本中是否至少出现一次未被否定词修饰的命中。"""
    for match in re.finditer(re.escape(term), text):
        prefix = text[max(0, match.start() - 8) : match.start()].rstrip(
            " \t\r\n:：,，、/|-"
        )
        if not prefix.endswith(_NEGATION_PHRASES):
            return True
    return False


def _extract_storage_capacities_gb(text: str) -> set[int]:
    """提取文本中出现的存储容量（统一折算为 GB，忽略 5G 网络及 8G/16G 内存）。"""
    capacities: set[int] = set()
    for match in _STORAGE_CAPACITY_RE.finditer(text or ""):
        gb_part, tb_part = match.group(1), match.group(2)
        if gb_part:
            capacities.add(int(gb_part))
        elif tb_part:
            capacities.add(int(tb_part) * 1024)
    return capacities


def _format_capacity_gb(gb: int) -> str:
    if gb >= 1024 and gb % 1024 == 0:
        return f"{gb // 1024}T"
    return f"{gb}G"


def _match_multi_spec_bait(title: str, keyword: str) -> Optional[str]:
    """当搜索词指定单一存储容量时，拦截多容量混卖引流或明显容量不符的帖子。"""
    keyword_caps = _extract_storage_capacities_gb(keyword)
    if len(keyword_caps) != 1:
        return None
    target_cap = next(iter(keyword_caps))
    title_caps = _extract_storage_capacities_gb(title)
    if not title_caps:
        return None
    if len(title_caps) >= 2:
        joined = "/".join(_format_capacity_gb(c) for c in sorted(title_caps))
        return f"多规格引流:{joined}"
    only_cap = next(iter(title_caps))
    if only_cap != target_cap:
        return (
            f"规格不符:{_format_capacity_gb(only_cap)}"
            f"(非{_format_capacity_gb(target_cap)})"
        )
    return None


def detect_dealer_signal(seller: str, title: str) -> Optional[str]:
    """基于卖家昵称与标题商业话术识别高置信度职业商家/贩子。"""
    lower_seller = (seller or "").strip().lower()
    if lower_seller:
        for kw in DEALER_SELLER_NAME_KEYWORDS:
            if kw in lower_seller:
                return f"{DEALER_REJECTION_PREFIX}昵称({kw})"

    lower_title = (title or "").lower()
    if lower_title:
        for kw in DEALER_TITLE_KEYWORDS:
            if kw in lower_title:
                return f"{DEALER_REJECTION_PREFIX}话术({kw})"
        multi_match = _MULTI_UNIT_DEALER_RE.search(lower_title)
        if multi_match:
            return f"{DEALER_REJECTION_PREFIX}多台({multi_match.group(0)})"

    return None


def _match_text_exclusion(
    title: str,
    *,
    keyword: str,
    extra_blacklist: list[str],
    seller: str = "",
) -> Optional[str]:
    lower_title = (title or "").lower()
    lower_keyword = (keyword or "").lower()

    for term in DEFAULT_NON_SALE_TERMS:
        if term in lower_keyword:
            continue
        if term in lower_title:
            return f"异常/非售词:{term}"

    # 单独处理“回收”：排除“回收勿扰 / 回收商勿扰”的个人自用声明
    if "回收" not in lower_keyword and re.search(r"回收(?!商?勿扰|贩子)", lower_title):
        return "异常/非售词:回收"

    for term in DEFAULT_NEGATABLE_DEFECT_TERMS:
        if term in lower_keyword:
            continue
        if _has_unnegated_term(lower_title, term):
            return f"故障/风险词:{term}"

    for term in DEFAULT_HARD_ACCESSORY_TERMS:
        if term in lower_keyword:
            continue
        if term in lower_title:
            return f"配件词:{term}"

    has_device_hint = any(hint in lower_title for hint in _DEVICE_OWNERSHIP_HINTS)
    if not has_device_hint:
        for term in SOFT_ACCESSORY_TERMS:
            if term in lower_keyword or any(
                ch in lower_keyword for ch in ("壳", "膜", "套", "包", "线") if ch in term
            ):
                continue
            if re.search(rf"{_GIFT_PREFIX}{re.escape(term)}", lower_title):
                return f"配件词:{term}"

    if extra_blacklist:
        matched = match_blacklist_keywords(
            {"商品信息": {"商品标题": title}},
            extra_blacklist,
        )
        if matched:
            return f"黑名单:{matched[0]}"

    dealer_reason = detect_dealer_signal(seller, title)
    if dealer_reason:
        return dealer_reason

    spec_reason = _match_multi_spec_bait(title, keyword)
    if spec_reason:
        return spec_reason

    return None


def _dedupe_latest_by_item(snapshots: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for record in snapshots:
        item_id = str(record.get("item_id") or "").strip()
        if not item_id:
            continue
        latest[item_id] = record
    return list(latest.values())


def _filter_recent_window(
    snapshots: list[dict[str, Any]],
    window_days: int,
) -> tuple[list[dict[str, Any]], Optional[datetime]]:
    if not snapshots:
        return [], None
    parsed_times = [
        dt for dt in (_parse_datetime_safe(s.get("snapshot_time")) for s in snapshots) if dt is not None
    ]
    if not parsed_times:
        return list(snapshots), None
    latest_dt = max(parsed_times)
    cutoff = latest_dt - timedelta(days=max(0, window_days))
    recent = []
    for s in snapshots:
        dt = _parse_datetime_safe(s.get("snapshot_time"))
        if dt is None or dt >= cutoff:
            recent.append(s)
    return recent, latest_dt


def clean_market_items(
    items: list[dict[str, Any]],
    *,
    keyword: str,
    config: ArbitrageConfig,
    extra_blacklist: Optional[list[str]] = None,
) -> tuple[list[dict[str, Any]], list[RejectedItem]]:
    """实物噪音清洗：文本/风险/配件 → 黑名单/商家/多规格引流 → 引流低价截断 → IQR 离群截断。"""
    blacklist = normalize_blacklist_keywords(extra_blacklist or [])
    stage1_valid: list[dict[str, Any]] = []
    rejected: list[RejectedItem] = []

    for item in items:
        price = parse_price_value(item.get("price"))
        title = str(item.get("title") or "")
        seller = str(item.get("seller") or "")
        item_id = str(item.get("item_id") or "")
        link = str(item.get("link") or "")

        if price is None or price <= 0:
            rejected.append(
                RejectedItem(item_id, title, float(price or 0.0), seller, "无效价格", link)
            )
            continue

        exclusion_reason = _match_text_exclusion(
            title,
            keyword=keyword,
            extra_blacklist=blacklist,
            seller=seller,
        )
        if exclusion_reason:
            rejected.append(
                RejectedItem(item_id, title, price, seller, exclusion_reason, link)
            )
            continue

        stage1_valid.append(item)

    if len(stage1_valid) < 4:
        return stage1_valid, rejected

    # 第三层：剔除 ¥1 / ¥9.9 / ¥99 等明显低于市场中位数的引流假低价
    raw_prices = sorted(float(i["price"]) for i in stage1_valid)
    raw_median = _percentile(raw_prices, 0.50) or 0.0
    bait_floor = raw_median * config.bait_floor_ratio

    stage2_valid: list[dict[str, Any]] = []
    for item in stage1_valid:
        price = float(item["price"])
        if raw_median > 0 and price < bait_floor:
            rejected.append(
                RejectedItem(
                    str(item["item_id"]),
                    str(item.get("title") or ""),
                    price,
                    str(item.get("seller") or ""),
                    f"引流低价离群(<¥{bait_floor:.0f})",
                    str(item.get("link") or ""),
                )
            )
            continue
        stage2_valid.append(item)

    if len(stage2_valid) < 6:
        return stage2_valid, rejected

    # 第四层：双侧 IQR 离群截断（过滤天价占位贴与极端低价残次品）
    prices = sorted(float(i["price"]) for i in stage2_valid)
    q1 = _percentile(prices, 0.25)
    q3 = _percentile(prices, 0.75)
    if q1 is None or q3 is None:
        return stage2_valid, rejected
    iqr = q3 - q1
    if iqr <= 0:
        return stage2_valid, rejected

    lower_fence = max(0.0, q1 - 1.5 * iqr)
    upper_fence = q3 + 1.5 * iqr

    final_valid: list[dict[str, Any]] = []
    for item in stage2_valid:
        price = float(item["price"])
        if price < lower_fence:
            rejected.append(
                RejectedItem(
                    str(item["item_id"]),
                    str(item.get("title") or ""),
                    price,
                    str(item.get("seller") or ""),
                    f"低价离群(<¥{lower_fence:.0f})",
                    str(item.get("link") or ""),
                )
            )
        elif price > upper_fence:
            rejected.append(
                RejectedItem(
                    str(item["item_id"]),
                    str(item.get("title") or ""),
                    price,
                    str(item.get("seller") or ""),
                    f"高价离群(>¥{upper_fence:.0f})",
                    str(item.get("link") or ""),
                )
            )
        else:
            final_valid.append(item)

    return final_valid, rejected


def detect_urgent_price_drops(
    snapshots: list[dict[str, Any]],
    *,
    keyword: str,
    anchor_price: Optional[float],
    dealer_sellers: set[str],
    config: ArbitrageConfig,
    extra_blacklist: Optional[list[str]] = None,
    active_item_ids: Optional[set[str]] = None,
) -> list[UrgentPriceDrop]:
    """扫描历史采样快照中主动降价的个人急出标的。"""
    blacklist = normalize_blacklist_keywords(extra_blacklist or [])
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in snapshots:
        item_id = str(row.get("item_id") or "").strip()
        if item_id:
            grouped[item_id].append(row)

    drops: list[UrgentPriceDrop] = []
    for item_id, history in grouped.items():
        if active_item_ids is not None and item_id not in active_item_ids:
            continue
        if len(history) < 2:
            continue
        latest = history[-1]
        seller = str(latest.get("seller") or "").strip()
        if seller and seller in dealer_sellers:
            continue
        title = str(latest.get("title") or "")
        if _match_text_exclusion(
            title,
            keyword=keyword,
            extra_blacklist=blacklist,
            seller=seller,
        ):
            continue

        prices = [float(r["price"]) for r in history if parse_price_value(r.get("price")) is not None]
        if len(prices) < 2:
            continue

        initial_price = prices[0]
        peak_price = max(prices)
        current_price = prices[-1]
        if peak_price <= 0 or current_price >= peak_price:
            continue

        drop_steps = sum(1 for prev, curr in zip(prices, prices[1:]) if curr < prev)
        if drop_steps < 1:
            continue

        drop_amount = round(peak_price - current_price, 2)
        drop_pct = round(drop_amount / peak_price, 4)
        if drop_pct < config.min_drop_pct:
            continue
        if anchor_price is not None and current_price > anchor_price:
            continue

        drops.append(
            UrgentPriceDrop(
                item_id=item_id,
                title=title,
                seller=seller or "匿名卖家",
                initial_price=initial_price,
                peak_price=peak_price,
                current_price=current_price,
                drop_amount=drop_amount,
                drop_pct=drop_pct,
                drop_steps=drop_steps,
                observation_count=len(prices),
                first_seen_at=str(history[0].get("snapshot_time") or ""),
                last_seen_at=str(latest.get("snapshot_time") or ""),
                link=str(latest.get("link") or ""),
            )
        )

    drops.sort(key=lambda d: (-d.drop_pct, d.current_price))
    return drops


def analyze_keyword_arbitrage(
    keyword: str,
    *,
    config: Optional[ArbitrageConfig] = None,
    db_path: Optional[str] = None,
) -> KeywordArbitrageReport:
    """对单个关键词执行端到端实物套利定价诊断。"""
    cfg = config or ArbitrageConfig()
    snapshots, snapshot_source = load_sampling_snapshots(keyword, db_path=db_path)
    extra_blacklist = _load_blacklist_keywords(keyword, db_path=db_path)

    if not snapshots:
        reason = (
            "仅有带最高价限制的蹲货快照，缺少全市场 [行情采样] 快照"
            if snapshot_source == "only_truncated_snipe"
            else "尚无任何行情快照，请先运行行情采样任务"
        )
        return KeywordArbitrageReport(
            keyword=keyword,
            snapshot_source=snapshot_source,
            run_count=0,
            latest_snapshot_at=None,
            raw_item_count=0,
            valid_item_count=0,
            rejected_count=0,
            p10=None,
            p25=None,
            p40=None,
            p50=None,
            p75=None,
            dispersion_ratio=None,
            unique_sellers=0,
            retail_seller_ratio=None,
            dealer_seller_count=0,
            fresh_24h_ratio=None,
            fresh_72h_ratio=None,
            recommended_min_price=None,
            recommended_max_price=None,
            estimated_net_profit=None,
            verdict="WATCH",
            verdict_reason=reason,
        )

    run_count = len({str(s.get("run_id") or "") for s in snapshots if s.get("run_id")})
    latest_snapshot_at = max(str(s.get("snapshot_time") or "") for s in snapshots)
    recent_snapshots, reference_dt = _filter_recent_window(snapshots, cfg.window_days)
    deduped_items = _dedupe_latest_by_item(recent_snapshots)
    valid_items, rejected_items = clean_market_items(
        deduped_items,
        keyword=keyword,
        config=cfg,
        extra_blacklist=extra_blacklist,
    )

    valid_prices = sorted(float(item["price"]) for item in valid_items)
    p10 = _percentile(valid_prices, 0.10)
    p25 = _percentile(valid_prices, 0.25)
    p40 = _percentile(valid_prices, 0.40)
    p50 = _percentile(valid_prices, 0.50)
    p75 = _percentile(valid_prices, 0.75)

    dispersion_ratio: Optional[float] = None
    if p25 is not None and p75 is not None and p50 and p50 > 0:
        dispersion_ratio = round((p75 - p25) / p50, 4)

    dealer_rejected_items = [
        r for r in rejected_items if r.reason.startswith(DEALER_REJECTION_PREFIX)
    ]
    seller_counter = Counter(
        str(item.get("seller") or "").strip() or f"anon:{item.get('item_id')}"
        for item in valid_items
    )
    multi_post_dealers = {
        seller
        for seller, count in seller_counter.items()
        if count >= 2 and not seller.startswith("anon:")
    }
    flagged_dealers = {
        (r.seller.strip() or f"dealer_anon:{r.item_id}")
        for r in dealer_rejected_items
    }
    dealer_sellers = multi_post_dealers | flagged_dealers

    unique_sellers = len(seller_counter)
    market_pool_count = len(valid_items) + len(dealer_rejected_items)
    retail_seller_ratio = (
        round(unique_sellers / market_pool_count, 4) if market_pool_count > 0 else None
    )

    fresh_24h_ratio: Optional[float] = None
    fresh_72h_ratio: Optional[float] = None
    if reference_dt is not None and valid_items:
        pub_dts = [
            dt
            for dt in (_parse_datetime_safe(i.get("publish_time")) for i in valid_items)
            if dt is not None
        ]
        if pub_dts:
            within_24h = sum(
                1
                for dt in pub_dts
                if timedelta(minutes=-10) <= (reference_dt - dt) <= timedelta(hours=24)
            )
            within_72h = sum(
                1
                for dt in pub_dts
                if timedelta(minutes=-10) <= (reference_dt - dt) <= timedelta(hours=72)
            )
            fresh_24h_ratio = round(within_24h / len(pub_dts), 4)
            fresh_72h_ratio = round(within_72h / len(pub_dts), 4)

    recommended_max_price: Optional[int] = None
    recommended_min_price: Optional[int] = None
    estimated_net_profit: Optional[int] = None
    if p40 is not None and p25 is not None:
        raw_max = math.floor(p40 * (1.0 - cfg.target_margin) - cfg.friction_fee)
        if raw_max > 0:
            recommended_max_price = int(raw_max)
            # 蹲货下限抬高至 max(P25*0.65, max_price*0.65)，过滤极端低价残次/引流贴以节省 AI 与风控额度
            raw_min = max(
                1,
                math.floor(p25 * 0.65),
                math.floor(recommended_max_price * 0.65),
            )
            if raw_min >= recommended_max_price:
                raw_min = max(1, math.floor(recommended_max_price * 0.65))
            recommended_min_price = int(raw_min)
            estimated_net_profit = int(
                math.floor(
                    p40 * (1.0 - cfg.platform_fee_rate)
                    - recommended_max_price
                    - cfg.friction_fee
                )
            )

    if market_pool_count < cfg.min_samples:
        verdict = "WATCH"
        verdict_reason = (
            f"有效清洗后样本仅 {len(valid_items)} 条（需 ≥ {cfg.min_samples} 条），建议继续采样"
        )
    elif retail_seller_ratio is not None and retail_seller_ratio < cfg.min_retail_ratio:
        verdict = "SKIP"
        verdict_reason = (
            f"散户卖家占比 {retail_seller_ratio * 100:.1f}% < {cfg.min_retail_ratio * 100:.0f}%，"
            "职业贩子控盘较重"
        )
    elif len(valid_items) < cfg.min_samples:
        verdict = "WATCH"
        verdict_reason = (
            f"剔除商家后有效个人样本仅 {len(valid_items)} 条（需 ≥ {cfg.min_samples} 条），建议继续采样"
        )
    elif dispersion_ratio is not None and dispersion_ratio > cfg.max_dispersion_ratio:
        verdict = "MIXED_SKU"
        verdict_reason = (
            f"价格离散度 {dispersion_ratio:.2f} > {cfg.max_dispersion_ratio:.2f}，"
            "疑似多容量/多套装混杂，请拆分为精确单规格词后再定价"
        )
    elif p40 is None or p40 < cfg.min_anchor_price:
        verdict = "SKIP"
        verdict_reason = f"快出锚点价 P40=¥{p40 or 0:.0f} 低于门槛 ¥{cfg.min_anchor_price:.0f}，邮费占比过高"
    elif estimated_net_profit is None or estimated_net_profit < cfg.min_net_profit:
        verdict = "SKIP"
        verdict_reason = (
            f"按目标毛利预估单笔净利 ¥{estimated_net_profit or 0} < ¥{cfg.min_net_profit:.0f}，性价比不足"
        )
    else:
        verdict = "GO"
        verdict_reason = (
            f"达标：锚点 P40 ¥{p40:.0f}，建议蹲货 [¥{recommended_min_price}~¥{recommended_max_price}]，"
            f"预估净利约 ¥{estimated_net_profit}"
        )

    urgent_drops = detect_urgent_price_drops(
        snapshots,
        keyword=keyword,
        anchor_price=p40,
        dealer_sellers=dealer_sellers,
        config=cfg,
        extra_blacklist=extra_blacklist,
        active_item_ids={str(i.get("item_id") or "") for i in deduped_items},
    )

    sorted_valid_items = sorted(
        valid_items,
        key=lambda item: (float(item["price"]), str(item.get("item_id") or "")),
    )
    top_valid_items = [
        ValidMarketItem(
            item_id=str(item.get("item_id") or ""),
            title=str(item.get("title") or ""),
            price=float(item["price"]),
            seller=str(item.get("seller") or ""),
            publish_time=str(item.get("publish_time") or ""),
            region=str(item.get("region") or ""),
            link=str(item.get("link") or ""),
        )
        for item in sorted_valid_items[:DEFAULT_VALID_ITEMS_LIMIT]
    ]

    return KeywordArbitrageReport(
        keyword=keyword,
        snapshot_source=snapshot_source,
        run_count=run_count,
        latest_snapshot_at=latest_snapshot_at,
        raw_item_count=len(deduped_items),
        valid_item_count=len(valid_items),
        rejected_count=len(rejected_items),
        p10=p10,
        p25=p25,
        p40=p40,
        p50=p50,
        p75=p75,
        dispersion_ratio=dispersion_ratio,
        unique_sellers=unique_sellers,
        retail_seller_ratio=retail_seller_ratio,
        dealer_seller_count=len(dealer_sellers),
        fresh_24h_ratio=fresh_24h_ratio,
        fresh_72h_ratio=fresh_72h_ratio,
        recommended_min_price=recommended_min_price,
        recommended_max_price=recommended_max_price,
        estimated_net_profit=estimated_net_profit,
        verdict=verdict,
        verdict_reason=verdict_reason,
        valid_items=top_valid_items,
        rejected_items=rejected_items,
        urgent_drops=urgent_drops,
    )


def build_arbitrage_leaderboard(
    *,
    keywords: Optional[Iterable[str]] = None,
    config: Optional[ArbitrageConfig] = None,
    db_path: Optional[str] = None,
) -> list[KeywordArbitrageReport]:
    """横向汇总所有已采样关键词的套利评估，按 GO → WATCH → MIXED_SKU → SKIP 及预估净利排序。"""
    target_keywords = list(keywords) if keywords is not None else list_sampled_keywords(db_path=db_path)
    reports = [
        analyze_keyword_arbitrage(kw, config=config, db_path=db_path)
        for kw in target_keywords
    ]
    rank_order = {"GO": 0, "WATCH": 1, "MIXED_SKU": 2, "SKIP": 3}
    reports.sort(
        key=lambda r: (
            rank_order.get(r.verdict, 9),
            -(r.estimated_net_profit or -1),
            -r.valid_item_count,
            r.keyword,
        )
    )
    return reports


def build_sampling_task_name(keyword: str) -> str:
    return f"{MARKET_SAMPLING_PREFIX} {keyword.strip()}"


def build_snipe_task_name(keyword: str) -> str:
    return f"{SNIPE_TASK_PREFIX} {keyword.strip()}"


def build_staggered_sampling_cron(
    slot_index: int = 0,
    *,
    base_hours: tuple[int, ...] = (9, 21),
    start_minute: int = 5,
    step_minutes: int = DEFAULT_SAMPLING_STAGGER_MINUTES,
) -> str:
    """生成错峰行情采样 Cron（默认早晚各 1 次，词间错开 ≥12 分钟，杜绝并发启动）。"""
    if slot_index < 0:
        raise ValueError("slot_index 不能为负数")
    if step_minutes < 5:
        raise ValueError("出于防风控考虑，采样任务错峰步长不得小于 5 分钟")

    total_minutes = start_minute + slot_index * step_minutes
    hour_shift, minute = divmod(total_minutes, 60)
    hours = sorted({(h + hour_shift) % 24 for h in base_hours})
    hours_expr = ",".join(str(h) for h in hours)
    expr = f"{minute} {hours_expr} * * *"
    return validate_cron_expression(expr) or expr


def _low_discrepancy_offset(slot_index: int, modulus: int) -> int:
    """用二进制位反转低差异序列在 [0, modulus) 内最大化相邻任务间隔。"""
    if slot_index <= 0 or modulus <= 1:
        return 0
    # Van der Corput base-2 sequence: 1->1/2, 2->1/4, 3->3/4, 4->1/8 ...
    n = slot_index
    denom = 1.0
    frac = 0.0
    while n > 0:
        denom *= 2.0
        frac += (n & 1) / denom
        n >>= 1
    return int(round(frac * modulus)) % modulus


def build_staggered_snipe_cron(
    slot_index: int = 0,
    *,
    interval_minutes: int = DEFAULT_SNIPE_INTERVAL_MINUTES,
    active_hours: str = DEFAULT_SNIPE_ACTIVE_HOURS,
) -> str:
    """生成防风控错峰蹲货 Cron（强制 15~60 分钟间隔、仅白天/晚间活跃时段、低差异最大间隔错峰）。"""
    if slot_index < 0:
        raise ValueError("slot_index 不能为负数")
    if not (MIN_SAFE_SNIPE_INTERVAL_MINUTES <= interval_minutes <= MAX_SAFE_SNIPE_INTERVAL_MINUTES):
        raise ValueError(
            f"出于闲鱼账号防风控保护，蹲货轮询间隔必须在 "
            f"{MIN_SAFE_SNIPE_INTERVAL_MINUTES}~{MAX_SAFE_SNIPE_INTERVAL_MINUTES} 分钟之间。"
        )

    offset = _low_discrepancy_offset(slot_index, interval_minutes)
    minutes = list(range(offset, 60, interval_minutes))
    minute_expr = ",".join(str(m) for m in minutes)
    expr = f"{minute_expr} {active_hours} * * *"
    return validate_cron_expression(expr) or expr


def build_snipe_criteria_path(keyword: str, *, prompts_dir: str = "prompts") -> str:
    slug = normalize_keyword_slug(keyword)
    return os.path.join(prompts_dir, f"{slug}_snipe_criteria.txt")


def render_snipe_criteria_text(report: KeywordArbitrageReport) -> str:
    """生成专用于实物标准品纯文本捡漏的确定性 AI 评估标准（兼容 base_prompt.txt）。"""
    p25_text = f"¥{report.p25:.0f}" if report.p25 is not None else "未知"
    p40_text = f"¥{report.p40:.0f}" if report.p40 is not None else "未知"
    p50_text = f"¥{report.p50:.0f}" if report.p50 is not None else "未知"
    max_buy_text = (
        f"¥{report.recommended_max_price}" if report.recommended_max_price is not None else "未知"
    )
    est_profit_text = (
        f"约 ¥{report.estimated_net_profit}" if report.estimated_net_profit is not None else "待核算"
    )

    return f"""### **第一部分：核心定位与全市场实测行情基线**

1. **目标商品**：**{report.keyword}**（实物二手标准品个人捡漏，用于低买高卖）。
2. **全市场实测行情基线**（来自不限价全市场采样清洗结果）：
   - 有效在售 P25：{p25_text}
   - **真实快出成交锚点 P40：{p40_text}**
   - 有效在售中位 P50：{p50_text}
   - **本任务安全收货上限价：{max_buy_text}**（预估扣邮费与服务费后净利 {est_profit_text}）
3. **【防止截断误判原则】**：本任务已配置最高价上限过滤，输入 JSON 中的 `价格参考.当前搜索样本` 仅为低价区截断样本。请务必以上述**全市场实测锚点 P40（{p40_text}）**作为市场公允行情基准，**严禁**因低价区均价偏低而把真正低于全市场 P40 的好货误判为“价格偏高”。
4. **【纯文本判断原则】**：本任务为提速已关闭图片下载，请全面结合 `商品标题`、`商品描述`（完整正文）与 `卖家信息` 综合裁决。

---

### **第二部分：一票否决硬性规则（命中任意一条必须判 `is_recommended: false`）**

1. **非目标整机**：仅售包装盒/空盒/手机壳/贴膜/充电线/单机缺核心配件，或出租、定金、补差价、求购、回收贴。
2. **硬伤与暗病**：`商品标题` 或 `商品描述` 明确提到拆修、换屏、进水、漏液、花屏、烧屏、暗病、有锁/卡贴、扩容、监管机、隐藏ID、无面容/无指纹、不开机或功能异常（注意区分“无拆修/无进水/无锁”等否定正向描述，切勿误杀）。
3. **拒绝邮寄**：明确声明“仅同城自提/仅面交不邮寄”。
4. **职业贩子/批量商家**：卖家主页在售大量同型号/同品类商品，或买卖记录频繁出现维修配件、坏机、批量拿货等商业痕迹，直接判定为商家并否决。

---

### **第三部分：个人卖家识别与信息缺失处理**

1. **个人低频卖家豁免（放宽信用门槛）**：真实个人偶尔出闲置的账号常见「卖家信用优秀/良好」或仅有「买家信用极好」，**不要求强卡“卖家信用极好”**；只要无明显差评且交易记录符合个人日常消费特征即可视为优质个人卖家。
2. **缺失信息处理**：若正文未提及电池健康度、购买渠道或维修史，请标注为 `NEEDS_MANUAL_CHECK`（不要仅因信息未写全而直接否决）。若价格落在安全收货上限 {max_buy_text} 以内且卖家画像像真实个人，应给出 `is_recommended: true` 并在 `reason` 中点明**报价相对全市场 P40（{p40_text}）的价差空间**及拍前需向卖家确认的 1~2 个关键问题。
"""


def write_snipe_criteria_file(
    report: KeywordArbitrageReport,
    *,
    prompts_dir: str = "prompts",
) -> str:
    os.makedirs(prompts_dir, exist_ok=True)
    path = build_snipe_criteria_path(report.keyword, prompts_dir=prompts_dir)
    content = render_snipe_criteria_text(report)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


def build_sampling_task_create(
    keyword: str,
    *,
    slot_index: int = 0,
    max_pages: int = DEFAULT_SAMPLING_MAX_PAGES,
    account_state_file: Optional[str] = None,
    cron: Optional[str] = None,
    disable_cron: bool = False,
) -> TaskCreate:
    """构造低耗拟人 [行情采样] 任务（无价格截断、零详情页、零AI、零推送；支持固定错峰或无固定Cron）。"""
    clean_keyword = str(keyword or "").strip()
    if not clean_keyword:
        raise ValueError("关键词不能为空")
    if max_pages < 1 or max_pages > 5:
        raise ValueError("出于防风控保护，采样页数建议控制在 1~5 页之间")

    final_cron = None if disable_cron else (cron or build_staggered_sampling_cron(slot_index))
    account_file = (account_state_file or "").strip() or None
    mode_desc = (
        "全市场行情快照采样（由每日随机计划器调度，不限价、跳过详情与卖家页、静默不通知）"
        if disable_cron
        else "全市场行情快照采样（不限价、跳过详情与卖家页、静默不通知）"
    )
    return TaskCreate(
        task_name=build_sampling_task_name(clean_keyword),
        enabled=True,
        keyword=clean_keyword,
        description=f"{MARKET_SAMPLING_PREFIX} {mode_desc}",
        analyze_images=False,
        max_pages=max_pages,
        personal_only=False,
        min_price=None,
        max_price=None,
        cron=final_cron,
        ai_prompt_base_file="prompts/base_prompt.txt",
        ai_prompt_criteria_file="",
        account_state_file=account_file,
        account_strategy="fixed" if account_file else "auto",
        free_shipping=False,
        new_publish_option=None,
        region=None,
        decision_mode="keyword",
        keyword_rules=[SAMPLING_SILENT_RULE],
    )


def build_snipe_task_create(
    report: KeywordArbitrageReport,
    *,
    criteria_file: str,
    slot_index: int = 0,
    interval_minutes: int = DEFAULT_SNIPE_INTERVAL_MINUTES,
    account_state_file: Optional[str] = None,
    cron: Optional[str] = None,
    force: bool = False,
) -> TaskCreate:
    """根据套利分析结果构造 [蹲货狙击] 任务（单页最新、个人闲置、不限包邮、纯文本极速AI）。"""
    if not force and report.verdict != "GO":
        raise ValueError(
            f"关键词 '{report.keyword}' 当前评级为 {report.verdict}（{report.verdict_reason}），"
            "不满足直接转蹲货门槛；若确需强制晋升请显式传入 force=True。"
        )
    if report.recommended_max_price is None or report.recommended_min_price is None:
        raise ValueError(
            f"关键词 '{report.keyword}' 缺少有效价格分位（valid={report.valid_item_count}），无法生成收货价格线。"
        )
    if not str(criteria_file or "").strip():
        raise ValueError("蹲货任务必须提供已落盘的 ai_prompt_criteria_file 路径")

    final_cron = cron or build_staggered_snipe_cron(
        slot_index,
        interval_minutes=interval_minutes,
    )
    account_file = (account_state_file or "").strip() or None
    p40_label = f"¥{report.p40:.0f}" if report.p40 is not None else "未知"
    profit_label = (
        f"¥{report.estimated_net_profit}" if report.estimated_net_profit is not None else "待核算"
    )
    return TaskCreate(
        task_name=build_snipe_task_name(report.keyword),
        enabled=True,
        keyword=report.keyword,
        description=(
            f"实物标准品个人捡漏：{report.keyword} | "
            f"全市场快出锚点 P40 {p40_label} | "
            f"收货区间 ¥{report.recommended_min_price}~¥{report.recommended_max_price} | "
            f"预估净利约 {profit_label}"
        ),
        analyze_images=False,
        max_pages=DEFAULT_SNIPE_MAX_PAGES,
        personal_only=True,
        min_price=str(report.recommended_min_price),
        max_price=str(report.recommended_max_price),
        cron=final_cron,
        ai_prompt_base_file="prompts/base_prompt.txt",
        ai_prompt_criteria_file=criteria_file,
        account_state_file=account_file,
        account_strategy="fixed" if account_file else "auto",
        free_shipping=False,
        new_publish_option="最新",
        region=None,
        decision_mode="ai",
        keyword_rules=[],
    )
