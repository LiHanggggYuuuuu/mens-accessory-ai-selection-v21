# -*- coding: utf-8 -*-
"""M5 验收测试：T31（六份 Skill 一致性）、T32（竞品部分快照），以及审核桥。

审核桥（publish + review）是「保持原有两步人工审核」的落地件，必须证明：
报告编号 → 商品 → 状态迁移 → 审核日志，四者一致且可审计。
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

PY = sys.executable
SKILLS = ("cross-platform-trend-insight", "category-opportunity", "pricing-analyzer",
          "product-scorecard", "competitor-monitor", "union-search")

# T31：这些措辞是本次升级**明确修掉的旧行为**，不得再出现在 Skill 文档里
STALE_PATTERNS = [
    (r"最多\s*15", "「最多 15 件」的视觉截断旧口径"),
    (r"前\s*15", "「只取前 15 件」旧口径"),
    (r"给\s*8\s*分", "「缺失给 8 分」旧保守档"),
    (r"保守档\s*8", "「保守档 8 分」旧口径"),
    (r"固定\s*50\s*[-–~]\s*300", "「固定 50-300 价格带」旧口径"),
    (r"最低成本.*保守利润", "「最低成本即保守利润」旧口径"),
]


class TestSkillDocs(unittest.TestCase):
    """T31：六份 Skill 的 frontmatter、命令、硬编码一致性。"""

    def test_六份SKILL均存在且frontmatter合法(self):
        for name in SKILLS:
            path = os.path.join(BASE_DIR, "skills", name, "SKILL.md")
            self.assertTrue(os.path.exists(path), f"缺少 {path}")
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
            self.assertTrue(text.startswith("---"), f"{name}: 缺少 YAML frontmatter")
            block = text.split("---")[1]
            self.assertRegex(block, r"(?m)^name\s*:\s*\S+", f"{name}: frontmatter 缺 name")
            self.assertRegex(block, r"(?m)^description\s*:\s*\S+",
                             f"{name}: frontmatter 缺 description")
            self.assertGreater(len(text), 800, f"{name}: 内容过于单薄")

    def test_不得残留已修掉的旧硬编码(self):
        bad = []
        for name in SKILLS:
            path = os.path.join(BASE_DIR, "skills", name, "SKILL.md")
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
            for pat, why in STALE_PATTERNS:
                for m in re.finditer(pat, text):
                    line = text[:m.start()].count("\n") + 1
                    if re.search(r"(已废弃|不再|禁止|旧口径|不得|移除|废弃|不做|不静默|隐式)",
                                 text[max(0, m.start() - 60):m.end() + 60]):
                        continue          # 明确标注为「已废弃/禁止」的说明是允许的
                    bad.append(f"{name}:{line} 命中旧口径「{why}」")
        self.assertEqual(bad, [], "Skill 文档残留已修掉的旧行为：\n" + "\n".join(bad))

    def test_命令help可运行(self):
        """T31：文档里给出的命令必须真的能跑起来（至少 --help 不报错）。"""
        scripts = []
        for name in SKILLS:
            d = os.path.join(BASE_DIR, "skills", name, "scripts")
            if os.path.isdir(d):
                for fn in sorted(os.listdir(d)):
                    if fn.endswith(".py") and not fn.startswith("_"):
                        scripts.append(os.path.join(d, fn))
        self.assertTrue(scripts, "未找到任何 skill 脚本")
        for s in scripts:
            r = subprocess.run([PY, s, "--help"], capture_output=True, text=True,
                               encoding="utf-8", timeout=60, cwd=BASE_DIR)
            files_text = ""
            if r.returncode != 0:
                # mjs / 交互式脚本不适用；只有 .py 且声明 argparse 的必须通过
                with open(s, "r", encoding="utf-8") as f:
                    files_text = f.read()
                if "argparse" not in files_text:
                    continue
            self.assertEqual(r.returncode, 0,
                             f"{os.path.relpath(s, BASE_DIR)} --help 失败：{(r.stderr or '')[:200]}")
            self.assertIn("usage", (r.stdout or "").lower(),
                          f"{os.path.relpath(s, BASE_DIR)} --help 未输出 usage")

    def test_配置口径一致(self):
        """Skill 文档里的六维权重必须与代码唯一真源一致。"""
        from v2.scoring import DIM_WEIGHTS
        from v2.config_v2 import WEIGHTS
        self.assertEqual(DIM_WEIGHTS, WEIGHTS, "scoring 与 config_v2 权重必须同源")
        total = sum(WEIGHTS.values())
        self.assertEqual(total, 100, f"权重合计应为 100，实际 {total}")
        scorecard = os.path.join(BASE_DIR, "skills", "product-scorecard", "SKILL.md")
        with open(scorecard, "r", encoding="utf-8") as f:
            text = f.read()
        for dim, w in WEIGHTS.items():
            self.assertIn(str(w), text, f"product-scorecard 文档未声明 {dim} 权重 {w}")


class TestCompetitorPartialSnapshot(unittest.TestCase):
    """T32：竞品快照抓取一半 / 销量口径不同。"""

    def setUp(self):
        from v2 import competitors
        self.mod = competitors

    def test_部分快照不得判下架(self):
        prev = {"A店": {"products": [{"product_name": "项链X"}, {"product_name": "戒指Y"}],
                        "sales_metric_window": "累计"}}
        cur = {"A店": {"products": [{"product_name": "项链X"}], "sales_metric_window": "累计"}}
        out = self.mod.diff_snapshots(prev, cur, coverage="PARTIAL")
        self.assertEqual(out["shops"]["A店"]["coverage"], "PARTIAL")
        gone = [u for u in out["unavailable"] if u["product_name"] == "戒指Y"]
        self.assertEqual(len(gone), 1)
        self.assertEqual(gone[0]["reason"], "NOT_IN_CURRENT_CRAWL")
        self.assertIn("不得", gone[0]["action"])
        self.assertNotIn("下架", gone[0]["reason"])

    def test_完整覆盖且确认不存在才判下架(self):
        prev = {"A店": {"products": [{"product_name": "戒指Y"}]}}
        cur = {"A店": {"products": []}}
        out = self.mod.diff_snapshots(prev, cur, coverage="COMPLETE")
        self.assertEqual(out["unavailable"][0]["reason"], "NOT_IN_CURRENT_CRAWL",
                         "完整覆盖但未显式确认不存在时仍不得直接判下架")
        prev2 = {"A店": {"products": [{"product_name": "戒指Y", "confirmed_absent": True}]}}
        out2 = self.mod.diff_snapshots(prev2, cur, coverage="COMPLETE")
        self.assertEqual(out2["unavailable"][0]["reason"], "CONFIRMED_GONE")

    def test_销量口径不同不报暴涨(self):
        prev = {"A店": {"products": [{"product_name": "项链X", "sales_volume": 100}],
                        "sales_metric_window": "累计"}}
        cur = {"A店": {"products": [{"product_name": "项链X", "sales_volume": 9000}],
                       "sales_metric_window": "近30天"}}
        out = self.mod.diff_snapshots(prev, cur)
        self.assertEqual(out["surge_alerts"], [], "口径不同不得报暴涨")
        self.assertFalse(out["shops"]["A店"]["windows_match"])
        self.assertTrue(any("销量口径" in n for n in out["notes"]))

    def test_同口径才报暴涨(self):
        prev = {"A店": {"products": [{"product_name": "项链X", "sales_volume": 100}],
                        "sales_metric_window": "近30天"}}
        cur = {"A店": {"products": [{"product_name": "项链X", "sales_volume": 200}],
                       "sales_metric_window": "近30天"}}
        out = self.mod.diff_snapshots(prev, cur)
        self.assertEqual(len(out["surge_alerts"]), 1)
        self.assertEqual(out["surge_alerts"][0]["metric_window"], "近30天")

    def test_未声明口径也不比较(self):
        prev = {"A店": {"products": [{"product_name": "X", "sales_volume": 10}]}}
        cur = {"A店": {"products": [{"product_name": "X", "sales_volume": 100}]}}
        out = self.mod.diff_snapshots(prev, cur)
        self.assertEqual(out["surge_alerts"], [])

    def test_降价仍可正常识别(self):
        prev = {"A店": {"products": [{"product_name": "X", "price": 100}]}}
        cur = {"A店": {"products": [{"product_name": "X", "price": 80}]}}
        out = self.mod.diff_snapshots(prev, cur, coverage="PARTIAL")
        self.assertEqual(len(out["price_drops"]), 1)
        self.assertEqual(out["price_drops"][0]["drop_pct"], "20%")

    def test_竞品脚本输出含unavailable且不再静默(self):
        """竞品脚本的输出契约里必须真的有 unavailable 段。"""
        out = self.mod.diff_snapshots({"A店": {"products": [{"product_name": "Y"}]}},
                                      {"A店": {"products": []}}, coverage="PARTIAL")
        self.assertIn("unavailable", out)
        self.assertIn("notes", out)


class TestPublishAndReview(unittest.TestCase):
    """审核桥：报告编号 → 旧库编号 → 两步状态机。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="v2m5_")
        self.root = os.path.join(self.tmp, "batches")
        os.makedirs(self.root, exist_ok=True)
        self.db = os.path.join(self.tmp, "legacy.db")
        with open(os.path.join(BASE_DIR, "db", "schema.sql"), "r", encoding="utf-8") as f:
            schema = f.read()
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(schema)
        finally:
            conn.close()
        # 审核桥依赖 V2 关联字段（product_key / assessment_version）——先做增量迁移
        from v2 import migrate
        mr = migrate.apply(self.db, do_backup=False)
        self.assertTrue(mr["ok"], mr)
        from v2.store import Store
        self.store = Store(os.path.join(self.tmp, "v2.db"))
        self.batch = "V2R001"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _snapshot(self, records, batch_id=None):
        from v2 import reports
        batch_id = batch_id or self.batch
        res = reports.build(batch_id, records=records, coverage={"uncovered_majors": []},
                            tasks=[], cfg={})
        self.store.save_report_snapshot(res["report_id"], batch_id, "all", res["snapshot"])
        return res["report_id"], res["snapshot"]

    def _rec(self, n, key, decision="BUY", score=70.0):
        return {"report_number": n, "product_key": key, "title": f"商品{n}",
                "platform": "taobao", "product_url": f"https://item.taobao.com/item.htm?id={n}",
                "image_url": "https://img/1.jpg", "subcategory_id": "耳夹",
                "decision": decision, "decision_reason": "r", "score_lower": score,
                "score_upper": score, "evidence_completeness": 0.8, "confidence": "HIGH",
                "dimensions": {"trend": {"score": 15, "max_score": 15},
                               "competition": {"score": 12, "max_score": 15},
                               "profit": {"score": 15, "max_score": 20},
                               "content": {"score": 7, "max_score": 10},
                               "visual": {"score": 16, "max_score": 20},
                               "reputation": {"score": 16, "max_score": 20}},
                "missing_gates": [], "hard_rejects": [], "missing_fields": [],
                "preference_notes": [], "cost_assumptions": {}, "base_contribution_rate": 0.35,
                "link_state": "VALID", "assessment_version": 1, "verification_notes": "x",
                "sources": ["shopme"], "subcategory_gap": False, "next_task": "补齐视觉"}

    def test_发布幂等且不覆盖已有状态(self):
        from v2 import publish
        rid, _ = self._snapshot([self._rec(1, "taobao:1")])
        r1 = publish.publish(self.batch, records=[self._rec(1, "taobao:1")], db_path=self.db)
        self.assertEqual(r1["inserted"], 1)
        r2 = publish.publish(self.batch, records=[self._rec(1, "taobao:1")], db_path=self.db)
        self.assertEqual(r2["inserted"], 0)
        self.assertEqual(r2["reused"], 1)
        conn = sqlite3.connect(self.db)
        try:
            n = conn.execute("SELECT COUNT(*) FROM products WHERE batch_id=?", (self.batch,)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 1, "重复发布不得产生重复行")

    def test_报告编号与旧库编号一致(self):
        from v2 import publish
        recs = [self._rec(1, "taobao:1", score=90.0), self._rec(2, "taobao:2", score=80.0),
                self._rec(3, "taobao:3", score=70.0)]
        self._snapshot(recs)
        r = publish.publish(self.batch, records=recs, db_path=self.db)
        self.assertEqual(r["numbering_mismatch"], [],
                         f"编号基准必须一致：{r['numbering_mismatch']}")
        for row in r["rows"]:
            self.assertEqual(row["report_number"], row["legacy_number"])

    def test_两步审核走同一状态机并留审计(self):
        from v2 import publish, review
        recs = [self._rec(1, "taobao:1"), self._rec(2, "taobao:2")]
        rid, _ = self._snapshot(recs)
        publish.publish(self.batch, records=recs, db_path=self.db)

        r1 = review.review(self.batch, "✅ 1", store=self.store, db_path=self.db, report_id=rid)
        self.assertEqual(r1["action"], "CROSS_PLATFORM_APPROVE")
        conn = sqlite3.connect(self.db)
        try:
            st = dict(conn.execute("SELECT product_key, status FROM products").fetchall())
        finally:
            conn.close()
        self.assertEqual(st["taobao:1"], "CROSS_PLATFORM_APPROVED")
        self.assertEqual(st["taobao:2"], "PENDING", "只通过的编号才变状态")

        r2 = review.review(self.batch, "抖音✅ 1", store=self.store, db_path=self.db, report_id=rid)
        self.assertEqual(r2["action"], "FULLY_APPROVE")
        conn = sqlite3.connect(self.db)
        try:
            st = dict(conn.execute("SELECT product_key, status FROM products").fetchall())
            logs = conn.execute("SELECT COUNT(*) FROM review_logs").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(st["taobao:1"], "FULLY_APPROVED")
        self.assertEqual(logs, 2, "两步审核必须各留一条审计")

    def test_拒绝带理由落到正确商品(self):
        from v2 import publish, review
        recs = [self._rec(1, "taobao:1"), self._rec(2, "taobao:2")]
        rid, _ = self._snapshot(recs)
        publish.publish(self.batch, records=recs, db_path=self.db)
        review.review(self.batch, "❌ 2 理由: 款式太土", store=self.store, db_path=self.db,
                      report_id=rid)
        conn = sqlite3.connect(self.db)
        try:
            rows = dict(conn.execute("SELECT product_key, status FROM products").fetchall())
            comment = conn.execute("SELECT user_comment FROM review_logs").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rows["taobao:2"], "REJECTED")
        self.assertEqual(rows["taobao:1"], "PENDING", "拒绝不得牵连其它商品")
        self.assertIn("款式太土", comment)

    def test_无法解析的编号不部分执行(self):
        from v2 import publish, review
        recs = [self._rec(1, "taobao:1")]
        rid, _ = self._snapshot(recs)
        publish.publish(self.batch, records=recs, db_path=self.db)
        res = review.review(self.batch, "✅ 1,9", store=self.store, db_path=self.db, report_id=rid)
        self.assertEqual(res["action"], "UNRESOLVED_NUMBERS")
        self.assertEqual(res["unresolved"], [9])
        conn = sqlite3.connect(self.db)
        try:
            st = conn.execute("SELECT status FROM products").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(st, "PENDING", "整条指令未执行，不得打到其它商品")

    def test_未发布时明确报NOT_PUBLISHED(self):
        from v2 import review
        recs = [self._rec(1, "taobao:1")]
        rid, _ = self._snapshot(recs)
        res = review.review(self.batch, "✅ 1", store=self.store, db_path=self.db, report_id=rid)
        self.assertEqual(res["action"], "NOT_PUBLISHED")

    def test_编号翻译保语义_修正指令(self):
        from v2.review import translate_command
        mapping = [{"report_number": 1, "product_key": "taobao:1"}]
        out, unresolved = translate_command("修正 1 视觉 16 理由: 已复核", mapping,
                                           {"taobao:1": 3})
        self.assertEqual(unresolved, [])
        self.assertIn("修正 3 视觉 16", out)
        self.assertNotIn("16 理由: 已复核 3", out)

    def test_撤回保持版本化语义(self):
        from v2 import publish, review
        recs = [self._rec(1, "taobao:1")]
        rid, _ = self._snapshot(recs)
        publish.publish(self.batch, records=recs, db_path=self.db)
        review.review(self.batch, "✅ 1", store=self.store, db_path=self.db, report_id=rid)
        res = review.review(self.batch, "撤回 1 理由: 审核错误", store=self.store, db_path=self.db,
                            report_id=rid)
        self.assertEqual(res["action"], "REVOKE")
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute("SELECT status, retracted_at, retraction_reason FROM products").fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "CROSS_PLATFORM_APPROVED", "撤回不得改写历史状态")
        self.assertTrue(row[1], "撤回必须留下时间戳")
        self.assertIn("审核错误", row[2])


if __name__ == "__main__":
    unittest.main()
