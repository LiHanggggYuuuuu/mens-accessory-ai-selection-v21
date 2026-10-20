# -*- coding: utf-8 -*-
"""覆盖矩阵与自主发现分组的判定不变量（不联网、不读真实数据）。

钉住两条容易被悄悄改坏的纪律：
1. **0 商品不等于市场没有** —— 缺口优先级只能依据「现有数据里有多少」，不能凭 0 推断无货；
2. **未归类商品里无关类目必须先剔除** —— 否则「内裤/瑜伽服」会被当成候选新小类，
   把自主发现变成噪声放大器。
"""
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def _load():
    import importlib.util
    path = os.path.join(BASE, "scripts", "coverage_matrix.py")
    spec = importlib.util.spec_from_file_location("coverage_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cov = _load()

POOL = {
    "头饰": ["棒球帽", "贝雷帽"],
    "颈饰": ["毛衣链", "古巴链"],
}


def _item(pid, title, price=10.0):
    return {"product_id": pid, "title": title, "price_low": price}


class TestClassifyNew(unittest.TestCase):

    def test_防护面罩被识别为候选品类(self):
        self.assertEqual(cov.classify_new("防晒面罩男女冰丝挂耳护颈围脖"), "防护面罩/脖套")

    def test_发带被识别为候选品类(self):
        self.assertEqual(cov.classify_new("波西米亚瑜伽运动发带止汗吸汗"), "发带/头带")

    def test_无关类目先归噪声(self):
        """内裤/内衣必须先落进噪声组，不能进候选。"""
        for t in ("男士内裤冰丝平角裤", "秋冬加绒瑜伽服外套", "万圣节充气服"):
            self.assertEqual(cov.classify_new(t), "非配饰(噪声)", t)

    def test_两者都不匹配归其他(self):
        self.assertEqual(cov.classify_new("某个说不清的配件"), "其他未归类")


class TestBuild(unittest.TestCase):

    def setUp(self):
        self.rows = {
            "1": _item("1", "男士棒球帽 鸭舌帽", 12.0),
            "2": _item("2", "男士棒球帽 嘻哈", 15.0),
            "3": _item("3", "古巴链 男 钛钢", 22.0),
            "4": _item("4", "防晒面罩 冰丝", 1.7),
            "5": _item("5", "男士内裤 平角", 8.0),
        }
        self.m = cov.build(POOL, self.rows, done={"棒球帽"}, qualified={"棒球帽": 2})

    def test_按小类计数(self):
        flat = {r["sub"]: r for x in self.m["majors"] for r in x["rows"]}
        self.assertEqual(flat["棒球帽"]["products"], 2)
        self.assertEqual(flat["古巴链"]["products"], 1)
        self.assertEqual(flat["贝雷帽"]["products"], 0)

    def test_已做标记与合格数(self):
        flat = {r["sub"]: r for x in self.m["majors"] for r in x["rows"]}
        self.assertTrue(flat["棒球帽"]["piloted"])
        self.assertEqual(flat["棒球帽"]["qualified"], 2)
        self.assertFalse(flat["古巴链"]["piloted"])

    def test_未归类与跨小类统计(self):
        self.assertEqual(self.m["unclassified"], 2)       # 面罩 + 内裤
        self.assertEqual(self.m["classified"], 3)
        self.assertEqual(self.m["subs_covered_by_data"], 2)
        self.assertEqual(self.m["unclassified_groups"]["防护面罩/脖套"], 1)
        self.assertEqual(self.m["unclassified_groups"]["非配饰(噪声)"], 1)

    def test_大类汇总覆盖数(self):
        by = {x["major"]: x for x in self.m["majors"]}
        self.assertEqual(by["头饰"]["piloted"], 1)
        self.assertEqual(by["颈饰"]["piloted"], 0)
        self.assertEqual(by["头饰"]["with_products"], 1)   # 只有棒球帽有货


class TestRender(unittest.TestCase):

    def test_报告标注0商品不等于无货(self):
        m = cov.build(POOL, {"1": _item("1", "男士棒球帽")}, done={"棒球帽"}, qualified={})
        md = cov.render(m, POOL)
        self.assertIn("0 商品 ≠ 市场没有", md)
        self.assertIn("本矩阵只反映", md, "必须声明不等于项目整体覆盖")

    def test_缺口分三类都出现在报告里(self):
        rows = {"1": _item("1", "男士棒球帽"), "2": _item("2", "古巴链 男")}
        m = cov.build(POOL, rows, done={"棒球帽"}, qualified={})
        md = cov.render(m, POOL)
        self.assertIn("可直接进详情+视觉", md)
        self.assertIn("换搜索词", md)

    def test_自主发现段说明未接入原因(self):
        m = cov.build(POOL, {"1": _item("1", "防晒面罩 冰丝")}, done=set(), qualified={})
        md = cov.render(m, POOL)
        self.assertIn("没有接入", md)
        self.assertIn("candidate", md)


if __name__ == "__main__":
    unittest.main()
