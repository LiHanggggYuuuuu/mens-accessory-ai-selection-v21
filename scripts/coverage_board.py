# -*- coding: utf-8 -*-
"""跨批次覆盖看板：把多个跑批 tag 合并成「52 小类各至少 1 件」的一张表。

为什么需要它
------------
`full_coverage.py` 每批受 100 件视觉额度限制，所以 52 个小类必然分散在多个 tag 里。
只看单批报告无法回答「现在还差哪几类」，容易把「这批没跑」误读成「没有货」。

本脚本只读 `data/full_coverage/work/*/*.json`（逐类结果），零采集成本。

用法
----
    python scripts/coverage_board.py
    python scripts/coverage_board.py --tags cov1,cov2
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from v2 import taxonomy  # noqa: E402

ROOT = os.path.join(BASE_DIR, "data", "full_coverage")
POOL = os.path.join(BASE_DIR, "data", "category_pool.json")

# 达成度分档（互斥，用于汇总「52 类里多少已经至少 1 件」）
LV_DONE = "DONE"          # A 级：已有 ≥1 件合格
LV_B = "B_LEVEL"          # 有备选（缺可售证据 / 视觉 8–11），一步人工可转正
LV_EMPTY = "NO_SUPPLY"    # 跑过但确实没有候选或全低分
LV_TODO = "TODO"          # 还没跑（≠ 没有货）


def pool_subs() -> list[tuple[str, str]]:
    with open(POOL, encoding="utf-8") as f:
        pool = json.load(f)
    return [(m, s) for m, subs in pool["confirmed"].items() for s in subs]


def load_rows(tags: list[str] | None) -> list[dict]:
    """读所有批次的逐类结果；同一小类保留最后一个批次（按 tag 名排序）。"""
    pattern = os.path.join(ROOT, "work", "*", "*.json")
    rows = []
    for path in sorted(glob.glob(pattern)):
        tag = os.path.basename(os.path.dirname(path))
        if tags and tag not in tags:
            continue
        sub = os.path.splitext(os.path.basename(path))[0]
        try:
            with open(path, encoding="utf-8") as f:
                row = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        row["_tag"] = tag
        row["_sub"] = sub
        rows.append(row)
    return rows


def _evidence(row: dict) -> dict:
    """合格款的证据强度分布（老批次没存证据字段就现算）。"""
    if isinstance(row.get("evidence"), dict):
        ev = row["evidence"]
        return {"solid": int(ev.get("solid") or 0),
                "ambiguous": int(ev.get("ambiguous") or 0),
                "generic_only": int(ev.get("generic_only") or 0)}
    stats = {"solid": 0, "ambiguous": 0, "generic_only": 0}
    sub = row.get("_sub") or ""
    for p in row.get("selected") or []:
        q = taxonomy.evidence_quality(p.get("title") or "", sub)
        if q == taxonomy.EV_SOLID:
            stats["solid"] += 1
        elif q == taxonomy.EV_AMBIGUOUS:
            stats["ambiguous"] += 1
        elif q == taxonomy.EV_GENERIC_ONLY:
            stats["generic_only"] += 1
    return stats


def level_of(row: dict | None) -> str:
    if not row:
        return LV_TODO
    f = row.get("funnel") or {}
    sel = int(f.get("selected") or 0)
    if sel >= 1 and _evidence(row)["solid"] >= 1:
        return LV_DONE
    if sel >= 1 or int(f.get("pending_availability") or 0) >= 1 \
            or int(f.get("research_only") or 0) >= 1:
        return LV_B
    return LV_EMPTY


def best_by_sub(rows: list[dict]) -> dict:
    """同一小类多批次时，取「等级最高、其次合格数最多」的那次。"""
    rank = {LV_DONE: 3, LV_B: 2, LV_EMPTY: 1, LV_TODO: 0}
    out: dict = {}
    for r in rows:
        sub = r["_sub"]
        lv = level_of(r)
        sel = int((r.get("funnel") or {}).get("selected") or 0)
        cur = out.get(sub)
        if cur is None or (rank[lv], sel) > (rank[level_of(cur)], int(
                (cur.get("funnel") or {}).get("selected") or 0)):
            out[sub] = r
    return out


def build(tags: list[str] | None) -> tuple[list[dict], dict]:
    rows = load_rows(tags)
    best = best_by_sub(rows)
    board = []
    for major, sub in pool_subs():
        r = best.get(sub)
        lv = level_of(r)
        f = (r or {}).get("funnel") or {}
        reason = (r or {}).get("reason", "本批未跑")
        if lv == LV_B and int(f.get("selected") or 0) >= 1:
            ev = _evidence(r)
            bits = []
            if ev["ambiguous"]:
                bits.append(f"款式堆词 {ev['ambiguous']} 款")
            if ev["generic_only"]:
                bits.append(f"仅通用词命中 {ev['generic_only']} 款")
            reason = ("有合格款但没有定性证据（" + ("、".join(bits) or "归属不明")
                      + "），需人工确认")
        board.append({
            "major": major, "sub": sub, "level": lv,
            "tag": (r or {}).get("_tag", ""),
            "status": (r or {}).get("status", ""),
            "candidates": int((r or {}).get("candidates") or 0),
            "detail": int(f.get("detail_checked") or 0),
            "visual_ok": int(f.get("visual_ok") or 0),
            "pass12": int(f.get("visual_pass_12") or 0),
            "selected": int(f.get("selected") or 0),
            "pending": int(f.get("pending_availability") or 0),
            "research": int(f.get("research_only") or 0),
            "ambiguous": int((r or {}).get("ambiguous") or 0),
            "reason": reason,
        })
    summary = {
        "total": len(board),
        "done": sum(1 for b in board if b["level"] == LV_DONE),
        "b": sum(1 for b in board if b["level"] == LV_B),
        "empty": sum(1 for b in board if b["level"] == LV_EMPTY),
        "todo": sum(1 for b in board if b["level"] == LV_TODO),
        "tags": sorted({r["_tag"] for r in rows}),
        "rows": len(rows),
    }
    return board, summary


LV_CN = {LV_DONE: "✅ 已达标", LV_B: "🟡 备选", LV_EMPTY: "⬜ 跑过无款", LV_TODO: "⏸ 未跑"}


def render(board: list[dict], s: dict) -> str:
    L = []
    L.append("# 52 小类覆盖看板")
    L.append("")
    L.append(f"- 品类池 **{s['total']} 小类**；已处理批次：{('、'.join(s['tags']) or '无')}"
             f"（{s['rows']} 条逐类结果）")
    L.append(f"- ✅ **已达标 {s['done']} 类**（≥1 件合格）｜🟡 备选 {s['b']} 类｜"
             f"⬜ 跑过无款 {s['empty']} 类｜⏸ 未跑 {s['todo']} 类")
    L.append(f"- 距「每类至少 1 件」还差 **{s['total'] - s['done']} 类**"
             f"（其中 {s['todo']} 类根本没跑过）")
    L.append("")
    L.append("> **未跑 ≠ 没有货，跑过无款 ≠ 市场没有。** 采集只覆盖部分搜索词，"
             "义乌购相关性也差；`NO_SUPPLY` 只说明「这批词 + 这批件没选出合格款」。")
    L.append("> **备选不等于合格**：`🟡` 是缺可售证据或视觉 8–11 的件，需一步人工复核。")
    L.append("")
    L.append("| 大类 | 小类 | 等级 | 批次 | 候选 | 详情 | 评上 | 过12 | 合格 | 备选 | 归属歧义 | 说明 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    order = {LV_DONE: 0, LV_B: 1, LV_EMPTY: 2, LV_TODO: 3}
    for b in sorted(board, key=lambda x: (order[x["level"]], x["major"], x["sub"])):
        alt = b["pending"] or b["research"] or ""
        L.append(f"| {b['major']} | {b['sub']} | {LV_CN[b['level']]} | {b['tag'] or '—'} | "
                 f"{b['candidates']} | {b['detail']} | {b['visual_ok']} | {b['pass12']} | "
                 f"{b['selected']} | {alt} | {b['ambiguous'] or ''} | {b['reason'][:46]} |")
    L.append("")
    todo = [b for b in board if b["level"] in (LV_TODO, LV_EMPTY)]
    if todo:
        L.append("## 下一步该补的类")
        L.append("")
        L.append("| 优先级 | 小类 | 理由 |")
        L.append("|---|---|---|")
        for b in sorted(todo, key=lambda x: (x["level"] != LV_EMPTY, -x["candidates"])):
            why = ("已有候选但未出合格款，加大每类件数即可" if b["level"] == LV_EMPTY
                   else "从未跑过，需先补搜索")
            L.append(f"| {'高' if b['level'] == LV_EMPTY else '中'} | {b['sub']} | {why} |")
        L.append("")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description="跨批次 52 小类覆盖看板")
    ap.add_argument("--tags", default="", help="只看这些批次，逗号分隔")
    ap.add_argument("--out", default="", help="输出路径（默认 data/full_coverage/reports/board.md）")
    args = ap.parse_args()
    tags = [t.strip() for t in args.tags.split(",") if t.strip()] or None
    board, summary = build(tags)
    md = render(board, summary)
    out = args.out or os.path.join(ROOT, "reports", "board.md")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(md)
    print(md)
    print(f"\n看板：{os.path.relpath(out, BASE_DIR)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
