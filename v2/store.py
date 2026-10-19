# -*- coding: utf-8 -*-
"""批次目录、任务存储、断点续跑与租约锁（PRD FR-07 §11.1/§10.3、§14.1）。

要点：
- 批次目录隔离：`data/batches/<batch_id>/`，raw 写入后不原地修改（变更为新观察）；
  manifest 记录相对路径、记录数及文件哈希。
- raw_ref / 写入路径必须解析到本批目录内（防路径穿越）。
- 任务级断点续跑：同批成功任务不重跑；异常退出遗留 RUNNING 结合租约判定可重试。
- 批次写入使用锁/租约，避免同批多进程同时写；不同批次可共存。
- 幂等键：任务参数身份、`batch_id+product_key+assessment_version`、
  `batch_id+source_id+product_key+observation_key`。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

from . import SCHEMA_VERSION
from .normalize import now_iso
from .schemas import (BATCH_PLANNED, TASK_PENDING, TASK_RUNNING, TASK_TERMINAL,
                      valid_batch_id)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BATCHES_DIR = os.path.join(BASE_DIR, "data", "batches")

V2_SCHEMA = """
CREATE TABLE IF NOT EXISTS v2_batches (
    batch_id TEXT PRIMARY KEY,
    schema_version TEXT,
    config_hash TEXT,
    category_pool_hash TEXT,
    created_at TEXT,
    status TEXT,
    resume_stage TEXT,
    config_snapshot TEXT,
    category_snapshot TEXT
);
CREATE TABLE IF NOT EXISTS v2_search_tasks (
    task_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    source_id TEXT,
    platform TEXT,
    subcategory_id TEXT,
    query TEXT,
    pagination TEXT,
    round_name TEXT,
    status TEXT,
    attempts INTEGER DEFAULT 0,
    error_code TEXT,
    stop_reason TEXT,
    records INTEGER DEFAULT 0,
    new_items INTEGER DEFAULT 0,
    lease_owner TEXT,
    lease_until REAL,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_v2_tasks_batch ON v2_search_tasks (batch_id, subcategory_id);
CREATE TABLE IF NOT EXISTS v2_products (
    batch_id TEXT NOT NULL,
    product_key TEXT NOT NULL,
    platform TEXT,
    platform_product_id TEXT,
    canonical_url TEXT,
    title TEXT,
    primary_subcategory_id TEXT,
    classification_status TEXT,
    payload TEXT,
    created_at TEXT,
    PRIMARY KEY (batch_id, product_key)
);
CREATE TABLE IF NOT EXISTS v2_observations (
    observation_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    product_key TEXT,
    source_id TEXT,
    observed_at TEXT,
    raw_ref TEXT,
    payload TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_v2_obs_key ON v2_observations (batch_id, source_id, product_key);
CREATE TABLE IF NOT EXISTS v2_evidence (
    evidence_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    product_key TEXT,
    subcategory_id TEXT,
    field TEXT,
    value TEXT,
    kind TEXT,
    source_id TEXT,
    captured_at TEXT,
    reference TEXT
);
CREATE INDEX IF NOT EXISTS idx_v2_evidence_prod ON v2_evidence (batch_id, product_key);
CREATE TABLE IF NOT EXISTS v2_offers (
    offer_key TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    source_id TEXT,
    product_key TEXT,
    sku TEXT,
    spec TEXT,
    price_low TEXT,
    price_high TEXT,
    currency TEXT,
    moq INTEGER,
    match_level TEXT,
    captured_at TEXT,
    subcategory_id TEXT,
    valid_until TEXT,
    payload TEXT
);
CREATE TABLE IF NOT EXISTS v2_assessments (
    batch_id TEXT NOT NULL,
    product_key TEXT NOT NULL,
    assessment_version INTEGER NOT NULL,
    payload TEXT,
    created_at TEXT,
    PRIMARY KEY (batch_id, product_key, assessment_version)
);
CREATE TABLE IF NOT EXISTS v2_report_snapshots (
    report_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    kind TEXT,
    created_at TEXT,
    payload TEXT
);
CREATE TABLE IF NOT EXISTS v2_batch_locks (
    batch_id TEXT PRIMARY KEY,
    owner TEXT,
    acquired_at REAL,
    expires_at REAL
);
CREATE TABLE IF NOT EXISTS v2_schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS v2_request_ledger (
    batch_id TEXT NOT NULL,
    entry_id TEXT PRIMARY KEY,
    source_id TEXT,
    scope TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_v2_ledger_batch ON v2_request_ledger (batch_id, scope);
CREATE TABLE IF NOT EXISTS v2_evidence_revocations (
    revocation_id TEXT PRIMARY KEY,
    evidence_id TEXT NOT NULL,
    batch_id TEXT,
    product_key TEXT,
    field TEXT,
    reason_code TEXT,
    incident_id TEXT,
    revoked_at TEXT,
    revoked_by TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_v2_revoke_batch ON v2_evidence_revocations (batch_id, product_key);
CREATE TABLE IF NOT EXISTS v2_incident_marks (
    mark_id TEXT PRIMARY KEY,
    batch_id TEXT,
    scope TEXT,
    ref_id TEXT,
    incident_id TEXT,
    reason TEXT,
    marked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_v2_marks_batch ON v2_incident_marks (batch_id);
CREATE TABLE IF NOT EXISTS v2_request_ledger_v21 (
    request_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    task_id TEXT,
    source_id TEXT,
    bucket TEXT,
    attempt INTEGER DEFAULT 1,
    units INTEGER DEFAULT 1,
    issued_at TEXT,
    returned_at TEXT,
    upstream_status TEXT,
    cached INTEGER DEFAULT 0,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_v21_ledger_batch
    ON v2_request_ledger_v21 (batch_id, bucket);
"""


def ensure_schema(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(V2_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def db_connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# ---------------- 批次目录 ----------------

def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class BatchDir:
    batch_id: str
    root: str = BATCHES_DIR

    def __post_init__(self):
        if not valid_batch_id(self.batch_id):
            raise ValueError(f"非法 batch_id: {self.batch_id!r}")
        if self.root is None:
            # dataclass 默认值会被显式传 None 覆盖（cli 曾因此 TypeError），兜回默认根
            self.root = BATCHES_DIR
        self.path = os.path.join(self.root, self.batch_id)

    # 路径
    @property
    def manifest_path(self):
        return os.path.join(self.path, "manifest.json")

    @property
    def config_snapshot_path(self):
        return os.path.join(self.path, "config_snapshot.json")

    @property
    def category_snapshot_path(self):
        return os.path.join(self.path, "category_snapshot.json")

    @property
    def plan_path(self):
        return os.path.join(self.path, "plan.json")

    def raw_dir(self, source_id: str) -> str:
        return os.path.join(self.path, "raw", _safe_seg(source_id))

    @property
    def normalized_dir(self):
        return os.path.join(self.path, "normalized")

    @property
    def quarantine_path(self):
        return os.path.join(self.path, "quarantine", "records.jsonl")

    @property
    def checkpoints_dir(self):
        return os.path.join(self.path, "checkpoints")

    @property
    def reports_dir(self):
        return os.path.join(self.path, "reports")

    def create(self) -> None:
        for d in (self.path, self.normalized_dir, self.checkpoints_dir, self.reports_dir,
                  os.path.join(self.path, "quarantine"), os.path.join(self.path, "raw")):
            os.makedirs(d, exist_ok=True)

    def resolve(self, rel: str) -> str:
        """把相对路径解析到本批目录内；越界抛错（防路径穿越，PRD §7.2）。"""
        abs_path = os.path.abspath(os.path.join(self.path, rel))
        base = os.path.abspath(self.path)
        if not (abs_path == base or abs_path.startswith(base + os.sep)):
            raise ValueError(f"raw_ref 越界: {rel}")
        return abs_path

    def write_raw(self, source_id: str, name: str, payload, *, overwrite: bool = False) -> str:
        """写原始数据。默认**不覆盖**（raw 写入后不原地修改，变更为新观察）。"""
        d = self.raw_dir(source_id)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, _safe_seg(name))
        if os.path.exists(path) and not overwrite:
            raise FileExistsError(f"raw 已存在且不允许原地修改: {path}")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        return os.path.relpath(path, self.path).replace(os.sep, "/")

    def write_jsonl(self, rel: str, rows: list, *, append: bool = False) -> int:
        path = self.resolve(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "a" if append else "w"
        with open(path, mode, encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return len(rows)

    def read_jsonl(self, rel: str) -> list:
        path = self.resolve(rel)
        if not os.path.exists(path):
            return []
        out = []
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    def write_manifest(self, extra: dict | None = None) -> dict:
        """记录相对路径、记录数及文件哈希。"""
        files = {}
        for root, _dirs, names in os.walk(self.path):
            for n in names:
                if n == "manifest.json":
                    continue
                p = os.path.join(root, n)
                rel = os.path.relpath(p, self.path).replace(os.sep, "/")
                entry = {"size": os.path.getsize(p), "sha256": _sha256(p)}
                if n.endswith(".jsonl"):
                    entry["records"] = sum(1 for _ in open(p, "r", encoding="utf-8"))
                files[rel] = entry
        manifest = {"batch_id": self.batch_id, "schema_version": SCHEMA_VERSION,
                    "generated_at": now_iso(), "files": files}
        if extra:
            manifest.update(extra)
        with open(self.manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        return manifest

    def read_manifest(self) -> dict:
        if not os.path.exists(self.manifest_path):
            return {}
        with open(self.manifest_path, "r", encoding="utf-8") as f:
            return json.load(f)

    # 预算（可续跑）
    def budget_state(self) -> dict:
        p = os.path.join(self.checkpoints_dir, "budget.json")
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        return {"requests_used": 0, "by_scope": {}, "by_source": {}}

    def save_budget_state(self, state: dict) -> None:
        os.makedirs(self.checkpoints_dir, exist_ok=True)
        p = os.path.join(self.checkpoints_dir, "budget.json")
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)


def _safe_seg(name: str) -> str:
    """目录/文件名单段安全化（拒绝路径分隔与 ..）。"""
    name = (name or "").strip().replace("\\", "/")
    if "/" in name or name in ("..", ".") or name == "":
        raise ValueError(f"非法路径段: {name!r}")
    return name


# ---------------- 批次与任务 store ----------------

class Store:
    """V2 数据库存取。db_path 默认沿用主库（增量表），不改动旧表。"""

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.path.join(BASE_DIR, "data", "selection.db")
        ensure_schema(self.db_path)

    # --- 批次 ---
    def upsert_batch(self, rec: dict) -> None:
        conn = db_connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO v2_batches (batch_id, schema_version, config_hash, "
                    "category_pool_hash, created_at, status, resume_stage, config_snapshot, "
                    "category_snapshot) VALUES (?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(batch_id) DO UPDATE SET status=excluded.status, "
                    "resume_stage=excluded.resume_stage",
                    (rec["batch_id"], rec.get("schema_version", SCHEMA_VERSION),
                     rec.get("config_hash", ""), rec.get("category_pool_hash", ""),
                     rec.get("created_at", now_iso()), rec.get("status", BATCH_PLANNED),
                     rec.get("resume_stage", ""),
                     json.dumps(rec.get("config_snapshot", {}), ensure_ascii=False),
                     json.dumps(rec.get("category_snapshot", {}), ensure_ascii=False)))
        finally:
            conn.close()

    def get_batch(self, batch_id: str) -> dict | None:
        conn = db_connect(self.db_path)
        try:
            row = conn.execute("SELECT * FROM v2_batches WHERE batch_id=?", (batch_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            for k in ("config_snapshot", "category_snapshot"):
                try:
                    d[k] = json.loads(d.get(k) or "{}")
                except json.JSONDecodeError:
                    d[k] = {}
            return d
        finally:
            conn.close()

    def list_batches(self, limit: int = 50) -> list:
        conn = db_connect(self.db_path)
        try:
            rows = conn.execute("SELECT batch_id, status, created_at FROM v2_batches "
                                "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def set_batch_status(self, batch_id: str, status: str, resume_stage: str = "") -> None:
        conn = db_connect(self.db_path)
        try:
            with conn:
                conn.execute("UPDATE v2_batches SET status=?, resume_stage=? WHERE batch_id=?",
                             (status, resume_stage, batch_id))
        finally:
            conn.close()

    # --- 租约锁 ---
    def acquire_lock(self, batch_id: str, owner: str, ttl: float = 900) -> bool:
        conn = db_connect(self.db_path)
        now = time.time()
        try:
            with conn:
                row = conn.execute("SELECT owner, expires_at FROM v2_batch_locks WHERE batch_id=?",
                                   (batch_id,)).fetchone()
                if row and row["expires_at"] and row["expires_at"] > now and row["owner"] != owner:
                    return False
                conn.execute("INSERT INTO v2_batch_locks (batch_id, owner, acquired_at, "
                             "expires_at) VALUES (?,?,?,?) ON CONFLICT(batch_id) DO UPDATE SET "
                             "owner=excluded.owner, acquired_at=excluded.acquired_at, "
                             "expires_at=excluded.expires_at",
                             (batch_id, owner, now, now + ttl))
            return True
        finally:
            conn.close()

    def release_lock(self, batch_id: str, owner: str) -> None:
        conn = db_connect(self.db_path)
        try:
            with conn:
                conn.execute("DELETE FROM v2_batch_locks WHERE batch_id=? AND owner=?",
                             (batch_id, owner))
        finally:
            conn.close()

    # --- 任务 ---
    def add_tasks(self, tasks: list) -> int:
        """写入计划任务，返回**真正新增**的行数。

        ⚠️ 不用 `INSERT OR IGNORE`：它会让主键冲突变成静默丢弃，
        表现为「计划 N 条、落库 0 条」，采集阶段空跑却不报错（本项目实测过的坑）。
        这里改为 `INSERT ... ON CONFLICT DO NOTHING` 显式探测是否真的插入，
        冲突时若**批次号不一致**（说明主键设计串了批次）直接抛错；
        同批次重复（重跑 plan）视为幂等跳过，不计入 added。
        """
        conn = db_connect(self.db_path)
        added = 0
        conflicts = []
        try:
            with conn:
                for t in tasks:
                    cur = conn.execute(
                        "INSERT INTO v2_search_tasks (task_id, batch_id, source_id, "
                        "platform, subcategory_id, query, pagination, round_name, status, attempts,"
                        "error_code, stop_reason, records, new_items, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(task_id) DO NOTHING",
                        (t["task_id"], t["batch_id"], t.get("source_id"), t.get("platform"),
                         t.get("subcategory_id"), t.get("query"),
                         json.dumps(t.get("pagination") or {}, ensure_ascii=False),
                         t.get("round", "BASE"), t.get("status", TASK_PENDING),
                         t.get("attempts", 0), t.get("error_code", ""), t.get("stop_reason", ""),
                         t.get("records", 0), t.get("new_items", 0), now_iso()))
                    if cur.rowcount:
                        added += 1
                    else:
                        conflicts.append(t["task_id"])
        finally:
            conn.close()
        if conflicts:
            owner = self._task_batch_owners(conflicts)
            strays = {tid: b for tid, b in owner.items()
                      if b and b != self._batch_of(tasks, tid)}
            if strays:
                raise RuntimeError(
                    "任务主键跨批次冲突（批次隔离被破坏）："
                    + "; ".join(f"{tid} 已属于批次 {b}" for tid, b in list(strays.items())[:3]))
        return added

    @staticmethod
    def _batch_of(tasks: list, task_id: str):
        for t in tasks:
            if t["task_id"] == task_id:
                return t.get("batch_id")
        return None

    def _task_batch_owners(self, task_ids: list) -> dict:
        if not task_ids:
            return {}
        conn = db_connect(self.db_path)
        try:
            out = {}
            for tid in task_ids:
                row = conn.execute("SELECT batch_id FROM v2_search_tasks WHERE task_id=?",
                                   (tid,)).fetchone()
                out[tid] = row["batch_id"] if row else None
            return out
        finally:
            conn.close()

    def list_tasks(self, batch_id: str, *, round_name: str | None = None,
                   status: str | None = None) -> list:
        conn = db_connect(self.db_path)
        try:
            sql = "SELECT * FROM v2_search_tasks WHERE batch_id=?"
            args = [batch_id]
            if round_name:
                sql += " AND round_name=?"
                args.append(round_name)
            if status:
                sql += " AND status=?"
                args.append(status)
            rows = conn.execute(sql + " ORDER BY subcategory_id, source_id, task_id", args).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["pagination"] = json.loads(d.get("pagination") or "{}")
                except json.JSONDecodeError:
                    d["pagination"] = {}
                out.append(d)
            return out
        finally:
            conn.close()

    def update_task(self, task_id: str, **fields) -> None:
        if not fields:
            return
        if "pagination" in fields and not isinstance(fields["pagination"], str):
            fields["pagination"] = json.dumps(fields["pagination"], ensure_ascii=False)
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        conn = db_connect(self.db_path)
        try:
            with conn:
                conn.execute(f"UPDATE v2_search_tasks SET {cols} WHERE task_id=?",
                             list(fields.values()) + [task_id])
        finally:
            conn.close()

    def claim_task(self, task_id: str, owner: str, ttl: float = 900) -> bool:
        """原子占用任务；异常退出遗留 RUNNING（租约过期）可被抢占重试。"""
        conn = db_connect(self.db_path)
        now = time.time()
        try:
            with conn:
                row = conn.execute("SELECT status, lease_owner, lease_until FROM v2_search_tasks "
                                   "WHERE task_id=?", (task_id,)).fetchone()
                if row is None:
                    return False
                if row["status"] in TASK_TERMINAL:
                    return False
                if row["status"] == TASK_RUNNING and (row["lease_until"] or 0) > now \
                        and row["lease_owner"] != owner:
                    return False
                conn.execute("UPDATE v2_search_tasks SET status=?, lease_owner=?, lease_until=?, "
                             "updated_at=? WHERE task_id=?",
                             (TASK_RUNNING, owner, now + ttl, now_iso(), task_id))
            return True
        finally:
            conn.close()

    def reset_expired_running(self, batch_id: str) -> int:
        """恢复时把租约过期的 RUNNING 任务退回 PENDING（不能永久占用）。"""
        conn = db_connect(self.db_path)
        now = time.time()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE v2_search_tasks SET status=?, lease_owner='', updated_at=? "
                    "WHERE batch_id=? AND status=? AND (lease_until IS NULL OR lease_until < ?)",
                    (TASK_PENDING, now_iso(), batch_id, TASK_RUNNING, now))
            return cur.rowcount
        finally:
            conn.close()

    def task_counts(self, batch_id: str) -> dict:
        conn = db_connect(self.db_path)
        try:
            rows = conn.execute("SELECT status, COUNT(*) c FROM v2_search_tasks WHERE batch_id=? "
                                "GROUP BY status", (batch_id,)).fetchall()
            out = {r["status"]: r["c"] for r in rows}
            out["total"] = sum(out.values())
            out["terminal"] = sum(v for k, v in out.items() if k in TASK_TERMINAL)
            return out
        finally:
            conn.close()

    # --- 商品 / 观察 / 证据 / 报价 / 评估 ---
    def upsert_products(self, batch_id: str, groups: list) -> int:
        conn = db_connect(self.db_path)
        n = 0
        try:
            with conn:
                for g in groups:
                    conn.execute(
                        "INSERT INTO v2_products (batch_id, product_key, platform, "
                        "platform_product_id, canonical_url, title, primary_subcategory_id, "
                        "classification_status, payload, created_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(batch_id, product_key) DO UPDATE SET title=excluded.title, "
                        "primary_subcategory_id=excluded.primary_subcategory_id, "
                        "classification_status=excluded.classification_status, "
                        "payload=excluded.payload",
                        (batch_id, g.product_key, g.platform, g.platform_product_id,
                         g.canonical_url, g.title, g.primary_subcategory_id,
                         g.classification_status,
                         json.dumps({"style_group_id": g.style_group_id,
                                     "sources": sorted({o.source_id for o in g.observations})},
                                    ensure_ascii=False), now_iso()))
                    n += 1
        finally:
            conn.close()
        return n

    def insert_observations(self, batch_id: str, groups: list) -> int:
        conn = db_connect(self.db_path)
        n = 0
        try:
            with conn:
                for g in groups:
                    for o in g.observations:
                        obs_id = f"{batch_id}|{g.product_key}|{o.source_id}|{o.raw_ref or '-'}"
                        cur = conn.execute(
                            "INSERT OR IGNORE INTO v2_observations (observation_id, batch_id, "
                            "product_key, source_id, observed_at, raw_ref, payload, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (obs_id, batch_id, g.product_key, o.source_id, o.observed_at,
                             o.raw_ref, json.dumps(o.extras or {}, ensure_ascii=False), now_iso()))
                        n += cur.rowcount
        finally:
            conn.close()
        return n

    def insert_evidence(self, batch_id: str, evidence: list) -> int:
        conn = db_connect(self.db_path)
        n = 0
        try:
            with conn:
                for e in evidence:
                    d = e.to_dict() if hasattr(e, "to_dict") else e
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO v2_evidence (evidence_id, batch_id, product_key, "
                        "subcategory_id, field, value, kind, source_id, captured_at, reference) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (d["evidence_id"], batch_id, d.get("product_key"),
                         d.get("subcategory_id"), d.get("field"),
                         json.dumps(d.get("value"), ensure_ascii=False, default=str),
                         d.get("kind"), d.get("source_id"), d.get("captured_at"),
                         d.get("reference", "")))
                    n += cur.rowcount
        finally:
            conn.close()
        return n

    def list_evidence(self, batch_id: str, product_key: str | None = None) -> list:
        conn = db_connect(self.db_path)
        try:
            if product_key:
                rows = conn.execute("SELECT * FROM v2_evidence WHERE batch_id=? AND product_key=?",
                                    (batch_id, product_key)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM v2_evidence WHERE batch_id=?", (batch_id,)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["value"] = json.loads(d.get("value"))
                except (json.JSONDecodeError, TypeError):
                    pass
                out.append(d)
            return out
        finally:
            conn.close()

    # ---------------- 证据撤销 / 事故标记（INC-20261018-LINKACTIVITY） ----------------

    def insert_revocations(self, batch_id: str | None, rows: list) -> int:
        """写入证据撤销记录（版本化纠错：只增不改，保留原证据供追溯）。"""
        conn = db_connect(self.db_path)
        n = 0
        try:
            with conn:
                for r in rows:
                    conn.execute(
                        "INSERT OR IGNORE INTO v2_evidence_revocations (revocation_id, evidence_id, "
                        "batch_id, product_key, field, reason_code, incident_id, revoked_at, "
                        "revoked_by, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (r["revocation_id"], r["evidence_id"], r.get("batch_id") or batch_id,
                         r.get("product_key"), r.get("field"), r.get("reason_code"),
                         r.get("incident_id"), r.get("revoked_at"), r.get("revoked_by"),
                         r.get("note")))
                    n += conn.execute(
                        "SELECT changes()").fetchone()[0]
        finally:
            conn.close()
        return n

    def list_revocations(self, batch_id: str | None = None) -> list:
        conn = db_connect(self.db_path)
        try:
            if batch_id:
                rows = conn.execute("SELECT * FROM v2_evidence_revocations WHERE batch_id=?",
                                    (batch_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM v2_evidence_revocations").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def add_incident_mark(self, batch_id: str | None, scope: str, ref_id: str,
                          incident_id: str, reason: str) -> str:
        """给受事故影响的对象（报告快照等）打失效标记；幂等。"""
        import hashlib
        mark_id = "MK-" + hashlib.sha1(
            f"{incident_id}|{scope}|{ref_id}".encode("utf-8")).hexdigest()[:20]
        conn = db_connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO v2_incident_marks (mark_id, batch_id, scope, ref_id, "
                    "incident_id, reason, marked_at) VALUES (?,?,?,?,?,?,?)",
                    (mark_id, batch_id, scope, ref_id, incident_id, reason, now_iso()))
        finally:
            conn.close()
        return mark_id

    def list_incident_marks(self, batch_id: str | None = None,
                            incident_id: str | None = None) -> list:
        conn = db_connect(self.db_path)
        try:
            q = "SELECT * FROM v2_incident_marks WHERE 1=1"
            args: list = []
            if batch_id:
                q += " AND batch_id=?"
                args.append(batch_id)
            if incident_id:
                q += " AND incident_id=?"
                args.append(incident_id)
            rows = conn.execute(q, args).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def upsert_offers(self, batch_id: str, offers: list) -> int:
        conn = db_connect(self.db_path)
        n = 0
        try:
            with conn:
                for o in offers:
                    d = o.to_dict() if hasattr(o, "to_dict") else o
                    conn.execute(
                        "INSERT OR REPLACE INTO v2_offers (offer_key, batch_id, source_id, "
                        "product_key, sku, spec, price_low, price_high, currency, moq, match_level, "
                        "captured_at, subcategory_id, valid_until, payload) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (d["offer_key"], batch_id, d.get("source_id"), d.get("product_key"),
                         d.get("sku"), d.get("spec"), d.get("price_low"), d.get("price_high"),
                         d.get("currency"), d.get("moq"), d.get("match_level"),
                         d.get("captured_at"), d.get("subcategory_id"), d.get("valid_until"),
                         json.dumps(d, ensure_ascii=False, default=str)))
                    n += 1
        finally:
            conn.close()
        return n

    def list_offers(self, batch_id: str, product_key: str | None = None) -> list:
        conn = db_connect(self.db_path)
        try:
            if product_key:
                rows = conn.execute("SELECT * FROM v2_offers WHERE batch_id=? AND product_key=?",
                                    (batch_id, product_key)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM v2_offers WHERE batch_id=?", (batch_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def save_assessment(self, batch_id: str, product_key: str, version: int, payload: dict) -> None:
        conn = db_connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO v2_assessments (batch_id, product_key, "
                    "assessment_version, payload, created_at) VALUES (?,?,?,?,?)",
                    (batch_id, product_key, version,
                     json.dumps(payload, ensure_ascii=False, default=str), now_iso()))
        finally:
            conn.close()

    def list_assessments(self, batch_id: str) -> list:
        conn = db_connect(self.db_path)
        try:
            rows = conn.execute("SELECT * FROM v2_assessments WHERE batch_id=? "
                                "ORDER BY product_key, assessment_version DESC", (batch_id,)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["payload"] = json.loads(d.get("payload") or "{}")
                except json.JSONDecodeError:
                    d["payload"] = {}
                out.append(d)
            return out
        finally:
            conn.close()

    def save_report_snapshot(self, report_id: str, batch_id: str, kind: str, payload: dict) -> None:
        conn = db_connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO v2_report_snapshots (report_id, batch_id, kind, "
                    "created_at, payload) VALUES (?,?,?,?,?)",
                    (report_id, batch_id, kind, now_iso(),
                     json.dumps(payload, ensure_ascii=False, default=str)))
        finally:
            conn.close()

    def get_report_snapshot(self, report_id: str) -> dict | None:
        conn = db_connect(self.db_path)
        try:
            row = conn.execute("SELECT * FROM v2_report_snapshots WHERE report_id=?",
                               (report_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["payload"] = json.loads(d.get("payload") or "{}")
            except json.JSONDecodeError:
                d["payload"] = {}
            return d
        finally:
            conn.close()

    def latest_report_snapshot(self, batch_id: str) -> dict | None:
        conn = db_connect(self.db_path)
        try:
            row = conn.execute("SELECT * FROM v2_report_snapshots WHERE batch_id=? "
                               "ORDER BY created_at DESC LIMIT 1", (batch_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["payload"] = json.loads(d.get("payload") or "{}")
            except json.JSONDecodeError:
                d["payload"] = {}
            return d
        finally:
            conn.close()

    # --- 请求预算账本 ---
    # ---------------- V2.1 预算账本（按桶） ----------------
    def reserve_request(self, batch_id: str, task_id: str, source_id: str, *,
                       bucket: str = "BASE_GAP", attempt: int = 1,
                       cfg: dict | None = None) -> dict:
        """原子预留一次请求额度（PRD V2.1 §7.1 / AC10）。"""
        from .budget import BudgetLedger
        return BudgetLedger(self.db_path, batch_id, cfg).reserve(
            task_id=task_id, source_id=source_id, bucket=bucket, attempt=attempt)

    def budget_state_v21(self, batch_id: str, cfg: dict | None = None) -> dict:
        from .budget import BudgetLedger
        return BudgetLedger(self.db_path, batch_id, cfg).state()

    def log_request(self, batch_id: str, source_id: str, scope: str) -> None:
        conn = db_connect(self.db_path)
        try:
            with conn:
                conn.execute("INSERT INTO v2_request_ledger (batch_id, entry_id, source_id, "
                             "scope, created_at) VALUES (?,?,?,?,?)",
                             (batch_id, uuid.uuid4().hex, source_id, scope, now_iso()))
        finally:
            conn.close()

    def request_count(self, batch_id: str, scope: str | None = None) -> int:
        conn = db_connect(self.db_path)
        try:
            if scope:
                row = conn.execute("SELECT COUNT(*) c FROM v2_request_ledger WHERE batch_id=? "
                                   "AND scope=?", (batch_id, scope)).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) c FROM v2_request_ledger WHERE batch_id=?",
                                   (batch_id,)).fetchone()
            return row["c"] if row else 0
        finally:
            conn.close()


@contextmanager
def batch_lock(store: Store, batch_id: str, owner: str | None = None, ttl: float = 900):
    """同批写入互斥；拿不到锁抛 RuntimeError（调用方转为退出码 1/2）。"""
    owner = owner or f"pid-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    if not store.acquire_lock(batch_id, owner, ttl):
        raise RuntimeError(f"批次 {batch_id} 已被其他进程占用（租约锁）")
    try:
        yield owner
    finally:
        store.release_lock(batch_id, owner)
