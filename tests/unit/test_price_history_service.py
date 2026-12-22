import sqlite3

from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.infrastructure.persistence.sqlite_connection import init_schema
from src.services.arbitrage_service import load_sampling_snapshots
from src.services.price_history_service import (
    build_item_price_context,
    build_price_history_insights,
    load_price_snapshots,
    parse_want_count,
    record_market_snapshots,
)


def test_parse_want_count_variants():
    assert parse_want_count(0) == 0
    assert parse_want_count(12) == 12
    assert parse_want_count(12.6) == 13
    assert parse_want_count("12人想要") == 12
    assert parse_want_count("0人想要") == 0
    assert parse_want_count("1,234人想要") == 1234
    assert parse_want_count("100+") == 100
    assert parse_want_count("1.2万") == 12000
    assert parse_want_count("1.2万人想要") == 12000
    assert parse_want_count("已有 25 人想要") == 25
    assert parse_want_count("NaN") is None
    assert parse_want_count("nan") is None
    assert parse_want_count("暂无") is None
    assert parse_want_count("-") is None
    assert parse_want_count("") is None
    assert parse_want_count(None) is None
    assert parse_want_count(True) is None
    assert parse_want_count(False) is None
    assert parse_want_count(-5) is None
    assert parse_want_count("-5") is None
    assert parse_want_count(float("nan")) is None
    assert parse_want_count(float("inf")) is None


def test_record_market_snapshots_and_build_price_history_insights(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seen_item_ids = set()

    run1_items = [
        {
            "商品ID": "1001",
            "商品标题": "Sony A7M4 单机",
            "当前售价": "¥10000",
            "“想要”人数": "18人想要",
            "商品标签": ["验货宝"],
            "发货地区": "上海",
            "卖家昵称": "卖家A",
            "商品链接": "https://www.goofish.com/item?id=1001",
            "发布时间": "2026-01-01 09:00",
        },
        {
            "商品ID": "1002",
            "商品标题": "Sony A7M4 套机",
            "当前售价": "¥12000",
            "“想要”人数": "NaN",
            "商品标签": ["包邮"],
            "发货地区": "杭州",
            "卖家昵称": "卖家B",
            "商品链接": "https://www.goofish.com/item?id=1002",
            "发布时间": "2026-01-01 10:00",
        },
    ]
    run2_items = [
        {
            "商品ID": "1001",
            "商品标题": "Sony A7M4 单机",
            "当前售价": "¥9500",
            "“想要”人数": "1.2万",
            "商品标签": ["验货宝"],
            "发货地区": "上海",
            "卖家昵称": "卖家A",
            "商品链接": "https://www.goofish.com/item?id=1001",
            "发布时间": "2026-01-02 09:00",
        },
        {
            "商品ID": "1003",
            "商品标题": "Sony A7M4 全套",
            "当前售价": "¥13000",
            "商品标签": ["同城"],
            "发货地区": "南京",
            "卖家昵称": "卖家C",
            "商品链接": "https://www.goofish.com/item?id=1003",
            "发布时间": "2026-01-02 11:00",
        },
    ]

    inserted_run1 = record_market_snapshots(
        keyword="sony a7m4",
        task_name="Sony A7M4 监控",
        items=run1_items,
        run_id="run-1",
        snapshot_time="2026-01-01T12:00:00",
        seen_item_ids=seen_item_ids,
    )
    assert len(inserted_run1) == 2
    assert inserted_run1[0]["want_count"] == 18
    assert inserted_run1[1]["want_count"] is None

    inserted_run2 = record_market_snapshots(
        keyword="sony a7m4",
        task_name="Sony A7M4 监控",
        items=run2_items,
        run_id="run-2",
        snapshot_time="2026-01-02T12:00:00",
        seen_item_ids=set(),
    )
    assert len(inserted_run2) == 2
    assert inserted_run2[0]["want_count"] == 12000
    assert inserted_run2[1]["want_count"] is None

    snapshots = load_price_snapshots("sony a7m4")
    assert len(snapshots) == 4
    assert [s["want_count"] for s in snapshots] == [18, None, 12000, None]

    insights = build_price_history_insights("sony a7m4")
    assert insights["market_summary"]["sample_count"] == 2
    assert insights["market_summary"]["avg_price"] == 11250.0
    assert insights["market_summary"]["min_price"] == 9500.0
    assert insights["history_summary"]["unique_items"] == 3
    assert len(insights["daily_trend"]) == 2
    assert insights["daily_trend"][0]["day"] == "2026-01-01"
    assert insights["daily_trend"][1]["day"] == "2026-01-02"

    item_context = build_item_price_context(
        snapshots,
        item_id="1001",
        current_price=9500.0,
    )
    assert item_context["observation_count"] == 2
    assert item_context["min_price"] == 9500.0
    assert item_context["max_price"] == 10000.0
    assert item_context["price_change_amount"] == -500.0
    assert item_context["deal_label"] == "高性价比"


def test_legacy_price_snapshots_migration_preserves_data(tmp_path):
    db_file = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            """
            CREATE TABLE price_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keyword_slug TEXT NOT NULL,
                keyword TEXT NOT NULL,
                task_name TEXT NOT NULL,
                snapshot_time TEXT NOT NULL,
                snapshot_day TEXT NOT NULL,
                run_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                title TEXT,
                price REAL NOT NULL,
                price_display TEXT,
                tags_json TEXT NOT NULL,
                region TEXT,
                seller TEXT,
                publish_time TEXT,
                link TEXT,
                UNIQUE(keyword_slug, run_id, item_id)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO price_snapshots (
                keyword_slug, keyword, task_name, snapshot_time, snapshot_day,
                run_id, item_id, title, price, price_display, tags_json, region,
                seller, publish_time, link
            ) VALUES (
                'iphone_se3_128g', 'iphone se3 128g', '[行情采样] iphone se3 128g',
                '2026-12-20T10:00:00', '2026-12-20', 'legacy-run', 'legacy-1',
                'iphone se3 128g 个人自用', 1200.0, '¥1200', '[]', '上海',
                '个人卖家', '2026-12-20 09:00', 'https://www.goofish.com/item?id=legacy-1'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    # Run bootstrap twice to ensure idempotent migration
    bootstrap_sqlite_storage(db_file, legacy_config_file=None)
    bootstrap_sqlite_storage(db_file, legacy_config_file=None)

    conn = sqlite3.connect(db_file)
    try:
        init_schema(conn)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(price_snapshots)").fetchall()]
        assert "want_count" in cols
        row = conn.execute(
            "SELECT item_id, price, want_count FROM price_snapshots WHERE item_id = 'legacy-1'"
        ).fetchone()
        assert row == ("legacy-1", 1200.0, None)
    finally:
        conn.close()

    snaps, source = load_sampling_snapshots("iphone se3 128g", db_path=db_file)
    assert source == "sampling"
    assert len(snaps) == 1
    assert snaps[0]["item_id"] == "legacy-1"
    assert snaps[0]["want_count"] is None
