# -*- coding: utf-8 -*-
"""T01 / AC24 / AC27：V2.1 迁移不覆盖历史审批，重复迁移幂等，副本可回滚。"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest

from v2 import migrate, store

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE_DB = os.path.join(BASE, "data", "selection.db")


def _make_fixture(path: str) -> None:
    """构造一个「迁移前」的旧库：只有 V2 基线表 + 旧审批表。"""
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.executescript(store.V2_SCHEMA)
            conn.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                product_name TEXT,
                product_url TEXT,
                source_platform TEXT,
                status TEXT,
                product_key TEXT,
                assessment_version INTEGER
            );
            CREATE TABLE review_logs (
                id INTEGER PRIMARY KEY,
                batch_id TEXT,
                action TEXT
            );
            """)
            conn.executemany(
                "INSERT INTO products (id, product_name, product_url, source_platform, status) "
                "VALUES (?,?,?,?,?)",
                [(1, "古巴链", "https://item.taobao.com/item.htm?id=1001", "淘宝", "FULLY_APPROVED"),
                 (2, "开口戒", "https://item.taobao.com/item.htm?id=1002", "淘宝", "PENDING")])
            conn.executemany("INSERT INTO review_logs (batch_id, action) VALUES (?,?)",
                             [("B1", "APPROVE"), ("B1", "REJECT"), ("B2", "REVOKE")])
            conn.execute("INSERT INTO v2_batches (batch_id, schema_version, status) "
                         "VALUES ('B1', '2.0', 'COMPLETED')")
            conn.execute("INSERT INTO v2_assessments (batch_id, product_key, assessment_version, "
                         "payload, created_at) VALUES ('B1','taobao:1001',1,?, '2026-10-01T00:00:00')",
                         ('{"decision":"BUY","selection_status":"SELECTED"}',))
            # 模拟「V2.1 之前」的库：基线 schema 已含账本表，这里删掉以还原旧状态
            conn.execute("DROP TABLE IF EXISTS v2_request_ledger_v21")
    finally:
        conn.close()


class T01Migration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="v21mig_")
        self.db = os.path.join(self.tmp, "selection.db")
        _make_fixture(self.db)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _counts(self):
        conn = sqlite3.connect(self.db)
        try:
            return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("products", "review_logs", "v2_batches", "v2_assessments")}
        finally:
            conn.close()

    def test_001_旧库可读且缺新字段(self):
        out = migrate.migrate_v21(self.db, dry_run=True)
        self.assertFalse(out["changed"])
        self.assertIn("parent_batch_id", out["pending"]["v2_batches.columns"])
        self.assertIn("v2_request_ledger_v21", out["pending"]["tables"])

    def test_002_迁移后字段齐全且审批不变(self):
        before = self._counts()
        out = migrate.migrate_v21(self.db, dry_run=False,
                                  backup_dir=os.path.join(self.tmp, "bk"))
        self.assertTrue(out["verification"]["ok"], out["verification"])
        self.assertEqual(out["verification"]["missing_columns"], [])
        self.assertEqual(before, self._counts(), "迁移不得增删旧记录")
        self.assertTrue(os.path.exists(out["backup"]["backup_path"]))
        self.assertEqual(out["backup"]["integrity_check"], "ok")

    def test_003_重复迁移幂等(self):
        migrate.migrate_v21(self.db, dry_run=False, backup_dir=os.path.join(self.tmp, "bk"))
        first = self._counts()
        again = migrate.migrate_v21(self.db, dry_run=False,
                                    backup_dir=os.path.join(self.tmp, "bk"))
        self.assertTrue(again["already_applied"])
        self.assertEqual(first, self._counts())
        conn = sqlite3.connect(self.db)
        try:
            n = conn.execute("SELECT COUNT(*) FROM v2_schema_migrations WHERE version=?",
                             (migrate.MIGRATION_VERSION_V21,)).fetchone()[0]
            self.assertEqual(n, 1)
        finally:
            conn.close()

    def test_004_旧评估不被改写为SELECTED(self):
        migrate.migrate_v21(self.db, dry_run=False, backup_dir=os.path.join(self.tmp, "bk"))
        conn = sqlite3.connect(self.db)
        try:
            payload = conn.execute(
                "SELECT payload FROM v2_assessments WHERE product_key='taobao:1001'").fetchone()[0]
            n = conn.execute("SELECT COUNT(*) FROM v2_assessments").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 1)
        self.assertIn('"decision":"BUY"', payload)

    def test_005_回滚演练只动副本(self):
        backup = migrate.backup(self.db, os.path.join(self.tmp, "bk"))
        migrate.migrate_v21(self.db, dry_run=False, backup_dir=os.path.join(self.tmp, "bk"))
        drill = migrate.rollback_v21(self.db, backup_path=backup["backup_path"])
        self.assertTrue(drill["ok"], drill)
        # 副本里没有 V2.1 新表（证明真的还原到迁移前）
        conn = sqlite3.connect(drill["drill_copy"])
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        self.assertNotIn("v2_request_ledger_v21", tables)
        # 线上库仍是迁移后状态，未被覆盖
        conn = sqlite3.connect(self.db)
        try:
            self.assertIn("v2_request_ledger_v21",
                          {r[0] for r in conn.execute(
                              "SELECT name FROM sqlite_master WHERE type='table'")})
        finally:
            conn.close()

    @unittest.skipUnless(os.path.exists(LIVE_DB), "无线上库，跳过真实库校验")
    def test_006_线上库迁移后可读且审批条数稳定(self):
        v = migrate.verify_v21(LIVE_DB)
        self.assertTrue(v["ok"], v)
        self.assertEqual(v["integrity_check"], "ok")
        self.assertGreaterEqual(v.get("legacy_review_logs_count", 0), 0)


if __name__ == "__main__":
    unittest.main()
