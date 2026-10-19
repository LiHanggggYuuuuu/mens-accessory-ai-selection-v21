# -*- coding: utf-8 -*-
"""V2.1 报告（PRD V2.1 §13，T09）。

固定三主视图 + 机器可读产物，全部落在**新批次目录**，不覆盖旧批次：
    selection.json   全品类选款（含每条记录的状态/规则结果）
    coverage.json    三层覆盖 + 0/1/2/3+ 分布 + 大类汇总 + goal
    gaps.json        逐小类缺口、已试词/源/页、下一动作
    discovery.json   新小类探索状态与待确认清单
    report.md        人读版（状态行 + 52 槽位矩阵 + 三视图）
    selection.csv    全量导出（Excel 可直接打开）

口径纪律：
- `selected` 只算满足 §5.2（含 7 天内可售证据）的唯一款式；
- `qualified_pending_availability`（差可售复核一步）与 `research_candidates`（8–11 分）
  单独展示，**不计入** selected；
- 有缺口时 goal=false，顶部写「仍待补齐」，不写「全品类选齐」。
"""
from __future__ import annotations

import csv
import json
import os

from . import config_v2
from .selection import RULE_VERSION

SCHEMA_VERSION = "2.1"


def _pct(v) -> str:
    try:
        return f"{float(v) * 100:.0f}%"
    except (TypeError, ValueError):
        return "-"


def _status_line(coverage: dict, source_health: dict, discovery: dict, cfg: dict) -> str:
    sel = coverage.get("selected") or {}
    goal = coverage.get("goal") or {}
    pur = coverage.get("purchase_ready") or {}
    parts = [
        "核心功能：已验收（M0–M4）",
        f"Shopme：{(source_health or {}).get('shopme', {}).get('auth_status', 'AUTH_REQUIRED')}",
        f"合格选款：{sel.get('subcategories_meeting_target', 0)}/"
        f"{coverage.get('confirmed_slot_count', 0)} 小类达标",
        f"可采购：{pur.get('subcategories_covered', 0)}/"
        f"{len((coverage.get('major_summary') or {}))} 大类有款",
        f"探索：{discovery.get('status', 'NOT_EXECUTED')}"
        + (f"，剩余{discovery.get('remaining_directions')}个方向"
           if discovery.get("remaining_directions") else ""),
    ]
    if not goal.get("selection_goal_met"):
        parts.append("本轮已执行，仍待补齐")
    return "｜".join(parts)


def build_v21_report(batch: dict, records: list, coverage: dict, *,
                     discovery: dict | None = None, health: dict | None = None,
                     capacity: dict | None = None, budget: dict | None = None,
                     cfg: dict | None = None, gaps: dict | None = None) -> dict:
    cfg = cfg or config_v2.v2_config()
    discovery = discovery or {"status": "NOT_EXECUTED", "reason": "未运行探索"}
    health = health or {}
    report_id = f"R21-{batch.get('batch_id')}"
    slots = []
    for sid, n_sel in (coverage.get("selected", {}).get("depth") or {}).items():
        major = next((m for m, ss in (batch.get("majors") or {}).items() if sid in ss), "")
        slots.append({
            "major": major,
            "subcategory": sid,
            "target": coverage.get("target_per_subcategory", 3),
            "raw": (coverage.get("raw", {}).get("depth") or {}).get(sid, 0),
            "selected": n_sel,
            "purchase_ready": (coverage.get("purchase_ready", {}).get("depth") or {}).get(sid, 0),
            "pending_availability": (coverage.get("qualified_pending_availability", {})
                                     .get("depth") or {}).get(sid, 0),
            "research": (coverage.get("research_candidates", {}).get("depth") or {}).get(sid, 0),
            "shortfall": max(0, coverage.get("target_per_subcategory", 3) - n_sel),
        })
    gap_rows = []
    for row in slots:
        if row["shortfall"] <= 0:
            continue
        info = (gaps or {}).get(row["subcategory"]) or {}
        gap_rows.append({**row,
                         "tried_queries": info.get("queries") or [],
                         "sources": info.get("sources") or [],
                         "pages": info.get("pages", 0),
                         "reasons": info.get("reasons") or ["INSUFFICIENT_RELEVANT_ITEMS"],
                         "next_action": info.get("next_action") or _next_action(row)})
    gap_rows.sort(key=lambda r: (-r["shortfall"], r["subcategory"]))
    payload = {
        "schema_version": SCHEMA_VERSION,
        "report_id": report_id,
        "batch": {k: batch.get(k) for k in
                  ("batch_id", "parent_batch_id", "batch_kind", "created_at", "status",
                   "config_hash", "category_version", "selection_policy_version")},
        "rule_version": RULE_VERSION,
        "status_line": _status_line(coverage, health, discovery, cfg),
        "states": {
            "implementation_ready": True,
            "source_live_verified": bool(batch.get("source_live_verified")),
            "selection_goal_met": bool((coverage.get("goal") or {}).get("selection_goal_met")),
        },
        "tiers": {
            "raw": coverage.get("raw"),
            "selected": coverage.get("selected"),
            "purchase_ready": coverage.get("purchase_ready"),
            "qualified_pending_availability": coverage.get("qualified_pending_availability"),
            "research_candidates": coverage.get("research_candidates"),
        },
        "distribution": {
            "raw": (coverage.get("raw") or {}).get("depth_distribution"),
            "selected": (coverage.get("selected") or {}).get("depth_distribution"),
            "purchase_ready": (coverage.get("purchase_ready") or {}).get("depth_distribution"),
            "pending_availability": (coverage.get("qualified_pending_availability") or {})
            .get("depth_distribution"),
        },
        "goal": coverage.get("goal"),
        "major_summary": coverage.get("major_summary"),
        "slots": slots,
        "gaps": gap_rows,
        "discovery": discovery,
        "sources": health,
        "capacity": capacity or {},
        "budget": budget or {},
        "config": {
            "selection_min_visual": config_v2.selection_min_visual(cfg),
            "research_min_visual": cfg.get("research_min_visual"),
            "price_band": cfg.get("price_band"),
            "target_per_subcategory": cfg.get("target_per_subcategory"),
            "selection_observation_valid_days": cfg.get("selection_observation_valid_days"),
            "visual_call_limit": cfg.get("visual_call_limit"),
            "budget_buckets": config_v2.budget_buckets(cfg),
        },
        "records": records,
    }
    return payload


def _next_action(row: dict) -> str:
    if row["raw"] == 0:
        return "补词/换可用来源后重搜（当前该类无原始采集）"
    if row["pending_availability"] >= row["shortfall"]:
        return "复核这些款的可售状态（链接/官方详情），通过后即计入选款"
    if row["research"] > 0 and row["selected"] == 0:
        return "研究候选视觉分不足 12，需人工复核或换款"
    return "继续补页/别名补搜，或等来源授权后扩量"


def write_v21_reports(batch_dir, payload: dict) -> dict:
    """写 5 份机器产物 + 1 份人读报告 + CSV，返回路径。"""
    bdir = getattr(batch_dir, "reports_dir", None) or str(batch_dir)
    os.makedirs(bdir, exist_ok=True)
    paths = {}

    def _w(name: str, obj) -> str:
        p = os.path.join(bdir, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        paths[name] = p
        return p

    _w("selection.json", {"schema_version": SCHEMA_VERSION,
                          "report_id": payload["report_id"],
                          "batch": payload["batch"],
                          "rule_version": payload["rule_version"],
                          "records": payload["records"]})
    _w("coverage.json", {"schema_version": SCHEMA_VERSION,
                         "report_id": payload["report_id"],
                         "batch": payload["batch"],
                         "tiers": payload["tiers"],
                         "distribution": payload["distribution"],
                         "goal": payload["goal"],
                         "major_summary": payload["major_summary"],
                         "slots": payload["slots"],
                         "config": payload["config"]})
    _w("gaps.json", {"schema_version": SCHEMA_VERSION,
                     "report_id": payload["report_id"],
                     "batch": payload["batch"],
                     "gap_count": len(payload["gaps"]),
                     "total_shortfall": sum(g["shortfall"] for g in payload["gaps"]),
                     "gaps": payload["gaps"]})
    _w("discovery.json", {"schema_version": SCHEMA_VERSION,
                          "report_id": payload["report_id"],
                          "discovery": payload["discovery"]})
    _w("sources.json", {"schema_version": SCHEMA_VERSION,
                        "report_id": payload["report_id"],
                        "sources": payload["sources"]})

    md = _render_md(payload)
    p = os.path.join(bdir, "report.md")
    with open(p, "w", encoding="utf-8") as f:
        f.write(md)
    paths["report.md"] = p

    csv_path = os.path.join(bdir, "selection.csv")
    cols = ["product_key", "title", "platform", "subcategory_id", "selection_status",
            "selection_reason", "availability_status", "sourcing_status", "visual_score",
            "score_lower", "decision", "product_url", "sourcing_url", "observed_at"]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in payload["records"]:
            w.writerow({k: r.get(k) for k in cols})
    paths["selection.csv"] = csv_path
    return paths


def _render_md(p: dict) -> str:
    cov = p["tiers"]
    out = [f"# 选品清单 V2.1 — 批次 {p['batch'].get('batch_id')}", "",
           f"> {p['status_line']}", "",
           f"- 规则版本：`{p['rule_version']}`｜父批次：`{p['batch'].get('parent_batch_id') or '-'}`"
           f"｜批次类型：`{p['batch'].get('batch_kind') or 'LIVE'}`",
           f"- 状态：核心功能 {'已验收' if p['states']['implementation_ready'] else '未完成'}"
           f"｜来源实测接通 {'是' if p['states']['source_live_verified'] else '否'}"
           f"｜全品类选齐 {'是' if p['states']['selection_goal_met'] else '否'}", ""]

    out += ["## 一、三层覆盖（口径互不冒充）", "",
            "| 口径 | 件数 | 覆盖小类 | 达标小类 | 覆盖大类 | 0/1/2/3+ 分布 |",
            "|---|---:|---:|---:|---:|---|"]
    for key, label in (("raw", "搜到（原始采集）"), ("selected", "合格选款（正式）"),
                       ("purchase_ready", "可采购（货源已确认）")):
        blk = cov.get(key) or {}
        dist = (p["distribution"].get(key) or {})
        out.append(f"| {label} | {blk.get('count', 0)} | "
                   f"{blk.get('subcategories_covered', 0)} | "
                   f"{blk.get('subcategories_meeting_target', 0)} | "
                   f"{_pct(blk.get('major_coverage'))} | "
                   + "".join(f"{k}:{v} " for k, v in dist.items()) + "|")
    pend = cov.get("qualified_pending_availability") or {}
    res = cov.get("research_candidates") or {}
    out.append(f"| *待可售复核（不计 selected）* | {pend.get('count', 0)} | — | — | — | "
               + "".join(f"{k}:{v} " for k, v in
                         (p["distribution"].get("pending_availability") or {}).items()) + "|")
    out.append(f"| *研究候选（视觉 8–11 分）* | {res.get('count', 0)} | — | — | — | — |")
    out += ["", f"目标：每小类 {p['config']['target_per_subcategory']} 款，"
                f"共 {len(p['slots'])} 个已确认槽位；"
                f"视觉门槛 {p['config']['selection_min_visual']:.0f}/20。", ""]

    goal = p.get("goal") or {}
    out += ["## 二、大类 × 槽位矩阵", ""]
    by_major: dict = {}
    for s in p["slots"]:
        by_major.setdefault(s["major"], []).append(s)
    for major, rows in by_major.items():
        ms = (p.get("major_summary") or {}).get(major) or {}
        out.append(f"### {major}（{len(rows)} 槽位｜合格 {ms.get('selected', 0)}"
                   f"/{ms.get('required', 0)}｜达标槽位 {ms.get('slots_meeting', 0)}/{len(rows)}）")
        out.append("")
        out.append("| 小类 | 原始 | 合格 | 待复核 | 研究 | 可采购 | 缺 |")
        out.append("|---|---:|---:|---:|---:|---:|---:|")
        for r in rows:
            out.append(f"| {r['subcategory']} | {r['raw']} | {r['selected']} | "
                       f"{r['pending_availability']} | {r['research']} | "
                       f"{r['purchase_ready']} | {r['shortfall']} |")
        out.append("")

    out += ["## 三、缺口与下一动作", ""]
    if not p["gaps"]:
        out.append("（无缺口）")
    else:
        out.append(f"共 {len(p['gaps'])} 个小类未达标，合计缺 "
                   f"{sum(g['shortfall'] for g in p['gaps'])} 款。")
        out.append("")
        out.append("| 小类 | 缺 | 原始 | 待复核 | 已试词 | 原因 | 下一动作 |")
        out.append("|---|---:|---:|---:|---|---|---|")
        for g in p["gaps"][:60]:
            tried = "、".join(str(q) for q in (g.get("tried_queries") or [])[:3]) or "—"
            out.append(f"| {g['subcategory']} | {g['shortfall']} | {g['raw']} | "
                       f"{g['pending_availability']} | {tried} | "
                       f"{'、'.join(g.get('reasons') or [])} | {g['next_action']} |")
        out.append("")

    out += ["## 四、新小类探索", ""]
    d = p.get("discovery") or {}
    out.append(f"- 状态：`{d.get('status')}`"
               + (f"（{d.get('reason')}）" if d.get("reason") else ""))
    if d.get("proposals"):
        out.append(f"- 待确认候选 {len(d['proposals'])} 个："
                   + "、".join(str(c.get("word")) for c in d["proposals"][:20]))
    out.append(f"- 未确认前不改常规池：当前分母仍为 {len(p['slots'])} 个槽位")
    out.append("")

    out += ["## 五、来源状态", "",
            "| 来源 | 已实现 | 已授权 | 实测接通 | 能力缺口 |", "|---|---|---|---|---|"]
    for sid, s in (p.get("sources") or {}).items():
        out.append(f"| {sid} | {s.get('implementation_status', '-')} | "
                   f"{s.get('auth_status', '-')} | "
                   f"{'是' if s.get('live_verified') else '否'} | "
                   f"{'；'.join(s.get('capability_gaps') or []) or '—'} |")
    out += ["", "## 六、容量与预算", ""]
    cap = p.get("capacity") or {}
    if cap:
        out.append(f"- 视觉：目标 {cap.get('target_visual_evals', 0)} 次，"
                   f"可复用 {cap.get('reusable', 0)} 次，"
                   f"需新增 {cap.get('need_new', 0)} 次，"
                   f"剩余额度 {cap.get('remaining', 0)} 次，"
                   f"缺口 {cap.get('shortfall', 0)} 次")
    bud = p.get("budget") or {}
    if bud:
        out.append(f"- 请求账本：总量 {bud.get('total', 0)}，已用 {bud.get('used', 0)}，"
                   f"剩余 {bud.get('remaining', 0)}；分桶 "
                   f"{json.dumps(bud.get('buckets') or {}, ensure_ascii=False)}")
    out += ["", "---", "",
            "**口径声明**：`selected` 只算满足 PRD §5.2 的唯一款式（含 7 天内可售证据）；"
            "待可售复核与研究候选均不计入。有缺口时不得表述为「全品类选齐」。"]
    return "\n".join(out)
