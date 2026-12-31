#!/usr/bin/env python3
"""统计 §4.5 需求雷达人工核验结果，输出 H1–H5 Markdown 报告（纯标准库，零外部依赖）。

用法示例：
    python3 scripts/analyze_demand_radar_samples.py \
        --csv demand_radar_samples_1230_31.csv \
        --official-ref "iphone se3 64g=950,switch oled=1350,索尼 zv-e10=3100" \
        --out-md §4.5.1-验证报告.md
"""

from __future__ import annotations

import argparse
import csv
import math
import random
from collections import defaultdict
from pathlib import Path
from typing import Any

MANUAL_FIELDS = ("seller_label", "condition", "price_type", "seller_reputation", "delist_check", "note")
VALID_DELIST_LABELS = {"已卖出", "已下架", "仍在售(排位轮换)", "仍在售", "改价"}


def _norm(value: Any) -> str:
    return str(value or "").strip()


def _parse_price(value: Any) -> float | None:
    text = _norm(value).replace("¥", "").replace(",", "")
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if val > 0 else None


def _percentile(values: list[float], q: float) -> float:
    s = sorted(values)
    if not s:
        raise ValueError("empty values")
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _median(values: list[float]) -> float:
    return _percentile(values, 0.5)


def _bootstrap_median_diff_ci(
    personal: list[float],
    dealer: list[float],
    *,
    iterations: int = 2000,
    seed: int = 42,
) -> tuple[float, float]:
    """计算 median(personal) - median(dealer) 的 bootstrap 95% 置信区间。"""
    rng = random.Random(seed)
    n_p = len(personal)
    n_d = len(dealer)
    diffs: list[float] = []
    for _ in range(iterations):
        sp = [personal[rng.randrange(n_p)] for _ in range(n_p)]
        sd = [dealer[rng.randrange(n_d)] for _ in range(n_d)]
        diffs.append(_median(sp) - _median(sd))
    diffs.sort()
    return _percentile(diffs, 0.025), _percentile(diffs, 0.975)


def _parse_official_refs(raw: str) -> dict[str, float]:
    refs: dict[str, float] = {}
    if not raw:
        return refs
    for part in raw.split(","):
        if "=" not in part:
            continue
        kw, price_text = part.split("=", 1)
        kw = kw.strip()
        price = _parse_price(price_text)
        if kw and price is not None:
            refs[kw] = price
    return refs


def _load_and_propagate_rows(csv_path: Path) -> list[dict[str, str]]:
    """读取 CSV 并把同一 (keyword, item_id) 的人工标注同步到空着的重复行。"""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = [dict(r) for r in csv.DictReader(fh)]

    label_memory: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        key = (_norm(row.get("keyword")), _norm(row.get("item_id")))
        if not key[1]:
            continue
        saved = label_memory.setdefault(key, {})
        for field in MANUAL_FIELDS:
            val = _norm(row.get(field))
            if val and not saved.get(field):
                saved[field] = val

    for row in rows:
        key = (_norm(row.get("keyword")), _norm(row.get("item_id")))
        saved = label_memory.get(key, {})
        for field in MANUAL_FIELDS:
            if not _norm(row.get(field)) and saved.get(field):
                row[field] = saved[field]
            else:
                row[field] = _norm(row.get(field))
        row["keyword"] = key[0]
        row["item_id"] = key[1]
        row["sample_group"] = _norm(row.get("sample_group"))
        row["clean_status"] = _norm(row.get("clean_status"))
        row["clean_is_dealer"] = _norm(row.get("clean_is_dealer"))
    return rows


def _fmt_price(val: float | None) -> str:
    return "-" if val is None else f"¥{val:.0f}"


def _compute_binary_metrics(items: list[tuple[bool, bool]]) -> dict[str, Any]:
    """items: list of (actual_dealer, predicted_dealer)."""
    tp = sum(1 for a, p in items if a and p)
    fp = sum(1 for a, p in items if not a and p)
    fn = sum(1 for a, p in items if a and not p)
    tn = sum(1 for a, p in items if not a and not p)
    precision = tp / (tp + fp) if (tp + fp) > 0 else None
    recall = tp / (tp + fn) if (tp + fn) > 0 else None
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": precision, "recall": recall}


def _fmt_pct(val: float | None) -> str:
    return "N/A" if val is None else f"{val * 100:.1f}%"


def build_report(
    rows: list[dict[str, str]],
    *,
    official_refs: dict[str, float] | None = None,
    bootstrap_iters: int = 2000,
    seed: int = 42,
) -> str:
    refs = official_refs or {}
    keywords = sorted({r["keyword"] for r in rows if r["keyword"]})

    # 以 (keyword, item_id) 去重的样本用于 H1 / H3 最低实价
    unique_by_kw: dict[str, list[dict[str, str]]] = defaultdict(list)
    seen_kw_id: set[tuple[str, str]] = set()
    for r in rows:
        key = (r["keyword"], r["item_id"])
        if not key[1] or key in seen_kw_id:
            continue
        seen_kw_id.add(key)
        unique_by_kw[r["keyword"]].append(r)

    lines: list[str] = [
        "# §4.5.1 两天验证报告（自动统计草稿）",
        "",
        f"> 样本总行数：{len(rows)}（去重商品 {len(seen_kw_id)} 条） · 关键词数：{len(keywords)} · bootstrap={bootstrap_iters} (seed={seed})",
        "",
    ]

    # --- H1: 存量口径 个人 vs 商家 ---
    lines.extend(["## H1：存量口径个人 vs 商家价格对比", ""])
    lines.append("| 关键词 | 货况 | 个人 n | 个人 中位 (P25/P40/P75) | 商家 n | 商家 中位 (P25/P40/P75) | 溢价(个人-商家) | 95% CI | 判定 |")
    lines.append("|---|---|---:|---|---:|---|---|---|")

    kw_h1_verdicts: dict[str, str] = {}
    for kw in keywords:
        by_cond: dict[str, dict[str, list[float]]] = defaultdict(lambda: {"个人": [], "商家": []})
        for r in unique_by_kw[kw]:
            if r["price_type"] != "实价":
                continue
            if r["seller_label"] not in {"个人", "商家"}:
                continue
            cond = r["condition"]
            if not cond or cond == "不明":
                continue
            price = _parse_price(r.get("price"))
            if price is None:
                continue
            by_cond[cond][r["seller_label"]].append(price)

        if not by_cond:
            lines.append(f"| {kw} | (无有效实价标注) | 0 | - | 0 | - | - | - | 无法判断 |")
            kw_h1_verdicts[kw] = "无法判断"
            continue

        best_verdict = "无法判断"
        for cond, buckets in sorted(by_cond.items()):
            p_vals = buckets["个人"]
            d_vals = buckets["商家"]
            p_n, d_n = len(p_vals), len(d_vals)
            p_stat = (
                f"¥{_median(p_vals):.0f} ({_percentile(p_vals,0.25):.0f}/{_percentile(p_vals,0.40):.0f}/{_percentile(p_vals,0.75):.0f})"
                if p_n
                else "-"
            )
            d_stat = (
                f"¥{_median(d_vals):.0f} ({_percentile(d_vals,0.25):.0f}/{_percentile(d_vals,0.40):.0f}/{_percentile(d_vals,0.75):.0f})"
                if d_n
                else "-"
            )
            if p_n >= 10 and d_n >= 10:
                diff = _median(p_vals) - _median(d_vals)
                ci_lo, ci_hi = _bootstrap_median_diff_ci(
                    p_vals, d_vals, iterations=bootstrap_iters, seed=seed
                )
                if diff >= 0 and ci_lo > 0:
                    verdict = "站得住"
                elif diff < 0 and ci_hi < 0:
                    verdict = "推翻"
                else:
                    verdict = "无法判断"
                diff_text = f"{diff:+.0f} ({diff / _median(d_vals) * 100:+.1f}%)"
                ci_text = f"[{ci_lo:+.0f}, {ci_hi:+.0f}]"
                if best_verdict == "无法判断":
                    best_verdict = verdict
            else:
                verdict = "无法判断(n<10)"
                diff_text = "-"
                ci_text = "-"
            lines.append(
                f"| {kw} | {cond} | {p_n} | {p_stat} | {d_n} | {d_stat} | {diff_text} | {ci_text} | {verdict} |"
            )
        kw_h1_verdicts[kw] = best_verdict

    supported = sum(1 for v in kw_h1_verdicts.values() if v == "站得住")
    refuted = sum(1 for v in kw_h1_verdicts.values() if v == "推翻")
    if supported >= 2:
        h1_overall = "站得住"
    elif refuted >= 2:
        h1_overall = "不成立（个人更便宜）"
    else:
        h1_overall = "无法判断"
    lines.extend(["", f"- **H1 综合判定**：**{h1_overall}**（站得住 {supported} / 推翻 {refuted} / 总词数 {len(keywords)}）", ""])

    # --- H2: clean_market_items 商家识别 Precision / Recall ---
    lines.extend(["## H2：商家识别 Precision / Recall（仅 kept + rejected 抽样）", ""])
    lines.append("| 关键词 | 口径 | TP | FP | FN | TN | Precision | Recall | 判定 |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---|")

    for kw in keywords:
        eval_rows = [
            r
            for r in rows
            if r["keyword"] == kw
            and r["sample_group"] in {"kept", "rejected"}
            and r["seller_label"] in {"个人", "商家"}
        ]
        # 去重防重复计数
        seen_eval: set[str] = set()
        dedup_eval = []
        for r in eval_rows:
            if r["item_id"] in seen_eval:
                continue
            seen_eval.add(r["item_id"])
            dedup_eval.append(r)

        if not dedup_eval:
            lines.append(f"| {kw} | 商家规则 | 0 | 0 | 0 | 0 | N/A | N/A | 无法判断 |")
            continue

        dealer_pairs = [
            (r["seller_label"] == "商家", r["clean_is_dealer"] == "1") for r in dedup_eval
        ]
        all_rej_pairs = [
            (r["seller_label"] == "商家", r["clean_status"] == "rejected") for r in dedup_eval
        ]
        for label, pairs in (("仅商家规则", dealer_pairs), ("全部剔除", all_rej_pairs)):
            m = _compute_binary_metrics(pairs)
            if m["recall"] is None:
                verdict = "无法判断"
            elif m["recall"] < 0.80:
                verdict = "漏报严重成立"
            else:
                verdict = "漏报不严重"
            lines.append(
                f"| {kw} | {label} | {m['tp']} | {m['fp']} | {m['fn']} | {m['tn']} | "
                f"{_fmt_pct(m['precision'])} | {_fmt_pct(m['recall'])} | {verdict} |"
            )

    lines.extend(["", "> 注：`kept` 与 `rejected` 为分层抽样（≤30 vs 10），上述 Precision/Recall 为样本口径估计。", ""])

    # --- H3 / H4: 真个人占比与最低实价 ---
    lines.extend(["## H3/H4：真个人占比与最低实价对照（排除坏屏/故障）", ""])
    lines.append("| 关键词 | kept 真个人占比 | 个人最低实价 | 商家最低实价 | App 官方参考价 |")
    lines.append("|---|---|---:|---:|---:|")

    for kw in keywords:
        kept_labeled = [
            r
            for r in rows
            if r["keyword"] == kw
            and r["sample_group"] == "kept"
            and r["seller_label"] in {"个人", "商家"}
        ]
        p_kept = sum(1 for r in kept_labeled if r["seller_label"] == "个人")
        total_kept = len(kept_labeled)
        ratio_text = f"{p_kept}/{total_kept} ({p_kept / total_kept * 100:.1f}%)" if total_kept else "N/A"

        p_prices = [
            _parse_price(r.get("price"))
            for r in unique_by_kw[kw]
            if r["seller_label"] == "个人"
            and r["price_type"] == "实价"
            and r["condition"] != "坏屏或故障"
        ]
        d_prices = [
            _parse_price(r.get("price"))
            for r in unique_by_kw[kw]
            if r["seller_label"] == "商家"
            and r["price_type"] == "实价"
            and r["condition"] != "坏屏或故障"
        ]
        p_min = min((x for x in p_prices if x is not None), default=None)
        d_min = min((x for x in d_prices if x is not None), default=None)
        lines.append(
            f"| {kw} | {ratio_text} | {_fmt_price(p_min)} | {_fmt_price(d_min)} | {_fmt_price(refs.get(kw))} |"
        )
    lines.append("")

    # --- H5: 个人掉榜真已售占比 ---
    lines.extend(["## H5：清洗后个人掉榜真已售占比与成交价带", ""])
    lines.append("| 关键词 | 已核对 | 已卖出 | 已下架 | 仍在售(轮换) | 改价 | 真已售占比 | 已售挂牌价带(中位) | App 官方参考价 | 判定 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---|---:|---|")

    for kw in keywords:
        v_rows = [r for r in rows if r["keyword"] == kw and r["sample_group"] == "vanished"]
        seen_v: set[str] = set()
        counts = {"已卖出": 0, "已下架": 0, "仍在售": 0, "改价": 0}
        sold_prices: list[float] = []
        for r in v_rows:
            if r["item_id"] in seen_v:
                continue
            seen_v.add(r["item_id"])
            chk = r["delist_check"]
            if chk not in VALID_DELIST_LABELS:
                continue
            bucket = "仍在售" if chk.startswith("仍在售") else chk
            counts[bucket] += 1
            if bucket == "已卖出":
                price = _parse_price(r.get("price"))
                if price is not None:
                    sold_prices.append(price)

        checked = sum(counts.values())
        sold_ratio = counts["已卖出"] / checked if checked > 0 else None
        if sold_prices:
            band = f"¥{min(sold_prices):.0f}–¥{max(sold_prices):.0f} (中位 ¥{_median(sold_prices):.0f})"
        else:
            band = "-"
        if checked < 8:
            verdict = "无法判断(n<8)"
        elif sold_ratio is not None and sold_ratio >= 0.50:
            verdict = "成交价代理可用"
        else:
            verdict = "不成立(仅弱流动性)"
        lines.append(
            f"| {kw} | {checked} | {counts['已卖出']} | {counts['已下架']} | {counts['仍在售']} | "
            f"{counts['改价']} | {_fmt_pct(sold_ratio)} | {band} | {_fmt_price(refs.get(kw))} | {verdict} |"
        )

    lines.append("")
    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="统计 §4.5 需求雷达人工核验 CSV（纯标准库）")
    parser.add_argument("--csv", required=True, help="已标注的样本 CSV 路径")
    parser.add_argument(
        "--official-ref",
        default="",
        help='可选，App「发闲置」官方参考价，格式: "iphone se3 64g=950,switch oled=1350"',
    )
    parser.add_argument("--out-md", default="", help="可选，输出 Markdown 报告文件路径")
    parser.add_argument("--bootstrap", type=int, default=2000, help="H1 bootstrap 重采样次数")
    parser.add_argument("--seed", type=int, default=42, help="随机种子")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    csv_path = Path(args.csv)
    if not csv_path.exists():
        print(f"错误: 找不到 CSV 文件 {csv_path}")
        return 1

    rows = _load_and_propagate_rows(csv_path)
    report = build_report(
        rows,
        official_refs=_parse_official_refs(args.official_ref),
        bootstrap_iters=args.bootstrap,
        seed=args.seed,
    )
    print(report)
    if args.out_md:
        out_path = Path(args.out_md)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report, encoding="utf-8")
        print(f"\n报告已写入: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
