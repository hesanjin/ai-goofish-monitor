"""
HOT-2 单元测试：电子数码热销/增长评分引擎（纯离线临时 SQLite）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.infrastructure.persistence.sqlite_connection import sqlite_connection
from src.services.arbitrage_hot_service import (
    build_hot_leaderboard,
    compute_keyword_hot_metrics,
)
from src.services.arbitrage_service import ArbitrageConfig
from src.services.price_history_service import normalize_keyword_slug


def _seed_snapshots(db_path: str, rows: list[dict]) -> None:
    bootstrap_sqlite_storage(db_path, legacy_config_file=None)
    with sqlite_connection(db_path) as conn:
        for r in rows:
            kw = r["keyword"]
            conn.execute(
                """
                INSERT OR REPLACE INTO price_snapshots (
                    keyword_slug, keyword, task_name, snapshot_time, snapshot_day,
                    run_id, item_id, title, price, price_display, tags_json,
                    region, seller, publish_time, link, want_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalize_keyword_slug(kw),
                    kw,
                    r.get("task_name", f"[行情采样] {kw}"),
                    r["snapshot_time"],
                    r["snapshot_time"][:10],
                    r["run_id"],
                    r["item_id"],
                    r["title"],
                    float(r["price"]),
                    f"¥{int(r['price'])}",
                    json.dumps(r.get("tags", []), ensure_ascii=False),
                    r.get("region", "上海"),
                    r.get("seller", f"卖家_{r['item_id']}"),
                    r.get("publish_time", r["snapshot_time"][:16].replace("T", " ")),
                    f"https://www.goofish.com/item?id={r['item_id']}",
                    r.get("want_count"),
                ),
            )
        conn.commit()


def _build_two_run_rows(
    keyword: str,
    *,
    base_time: datetime,
    gap_hours: float,
    prices: list[int],
    wants_r1: list[int | None],
    wants_r2: list[int | None],
    vanish_count: int = 0,
    extra_new_r2: int = 0,
    new_r2_want: int | None = 20,
    seller_prefix: str = "零售",
    same_seller: bool = False,
) -> list[dict]:
    rows: list[dict] = []
    t1 = base_time
    t2 = base_time + timedelta(hours=gap_hours)
    t1_str = t1.isoformat(timespec="seconds")
    t2_str = t2.isoformat(timespec="seconds")

    for i, price in enumerate(prices):
        item_id = f"{normalize_keyword_slug(keyword)}_i{i}"
        seller = f"{seller_prefix}_统一车商" if same_seller else f"{seller_prefix}_{i}"
        rows.append(
            {
                "keyword": keyword,
                "snapshot_time": t1_str,
                "run_id": "run-1",
                "item_id": item_id,
                "title": f"{keyword} 个人自用成色好 无拆修 #{i}",
                "price": price,
                "seller": seller,
                "want_count": wants_r1[i],
            }
        )
        if i >= vanish_count:
            rows.append(
                {
                    "keyword": keyword,
                    "snapshot_time": t2_str,
                    "run_id": "run-2",
                    "item_id": item_id,
                    "title": f"{keyword} 个人自用成色好 无拆修 #{i}",
                    "price": price,
                    "seller": seller,
                    "want_count": wants_r2[i],
                }
            )

    for j in range(extra_new_r2):
        idx = len(prices) + j
        item_id = f"{normalize_keyword_slug(keyword)}_new_{j}"
        seller = f"{seller_prefix}_统一车商" if same_seller else f"{seller_prefix}_new_{j}"
        rows.append(
            {
                "keyword": keyword,
                "snapshot_time": t2_str,
                "run_id": "run-2",
                "item_id": item_id,
                "title": f"{keyword} 个人新挂闲置 无拆修 #{j}",
                "price": prices[idx % len(prices)],
                "seller": seller,
                "want_count": new_r2_want,
            }
        )

    return rows


def test_hot_metrics_growth_new_listing_and_vanish_ranking(tmp_path):
    db_path = str(tmp_path / "hot.db")
    base = datetime(2026, 12, 18, 9, 0, 0)
    # Run 1 is 4 days earlier than Run 2 (96h > 72h), so only newly added items in Run 2 count as new_listing_72h
    hot_prices = [2400 + i * 20 for i in range(16)]
    hot_rows = _build_two_run_rows(
        "iphone 13 128g",
        base_time=base,
        gap_hours=96.0,
        prices=hot_prices,
        wants_r1=[10 + i for i in range(16)],
        wants_r2=[30 + i * 2 for i in range(16)],
        vanish_count=4,  # 4/16 = 0.25 vanished
        extra_new_r2=3,  # 3 newly seen within 72h
    )

    cool_prices = [1200 + i * 15 for i in range(16)]
    cool_rows = _build_two_run_rows(
        "switch lite",
        base_time=base,
        gap_hours=96.0,
        prices=cool_prices,
        wants_r1=[2 for _ in range(16)],
        wants_r2=[2 for _ in range(16)],
        vanish_count=0,
        extra_new_r2=0,
    )

    _seed_snapshots(db_path, hot_rows + cool_rows)

    board = build_hot_leaderboard(
        ["switch lite", "iphone 13 128g"],
        category_map={"iphone 13 128g": "手机", "switch lite": "游戏机"},
        config=ArbitrageConfig(window_days=7),
        db_path=db_path,
    )
    assert len(board) == 2
    top, second = board[0], board[1]

    assert top.keyword == "iphone 13 128g"
    assert top.category == "手机"
    assert top.accumulating is False
    assert top.run_count == 2
    assert top.run_span_hours == 96.0
    assert top.heat_median is not None and top.heat_median >= 20
    assert top.hot_item_ratio == 1.0
    assert top.growth_per_day is not None and top.growth_per_day > 5.0
    assert top.growing_item_ratio == 1.0
    assert top.new_listing_72h == 3
    assert top.vanish_rate == 0.25
    assert top.hot_score is not None and top.hot_score > 90.0
    assert top.hot_unprofitable is False

    assert second.keyword == "switch lite"
    assert second.accumulating is False
    assert second.growth_per_day == 0.0
    assert second.growing_item_ratio == 0.0
    assert second.new_listing_72h == 0
    assert second.vanish_rate == 0.0
    assert second.hot_score is not None and second.hot_score < top.hot_score


def test_accumulating_thresholds_and_sorting(tmp_path):
    db_path = str(tmp_path / "accum.db")
    base = datetime(2026, 12, 20, 8, 0, 0)

    # 1. Eligible keyword: 2 runs, 24h apart
    eligible_rows = _build_two_run_rows(
        "switch oled",
        base_time=base,
        gap_hours=24.0,
        prices=[1500 + i * 10 for i in range(15)],
        wants_r1=[12 for _ in range(15)],
        wants_r2=[18 for _ in range(15)],
    )
    # 2. 2 runs, only 4h apart -> accumulating
    short_gap_rows = _build_two_run_rows(
        "airpods pro 2",
        base_time=base,
        gap_hours=4.0,
        prices=[900 + i * 10 for i in range(15)],
        wants_r1=[25 for _ in range(15)],
        wants_r2=[40 for _ in range(15)],
    )
    # 3. Only 1 run -> accumulating
    one_run_rows = [
        r for r in _build_two_run_rows(
            "索尼 zv-e10",
            base_time=base,
            gap_hours=24.0,
            prices=[3200 + i * 20 for i in range(15)],
            wants_r1=[30 for _ in range(15)],
            wants_r2=[35 for _ in range(15)],
        )
        if r["run_id"] == "run-1"
    ]

    _seed_snapshots(db_path, eligible_rows + short_gap_rows + one_run_rows)

    board = build_hot_leaderboard(
        ["空词未采样", "索尼 zv-e10", "airpods pro 2", "switch oled"],
        db_path=db_path,
    )
    assert [e.keyword for e in board] == [
        "switch oled",
        "airpods pro 2",
        "索尼 zv-e10",
        "空词未采样",
    ]
    assert board[0].accumulating is False
    assert board[0].hot_score is not None

    assert board[1].accumulating is True
    assert board[1].hot_score is None
    assert "跨度仅" in (board[1].accumulating_reason or "")

    assert board[2].accumulating is True
    assert board[2].hot_score is None
    assert "1/2 轮" in (board[2].accumulating_reason or "")

    assert board[3].accumulating is True
    assert board[3].run_count == 0
    assert board[3].hot_score is None


def test_want_count_all_null_degrades_gracefully(tmp_path):
    db_path = str(tmp_path / "null_want.db")
    base = datetime(2026, 12, 20, 8, 0, 0)

    null_rows = _build_two_run_rows(
        "ipad 9 64g",
        base_time=base,
        gap_hours=24.0,
        prices=[1300 + i * 10 for i in range(15)],
        wants_r1=[None for _ in range(15)],
        wants_r2=[None for _ in range(15)],
        vanish_count=3,
        extra_new_r2=2,
        new_r2_want=None,
    )
    real_rows = _build_two_run_rows(
        "ipad air 5 64g",
        base_time=base,
        gap_hours=24.0,
        prices=[2600 + i * 20 for i in range(15)],
        wants_r1=[15 for _ in range(15)],
        wants_r2=[25 for _ in range(15)],
        vanish_count=1,
        extra_new_r2=1,
    )
    _seed_snapshots(db_path, null_rows + real_rows)

    board = build_hot_leaderboard(["ipad 9 64g", "ipad air 5 64g"], db_path=db_path)
    assert board[0].keyword == "ipad air 5 64g"
    degraded = board[1]
    assert degraded.keyword == "ipad 9 64g"
    assert degraded.accumulating is False
    assert degraded.want_data_missing is True
    assert degraded.want_sample_count == 0
    assert degraded.heat_median is None
    assert degraded.hot_item_ratio is None
    assert degraded.growth_per_day is None
    assert degraded.growing_item_ratio is None
    # Max possible degraded score without heat/growth is 25.0 (new_listing 15 + vanish 10)
    assert degraded.hot_score is not None and degraded.hot_score <= 25.0


def test_hot_but_unprofitable_verdict_linkage(tmp_path):
    db_path = str(tmp_path / "unprofitable.db")
    base = datetime(2026, 12, 20, 8, 0, 0)

    # All items from the same dealer -> retail_seller_ratio drops below threshold -> SKIP verdict
    dealer_hot_rows = _build_two_run_rows(
        "ps5 光驱版",
        base_time=base,
        gap_hours=24.0,
        prices=[2600 + i * 10 for i in range(16)],
        wants_r1=[25 for _ in range(16)],
        wants_r2=[45 for _ in range(16)],
        same_seller=True,
    )
    _seed_snapshots(db_path, dealer_hot_rows)

    board = build_hot_leaderboard(["ps5 光驱版"], db_path=db_path)
    assert len(board) == 1
    entry = board[0]
    assert entry.accumulating is False
    assert entry.report.verdict == "SKIP"
    assert entry.hot_unprofitable is True
    assert entry.profit_warning is not None and "热但不赚钱" in entry.profit_warning

    # Direct single-metric helper also works without error
    single = compute_keyword_hot_metrics("ps5 光驱版", db_path=db_path)
    assert single.heat_median == 45.0
    assert single.growth_per_day == 20.0
