# -*- coding: utf-8 -*-
"""客群标题信号与门禁回归（2026-10-18）。

背景：方案 A 放宽 BUY 口径后，视觉模型实测会把「for Women」的女款波西米亚
项链判为 audience_fit=yes（它只评设计质量、不判性别定位），导致女款混进 BUY。
这里用标题硬信号兜底：
- 明确女款（只有女性词）→ 一票否决；
- 学生感/情侣款 → 不得直接 BUY（店主 8/20：韩版学生感款式不符合定位）；
- 男女通用写法（Men + Women 同时出现）→ 不否决，只提示。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2 import scoring  # noqa: E402


class TestTitleAudienceFlags(unittest.TestCase):

    def test_明确女款_只出现女性词(self):
        f = scoring.title_audience_flags(
            "Summer Bohemian Ethnic Style Long Necklace for Women 2026 New Pendant")
        self.assertTrue(f["female_only"])
        self.assertFalse(f["male"])

    def test_中文女款也拦截(self):
        f = scoring.title_audience_flags("韩版女士细腰带 女款装饰腰带")
        self.assertTrue(f["female_only"])

    def test_男女通用写法不否决(self):
        # 电商常见写法：Men's ... Versatile for Women —— 不能据此判女款
        f = scoring.title_audience_flags(
            "Versatile and Non-Fading Cuban Chain Necklace for Men, Hip-Hop for Women")
        self.assertFalse(f["female_only"])
        self.assertTrue(f["female"] and f["male"])

    def test_纯男款无信号(self):
        f = scoring.title_audience_flags("Star and Sea Cufflinks for Men, French Shirt Cufflinks")
        self.assertFalse(f["female"])
        self.assertTrue(f["male"])
        self.assertFalse(f["needs_review"])

    def test_学生款需复核(self):
        f = scoring.title_audience_flags(
            "Bodhi Bead Bracelet for Students, Beaded Prayer Bracelet for Men")
        self.assertTrue(f["needs_review"])

    def test_情侣款需复核(self):
        f = scoring.title_audience_flags("Cross Bracelet Is a Trendy Couple's Bracelet for Men")
        self.assertTrue(f["needs_review"])

    def test_空标题不崩且无信号(self):
        f = scoring.title_audience_flags("")
        self.assertFalse(f["female_only"])
        self.assertFalse(f["needs_review"])


class TestGateConstants(unittest.TestCase):

    def test_新门禁常量存在(self):
        self.assertEqual(scoring.GATE_CATEGORY, "CATEGORY_CLASSIFIED")
        self.assertEqual(scoring.GATE_AUDIENCE_REVIEW, "AUDIENCE_NEEDS_REVIEW")

    def test_女款硬拒走audience_mismatch(self):
        hard = scoring.hard_rejects_for(
            category_blocked=False, link_state="VALID", audience_mismatch=True,
            contribution_verdict=None, category="项链")
        self.assertTrue(any("客群" in h for h in hard))


if __name__ == "__main__":
    unittest.main()
