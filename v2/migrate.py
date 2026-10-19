# -*- coding: utf-8 -*-
"""数据库增量迁移与回滚（PRD §14）。

原则：
- 只**新增**表/字段，原 products/review_logs 主键与审核关系保持不变。
- 增量且可重复执行（第二次运行不得重复数据或破坏状态）。
- `--dry-run` 报告新增表/字段、潜在冲突、无法解析身份数、需保留的 legacy 数，不改库。
- 回滚优先通过 `pipeline=legacy` 关闭 V2，保留新表与数据；不做反向 DROP。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime

from . import SCHEMA_VERSION
from .identity import product_key
from .store import V2_SCHEMA, ensure_schema

MIGRATION_VERSION = "v2.0.0"

# 在原 products 表新增的可空字段（不改变旧字段语义）
PRODUCT_COLUMNS = [
    ("product_key", "TEXT"),
    ("assessment_version", "INTEGER"),
    ("legacy", "INTEGER DEFAULT 0"),
    ("legacy_note", "TEXT"),
]


def backup(db_path: str, backup_dir: str | None = None) -> dict:
    """SQLite 一致性备份（考虑 WAL），禁用简单文件拷贝。"""
    if not os.path.exists(db_path):
        return {"skipped": True, "reason": "数据库不存在"}
    backup_dir = backup_dir or os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")
    os.makedirs(backup_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    dst = os.path.join(backup_dir, f"selection_premigrate_{ts}.db")
    src = sqlite3.connect(db_path)
    try:
        journal = src.execute("PRAGMA journal_mode").fetchone()[0]
        d = sqlite3.connect(dst)
        try:
            with d:
                src.backup(d)
        finally:
            d.close()
    finally:
        src.close()
    h = hashlib.sha256()
    with open(dst, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    conn = sqlite3.connect(dst)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    return {"backup_path": dst, "sha256": h.hexdigest(), "journal_mode": journal,
            "integrity_check": integrity, "size": os.path.getsize(dst)}


def _table_exists(conn, name: str) -> bool:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone()
    return row is not None


def _columns(conn, table: str) -> list:
    if not _table_exists(conn, table):
        return []
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _count(conn, table: str) -> int:
    if not _table_exists(conn, table):
        return 0
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _v2_tables() -> list:
    import re
    return sorted(set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", V2_SCHEMA)))


def _legacy_scan(conn) -> dict:
    """扫描原 products：无法解析平台身份的商品数（不按名称强行合并）。"""
    if not _table_exists(conn, "products"):
        return {"total": 0, "resolvable": 0, "unresolvable": 0, "samples": []}
    cols = _columns(conn, "products")
    total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    rows = conn.execute("SELECT id, product_name, product_url, source_platform FROM products").fetchall()
    resolvable, unresolvable, samples = 0, 0, []
    for pid, name, url, plat in rows:
        key, method = product_key(plat, None, url)
        if key:
            resolvable += 1
        else:
            unresolvable += 1
            if len(samples) < 5:
                samples.append({"id": str(pid)[:12], "product_name": (name or "")[:30]})
    return {"total": total, "resolvable": resolvable, "unresolvable": unresolvable,
            "samples": samples, "columns": cols}


def dry_run(db_path: str) -> dict:
    """迁移预演：不改库。"""
    if not os.path.exists(db_path):
        return {"error": f"数据库不存在: {db_path}"}
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        v2_tables = _v2_tables()
        existing = {t for t in v2_tables if _table_exists(conn, t)}
        new_tables = [t for t in v2_tables if t not in existing]
        prod_cols = _columns(conn, "products")
        new_cols = [(c, t) for c, t in PRODUCT_COLUMNS if c not in prod_cols]
        legacy = _legacy_scan(conn)
        counts = {t: _count(conn, t) for t in ("products", "review_logs", "categories", "trends")}
        conflict = []
        if _table_exists(conn, "products") and "product_key" in prod_cols:
            dup = conn.execute(
                "SELECT product_key, COUNT(*) c FROM products WHERE product_key IS NOT NULL "
                "GROUP BY product_key HAVING c > 1").fetchall()
            if dup:
                conflict.append(f"已有非空 product_key 存在重复 {len(dup)} 组（需人工确认）")
        return {
            "db_path": db_path, "migration_version": MIGRATION_VERSION,
            "schema_version": SCHEMA_VERSION,
            "new_tables": new_tables, "existing_tables": sorted(existing),
            "new_product_columns": [c for c, _t in new_cols],
            "conflicts": conflict,
            "legacy": {"total": legacy["total"], "resolvable": legacy["resolvable"],
                       "unresolvable": legacy["unresolvable"], "samples": legacy["samples"]},
            "record_counts": counts,
            "note": ("只新增表/字段；原 products/review_logs 主键与审核关系不变。"
                     "无法解析平台身份的旧商品保留 legacy 标记，不按名称强行合并。"),
        }
    finally:
        conn.close()


def apply(db_path: str, *, backup_dir: str | None = None, do_backup: bool = True) -> dict:
    """执行增量迁移（幂等）。"""
    if not os.path.exists(db_path):
        return {"error": f"数据库不存在: {db_path}"}
    result = {"db_path": db_path, "migration_version": MIGRATION_VERSION}
    if do_backup:
        result["backup"] = backup(db_path, backup_dir)
    before = dry_run(db_path)
    result["before"] = {k: before.get(k) for k in
                        ("new_tables", "new_product_columns", "legacy", "record_counts")}

    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.executescript(V2_SCHEMA)          # 幂等：IF NOT EXISTS
            if _table_exists(conn, "products"):
                cols = _columns(conn, "products")
                for col, typ in PRODUCT_COLUMNS:
                    if col not in cols:
                        conn.execute(f"ALTER TABLE products ADD COLUMN {col} {typ}")
            if not _table_exists(conn, "v2_schema_migrations"):
                raise RuntimeError("V2 迁移表创建失败")
            conn.execute("INSERT OR IGNORE INTO v2_schema_migrations (version, applied_at, note) "
                         "VALUES (?,?,?)",
                         (MIGRATION_VERSION, datetime.now().astimezone().isoformat(timespec="seconds"),
                          "增量迁移：新增 V2 表与 products 可空关联字段"))
    finally:
        conn.close()

    # 回填 product_key（可解析的）+ legacy 标记（不可解析的）
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    filled = legacy_marked = 0
    try:
        rows = conn.execute("SELECT id, product_name, product_url, source_platform, product_key "
                            "FROM products").fetchall()
        with conn:
            for r in rows:
                if r["product_key"]:
                    continue
                key, method = product_key(r["source_platform"], None, r["product_url"])
                if key:
                    cur = conn.execute("UPDATE products SET product_key=?, assessment_version=? "
                                       "WHERE id=? AND (product_key IS NULL OR product_key='')",
                                       (key, 1, r["id"]))
                    filled += cur.rowcount
                else:
                    cur = conn.execute("UPDATE products SET legacy=1, legacy_note=? WHERE id=? "
                                       "AND (legacy IS NULL OR legacy=0)",
                                       ("无法解析平台身份（无 ID 且无稳定 URL），保留旧 ID，不按名称合并",
                                        r["id"]))
                    legacy_marked += cur.rowcount
    finally:
        conn.close()

    after = dry_run(db_path)
    result.update({"product_key_filled": filled, "legacy_marked": legacy_marked,
                   "after": {k: after.get(k) for k in ("new_tables", "record_counts")}})
    # 二次运行幂等性自检
    again = apply_idempotent_check(db_path)
    result["idempotent_check"] = again
    result["ok"] = (not after.get("new_tables")) and again.get("stable", False)
    return result


def apply_idempotent_check(db_path: str) -> dict:
    """再次执行迁移（不备份）——应零变更。"""
    before = dry_run(db_path)
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.executescript(V2_SCHEMA)
            conn.execute("INSERT OR IGNORE INTO v2_schema_migrations (version, applied_at, note) "
                         "VALUES (?,?,?)",
                         (MIGRATION_VERSION, datetime.now().astimezone().isoformat(timespec="seconds"),
                          "repeat"))
    finally:
        conn.close()
    after = dry_run(db_path)
    return {"stable": (not after.get("new_tables") and not after.get("new_product_columns")
                       and before.get("record_counts") == after.get("record_counts")),
            "migration_rows": _migration_rows(db_path)}


def _migration_rows(db_path: str) -> int:
    conn = sqlite3.connect(db_path)
    try:
        if not _table_exists(conn, "v2_schema_migrations"):
            return 0
        return conn.execute("SELECT COUNT(*) FROM v2_schema_migrations").fetchone()[0]
    finally:
        conn.close()


def verify(db_path: str) -> dict:
    """迁移后完整性、记录数、审核关联检查。"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        out = {"integrity_check": integrity,
               "tables": {t: _count(conn, t) for t in _v2_tables()},
               "legacy_records": 0, "orphan_review_logs": 0}
        if _table_exists(conn, "products"):
            if "legacy" in _columns(conn, "products"):
                out["legacy_records"] = conn.execute(
                    "SELECT COUNT(*) FROM products WHERE legacy=1").fetchone()[0]
            out["products_with_key"] = conn.execute(
                "SELECT COUNT(*) FROM products WHERE product_key IS NOT NULL AND product_key<>''"
            ).fetchone()[0]
        if _table_exists(conn, "review_logs") and _table_exists(conn, "products"):
            out["orphan_review_logs"] = conn.execute(
                "SELECT COUNT(*) FROM review_logs rl WHERE rl.product_id IS NOT NULL AND "
                "NOT EXISTS (SELECT 1 FROM products p WHERE p.id = rl.product_id)").fetchone()[0]
        return out
    finally:
        conn.close()


def rollback_instructions() -> dict:
    """回滚步骤（优先 pipeline=legacy，不做反向 DROP）。"""
    return {
        "preferred": "以 pipeline=legacy 关闭 V2：新表与数据保留，旧流程继续可用",
        "steps": [
            "1) 停止写入（停止 collect/run 定时任务）",
            "2) 记录当前覆盖与审核状态快照（python main.py batch-status --batch-id <id>）",
            "3) 若必须恢复库：保存升级后完整库副本后，再用 data/backups/ 的备份恢复",
            "4) 说明恢复点之后的数据差异（新审核记录不得直接丢弃）",
        ],
        "forbidden": "不得用反向 DROP 破坏已产生的批次数据",
    }
