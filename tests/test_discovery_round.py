# -*- coding: utf-8 -*-
"""新小类发现的候选过滤（恢复方案 §8 任务 8）。"""
import importlib.util
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

_spec = importlib.util.spec_from_file_location(
    "discovery_round", os.path.join(BASE, "scripts", "discovery_round.py"))
dr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dr)


TITLES = [{"title": t, "keyword": "男士项链", "product_id": "1"} for t in [
    "男士钛钢项链 转运珠吊坠", "黄金转运珠手链", "山文甲转运珠项链",
    "转运珠护身符挂件", "沉香转运珠手串",
    "毛绒公仔钥匙扣", "吧唧徽章周边", "耳夹式蓝牙耳机", "医用外科口罩",
]]


class TestVerify(unittest.TestCase):
    def _pending(self, words):
        return {"new_candidates": [{"word": w, "reason": "x"} for w in words]}

    def test_低频词被剔除(self):
        p = dr.verify_candidates(self._pending(["仅出现一次的词"]), TITLES, 5)
        self.assertEqual(p["new_candidates"], [])
        self.assertEqual(p["_verify"]["dropped_below_threshold"], 1)

    def test_非配饰领域被剔除(self):
        p = dr.verify_candidates(self._pending(["毛绒公仔", "吧唧", "耳夹式耳机", "外科口罩"]),
                                 TITLES, 5)
        self.assertEqual(p["new_candidates"], [])
        self.assertGreaterEqual(p["_verify"]["dropped_non_accessory_domain"], 4)

    def test_已覆盖小类不算新品类(self):
        p = dr.verify_candidates(self._pending(["项链", "手链", "戒指"]), TITLES, 1)
        self.assertEqual(p["new_candidates"], [])
        self.assertEqual(p["_verify"]["dropped_already_covered"], 3)

    def test_合规候选保留并回填供给(self):
        p = dr.verify_candidates(self._pending(["转运珠"]), TITLES, 5)
        self.assertEqual([c["word"] for c in p["new_candidates"]], ["转运珠"])
        c = p["new_candidates"][0]
        self.assertEqual(c["supply_count"], 5)
        self.assertEqual(c["supply_scope"], "OBSERVED_SAMPLE")
        self.assertTrue(c["evidence"]["titles"], "必须带代表标题供店主判断")

    def test_按供给排序(self):
        titles = (TITLES + [{"title": "丝巾桑蚕丝方巾", "keyword": "男士方巾", "product_id": "2"}] * 6)
        p = dr.verify_candidates(self._pending(["转运珠", "丝巾"]), titles, 5)
        self.assertEqual(p["new_candidates"][0]["word"], "丝巾")


if __name__ == "__main__":
    unittest.main()
