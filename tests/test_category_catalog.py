# -*- coding: utf-8 -*-
"""品类清单的口径不变量（只读本地产物，不联网）。

钉住三条容易被悄悄改坏的纪律：
1. **品类池与分类规则必须一致** —— 只改一边会出现「池里有但永远归不进」的幽灵小类；
2. **小类不能在大类间重名** —— 否则 `(大类, 小类)` 主键会互相覆盖，计数悄悄少算；
3. **矩阵缺行不许静默** —— `missing=True` 必须能被识别，不能当成「商品数 0」。
"""
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def _load():
    import importlib.util
    path = os.path.join(BASE, "scripts", "category_catalog.py")
    spec = importlib.util.spec_from_file_location("catalog_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cat_mod = _load()


class 品类清单口径(unittest.TestCase):
    def setUp(self):
        self.pool = cat_mod.load_pool()
        self.rows = cat_mod.load_matrix()
        self.cat = cat_mod.build_catalog(self.pool, self.rows)

    def test_大类小类计数(self):
        self.assertEqual(self.cat["major_count"], 10)
        self.assertEqual(self.cat["sub_count"], 52)

    def test_品类池与分类规则一致(self):
        from v2 import taxonomy
        pool = {s for subs in self.pool["confirmed"].values() for s in subs}
        rules = {r[1] for r in taxonomy.RULES}
        self.assertEqual(pool - rules, set(), "池里有但规则归不进")
        self.assertEqual(rules - pool, set(), "规则里有但池里没有")

    def test_小类不跨大类重名(self):
        names = [i["sub"] for m in self.cat["majors"] for i in m["subs"]]
        self.assertEqual(len(names), len(set(names)))

    def test_矩阵每个小类都有行(self):
        missing = [(i["major"], i["sub"]) for m in self.cat["majors"]
                   for i in m["subs"] if i["missing"]]
        self.assertEqual(missing, [], f"覆盖矩阵缺行：{missing}")

    def test_矩阵行数等于小类数(self):
        self.assertEqual(len(self.rows), self.cat["sub_count"])

    def test_已做小类与合格款合计(self):
        self.assertEqual(self.cat["done_count"], 10)
        self.assertEqual(self.cat["selected_total"], 11)

    def test_候选为空_黑名单含香水(self):
        self.assertEqual(self.cat["candidate"], [])
        self.assertIn("香水", self.cat["blocked"])

    def test_报告含52行明细与两条免责(self):
        md = cat_mod.render_markdown(self.cat)
        detail = [ln for ln in md.splitlines()
                  if ln.startswith("| ") and ln.count("|") == 7]
        # 表头 1 行 + 52 行明细（7 个竖线 = 6 列）
        self.assertEqual(len(detail) - 1, 52)
        self.assertIn("不代表市场没有", md)
        self.assertIn("不含 V2.1 父批次历史成绩", md)


class 缺口优先级判定(unittest.TestCase):
    def test_零商品与高库存分档(self):
        pool = {"confirmed": {"测试大类": ["甲", "乙", "丙"]},
                "candidate": [], "blocked": []}
        rows = {("测试大类", "甲"): (0, False, "—"),
                ("测试大类", "乙"): (25, False, "—"),
                ("测试大类", "丙"): (3, True, "2")}
        md = cat_mod.render_markdown(cat_mod.build_catalog(pool, rows))
        self.assertIn("| 测试大类 | 甲 | 0 | — | — | 需新搜索词 |", md)
        self.assertIn("| 测试大类 | 乙 | 25 | — | — | **可直采** |", md)
        self.assertIn("| 测试大类 | 丙 | 3 | ✅ | 2 | 已做 |", md)

    def test_缺行标记为missing而不是零(self):
        pool = {"confirmed": {"测试大类": ["甲"]}, "candidate": [], "blocked": []}
        cat = cat_mod.build_catalog(pool, {})
        item = cat["majors"][0]["subs"][0]
        self.assertTrue(item["missing"])
        self.assertIsNone(item["goods"])


if __name__ == "__main__":
    unittest.main()
