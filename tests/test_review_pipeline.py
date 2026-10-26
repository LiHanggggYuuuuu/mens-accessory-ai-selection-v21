# -*- coding: utf-8 -*-
"""审核流水线（清单页 -> 导出 JSON -> 落库）的守卫测试。

为什么单独建这个文件
--------------------
2026-10-26 首次实现时踩了一个坑：名单是 12 列，``split('|')`` 后 ``c[11]`` 是
「状态（待发起）」，``c[12]`` 才是「店主审核（⬜）」。第一版写成 ``c[11]``，
把 3 行的「状态」覆盖成了判决值，而自检只看「行尾还是不是 ⬜」——
行尾确实还是 ⬜（因为它动的是前一列），于是**测试全绿、数据已坏**。

下面这些用例钉的就是这些「看起来对、实际写错格」的情形：
* 列位：状态列与审核列必须是两个不同的格，写入只许动后者。
* 键：名单里序号是每个小类各自从 1 开始的，只用序号会互相覆盖。
* 拒绝：商品名不符 / 指纹不符 / 非法判决值 / 状态列已被写脏，一律整体拒写。
"""
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MD = os.path.join(BASE, "data", "reports", "选品名单_全量.md")


def _load(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


LIST = _load("_mk_review", os.path.join(BASE, "scripts", "make_review_list.py"))
APPLY = _load("_apply_review", os.path.join(BASE, "scripts", "apply_review.py"))


def _tmp_md() -> str:
    fd, p = tempfile.mkstemp(suffix=".md")
    os.close(fd)
    shutil.copyfile(MD, p)
    return p


def _find_row_line(lines: list[str], cat: str, idx: int) -> int | None:
    """按「小类+序号」定位行号。只按序号会在跨小类时命中错的那一行。"""
    cur = ""
    for i, line in enumerate(lines):
        if line.startswith("## "):
            cur = line[3:].strip()
            continue
        if cur == cat and line.startswith(f"| {idx} |"):
            return i
    return None


class Columns(unittest.TestCase):
    """列位：状态与审核必须是两格。"""

    def test_状态列与审核列是两个不同的格(self):
        """不变量（长期有效）：审核列只能是 ⬜/三种判决，状态列不许出现判决词。

        不写「审核列必须全是 ⬜」——那在店主审完之后就会红，是把「此刻的数据」
        当成「结构约束」，属于会天天误报的断言。
        """
        rows = APPLY.load_rows()
        self.assertTrue(rows, "名单解析出 0 行")
        for r in rows:
            self.assertIn(r["review"], ("⬜", "索样", "放弃", "待定"),
                          f"{r['cat']} #{r['idx']} 审核列出现了意外值 {r['review']!r}")
            self.assertNotIn(r["status"], ("索样", "放弃", "待定"),
                             f"{r['cat']} #{r['idx']} 状态列被写成了判决值")

    def test_写入只动审核列不动状态列(self):
        p = _tmp_md()
        try:
            rows = APPLY.load_rows(p)
            target = rows[0]
            before = {"status": target["status"], "review": target["review"]}
            new = "索样" if before["review"] != "索样" else "放弃"
            items = [{"key": APPLY.row_key(target["cat"], target["idx"]), "new": new}]
            n = APPLY.apply_md(items, p)
            self.assertEqual(n, 1)

            # 直接按原始文本核对两列，不经过被测代码
            with io.open(p, encoding="utf-8") as fh:
                lines = fh.readlines()
            li = _find_row_line(lines, target["cat"], target["idx"])
            self.assertIsNotNone(li, "目标行没找到")
            c = lines[li].rstrip("\n").split("|")
            self.assertEqual(c[11].strip(), before["status"], "状态列被写坏了")
            self.assertEqual(c[12].strip(), new, "审核列没写进去")
        finally:
            os.remove(p)

    def test_状态列已被写脏时拒绝(self):
        p = _tmp_md()
        try:
            rows = APPLY.load_rows(p)
            target = rows[0]
            # 手工把状态列写成判决值，模拟「之前写错列」的现场
            with io.open(p, encoding="utf-8") as fh:
                lines = fh.readlines()
            li = _find_row_line(lines, target["cat"], target["idx"])
            self.assertIsNotNone(li)
            c = lines[li].rstrip("\n").split("|")
            c[11] = " 索样 "
            lines[li] = "|".join(c) + "\n"
            with io.open(p, "w", encoding="utf-8") as fh:
                fh.write("".join(lines))

            items = [{"key": APPLY.row_key(target["cat"], target["idx"]), "new": "放弃"}]
            with self.assertRaises(SystemExit):
                APPLY.apply_md(items, p)
        finally:
            os.remove(p)


class Keys(unittest.TestCase):
    """键：序号在小类内才唯一。"""

    def test_序号本身不唯一(self):
        rows = LIST.parse()
        idxs = [r["idx"] for r in rows]
        self.assertGreater(len(idxs) - len(set(idxs)), 0,
                           "这条用例假设名单序号跨小类重复；若名单已改成全局编号，应改测试而不是删")

    def test_复合键全局唯一(self):
        rows = LIST.parse()
        keys = [LIST.row_key(r) for r in rows]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len(keys), len(rows))


class Validate(unittest.TestCase):
    """拒绝路径：任何一种对不上都必须整体拒写。"""

    def setUp(self):
        self.rows = APPLY.load_rows()
        self.sha = APPLY.sha256_of(MD)
        r = self.rows[0]
        self.good = {
            "schema": APPLY.SCHEMA,
            "source_sha256": self.sha,
            "decisions": [{"key": APPLY.row_key(r["cat"], r["idx"]), "idx": r["idx"],
                           "cat": r["cat"], "name": r["name"], "verdict": "sample"}],
        }

    def test_正常样例无错(self):
        errors, _ = APPLY.validate(self.good, self.rows, self.sha)
        self.assertEqual(errors, [])

    def test_商品名不符被拒(self):
        bad = {**self.good, "decisions": [dict(self.good["decisions"][0], name="张冠李戴")]}
        errors, _ = APPLY.validate(bad, self.rows, self.sha)
        self.assertTrue(any("商品名对不上" in e for e in errors), errors)

    def test_指纹不符被拒(self):
        bad = {**self.good, "source_sha256": "0" * 64}
        errors, _ = APPLY.validate(bad, self.rows, self.sha)
        self.assertTrue(any("指纹不符" in e for e in errors), errors)

    def test_非法判决值被拒(self):
        bad = {**self.good, "decisions": [dict(self.good["decisions"][0], verdict="approve")]}
        errors, _ = APPLY.validate(bad, self.rows, self.sha)
        self.assertTrue(any("不在" in e for e in errors), errors)

    def test_缺小类名被拒(self):
        bad = {**self.good, "decisions": [{"idx": 1, "name": "x", "verdict": "sample"}]}
        errors, _ = APPLY.validate(bad, self.rows, self.sha)
        self.assertTrue(any("缺小类名" in e for e in errors), errors)

    def test_缺序号或重复被拒(self):
        d = self.good["decisions"][0]
        bad = {**self.good, "decisions": [d, dict(d)]}
        errors, _ = APPLY.validate(bad, self.rows, self.sha)
        self.assertTrue(any("重复出现" in e for e in errors), errors)


class Page(unittest.TestCase):
    """页面：占位符必须替换完，每件三颗按钮，键唯一。"""

    def test_渲染结果无残留占位符(self):
        page = LIST.render(LIST.parse())
        self.assertNotIn("@@", page)

    def test_每件三颗按钮且键唯一(self):
        rows = LIST.parse()
        page = LIST.render(rows)
        self.assertEqual(page.count('<button type="button" data-v='), len(rows) * 3)
        self.assertEqual(page.count('class="card"'), len(rows))
        keys = [LIST.row_key(r) for r in rows]
        for k in keys:
            self.assertEqual(page.count(f'data-key="{k}"'), 1, f"键 {k} 出现次数不是 1")

    def test_页面内嵌指纹等于当前名单指纹(self):
        page = LIST.render(LIST.parse())
        self.assertIn(LIST.source_sha(), page)

    def test_基础脚本不依赖localStorage也能跑(self):
        """页面脚本必须把 localStorage 包在 try/catch 里。

        预览面板的沙箱 iframe 会让 ``localStorage`` 的 getter 直接抛 SecurityError，
        未包裹时整段脚本在第一行就死掉 —— 按钮全部无反应。这条断言钉住那个包裹。
        """
        page = LIST.render(LIST.parse())
        self.assertIn("try {", page)
        self.assertRegex(page, r"try\s*\{[^}]*(?:localStorage\.getItem|JSON\.parse)")
        self.assertIn("catch (e) { storeOk = false; }", page)


if __name__ == "__main__":
    unittest.main(verbosity=2)
