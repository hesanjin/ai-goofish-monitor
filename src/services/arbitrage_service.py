"""
实物二手标准品套利分析服务：
- 严格隔离 [行情采样] 快照，防止限价蹲货快照污染市场基线
- 四层实物噪音清洗（配件词豁免 / 异常故障词 / 自定义黑名单 / 双侧离群截断）
- 分位数定价（P25/P40/P50/P75）、规格混杂度熔断、散户占比与上新活跃度
- 个人急出连续降价抄底单检测
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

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

_NEGATION_PREFIX = r"(?<![无没非不零免])"
_GIFT_PREFIX = r"(?<![送附赠带含配贴装有加])"

# 需防否定词误杀（如“无进水”“无扩容”“无拆机”“无漏液”）的残次词
DEFAULT_NEGATABLE_DEFECT_TERMS: tuple[str, ...] = (
    "进水",
    "漏液",
    "花屏",
    "烧屏",
    "拆机",
    "扩容",
    "有锁",
    "暗病",
    "不开机",
)

# 明确非整机售卖 / 异常交易词（无否定歧义）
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
    "勿拍",
    "置换",
    "卡贴",
    "妖机",
    "监管机",
    "隐藏id",
    "无面容",
    "无指纹",
    "报废",
    "零件机",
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


def _match_text_exclusion(
    title: str,
    *,
    keyword: str,
    extra_blacklist: list[str],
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
        if re.search(rf"{_NEGATION_PREFIX}{re.escape(term)}", lower_title):
            return f"故障/风险词:{term}"

    for term in DEFAULT_HARD_ACCESSORY_TERMS:
        if term in lower_keyword:
            continue
        if term in lower_title:
            return f"配件词:{term}"

    has_device_hint = any(hint in lower_title for hint in _DEVICE_OWNERSHIP_HINTS)
    if not has_device_hint:
        for term in SOFT_ACCESSORY_TERMS:
            if term in lower_keyword or any(ch in lower_keyword for ch in ("壳", "膜", "套", "包", "线") if ch in term):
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
    """四层实物噪音清洗：文本规则 → 自定义黑名单 → 引流低价截断 → IQR 离群截断。"""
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
        if _match_text_exclusion(title, keyword=keyword, extra_blacklist=blacklist):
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

    seller_counter = Counter(
        str(item.get("seller") or "").strip() or f"anon:{item.get('item_id')}"
        for item in valid_items
    )
    unique_sellers = len(seller_counter)
    retail_seller_ratio = (
        round(unique_sellers / len(valid_items), 4) if valid_items else None
    )
    dealer_sellers = {
        seller
        for seller, count in seller_counter.items()
        if count >= 2 and not seller.startswith("anon:")
    }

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
            raw_min = max(1, math.floor(p25 * 0.45))
            if raw_min >= recommended_max_price:
                raw_min = max(1, math.floor(recommended_max_price * 0.5))
            recommended_min_price = int(raw_min)
            estimated_net_profit = int(
                math.floor(
                    p40 * (1.0 - cfg.platform_fee_rate)
                    - recommended_max_price
                    - cfg.friction_fee
                )
            )

    if len(valid_items) < cfg.min_samples:
        verdict = "WATCH"
        verdict_reason = (
            f"有效清洗后样本仅 {len(valid_items)} 条（需 ≥ {cfg.min_samples} 条），建议继续采样"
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
    elif retail_seller_ratio is not None and retail_seller_ratio < cfg.min_retail_ratio:
        verdict = "SKIP"
        verdict_reason = (
            f"散户卖家占比 {retail_seller_ratio * 100:.1f}% < {cfg.min_retail_ratio * 100:.0f}%，"
            "职业贩子控盘较重"
        )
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
