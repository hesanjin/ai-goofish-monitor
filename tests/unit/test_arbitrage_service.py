"""
实物标准品行情清洗、分位数定价与急出降价识别单元测试（100% 离线临时 SQLite）。
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import pytest

from src.core.cron_utils import validate_cron_expression
from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.infrastructure.persistence.sqlite_connection import sqlite_connection
from src.infrastructure.persistence.storage_names import (
    build_result_filename,
    normalize_keyword_slug,
)
from src.services.arbitrage_service import (
    ArbitrageConfig,
    SAMPLING_SILENT_RULE,
    analyze_keyword_arbitrage,
    build_arbitrage_leaderboard,
    build_sampling_task_create,
    build_snipe_task_create,
    build_staggered_sampling_cron,
    build_staggered_snipe_cron,
    clean_market_items,
    get_latest_sampling_time,
    write_snipe_criteria_file,
)


def _insert_snapshots(db_path: str, rows: list[dict]) -> None:
    bootstrap_sqlite_storage(db_path)
    with sqlite_connection(db_path) as conn:
        for row in rows:
            keyword = row["keyword"]
            conn.execute(
                """
                INSERT OR REPLACE INTO price_snapshots (
                    keyword_slug, keyword, task_name, snapshot_time, snapshot_day,
                    run_id, item_id, title, price, price_display, tags_json,
                    region, seller, publish_time, link
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalize_keyword_slug(keyword),
                    keyword,
                    row["task_name"],
                    row["snapshot_time"],
                    row["snapshot_time"][:10],
                    row["run_id"],
                    row["item_id"],
                    row["title"],
                    row["price"],
                    f"¥{row['price']}",
                    json.dumps(row.get("tags") or [], ensure_ascii=False),
                    row.get("region", "上海"),
                    row.get("seller", ""),
                    row.get("publish_time", "2026-12-20 12:00"),
                    row.get("link", f"https://www.goofish.com/item?id={row['item_id']}"),
                ),
            )
        conn.commit()


def test_clean_market_items_filters_noise_and_exempts_keyword_terms():
    # 搜索词本身含 "壳" 时应自动豁免 "壳"，但仍剔除故障词/非售词/引流低价
    items = [
        {"item_id": "1", "title": "iPhone SE3 原装硅胶壳 99新", "price": 120, "seller": "u1"},
        {"item_id": "2", "title": "iPhone SE3 原装壳 轻微使用", "price": 115, "seller": "u2"},
        {"item_id": "3", "title": "iPhone SE3 原装壳 全新未拆", "price": 130, "seller": "u3"},
        {"item_id": "4", "title": "iPhone SE3 原装壳 自用", "price": 125, "seller": "u4"},
        {"item_id": "5", "title": "iPhone SE3 壳 1元引流勿拍", "price": 1, "seller": "u5"},
        {"item_id": "6", "title": "iPhone SE3 壳 回收高价收", "price": 120, "seller": "u6"},
    ]
    valid, rejected = clean_market_items(
        items,
        keyword="iPhone SE3 壳",
        config=ArbitrageConfig(),
    )
    assert len(valid) == 4
    assert {r.item_id for r in rejected} == {"5", "6"}


def test_clean_market_items_keeps_negated_defects_and_gift_accessories():
    items = [
        {
            "item_id": "good1",
            "title": "国行无锁 iPhone SE3 128G 无进水无扩容无拆机 无隐藏ID 非卡贴机 完美主义者勿拍 箱说全 送手机壳钢化膜 回收勿扰",
            "price": 1280,
            "seller": "u1",
        },
        {
            "item_id": "good2",
            "title": "个人自用 iPhone SE3 128G 无任何暗病 没有配置锁 不是卡贴机 带原装充电线",
            "price": 1300,
            "seller": "u2",
        },
        {
            "item_id": "good3",
            "title": "外版无锁 iPhone SE3 128G 不需要卡贴 无需卡贴 绝非监管机 并非有锁 拒绝妖机",
            "price": 1260,
            "seller": "u7",
        },
        {
            "item_id": "bad_defect",
            "title": "iPhone SE3 128G 进水修过 屏幕漏液",
            "price": 700,
            "seller": "u3",
        },
        {
            "item_id": "bad_acc",
            "title": "iPhone SE3 钢化膜防摔手机壳包邮",
            "price": 25,
            "seller": "u4",
        },
        {
            "item_id": "bad_recycle",
            "title": "长期回收 iPhone SE3 闲置变现",
            "price": 1200,
            "seller": "u5",
        },
        {
            "item_id": "bad_mdm",
            "title": "iPhone SE3 标价64g配置锁原机",
            "price": 660,
            "seller": "u6",
        },
        {
            "item_id": "bad_supervised",
            "title": "iPhone SE3 128G 外版 监管机 带锁便宜出",
            "price": 599,
            "seller": "u8",
        },
    ]
    valid, rejected = clean_market_items(
        items,
        keyword="iphone se3",
        config=ArbitrageConfig(),
    )
    assert {i["item_id"] for i in valid} == {"good1", "good2", "good3"}
    assert {r.item_id for r in rejected} == {
        "bad_defect",
        "bad_acc",
        "bad_recycle",
        "bad_mdm",
        "bad_supervised",
    }


def test_clean_market_items_filters_dealers_and_multi_spec_bait(tmp_path: Path):
    items = [
        {
            "item_id": "personal_ok",
            "title": "苹果iPhone SE3 红色 128G 无锁全网通5G 个人自用成色好",
            "price": 820,
            "seller": "上山落草",
        },
        {
            "item_id": "personal_pickup_store",
            "title": "去年实体店买的 iPhone SE3 128G 外版无锁 个人自用支持同城自提",
            "price": 830,
            "seller": "普通个人卖家",
        },
        {
            "item_id": "dealer_name_1",
            "title": "出原装的苹果se3 内存128g外版无锁 支持esim",
            "price": 399,
            "seller": "矢量科技",
        },
        {
            "item_id": "dealer_name_2",
            "title": "苹果SE3 纯无锁 iPhone se3 128G 外版美版日版",
            "price": 485,
            "seller": "渤海数码",
        },
        {
            "item_id": "dealer_title_batch",
            "title": "批量出苹果 SE3 128G 红色 外版无锁 不需要卡贴",
            "price": 769,
            "seller": "普通昵称A",
        },
        {
            "item_id": "dealer_multi_unit",
            "title": "苹果se三代128G，128的一共有2台，外版无锁",
            "price": 499,
            "seller": "普通昵称B",
        },
        {
            "item_id": "multi_spec_bait",
            "title": "iPhone SE3 64G，128G 性能之王 外版无锁",
            "price": 526,
            "seller": "普通昵称C",
        },
        {
            "item_id": "wrong_capacity",
            "title": "个人自用 iPhone SE3 64G 外版无锁",
            "price": 550,
            "seller": "普通昵称D",
        },
    ]

    valid, rejected = clean_market_items(
        items,
        keyword="iphone se3 128g 外版 无锁",
        config=ArbitrageConfig(),
    )
    assert {i["item_id"] for i in valid} == {"personal_ok", "personal_pickup_store"}
    reasons = {r.item_id: r.reason for r in rejected}
    assert reasons["dealer_name_1"].startswith("疑似商家:昵称(")
    assert reasons["dealer_name_2"].startswith("疑似商家:昵称(")
    assert reasons["dealer_title_batch"].startswith("疑似商家:话术(")
    assert reasons["dealer_multi_unit"].startswith("疑似商家:多台(")
    assert reasons["multi_spec_bait"] == "多规格引流:64G/128G"
    assert reasons["wrong_capacity"] == "规格不符:64G(非128G)"

    # 商家占比较高（10 个人 + 10 商家 -> 散户占比 50% < 60%）应直接判 SKIP，而非误判 WATCH 或 GO
    db_path = str(tmp_path / "dealer_dominance.sqlite3")
    rows = []
    for idx in range(10):
        rows.append(
            {
                "keyword": "iphone se3 128g",
                "task_name": "[行情采样] iphone se3 128g",
                "snapshot_time": "2026-12-20T09:00:00",
                "run_id": "r1",
                "item_id": f"p_{idx}",
                "title": f"个人自用 iPhone SE3 128G 国行无锁 #{idx}",
                "price": 850 + idx * 10,
                "seller": f"个人卖家_{idx}",
            }
        )
    for idx in range(10):
        rows.append(
            {
                "keyword": "iphone se3 128g",
                "task_name": "[行情采样] iphone se3 128g",
                "snapshot_time": "2026-12-20T09:00:00",
                "run_id": "r1",
                "item_id": f"d_{idx}",
                "title": f"iPhone SE3 128G 外版无锁 成色好 #{idx}",
                "price": 450 + idx * 10,
                "seller": f"测试数码_{idx}",
            }
        )
    _insert_snapshots(db_path, rows)

    report = analyze_keyword_arbitrage("iphone se3 128g", db_path=db_path)
    assert report.verdict == "SKIP"
    assert "职业贩子控盘较重" in report.verdict_reason
    assert report.valid_item_count == 10
    assert report.dealer_seller_count == 10
    assert report.retail_seller_ratio == 0.5
    # 锚点 P40 仅由纯个人样本计算，不受 450~540 商家低价贴拉偏
    assert report.p40 is not None and report.p40 >= 850


def test_analyze_keyword_isolates_sampling_snapshots_and_detects_go_and_drops(tmp_path: Path):
    db_path = str(tmp_path / "test.sqlite3")
    keyword = "iphone se3 128g"

    sampling_rows = []
    # 16 条干净个人在售（价格 1150 ~ 1450），全部由独立个人卖家挂出
    prices = [
        1150, 1180, 1200, 1220, 1240, 1260, 1280, 1300,
        1310, 1320, 1340, 1360, 1380, 1400, 1420, 1450,
    ]
    for idx, price in enumerate(prices, start=1):
        sampling_rows.append(
            {
                "keyword": keyword,
                "task_name": f"[行情采样] {keyword}",
                "snapshot_time": "2026-12-20T09:00:00",
                "run_id": "run_1",
                "item_id": f"clean_{idx}",
                "title": f"国行 iPhone SE3 128G 个人自用成色好 #{idx}",
                "price": price,
                "seller": f"personal_seller_{idx}",
                "publish_time": "2026-12-20 08:00" if idx <= 8 else "2026-12-15 10:00",
            }
        )

    # 混入脏数据：手机壳、有锁机、1元引流、天价占位贴
    sampling_rows.extend(
        [
            {
                "keyword": keyword,
                "task_name": f"[行情采样] {keyword}",
                "snapshot_time": "2026-12-20T09:00:00",
                "run_id": "run_1",
                "item_id": "noise_case",
                "title": "iPhone SE3 钢化膜手机壳包邮",
                "price": 19,
                "seller": "case_shop",
            },
            {
                "keyword": keyword,
                "task_name": f"[行情采样] {keyword}",
                "snapshot_time": "2026-12-20T09:00:00",
                "run_id": "run_1",
                "item_id": "noise_locked",
                "title": "美版有锁卡贴 iPhone SE3 128G",
                "price": 780,
                "seller": "lock_dealer",
            },
            {
                "keyword": keyword,
                "task_name": f"[行情采样] {keyword}",
                "snapshot_time": "2026-12-20T09:00:00",
                "run_id": "run_1",
                "item_id": "noise_bait",
                "title": "iPhone SE3 128G 咨询询价",
                "price": 1,
                "seller": "bait_user",
            },
            {
                "keyword": keyword,
                "task_name": f"[行情采样] {keyword}",
                "snapshot_time": "2026-12-20T09:00:00",
                "run_id": "run_1",
                "item_id": "noise_high",
                "title": "iPhone SE3 128G 传家宝收藏",
                "price": 9999,
                "seller": "troll_user",
            },
        ]
    )

    # 第二轮采样：clean_10 从 1320 主动降价到 1160（跌幅 12.1%，且 <= P40），应被识别为急出抄底单
    sampling_rows.append(
        {
            "keyword": keyword,
            "task_name": f"[行情采样] {keyword}",
            "snapshot_time": "2026-12-20T21:00:00",
            "run_id": "run_2",
            "item_id": "clean_10",
            "title": "国行 iPhone SE3 128G 个人自用成色好 #10 急出降价",
            "price": 1160,
            "seller": "personal_seller_10",
            "publish_time": "2026-12-20 08:00",
        }
    )

    # 混入一组限价蹲货快照（全部 <= 900），必须被彻底隔离，不得拉低 P40
    for idx in range(1, 20):
        sampling_rows.append(
            {
                "keyword": keyword,
                "task_name": f"[蹲货狙击] {keyword}",
                "snapshot_time": "2026-12-20T21:30:00",
                "run_id": "snipe_run_1",
                "item_id": f"snipe_{idx}",
                "title": f"iPhone SE3 128G 低价 #{idx}",
                "price": 800,
                "seller": f"snipe_s_{idx}",
            }
        )

    _insert_snapshots(db_path, sampling_rows)

    report = analyze_keyword_arbitrage(keyword, db_path=db_path)

    assert report.snapshot_source == "sampling"
    assert report.valid_item_count == 16
    assert report.rejected_count == 4
    assert report.p25 is not None
    assert report.p40 is not None and 1200 <= report.p40 <= 1320
    assert report.retail_seller_ratio == 1.0
    assert report.verdict == "GO"
    assert report.recommended_min_price is not None
    assert report.recommended_max_price is not None
    assert report.recommended_min_price >= math.floor(report.p25 * 0.65)
    assert report.recommended_min_price < report.recommended_max_price < report.p40
    assert report.estimated_net_profit is not None and report.estimated_net_profit >= 80
    assert len(report.urgent_drops) == 1
    assert report.urgent_drops[0].item_id == "clean_10"
    assert report.urgent_drops[0].current_price == 1160
    assert get_latest_sampling_time(keyword, db_path=db_path) is not None


def test_mixed_sku_circuit_breaker_and_dealer_skip(tmp_path: Path):
    db_path = str(tmp_path / "mixed.sqlite3")

    # 1) 多规格混杂词：低配 1000 与高配 2600 混杂 -> (P75 - P25) / P50 > 0.45 -> MIXED_SKU
    mixed_rows = []
    for idx in range(8):
        mixed_rows.append(
            {
                "keyword": "mac mini m2",
                "task_name": "[行情采样] mac mini m2",
                "snapshot_time": "2026-12-20T09:00:00",
                "run_id": "r1",
                "item_id": f"m_lo_{idx}",
                "title": f"Mac mini M2 8G 256G 自用 {idx}",
                "price": 1700 + idx * 10,
                "seller": f"ms_lo_{idx}",
            }
        )
        mixed_rows.append(
            {
                "keyword": "mac mini m2",
                "task_name": "[行情采样] mac mini m2",
                "snapshot_time": "2026-12-20T09:00:00",
                "run_id": "r1",
                "item_id": f"m_hi_{idx}",
                "title": f"Mac mini M2 Pro 16G 512G 自用 {idx}",
                "price": 3400 + idx * 10,
                "seller": f"ms_hi_{idx}",
            }
        )

    # 2) 职业贩子霸屏词：16 条全由 3 个贩子挂出 -> retail_seller_ratio = 3/16 = 0.1875 -> SKIP
    dealer_rows = [
        {
            "keyword": "iphone 13 128g",
            "task_name": "[行情采样] iphone 13 128g",
            "snapshot_time": "2026-12-20T09:00:00",
            "run_id": "r1",
            "item_id": f"d_{idx}",
            "title": f"国行 iPhone 13 128G 现货 {idx}",
            "price": 2100 + idx * 10,
            "seller": f"big_dealer_{idx % 3}",
        }
        for idx in range(16)
    ]

    _insert_snapshots(db_path, mixed_rows + dealer_rows)

    mixed_report = analyze_keyword_arbitrage("mac mini m2", db_path=db_path)
    dealer_report = analyze_keyword_arbitrage("iphone 13 128g", db_path=db_path)

    assert mixed_report.verdict == "MIXED_SKU"
    assert dealer_report.verdict == "SKIP"
    assert dealer_report.dealer_seller_count == 3

    board = build_arbitrage_leaderboard(db_path=db_path)
    assert [r.keyword for r in board] == ["mac mini m2", "iphone 13 128g"]


def test_custom_result_blacklist_rules_are_applied(tmp_path: Path):
    db_path = str(tmp_path / "bl.sqlite3")
    keyword = "switch oled"
    rows = [
        {
            "keyword": keyword,
            "task_name": f"[行情采样] {keyword}",
            "snapshot_time": "2026-12-20T09:00:00",
            "run_id": "r1",
            "item_id": "s1",
            "title": "Switch OLED 单平板 无手柄",
            "price": 850,
            "seller": "u1",
        },
        {
            "keyword": keyword,
            "task_name": f"[行情采样] {keyword}",
            "snapshot_time": "2026-12-20T09:00:00",
            "run_id": "r1",
            "item_id": "s2",
            "title": "Switch OLED 日版全套箱说全",
            "price": 1350,
            "seller": "u2",
        },
    ]
    _insert_snapshots(db_path, rows)
    with sqlite_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO result_blacklist_rules (result_filename, blacklist_keywords_json, updated_at)
            VALUES (?, ?, ?)
            """,
            (
                build_result_filename(keyword),
                json.dumps(["单平板"], ensure_ascii=False),
                "2026-12-20T09:00:00",
            ),
        )
        conn.commit()

    report = analyze_keyword_arbitrage(keyword, db_path=db_path)
    assert report.valid_item_count == 1
    assert report.rejected_count == 1
    assert "单平板" in report.rejected_items[0].reason


def test_empty_and_equal_price_edge_cases(tmp_path: Path):
    db_path = str(tmp_path / "edge.sqlite3")
    empty_report = analyze_keyword_arbitrage("not_exist_kw", db_path=db_path)
    assert empty_report.verdict == "WATCH"
    assert empty_report.valid_item_count == 0

    # 所有价格完全相等（IQR == 0）且发布时间异常，不应触发除零或解析崩溃
    equal_rows = [
        {
            "keyword": "equal_sku",
            "task_name": "[行情采样] equal_sku",
            "snapshot_time": "2026-12-20T09:00:00",
            "run_id": "r1",
            "item_id": f"e_{i}",
            "title": f"标准单品 equal_sku #{i}",
            "price": 1000,
            "seller": f"u_{i}",
            "publish_time": "未知时间",
        }
        for i in range(16)
    ]
    _insert_snapshots(db_path, equal_rows)
    eq_report = analyze_keyword_arbitrage("equal_sku", db_path=db_path)
    assert eq_report.verdict == "GO"
    assert eq_report.dispersion_ratio == 0.0
    assert eq_report.fresh_24h_ratio is None


def test_staggered_crons_never_collide_and_enforce_anti_ban_bounds():
    # 采样任务批量错峰（6个词都不撞同一分钟，含跨小时顺延）
    sampling_crons = [build_staggered_sampling_cron(i) for i in range(6)]
    assert len(set(sampling_crons)) == 6
    for expr in sampling_crons:
        assert validate_cron_expression(expr) == expr
    assert sampling_crons[0] == "5 9,21 * * *"
    assert sampling_crons[5] == "5 10,22 * * *"

    # 蹲货任务低差异错峰（前 4 个任务彼此至少间隔 5 分钟，仅在 8-23 点运行）
    snipe_crons = [build_staggered_snipe_cron(i, interval_minutes=20) for i in range(4)]
    assert snipe_crons == [
        "0,20,40 8-23 * * *",
        "10,30,50 8-23 * * *",
        "5,25,45 8-23 * * *",
        "15,35,55 8-23 * * *",
    ]
    for expr in snipe_crons:
        assert validate_cron_expression(expr) == expr

    # 高频危险参数（<15分钟）必须拒绝
    with pytest.raises(ValueError, match="防风控"):
        build_staggered_snipe_cron(0, interval_minutes=5)


def test_sampling_and_snipe_task_builders_and_prompt_generation(tmp_path: Path):
    # 1) 构造采样任务（固定账号 vs 自动策略）
    sample_fixed = build_sampling_task_create(
        "iphone se3 128g",
        slot_index=1,
        account_state_file="state/account_1.json",
    )
    assert sample_fixed.task_name == "[行情采样] iphone se3 128g"
    assert sample_fixed.decision_mode == "keyword"
    assert sample_fixed.keyword_rules == [SAMPLING_SILENT_RULE]
    assert sample_fixed.free_shipping is False
    assert sample_fixed.personal_only is False
    assert sample_fixed.max_pages == 2
    assert sample_fixed.account_strategy == "fixed"
    assert sample_fixed.min_price is None and sample_fixed.max_price is None

    sample_auto = build_sampling_task_create("iphone se3 128g", slot_index=0)
    assert sample_auto.account_strategy == "auto"

    # 2) 构造真实 GO 报告并生成确定性 criteria + 蹲货任务
    db_path = str(tmp_path / "promote.sqlite3")
    rows = [
        {
            "keyword": "iphone se3 128g",
            "task_name": "[行情采样] iphone se3 128g",
            "snapshot_time": "2026-12-20T09:00:00",
            "run_id": "r1",
            "item_id": f"p_{i}",
            "title": f"国行 iPhone SE3 128G 个人自用 #{i}",
            "price": 1200 + i * 15,
            "seller": f"user_{i}",
        }
        for i in range(16)
    ]
    _insert_snapshots(db_path, rows)
    report = analyze_keyword_arbitrage("iphone se3 128g", db_path=db_path)
    assert report.verdict == "GO"

    prompts_dir = tmp_path / "prompts"
    criteria_path = write_snipe_criteria_file(report, prompts_dir=str(prompts_dir))
    criteria_text = Path(criteria_path).read_text(encoding="utf-8")

    # 校验与 base_prompt.txt 拼接后满足 spider_v2.py 规则（无残留占位符、长度合规）
    base_prompt = Path("prompts/base_prompt.txt").read_text(encoding="utf-8")
    merged = base_prompt.replace("{{CRITERIA_SECTION}}", criteria_text)
    assert "{{CRITERIA_SECTION}}" not in merged
    assert len(merged) > 500
    assert "防止截断误判原则" in criteria_text
    assert f"¥{report.p40:.0f}" in criteria_text

    snipe_task = build_snipe_task_create(
        report,
        criteria_file=criteria_path,
        slot_index=2,
        account_state_file="state/account_1.json",
    )
    assert snipe_task.task_name == "[蹲货狙击] iphone se3 128g"
    assert snipe_task.decision_mode == "ai"
    assert snipe_task.analyze_images is False
    assert snipe_task.free_shipping is False
    assert snipe_task.personal_only is True
    assert snipe_task.new_publish_option == "最新"
    assert snipe_task.max_pages == 1
    assert snipe_task.account_strategy == "fixed"
    assert snipe_task.max_price == str(report.recommended_max_price)

    # 3) 非 GO 词默认拒绝晋升
    empty_report = analyze_keyword_arbitrage("missing_kw", db_path=db_path)
    with pytest.raises(ValueError, match="不满足直接转蹲货门槛"):
        build_snipe_task_create(empty_report, criteria_file=criteria_path)


def test_valid_items_top20_cooldown_and_keyword_merge(tmp_path):
    from datetime import datetime, timedelta

    from src.services.arbitrage_service import (
        get_sampling_cooldown_remaining_minutes,
        list_arbitrage_keywords,
    )

    db_path = str(tmp_path / "web_helpers.sqlite3")
    base_time = datetime(2026, 12, 20, 10, 0, 0)
    rows = [
        {
            "keyword": "iphone se3 128g",
            "task_name": "[行情采样] iphone se3 128g",
            "snapshot_time": base_time.isoformat(),
            "run_id": "r1",
            "item_id": f"v_{i}",
            "title": f"国行 iPhone SE3 128G 个人自用 #{i}",
            "price": 1500 - i * 10,
            "seller": f"user_{i}",
        }
        for i in range(25)
    ]
    _insert_snapshots(db_path, rows)

    report = analyze_keyword_arbitrage("iphone se3 128g", db_path=db_path)
    assert report.valid_item_count == 25
    assert len(report.valid_items) == 20
    assert [item.price for item in report.valid_items] == sorted(
        item.price for item in report.valid_items
    )
    assert report.valid_items[0].price == 1260.0

    # 10 分钟后剩余 20 分钟；35 分钟后冷却结束返回 0
    assert (
        get_sampling_cooldown_remaining_minutes(
            "iphone se3 128g",
            cooldown_minutes=30,
            db_path=db_path,
            now=base_time + timedelta(minutes=10),
        )
        == 20
    )
    assert (
        get_sampling_cooldown_remaining_minutes(
            "iphone se3 128g",
            cooldown_minutes=30,
            db_path=db_path,
            now=base_time + timedelta(minutes=35),
        )
        == 0
    )

    # 合并刚 seed 的采样任务词与已有快照词，并按 slug 去重
    merged = list_arbitrage_keywords(
        tasks=[
            {"task_name": "[行情采样] switch oled", "keyword": "switch oled"},
            {"task_name": "[行情采样] iPhone SE3 128G", "keyword": "iPhone SE3 128G"},
            {"task_name": "[蹲货狙击] macbook m1", "keyword": "macbook m1"},
        ],
        db_path=db_path,
    )
    assert merged == ["switch oled", "iPhone SE3 128G"]
