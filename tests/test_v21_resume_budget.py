# -*- coding: utf-8 -*-
"""T05：预算桶、重试入账、断点续跑、账实一致（AC09/10/12）。"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from v2 import config_v2, store
from v2.budget import (BUCKET_BASE_GAP, BUCKET_ENRICH, BUCKET_EXPLORE, BudgetLedger,
                       append_budget_revision)


class T05Budget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="v21bud_")
        self.db = os.path.join(self.tmp, "t.db")
        store.ensure_schema(self.db)
        self.cfg = config_v2.v2_config()
        self.led = BudgetLedger(self.db, "B1", self.cfg)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- AC10：300 = 220 + 50 + 30，基础补漏最多 220 ----
    def test_AC10_三桶合计等于总量(self):
        caps = config_v2.budget_buckets(self.cfg)
        self.assertEqual(caps[BUCKET_BASE_GAP], 220)
        self.assertEqual(caps[BUCKET_ENRICH], 50)
        self.assertEqual(caps[BUCKET_EXPLORE], 30)
        self.assertEqual(caps["_total"], 300)
        self.assertEqual(sum(v for k, v in caps.items() if k != "_total"), 300)

    def test_AC10b_单桶耗尽不影响其他桶也不超总量(self):
        for i in range(220):
            r = self.led.reserve(task_id=f"t{i}", source_id="shopme", bucket=BUCKET_BASE_GAP)
            self.assertTrue(r["allowed"], f"第 {i + 1} 次应允许")
        over = self.led.reserve(task_id="x", source_id="shopme", bucket=BUCKET_BASE_GAP)
        self.assertFalse(over["allowed"])
        self.assertEqual(over["reason"], "BUCKET_EXHAUSTED")
        ok = self.led.reserve(task_id="y", source_id="shopme", bucket=BUCKET_ENRICH)
        self.assertTrue(ok["allowed"], "补证据桶应仍有额度")
        st = self.led.state()
        self.assertEqual(st["used"], 221)
        self.assertEqual(st["buckets"][BUCKET_ENRICH]["used"], 1)
        self.assertLessEqual(st["used"], st["total"])

    def test_重试继承原桶且入账(self):
        self.led.reserve(task_id="t1", source_id="shopme", bucket=BUCKET_ENRICH)
        for attempt in (2, 3):
            r = self.led.reserve(task_id="t1", source_id="shopme",
                                 bucket=BUCKET_ENRICH, attempt=attempt)
            self.assertTrue(r["allowed"])
        self.assertEqual(self.led.used()[BUCKET_ENRICH], 3, "每次真正发请求都要入账")
        self.assertEqual(self.led.remaining(BUCKET_ENRICH), 47)

    # ---- AC09：发出后崩溃，已发请求仍计预算；恢复不丢 ----
    def test_AC09_发出未返回仍计预算(self):
        r = self.led.reserve(task_id="t9", source_id="shopme", bucket=BUCKET_BASE_GAP)
        # 模拟进程在收到响应前退出：不调用 mark_returned
        st = self.led.state()
        self.assertEqual(st["used"], 1)
        self.assertEqual(st["pending_unreturned"], 1)
        # 重启后账本不重置
        led2 = BudgetLedger(self.db, "B1", self.cfg)
        self.assertEqual(led2.used()[BUCKET_BASE_GAP], 1)
        led2.mark_returned(r["request_id"], "OK")
        self.assertEqual(led2.state()["pending_unreturned"], 0)
        self.assertEqual(led2.used()[BUCKET_BASE_GAP], 1, "标记返回不退款")

    # ---- AC12：缓存命中不发请求、预算不清零 ----
    def test_AC12_缓存命中零消耗且续跑不清零(self):
        self.led.reserve(task_id="t1", source_id="shopme", bucket=BUCKET_BASE_GAP)
        rid = self.led.record_cache_hit(task_id="t2", source_id="shopme")
        self.assertTrue(rid)
        self.assertEqual(self.led.used()[BUCKET_BASE_GAP], 1, "缓存命中不消耗额度")
        led2 = BudgetLedger(self.db, "B1", self.cfg)
        self.assertEqual(led2.used()[BUCKET_BASE_GAP], 1, "续跑不重置账本")

    def test_账实一致(self):
        self.led.reserve(task_id="a", source_id="shopme", bucket=BUCKET_BASE_GAP)
        self.led.reserve(task_id="b", source_id="1688", bucket=BUCKET_EXPLORE)
        rec = self.led.reconcile()
        self.assertTrue(rec["ok"], rec)
        self.assertEqual(rec["used_sum"], 2)

    def test_预算追加必须留事件(self):
        path = os.path.join(self.tmp, "budget_revision.json")
        rev = append_budget_revision(path, "B1", extra_units=50,
                                     reason="店主批准追加", approved_by="店主")
        self.assertEqual(rev["extra_units"], 50)
        self.assertTrue(os.path.exists(path))
        # 没有追加事件时账本仍是 300，不会自己变大
        self.assertEqual(self.led.total, 300)

    def test_来源未知额度记为null(self):
        st = self.led.state()
        self.assertIsNone(st["source_quotas"])
        self.assertIn("不猜每日上限", st["source_quotas_note"])


class BackfillLegacyLedger(unittest.TestCase):
    """AC10 落地：旧账本必须能回填到 V2.1 分桶账本，且重复执行不重复计数。"""

    def test_旧账本回填幂等(self):
        import os
        import sqlite3
        import tempfile
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from scripts import backfill_budget_v21 as bf
        from v2.store import Store

        tmp = tempfile.mkdtemp(prefix="v21bf_")
        db = os.path.join(tmp, "t.db")
        Store(db)                                    # 建表
        conn = sqlite3.connect(db)
        try:
            with conn:
                for i in range(7):
                    conn.execute(
                        "INSERT INTO v2_request_ledger (batch_id, entry_id, source_id, "
                        "scope, created_at) VALUES (?,?,?,?,?)",
                        ("B1", f"e{i}", "shopme", "collect", "2026-10-11T10:00:00+08:00"))
        finally:
            conn.close()

        first = bf.apply(db)
        self.assertEqual(first["written"], 7)
        from v2.store import Store as S
        self.assertEqual(S(db).budget_state_v21("B1")["used"], 7)
        # 再跑一次不得翻倍（续跑不清零、也不重复记账）
        second = bf.apply(db)
        self.assertEqual(second["written"], 0)
        self.assertEqual(S(db).budget_state_v21("B1")["used"], 7)


if __name__ == "__main__":
    unittest.main()
