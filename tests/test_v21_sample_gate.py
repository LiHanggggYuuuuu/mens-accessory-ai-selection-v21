# -*- coding: utf-8 -*-
"""索样闸门：合格 ≠ 摸过实物（不联网）。

背景（2026-10-20）：义乌购商品图多为精修/渲染图，¥1.5 的合金戒指也能拿 14 分，
视觉分只评图。若「可采购」不要求验样，就会出现「图看着行 → 直接下单 → 实物不符」。
本闸门的两个不变量：
1. 空值/非法值**不许**被读成「已验样」；
2. 默认不启用（不打断存量调用方），显式开启后必须真的 VERIFIED 才放行。
"""
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from v2 import selection  # noqa: E402


def _sel(status=selection.SELECTED):
    return {"selection_status": status}


def _sourcing(**kw):
    base = {"product_grade_offer": True, "spec_known": True,
            "sourcing_link_state": "VALID"}
    base.update(kw)
    return base


class TestNormalizeSampleStatus(unittest.TestCase):

    def test_空值落到未索样(self):
        for v in (None, "", "  ", "unknown", "PENDING"):
            self.assertEqual(selection.normalize_sample_status(v),
                             selection.SAMPLE_NOT_REQUESTED, v)

    def test_大小写与空白被归一(self):
        self.assertEqual(selection.normalize_sample_status(" verified "),
                         selection.SAMPLE_VERIFIED)
        self.assertEqual(selection.normalize_sample_status("Rejected"),
                         selection.SAMPLE_REJECTED)


class TestPurchaseReadySampleGate(unittest.TestCase):

    def test_默认不启用闸门_保持旧口径(self):
        r = selection.purchase_ready(_sel(), _sourcing(), margin_passed=True)
        self.assertTrue(r["purchase_ready"])
        self.assertNotIn(selection.P_SAMPLE, r["checks"])

    def test_开启后未验样不放行(self):
        r = selection.purchase_ready(_sel(), _sourcing(sample_status="REQUESTED"),
                                     margin_passed=True, require_sample=True)
        self.assertFalse(r["purchase_ready"])
        self.assertIn(selection.P_SAMPLE, r["missing"])

    def test_开启后缺字段也不放行(self):
        r = selection.purchase_ready(_sel(), _sourcing(), margin_passed=True,
                                     require_sample=True)
        self.assertFalse(r["purchase_ready"])
        self.assertEqual(r["sample_status"], selection.SAMPLE_NOT_REQUESTED)

    def test_已验样且其余全过才可采购(self):
        r = selection.purchase_ready(_sel(), _sourcing(sample_status="VERIFIED"),
                                     margin_passed=True, require_sample=True)
        self.assertTrue(r["purchase_ready"])
        self.assertEqual(r["sample_status"], selection.SAMPLE_VERIFIED)

    def test_验样被拒不放行(self):
        r = selection.purchase_ready(_sel(), _sourcing(sample_status="REJECTED"),
                                     margin_passed=True, require_sample=True)
        self.assertFalse(r["purchase_ready"])

    def test_未合格时任何索样状态都不放行(self):
        r = selection.purchase_ready(_sel(selection.NEEDS_REVIEW),
                                     _sourcing(sample_status="VERIFIED"),
                                     margin_passed=True, require_sample=True)
        self.assertFalse(r["purchase_ready"])
        self.assertIn("SELECTION_NOT_SELECTED", r["missing"])


if __name__ == "__main__":
    unittest.main()
