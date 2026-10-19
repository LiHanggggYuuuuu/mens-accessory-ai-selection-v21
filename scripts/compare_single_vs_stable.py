# -*- coding: utf-8 -*-
"""对比「单次视觉」与「3 次中位数」两种判定下的选款结果。

用途：回答「3 款/类」是真做不到，还是被单次评分的噪声/额度卡住。
只读两份试点结果 JSON，不联网。
"""
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(path):
    with open(os.path.join(BASE, path), encoding="utf-8") as f:
        return json.load(f)


def flatten(res):
    out = {}
    for c in res["categories"]:
        for p in c["products"]:
            out[p["product_id"]] = {
                "sub": c["subcategory"], "title": p["title"],
                "score": p["visual_score"], "status": p["selection_status"],
                "samples": p.get("visual_samples"),
                "agreement": p.get("visual_pass_ratio", p.get("visual_agreement")),
                "unstable": p.get("visual_unstable"),
                "tier": p.get("availability_tier"),
                "url": p.get("product_url"),
            }
    return out


single = load("data/pilot_no_shopme/reports/pilot_result.json")
stable = load("data/pilot_no_shopme/reports/stable3/pilot_result.json")
a, b = flatten(single), flatten(stable)
common = sorted(set(a) & set(b), key=lambda k: (b[k]["sub"], -(b[k]["score"] or 0)))

print(f"run2(单次) 商品 {len(a)}；stable3(中位3次) 商品 {len(b)}；共同 {len(common)}")
print()
print(f"{'小类':6} {'商品':10} {'单次':>4} {'中位':>4} {'样本':>14} {'一致':>5} {'单次判定':>10} {'中位判定':>10}")
for pid in common:
    x, y = a[pid], b[pid]
    s = ",".join(str(v) for v in (y["samples"] or []))
    print(f"{y['sub']:6} {pid:10} {str(x['score']):>4} {str(y['score']):>4} {s:>14} "
          f"{str(y['agreement']):>5} {x['status'][:10]:>10} {y['status'][:10]:>10}")

print()
for label, res in (("单次(run2)", single), ("中位3次(stable3)", stable)):
    print(f"== {label} ==")
    for c in res["categories"]:
        f = c["funnel"]
        print(f"  {c['subcategory']:6} 详情{f['detail_checked']:>3} 视觉≥12 {f['visual_pass_12']:>2} "
              f"可售{f['availability_available']:>3} 款式{f['unique_styles']:>2} "
              f"合格 {f['selected']} | {c['blocker'][:50]}")
    print(f"  合计合格 {res['total_selected']}")
