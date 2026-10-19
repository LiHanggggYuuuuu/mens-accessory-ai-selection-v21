# -*- coding: utf-8 -*-
"""离线派生批次（V2.1 §13 / M4 / T09）。

用途：在不改动既有批次的前提下，用 **V2.1 口径**把历史采集结果重新评估一遍，
产出独立的派生批次与完整报告（selection/coverage/gaps/discovery/sources + report.md + CSV）。

三条硬纪律：
1. **不覆盖旧批次**：数据只读父批次，所有产物写进新批次目录；父批次一行不改。
2. **旧商品不冒充新鲜**：观测时间沿用原值，超过 `selection_observation_valid_days`
   一律判 STALE，即便本次是「今天跑的」。
3. **状态分三栏**：`implementation_ready`（代码已实现）/ `source_live_verified`（来源实测接通）
   / `selection_goal_met`（全品类选齐）各自独立，不用一个 COMPLETED 混三件事。

用法：
    python scripts/offline_reassess_v21.py --parent FULL_20261011
    python scripts/offline_reassess_v21.py --parent FULL_20261011 --batch-id OFF_V21_20261019 --apply
  默认 dry-run（只打印计划）；`--apply` 才真正建批次、跑评估、写报告。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

BATCH_KIND_OFFLINE = "OFFLINE_REASSESSMENT"


def _now_tag() -> str:
    return datetime.now().strftime("%Y%m%d")


def _load_json(path: str) -> dict:
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def mark_derived_batch(store, batch_id: str, *, parent_batch_id: str, scope: dict,
                       cfg: dict, batch_kind: str = BATCH_KIND_OFFLINE,
                       source_live_verified: bool = False,
                       selection_goal_met: bool = False,
                       config_hash: str = "") -> None:
    """写入派生批次的 V2.1 字段（只对本批次行生效）。"""
    from v2.store import db_connect
    from v2.normalize import now_iso
    conn = db_connect(store.db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO v2_batches (batch_id, schema_version, config_hash, created_at, "
                "status, resume_stage, config_snapshot, category_snapshot, parent_batch_id, "
                "scope_snapshot, selection_policy_version, budget_revision, "
                "implementation_ready, source_live_verified, selection_goal_met, batch_kind) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(batch_id) DO UPDATE SET parent_batch_id=excluded.parent_batch_id, "
                "scope_snapshot=excluded.scope_snapshot, "
                "selection_policy_version=excluded.selection_policy_version, "
                "implementation_ready=excluded.implementation_ready, "
                "source_live_verified=excluded.source_live_verified, "
                "selection_goal_met=excluded.selection_goal_met, batch_kind=excluded.batch_kind",
                (batch_id, "2.1", config_hash, now_iso(), "ANALYZING", "analyze",
                 json.dumps(cfg, ensure_ascii=False, default=str),
                 json.dumps({"subcategories": scope.get("subcategories")},
                            ensure_ascii=False, default=str),
                 parent_batch_id,
                 json.dumps(scope, ensure_ascii=False, default=str),
                 str(cfg.get("selection_policy_version") or ""),
                 int(cfg.get("budget_revision", 0) or 0),
                 1, 1 if source_live_verified else 0, 1 if selection_goal_met else 0,
                 batch_kind))
    finally:
        conn.close()


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description="V2.1 离线派生批次（不覆盖旧批次）")
    ap.add_argument("--parent", default="FULL_20261011", help="源批次 ID")
    ap.add_argument("--batch-id", default=None, help="新批次 ID（默认 OFF_V21_<日期>）")
    ap.add_argument("--db-path", default=None)
    ap.add_argument("--discovery", default=None,
                    help="品类发现产物 JSON（默认取最新 pending_categories_*.json）")
    ap.add_argument("--exemptions", default=None, help="槽位豁免清单")
    ap.add_argument("--apply", action="store_true", help="真正执行（默认 dry-run）")
    args = ap.parse_args(argv)

    from v2.batch import _bd, load_groups
    from v2.categories import load_registry
    from v2 import config_v2, report_v21
    from v2.store import Store

    store = Store(args.db_path)
    reg = load_registry()
    batch_id = args.batch_id or f"OFF_V21_{_now_tag()}"
    parent = args.parent

    parent_row = store.get_batch(parent)
    if not parent_row:
        print(json.dumps({"ok": False, "error": f"父批次不存在: {parent}"}, ensure_ascii=False))
        return 1
    groups = load_groups(parent)
    if not groups:
        print(json.dumps({"ok": False,
                          "error": f"父批次无采集结果（checkpoints/groups.json 为空）: {parent}"},
                         ensure_ascii=False))
        return 1
    if store.get_batch(batch_id) and not args.apply:
        pass

    # 配置合成口径：**业务配置沿用父批次快照**（客群/价带/门槛不能被事后改写），
    # 但 V2.1 新增的规则键（选款视觉门槛、观测有效期、策略版本…）必须用当前值——
    # 否则派生批次会在「旧配置」下跑「新规则」，等于偷换口径。
    parent_cfg = _load_json(_bd(parent).config_snapshot_path)
    current_cfg = config_v2.v2_config()
    cfg = {**current_cfg, **{k: v for k, v in parent_cfg.items() if k != "_policy_notes"}}
    cfg_hash = config_v2.config_hash(cfg)
    parent_cfg_hash = config_v2.config_hash(parent_cfg) if parent_cfg else ""
    scope = {
        "subcategories": reg.enabled_subcategory_ids(),
        "majors": {m: [s.subcategory_id for s in subs] for m, subs in reg.majors.items()},
        "category_version": cfg.get("category_version"),
        "blocked": sorted(set(reg.blocked) | set(cfg.get("blocked_categories") or [])),
    }
    discovery_path = args.discovery
    if not discovery_path:
        d = os.path.join(BASE, "data", "category-discovery")
        cands = sorted(f for f in os.listdir(d) if f.startswith("pending_categories_")) if os.path.isdir(d) else []
        discovery_path = os.path.join(d, cands[-1]) if cands else ""
    # 来源三态矩阵来自注册表（权威），体检缓存只影响「实测接通」的展示时点
    try:
        from v2.contract import capability_matrix
        from v2.registry import load_sources
        health = capability_matrix(load_sources())
    except Exception:  # noqa: BLE001 — 注册表缺失不阻断离线评估
        health = {}

    plan = {
        "ok": True, "mode": "apply" if args.apply else "dry_run",
        "parent_batch_id": parent, "batch_id": batch_id,
        "batch_kind": BATCH_KIND_OFFLINE,
        "selection_policy_version": cfg.get("selection_policy_version"),
        "config_hash": cfg_hash,
        "parent_config_hash": parent_cfg_hash,
        "config_changed_vs_parent": cfg_hash != parent_cfg_hash,
        "parent_status": parent_row.get("status"),
        "parent_groups": len(groups),
        "confirmed_slots": len(scope["subcategories"]),
        "discovery_source": discovery_path or None,
        "selection_min_visual": config_v2.selection_min_visual(cfg),
        "observation_valid_days": cfg.get("selection_observation_valid_days"),
        "budget_buckets": config_v2.budget_buckets(cfg),
        "note": ("派生批次只重算口径，不发任何网络请求；旧观测按原时点判新鲜度"),
    }
    if not args.apply:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    bdir = _bd(batch_id)
    bdir.create()
    # 配置快照随批次固化，保证「同批次不偷换规则」
    with open(bdir.config_snapshot_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2, default=str)
    mark_derived_batch(store, batch_id, parent_batch_id=parent, scope=scope, cfg=cfg,
                       config_hash=cfg_hash)

    res = report_v21.generate_v21(
        batch_id, store=store, reg=reg, cfg=cfg, data_batch_id=parent,
        discovery_path=discovery_path, exemptions_path=args.exemptions,
        batch_meta={"batch_id": batch_id, "parent_batch_id": parent,
                    "batch_kind": BATCH_KIND_OFFLINE,
                    "created_at": parent_row.get("created_at"), "status": "ANALYZING",
                    "config_hash": cfg_hash,
                    "category_version": cfg.get("category_version"),
                    "selection_policy_version": cfg.get("selection_policy_version"),
                    "source_live_verified": False},
        health=health)
    coverage, paths = res["coverage"], res["paths"]

    goal_met = bool((coverage.get("goal") or {}).get("selection_goal_met"))
    mark_derived_batch(store, batch_id, parent_batch_id=parent, scope=scope, cfg=cfg,
                       config_hash=cfg_hash, selection_goal_met=goal_met)
    store.set_batch_status(batch_id, "ANALYZED_V21", "v21_report")
    bdir.write_manifest({"batch_kind": BATCH_KIND_OFFLINE, "parent_batch_id": parent,
                         "config_hash": cfg_hash,
                         "selection_policy_version": cfg.get("selection_policy_version"),
                         "data_batch_id": parent, "report_paths": paths})
    print(json.dumps({
        "ok": True, "mode": "apply", "batch_id": batch_id, "parent_batch_id": parent,
        "records": res["records"],
        "tiers": {k: (coverage.get(k) or {}).get("count") if isinstance(coverage.get(k), dict) else None
                  for k in ("raw", "selected", "purchase_ready",
                            "qualified_pending_availability", "research_candidates")},
        "goal": coverage.get("goal"), "freshness": res["freshness"],
        "capacity": res["capacity"], "paths": paths,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
