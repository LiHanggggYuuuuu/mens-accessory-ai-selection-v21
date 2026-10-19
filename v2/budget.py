# -*- coding: utf-8 -*-
"""请求账本与预算桶（PRD V2.1 §7，T05）。

要点：
- 一本总账 300，分三桶：BASE_GAP(220) / ENRICH(50) / EXPLORE(30)，**不是额外额度**。
- 重试继承原任务桶，每次真正发请求都入账（AC10）。
- 续跑不重置账本；账本耗尽后要新增额度，必须留下「预算追加事件」（budget_revision）。
- 并发安全：`BEGIN IMMEDIATE` 内计数 + 插入，避免两个进程同时扣到超额。
- 缓存命中不消耗上游请求，但**也不伪造**入账；只记 `cached=1` 便于对账。
- 来源额度未知就写 null，绝不猜每日上限（PRD §7.2）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime

from . import config_v2

BUCKET_BASE_GAP = config_v2.BUCKET_BASE_GAP
BUCKET_ENRICH = config_v2.BUCKET_ENRICH
BUCKET_EXPLORE = config_v2.BUCKET_EXPLORE
BUCKETS = config_v2.BUCKETS

REASON_BUCKET_EXHAUSTED = "BUCKET_EXHAUSTED"
REASON_TOTAL_EXHAUSTED = "TOTAL_EXHAUSTED"
REASON_SOURCE_EXHAUSTED = "SOURCE_QUOTA_EXHAUSTED"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class BudgetLedger:
    """按桶记账的请求账本（表 v2_request_ledger_v21）。"""

    def __init__(self, db_path: str, batch_id: str, cfg: dict | None = None):
        self.db_path = db_path
        self.batch_id = batch_id
        self.cfg = cfg or config_v2.v2_config()
        self.caps = config_v2.budget_buckets(self.cfg)
        self.total = int(self.caps["_total"])
        # 来源级配额：未配置 = 未知，不做限制也不假装有上限
        self.source_caps = (self.cfg.get("source_request_quotas") or {})
        # 账本表可能尚未建立（新库/独立脚本直接调用）——这里兜底建表，
        # 否则 reserve 会在「no such table」上炸掉，掩盖真正的预算耗尽语义。
        try:
            from .store import ensure_schema
            ensure_schema(self.db_path)
        except Exception:  # noqa: BLE001 — 建表失败留给后续调用暴露真实错误
            pass

    # ---------- 查询 ----------
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def used(self) -> dict:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT bucket, COALESCE(SUM(units),0) AS n FROM v2_request_ledger_v21 "
                "WHERE batch_id=? GROUP BY bucket", (self.batch_id,)).fetchall()
            out = {b: 0 for b in BUCKETS}
            for r in rows:
                out[r["bucket"] or BUCKET_BASE_GAP] = int(r["n"] or 0)
            return out
        finally:
            conn.close()

    def used_total(self) -> int:
        return sum(self.used().values())

    def remaining(self, bucket: str | None = None) -> int:
        used = self.used()
        if bucket:
            return max(0, int(self.caps.get(bucket, 0)) - used.get(bucket, 0))
        return max(0, self.total - sum(used.values()))

    def source_used(self, source_id: str) -> int:
        conn = self._conn()
        try:
            return int(conn.execute(
                "SELECT COALESCE(SUM(units),0) FROM v2_request_ledger_v21 "
                "WHERE batch_id=? AND source_id=?", (self.batch_id, source_id)).fetchone()[0] or 0)
        finally:
            conn.close()

    # ---------- 记账 ----------
    def reserve(self, *, task_id: str, source_id: str, bucket: str = BUCKET_BASE_GAP,
                attempt: int = 1, units: int = 1, note: str = "") -> dict:
        """原子预留一次请求额度。返回 allowed/request_id/reason/remaining。"""
        bucket = bucket if bucket in BUCKETS else BUCKET_BASE_GAP
        rid = f"REQ-{self.batch_id}-{uuid.uuid4().hex[:10]}"
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT bucket, COALESCE(SUM(units),0) AS n FROM v2_request_ledger_v21 "
                "WHERE batch_id=? GROUP BY bucket", (self.batch_id,)).fetchall()
            used = {b: 0 for b in BUCKETS}
            for r in rows:
                used[r["bucket"] or BUCKET_BASE_GAP] = int(r["n"] or 0)
            total_used = sum(used.values())
            src_cap = self.source_caps.get(source_id)
            if total_used + units > self.total:
                conn.execute("ROLLBACK")
                return {"allowed": False, "reason": REASON_TOTAL_EXHAUSTED,
                        "request_id": None, "remaining": max(0, self.total - total_used),
                        "bucket_remaining": max(0, int(self.caps.get(bucket, 0)) - used.get(bucket, 0))}
            if used.get(bucket, 0) + units > int(self.caps.get(bucket, 0)):
                conn.execute("ROLLBACK")
                return {"allowed": False, "reason": REASON_BUCKET_EXHAUSTED,
                        "request_id": None, "remaining": max(0, self.total - total_used),
                        "bucket_remaining": 0}
            if src_cap is not None:
                n_src = int(conn.execute(
                    "SELECT COALESCE(SUM(units),0) FROM v2_request_ledger_v21 "
                    "WHERE batch_id=? AND source_id=?",
                    (self.batch_id, source_id)).fetchone()[0] or 0)
                if n_src + units > int(src_cap):
                    conn.execute("ROLLBACK")
                    return {"allowed": False, "reason": REASON_SOURCE_EXHAUSTED,
                            "request_id": None,
                            "remaining": max(0, self.total - total_used),
                            "bucket_remaining": max(0, int(self.caps.get(bucket, 0))
                                                    - used.get(bucket, 0))}
            conn.execute(
                "INSERT INTO v2_request_ledger_v21 (request_id, batch_id, task_id, source_id, "
                "bucket, attempt, units, issued_at, upstream_status, cached, note) "
                "VALUES (?,?,?,?,?,?,?,?,?,0,?)",
                (rid, self.batch_id, task_id, source_id, bucket, int(attempt), int(units),
                 _now(), "PENDING", note[:300]))
            conn.execute("COMMIT")
            return {"allowed": True, "reason": "OK", "request_id": rid, "bucket": bucket,
                    "remaining": max(0, self.total - total_used - units),
                    "bucket_remaining": max(0, int(self.caps.get(bucket, 0))
                                            - used.get(bucket, 0) - units)}
        except Exception:  # noqa: BLE001
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def mark_returned(self, request_id: str, upstream_status: str, *,
                      cached: bool = False) -> None:
        """记录返回状态。已发但未返回的请求**仍计预算**（不能让网络故障免单）。"""
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE v2_request_ledger_v21 SET returned_at=?, upstream_status=?, cached=? "
                    "WHERE request_id=?", (_now(), str(upstream_status)[:40],
                                           1 if cached else 0, request_id))
        finally:
            conn.close()

    def record_cache_hit(self, *, task_id: str, source_id: str,
                         bucket: str = BUCKET_BASE_GAP) -> str:
        """缓存命中：不消耗上游请求（units=0），但留痕以便对账。"""
        rid = f"REQ-{self.batch_id}-{uuid.uuid4().hex[:10]}"
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO v2_request_ledger_v21 (request_id, batch_id, task_id, source_id, "
                    "bucket, attempt, units, issued_at, returned_at, upstream_status, cached, note) "
                    "VALUES (?,?,?,?,?,1,0,?,?,'CACHE_HIT',1,?)",
                    (rid, self.batch_id, task_id, source_id, bucket, _now(), _now(),
                     "缓存命中，未发上游请求"))
        finally:
            conn.close()
        return rid

    # ---------- 对账 ----------
    def state(self) -> dict:
        used = self.used()
        conn = self._conn()
        try:
            pending = int(conn.execute(
                "SELECT COUNT(*) FROM v2_request_ledger_v21 WHERE batch_id=? AND "
                "upstream_status='PENDING'", (self.batch_id,)).fetchone()[0])
        finally:
            conn.close()
        return {
            "total": self.total,
            "used": sum(used.values()),
            "remaining": max(0, self.total - sum(used.values())),
            "buckets": {b: {"cap": int(self.caps.get(b, 0)), "used": used.get(b, 0),
                            "remaining": max(0, int(self.caps.get(b, 0)) - used.get(b, 0))}
                        for b in BUCKETS},
            "pending_unreturned": pending,
            "source_quotas": {k: v for k, v in (self.source_caps or {}).items()} or None,
            "source_quotas_note": ("未配置来源额度：未知即 null，不猜每日上限"
                                   if not self.source_caps else ""),
        }

    def reconcile(self) -> dict:
        """账实一致自检：桶合计 = 总量；无负数；pending 不超总账。"""
        st = self.state()
        used_sum = sum(v["used"] for v in st["buckets"].values())
        ok = (used_sum == st["used"] <= st["total"]
              and all(v["used"] >= 0 for v in st["buckets"].values()))
        return {"ok": ok, "used_sum": used_sum, **st}


# ---------- 预算追加事件（PRD §7.1：续跑不能创造预算） ----------

def append_budget_revision(path: str, batch_id: str, *, extra_units: int,
                           reason: str, approved_by: str) -> dict:
    """记录一次「预算追加」。没有这条记录，账本不会变大。"""
    data = {"batch_id": batch_id, "revisions": []}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            pass
    rev = {"revision": len(data.get("revisions") or []) + 1, "extra_units": int(extra_units),
           "reason": reason, "approved_by": approved_by, "at": _now()}
    data.setdefault("revisions", []).append(rev)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return rev
