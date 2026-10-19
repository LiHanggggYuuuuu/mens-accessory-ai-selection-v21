# -*- coding: utf-8 -*-
"""V2 → 旧库 `products` 的审核桥（PRD §15「保持原有两步人工审核」）。

**为什么需要这层**：原来的人工审核（`orchestrator/approval_parser`）按旧库
`products` 表里的批次内编号定位商品，状态机是
PENDING → CROSS_PLATFORM_APPROVED → FULLY_APPROVED（另有 REJECTED / DOUYIN_REJECTED）。
V2 的候选商品存在 `v2_products`。若不做桥接，V2 批次就没有可审核对象，
「原有两步审核」等于被废掉——这正是不能接受的。

**桥接纪律**：

1. **只新增，不覆盖已审核状态**。已存在的商品行只补 `product_key` /
   `assessment_version`；状态、审核日志、撤回标记一律不碰。
2. **幂等**。同一批次重复 publish 不产生重复行（按 product_key 匹配）。
3. **不改写编号基准**。发布后回读旧库编号并与报告编号核对；若因同分并列导致
   顺序不一致，如实记录 `numbering_mismatch`，不假装一致。
"""
from __future__ import annotations

import json
from datetime import datetime

from .schemas import DECISION_BUY, DECISION_STRONG_BUY

PUBLISHABLE = (DECISION_STRONG_BUY, DECISION_BUY)
DIM_COLUMN = {"trend": "trend_score", "competition": "competition_score",
              "profit": "profit_score", "content": "content_score",
              "visual": "visual_score", "reputation": "reputation_score"}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def record_to_row(batch_id: str, rec: dict) -> dict:
    """V2 评估记录 → 旧库 products 行字段。"""
    dims = rec.get("dimensions") or {}
    row = {
        "batch_id": batch_id,
        "source_platform": rec.get("platform"),
        "product_name": rec.get("title") or "(无标题)",
        "price": _f(dims, rec),
        "image_url": rec.get("image_url"),
        "product_url": rec.get("product_url"),
        "total_score": rec.get("score_lower"),
        "confidence_level": rec.get("confidence"),
        "recommendation": rec.get("decision"),
        "reasoning": rec.get("decision_reason"),
        "style_tag": ((dims.get("visual") or {}).get("note") or "")[:60] or None,
        "missing_dims": rec.get("missing_fields") or [],
        # 未验证维满分和的一半（与旧口径一致的区间半宽）
        "uncertainty": round(max(0.0, float(rec.get("score_upper") or 0)
                                 - float(rec.get("score_lower") or 0)) / 2, 2),
        "status": "PENDING",
        "data_sources": rec.get("sources") or [],
        "douyin_verification_notes": rec.get("verification_notes"),
    }
    for name, col in DIM_COLUMN.items():
        d = dims.get(name)
        row[col] = (d.get("score") if isinstance(d, dict) else None)
    return row


def _f(dims: dict, rec: dict):
    """旧库 price 是 REAL；这里只填已观测到的售价下界，没有就留空。"""
    return rec.get("price_low") or rec.get("price")


def publish(batch_id: str, *, records: list, report_id: str | None = None,
            db_path: str | None = None, dry_run: bool = False) -> dict:
    """把 V2 的 BUY/STRONG_BUY 记录发布为旧库待审商品。"""
    from db.dao import Dao
    dao = Dao(db_path) if db_path else Dao()
    missing = _missing_bridge_columns(dao)
    if missing:
        return {"batch_id": batch_id, "report_id": report_id, "ok": False,
                "action": "MIGRATION_REQUIRED", "missing_columns": missing,
                "message": f"审核库缺少 V2 关联字段 {missing}，无法把报告编号与商品绑定。"
                           f"请先执行 `python main.py migrate`（会先自动备份，幂等可重复）。",
                "candidates": 0, "inserted": 0, "reused": 0, "rows": [],
                "numbering_mismatch": [], "created_at": _now()}
    rows = [r for r in records if r.get("decision") in PUBLISHABLE]
    out = {"batch_id": batch_id, "report_id": report_id,
           "candidates": len(rows), "inserted": 0, "reused": 0,
           "skipped_existing_same_key": 0, "dry_run": bool(dry_run),
           "numbering_mismatch": [], "created_at": _now()}

    existing = {p.get("product_key"): p for p in dao.get_products_by_batch(batch_id)
                if p.get("product_key")}
    result_rows = []
    for rec in rows:
        key = rec.get("product_key")
        row = record_to_row(batch_id, rec)
        prev = existing.get(key) if key else None
        if prev:
            out["reused"] += 1
            result_rows.append({"report_number": rec.get("report_number"), "product_key": key,
                                "legacy_product_id": prev["id"], "status": prev.get("status"),
                                "action": "REUSED"})
            if not dry_run:
                _link_keys(dao, prev["id"], key, rec.get("assessment_version", 1))
            continue
        if dry_run:
            out["inserted"] += 1
            result_rows.append({"report_number": rec.get("report_number"), "product_key": key,
                                "legacy_product_id": None, "status": None, "action": "WOULD_INSERT"})
            continue
        pid = dao.insert_product(**row)
        _link_keys(dao, pid, key, rec.get("assessment_version", 1))
        out["inserted"] += 1
        result_rows.append({"report_number": rec.get("report_number"), "product_key": key,
                            "legacy_product_id": pid, "status": "PENDING", "action": "INSERTED"})

    # 回读旧库编号并与报告编号核对（编号基准必须一致，否则审核会点错商品）
    if not dry_run:
        numbered = dao.numbered_recommended_products(batch_id)
        number_by_legacy = {n["product"]["id"]: n["number"] for n in numbered}
        for r in result_rows:
            lid = r.get("legacy_product_id")
            r["legacy_number"] = number_by_legacy.get(lid)
            if lid and r.get("report_number") and r["legacy_number"] != r["report_number"]:
                out["numbering_mismatch"].append(
                    {"report_number": r["report_number"], "legacy_number": r["legacy_number"],
                     "product_key": r["product_key"]})
    out["rows"] = result_rows
    return out


def _missing_bridge_columns(dao) -> list:
    """审核桥依赖旧库的 V2 关联字段；缺字段时**明确报错**而不是静默不绑定。"""
    from db.dao import connection
    need = ("product_key", "assessment_version")
    with connection(dao.db_path) as conn:
        have = {r[1] for r in conn.execute("PRAGMA table_info(products)").fetchall()}
    return [c for c in need if c not in have]


def _link_keys(dao, product_id: str, product_key: str | None, assessment_version: int) -> None:
    """只补 product_key / assessment_version，绝不触碰 status 与审核日志。"""
    if not product_key:
        return
    from db.dao import connection
    with connection(dao.db_path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(products)").fetchall()}
        sets, vals = [], []
        if "product_key" in cols:
            sets.append("product_key = COALESCE(NULLIF(product_key, ''), ?)")
            vals.append(product_key)
        if "assessment_version" in cols:
            sets.append("assessment_version = COALESCE(assessment_version, ?)")
            vals.append(int(assessment_version or 1))
        if not sets:
            return
        vals.append(product_id)
        conn.execute(f"UPDATE products SET {', '.join(sets)} WHERE id = ?", tuple(vals))


def summary_of_publish(res: dict) -> str:
    lines = [f"批次 {res['batch_id']}：可审核候选 {res['candidates']} 件 → "
             f"新增 {res['inserted']}｜复用 {res['reused']}"]
    if res.get("numbering_mismatch"):
        lines.append(f"⚠️ 编号基准不一致 {len(res['numbering_mismatch'])} 件（已记录，未假装一致）："
                     f"{json.dumps(res['numbering_mismatch'][:3], ensure_ascii=False)}")
    return "；".join(lines)
