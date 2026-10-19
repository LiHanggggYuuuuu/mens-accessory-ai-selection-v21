# -*- coding: utf-8 -*-
"""视觉「重复取中位数」判定（assess_stable）的不变量。

背景（2026-10-19 实测）：同图单次评分 σ≈2.26，20% 在 12 分门槛两侧翻转。
因此稳定性模式必须：只用有效样本算中位数、失败样本不补 0、保留每份失败原因。
全部用 mock，不联网、不调模型。
"""
import os
import sys
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "skills", "product-scorecard", "scripts"))

import visual_assess  # noqa: E402

PRODUCT = {"product_name": "测试商品", "image_url": "http://example.com/a.jpg"}


def _ok(score, tag="美式复古", design=None, texture=None, size=False):
    return {"product_name": "测试商品", "status": "ok", "visual_score": score,
            "design_score": score // 2 if design is None else design,
            "texture_score": score // 2 if texture is None else texture,
            "size_score": 4 if size else 0, "has_size_param": size, "style_tag": tag}


class TestAssessStable(unittest.TestCase):
    def setUp(self):
        self._patch = mock.patch.object(visual_assess, "assess_one")
        self.mock_one = self._patch.start()
        self.addCleanup(self._patch.stop)

    def _seq(self, *results):
        self.mock_one.side_effect = list(results)

    def test_取中位数而非均值(self):
        self._seq(_ok(13), _ok(9), _ok(14))
        r = visual_assess.assess_stable(PRODUCT, repeats=3, interval=0)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["visual_score"], 13)       # 中位 13，均值 12 会高估
        self.assertEqual(r["samples"], [13, 9, 14])
        self.assertEqual(r["attempts"], 3)

    def test_失败样本不补0且全部失败才missing(self):
        self._seq(_ok(11), {"status": "missing", "reason": "模型 429"}, _ok(13))
        r = visual_assess.assess_stable(PRODUCT, repeats=3, interval=0)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["valid_samples"], 2)
        self.assertEqual(r["samples"], [11, 13])
        self.assertEqual(r["visual_score"], 12)       # 只按 11/13 取中位，不受失败影响

    def test_全部失败如实报原因(self):
        self._seq({"status": "missing", "reason": "无商品图片"},
                  {"status": "missing", "reason": "模型 429"})
        r = visual_assess.assess_stable(PRODUCT, repeats=2, interval=0)
        self.assertEqual(r["status"], "missing")
        self.assertIn("429", r["reason"])
        self.assertIn("无商品图片", r["reason"])       # 多种原因都保留

    def test_风格按多数票(self):
        self._seq(_ok(10, tag="嘻哈"), _ok(12, tag="嘻哈"), _ok(9, tag="暗黑"))
        r = visual_assess.assess_stable(PRODUCT, repeats=3, interval=0)
        self.assertEqual(r["style_tag"], "嘻哈")

    def test_标记边界不稳(self):
        self._seq(_ok(13), _ok(10), _ok(11))
        r = visual_assess.assess_stable(PRODUCT, repeats=3, interval=0)
        self.assertTrue(r["unstable"])
        self.assertEqual(r["agreement"], 0.33)        # 3 次只有 1 次过 12
        self.assertEqual(r["pass_ratio"], 0.33)       # 同值新名，语义更清楚

    def test_稳定过线不算不稳(self):
        self._seq(_ok(13), _ok(14), _ok(15))
        r = visual_assess.assess_stable(PRODUCT, repeats=3, interval=0)
        self.assertFalse(r["unstable"])
        self.assertEqual(r["agreement"], 1.0)

    def test_无图直接missing不调用(self):
        r = visual_assess.assess_stable({"product_name": "x", "image_url": ""}, repeats=3,
                                        interval=0)
        self.assertEqual(r["status"], "missing")
        self.mock_one.assert_not_called()

    def test_repeats为1时等同单次(self):
        self._seq(_ok(12))
        r = visual_assess.assess_stable(PRODUCT, repeats=1, interval=0)
        self.assertEqual(r["attempts"], 1)
        self.assertEqual(r["visual_score"], 12)


if __name__ == "__main__":
    unittest.main()
