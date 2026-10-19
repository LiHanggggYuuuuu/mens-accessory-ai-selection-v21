# -*- coding: utf-8 -*-
"""T03：主分类、款式去重、三层覆盖（AC02/03/04/05/30 + 52×3 fixture）。"""
from __future__ import annotations

import unittest

from v2 import config_v2, identity
from v2.categories import load_registry
from v2.coverage import SELECTED, compute_v21_coverage


def _scope(cfg=None):
    reg = load_registry()
    subs = reg.enabled_subcategory_ids()
    majors = {m: [s.subcategory_id for s in subs_] for m, subs_ in reg.majors.items()}
    return {"subcategories": subs, "majors": majors,
            "category_version": (cfg or config_v2.v2_config()).get("category_version")}


def _rec(key, sub, *, status=SELECTED, sourcing="UNKNOWN", title=None,
         cluster="auto", pending=False, research=False, avail="UNKNOWN"):
    cl = identity.style_cluster_key(title or f"商品{key}") if cluster == "auto" else cluster
    return {"product_key": key, "primary_subcategory_id": sub,
            "selection_status": status, "sourcing_status": sourcing,
            "style_cluster_id": cl, "qualified_pending_availability": pending,
            "is_research_candidate": research, "availability_status": avail}


class T03Coverage(unittest.TestCase):
    def setUp(self):
        self.cfg = config_v2.v2_config()
        self.scope = _scope(self.cfg)
        self.subs = self.scope["subcategories"]

    def test_AC02_空小类不覆盖任何类(self):
        cov = compute_v21_coverage([_rec("taobao:1", "", title="未知商品")],
                                   self.scope, self.cfg)
        self.assertEqual(cov["selected"]["count"], 0)
        self.assertEqual(cov["raw"]["count"], 0)
        self.assertEqual(cov["goal"]["rate_over_all_slots"], 0.0)

    def test_AC03_原始齐但合格只5大类时goal为假(self):
        recs = []
        for i, sub in enumerate(self.subs):          # 52 类各 1 件（原始齐）
            recs.append(_rec(f"taobao:r{i}", sub, status="NEEDS_REVIEW", title=f"原始{i}"))
        # 只让 5 个大类各有 3 件合格款
        five = list(self.scope["majors"])[:5]
        n = 0
        for mid in five:
            for sub in self.scope["majors"][mid][:1]:
                for k in range(3):
                    n += 1
                    recs.append(_rec(f"taobao:s{n}", sub, title=f"合格{mid}{sub}{k}"))
        cov = compute_v21_coverage(recs, self.scope, self.cfg)
        self.assertEqual(cov["raw"]["subcategories_covered"], 52)
        self.assertEqual(cov["selected"]["major_coverage"], round(5 / 10, 4))
        self.assertFalse(cov["goal"]["selection_goal_met"])
        self.assertEqual(cov["selected"]["subcategories_meeting_target"], 5)

    def test_AC04_同款多链接与多颜色只算一款(self):
        titles = ["男士钛钢古巴链 银色", "男士钛钢古巴链 金色", "男士钛钢古巴链 黑色"]
        recs = [_rec(f"taobao:{i}", "古巴链", title=t) for i, t in enumerate(titles)]
        # 不同设计才分别计数
        recs.append(_rec("taobao:9", "古巴链", title="男士编织皮革古巴链"))
        cov = compute_v21_coverage(recs, self.scope, self.cfg)
        self.assertEqual(cov["raw"]["count"], 4, "身份仍是 4 件")
        self.assertEqual(cov["selected"]["depth"]["古巴链"], 2, "颜色变体算 1 款")

    def test_AC05_一款只填一个主槽位(self):
        rec = _rec("taobao:5", "素圈", title="925银素圈戒指")
        rec["secondary_subcategory_ids"] = ["戒指"]
        cov = compute_v21_coverage([rec], self.scope, self.cfg)
        self.assertEqual(cov["selected"]["depth"]["素圈"], 1)
        self.assertEqual(cov["selected"]["depth"]["戒指"], 0)

    def test_AC30_豁免不改原始分母(self):
        cov = compute_v21_coverage([], self.scope, self.cfg)
        self.assertEqual(cov["goal"]["rate_over_all_slots"], 0.0)
        ex = [{"subcategory_id": self.subs[0], "reason": "本轮店主确认豁免",
               "confirmed_by": "店主", "confirmed_at": "2026-10-19T14:00:00"}]
        cov2 = compute_v21_coverage([], self.scope, self.cfg, exemptions=ex)
        self.assertEqual(cov2["goal"]["exempt_slots"], [self.subs[0]])
        self.assertEqual(cov2["goal"]["rate_over_all_slots"], 0.0, "原始达标率不变")
        self.assertIn(self.subs[1], cov2["goal"]["unmet_slots"])
        self.assertFalse(cov2["goal"]["selection_goal_met"])

    def test_fixture_52x3达标(self):
        recs = []
        for i, sub in enumerate(self.subs):
            for k in range(3):
                recs.append(_rec(f"taobao:{i}-{k}", sub, title=f"{sub}设计款{k}"))
        cov = compute_v21_coverage(recs, self.scope, self.cfg)
        self.assertEqual(cov["selected"]["count"], 156)
        self.assertEqual(cov["selected"]["depth_distribution"]["3+"], 52)
        self.assertEqual(cov["selected"]["major_coverage"], 1.0)
        self.assertTrue(cov["goal"]["selection_goal_met"])

    def test_AC26_筛选后从3减到1要补2(self):
        sub = self.subs[0]
        recs = [_rec(f"taobao:a{k}", sub, title=f"{sub}款{k}") for k in range(3)]
        # 两件后来被筛掉（超期/客群）
        recs[1]["selection_status"] = "NEEDS_REVIEW"
        recs[2]["selection_status"] = "REJECTED"
        cov = compute_v21_coverage(recs, self.scope, self.cfg)
        self.assertEqual(cov["selected"]["depth"][sub], 1)
        self.assertEqual(cov["selected"]["shortfall"][sub], 2)
        self.assertFalse(cov["goal"]["selection_goal_met"])

    def test_三层与待复核层分开计数(self):
        sub = self.subs[0]
        recs = [
            _rec("taobao:x1", sub, status="SELECTED", sourcing="CONFIRMED", title="款一"),
            _rec("taobao:x2", sub, status="NEEDS_REVIEW", pending=True, title="款二"),
            _rec("taobao:x3", sub, status="NEEDS_REVIEW", research=True, title="款三"),
            _rec("taobao:x4", sub, status="REJECTED", title="款四"),
        ]
        cov = compute_v21_coverage(recs, self.scope, self.cfg)
        self.assertEqual(cov["raw"]["count"], 4)
        self.assertEqual(cov["selected"]["count"], 1)
        self.assertEqual(cov["purchase_ready"]["count"], 1)
        self.assertEqual(cov["qualified_pending_availability"]["count"], 1)
        self.assertEqual(cov["research_candidates"]["count"], 1)
        self.assertEqual(cov["selection_status_counts"]["REJECTED"], 1)

    def test_款式簇键去色去尺码(self):
        a = identity.style_cluster_key("男士钛钢古巴链 银色 50cm")
        b = identity.style_cluster_key("男士钛钢古巴链 黑色 55cm")
        c = identity.style_cluster_key("男士手工编织皮绳项链")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)


if __name__ == "__main__":
    unittest.main()
