# -*- coding: utf-8 -*-
"""导出「全大类候选池」清单（V1 批次，绕开推荐门禁只做候选展示）。

背景（2026-10-19）：旧链路在数据源受限时（缺口碑/缺 1688 货源）推荐数为 0，
`main.py report` 的「推荐覆盖 10 大类」硬门禁会拒绝出清单。但候选池本身是
有效的——487 条覆盖全部 10 大类。本脚本把候选池按大类导出成可读清单，
供店主过目与后续进货判断，不冒充推荐结论。

用法：
    python scripts/export_v1_coverage.py --batch-id W20261019 --per-cat 8 \
        --out data/batches/W20261019/候选池_全大类.md
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

# 细分类 → 10 大类（与 config 品类分类学一致）
SUBCAT_TO_MAJOR = {
    "男士项链": "颈饰", "毛衣链": "颈饰", "锁骨链": "颈饰", "choker": "颈饰", "吊坠": "颈饰",
    "男士戒指": "指饰", "素圈": "指饰", "开口戒": "指饰",
    "男士手链": "腕饰", "手串": "腕饰", "男士手表": "腕饰",
    "男士耳钉": "耳饰", "耳夹": "耳饰", "耳环": "耳饰",
    "男士帽子": "头饰", "男士墨镜": "头饰",
    "男士皮带": "腰饰", "裤链": "腰饰", "腰链": "腰饰",
    "男士潮袜": "脚部",
    "男士胸针": "服饰小物", "徽章": "服饰小物", "领带夹": "服饰小物", "袖扣": "服饰小物",
    "男士钥匙扣": "挂饰", "口罩链": "挂饰", "包挂": "挂饰", "眼镜链": "挂饰",
    "男士方巾": "颈巾方巾", "男士头巾": "颈巾方巾", "方巾": "颈巾方巾", "头巾": "颈巾方巾",
}
MAJOR_ORDER = ["头饰", "耳饰", "颈饰", "腕饰", "指饰", "腰饰", "脚部", "服饰小物", "挂饰", "颈巾方巾"]


def major_of(category: str) -> str:
    cat = (category or "").strip()
    if cat in SUBCAT_TO_MAJOR:
        return SUBCAT_TO_MAJOR[cat]
    for key, major in SUBCAT_TO_MAJOR.items():
        if key and key in cat:
            return major
    return "未归类"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--per-cat", type=int, default=8, help="每个大类展示条数")
    ap.add_argument("--out", required=True)
    ap.add_argument("--db-path", default=None)
    args = ap.parse_args()

    db = args.db_path or os.path.join(BASE_DIR, "data", "selection.db")
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT product_name, category_id, price, visual_score, total_score, "
        "image_url, product_url, recommendation, missing_dims FROM products "
        "WHERE batch_id=?", (args.batch_id,)).fetchall()
    conn.close()

    buckets: dict[str, list] = {m: [] for m in MAJOR_ORDER}
    for r in rows:
        buckets.setdefault(major_of(r["category_id"]), []).append(dict(r))

    total = len(rows)
    covered = [m for m in MAJOR_ORDER if buckets.get(m)]
    out = [f"# 全大类候选池 — 批次 {args.batch_id}", ""]
    out.append(f"共 **{total}** 条候选，覆盖 **{len(covered)}/{len(MAJOR_ORDER)}** 个大类"
               f"（{', '.join(covered)}）。")
    out.append("")
    out.append("> 说明：这是**候选池**，不是推荐清单。本批数据源受限（缺真实销量、缺 1688 货源价、"
               "口碑仅有品类级），评分卡无法把总分推到 BUY 阈值（65），因此系统不出推荐结论。")
    out.append("> 本页用于店主过目款式与价位，进货前请逐件核验链接与货源。")
    out.append("")
    for major in MAJOR_ORDER:
        items = sorted(buckets.get(major) or [],
                       key=lambda x: (-(x.get("visual_score") or 0), -(x.get("total_score") or 0)))
        out.append(f"## {major}（{len(items)} 件）")
        if not items:
            out.append("")
            out.append("_本轮无候选_")
            out.append("")
            continue
        out.append("")
        for i, it in enumerate(items[:args.per_cat], 1):
            vis = it.get("visual_score") or 0
            out.append(f"{i}. **{it.get('product_name') or '(无标题)'}**")
            out.append(f"   - 价格 ¥{it.get('price')}｜视觉分 {vis}/20｜总分 {it.get('total_score')}"
                       f"｜细分类 {it.get('category_id') or '-'}")
            out.append(f"   - 链接：{it.get('product_url') or '-'}")
            if it.get("image_url"):
                out.append(f"   - 主图：{it['image_url']}")
        if len(items) > args.per_cat:
            out.append(f"   - …同类其余 {len(items) - args.per_cat} 件见 summary/DB")
        out.append("")

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    print(f"写出 {args.out}")
    print(f"总数 {total}｜覆盖 {len(covered)}/{len(MAJOR_ORDER)} 大类")
    for m in MAJOR_ORDER:
        print(f"  {m}: {len(buckets.get(m) or [])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
