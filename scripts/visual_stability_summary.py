# -*- coding: utf-8 -*-
"""汇总边界带复评实验：单次判定 vs 中位数/多数表决的稳定性对比。"""
import json
import os
import statistics as st

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
rows = json.load(open(os.path.join(BASE, ".run_tmp", "flip_retest.json"), encoding="utf-8"))

print(f"{'小类':8} {'商品':10} {'run1':>4} {'run2':>4} {'3次复评':>18} {'中位':>4} {'中位判定':>6}")
for o in rows:
    s = ",".join(str(x) for x in o["scores"])
    print(f"{o['sub']:8} {o['pid']:10} {o['s1']:>4.0f} {o['s2']:>4.0f} {s:>18} "
          f"{o['median']:>4} {'过' if o['median_pass'] else '不过':>6}")

n = len(rows)
pass_r1 = sum(1 for o in rows if o["s1"] >= 12)
pass_r2 = sum(1 for o in rows if o["s2"] >= 12)
pass_med = sum(1 for o in rows if o["median_pass"])
pass_maj = sum(1 for o in rows if o["majority_pass"])
all_scores = [x for o in rows for x in o["scores"] if isinstance(x, (int, float))]
print()
print(f"n={n}  单次run1过={pass_r1}  单次run2过={pass_r2}  中位过={pass_med}  多数过={pass_maj}")
print(f"复评 3 次内部极差：均值 {st.mean([max([x for x in o['scores'] if x is not None])-min([x for x in o['scores'] if x is not None]) for o in rows]):.2f} 分，"
      f"最大 {max(max([x for x in o['scores'] if x is not None])-min([x for x in o['scores'] if x is not None]) for o in rows)} 分")
print(f"复评样本 σ={st.pstdev(all_scores):.2f}")
print(f"中位与多数表决一致：{sum(1 for o in rows if o['median_pass']==o['majority_pass'])}/{n}")
