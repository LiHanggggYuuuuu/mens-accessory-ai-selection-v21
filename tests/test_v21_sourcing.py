# -*- coding: utf-8 -*-
"""T07：货源匹配等级与商品级成本（AC14/AC15）。"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from v2 import match
from v2.pricing import is_usable_for_product_margin

NOW = "2026-10-19T14:00:00+08:00"


def _ts(days_ago: float) -> str:
    tz = timezone(timedelta(hours=8))
    return (datetime(2026, 10, 19, 14, 0, tzinfo=tz)
            - timedelta(days=days_ago)).isoformat(timespec="seconds")


def _product():
    return {"product_key": "taobao:1001", "title": "男士钛钢古巴链"}


def _offer(**kw):
    base = {"offer_key": "O1", "product_key": "taobao:1001", "price_low": "45",
            "price_high": "45", "spec": "50cm 钛钢", "moq": 2,
            "captured_at": _ts(1), "sourcing_link_state": "VALID",
            "match_level": "VERIFIED_EQUIVALENT", "evidence_type": "SPEC_OBSERVED"}
    base.update(kw)
    return base


class T07Sourcing(unittest.TestCase):
    # ---- AC15：只有标题相似 → POSSIBLE_MATCH，不能 CONFIRMED ----
    def test_AC15_标题相似只能POSSIBLE(self):
        out = match.assess_sourcing_match(
            _product(), _offer(spec="", moq=None, match_level="VERIFIED_EQUIVALENT",
                               evidence_type="TITLE_SIMILARITY"), now=NOW)
        self.assertEqual(out["match_level"], match.MATCH_POSSIBLE)
        self.assertEqual(out["sourcing_status"], match.SOURCING_POSSIBLE)
        self.assertFalse(out["can_use_for_margin"])
        self.assertTrue(out["downgraded"], "越级声明必须被降级并留下痕迹")

    def test_AC15b_类目最低价只作参考(self):
        out = match.assess_sourcing_match(
            _product(), _offer(product_key=None, spec="", moq=None,
                               match_level="CATEGORY_REFERENCE",
                               evidence_type="KEYWORD_CATEGORY"), now=NOW)
        self.assertEqual(out["match_level"], match.MATCH_CATEGORY_REFERENCE)
        self.assertEqual(out["sourcing_status"], match.SOURCING_UNKNOWN)
        self.assertFalse(out["can_use_for_margin"])

    def test_规格一致且链接核验才算CONFIRMED(self):
        out = match.assess_sourcing_match(_product(), _offer(), now=NOW)
        self.assertEqual(out["sourcing_status"], match.SOURCING_CONFIRMED)
        self.assertTrue(out["can_use_for_margin"])

    def test_无规格最多POSSIBLE(self):
        out = match.assess_sourcing_match(
            _product(), _offer(spec="", moq=None, match_level="VERIFIED_EQUIVALENT",
                               evidence_type="OWNER_CONFIRMED"), now=NOW)
        self.assertEqual(out["sourcing_status"], match.SOURCING_POSSIBLE)
        self.assertIn("SPEC_OR_MOQ_UNKNOWN", out["reasons"])

    def test_过期报价不能采购就绪(self):
        out = match.assess_sourcing_match(_product(), _offer(captured_at=_ts(30)), now=NOW)
        self.assertTrue(out["offer_expired"])
        self.assertEqual(out["sourcing_status"], match.SOURCING_POSSIBLE)
        self.assertIn("OFFER_EXPIRED", out["reasons"])

    def test_货源链接失效即UNAVAILABLE(self):
        out = match.assess_sourcing_match(
            _product(), _offer(sourcing_link_state="INVALID"), now=NOW)
        self.assertEqual(out["sourcing_status"], match.SOURCING_UNAVAILABLE)
        self.assertFalse(out["can_use_for_margin"])

    # ---- AC14：没有货源不阻塞选款，也不产生伪利润 ----
    def test_AC14_无货源不产生成本(self):
        out = match.assess_sourcing_match(_product(), None, now=NOW)
        self.assertEqual(out["sourcing_status"], match.SOURCING_UNKNOWN)
        self.assertFalse(out["can_use_for_margin"])
        self.assertIn("NO_PRODUCT_GRADE_OFFER", out["reasons"])

    def test_旧利润门禁仍拒绝弱匹配(self):
        usable, why = is_usable_for_product_margin(
            {"match_level": match.MATCH_POSSIBLE, "price_low": "10",
             "captured_at": _ts(1)}, valid_days=7)
        self.assertFalse(usable, why)


if __name__ == "__main__":
    unittest.main()
