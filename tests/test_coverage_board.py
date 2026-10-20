# -*- coding: utf-8 -*-
"""跨批次覆盖看板的判定不变量（不联网、不读真实批次）。

钉住三条：
1. **未跑 ≠ 没有货** —— 没有结果的小类必须标 TODO，不能因为「0 合格」就算无供给；
2. **同一小类多批次取最好的那次** —— 否则后跑的浅批次会把前面选出的款覆盖掉；
3. **备选不等于合格** —— 只有 `selected>=1` 才算达标。
"""
import importlib.util
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def _load():
    path = os.path.join(BASE, "scripts", "coverage_board.py")
    spec = importlib.util.spec_from_file_location("coverage_board_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CB = _load()


def _row(sub, *, selected=0, pending=0, research=0, candidates=10, tag="t1",
         visual_ok=3, pass12=0, titles=None):
    row = {"_sub": sub, "_tag": tag, "status": "X", "reason": "r",
           "candidates": candidates, "ambiguous": 0,
           "funnel": {"selected": selected, "pending_availability": pending,
                      "research_only": research, "visual_ok": visual_ok,
                      "visual_pass_12": pass12, "detail_checked": 4}}
    if titles is None and selected:
        titles = [f"{sub} 男"] * selected   # 默认给「具体款式词命中」的硬证据
    if titles is not None:
        row["selected"] = [{"title": t} for t in titles]
    return row


class Test分级(unittest.TestCase):
    def test_有合格才是达标(self):
        self.assertEqual(CB.level_of(_row("棒球帽", selected=1)), CB.LV_DONE)

    def test_合格款全是堆词不算达标(self):
        row = _row("棒球帽", selected=1,
                   titles=["美式复古遮阳帽 画家帽 鸭舌帽 贝雷帽"])
        self.assertEqual(CB.level_of(row), CB.LV_B)

    def test_只靠通用词命中不算达标(self):
        row = _row("棒球帽", selected=1, titles=["帽子男学生军训帽"])
        self.assertEqual(CB.level_of(row), CB.LV_B)

    def test_具体款式词命中算达标(self):
        row = _row("渔夫帽", selected=1, titles=["渔夫帽 大檐 帽子"])
        self.assertEqual(CB.level_of(row), CB.LV_DONE)

    def test_缺可售证据算备选(self):
        self.assertEqual(CB.level_of(_row("a", pending=1)), CB.LV_B)

    def test_视觉8到11算备选(self):
        self.assertEqual(CB.level_of(_row("a", research=2)), CB.LV_B)

    def test_评了但全低分算无款(self):
        self.assertEqual(CB.level_of(_row("a", visual_ok=3)), CB.LV_EMPTY)

    def test_没有结果算未跑而不是无货(self):
        self.assertEqual(CB.level_of(None), CB.LV_TODO)


class Test多批次合并(unittest.TestCase):
    def test_取等级最高的一次(self):
        rows = [_row("棒球帽", tag="t1"), _row("棒球帽", selected=2, tag="t2")]
        best = CB.best_by_sub(rows)
        self.assertEqual(CB.level_of(best["棒球帽"]), CB.LV_DONE)
        self.assertEqual(best["棒球帽"]["_tag"], "t2")

    def test_浅批次不会覆盖深批次(self):
        rows = [_row("棒球帽", selected=3, tag="t1"), _row("棒球帽", visual_ok=1, tag="t2")]
        best = CB.best_by_sub(rows)
        self.assertEqual(int(best["棒球帽"]["funnel"]["selected"]), 3)


class Test看板输出(unittest.TestCase):
    def setUp(self):
        self.board = [
            {"major": "头饰", "sub": "贝雷帽", "level": CB.LV_DONE, "tag": "t1",
             "status": "OK_GE1", "candidates": 5, "detail": 5, "visual_ok": 5,
             "pass12": 1, "selected": 1, "pending": 0, "research": 0,
             "ambiguous": 0, "reason": "合格 1 款"},
            {"major": "头饰", "sub": "渔夫帽", "level": CB.LV_TODO, "tag": "",
             "status": "", "candidates": 0, "detail": 0, "visual_ok": 0, "pass12": 0,
             "selected": 0, "pending": 0, "research": 0, "ambiguous": 0,
             "reason": "本批未跑"},
        ]
        self.summary = {"total": 52, "done": 1, "b": 0, "empty": 0, "todo": 51,
                        "tags": ["t1"], "rows": 1}

    def test_两条免责声明必在(self):
        md = CB.render(self.board, self.summary)
        self.assertIn("未跑 ≠ 没有货", md)
        self.assertIn("备选不等于合格", md)

    def test_未跑类进补采清单(self):
        md = CB.render(self.board, self.summary)
        self.assertIn("下一步该补的类", md)
        self.assertIn("渔夫帽", md)

    def test_差额按总数算(self):
        md = CB.render(self.board, self.summary)
        self.assertIn("还差 **51 类**", md)


class Test真实品类池(unittest.TestCase):
    def test_看板覆盖全部52小类(self):
        board, summary = CB.build(tags=["__不存在的批次__"])
        self.assertEqual(len(board), 52)
        self.assertEqual(summary["total"], 52)
        self.assertEqual(summary["todo"], 52)  # 过滤掉所有批次 → 全部未跑

    def test_小类不重复(self):
        board, _ = CB.build(tags=["__不存在的批次__"])
        self.assertEqual(len({b["sub"] for b in board}), len(board))


if __name__ == "__main__":
    unittest.main()
