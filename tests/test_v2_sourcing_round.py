# -*- coding: utf-8 -*-
"""按小类轮询货源：优先级 / 熔断 / 断点 / 去重（恢复方案 §8 任务 6）。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2 import sourcing1688 as s  # noqa: E402
from v2 import sourcing_round as r  # noqa: E402


class TestQueryAndPlan(unittest.TestCase):
    def test_中文小类加男士前缀(self):
        self.assertEqual(r.query_for("戒指"), "男士戒指")
        self.assertEqual(r.query_for("男士项链"), "男士项链", "已有性别词不重复加")

    def test_英文小类走映射(self):
        self.assertEqual(r.query_for("choker"), r.QUERY_MAP["choker"])
        self.assertIn("choker", r.query_for("choker"))

    def test_优先级_零件优先(self):
        needs = {"a": 5, "b": 0, "c": 1, "d": 0}
        plan = r.plan(needs, set(), budget=4, target=3)
        self.assertEqual(plan, ["b", "d", "c", "a"],
                         "0 件 → 不足目标 → 已达标")

    def test_已完成的不再排(self):
        self.assertEqual(r.plan({"a": 0, "b": 0}, {"a"}, budget=5), ["b"])

    def test_预算截断且被列出(self):
        needs = {"a": 0, "b": 0, "c": 0}
        self.assertEqual(r.plan(needs, set(), budget=1), ["a"])
        rest = r.exhausted(needs, set(), budget=1)
        self.assertEqual([x["subcategory_id"] for x in rest], ["b", "c"])
        self.assertEqual(rest[0]["bucket"], "NO_OFFER")

    def test_达标类不该占用预算(self):
        needs = {"done": 9, "zero": 0}
        self.assertEqual(r.plan(needs, set(), budget=1, target=3), ["zero"])


class TestRunRound(unittest.TestCase):
    def test_熔断后不再请求(self):
        calls = []

        def fake(q):
            calls.append(q)
            return s.Outcome(code=s.AUTH_REQUIRED, query=q), []

        results, summary = r.run_round({"戒指": 0, "手链": 0, "项链": 0}, set(), fake,
                                       budget=3, interval=0)
        self.assertEqual(len(results), 1, "认证失败必须立刻停")
        self.assertEqual(summary["stopped_by"], s.AUTH_REQUIRED)
        self.assertEqual(summary["skipped_after_stop"], 2)
        self.assertEqual(calls, ["男士戒指"])

    def test_空集不算失败且继续(self):
        codes = iter([s.EMPTY, s.OK])

        def fake(q):
            c = next(codes)
            rows = [{"sourcing_cost": 5, "offer_url": "u"}] if c == s.OK else []
            return s.Outcome(code=c, query=q), rows

        results, summary = r.run_round({"a": 0, "b": 0}, set(), fake, budget=5, interval=0)
        self.assertEqual([x.code for x in results], [s.EMPTY, s.OK])
        self.assertIsNone(summary["stopped_by"])
        self.assertEqual(summary["by_code"][s.EMPTY], 1)

    def test_限流不熔断(self):
        def fake(q):
            return s.Outcome(code="RATE_LIMITED", query=q), []

        results, summary = r.run_round({"a": 0, "b": 0}, set(), fake, budget=5, interval=0)
        self.assertEqual(len(results), 2)
        self.assertIsNone(summary["stopped_by"])


class TestMergeAndCache(unittest.TestCase):
    def test_按链接去重取最低价(self):
        old = [{"offer_url": "u1", "sourcing_cost": 9.0}]
        new = [{"offer_url": "u1", "sourcing_cost": 7.5},
               {"offer_url": "u2", "sourcing_cost": 12.0}]
        rows = r.merge_offers(old, new, "戒指", "男士戒指", per_sub=5)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["sourcing_cost"], 7.5, "同链接保留最低价并排前")
        self.assertEqual(rows[0]["subcategory_id"], "戒指")

    def test_保留件数上限(self):
        new = [{"offer_url": f"u{i}", "sourcing_cost": i} for i in range(5)]
        self.assertEqual(len(r.merge_offers([], new, "x", "q", per_sub=2)), 2)

    def test_缓存过期不算命中(self):
        with tempfile.TemporaryDirectory() as d:
            r.save_cache(d, "男士戒指", s.EMPTY, [], now=1000.0)
            self.assertIsNotNone(r.load_cache(d, "男士戒指", ttl_hours=1, now=2000.0))
            self.assertIsNone(r.load_cache(d, "男士戒指", ttl_hours=1, now=1000 + 7200))

    def test_坏缓存不抛异常(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("{ broken")
            self.assertIsNone(r.load_cache(d, "任何词"))

    def test_状态文件损坏可恢复(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write("not json")
            self.assertEqual(r.load_state(p)["subs"], {})


class TestRelevance(unittest.TestCase):
    def test_同义词命中(self):
        self.assertEqual(r.match_keyword("1688:运动发带男吸汗头带", "头巾"), "发带")
        self.assertEqual(r.match_keyword("1688:古巴链 钛钢项链", "古巴链"), "古巴链")

    def test_无关品类被识别(self):
        # 实测：搜「男士头巾」返回过英伦礼帽、防晒棒球帽 —— 必须判为 OFF_TOPIC
        self.assertIsNone(r.match_keyword("1688:欧美风黑丝带爵士帽子女英伦复古毡帽", "头巾"))
        self.assertIsNone(r.match_keyword("1688:春夏季可拆卸护脖防晒棒球帽", "头巾"))

    def test_过滤后保留并打标(self):
        rows = [{"source_shop": "1688:运动发带男", "sourcing_cost": 6},
                {"source_shop": "1688:英伦礼帽", "sourcing_cost": 9}]
        kept, dropped = r.filter_relevant(rows, "头巾")
        self.assertEqual(dropped, 1)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["relevance"], r.RELEVANT)
        self.assertEqual(kept[0]["matched_keyword"], "发带")

    def test_英文小类可命中(self):
        kept, dropped = r.filter_relevant(
            [{"source_shop": "1688:bandana 印花方巾"}], "bandana")
        self.assertEqual((len(kept), dropped), (1, 0))


if __name__ == "__main__":
    unittest.main()
