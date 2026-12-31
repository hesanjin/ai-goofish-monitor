#!/usr/bin/env python3
"""导出 §4.5 需求雷达验证实验的待标注样本 CSV（纯本地读取 SQLite，0 次闲鱼请求）。

用法示例（容器内）：
    docker exec -i ai-goofish-hot-arbitrage-app python3 - < scripts/export_demand_radar_samples.py
或挂载/拉取代码后：
    python3 scripts/export_demand_radar_samples.py \
        --db /app/data/app.sqlite3 \
        --out /app/data/demand_radar_samples_1230_31.csv
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.services.arbitrage_hot_service import _group_runs
from src.services.arbitrage_service import (
    DEALER_REJECTION_PREFIX,
    ArbitrageConfig,
    _dedupe_latest_by_item,
    _load_blacklist_keywords,
    clean_market_items,
    load_sampling_snapshots,
)

DEFAULT_KEYWORDS = ["iphone se3 64g", "switch oled", "索尼 zv-e10"]
CSV_COLUMNS = [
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
    # 以下 6 列供人工核验填写（手机关 Wi-Fi 用 4G/5G 打开链接）
    "seller_label",
    "condition",
    "price_type",
    "seller_reputation",
    "delist_check",
    "note",
]


def _pick_sample(items: list[dict[str, Any]], limit: int, rng: random.Random) -> list[dict[str, Any]]:
    if limit <= 0 or not items:
        return []
    ordered = sorted(items, key=lambda r: str(r.get("item_id") or ""))
    if len(ordered) <= limit:
        return ordered
    return sorted(rng.sample(ordered, limit), key=lambda r: str(r.get("item_id") or ""))


def _filter_by_day(
    snapshots: list[dict[str, Any]],
    start_day: str,
    end_day: str,
) -> list[dict[str, Any]]:
    result = []
    for row in snapshots:
        day = str(row.get("snapshot_day") or str(row.get("snapshot_time") or "")[:10]).strip()
        if start_day and day < start_day:
            continue
        if end_day and day > end_day:
            continue
        result.append(row)
    return result


def build_sample_rows(
    *,
    db_path: str,
    keywords: list[str],
    start_day: str = "2026-12-30",
    end_day: str = "2026-12-31",
    kept_limit: int = 30,
    rejected_limit: int = 10,
    vanished_limit: int = 15,
    seed: int = 42,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 (csv_rows, keyword_summaries)。"""
    cfg = ArbitrageConfig()
    rng = random.Random(seed)
    csv_rows: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []

    for keyword in keywords:
        all_snaps, source = load_sampling_snapshots(keyword, db_path=db_path)
        window_snaps = _filter_by_day(all_snaps, start_day, end_day)
        runs = _group_runs(window_snaps)
        extra_blacklist = _load_blacklist_keywords(keyword, db_path=db_path)

        deduped = _dedupe_latest_by_item(window_snaps)
        kept_all, rejected_all = clean_market_items(
            deduped,
            keyword=keyword,
            config=cfg,
            extra_blacklist=extra_blacklist,
        )

        # 汇总跨轮个人掉榜（上一轮清洗后有效个人 -> 下一轮整轮原始快照不再出现）
        vanished_by_id: dict[str, dict[str, Any]] = {}
        for idx in range(len(runs) - 1):
            _prev_id, prev_ts, prev_rows = runs[idx]
            _next_id, next_ts, next_rows = runs[idx + 1]
            prev_valid, _prev_rej = clean_market_items(
                _dedupe_latest_by_item(prev_rows),
                keyword=keyword,
                config=cfg,
                extra_blacklist=extra_blacklist,
            )
            next_all_ids = {
                str(r.get("item_id") or "").strip()
                for r in next_rows
                if str(r.get("item_id") or "").strip()
            }
            for item in prev_valid:
                item_id = str(item.get("item_id") or "").strip()
                if not item_id or item_id in next_all_ids:
                    continue
                vanished_by_id[item_id] = {
                    **item,
                    "prev_run_time": prev_ts.strftime("%Y-%m-%d %H:%M"),
                    "next_run_time": next_ts.strftime("%Y-%m-%d %H:%M"),
                }

        rejected_dicts = [
            {
                "item_id": r.item_id,
                "title": r.title,
                "price": r.price,
                "seller": r.seller,
                "link": r.link,
                "want_count": "",
                "clean_reason": r.reason,
                "clean_is_dealer": 1 if r.reason.startswith(DEALER_REJECTION_PREFIX) else 0,
            }
            for r in rejected_all
        ]

        # 从 deduped 补齐被剔除项的 want_count（仅用于辅助展示）
        want_by_id = {
            str(r.get("item_id") or "").strip(): r.get("want_count")
            for r in deduped
        }
        for rdict in rejected_dicts:
            raw_want = want_by_id.get(str(rdict["item_id"]).strip())
            rdict["want_count"] = "" if raw_want is None else raw_want

        kept_picked = _pick_sample(kept_all, kept_limit, rng)
        rejected_picked = _pick_sample(rejected_dicts, rejected_limit, rng)
        vanished_picked = _pick_sample(list(vanished_by_id.values()), vanished_limit, rng)

        seen_ids: dict[str, str] = {}
        overlap_count = 0

        def _append(group: str, item: dict[str, Any], clean_status: str, is_dealer: int, reason: str) -> None:
            nonlocal overlap_count
            item_id = str(item.get("item_id") or "").strip()
            hint = ""
            if item_id in seen_ids:
                overlap_count += 1
                hint = f"同item_id见 {seen_ids[item_id]}，可复制标注"
            else:
                seen_ids[item_id] = group
            want_val = item.get("want_count")
            csv_rows.append(
                {
                    "sample_group": group,
                    "keyword": keyword,
                    "item_id": item_id,
                    "title": str(item.get("title") or "").strip(),
                    "price": item.get("price", ""),
                    "want_count": "" if want_val is None else want_val,
                    "seller": str(item.get("seller") or "").strip(),
                    "link": str(item.get("link") or "").strip(),
                    "clean_status": clean_status,
                    "clean_is_dealer": is_dealer,
                    "clean_reason": reason,
                    "prev_run_time": item.get("prev_run_time", ""),
                    "next_run_time": item.get("next_run_time", ""),
                    "duplicate_hint": hint,
                    "seller_label": "",
                    "condition": "",
                    "price_type": "",
                    "seller_reputation": "",
                    "delist_check": "",
                    "note": "",
                }
            )

        # 先写 vanished，方便优先人工核对掉榜
        for item in vanished_picked:
            _append("vanished", item, "kept", 0, "")
        for item in kept_picked:
            _append("kept", item, "kept", 0, "")
        for item in rejected_picked:
            _append(
                "rejected",
                item,
                "rejected",
                int(item.get("clean_is_dealer", 0)),
                str(item.get("clean_reason") or ""),
            )

        summaries.append(
            {
                "keyword": keyword,
                "source": source,
                "runs": len(runs),
                "raw_snapshots": len(window_snaps),
                "unique_items": len(deduped),
                "kept_total": len(kept_all),
                "rejected_total": len(rejected_all),
                "rejected_dealer_total": sum(
                    1 for r in rejected_all if r.reason.startswith(DEALER_REJECTION_PREFIX)
                ),
                "vanished_total": len(vanished_by_id),
                "sampled_kept": len(kept_picked),
                "sampled_rejected": len(rejected_picked),
                "sampled_vanished": len(vanished_picked),
                "overlap_rows": overlap_count,
            }
        )

    return csv_rows, summaries


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="导出 §4.5 待标注样本 CSV（0 次闲鱼请求）")
    parser.add_argument("--db", default="/app/data/app.sqlite3", help="SQLite 数据库路径")
    parser.add_argument(
        "--out",
        default="demand_radar_samples_1230_31.csv",
        help="输出 CSV 路径（UTF-8-SIG，Excel 可直接打开）",
    )
    parser.add_argument(
        "--keywords",
        nargs="+",
        default=DEFAULT_KEYWORDS,
        help="实验关键词列表（空格分隔）",
    )
    parser.add_argument("--start-day", default="2026-12-30", help="起始日期 YYYY-MM-DD（含）")
    parser.add_argument("--end-day", default="2026-12-31", help="结束日期 YYYY-MM-DD（含）")
    parser.add_argument("--kept-limit", type=int, default=30, help="每词抽样清洗后个人数")
    parser.add_argument("--rejected-limit", type=int, default=10, help="每词抽样清洗剔除数")
    parser.add_argument("--vanished-limit", type=int, default=15, help="每词抽样跨轮个人掉榜数")
    parser.add_argument("--seed", type=int, default=42, help="随机抽样种子（保证可复现）")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    db_file = Path(args.db)
    if not db_file.exists():
        print(f"错误: 找不到数据库文件 {db_file}", file=sys.stderr)
        return 1

    rows, summaries = build_sample_rows(
        db_path=str(db_file),
        keywords=args.keywords,
        start_day=args.start_day,
        end_day=args.end_day,
        kept_limit=args.kept_limit,
        rejected_limit=args.rejected_limit,
        vanished_limit=args.vanished_limit,
        seed=args.seed,
    )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    print(f"已导出 {len(rows)} 行待标注样本 -> {out_path}")
    print(f"日期窗口: {args.start_day} ~ {args.end_day} | seed={args.seed}")
    for s in summaries:
        print(
            f"- {s['keyword']}: 轮次={s['runs']} 原始={s['raw_snapshots']} 去重={s['unique_items']} "
            f"| 清洗保留={s['kept_total']}(抽{s['sampled_kept']}) "
            f"剔除={s['rejected_total']}[商家{s['rejected_dealer_total']}](抽{s['sampled_rejected']}) "
            f"个人掉榜={s['vanished_total']}(抽{s['sampled_vanished']}) "
            f"| 重复提示行={s['overlap_rows']}"
        )
    print("\n标注提醒: 手机关 Wi-Fi 改用 4G/5G 打开链接；填写 seller_label / condition / price_type / delist_check。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
