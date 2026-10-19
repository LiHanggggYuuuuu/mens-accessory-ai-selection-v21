# -*- coding: utf-8 -*-
"""链接证据可信度门禁回归（事故 INC-20261018-LINKACTIVITY）。

锁定六条：
1. 淘宝/天猫静态响应（含缓存壳页/样板下架文案）绝不产出 VALID/INVALID；
2. classify_cached 的 ok=true / state=VALID 不再升级为有效证据；
3. static_sniff 方法的证据在消费端被门禁降级 REQUIRES_REVIEW；
4. 无方法溯源的历史证据不得支撑 VALID/INVALID；
5. 撤销后禁止回退更早同类证据；
6. 外部传入 link_map 的 VALID/INVALID 必须有可信证据背书，否则降级。
另锁 mtop_probe：FAIL 不做结构分类、退化结构归 UNKNOWN、身份不符报 MISMATCH。
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2 import links, link_trust  # noqa: E402
from v2.enrich import load_maps_from_evidence  # noqa: E402
from v2.store import Store, ensure_schema  # noqa: E402

B = "TB"


def _ev(pk, state, *, method=None, captured_at="2026-10-18T12:00:00+08:00",
        eid=None, batch=B):
    value = {"state": state, "reason": "test"}
    if method:
        value["method"] = method
        value["method_version"] = "2"
    return {"evidence_id": eid or f"E-{pk}-{state}-{method}", "batch_id": batch,
            "product_key": pk, "field": "link_state", "value": value,
            "kind": "API_OBSERVED", "source_id": "link_check",
            "captured_at": captured_at, "reference": "u"}


NOW = datetime(2026, 10, 18, 12, 0, tzinfo=timezone(timedelta(hours=8)))


class TestTaobaoStaticSniff(unittest.TestCase):
    """淘宝缓存壳页双重欺骗回归：商品特征与样板下架文案都不可信。"""

    CACHED_SHELL = ("<title>商品详情</title>"
                    "<div>加入购物车 立即购买 已售 100 SKU 库存</div>"
                    "<script>window.RUNTIME={'skuBase':{}}</script>")
    SHELL_WITH_GONE = ("<title>商品详情</title>"
                       "<div>加入购物车 SKU</div>"
                       "<script>var tpl='商品已经下架啦';</script>")

    def test_淘宝缓存壳页_不得判VALID(self):
        state, _ = links._sniff_state(200, self.CACHED_SHELL, host="item.taobao.com")
        self.assertEqual(state, links.REQUIRES_REVIEW)

    def test_淘宝壳页含样板下架文案_不得判INVALID(self):
        state, _ = links._sniff_state(200, self.SHELL_WITH_GONE, host="item.taobao.com")
        self.assertEqual(state, links.REQUIRES_REVIEW)

    def test_天猫域名同样只作诊断(self):
        state, _ = links._sniff_state(200, self.CACHED_SHELL, host="detail.tmall.com")
        self.assertEqual(state, links.REQUIRES_REVIEW)

    def test_淘宝404_不得判INVALID(self):
        state, _ = links._sniff_state(404, "商品已经下架啦", host="item.taobao.com")
        self.assertEqual(state, links.REQUIRES_REVIEW)

    def test_非淘宝域名维持原规则(self):
        state, _ = links._sniff_state(200, self.CACHED_SHELL)  # host=None 兼容旧调用
        self.assertEqual(state, links.VALID)
        state2, _ = links._sniff_state(200, "<title>商品详情</title>该商品已删除")
        self.assertEqual(state2, links.INVALID)


class TestClassifyCached(unittest.TestCase):
    def test_ok为真_降级待核验(self):
        self.assertEqual(links.classify_cached({"ok": True, "status": 200}),
                         links.REQUIRES_REVIEW)

    def test_显式VALID_降级待核验(self):
        self.assertEqual(links.classify_cached({"state": "VALID"}),
                         links.REQUIRES_REVIEW)

    def test_404理由_保留INVALID(self):
        self.assertEqual(links.classify_cached({"ok": False, "reason": "HTTP 404: x"}),
                         links.INVALID)

    def test_保守状态原样(self):
        self.assertEqual(links.classify_cached({"state": "REQUIRES_REVIEW"}),
                         links.REQUIRES_REVIEW)
        self.assertEqual(links.classify_cached({"state": "UNREACHABLE"}),
                         links.UNREACHABLE)


class TestEffectiveLinkMap(unittest.TestCase):
    def test_静态嗅探VALID_消费端降级(self):
        m, audit = link_trust.effective_link_map(
            [_ev("p1", "VALID", method="static_sniff")], now=NOW)
        self.assertEqual(m["p1"], "REQUIRES_REVIEW")
        self.assertEqual(audit["method_not_accepted"], 1)

    def test_无方法溯源VALID_不得采信(self):
        m, audit = link_trust.effective_link_map([_ev("p1", "VALID")], now=NOW)
        self.assertEqual(m["p1"], "REQUIRES_REVIEW")
        self.assertEqual(audit["no_method_provenance"], 1)

    def test_人工核验新鲜VALID_放行(self):
        m, audit = link_trust.effective_link_map(
            [_ev("p1", "VALID", method="manual_verification")], now=NOW)
        self.assertEqual(m["p1"], "VALID")
        self.assertEqual(audit["trusted"], 1)

    def test_人工核验超24h_过期降级(self):
        old = "2026-10-17T00:00:00+08:00"
        m, audit = link_trust.effective_link_map(
            [_ev("p1", "VALID", method="manual_verification", captured_at=old)], now=NOW)
        self.assertEqual(m["p1"], "REQUIRES_REVIEW")
        self.assertEqual(audit["expired"], 1)

    def test_撤销后禁止回退更早证据(self):
        rows = [_ev("p1", "VALID", method="static_sniff",
                    captured_at="2026-10-18T10:00:00+08:00", eid="E-old"),
                _ev("p1", "REQUIRES_REVIEW", method="static_sniff",
                    captured_at="2026-10-18T09:00:00+08:00", eid="E-older")]
        revs = [{"evidence_id": "E-old", "product_key": "p1",
                 "revoked_at": "2026-10-18T11:00:00+08:00"}]
        m, audit = link_trust.effective_link_map(rows, revoked_rows=revs, now=NOW)
        self.assertEqual(m["p1"], "REQUIRES_REVIEW")
        self.assertGreaterEqual(audit["revoked"], 1)

    def test_撤销后更新的可信证据可用(self):
        rows = [_ev("p1", "VALID", method="manual_verification",
                    captured_at="2026-10-18T12:00:00+08:00", eid="E-new")]
        revs = [{"evidence_id": "E-old", "product_key": "p1",
                 "revoked_at": "2026-10-18T11:00:00+08:00"}]
        m, _ = link_trust.effective_link_map(rows, revoked_rows=revs, now=NOW)
        self.assertEqual(m["p1"], "VALID")

    def test_与撤销同一秒的新人工结论仍有效(self):
        """2026-10-18 实测：撤销与新人工结论同秒写入，`<=` 会误杀新证据。"""
        rows = [_ev("p1", "INVALID", method="manual_verification",
                    captured_at="2026-10-18T13:15:03+08:00", eid="E-man")]
        revs = [{"evidence_id": "E-old", "product_key": "p1",
                 "revoked_at": "2026-10-18T13:15:03+08:00"}]
        m, _ = link_trust.effective_link_map(
            rows, revoked_rows=revs, now=datetime(2026, 10, 18, 13, 20,
                                                  tzinfo=timezone(timedelta(hours=8))))
        self.assertEqual(m["p1"], "INVALID")

    def test_静态嗅探INVALID_同样不可信(self):
        m, _ = link_trust.effective_link_map(
            [_ev("p1", "INVALID", method="static_sniff")], now=NOW)
        self.assertEqual(m["p1"], "REQUIRES_REVIEW")

    def test_无任何可信结论_显式待核验而非缺省VALID(self):
        m, _ = link_trust.effective_link_map([], now=NOW)
        self.assertEqual(m, {})


class TestStoreAndExternalMap(unittest.TestCase):
    def test_证据库重建走门禁_撤销生效(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "t.db")
            ensure_schema(dbp)
            store = Store(dbp)
            store.insert_evidence(B, [_ev("p1", "VALID", method="static_sniff"),
                                      _ev("p2", "VALID", method="manual_verification")])
            store.insert_revocations(B, [{
                "revocation_id": "R1", "evidence_id": "E-p2-VALID-manual_verification",
                "product_key": "p2", "revoked_at": "2026-10-18T13:00:00+08:00",
                "incident_id": link_trust.INCIDENT_ID, "reason_code": "INCIDENT"}])
            res = load_maps_from_evidence(store, B, cfg={})
            self.assertEqual(res["link_map"]["p1"], "REQUIRES_REVIEW")
            # p2 的 VALID 已被撤销 → 待核验（不回退、不放行）
            self.assertEqual(res["link_map"]["p2"], "REQUIRES_REVIEW")
            self.assertEqual(res["link_audit"]["revoked"], 1)

    def test_外部link_map无背书_降级(self):
        trusted = {"p1": "VALID"}
        out, notes = link_trust.verify_external_link_map(
            {"p1": "VALID", "p2": "VALID", "p3": "INVALID"}, trusted)
        self.assertEqual(out["p1"], "VALID")
        self.assertEqual(out["p2"], "REQUIRES_REVIEW")
        self.assertEqual(out["p3"], "REQUIRES_REVIEW")
        self.assertTrue(any("2 条" in n for n in notes))

    def test_报告失效门禁(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "t.db")
            ensure_schema(dbp)
            store = Store(dbp)
            store.insert_revocations(B, [{
                "revocation_id": "R1", "evidence_id": "E-x", "product_key": "p1",
                "revoked_at": "2026-10-18T13:00:00+08:00",
                "incident_id": link_trust.INCIDENT_ID}])
            stale_snap = {"created_at": "2026-10-18T11:00:00+08:00"}
            stale, why = link_trust.check_report_staleness(store, B, stale_snap)
            self.assertTrue(stale)
            self.assertIn(link_trust.INCIDENT_ID, why)
            fresh_snap = {"created_at": "2026-10-18T14:00:00+08:00"}
            stale2, _ = link_trust.check_report_staleness(store, B, fresh_snap)
            self.assertFalse(stale2)


class TestMtopProbeClassify(unittest.TestCase):
    """mtop 探针收紧：SUCCESS 才解析、身份核对、退化归 UNKNOWN。"""

    def test_FAIL返回_不做结构分类(self):
        from runpy import run_path
        mod = run_path(os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), ".run_tmp", "mtop_probe.py"))
        out = mod["classify_response"]({"ret": ["FAIL_SYS_TOKEN_EXPIRED"]}, "123")
        self.assertEqual(out["verdict"], "ERROR")

    def test_退化结构_归UNKNOWN不推断下架(self):
        from runpy import run_path
        mod = run_path(os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), ".run_tmp", "mtop_probe.py"))
        r = {"ret": ["SUCCESS"],
             "data": {"apiStack": [{"value": json.dumps({"price": {"priceText": "9.9"}})}]}}
        out = mod["classify_response"](r, "123")
        self.assertEqual(out["verdict"], "UNKNOWN")

    def test_身份不符_报MISMATCH(self):
        from runpy import run_path
        mod = run_path(os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), ".run_tmp", "mtop_probe.py"))
        r = {"ret": ["SUCCESS"],
             "data": {"item": {"itemId": "999", "title": "别的商品"},
                      "skuBase": {"skus": []}, "skuCore": {"sku2info": {}}}}
        out = mod["classify_response"](r, "123")
        self.assertEqual(out["verdict"], "MISMATCH")

    def test_完整栈_gate_state仍为REQUIRES_REVIEW(self):
        from runpy import run_path
        mod = run_path(os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), ".run_tmp", "mtop_probe.py"))
        r = {"ret": ["SUCCESS"],
             "data": {"item": {"itemId": "123", "title": "x"},
                      "skuBase": {"skus": []}, "skuCore": {"sku2info": {}}}}
        out = mod["classify_response"](r, "123")
        self.assertEqual(out["verdict"], "FULL_STACK")
        # 完整栈也只是诊断：不能直接当 VALID 放行
        self.assertEqual(out.get("observed_item_id"), "123")


class TestSourcingGate(unittest.TestCase):
    """方案 B：门禁对象切到 1688 货源链接，淘宝降为参考。"""

    def test_货源模式_门禁取货源态(self):
        gate, ref = link_trust.resolve_gate_link("sourcing", "INVALID", "VALID")
        self.assertEqual(gate, "VALID")
        self.assertEqual(ref, "INVALID")   # 淘宝下架不影响门禁

    def test_货源缺失_门禁未完成(self):
        gate, _ = link_trust.resolve_gate_link("sourcing", "VALID", None)
        self.assertIsNone(gate)

    def test_旧口径不变(self):
        gate, ref = link_trust.resolve_gate_link("taobao", "VALID", "INVALID")
        self.assertEqual((gate, ref), ("VALID", "VALID"))

    def test_货源证据键(self):
        self.assertEqual(link_trust.sourcing_evidence_key(1053006528110),
                         "1688:1053006528110")
        self.assertIsNone(link_trust.sourcing_evidence_key(""))


class TestVerifySourcingCli(unittest.TestCase):
    """verify-sourcing 写入的证据必须能经门禁放行 VALID。"""

    def test_批量核验写入可放行证据(self):
        import argparse
        import shutil
        from v2.cli import cmd_verify_sourcing
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "t.db")
            ensure_schema(dbp)
            store = Store(dbp)
            store.insert_evidence(B, [])
            store.upsert_offers(B, [{
                "offer_key": "OFF1", "source_id": "1688", "product_key": "taobao:1",
                "price_low": "10", "price_high": "10", "currency": "CNY",
                "match_level": "VERIFIED_EQUIVALENT", "captured_at": "2026-10-18T12:00:00+08:00",
                "detail_url": "https://detail.1688.com/offer/999.html", "offer_id": "999"}])
            args = argparse.Namespace(batch_id=B, all=True, product_key="", state="VALID",
                                      note="测试批量核验", db_path=dbp, json=True)
            self.assertEqual(cmd_verify_sourcing(args), 0)
            res = load_maps_from_evidence(store, B, cfg={})
            self.assertEqual(res["link_map"].get("1688:999"), "VALID")
            shutil.rmtree(td, ignore_errors=True)


class TestVerifyLinkCli(unittest.TestCase):
    """verify-link：店主一句话复核原链接 → 证据落库 + 可推翻旧结论。

    事故 2026-10-19 实测补充：木表两域名同一页面（在售），choker 两域名均下架
    （真下架）。域名错配假设证伪，活性只能人工判。
    """

    def _seed(self, dbp):
        store = Store(dbp)
        store.save_assessment(B, "taobao:1", 1, {"batch_id": B, "product_key": "taobao:1",
                                                 "decision": "BUY"})
        return store

    def test_人工核验写入可放行证据(self):
        import argparse
        from v2.cli import cmd_verify_link
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "t.db")
            ensure_schema(dbp)
            self._seed(dbp)
            args = argparse.Namespace(batch_id=B, product_key="taobao:1", report_numbers="",
                                      state="VALID", revoke_previous=False,
                                      note="店主实测可打开", db_path=dbp, json=True)
            self.assertEqual(cmd_verify_link(args), 0)
            res = load_maps_from_evidence(Store(dbp), B, cfg={})
            self.assertEqual(res["link_map"].get("taobao:1"), "VALID")

    def test_撤销旧结论并改判(self):
        import argparse
        from v2.cli import cmd_verify_link
        from v2.normalize import now_iso
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "t.db")
            ensure_schema(dbp)
            store = self._seed(dbp)
            store.insert_evidence(B, [_ev("taobao:1", "INVALID", method="manual_verification",
                                          captured_at=now_iso(), eid="EV-OLD")])
            args = argparse.Namespace(batch_id=B, product_key="taobao:1", report_numbers="",
                                      state="VALID", revoke_previous=True,
                                      note="误判纠正", db_path=dbp, json=True)
            self.assertEqual(cmd_verify_link(args), 0)
            self.assertEqual(len(store.list_revocations(B)), 1)
            res = load_maps_from_evidence(store, B, cfg={})
            self.assertEqual(res["link_map"].get("taobao:1"), "VALID")

    def test_批次外商品键被拒(self):
        import argparse
        from v2.cli import cmd_verify_link
        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "t.db")
            ensure_schema(dbp)
            self._seed(dbp)
            args = argparse.Namespace(batch_id=B, product_key="taobao:999", report_numbers="",
                                      state="VALID", revoke_previous=False,
                                      note="", db_path=dbp, json=True)
            self.assertEqual(cmd_verify_link(args), 1)


if __name__ == "__main__":
    unittest.main()
