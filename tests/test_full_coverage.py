# -*- coding: utf-8 -*-
"""全品类覆盖跑批的判定不变量（不联网、不读真实数据）。

钉住四条容易被悄悄改坏的纪律：
1. **额度用量只有唯一来源** —— 续跑要靠 `accumulate_used(rows)` 继承已用量，
   否则同一 tag 断点重跑会重新领满额度，实际消耗翻倍；
2. **状态互斥** —— 一个类只能落在 A/B/无 之一，不能既 `OK_GE1` 又 `RESEARCH_ONLY`；
3. **下载失败 ≠ 视觉不达标** —— 预热失败必须能单独统计，不能被算成低分；
4. **报告必须带两条免责声明** —— 「未跑 ≠ 没有货」「B 级 ≠ 合格」。
"""
import importlib.util
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "skills", "product-scorecard", "scripts"))


def _load():
    path = os.path.join(BASE, "scripts", "full_coverage.py")
    spec = importlib.util.spec_from_file_location("full_coverage_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


FC = _load()


class Test额度累计(unittest.TestCase):
    def test_续跑时继承已用额度(self):
        rows = [{"visual_used": 10}, {"visual_used": 6}]
        self.assertEqual(FC.accumulate_used(rows), 16)

    def test_缺失或非法值不炸(self):
        rows = [{}, None, {"visual_used": None}, {"visual_used": "3"}, {"visual_used": "x"}]
        self.assertEqual(FC.accumulate_used(rows), 3)

    def test_空批为0(self):
        self.assertEqual(FC.accumulate_used([]), 0)


class Test状态判定(unittest.TestCase):
    def _res(self, **f):
        base = {"selected": 0, "visual_in_budget": 0, "pending_availability": 0,
                "research_only": 0}
        base.update(f)
        return {"funnel": base, "products": []}

    def test_有合格就是A级(self):
        st, reason = FC.classify_sub_result(
            self._res(selected=2, visual_in_budget=5), {},
            evidence={"solid": 2, "ambiguous": 0, "generic_only": 0})
        self.assertEqual(st, FC.ST_OK)
        self.assertIn("合格 2", reason)

    def test_合格款全是款式堆词只能算A减(self):
        """实测教训：棒球帽唯一合格款标题是「画家帽…贝雷帽」，不能据此宣布达标。"""
        st, reason = FC.classify_sub_result(
            self._res(selected=1, visual_in_budget=5), {},
            evidence={"solid": 0, "ambiguous": 1, "generic_only": 0})
        self.assertEqual(st, FC.ST_OK_AMB)
        self.assertIn("堆词", reason)

    def test_只靠通用词命中也是A减(self):
        st, reason = FC.classify_sub_result(
            self._res(selected=1, visual_in_budget=5), {},
            evidence={"solid": 0, "ambiguous": 0, "generic_only": 1})
        self.assertEqual(st, FC.ST_OK_AMB)
        self.assertIn("通用词", reason)

    def test_有确定归属的合格款就仍是A级(self):
        st, _ = FC.classify_sub_result(
            self._res(selected=2, visual_in_budget=5), {},
            evidence={"solid": 1, "ambiguous": 1, "generic_only": 0})
        self.assertEqual(st, FC.ST_OK)

    def test_一件没评上不能算低分(self):
        st, _ = FC.classify_sub_result(self._res(visual_in_budget=0), {})
        self.assertEqual(st, FC.ST_NO_VISUAL)

    def test_缺可售证据优先于研究分(self):
        st, _ = FC.classify_sub_result(
            self._res(visual_in_budget=4, pending_availability=1, research_only=2), {})
        self.assertEqual(st, FC.ST_PENDING)

    def test_研究分带出下限(self):
        st, reason = FC.classify_sub_result(
            self._res(visual_in_budget=4, research_only=2), {"research_min_visual": 8})
        self.assertEqual(st, FC.ST_RESEARCH)
        self.assertIn("8", reason)

    def test_全低分说明最高分(self):
        res = self._res(visual_in_budget=3)
        res["products"] = [{"visual_score": 7}, {"visual_score": 5}]
        st, reason = FC.classify_sub_result(res, {})
        self.assertEqual(st, FC.ST_LOW_VISUAL)
        self.assertIn("7", reason)

    def test_状态互斥(self):
        vals = [FC.ST_OK, FC.ST_PENDING, FC.ST_RESEARCH, FC.ST_LOW_VISUAL,
                FC.ST_NO_VISUAL, FC.ST_NO_CANDIDATE, FC.ST_DEFERRED]
        self.assertEqual(len(vals), len(set(vals)))


class Test歧义标注(unittest.TestCase):
    def test_款式堆词计入歧义(self):
        products = [{"title": "男女士户外夏凉贝雷帽韩版运动鸭舌帽"},
                    {"title": "渔夫帽男"}]
        self.assertEqual(FC.ambiguous_count(products), 1)

    def test_空标题不算歧义(self):
        self.assertEqual(FC.ambiguous_count([{"title": ""}, {}]), 0)

    def test_通用词不算竞争类(self):
        """「渔夫帽…帽子」里的「帽子」不该让它变成歧义。"""
        self.assertEqual(FC.ambiguous_count([{"title": "渔夫帽 大檐 帽子"}]), 0)

    def test_证据强度分三档(self):
        sel = [{"title": "渔夫帽男"},
               {"title": "渔夫帽 贝雷帽 双面戴"},
               {"title": "帽子男学生军训帽"}]
        ev = FC.evidence_stats(sel, "渔夫帽")
        self.assertEqual(ev["solid"], 1)
        self.assertEqual(ev["ambiguous"], 1)      # 渔夫帽 + 贝雷帽 都具体
        self.assertEqual(ev["generic_only"], 0)   # 「帽子」只归棒球帽，与渔夫帽无关

    def test_只靠通用词命中单列(self):
        ev = FC.evidence_stats([{"title": "帽子男学生军训帽"}], "棒球帽")
        self.assertEqual(ev["generic_only"], 1)
        self.assertEqual(ev["solid"], 0)


class Test图片预热(unittest.TestCase):
    def test_下载失败单独计数不中断(self):
        calls = {"n": 0}
        origin = FC.visual_assess.localize_image

        def fake(url, cache_dir=None):
            calls["n"] += 1
            if "bad" in url:
                raise RuntimeError("403")
            return "/tmp/ok"

        FC.visual_assess.localize_image = fake
        try:
            stat = FC.prewarm([{"image_url": "http://a/1.jpg"},
                               {"image_url": "http://b/bad.jpg"},
                               {"image_url": "http://a/1.jpg"}],
                              interval=0, rounds=2)
        finally:
            FC.visual_assess.localize_image = origin
        self.assertEqual(stat["total"], 2)      # 同一 URL 只下一次
        self.assertEqual(stat["cached"], 1)
        self.assertEqual(stat["failed"], 1)
        self.assertGreaterEqual(calls["n"], 3)  # 失败件在第二轮被补


class Test报告纪律(unittest.TestCase):
    def test_必须带两条免责声明(self):
        rows = [{"major": "头饰", "sub": "棒球帽", "source": "existing",
                 "status": FC.ST_DEFERRED, "reason": "额度用完", "funnel": {},
                 "selected": [], "candidates": 0}]
        md = FC.render_report(rows, {"tag": "t", "pool_total": 52, "per_sub": 5,
                                     "repeats": 3, "budget": 100, "visual_used": 0,
                                     "elapsed": 1.0})
        self.assertIn("未跑 ≠ 没有货", md)
        self.assertIn("B 级不等于合格", md)

    def test_A级明细标注归属歧义(self):
        rows = [{"major": "头饰", "sub": "贝雷帽", "source": "existing",
                 "status": FC.ST_OK, "reason": "合格 1 款", "candidates": 1,
                 "funnel": {"selected": 1},
                 "selected": [{"title": "贝雷帽 鸭舌帽 两用", "visual_score": 13,
                               "price_low": 10.0, "price_high": 10.0,
                               "start_num": 1, "availability_tier": "IN_STOCK",
                               "product_url": "http://x"}]}]
        md = FC.render_report(rows, {"tag": "t", "pool_total": 52, "per_sub": 5,
                                     "repeats": 3, "budget": 100, "visual_used": 1,
                                     "elapsed": 1.0})
        self.assertIn("也像棒球帽", md)


if __name__ == "__main__":
    unittest.main()
