# -*- coding: utf-8 -*-
"""V2.1 升级：基线快照 → 一致性备份 → 迁移演练 → 应用 → 回滚演练。

用法：
    python scripts/upgrade_v21.py                    # dry-run，只出基线，不改库
    python scripts/upgrade_v21.py --apply             # 备份 + 迁移 + 回滚演练
    python scripts/upgrade_v21.py --verify             # 只做校验

产物：
    data/upgrade_v21/baseline.json      升级前基线（不含任何凭证）
    data/upgrade_v21/migration_*.json   每次迁移结果（含备份路径与校验）
    data/backups/…                      迁移前一致性备份（sqlite backup API）
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from v2 import categories, config_v2, migrate, store  # noqa: E402
from v2.categories import load_registry  # noqa: E402

DB = os.path.join(BASE, "data", "selection.db")
OUT_DIR = os.path.join(BASE, "data", "upgrade_v21")


def _git(*args) -> str:
    try:
        r = subprocess.run(["git"] + list(args), cwd=BASE, capture_output=True,
                           text=True, encoding="utf-8", timeout=15)
        return (r.stdout or "").strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def build_baseline() -> dict:
    """升级前基线：版本、分类 52 槽位、配置摘要、库内计数。**不含凭证**。"""
    reg = load_registry()
    cfg = config_v2.v2_config()
    snap = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "project": BASE,
        "git": {"head": _git("rev-parse", "HEAD"), "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
                "dirty_files": len([x for x in _git("status", "--porcelain").splitlines() if x])},
        "schema_version_before": store.SCHEMA_VERSION if hasattr(store, "SCHEMA_VERSION") else None,
        "category": {
            "majors": reg.enabled_major_ids(),
            "subcategories": reg.enabled_subcategory_ids(),
            "major_count": len(reg.enabled_major_ids()),
            "subcategory_count": len(reg.enabled_subcategory_ids()),
            "alias_candidates": reg.alias_candidates,
            "source": reg.source,
        },
        "config": {
            "hash": config_v2.config_hash(cfg),
            "price_band": cfg.get("price_band"),
            "target_per_subcategory": cfg.get("target_per_subcategory"),
            "selection_min_visual": cfg.get("selection_min_visual"),
            "research_min_visual": cfg.get("research_min_visual"),
            "buy_min_visual": cfg.get("buy_min_visual"),
            "total_request_budget": cfg.get("total_request_budget"),
            "visual_call_limit": cfg.get("visual_call_limit"),
            "budget_buckets": config_v2.budget_buckets(cfg),
            "link_gate_target": cfg.get("link_gate_target"),
            "selection_policy_version": cfg.get("selection_policy_version"),
        },
        "db": {},
        "tests": {},
    }
    if os.path.exists(DB):
        conn = store.db_connect(DB)
        try:
            for t in ("products", "review_logs", "v2_batches", "v2_products",
                      "v2_observations", "v2_evidence", "v2_offers",
                      "v2_assessments", "v2_report_snapshots", "v2_search_tasks",
                      "v2_request_ledger", "v2_evidence_revocations"):
                try:
                    snap["db"][t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                except Exception:  # noqa: BLE001 - 表可能不存在
                    snap["db"][t] = None
            try:
                snap["db"]["review_status"] = {
                    str(r[0]): r[1] for r in conn.execute(
                        "SELECT status, COUNT(*) FROM products GROUP BY status").fetchall()}
            except Exception:  # noqa: BLE001
                pass
        finally:
            conn.close()
    return snap


def run_tests_capture() -> dict:
    """保存升级前测试结果（不隐瞒既有失败）。"""
    try:
        r = subprocess.run([sys.executable, "run_tests.py"], cwd=BASE, capture_output=True,
                           text=True, encoding="utf-8", timeout=900)
        tail = [ln for ln in (r.stderr or "").splitlines()
                if ln.startswith(("Ran ", "OK", "FAILED"))]
        return {"returncode": r.returncode, "summary": tail[-2:] if tail else [],
                "command": f"{sys.executable} run_tests.py"}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"returncode": None, "error": str(exc)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="执行迁移（默认只 dry-run）")
    ap.add_argument("--verify", action="store_true", help="只做迁移后校验")
    ap.add_argument("--skip-tests", action="store_true", help="跳过基线测试（快速演练用）")
    ap.add_argument("--db", default=DB)
    a = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")

    if a.verify:
        print(json.dumps(migrate.verify_v21(a.db), ensure_ascii=False, indent=1))
        return 0

    baseline = build_baseline()
    baseline["db"]["path"] = a.db
    if not a.skip_tests:
        baseline["tests"]["baseline_before_upgrade"] = run_tests_capture()
    base_path = os.path.join(OUT_DIR, "baseline.json")
    with open(base_path, "w", encoding="utf-8") as f:
        json.dump(baseline, f, ensure_ascii=False, indent=1)

    dry = migrate.migrate_v21(a.db, dry_run=True)
    print(json.dumps({"baseline": base_path, "dry_run": {
        "pending": dry.get("pending"), "already_applied": dry.get("already_applied")}},
        ensure_ascii=False, indent=1))

    if not a.apply:
        print("（未加 --apply：只出基线，不改库）")
        return 0

    # 回滚演练：先确认备份可还原，再改线上库（PRD §12）
    pre = migrate.backup(a.db, os.path.join(BASE, "data", "backups", "PRE_V21_20261019"))
    drill = migrate.rollback_v21(a.db, backup_path=pre["backup_path"])
    applied = migrate.migrate_v21(a.db, dry_run=False,
                                 backup_dir=os.path.join(BASE, "data", "backups"))
    report = {
        "at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "baseline": base_path,
        "pre_migration_backup": pre,
        "rollback_drill": drill,
        "applied": applied,
        # 迁移后审批保护：与基线比对
        "approval_preserved": {
            "before": {k: baseline["db"].get(k) for k in ("review_logs", "products")},
            "after": {k: applied.get("verification", {}).get("counts", {}).get(k)
                      for k in ("review_logs", "products")},
        },
    }
    out = os.path.join(OUT_DIR, f"migration_{stamp}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print(json.dumps({"migration_report": out,
                      "backup": pre.get("backup_path"),
                      "drill_ok": drill.get("ok"),
                      "verification": applied.get("verification")},
                     ensure_ascii=False, indent=1))
    return 0 if applied.get("ok", applied.get("verification", {}).get("ok")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
