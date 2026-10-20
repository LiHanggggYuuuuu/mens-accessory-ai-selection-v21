# -*- coding: utf-8 -*-
"""批发价 → 零售价推导与价位带落点（不联网）。

单测要钉住的两条纪律：
1. **价格带未设限（None）时不得给出任何带结论** —— 店主拍板不设限，
   若这里偷偷按 50–300 判定，会把「价格看起来不合适」变成隐藏闸门；
2. **缺价不猜、非法倍率直接报错** —— 用 0 或空价算出「毛利 100%」是最典型的假结论。
"""
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from v2 import pricing  # noqa: E402


class TestEstimateRetail(unittest.TestCase):

    def test_区间按倍率放大(self):
        e = pricing.estimate_retail(10.0, 12.0, markup=3.0)
        self.assertEqual((e["retail_low"], e["retail_high"]), (30.0, 36.0))
        self.assertEqual((e["cost_low"], e["cost_high"]), (10.0, 12.0))

    def test_只有最低价时按单价处理(self):
        e = pricing.estimate_retail(10.99, None, markup=3.0)
        self.assertEqual((e["retail_low"], e["retail_high"]), (32.97, 32.97))

    def test_缺价不猜(self):
        e = pricing.estimate_retail(None, None)
        self.assertIsNone(e["retail_low"])
        self.assertEqual(e["reason"], "缺有效进价")

    def test_零价视为无效(self):
        self.assertIsNone(pricing.estimate_retail(0, 0)["retail_low"])

    def test_非法倍率抛错(self):
        with self.assertRaises(ValueError):
            pricing.estimate_retail(10, 12, markup=0)

    def test_默认倍率是店主拍板的3_5(self):
        """钉住决策：2026-10-20 店主取 3.5。改这个常量必须同时改这条用例，
        否则报告里的结论会跟着变而没人发现。"""
        self.assertEqual(pricing.MARKUP_CONSERVATIVE, 3.5)
        e = pricing.estimate_retail(10.0)
        self.assertEqual(e["retail_low"], 35.0)
        self.assertEqual(pricing.MARKUP_AGGRESSIVE, 5.0)
        with self.assertRaises(ValueError):
            pricing.estimate_retail(10, 12, markup=-2)

    def test_高价低于低价时被修正(self):
        e = pricing.estimate_retail(12.0, 10.0, markup=2.0)
        self.assertLessEqual(e["retail_low"], e["retail_high"])


class TestRequiredMarkup(unittest.TestCase):

    def test_按最高进价算最乐观倍率(self):
        # ¥0.9 卖到 ¥50 需要 55.6 倍 —— 这不是定价策略问题，是货源档次不匹配
        self.assertEqual(pricing.required_markup(0.5, 0.9, 50), 55.6)

    def test_正常货源的倍率个位数(self):
        self.assertEqual(pricing.required_markup(24.5, 25.5, 50), 2.0)

    def test_缺价或没有价格带时返回None(self):
        self.assertIsNone(pricing.required_markup(None, None, 50))
        self.assertIsNone(pricing.required_markup(10, 12, None))


class TestBandPosition(unittest.TestCase):

    def test_未设价格带一律UNKNOWN(self):
        self.assertEqual(pricing.band_position(30, 36, None), pricing.POS_UNKNOWN)
        self.assertEqual(pricing.band_position(30, 36, []), pricing.POS_UNKNOWN)

    def test_四档落点(self):
        self.assertEqual(pricing.band_position(2.5, 4.5, (50, 300)), pricing.POS_BELOW)
        self.assertEqual(pricing.band_position(73.5, 76.5, (50, 300)), pricing.POS_WITHIN)
        self.assertEqual(pricing.band_position(400, 500, (50, 300)), pricing.POS_ABOVE)
        self.assertEqual(pricing.band_position(46.8, 70.8, (50, 300)), pricing.POS_STRADDLE)

    def test_等于下限算带内(self):
        self.assertEqual(pricing.band_position(50, 60, (50, 300)), pricing.POS_WITHIN)


class TestRetailEconomics(unittest.TestCase):

    def test_低价货三倍加价被判硬拒(self):
        # ¥0.5–0.9 三倍卖 ¥1.5–2.7，¥3 运费就吃穿 —— 与「视觉 15 分」无关
        e = pricing.retail_economics(0.5, 0.9, markup=3.0, band=(50, 300))
        self.assertEqual(e["verdict"], pricing.VERDICT_HARD_REJECT)
        self.assertLess(e["conservative_rate"], 0)
        self.assertEqual(e["band_position"], pricing.POS_BELOW)

    def test_中价货三倍加价可通过(self):
        e = pricing.retail_economics(24.5, 25.5, markup=3.0, band=(50, 300))
        self.assertEqual(e["verdict"], pricing.VERDICT_PASS)
        self.assertEqual(e["band_position"], pricing.POS_WITHIN)

    def test_不设价格带时不算落点但仍算毛利(self):
        e = pricing.retail_economics(24.5, 25.5, markup=3.0, band=None)
        self.assertEqual(e["band_position"], pricing.POS_UNKNOWN)
        self.assertIsNotNone(e["conservative_rate"])

    def test_缺价时不给结论(self):
        e = pricing.retail_economics(None, None, markup=3.0, band=(50, 300))
        self.assertEqual(e["verdict"], pricing.VERDICT_UNKNOWN)
        self.assertIsNone(e["conservative_rate"])


class TestSummarizeRetail(unittest.TestCase):

    def test_按倍率分档计数(self):
        rows = [{"price_low": 0.5, "price_high": 0.9},
                {"price_low": 24.5, "price_high": 25.5}]
        s = pricing.summarize_retail(rows, band=(50, 300), markups=(3.0, 5.0))
        self.assertEqual(s["counts"][3.0][pricing.VERDICT_HARD_REJECT], 1)
        self.assertEqual(s["counts"][3.0][pricing.VERDICT_PASS], 1)
        self.assertIn("不参与选款判定", s["note"])

    def test_默认档位跟随配置(self):
        """默认 markups 必须来自常量，不能写死 3.0（否则改配置后报告悄悄不变）。"""
        s = pricing.summarize_retail([{"price_low": 10.0}], band=(50, 300))
        self.assertEqual(s["markups"],
                         [pricing.MARKUP_CONSERVATIVE, pricing.MARKUP_AGGRESSIVE])

    def test_成本口径来自常量(self):
        """运费必须走 ASSUMED_SHIPPING_COST，不允许各调用点各写一份。"""
        s = pricing.summarize_retail([{"price_low": 10.0}], band=(50, 300))
        self.assertEqual(s["shipping_cost"], pricing.ASSUMED_SHIPPING_COST)
        self.assertEqual(s["shipping_cost_source"], pricing.SHIPPING_COST_SOURCE)


class TestShippingSensitivity(unittest.TestCase):
    """运费是唯一「买了才知道」的成本，必须给出稳健性而非单点值。"""

    def test_任何运费都亏的款被判ALWAYS_REJECT(self):
        s = pricing.shipping_sensitivity([{"price_low": 0.5, "price_high": 0.9}],
                                         band=(50, 300))
        self.assertEqual(s["items"][0]["robust"], pricing.ROBUST_ALWAYS_REJECT)

    def test_任何运费都过的款被判ALWAYS_PASS(self):
        s = pricing.shipping_sensitivity([{"price_low": 24.5, "price_high": 25.5}],
                                         band=(50, 300))
        self.assertEqual(s["items"][0]["robust"], pricing.ROBUST_ALWAYS_PASS)

    def test_结论随运费翻转的款被判SENSITIVE并给出翻转区间(self):
        # ¥1.5 进价 × 3.5 = ¥5.25：运费越低越可能过 10% 门槛
        s = pricing.shipping_sensitivity([{"price_low": 1.5}], band=(50, 300))
        it = s["items"][0]
        self.assertEqual(it["robust"], pricing.ROBUST_SENSITIVE)
        self.assertTrue(it["flips"], "跨门槛却未记录翻转区间")
        lo, hi = it["flips"][0]["between"]
        self.assertLess(lo, hi)

    def test_运费越低越容易通过(self):
        """单调性：同款在同倍率下，运费下降不应让判定变差。"""
        s = pricing.shipping_sensitivity([{"price_low": 1.63}],
                                         costs=(4.0, 3.5, 3.0, 2.5, 2.0), band=(50, 300))
        rates = [s["items"][0]["by_cost"][c]["conservative_rate"]
                 for c in s["costs"]]
        self.assertEqual(rates, sorted(rates), f"运费下降贡献率未上升：{rates}")

    def test_缺价不给结论(self):
        s = pricing.shipping_sensitivity([{"price_low": None}], band=(50, 300))
        self.assertEqual(s["items"][0]["robust"], pricing.ROBUST_SENSITIVE)
        for c in s["costs"]:
            self.assertEqual(s["items"][0]["by_cost"][c]["verdict"],
                             pricing.VERDICT_UNKNOWN)

    def test_空运费档抛错(self):
        with self.assertRaises(ValueError):
            pricing.shipping_sensitivity([{"price_low": 10.0}], costs=())

    def test_汇总计数自洽(self):
        rows = [{"price_low": 0.5}, {"price_low": 24.5}]
        s = pricing.shipping_sensitivity(rows, band=(50, 300))
        self.assertEqual(sum(s["robust_counts"].values()), len(rows))
        for c in s["costs"]:
            self.assertEqual(sum(s["counts_by_cost"][c].values()), len(rows))


if __name__ == "__main__":
    unittest.main()
