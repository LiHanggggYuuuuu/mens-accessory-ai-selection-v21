# -*- coding: utf-8 -*-
"""52 小类标准分类（恢复方案 §8 任务 7）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2.taxonomy import (classify_or_unclassified, classify_subcategory,  # noqa: E402
                         evidence_quality, matched_specific_subcategories,
                         EV_AMBIGUOUS, EV_SOLID)


class TestTaxonomy(unittest.TestCase):
    def test_具体优先于泛化(self):
        self.assertEqual(classify_subcategory("钛钢古巴链项链")[0], "古巴链")
        self.assertEqual(classify_subcategory("蛇骨链 男款")[0], "蛇骨链")
        self.assertEqual(classify_subcategory("满钻锁骨链")[0], "锁骨链")

    def test_帽子细分(self):
        self.assertEqual(classify_subcategory("硬顶棒球帽")[0], "棒球帽")
        self.assertEqual(classify_subcategory("遮阳渔夫帽")[0], "渔夫帽")
        self.assertEqual(classify_subcategory("针织冷帽")[0], "冷帽")

    def test_腕饰细分(self):
        self.assertEqual(classify_subcategory("925银手链")[0], "手链")
        self.assertEqual(classify_subcategory("钛钢手环")[0], "手环")
        self.assertEqual(classify_subcategory("小叶紫檀手串")[0], "手串")
        self.assertEqual(classify_subcategory("机械手表")[0], "手表")

    def test_口罩链不被口罩误判(self):
        self.assertEqual(classify_subcategory("口罩链挂绳")[0], "口罩链")
        self.assertIsNone(classify_subcategory("一次性口罩50只")[0],
                          "纯口罩不是配饰，必须未分类")

    def test_命中不到即未分类(self):
        self.assertIsNone(classify_subcategory("数据线收纳盒")[0])
        self.assertEqual(classify_or_unclassified("数据线收纳盒"), "未分类")

    def test_口袋巾与方巾区分(self):
        self.assertEqual(classify_subcategory("男士西装口袋巾")[0], "口袋巾")
        self.assertEqual(classify_subcategory("印花方巾 bandana")[0], "bandana")

    def test_空标题安全(self):
        self.assertEqual(classify_subcategory(""), (None, ""))
        self.assertEqual(classify_or_unclassified(None), "未分类")

    def test_命中词可追溯(self):
        sid, kw = classify_subcategory("男士领带夹商务")
        self.assertEqual(sid, "领带夹")
        self.assertEqual(kw, "领带夹")

    # —— 证据强度：别让「第二种版型」被漏成确定证据 ——
    def test_前进帽算报童帽别名(self):
        """「前进帽」是 flat cap 的站内叫法，必须算第二个具体版型。

        不加这条别名时，标题「…前进帽贝雷帽…」只命中贝雷帽，
        会被当成贝雷帽的确定证据，把小类误升为 A 级（2026-10-20 实测）。
        """
        self.assertEqual(classify_subcategory("水洗前进帽 男")[0], "报童帽")
        t = "跨境专供-帽子男时尚水洗前进帽贝雷帽盖茨比运动帽子"
        self.assertEqual(sorted(matched_specific_subcategories(t)), ["报童帽", "贝雷帽"])
        self.assertEqual(evidence_quality(t, "贝雷帽"), EV_AMBIGUOUS)

    def test_单一版型才算确定证据(self):
        self.assertEqual(evidence_quality("复古毛呢贝雷帽 男", "贝雷帽"), EV_SOLID)
        self.assertEqual(evidence_quality("八角帽 报童帽", "报童帽"), EV_SOLID)


if __name__ == "__main__":
    unittest.main()
