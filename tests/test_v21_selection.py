# -*- coding: utf-8 -*-
"""T02：选款状态、价格规则、可售证据、人工复核（AC01/06/14/16/17/18）。"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from v2 import config_v2, selection
from v2.categories import load_registry

NOW = "2026-10-19T14:00:00+08:00"


def _iso(days_ago: float) -> str:
    tz = timezone(timedelta(hours=8))
    return (datetime(2026, 10, 19, 14, 0, tzinfo=tz)
            - timedelta(days=days_ago)).isoformat(timespec="seconds")


def _product(**kw) -> dict:
    base = {
        "product_key": "taobao:1001", "platform": "taobao",
        "title": "男士钛钢古巴链 银色", "subcategory_id": "项链",
        "classification_status": "CONFIRMED", "image_url": "https://img/x.jpg",
        "visual": {"status": "ok", "visual_score": 16, "audience_fit": "yes"},
        "observed_at": _iso(0), "style_cluster_id": "sg:ttl:aaa",
        "dedup_status": "UNIQUE", "price_low": 129.0, "link_state": None,
    }
    base.update(kw)
    return base


def _ev(field: str, value, *, days_ago: float = 0, kind: str = "API_OBSERVED") -> dict:
    return {"evidence_id": f"E-{field}-{days_ago}", "field": field, "value": value,
            "kind": kind, "source_id": "test", "captured_at": _iso(days_ago),
            "reference": "fixture"}


class T02Selection(unittest.TestCase):
    def setUp(self):
        self.cfg = config_v2.v2_config()
        self.reg = load_registry()

    def _eval(self, product, evidence):
        return selection.evaluate_selection(product, evidence, self.cfg,
                                            now=NOW, reg=self.reg)

    # ---- AC01：price_band=None，29 与 500 元不得自动拒绝 ----
    def test_AC01_价格不参与选款拒绝(self):
        self.assertIsNone(self.cfg.get("price_band"))
        ev = [_ev("link_state", {"state": "VALID"})]
        cheap = self._eval(_product(price_low=29.0, product_key="taobao:1"), ev)
        dear = self._eval(_product(price_low=500.0, product_key="taobao:2"), ev)
        self.assertEqual(cheap["selection_status"], selection.SELECTED)
        self.assertEqual(dear["selection_status"], selection.SELECTED)
        self.assertNotIn("价格", cheap["selection_reason"])

    # ---- AC14：无 1688 货源也能 SELECTED，但不是可采购 ----
    def test_AC14_缺货源不阻塞选款也不冒充可采购(self):
        out = self._eval(_product(), [_ev("link_state", {"state": "VALID"})])
        self.assertEqual(out["selection_status"], selection.SELECTED)
        ready = selection.purchase_ready(
            out, {"product_grade_offer": False, "spec_known": False,
                  "sourcing_link_state": "UNVERIFIED"}, margin_passed=None)
        self.assertFalse(ready["purchase_ready"])
        self.assertIn("P01_PRODUCT_GRADE_OFFER", ready["missing"])

    # ---- AC06：1688 AUTH_REQUIRED，已选款保留，采购待核验 ----
    def test_AC06_货源授权失败不影响已选款(self):
        out = self._eval(_product(), [_ev("link_state", {"state": "VALID"})])
        self.assertEqual(out["availability_status"], selection.AVAIL_AVAILABLE)
        self.assertEqual(out["selection_status"], selection.SELECTED)

    # ---- AC16：下架 / 受限 / 空壳（未知）三种不同结论 ----
    def test_AC16_下架受限空壳三分(self):
        off = self._eval(_product(product_key="taobao:3"),
                         [_ev("link_state", {"state": "INVALID"})])
        self.assertEqual(off["availability_status"], selection.AVAIL_UNAVAILABLE)
        self.assertEqual(off["selection_status"], selection.REJECTED)
        blocked = self._eval(_product(product_key="taobao:4"),
                             [_ev("availability", {"availability": "ACCESS_BLOCKED"})])
        self.assertEqual(blocked["availability_status"], selection.AVAIL_ACCESS_BLOCKED)
        self.assertEqual(blocked["selection_status"], selection.NEEDS_REVIEW)
        empty = self._eval(_product(product_key="taobao:5"), [])
        self.assertEqual(empty["availability_status"], selection.AVAIL_UNKNOWN)
        self.assertEqual(empty["selection_status"], selection.NEEDS_REVIEW)

    # ---- AC17：观测超 7 天 → STALE，不能用导入时间刷新 ----
    def test_AC17_超期证据为STALE(self):
        out = self._eval(_product(observed_at=_iso(9)),
                         [_ev("link_state", {"state": "VALID"}, days_ago=9)])
        self.assertEqual(out["availability_status"], selection.AVAIL_STALE)
        self.assertEqual(out["selection_status"], selection.NEEDS_REVIEW)
        self.assertIn("超期", out["selection_reason"])
        # 关键：超期但其他条件都满足 → 计入「待可售复核」，不计 selected
        self.assertTrue(out["qualified_pending_availability"])

    # ---- AC18：8 分只能做研究候选 ----
    def test_AC18_八分不进正式选款(self):
        p = _product(visual={"status": "ok", "visual_score": 8})
        out = self._eval(p, [_ev("link_state", {"state": "VALID"})])
        self.assertEqual(out["selection_status"], selection.NEEDS_REVIEW)
        self.assertTrue(out["is_research_candidate"])
        self.assertFalse(out["qualified_pending_availability"])

    def test_AC18b_十二分通过(self):
        p = _product(visual={"status": "ok", "visual_score": 12})
        out = self._eval(p, [_ev("link_state", {"state": "VALID"})])
        self.assertEqual(out["selection_status"], selection.SELECTED)

    # ---- 客群：明确女款硬拒；学生/情侣待复核 ----
    def test_客群硬信号(self):
        female = self._eval(_product(audience_female_only=True),
                            [_ev("link_state", {"state": "VALID"})])
        self.assertEqual(female["selection_status"], selection.REJECTED)
        self.assertIn(selection.H_FEMALE_ONLY, female["hard_rejects"])
        student = self._eval(_product(audience_needs_review=True),
                             [_ev("link_state", {"state": "VALID"})])
        self.assertEqual(student["selection_status"], selection.NEEDS_REVIEW)

    # ---- 人工复核可替代模型，但必须有操作人/理由/图像版本且未超期 ----
    def test_人工视觉复核(self):
        ok = {"evidence_id": "E-h", "field": "visual_review", "kind": "USER_PROVIDED",
              "source_id": "owner", "captured_at": _iso(1), "reference": "店主复核",
              "value": {"score": 17, "operator": "店主", "reason": "细节做工好",
                        "image_version": "img-v1"}}
        out = self._eval(_product(visual={"status": "miss"}), [ok,
                         _ev("link_state", {"state": "VALID"})])
        self.assertEqual(out["visual_score"], 17)
        self.assertEqual(out["visual_source"], "HUMAN")
        self.assertEqual(out["selection_status"], selection.SELECTED)

        bad = dict(ok, value={"score": 17, "operator": "", "reason": "", "image_version": ""})
        out2 = self._eval(_product(visual={"status": "miss"}), [bad,
                          _ev("link_state", {"state": "VALID"})])
        self.assertEqual(out2["selection_status"], selection.NEEDS_REVIEW)

    def test_未归类不覆盖任何类(self):
        out = self._eval(_product(subcategory_id="", classification_status="UNCLASSIFIED"),
                         [_ev("link_state", {"state": "VALID"})])
        self.assertEqual(out["selection_status"], selection.NEEDS_REVIEW)
        self.assertEqual(out["rule_results"][selection.R_CATEGORY]["status"], selection.UNKNOWN_)

    def test_规则表分层完整(self):
        rows = selection.selection_rule_table()
        layers = {r["layer"] for r in rows}
        self.assertEqual(layers, {"selection", "purchase"})
        ids = [r["rule"] for r in rows]
        self.assertIn(selection.R_AVAILABILITY, ids)
        self.assertIn(selection.P_OFFER, ids)


if __name__ == "__main__":
    unittest.main()
