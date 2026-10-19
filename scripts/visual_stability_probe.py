# -*- coding: utf-8 -*-
"""边界带复评实验：对跨 12 分门槛的商品各评 3 次，看多数表决/中位数是否稳定。

目的：量化「单次视觉评分」的不确定性对选款判定的影响，为是否合并提供依据。
不改任何门槛，只记录原始分数。
"""
import json
import os
import statistics as st
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "skills", "product-scorecard", "scripts"))
import visual_assess  # noqa: E402

REPEATS = 3
GAP = 3.0

rows = json.load(open(os.path.join(BASE, ".run_tmp", "borderline.json"), encoding="utf-8"))
# 只复评两轮判定翻转过的（12 分两侧摆动）
flip = [r for r in rows if (r["s1"] >= 12) != (r["s2"] >= 12)]
print(f"复评 {len(flip)} 件 × {REPEATS} 次", flush=True)

out = []
for r in flip:
    scores = []
    for i in range(REPEATS):
        if i:
            time.sleep(GAP)
        res = visual_assess.assess_one({"product_name": r["title"],
                                        "image_url": r["image_url"]})
        scores.append(res.get("visual_score"))
        print(f"  {r['sub']} {r['pid']} #{i+1} -> {res.get('visual_score')} "
              f"{res.get('status')}", flush=True)
    valid = [s for s in scores if isinstance(s, (int, float))]
    med = st.median(valid) if valid else None
    votes = sum(1 for s in valid if s >= 12)
    out.append({**r, "scores": scores, "median": med,
                "median_pass": bool(med is not None and med >= 12),
                "majority_pass": bool(valid and votes * 2 > len(valid))})
    time.sleep(GAP)

json.dump(out, open(os.path.join(BASE, ".run_tmp", "flip_retest.json"), "w",
                    encoding="utf-8"), ensure_ascii=False, indent=1)

stable = sum(1 for o in out if o["median_pass"] == o["majority_pass"])
print(json.dumps({
    "n": len(out),
    "median_agree_majority": stable,
    "median_pass": sum(1 for o in out if o["median_pass"]),
    "majority_pass": sum(1 for o in out if o["majority_pass"]),
    "run1_pass": sum(1 for o in out if o["s1"] >= 12),
    "run2_pass": sum(1 for o in out if o["s2"] >= 12),
}, ensure_ascii=False))
