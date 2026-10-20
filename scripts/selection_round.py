# -*- coding: utf-8 -*-
"""选品轮：把覆盖跑批（full_coverage 各 tag）的合格款汇成一份**可人工审核的选品名单**。

为什么需要它
------------
`full_coverage.py` 回答的是「每个小类有没有合格款」（覆盖问题）；
店主现在要的是下一站：**一张按小类分组、带价格测算与索样位的名单**，
人工筛掉不要的 → 索样 → 采购。本脚本只做汇总与测算，**不做任何否决之外的判定**：
- 入选 = 视觉 ≥12 + 可售证据 + （标题归属确定 或 图证裁定确认）
- 价格只测算不否决（`price_band=None`，店主拍板不设限）
- 每件都带「店主审核」空列——人工审核是流程的一部分，不是可选项

用法
----
    python scripts/selection_round.py --tags cov1,cov2,cov3 \
        --out data/reports/选品名单_第一轮.md
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sys
from collections import OrderedDict

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from v2 import pricing, taxonomy  # noqa: E402

ROOT = os.path.join(BASE_DIR, "data", "full_coverage")
ADJ_PATH = os.path.join(BASE_DIR, "scripts", "adjudications.json")
IMAGE_CACHE = os.path.join(BASE_DIR, "data", "cache", "visual_images")


def load_adjudications() -> dict:
    if not os.path.exists(ADJ_PATH):
        return {}
    with open(ADJ_PATH, encoding="utf-8") as f:
        return json.load(f)


def local_image(image_url: str) -> str:
    """图片缓存键与 visual_assess.localize_image 一致（sha1 前 20 位）。"""
    key = hashlib.sha1((image_url or "").encode("utf-8")).hexdigest()[:20]
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
        p = os.path.join(IMAGE_CACHE, key + ext)
        if os.path.exists(p):
            return os.path.relpath(p, BASE_DIR)
    return ""


def collect(tags: list[str], adj: dict, _loader=None) -> list[dict]:
    """跨批次收集入选件：标题证据 SOLID，或图证裁定 CONFIRMED/改判命中。

    同一商品多批次出现时取视觉中位分更高的一次；改判件归到裁定后的小类。
    `_loader(tag, sub) -> dict` 供测试注入，默认读 work/{tag}/{sub}.json。
    """
    if _loader is None:
        def _loader(tag: str, sub: str) -> dict:
            path = os.path.join(ROOT, "work", tag, f"{sub}.json")
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, json.JSONDecodeError):
                return {}

    best: dict[str, dict] = {}
    for tag in tags:
        work_dir = os.path.join(ROOT, "work", tag)
        subs = sorted({os.path.splitext(f)[0] for f in os.listdir(work_dir)}
                      ) if os.path.isdir(work_dir) else []
        for sub in subs:
            row = _loader(tag, sub)
            for p in row.get("selected") or []:
                pid = str(p.get("product_id") or "")
                a = adj.get(pid) or {}
                verdict = a.get("verdict")
                real_sub = a.get("sub") or sub
                if verdict == "UNCERTAIN":
                    continue                      # 存疑件不进名单
                solid = taxonomy.evidence_quality(
                    p.get("title") or "", sub) == taxonomy.EV_SOLID
                if not solid and verdict not in ("CONFIRMED", "REASSIGNED"):
                    continue
                med = sorted(p.get("visual_samples") or [p.get("visual_score") or 0])[
                    len(p.get("visual_samples") or [1]) // 2]
                rec = {**p, "sub": real_sub, "orig_sub": sub, "tag": tag,
                       "via": "图证裁定" if not solid else "标题+图证一致",
                       "adj_note": a.get("note", ""), "median": med}
                cur = best.get(pid)
                if cur is None or med > cur["median"]:
                    best[pid] = rec
    return list(best.values())


def build_report(items: list[dict]) -> tuple[str, dict]:
    """按小类分组出名单 + 汇总。返回 (markdown, summary)。"""
    # 大类归属：taxonomy 品类池里查小类 → 大类
    major_of = {}
    try:
        with open(os.path.join(BASE_DIR, "data", "category_pool.json"), encoding="utf-8") as f:
            pool = json.load(f)
        major_of = {s: m for m, subs in pool["confirmed"].items() for s in subs}
    except (OSError, json.JSONDecodeError):
        pass

    cfg = pricing.default_cost_cfg()
    groups: OrderedDict[str, list] = OrderedDict()
    for it in sorted(items, key=lambda x: (major_of.get(x["sub"], ""), x["sub"],
                                           -(x["median"] or 0))):
        groups.setdefault(it["sub"], []).append(it)

    def rate_pct(v) -> str:
        try:
            return f"{float(v) * 100:.0f}%"
        except (TypeError, ValueError):
            return "—"

    L = ["# 选品名单（第一轮）", ""]
    L.append(f"- 生成口径：视觉中位 ≥12 + 7 天内可售证据 + 归属确定"
             f"（标题证据或图证裁定）；覆盖跑批 {', '.join(sorted({i['tag'] for i in items})) or '无'}")
    L.append(f"- 共 **{len(items)} 件 / {len(groups)} 个小类**；价格只测算不否决，"
             "筛选权在你，审完的款走索样")
    L.append(f"- 价格口径：零售=批发×{pricing.MARKUP_CONSERVATIVE}（不含运费平台费），"
             f"贡献率含平台费 5% + 运费 {pricing.ASSUMED_SHIPPING_COST} 元（**假设均值**，"
             "首批采购后回填）；贡献率 <10% 一票否决线，仅供排查")
    L.append("")
    L.append("> **索样是硬闸门**：视觉分只评图，义乌购多为精修图，"
             "没摸过实物不能采购（`P05_SAMPLE_VERIFIED`）。下表「索样」列默认全部待发起。")
    L.append("")

    n_price_ok = 0
    for sub, rows in groups.items():
        ship_map = {}
        for entry in pricing.shipping_sensitivity(rows)["items"]:
            flips = entry.get("flips") or []
            ship_map[str(entry.get("product_id"))] = {
                pricing.ROBUST_ALWAYS_PASS: "全过",
                pricing.ROBUST_ALWAYS_REJECT: "全拒",
                pricing.ROBUST_SENSITIVE: (
                    f"翻转@{flips[0]['between'][1]}元" if flips else "随运费变"),
            }.get(entry.get("robust"), "—")
        L.append(f"## {major_of.get(sub, '')} · {sub}（{len(rows)} 件）")
        L.append("")
        L.append("| # | 商品 | 视觉中位 | 批发价 | 3.5倍零售 | 贡献率 | 运费敏感 | 备注 | 图 | 链接 | 索样 | 店主审核 |")
        L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for i, p in enumerate(rows, 1):
            cost_lo, cost_hi = p.get("price_low"), p.get("price_high")
            if cost_hi is None:
                cost_hi = cost_lo
            econ = pricing.retail_economics(cost_lo, cost_hi, cfg=cfg)
            contrib_s = rate_pct(econ.get("conservative_rate"))
            try:
                if float(econ.get("conservative_rate") or 0) >= 0.10:
                    n_price_ok += 1
            except (TypeError, ValueError):
                pass
            ship_s = ship_map.get(str(p.get("product_id")), "—")
            img = local_image(p.get("image_url") or "")
            img_s = f"[图]({img})" if img else "缺"
            L.append(
                f"| {i} | {p.get('title', '')[:38]} | {p.get('median', '—')} | "
                f"¥{cost_lo}–{cost_hi} | "
                f"¥{econ.get('retail_low')}–{econ.get('retail_high')} | "
                f"{contrib_s} | {ship_s} | {p.get('adj_note') or '—'} | {img_s} | "
                f"[开]({p.get('product_url', '')}) | 待发起 | ⬜ |")
        L.append("")

    summary = {"items": len(items), "subs": len(groups),
               "price_ok": n_price_ok}
    return "\n".join(L), summary


def main() -> int:
    ap = argparse.ArgumentParser(description="汇总覆盖跑批 → 可人工审核的选品名单")
    ap.add_argument("--tags", default="cov1,cov2,cov3")
    ap.add_argument("--out", default=os.path.join(
        BASE_DIR, "data", "reports", "选品名单_第一轮.md"))
    args = ap.parse_args()
    tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    items = collect(tags, load_adjudications())
    if not items:
        print("没有可入选的件——先跑 full_coverage 或检查裁定表")
        return 1
    md, s = build_report(items)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(md)
    print(f"入选 {s['items']} 件 / {s['subs']} 小类；贡献率 ≥10% 的 {s['price_ok']} 件")
    print(f"名单：{os.path.relpath(args.out, BASE_DIR)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
