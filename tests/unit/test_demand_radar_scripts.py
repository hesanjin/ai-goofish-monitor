import csv
import subprocess
import sys
from pathlib import Path

from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.infrastructure.persistence.sqlite_connection import sqlite_connection
from src.services.price_history_service import normalize_keyword_slug

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPORT_SCRIPT = REPO_ROOT / "scripts" / "export_demand_radar_samples.py"
ANALYZE_SCRIPT = REPO_ROOT / "scripts" / "analyze_demand_radar_samples.py"


def _seed_test_db(db_path: Path) -> None:
    bootstrap_sqlite_storage(str(db_path), legacy_config_file=None)
    rows = []

    def add(day, ts, run_id, item_id, title, price, seller, want):
        rows.append(
            (
                ts,
                day,
                run_id,
                "[行情采样] switch oled",
                "switch oled",
                normalize_keyword_slug("switch oled"),
                item_id,
                title,
                price,
                f"¥{price:.0f}",
                "[]",
                "上海",
                seller,
                "1小时前发布",
                f"https://www.goofish.com/item?id={item_id}",
                want,
            )
        )

    # 12-29 旧样本（必须被窗口过滤掉）
    add("2026-12-29", "2026-12-29T10:00:00", "run-old", "old-1", "switch oled 国行", 1300.0, "老张", 5)

    # 12-30 早窗：5 条正常 + 1 条商家 + 1 条后续掉榜
    for i in range(1, 6):
        add("2026-12-30", "2026-12-30T09:18:00", "run-1", f"p-{i}", f"switch oled 日版 全原无修 {i}", 1200.0 + i * 50, f"个人卖家{i}", 8 + i)
    add("2026-12-30", "2026-12-30T09:18:00", "run-1", "v-1", "switch oled 白色 自用出", 1280.0, "急出小王", 20)
    add("2026-12-30", "2026-12-30T09:18:00", "run-1", "d-1", "switch oled 现货多台 批发", 1250.0, "数码回收店", 3)

    # 12-31 早窗：v-1 消失（成为个人掉榜），其他仍在
    for i in range(1, 6):
        add("2026-12-31", "2026-12-31T09:18:00", "run-2", f"p-{i}", f"switch oled 日版 全原无修 {i}", 1200.0 + i * 50, f"个人卖家{i}", 10 + i)
    add("2026-12-31", "2026-12-31T09:18:00", "run-2", "d-1", "switch oled 现货多台 批发", 1250.0, "数码回收店", 4)

    with sqlite_connection(str(db_path)) as conn:
        conn.executemany(
            """
            INSERT INTO price_snapshots (
                snapshot_time, snapshot_day, run_id, task_name, keyword, keyword_slug,
                item_id, title, price, price_display, tags_json, region, seller,
                publish_time, link, want_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()


def test_export_and_analyze_demand_radar_scripts(tmp_path):
    db_path = tmp_path / "app.sqlite3"
    csv_path = tmp_path / "samples.csv"
    report_path = tmp_path / "report.md"
    _seed_test_db(db_path)

    export_res = subprocess.run(
        [
            sys.executable,
            str(EXPORT_SCRIPT),
            "--db",
            str(db_path),
            "--out",
            str(csv_path),
            "--keywords",
            "switch oled",
            "--start-day",
            "2026-12-30",
            "--end-day",
            "2026-12-31",
            "--seed",
            "42",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "个人掉榜=1(抽1)" in export_res.stdout
    assert "旧样本" not in export_res.stdout

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        exported_rows = list(csv.DictReader(fh))

    item_ids = {r["item_id"] for r in exported_rows}
    assert "old-1" not in item_ids
    assert "v-1" in item_ids
    assert "d-1" in item_ids

    # 检查 vanished 行和 kept 行上的重复提示
    vanished_rows = [r for r in exported_rows if r["sample_group"] == "vanished"]
    assert len(vanished_rows) == 1
    assert vanished_rows[0]["item_id"] == "v-1"
    kept_v1 = [r for r in exported_rows if r["sample_group"] == "kept" and r["item_id"] == "v-1"]
    assert kept_v1 and "同item_id见 vanished" in kept_v1[0]["duplicate_hint"]

    # 检查商家被正确标记
    rej_rows = [r for r in exported_rows if r["sample_group"] == "rejected"]
    assert len(rej_rows) == 1
    assert rej_rows[0]["clean_is_dealer"] == "1"

    # 仅在 vanished 行填写 v-1 的标注，验证 analyze 会自动同步到重复的 kept 行
    for r in exported_rows:
        if r["item_id"] == "v-1" and r["sample_group"] == "vanished":
            r["seller_label"] = "个人"
            r["condition"] = "全原无修"
            r["price_type"] = "实价"
            r["delist_check"] = "已卖出"
        elif r["item_id"].startswith("p-"):
            r["seller_label"] = "个人"
            r["condition"] = "全原无修"
            r["price_type"] = "实价"
        elif r["item_id"] == "d-1":
            r["seller_label"] = "商家"
            r["condition"] = "全原无修"
            r["price_type"] = "实价"

    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(exported_rows[0].keys()))
        writer.writeheader()
        writer.writerows(exported_rows)

    analyze_res = subprocess.run(
        [
            sys.executable,
            str(ANALYZE_SCRIPT),
            "--csv",
            str(csv_path),
            "--official-ref",
            "switch oled=1320",
            "--out-md",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert report_path.exists()
    report = report_path.read_text(encoding="utf-8")
    assert "H1 综合判定" in report
    assert "无法判断" in report  # n < 10
    assert "100.0%" in report  # precision/recall & sold ratio
    assert "6/6 (100.0%)" in report  # kept 6 条全为个人（含同步来的 v-1）
    assert "¥1320" in report  # 官方参考价
    assert "¥1280–¥1280 (中位 ¥1280)" in report
    assert "无法判断(n<8)" in report
    assert "switch oled" in analyze_res.stdout


def test_analyze_h1_and_h5_thresholds(tmp_path):
    csv_path = tmp_path / "annotated.csv"
    fieldnames = [
        "sample_group",
        "keyword",
        "item_id",
        "title",
        "price",
        "want_count",
        "seller",
        "link",
        "clean_status",
        "clean_is_dealer",
        "clean_reason",
        "prev_run_time",
        "next_run_time",
        "duplicate_hint",
        "seller_label",
        "condition",
        "price_type",
        "seller_reputation",
        "delist_check",
        "note",
    ]
    rows = []
    # 两个词满足个人中位显著高于商家（n=12 vs n=12）
    for kw in ("iphone se3 64g", "switch oled"):
        for i in range(12):
            rows.append(
                {
                    "sample_group": "kept",
                    "keyword": kw,
                    "item_id": f"{kw}-p-{i}",
                    "price": str(1100 + i * 5),
                    "clean_status": "kept",
                    "clean_is_dealer": "0",
                    "seller_label": "个人",
                    "condition": "全原无修",
                    "price_type": "实价",
                }
            )
            rows.append(
                {
                    "sample_group": "rejected",
                    "keyword": kw,
                    "item_id": f"{kw}-d-{i}",
                    "price": str(950 + i * 5),
                    "clean_status": "rejected",
                    "clean_is_dealer": "1" if i < 6 else "0",  # recall = 50% < 80%
                    "seller_label": "商家",
                    "condition": "全原无修",
                    "price_type": "实价",
                }
            )
        # 10 条掉榜，6 条已卖出 (60% >= 50%)
        for i in range(10):
            rows.append(
                {
                    "sample_group": "vanished",
                    "keyword": kw,
                    "item_id": f"{kw}-v-{i}",
                    "price": str(1000 + i * 10),
                    "clean_status": "kept",
                    "clean_is_dealer": "0",
                    "delist_check": "已卖出" if i < 6 else "仍在售(排位轮换)",
                }
            )

    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fieldnames})

    res = subprocess.run(
        [sys.executable, str(ANALYZE_SCRIPT), "--csv", str(csv_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    out = res.stdout
    assert "**H1 综合判定**：**站得住**" in out
    assert "漏报严重成立" in out
    assert "60.0%" in out
    assert "成交价代理可用" in out
