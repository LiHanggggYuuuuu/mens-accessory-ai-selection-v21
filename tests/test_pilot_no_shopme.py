# -*- coding: utf-8 -*-
"""试点脚本的判定与容错不变量（不联网、不调模型）。

覆盖两个 2026-10-19 实测踩到的坑：
1. 视觉调用**瞬时失败**若不重试，会被记成「视觉不达标」，直接压低合格款数；
2. 未达标原因只报第一个闸门，会把「可售证据不足」误说成「视觉全不达标」。
"""
import os
import sys
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def _load_pilot():
    import importlib.util
    path = os.path.join(BASE, "scripts", "pilot_no_shopme.py")
    spec = importlib.util.spec_from_file_location("pilot_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pilot = _load_pilot()


class TestVisualRetry(unittest.TestCase):
    """视觉是「件/批」额度：重试同一件不额外占额度，但必须救回瞬时失败。"""

    def setUp(self):
        pilot.VISUAL_STATS.update({"items": 0, "attempts": 0, "recovered": 0})
        self.items = [{"product_id": str(i), "product_key": f"k{i}", "title": f"t{i}",
                       "image_url": f"http://x/{i}.jpg"} for i in range(3)]

    def test_瞬间失败会重试并救回(self):
        calls = {"n": 0}

        def flaky(it):
            calls["n"] += 1
            # 每件的第 1 次失败，第 2 次成功
            if calls["n"] % 2 == 1:
                return {"status": "missing", "reason": "网络错误"}
            return {"status": "ok", "visual_score": 13}

        with mock.patch.object(pilot, "_assess_once", flaky), \
                mock.patch.object(pilot, "VISUAL_RETRY_BACKOFF", (0, 0)):
            out = pilot.assess_visual(self.items, {"visual_call_limit": 60})

        self.assertEqual(len(out), 3)
        for v in out.values():
            self.assertEqual(v["status"], "ok")
            self.assertEqual(v["attempts"], 2)     # 失败 1 次 + 成功 1 次
        self.assertEqual(pilot.VISUAL_STATS["recovered"], 3)
        self.assertEqual(pilot.VISUAL_STATS["items"], 3)   # 重试不额外计件

    def test_一直失败如实记missing且保留原因(self):
        with mock.patch.object(pilot, "_assess_once",
                               lambda it: {"status": "missing", "reason": "模型 429"}), \
                mock.patch.object(pilot, "VISUAL_RETRY_BACKOFF", (0, 0)):
            out = pilot.assess_visual(self.items, {"visual_call_limit": 60})

        for v in out.values():
            self.assertEqual(v["status"], "missing")
            self.assertEqual(v["reason"], "模型 429")      # 不吞原因
            self.assertEqual(v["attempts"], 3)             # 1 + 2 次重试

    def test_额度按件算不按调用算(self):
        with mock.patch.object(pilot, "_assess_once",
                               lambda it: {"status": "ok", "visual_score": 10}), \
                mock.patch.object(pilot, "VISUAL_RETRY_BACKOFF", (0,)):
            out = pilot.assess_visual(self.items, {"visual_call_limit": 2})
        self.assertEqual(len(out), 2)                      # 只 2 件进评估

    def test_全批剩余额度会压过每类上限(self):
        """10 类 × 10 件会冲破全批总额度：必须由剩余件额度兜住。"""
        with mock.patch.object(pilot, "_assess_once",
                               lambda it: {"status": "ok", "visual_score": 10}), \
                mock.patch.object(pilot, "VISUAL_RETRY_BACKOFF", (0,)):
            # 每类上限 3 件、全批只剩 1 件 → 只评 1 件
            out = pilot.assess_visual(self.items, {"visual_call_limit": 100},
                                      budget_left=1)
        self.assertEqual(len(out), 1)

    def test_剩余额度为零时不评估(self):
        with mock.patch.object(pilot, "_assess_once",
                               lambda it: {"status": "ok", "visual_score": 10}):
            out = pilot.assess_visual(self.items, {"visual_call_limit": 100},
                                      budget_left=0)
        self.assertEqual(out, {})


class TestDiagnoseBlocker(unittest.TestCase):
    """未达标原因必须能同时指出多个闸门，且区分「没评」与「不达标」。"""

    def _funnel(self, **kw):
        base = {"selected": 0, "matched": 10, "detail_checked": 6, "visual_ok": 6,
                "visual_missing_transient": 0, "visual_not_assessed": 0,
                "visual_pass_12": 0, "availability_available": 6, "unique_styles": 6}
        base.update(kw)
        return base

    def test_达标时无原因(self):
        self.assertEqual(pilot.diagnose_blocker(self._funnel(selected=3)), "")

    def test_供给为零单独说明(self):
        self.assertIn("无该小类的男款供给", pilot.diagnose_blocker(self._funnel(matched=0)))

    def test_可售与视觉并列报出(self):
        text = pilot.diagnose_blocker(self._funnel(availability_available=1, visual_pass_12=1))
        self.assertIn("可售字段可用仅 1/6", text)
        self.assertIn("视觉≥12 仅 1 件", text)

    def test_视觉没评不等于不达标(self):
        text = pilot.diagnose_blocker(self._funnel(visual_ok=0, visual_missing_transient=4,
                                                   visual_not_assessed=2))
        self.assertIn("调用失败 4 件", text)
        self.assertIn("超额度未评 2 件", text)

    def test_款式不足报出(self):
        text = pilot.diagnose_blocker(self._funnel(visual_pass_12=3, unique_styles=2))
        self.assertIn("不同款式仅 2 个", text)


class TestStyleRepresentative(unittest.TestCase):
    """同簇只计 1 款，且必须由最强的一件当代表（不能按遇到顺序）。"""

    def _row(self, pk, cluster, score, status="SELECTED", avail="AVAILABLE"):
        return {"product_key": pk, "style_cluster": cluster, "visual_score": score,
                "selection_status": status, "availability": avail}

    def test_低分先出现也不能占住簇(self):
        low = self._row("a", "c1", 11)
        high = self._row("b", "c1", 13)
        pilot.mark_style_representatives([low, high])
        self.assertFalse(low["style_representative"])
        self.assertTrue(high["style_representative"])
        self.assertEqual(low["selection_status"], "SELECTED_DUPLICATE_CLUSTER")

    def test_不同簇各留一个代表(self):
        rows = [self._row("a", "c1", 12), self._row("b", "c2", 9, status="NEEDS_REVIEW")]
        pilot.mark_style_representatives(rows)
        self.assertTrue(all(r["style_representative"] for r in rows))

    def test_同分时优先可售证据(self):
        no_avail = self._row("a", "c1", 13, avail="UNKNOWN")
        avail = self._row("b", "c1", 13)
        pilot.mark_style_representatives([no_avail, avail])
        self.assertTrue(avail["style_representative"])
        self.assertFalse(no_avail["style_representative"])

    def test_非SELECTED的重复件不改状态(self):
        first = self._row("a", "c1", 13)
        second = self._row("b", "c1", 11, status="NEEDS_REVIEW")
        pilot.mark_style_representatives([first, second])
        self.assertEqual(second["selection_status"], "NEEDS_REVIEW")


if __name__ == "__main__":
    unittest.main()
