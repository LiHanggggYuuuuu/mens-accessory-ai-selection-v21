# -*- coding: utf-8 -*-
"""货源匹配等级：弱证据不得升级为商品级（恢复方案 §8 任务 9）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2 import match as m  # noqa: E402
from v2.schemas import (MATCH_CATEGORY_REFERENCE, MATCH_EXACT_SKU,  # noqa: E402
                        MATCH_POSSIBLE, MATCH_VERIFIED_EQUIVALENT)


class TestLevelFor(unittest.TestCase):
    def test_无商品身份只能是品类参考(self):
        lv, reason = m.level_for(m.EV_SPEC_OBSERVED, has_product_identity=False, spec="18mm")
        self.assertEqual(lv, MATCH_CATEGORY_REFERENCE)
        self.assertEqual(reason, m.REASON_NO_IDENTITY)

    def test_标题相似只能到POSSIBLE(self):
        for ev in (m.EV_TITLE_SIMILARITY, m.EV_AI_JUDGE, m.EV_KEYWORD_CATEGORY):
            lv, _ = m.level_for(ev, has_product_identity=True)
            self.assertEqual(lv, MATCH_POSSIBLE, ev)

    def test_规格观测可到VERIFIED(self):
        lv, _ = m.level_for(m.EV_SPEC_OBSERVED, has_product_identity=True, spec="宽8mm")
        self.assertEqual(lv, MATCH_VERIFIED_EQUIVALENT)

    def test_规格证据但规格为空不升级(self):
        lv, _ = m.level_for(m.EV_SPEC_OBSERVED, has_product_identity=True, spec="")
        self.assertEqual(lv, MATCH_POSSIBLE)

    def test_SKU观测可到EXACT(self):
        lv, _ = m.level_for(m.EV_SKU_OBSERVED, has_product_identity=True, sku="银色-18cm")
        self.assertEqual(lv, MATCH_EXACT_SKU)

    def test_店主确认可到VERIFIED(self):
        lv, _ = m.level_for(m.EV_OWNER_CONFIRMED, has_product_identity=True)
        self.assertEqual(lv, MATCH_VERIFIED_EQUIVALENT)


class TestVerifyDeclared(unittest.TestCase):
    def test_声明VERIFIED但只有标题相似要降级(self):
        lv, reason, downgraded = m.verify_declared_level(
            MATCH_VERIFIED_EQUIVALENT, evidence_type=m.EV_TITLE_SIMILARITY,
            has_product_identity=True)
        self.assertTrue(downgraded)
        self.assertEqual(lv, MATCH_POSSIBLE)
        self.assertIn("DOWNGRADED_FROM_VERIFIED_EQUIVALENT", reason)

    def test_声明品类参考不升级(self):
        lv, _, downgraded = m.verify_declared_level(
            MATCH_CATEGORY_REFERENCE, evidence_type=m.EV_SPEC_OBSERVED,
            has_product_identity=True, spec="x")
        self.assertFalse(downgraded)
        self.assertEqual(lv, MATCH_CATEGORY_REFERENCE, "低声明不得被自动抬高")

    def test_无证据声明商品级要降级(self):
        lv, _, downgraded = m.verify_declared_level(
            MATCH_EXACT_SKU, evidence_type="", has_product_identity=True)
        self.assertTrue(downgraded)
        self.assertEqual(lv, MATCH_POSSIBLE)

    def test_合法声明保留(self):
        lv, _, downgraded = m.verify_declared_level(
            MATCH_VERIFIED_EQUIVALENT, evidence_type=m.EV_SPEC_OBSERVED,
            has_product_identity=True, spec="18mm")
        self.assertFalse(downgraded)
        self.assertEqual(lv, MATCH_VERIFIED_EQUIVALENT)


class TestEnrichIntegration(unittest.TestCase):
    """走真实的 offers_from_rows，确认越级声明被降级并留下原因。"""

    def test_越级报价被降级(self):
        from v2.enrich import offers_from_rows
        rows = [{"platform": "1688", "product_url": "https://item.taobao.com/item.htm?id=1",
                 "price": 12.0, "match_level": "VERIFIED_EQUIVALENT",
                 "evidence_type": "TITLE_SIMILARITY", "category": "戒指"}]
        offers, rejected = offers_from_rows(rows, source_id="t")
        self.assertEqual(len(offers), 1, rejected)
        self.assertEqual(offers[0].match_level, MATCH_POSSIBLE)

    def test_有规格证据保留商品级(self):
        from v2.enrich import offers_from_rows
        rows = [{"platform": "1688", "product_url": "https://item.taobao.com/item.htm?id=2",
                 "price": 12.0, "match_level": "VERIFIED_EQUIVALENT",
                 "spec": "宽8mm 银色", "category": "戒指"}]
        offers, _ = offers_from_rows(rows, source_id="t")
        self.assertEqual(offers[0].match_level, MATCH_VERIFIED_EQUIVALENT)

    def test_搜索观察值只能是品类参考(self):
        from v2 import sourcing_round as sr
        rows = [{"source_shop": "1688:钛钢戒指", "sourcing_cost": 2.5,
                 "offer_url": "https://detail.1688.com/offer/1.html"}]
        kept, _ = sr.filter_relevant(rows, "戒指")
        merged = sr.merge_offers([], kept, "戒指", "男士戒指", per_sub=3)
        self.assertEqual(merged[0]["match_level"], MATCH_CATEGORY_REFERENCE)
        self.assertEqual(merged[0]["evidence_type"], "KEYWORD_CATEGORY")


class TestSimilarity(unittest.TestCase):
    def test_相同标题为1(self):
        self.assertEqual(m.title_similarity("钛钢戒指男", "钛钢戒指男"), 1.0)

    def test_无关标题为0(self):
        self.assertEqual(m.title_similarity("钛钢戒指", ""), 0.0)


if __name__ == "__main__":
    unittest.main()
