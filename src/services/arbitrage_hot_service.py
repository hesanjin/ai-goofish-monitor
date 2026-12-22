"""
电子数码热销 / 增长评分引擎（HOT-2）。
基于 price_snapshots 中的 want_count、跨轮增量、72h 首次出现与掉榜消失率计算热销分，
并与既有实物套利评级（GO / WATCH / MIXED_SKU / SKIP）联动，避免推荐「热但不赚钱」的品类。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Iterable, Optional

from src.services.arbitrage_service import (
    ArbitrageConfig,
    KeywordArbitrageReport,
    _dedupe_latest_by_item,
    _filter_recent_window,
    _load_blacklist_keywords,
    _parse_datetime_safe,
    analyze_keyword_arbitrage,
    clean_market_items,
    load_sampling_snapshots,
)
from src.services.price_history_service import normalize_keyword_slug

DEFAULT_HOT_WANT_THRESHOLD = 10
MIN_HOT_RUNS = 2
MIN_HOT_RUN_GAP_HOURS = 12.0
NEW_LISTING_WINDOW_HOURS = 72.0

# 初始经验权重（积累一周真实数据后再校准）
HOT_SCORE_WEIGHTS = {
    "heat": 0.40,
    "growth": 0.35,
    "new_listing": 0.15,
    "vanish": 0.10,
}

HOT_UNPROFITABLE_VERDICTS = frozenset({"SKIP", "MIXED_SKU"})
HOT_UNPROFITABLE_SCORE_THRESHOLD = 50.0


@dataclass
class KeywordHotEntry:
    """单个候选词的热销/增长指标与联动套利结论。"""

    keyword: str
    category: Optional[str]
    run_count: int
    run_span_hours: float
    accumulating: bool
    accumulating_reason: Optional[str]
    want_sample_count: int
    want_data_missing: bool
    heat_median: Optional[float]
    hot_item_ratio: Optional[float]
    growth_per_day: Optional[float]
    growing_item_ratio: Optional[float]
    comparable_item_count: int
    new_listing_72h: int
    vanish_rate: Optional[float]
    hot_score: Optional[float]
    hot_unprofitable: bool
    profit_warning: Optional[str]
    report: KeywordArbitrageReport

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["report"] = self.report.to_dict()
        return payload


def _group_runs(snapshots: list[dict[str, Any]]) -> list[tuple[str, datetime, list[dict[str, Any]]]]:
    """按 run_id 聚合快照，并按该轮代表时间升序排列。"""
    by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in snapshots:
        run_id = str(row.get("run_id") or "").strip()
        if not run_id:
            continue
        by_run[run_id].append(row)

    runs: list[tuple[str, datetime, list[dict[str, Any]]]] = []
    for run_id, rows in by_run.items():
        dts = [
            dt
            for dt in (_parse_datetime_safe(r.get("snapshot_time")) for r in rows)
            if dt is not None
        ]
        if not dts:
            continue
        runs.append((run_id, max(dts), rows))

    runs.sort(key=lambda entry: (entry[1], entry[0]))
    return runs


def _extract_want_int(row: dict[str, Any]) -> Optional[int]:
    raw = row.get("want_count")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val >= 0 else None


def _percentile_ranks(values: list[Optional[float]]) -> list[float]:
    """将一组候选指标归一化到 [0.0, 1.0] 分位排名；None 视为 0.0。"""
    non_null = [v for v in values if v is not None]
    if not non_null:
        return [0.0 for _ in values]

    n = len(non_null)
    all_zero = all(v <= 0 for v in non_null)
    if all_zero:
        return [0.0 for _ in values]

    ranks: list[float] = []
    for val in values:
        if val is None or val <= 0:
            ranks.append(0.0)
            continue
        if n == 1:
            ranks.append(1.0)
            continue
        less_count = sum(1 for other in non_null if other < val)
        equal_count = sum(1 for other in non_null if other == val)
        rank = (less_count + 0.5 * (equal_count - 1)) / (n - 1)
        ranks.append(max(0.0, min(1.0, rank)))
    return ranks


def compute_keyword_hot_metrics(
    keyword: str,
    *,
    category: Optional[str] = None,
    config: Optional[ArbitrageConfig] = None,
    hot_want_threshold: int = DEFAULT_HOT_WANT_THRESHOLD,
    db_path: Optional[str] = None,
    snapshots: Optional[list[dict[str, Any]]] = None,
    report: Optional[KeywordArbitrageReport] = None,
) -> KeywordHotEntry:
    """计算单个关键词的热度、增长、72h 新上架与掉榜消失率（hot_score 需跨词集归一化）。"""
    cfg = config or ArbitrageConfig()
    threshold = max(1, int(hot_want_threshold))

    if snapshots is None:
        snapshots, _ = load_sampling_snapshots(keyword, db_path=db_path)
    if report is None:
        report = analyze_keyword_arbitrage(keyword, config=cfg, db_path=db_path)

    if not snapshots:
        return KeywordHotEntry(
            keyword=keyword,
            category=category,
            run_count=0,
            run_span_hours=0.0,
            accumulating=True,
            accumulating_reason=f"已采 0/{MIN_HOT_RUNS} 轮，等待积累行情数据",
            want_sample_count=0,
            want_data_missing=True,
            heat_median=None,
            hot_item_ratio=None,
            growth_per_day=None,
            growing_item_ratio=None,
            comparable_item_count=0,
            new_listing_72h=0,
            vanish_rate=None,
            hot_score=None,
            hot_unprofitable=False,
            profit_warning=None,
            report=report,
        )

    extra_blacklist = _load_blacklist_keywords(keyword, db_path=db_path)
    recent_snapshots, reference_dt = _filter_recent_window(snapshots, cfg.window_days)
    runs = _group_runs(recent_snapshots)
    run_count = len(runs)
    run_span_hours = 0.0
    if run_count >= 2:
        run_span_hours = round(
            max(0.0, (runs[-1][1] - runs[0][1]).total_seconds() / 3600.0),
            2,
        )

    accumulating = False
    accumulating_reason: Optional[str] = None
    if run_count < MIN_HOT_RUNS:
        accumulating = True
        remaining = MIN_HOT_RUNS - run_count
        accumulating_reason = f"已采 {run_count}/{MIN_HOT_RUNS} 轮，还差 {remaining} 轮"
    elif run_span_hours < MIN_HOT_RUN_GAP_HOURS:
        accumulating = True
        accumulating_reason = (
            f"已采 {run_count} 轮但跨度仅 {run_span_hours:.1f} 小时"
            f"（需 ≥ {int(MIN_HOT_RUN_GAP_HOURS)} 小时）"
        )

    # 1. 对窗口内去重后的最新商品执行既有实物清洗
    deduped_items = _dedupe_latest_by_item(recent_snapshots)
    valid_items, _ = clean_market_items(
        deduped_items,
        keyword=keyword,
        config=cfg,
        extra_blacklist=extra_blacklist,
    )
    valid_ids = {str(item["item_id"]) for item in valid_items}

    # 2. 热度指标（基于有效商品的 want_count）
    want_values = [
        w for w in (_extract_want_int(item) for item in valid_items) if w is not None
    ]
    want_sample_count = len(want_values)
    want_data_missing = want_sample_count == 0
    heat_median: Optional[float] = (
        round(float(median(want_values)), 2) if want_values else None
    )
    hot_item_ratio: Optional[float] = (
        round(
            sum(1 for w in want_values if w >= threshold) / want_sample_count,
            4,
        )
        if want_sample_count > 0
        else None
    )

    # 3. 增长指标（仅统计有效商品中 ≥2 轮且跨度 ≥12h 且有 want_count 的标的）
    item_history: dict[str, list[tuple[datetime, int]]] = defaultdict(list)
    for row in recent_snapshots:
        item_id = str(row.get("item_id") or "").strip()
        if item_id not in valid_ids:
            continue
        want_val = _extract_want_int(row)
        dt = _parse_datetime_safe(row.get("snapshot_time"))
        if want_val is None or dt is None:
            continue
        item_history[item_id].append((dt, want_val))

    comparable_item_count = 0
    positive_growth_rates: list[float] = []
    for obs in item_history.values():
        if len(obs) < 2:
            continue
        obs.sort(key=lambda pair: pair[0])
        first_dt, first_want = obs[0]
        last_dt, last_want = obs[-1]
        gap_hours = (last_dt - first_dt).total_seconds() / 3600.0
        if gap_hours < MIN_HOT_RUN_GAP_HOURS:
            continue
        comparable_item_count += 1
        delta = last_want - first_want
        if delta > 0:
            positive_growth_rates.append(delta / (gap_hours / 24.0))

    growth_per_day: Optional[float] = None
    growing_item_ratio: Optional[float] = None
    if comparable_item_count > 0:
        growing_item_ratio = round(
            len(positive_growth_rates) / comparable_item_count,
            4,
        )
        growth_per_day = (
            round(float(median(positive_growth_rates)), 2)
            if positive_growth_rates
            else 0.0
        )

    # 4. 近 72 小时首次出现的商品数（由全量 snapshots 的 MIN(snapshot_time) 推导）
    first_seen_by_item: dict[str, datetime] = {}
    for row in snapshots:
        item_id = str(row.get("item_id") or "").strip()
        dt = _parse_datetime_safe(row.get("snapshot_time"))
        if not item_id or dt is None:
            continue
        prev = first_seen_by_item.get(item_id)
        if prev is None or dt < prev:
            first_seen_by_item[item_id] = dt

    new_listing_72h = 0
    if reference_dt is not None:
        cutoff_72h = reference_dt - timedelta(hours=NEW_LISTING_WINDOW_HOURS)
        for item_id in valid_ids:
            first_dt = first_seen_by_item.get(item_id)
            if first_dt is not None and first_dt >= cutoff_72h:
                new_listing_72h += 1

    # 5. 掉榜消失率（弱信号：上一轮有效商品在最新一轮中不再出现的比例）
    vanish_rate: Optional[float] = None
    if run_count >= 2:
        prev_run_rows = runs[-2][2]
        latest_run_rows = runs[-1][2]
        prev_valid, _ = clean_market_items(
            _dedupe_latest_by_item(prev_run_rows),
            keyword=keyword,
            config=cfg,
            extra_blacklist=extra_blacklist,
        )
        prev_valid_ids = {str(item["item_id"]) for item in prev_valid}
        latest_all_ids = {
            str(row.get("item_id") or "").strip()
            for row in latest_run_rows
            if str(row.get("item_id") or "").strip()
        }
        if prev_valid_ids:
            vanished = sum(1 for item_id in prev_valid_ids if item_id not in latest_all_ids)
            vanish_rate = round(vanished / len(prev_valid_ids), 4)

    return KeywordHotEntry(
        keyword=keyword,
        category=category,
        run_count=run_count,
        run_span_hours=run_span_hours,
        accumulating=accumulating,
        accumulating_reason=accumulating_reason,
        want_sample_count=want_sample_count,
        want_data_missing=want_data_missing,
        heat_median=heat_median,
        hot_item_ratio=hot_item_ratio,
        growth_per_day=growth_per_day,
        growing_item_ratio=growing_item_ratio,
        comparable_item_count=comparable_item_count,
        new_listing_72h=new_listing_72h,
        vanish_rate=vanish_rate,
        hot_score=None,
        hot_unprofitable=False,
        profit_warning=None,
        report=report,
    )


def build_hot_leaderboard(
    keywords: Iterable[str],
    *,
    category_map: Optional[dict[str, str]] = None,
    config: Optional[ArbitrageConfig] = None,
    hot_want_threshold: int = DEFAULT_HOT_WANT_THRESHOLD,
    db_path: Optional[str] = None,
) -> list[KeywordHotEntry]:
    """对候选词集核算热度、跨词分位归一化得到 hot_score，并排序输出。"""
    cfg = config or ArbitrageConfig()
    slug_to_category: dict[str, str] = {}
    if category_map:
        for kw, cat in category_map.items():
            slug_to_category[normalize_keyword_slug(kw)] = cat

    entries: list[KeywordHotEntry] = []
    seen_slugs: set[str] = set()
    for raw_kw in keywords:
        kw = str(raw_kw or "").strip()
        if not kw:
            continue
        slug = normalize_keyword_slug(kw)
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        entries.append(
            compute_keyword_hot_metrics(
                kw,
                category=slug_to_category.get(slug),
                config=cfg,
                hot_want_threshold=hot_want_threshold,
                db_path=db_path,
            )
        )

    eligible = [entry for entry in entries if not entry.accumulating]
    if eligible:
        heat_med_ranks = _percentile_ranks([e.heat_median for e in eligible])
        hot_ratio_ranks = _percentile_ranks([e.hot_item_ratio for e in eligible])
        growth_rate_ranks = _percentile_ranks([e.growth_per_day for e in eligible])
        growing_ratio_ranks = _percentile_ranks([e.growing_item_ratio for e in eligible])
        new_listing_ranks = _percentile_ranks(
            [float(e.new_listing_72h) for e in eligible]
        )
        vanish_ranks = _percentile_ranks([e.vanish_rate for e in eligible])

        for idx, entry in enumerate(eligible):
            heat_norm = (
                0.5 * heat_med_ranks[idx] + 0.5 * hot_ratio_ranks[idx]
                if not entry.want_data_missing
                else 0.0
            )
            growth_norm = (
                0.5 * growth_rate_ranks[idx] + 0.5 * growing_ratio_ranks[idx]
                if entry.comparable_item_count > 0
                else 0.0
            )
            new_norm = new_listing_ranks[idx]
            vanish_norm = vanish_ranks[idx] if entry.vanish_rate is not None else 0.0

            score = 100.0 * (
                HOT_SCORE_WEIGHTS["heat"] * heat_norm
                + HOT_SCORE_WEIGHTS["growth"] * growth_norm
                + HOT_SCORE_WEIGHTS["new_listing"] * new_norm
                + HOT_SCORE_WEIGHTS["vanish"] * vanish_norm
            )
            entry.hot_score = round(score, 1)

            if entry.report.verdict in HOT_UNPROFITABLE_VERDICTS and (
                entry.hot_score >= HOT_UNPROFITABLE_SCORE_THRESHOLD
                or (entry.heat_median is not None and entry.heat_median >= hot_want_threshold)
            ):
                entry.hot_unprofitable = True
                entry.profit_warning = "热但不赚钱（不推荐转蹲货）"

    entries.sort(
        key=lambda e: (
            (
                0,
                -(e.hot_score if e.hot_score is not None else -1.0),
                -(
                    e.report.estimated_net_profit
                    if e.report.estimated_net_profit is not None
                    else -10**9
                ),
                e.keyword.lower(),
            )
            if not e.accumulating
            else (
                1,
                -e.run_count,
                -e.run_span_hours,
                e.keyword.lower(),
            )
        )
    )
    return entries
