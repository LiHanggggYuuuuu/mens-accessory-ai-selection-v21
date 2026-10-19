# -*- coding: utf-8 -*-
"""导出历史已审批次为「覆盖全大类」清单（只读，不改库、不改评估）。

用途：店主要求恢复 2026-09-17 那批 95 件（覆盖 39 个小类/10 个大类）的选品效果。
代码层面无法回滚（本项目不是 git 仓库、无代码备份），但**历史结论仍在库里**，
可以原样导出成清单供店主复核。

导出时如实标注两件事：
1. 链接活性从未核验（V1 阶段没有活性门禁，且静态页无法可靠判别）；
2. 去重 +（仅在配置启用价带时）标注价位参考。

价带口径（2026-10-19 修正）：店主现行配置 `price_band=None`（明确停用价位上限），
因此本脚本默认**不按价带判定「不合定位」**，只统计各价位件数供对照。

用法：python scripts/export_legacy_batch.py --batch-id W20260917
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

# 39 个小类名 → 10 个大类（按店主 2026-08-20 定稿分类学）
MAJOR_OF = {
    "头饰": ["墨镜男", "墨镜", "棒球帽", "贝雷帽", "镜框", "头巾男"],
    "耳饰": ["男耳钉", "耳环", "耳钉"],
    "颈饰": ["古巴链", "锁骨链", "项链"],
    "腕饰": ["手链", "手环", "手表", "手串", "护腕"],
    "指饰": ["男戒指", "戒指男潮", "戒指"],
    "腰饰": ["皮带", "裤链", "腰链", "铆钉腰带"],
    "脚部": ["男袜", "篮球袜男", "潮袜男", "袜子"],
    "服饰小物": ["胸针", "徽章", "肩章"],
    "挂饰": ["钥匙扣男", "钥匙链", "钥匙扣", "眼镜链", "屁帘", "钛合金钥匙扣"],
    "颈巾方巾": ["方巾", "方巾男"],
}
SUB_TO_MAJOR = {s: m for m, subs in MAJOR_OF.items() for s in subs}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch-id", default="W20260917")
    ap.add_argument("--db", default=os.path.join(BASE, "data", "selection.db"))
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    # 价带只在配置显式启用时才有意义（现行配置为 None，停用价位上限）
    from v2.config_v2 import v2_config
    _band = v2_config().get("price_band")
    BAND = None
    if _band:
        try:
            BAND = (float(_band[0]), float(_band[1]))
        except (TypeError, ValueError, IndexError):
            BAND = None

    conn = sqlite3.connect(a.db)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM products WHERE batch_id=? ORDER BY total_score DESC", (a.batch_id,))]
    conn.close()
    if not rows:
        print(f"批次 {a.batch_id} 无记录")
        return 1

    # 去重：同链接只留分数最高的一条（历史批次存在重复抓取）
    seen, uniq, dup = set(), [], 0
    for r in rows:
        key = (r.get("product_url") or "") or (r.get("product_name") or "")
        if key in seen:
            dup += 1
            continue
        seen.add(key)
        uniq.append(r)

    by_major: dict = {}
    unmapped = []
    for r in uniq:
        cat = (r.get("category_id") or "").strip()
        major = SUB_TO_MAJOR.get(cat)
        if not major:
            unmapped.append(r)
            continue
        by_major.setdefault(major, {}).setdefault(cat, []).append(r)

    # 数据质量实测（作为「不要直接下单」的量化依据）
    import re as _re
    dom = {}
    for r in uniq:
        m = _re.search(r"https?://([^/]+)/", (r.get("product_url") or ""))
        d = m.group(1) if m else "无链接"
        dom[d] = dom.get(d, 0) + 1
    n_xhs = sum(v for k, v in dom.items() if "xiaohongshu" in k or "xhslink" in k)
    n_band = (sum(1 for r in uniq if BAND[0] <= float(r.get("price") or 0) <= BAND[1])
              if BAND else None)
    costs = [float(r["sourcing_cost"]) for r in uniq if r.get("sourcing_cost") is not None]
    n_cheap = sum(1 for x in costs if x < 5)
    if BAND:
        price_line = (f"> - 价格：{n_band}/{len(uniq)} 件落在配置价带 "
                      f"¥{BAND[0]:.0f}-{BAND[1]:.0f} 内（该价带来自配置，非本脚本设定）；")
    else:
        price_line = ("> - 价格：现行配置已停用价位上限（price_band=None），"
                      "本清单**不按价位判定不合定位**；")

    out = [
        f"# 历史已审清单（{a.batch_id}）— 覆盖全大类",
        "",
        f"- 原始记录 {len(rows)} 条，去重后 **{len(uniq)}** 条（重复 {dup} 条）",
        f"- 覆盖大类 **{len(by_major)}/{len(MAJOR_OF)}**，小类 "
        f"**{len({c for v in by_major.values() for c in v})}**",
        "- 状态：当时均为 FULLY_APPROVED（两步审核已通过）",
        "",
        "> ⚠️ **这份清单只用于对照「以前的覆盖广度」，不能直接当推荐下单。实测数据质量：**",
        f"> - 链接：{n_xhs} 条是**小红书/不可购买页面**，其余为淘宝链接；"
        "且这批从未做过链接活性核验（你反馈过「点开显示下架」，这批同样有风险）；",
        price_line,
        f"> - 进货价：{n_cheap}/{len(costs)} 件低于 ¥5（品类级估算，不是逐件货源），"
        "所以毛利普遍虚高，实际利润必须重新核；",
        "",
        "---",
        "",
    ]
    for major in MAJOR_OF:
        subs = by_major.get(major) or {}
        if not subs:
            continue
        n = sum(len(v) for v in subs.values())
        out.append(f"## {major}（{n} 件 / {len(subs)} 小类）")
        out.append("")
        for cat, items in sorted(subs.items(), key=lambda kv: -len(kv[1])):
            out.append(f"### {cat}（{len(items)} 件）")
            for r in items:
                price = r.get("price") or 0
                flag = "" if (not BAND or BAND[0] <= price <= BAND[1]) else " ⚠️价带外"
                out.append(
                    f"- {r.get('product_name') or '(无标题)'}｜¥{price}{flag}"
                    f"｜成本 {r.get('sourcing_cost')}｜分 {r.get('total_score')}"
                    f"｜{r.get('recommendation')}"
                    f"｜{r.get('product_url') or '-'}")
            out.append("")
    if unmapped:
        out.append(f"## 未映射小类（{len(unmapped)} 件，需人工归类）")
        for r in unmapped:
            out.append(f"- [{r.get('category_id')}] {r.get('product_name')}｜¥{r.get('price')}"
                       f"｜{r.get('product_url') or '-'}")
        out.append("")

    out_path = a.out or os.path.join(BASE, "data", "exports",
                                     f"{a.batch_id}_历史已审清单.md")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    print(json.dumps({"batch_id": a.batch_id, "raw": len(rows), "unique": len(uniq),
                      "dup": dup, "majors": len(by_major),
                      "subs": len({c for v in by_major.values() for c in v}),
                      "unmapped": len(unmapped), "out": out_path,
                      "unmapped_cats": sorted({r.get("category_id") for r in unmapped})},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
