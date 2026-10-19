# -*- coding: utf-8 -*-
"""事故 INC-20261018-LINKACTIVITY 处置脚本（只跑一次，幂等可重入）。

处置步骤（对应 2026-10-18 修复方案·第一阶段）：
1. 备份：selection.db（sqlite backup API，含 WAL 一致性）、受影响批次的
   报告目录与配置快照 → data/backups/INC-20261018-LINKACTIVITY/。
2. 撤销：**动态**筛选所有 link_state 证据中 state ∈ {VALID, INVALID} 的行
   （不写死 151/160 数量），逐条写入 v2_evidence_revocations（保留原证据）。
3. 人工结论：重算前先从 v2_assessments 捕获 BUY/STRONG_BUY 商品（店主已
   确认链接打开显示下架），写入 manual_verification 的 INVALID 证据（可追溯）。
4. 标记：给受影响批次的全部历史报告快照打 v2_incident_marks 失效标记。
5. 重算：对受影响批次重跑 analyze——旧 VALID 经门禁降级 REQUIRES_REVIEW，
   LINK_VALID 门槛全部回到缺失，不再产生 BUY；旧快照被新快照取代。
6. 输出处置摘要 JSON（受影响清单落盘 data/backups/.../处置摘要.json）。

用法： python scripts/incident_20261018.py [--db 路径] [--dry-run]
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2 import link_trust  # noqa: E402
from v2.normalize import now_iso  # noqa: E402
from v2.store import BATCHES_DIR, Store, ensure_schema  # noqa: E402

INCIDENT = link_trust.INCIDENT_ID
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKUP_ROOT = os.path.join(BASE, "data", "backups", INCIDENT)


def _default_db() -> str:
    return os.environ.get("SELECTION_DB") or os.path.join(BASE, "data", "selection.db")


def backup(db_path: str, batch_ids: list) -> str:
    os.makedirs(BACKUP_ROOT, exist_ok=True)
    stamp = now_iso().replace(":", "").replace("-", "")[:15]
    # DB 一致性快照（sqlite backup API 处理 WAL）
    db_backup = os.path.join(BACKUP_ROOT, f"selection_{stamp}.db")
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(db_backup)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    # 报告目录与配置快照
    for b in batch_ids:
        bdir = os.path.join(BATCHES_DIR, b)
        if os.path.isdir(bdir):
            shutil.copytree(bdir, os.path.join(BACKUP_ROOT, "batches", b),
                            dirs_exist_ok=True)
    return db_backup


def find_affected(store: Store) -> dict:
    """动态筛选受影响证据与批次（不写死数量）。"""
    affected = {}  # batch -> [evidence rows]
    for batch in {r["batch_id"] for r in store.list_revocations()} | _batches_with_link_evidence(store):
        rows = [r for r in store.list_evidence(batch)
                if (r.get("field") or "") == "link_state"
                and isinstance(r.get("value"), dict)
                and r["value"].get("state") in ("VALID", "INVALID")]
        if rows:
            affected[batch] = rows
    return affected


def _batches_with_link_evidence(store: Store) -> set:
    conn = sqlite3.connect(store.db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT batch_id FROM v2_evidence WHERE field='link_state'"
        ).fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


def capture_buy_keys(store: Store, batch_ids: list) -> dict:
    """重算前捕获 BUY/STRONG_BUY 商品（含标题与链接，供人工结论追溯）。"""
    out = {}
    for b in batch_ids:
        keys = {}
        for a in store.list_assessments(b):
            p = a.get("payload") or {}
            if p.get("decision") in ("BUY", "STRONG_BUY"):
                keys[p.get("product_key") or a.get("product_key")] = {
                    "title": p.get("title"), "product_url": p.get("product_url"),
                    "decision": p.get("decision"), "score_lower": p.get("score_lower")}
        if keys:
            out[b] = keys
    return out


def insert_manual_invalid(store: Store, batch: str, buys: dict) -> int:
    """店主人工核验结论：链接打开显示商品已下架 → INVALID（manual_verification）。"""
    import hashlib
    ts = now_iso()
    rows = []
    for pk, info in buys.items():
        eid = "EV-MAN-" + hashlib.sha1(f"{INCIDENT}|{batch}|{pk}".encode()).hexdigest()[:20]
        rows.append({
            "evidence_id": eid, "batch_id": batch, "product_key": pk,
            "subcategory_id": None, "field": "link_state",
            "value": {"state": "INVALID",
                      "reason": "店主人工核验：商品链接打开显示已下架（2026-10-18）",
                      "http_status": None, "method": "manual_verification",
                      "method_version": "2"},
            "kind": "USER_PROVIDED", "source_id": "manual_verification",
            "captured_at": ts, "reference": (info or {}).get("product_url") or "",
        })
    return store.insert_evidence(batch, rows) if rows else 0


def mark_snapshots(store: Store, batch_ids: list) -> int:
    n = 0
    for b in batch_ids:
        conn = sqlite3.connect(store.db_path)
        try:
            rids = [r[0] for r in conn.execute(
                "SELECT report_id FROM v2_report_snapshots WHERE batch_id=?", (b,)).fetchall()]
        finally:
            conn.close()
        for rid in rids:
            store.add_incident_mark(
                b, "report_snapshot", rid, INCIDENT,
                "含基于已撤销链接证据的 BUY 结论；保留仅作追溯，禁止作为决策依据")
            n += 1
    return n


def write_revocations(store: Store, affected: dict) -> int:
    ts = now_iso()
    n = 0
    for batch, rows in affected.items():
        recs = []
        for r in rows:
            recs.append({
                "revocation_id": "RV-" + (r.get("evidence_id") or "").replace("EV-", ""),
                "evidence_id": r.get("evidence_id"), "product_key": r.get("product_key"),
                "field": "link_state", "reason_code": "FALSE_LINK_STATE",
                "incident_id": INCIDENT, "revoked_at": ts, "revoked_by": "incident_script",
                "note": f"静态嗅探证据不可信（缓存壳页+样板文案），原证据保留供追溯"
                        f"（state={r['value'].get('state')}）",
            })
        n += store.insert_revocations(batch, recs)
    return n


def main() -> int:
    dry = "--dry-run" in sys.argv
    db_path = _default_db()
    if "--db" in sys.argv:
        db_path = sys.argv[sys.argv.index("--db") + 1]
    ensure_schema(db_path)
    store = Store(db_path)
    affected = find_affected(store)
    batch_ids = sorted(affected.keys())
    n_ev = sum(len(v) for v in affected.values())
    print(json.dumps({"step": "受影响筛选", "batches": batch_ids,
                      "evidence_to_revoke": n_ev}, ensure_ascii=False))
    if dry:
        print(json.dumps({"step": "dry-run", "stopped": True}, ensure_ascii=False))
        return 0
    db_backup = backup(db_path, batch_ids)
    buys = capture_buy_keys(store, batch_ids)
    n_buy = sum(len(v) for v in buys.values())
    n_manual = sum(insert_manual_invalid(store, b, buys[b]) for b in batch_ids)
    n_revoke = write_revocations(store, affected)
    n_marks = mark_snapshots(store, batch_ids)
    # 重算受影响批次
    from v2.batch import analyze
    rerun = {}
    for b in batch_ids:
        try:
            res = analyze(b, store=store)
            rerun[b] = {"report_id": res["report_id"], "counts": res["counts"],
                        "gate_passed": res["gate_passed"]}
        except Exception as exc:  # noqa: BLE001
            rerun[b] = {"error": f"{type(exc).__name__}: {exc}"}
    summary = {
        "incident": INCIDENT, "executed_at": now_iso(), "db_backup": db_backup,
        "batches": batch_ids, "evidence_revoked": n_revoke,
        "buy_products_recorded": n_buy, "manual_invalid_evidence": n_manual,
        "report_snapshots_marked": n_marks, "rerun": rerun,
    }
    out_path = os.path.join(BACKUP_ROOT, "处置摘要.json")
    os.makedirs(BACKUP_ROOT, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
