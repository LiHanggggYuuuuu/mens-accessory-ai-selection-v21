# -*- coding: utf-8 -*-
"""边界件补评的合样口径（不联网、不调模型）。

为什么单测这条：补评的结论完全取决于「新旧样本怎么合并」。若把补评结果覆盖旧样本，
或把失败样本补 0，中位数就会被悄悄拉偏，而报告上看不出来。
"""
import importlib.util
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def _load_mod():
    path = os.path.join(BASE, "scripts", "borderline_reassess.py")
    spec = importlib.util.spec_from_file_location("borderline_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


br = _load_mod()


class TestMergeSamples(unittest.TestCase):

    def test_合并后取全部样本的中位(self):
        # 旧 3 次 [10,13,13] 中位 13；补 [12,11] 后 5 次中位 12 —— 判定翻转
        m = br._merge_samples([10, 13, 13], [12, 11], threshold=12)
        self.assertEqual(m["samples"], [10, 13, 13, 12, 11])
        self.assertEqual(m["valid_samples"], 5)
        self.assertEqual(m["visual_score"], 12.0)
        self.assertEqual(m["pass_ratio"], 0.6)          # 13/13/12 过线，10/11 不过
        self.assertTrue(m["unstable"])

    def test_旧样本不被覆盖(self):
        old = [13, 13, 13]
        m = br._merge_samples(old, [12, 12], threshold=12)
        self.assertEqual(old, [13, 13, 13])             # 入参不被原地改
        self.assertEqual(m["visual_score"], 13.0)
        self.assertEqual(m["pass_ratio"], 1.0)
        self.assertFalse(m["unstable"])

    def test_分数一致但不过线时_pass_ratio_为零(self):
        m = br._merge_samples([11, 11, 11], [11, 11], threshold=12)
        self.assertEqual(m["visual_score"], 11.0)
        self.assertEqual(m["pass_ratio"], 0.0)          # 一致性不代表过线
        self.assertFalse(m["unstable"])

    def test_补评全失败时沿用旧样本(self):
        m = br._merge_samples([12, 13, 11], [], threshold=12)
        self.assertEqual(m["valid_samples"], 3)
        self.assertEqual(m["visual_score"], 12.0)

    def test_无任何有效样本时返回空(self):
        self.assertEqual(br._merge_samples([], [], threshold=12), {})

    def test_中位为半整数时不被截断(self):
        # 4 个样本的中位是两数均值，不能被 int() 截掉 .5 造成判定下移
        m = br._merge_samples([11, 12], [12, 13], threshold=12)
        self.assertEqual(m["visual_score"], 12.0)
        m2 = br._merge_samples([11, 12], [11, 12], threshold=12)
        self.assertEqual(m2["visual_score"], 11.5)
        self.assertFalse(m2["visual_score"] >= 12)      # 11.5 不过线，不许四舍五入


if __name__ == "__main__":
    unittest.main()
