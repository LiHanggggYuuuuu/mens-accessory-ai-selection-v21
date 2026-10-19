# -*- coding: utf-8 -*-
"""生成「覆盖全大类」候选清单（只读，不改库、不改评估结果）。

为什么需要它：正式 BUY 要求「每件都有 1688 货源 + 货源链接人工核验」，
而本轮只有 27 件有货源 → 只剩 7 件 BUY，店主感知是「不如以前 Shopme 那版覆盖全」。
但 V2 数据本身够：严格剔除后仍有几百件、覆盖 50+/52 个小类。

因此本清单是**选品候选**，不是可下单推荐：
- 已剔除：无小类（英文标题未分类）、明确女款、学生/情侣款、硬性客群不符、无视觉分
- **价格过滤默认关闭**（2026-10-19 修正）：主配置 `price_band=None`，本脚本不再暗设
  ¥30-400 或 ¥50-300。只有显式传 `--price-band a,b` 才按价带过滤，并在输出里标注。
- 每小类按视觉分取前 N（默认 5）
- 标注该件是否已有 1688 货源；没有的标「货源待匹配」

用法：python scripts/gen_coverage_shortlist.py --batch-id FULL_20261011 --per-sub 5
      python scripts/gen_coverage_shortlist.py --batch-id X --price-band 30,400  # 仅做对照实验
"""
from __future__ import annotations

import argparse
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

MAJOR_ORDER = ["头饰", "耳饰", "颈饰", "腕饰", "指饰", "腰饰", "脚部",
               "服饰小物", "挂饰", "颈巾方巾"]


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch-id", default="FULL_20261011")
    ap.add_argument("--per-sub", type=int, default=5)
    ap.add_argument("--price-band", default="",
                    help="显式价带 a,b（默认空=遵循配置 price_band=None，不做价格过滤）")
    ap.add_argument("--min-visual", type=float, default=None,
                    help="视觉分门槛（默认读配置 buy_min_visual，未配置则 0=不限）")
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    from v2.categories import load_registry
    from v2 import scoring, config_v2

    cfg = config_v2.v2_config()
    reg = load_registry()
    summ_path = os.path.join(BASE, "data", "batches", a.batch_id, "reports", "summary.json")
    with open(summ_path, "r", encoding="utf-8") as f:
        summ = json.load(f)

    # 价格带：命令行显式给 > 批次快照 > 主配置；三者都没有 = 不过滤
    band_raw = (a.price_band or "").strip()
    band_src = "命令行"
    if not band_raw:
        snap_band = (summ.get("config_snapshot") or {}).get("price_band") \
            if isinstance(summ.get("config_snapshot"), dict) else None
        cfg_band = cfg.get("price_band")
        band_raw = snap_band or cfg_band or ""
        band_src = "批次快照/主配置"
    lo = hi = None
    if band_raw:
        try:
            lo, hi = (float(x) for x in str(band_raw).split(","))
        except ValueError:
            print(f"价带格式非法：{band_raw}（应为 a,b）", file=sys.stderr)
            return 2
    min_visual = a.min_visual
    if min_visual is None:
        min_visual = float(cfg.get("buy_min_visual") or 0)

    kept, dropped = [], {}
    for p in summ["products"]:
        title = p.get("title") or ""
        vis = ((p.get("dimensions") or {}).get("visual") or {}).get("score")
        flags = scoring.title_audience_flags(title)

        def drop(reason):
            dropped[reason] = dropped.get(reason, 0) + 1

        if not p.get("subcategory_id"):
            drop("无小类（英文标题未分类）")
            continue
        if flags["female_only"]:
            drop("明确女款")
            continue
        if flags["needs_review"]:
            drop("学生/情侣款")
            continue
        if p.get("hard_rejects"):
            drop("硬性客群不符")
            continue
        price = _f(p.get("price_low"))
        if price is None:
            drop("无价格")
            continue
        if lo is not None and not (lo <= price <= hi):
            drop(f"价格带外（<{lo:.0f} 或 >{hi:.0f}）")
            continue
        if vis is None:
            drop("无视觉分")
            continue
        if vis < min_visual:
            drop(f"视觉分<{min_visual:.0f}")
            continue
        kept.append(p)

    by_sub = {}
    for p in kept:
        by_sub.setdefault(p["subcategory_id"], []).append(p)
    by_major = {}
    for sid, items in by_sub.items():
        major = reg.major_of(sid) or "未归类"
        by_major.setdefault(major, {}).setdefault(sid, []).extend(items)
    missing_subs = [s for s in reg.enabled_subcategory_ids() if s not in by_sub]

    out = [
        f"# 全大类候选清单 — {a.batch_id}",
        "",
        "> 这是**选品候选**，不是可下单推荐。正式推荐（BUY）另见 recommended.md，",
        "> 要求每件都有 1688 货源且货源链接经你确认在售。",
        "> 本清单未匹配货源的商品标「货源待匹配」，选定后再去 1688 找同款。",
        "",
        f"- 已剔除：{('；'.join(f'{k} {v} 件' for k, v in sorted(dropped.items(), key=lambda x: -x[1])))}",
        f"- 入选：**{len(kept)} 件**，覆盖 **{len(by_major)}/{len(MAJOR_ORDER)} 大类**、"
        f"**{len(by_sub)}/{len(reg.enabled_subcategory_ids())} 小类**（每类取视觉分前 {a.per_sub}）",
        (f"- 价格过滤：¥{lo:.0f}-{hi:.0f}（来源：{band_src}）" if lo is not None
         else "- 价格过滤：**未启用**（遵循配置 price_band=None，任一价位都可能是合格款）"),
        f"- 视觉分门槛：≥{min_visual:.0f}"
        + ("（配置 buy_min_visual）" if a.min_visual is None else "（命令行指定）"),
        (f"- 缺口小类（这批数据质检后无合格候选）：{'、'.join(missing_subs)}"
         if missing_subs else "- 全部小类均有候选"),
        "",
        "---",
        "",
    ]
    for major in MAJOR_ORDER + ([m for m in by_major if m not in MAJOR_ORDER]):
        subs = by_major.get(major)
        if not subs:
            continue
        n = sum(len(v) for v in subs.values())
        out.append(f"## {major}（{n} 件 / {len(subs)} 小类）")
        out.append("")
        for sid in sorted(subs, key=lambda s: -len(subs[s])):
            items = sorted(subs[sid],
                           key=lambda p: -(((p.get("dimensions") or {}).get("visual") or {})
                                           .get("score") or 0))[:a.per_sub]
            out.append(f"### {sid}（{len(items)} 件）")
            for p in items:
                vis = ((p.get("dimensions") or {}).get("visual") or {}).get("score")
                src = p.get("sourcing_url")
                src_txt = (f"✅ 有货源 {src}" if src
                           else "货源待匹配")
                note = f" ⚠️{p['audience_note']}" if p.get("audience_note") else ""
                out.append(
                    f"- {p.get('title') or '(无标题)'}{note}")
                out.append(
                    f"  - ¥{p.get('price_low')}｜视觉 {vis}/20｜{p.get('decision')}"
                    f"｜{src_txt}")
                out.append(f"  - 淘宝参考：{p.get('product_url') or '-'}"
                           f"（状态 {p.get('reference_link_state') or p.get('link_state')}）")
            out.append("")

    out_path = a.out or os.path.join(BASE, "data", "exports",
                                     f"{a.batch_id}_全大类候选清单.md")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    print(json.dumps({"batch_id": a.batch_id, "kept": len(kept),
                      "majors": len(by_major), "subs": len(by_sub),
                      "dropped": dropped, "out": out_path},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
