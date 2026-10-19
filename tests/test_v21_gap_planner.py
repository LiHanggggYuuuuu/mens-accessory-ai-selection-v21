# -*- coding: utf-8 -*-
"""T06：缺口优先级、公平轮询、视觉容量（AC11/AC26）。"""
from __future__ import annotations

import unittest

from v2 import config_v2, planner, visual


def _cov(depth: dict) -> dict:
    return {"selected": {"depth": dict(depth)}}


class T06GapPlanner(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(config_v2.v2_config())
        self.cfg["query_variants"] = {"棒球帽": ["棒球帽 男", "韩版棒球帽", "硬顶棒球帽"]}

    def test_AC11_零款优先且公平轮询(self):
        cov = _cov({"棒球帽": 0, "渔夫帽": 1, "冷帽": 2, "贝雷帽": 3})
        tasks = planner.build_gap_tasks(cov, {}, self.cfg)
        prios = [t["priority"] for t in tasks]
        self.assertEqual(prios[0], 0, "0 件的类必须排最前")
        self.assertNotIn(3, prios, "有缺口时不排扩款")
        # 同一小类内部按变体顺序
        hat = [t for t in tasks if t["subcategory_id"] == "棒球帽"]
        self.assertEqual(hat[0]["query"], "棒球帽")
        self.assertEqual(hat[0]["needs"], 3)

    def test_AC11b_补词不足要披露不伪造(self):
        cov = _cov({"贝雷帽": 0})
        cfg = dict(self.cfg, query_variants={})
        tasks = planner.build_gap_tasks(cov, {}, cfg)
        self.assertTrue(tasks[0]["variants_incomplete"], "只有核心词时必须说明补词不足")

    def test_AC26_筛选后剩1款要补2(self):
        cov = _cov({"棒球帽": 1})
        tasks = planner.build_gap_tasks(cov, {}, self.cfg)
        self.assertTrue(tasks)
        self.assertEqual(tasks[0]["shortfall"], 2)
        self.assertEqual(tasks[0]["reason"], planner.GAP_REASON_ONE)

    def test_不可用来源不排任务(self):
        cov = _cov({"棒球帽": 0})
        health = {"shopme": {"auth_status": "AUTH_REQUIRED", "live_verified": False,
                            "implementation_status": "AUTH_REQUIRED"}}

        class S:
            source_id = "shopme"

        tasks = planner.build_gap_tasks(cov, health, self.cfg, sources=[S()])
        self.assertTrue(tasks)
        self.assertEqual(tasks[0]["blocked_reason"], planner.GAP_BLOCKED_AUTH)
        self.assertEqual(tasks[0]["source_candidates"], [])

    def test_已试词不重复(self):
        cov = _cov({"棒球帽": 0})
        hist = [{"subcategory_id": "棒球帽", "last_handled_at": "2026-10-19T10:00:00",
                 "tried_queries": ["棒球帽", "棒球帽 男"]}]
        tasks = planner.build_gap_tasks(cov, {}, self.cfg, history=hist)
        self.assertEqual([t["query"] for t in tasks], ["韩版棒球帽", "硬顶棒球帽"],
                         "已试过的词不重复；剩余变体按顺序补")

    # ---- AC11：156 目标 vs 额度上限，先报不足 ----
    def test_AC11c_视觉容量不足先报告(self):
        scope = {"subcategories": [f"s{i}" for i in range(52)]}
        cands = [{"visual_known": False} for _ in range(156)]
        # 额度显式给 60，验证的是「不足先报告」的逻辑，不绑死产品默认值
        cfg = dict(self.cfg, visual_call_limit=60)
        cap = visual.estimate_capacity(scope, cands, {"visual_used": 0}, cfg)
        self.assertEqual(cap["target_visual_evals"], 156)
        self.assertEqual(cap["need_new"], 156)
        self.assertEqual(cap["remaining"], 60)
        self.assertEqual(cap["shortfall"], 96)
        self.assertEqual(cap["verdict"], "CAPACITY_SHORT")
        self.assertEqual(cap["fair_quota_per_sub"], 1, "52 类轮询，每类先 1 次")
        self.assertIn("不降低视觉门槛", cap["note"])

    def test_默认视觉额度100件可覆盖10类深采样(self):
        """2026-10-19 店主拍板 60→100：稳定模式 ×3，100 件 = 300 次调用。"""
        self.assertEqual(config_v2.v2_config()["visual_call_limit"], 100)
        scope = {"subcategories": [f"s{i}" for i in range(10)]}
        cands = [{"visual_known": False} for _ in range(100)]
        cap = visual.estimate_capacity(scope, cands, {"visual_used": 0},
                                       config_v2.v2_config())
        self.assertEqual(cap["remaining"], 100)
        self.assertEqual(cap["shortfall"], 0)
        self.assertEqual(cap["verdict"], "CAPACITY_OK")
        self.assertEqual(cap["fair_quota_per_sub"], 10, "10 类各 10 件")

    def test_视觉容量复用缓存可减少新调用(self):
        scope = {"subcategories": ["a", "b"]}
        cands = [{"visual_known": True} for _ in range(5)] + [{"visual_known": False}]
        # 已被用了 55 件（额度显式 60）→ 剩 5 件，刚好够那 1 件新评
        cap = visual.estimate_capacity(scope, cands, {"visual_used": 55},
                                       dict(self.cfg, visual_call_limit=60))
        self.assertEqual(cap["reusable"], 5)
        self.assertEqual(cap["need_new"], 1)
        self.assertEqual(cap["remaining"], 5)
        self.assertEqual(cap["verdict"], "CAPACITY_OK")


if __name__ == "__main__":
    unittest.main()
