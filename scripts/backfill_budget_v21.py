# -*- coding: utf-8 -*-
"""把旧请求账本回填到 V2.1 分桶账本（PRD V2.1 §7 / AC10「续跑不清零」的落地）。

背景：旧表 `v2_request_ledger` 只记「发过一次请求」，没有桶、没有 attempt、没有 units。
V2.1 引入 `v2_request_ledger_v21` 后，历史批次在新账本里显示「已用 0」——
这会让人误以为「额度还是满的」。本脚本按批次把旧记录 1:1 映射成
`bucket=BASE_GAP, units=1, note=BACKFILL_FROM_V2_LEDGER`，**只增不改**，幂等。

用法：
    python scripts/backfill_budget_v21.py            # 预演
    python scripts/backfill_budget_v21.py --apply    # 执行
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

NOTE = "BACKFILL_FROM_V2_LEDGER"


def plan(db_path: str) -> dict:
    from v2.store import db_connect, ensure_schema
    ensure_schema(db_path)
    conn = db_connect(db_path)
    try:
        old = {}
        for r in conn.execute(
                "SELECT batch_id, source_id, scope, COUNT(*) n, MIN(created_at) first_at "
                "FROM v2_request_ledger GROUP BY batch_id, source_id, scope"):
            old.setdefault(r["batch_id"], []).append(dict(r))
        new = {r["batch_id"]: r["n"] for r in conn.execute(
            "SELECT batch_id, COALESCE(SUM(units),0) n FROM v2_request_ledger_v21 "
            "GROUP BY batch_id")}
        out = {}
        for bid, rows in old.items():
            total_old = sum(r["n"] for r in rows)
            total_new = int(new.get(bid, 0))
            # 只补差额：若新账本已有 ≥ 旧账本数量，说明已回填过，不重复写
            out[bid] = {"old_requests": total_old, "new_used": total_new,
                        "to_backfill": max(0, total_old - total_new),
                        "sources": sorted({r["source_id"] for r in rows}),
                        "first_at": min(r["first_at"] for r in rows)}
        return out
    finally:
        conn.close()


def apply(db_path: str) -> dict:
    from v2.store import db_connect, ensure_schema
    ensure_schema(db_path)
    p = plan(db_path)
    conn = db_connect(db_path)
    written = 0
    try:
        with conn:
            for bid, info in p.items():
                need = info["to_backfill"]
                if need <= 0:
                    continue
                src = (info["sources"] or ["unknown"])[0]
                for i in range(need):
                    conn.execute(
                        "INSERT OR IGNORE INTO v2_request_ledger_v21 (request_id, batch_id, "
                        "task_id, source_id, bucket, attempt, units, issued_at, returned_at, "
                        "upstream_status, cached, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex, bid, f"backfill:{i}", src, "BASE_GAP", 1, 1,
                         info["first_at"], info["first_at"], "BACKFILLED", 0, NOTE))
                    written += 1
    finally:
        conn.close()
    return {"written": written, "plan": p}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="回填旧请求账本到 V2.1 分桶账本")
    ap.add_argument("--db-path", default=os.path.join(BASE, "data", "selection.db"))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    if not args.apply:
        print(json.dumps({"mode": "dry_run", "plan": plan(args.db_path)},
                         ensure_ascii=False, indent=2))
        return 0
    res = apply(args.db_path)
    print(json.dumps({"mode": "apply", **res}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
