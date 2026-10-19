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
        "freshness": freshness_summary(records, cfg),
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


def freshness_summary(records: list, cfg: dict) -> dict:
    """数据新鲜度双栏：**商品观测**与**可售证据**是两件事，不能用一个「今天跑过」掩盖。

    派生批次最容易踩的坑：今天重算口径 ⇒ 看起来像今天的批次，但商品标题/价格/图片
    其实是 8 天前采集的。这里把两者分别计时，超期就直说超期。
    """
    days = int(cfg.get("selection_observation_valid_days", 7) or 7)
    recs = records or []
    n = len(recs) or 1
    obs_fresh = sum(1 for r in recs if r.get("observation_fresh"))
    stamps = [str(r.get("observed_at"))[:10] for r in recs if r.get("observed_at")]
    avail_stamps = [str(r.get("availability_observed_at"))[:10]
                    for r in recs if r.get("availability_observed_at")]
    dist: dict = {}
    for r in recs:
        k = r.get("availability_status") or "UNKNOWN"
        dist[k] = dist.get(k, 0) + 1
    return {
        "valid_days": days,
        "records": len(recs),
        "product_observation": {
            "with_timestamp": len(stamps),
            "missing_timestamp": len(recs) - len(stamps),
            "fresh": obs_fresh,
            "stale_or_unknown": len(recs) - obs_fresh,
            "fresh_ratio": round(obs_fresh / n, 4),
            "oldest": min(stamps) if stamps else None,
            "newest": max(stamps) if stamps else None,
            "verdict": ("EMPTY" if not recs else
                        "FRESH" if obs_fresh == len(recs) else
                        "STALE" if obs_fresh == 0 else "PARTIAL_STALE"),
        },
        "availability_evidence": {
            "distribution": dist,
            "fresh_evidence": dist.get("AVAILABLE", 0),
            "newest": max(avail_stamps) if avail_stamps else None,
            "note": "可售证据按自身 captured_at 判新鲜；超期一律 STALE，不因本次重算而复活",
        },
        "note": ("商品观测超期不影响「款式是否合格」的判定，但价格/库存/链接可能已变；"
                 "上架前必须重新核验可售状态"),
    }


def latest_discovery_path(base_dir: str | None = None) -> str | None:
    """取最新一份品类发现产物（找不到返回 None，不编造「没有新小类」）。"""
    d = base_dir or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "data", "category-discovery")
    if not os.path.isdir(d):
        return None
    cands = sorted(f for f in os.listdir(d) if f.startswith("pending_categories_"))
    return os.path.join(d, cands[-1]) if cands else None


def generate_v21(batch_id: str, *, store=None, reg=None, cfg=None,
                 data_batch_id: str | None = None, discovery_path: str | None = None,
                 exemptions_path: str | None = None, batch_meta: dict | None = None,
                 health: dict | None = None, batches_root: str | None = None) -> dict:
    """一站式：评估 → 装配 → 落盘 7 份产物。**不覆盖任何其他批次**。

    `data_batch_id` 给定时按派生批次处理：数据读源批次，产物写本批次目录。
    """
    from .batch import analyze, _bd
    from .contract import capability_matrix
    from .registry import load_sources
    from .store import Store

    store = store or Store()
    bdir = _bd(batch_id, batches_root)
    bdir.create()
    if health is None:
        try:
            health = capability_matrix(load_sources())
        except Exception:  # noqa: BLE001 — 注册表缺失不阻断离线评估
            health = {}
    res = analyze(batch_id, store=store, reg=reg, cfg=cfg,
                  exemptions_path=exemptions_path, data_batch_id=data_batch_id,
                  batches_root=batches_root)
    cfg = cfg or res["cfg"]
    scope = res.get("scope") or {}
    records, coverage = res["records"], res["coverage_v21"]
    src = data_batch_id or batch_id
    if discovery_path is None:
        discovery_path = latest_discovery_path()
    meta = dict(batch_meta or {})
    meta.setdefault("batch_id", batch_id)
    meta.setdefault("majors", scope.get("majors"))
    disc = discovery_from_pending(discovery_path, records, scope)
    payload = build_v21_report(
        meta, records, coverage,
        discovery=disc,
        health=health, capacity=_capacity(records, scope, cfg),
        budget=store.budget_state_v21(batch_id, cfg), cfg=cfg,
        gaps=gap_details_from_tasks(store.list_tasks(src)))
    paths = write_v21_reports(bdir, payload)
    return {"batch_id": batch_id, "data_batch_id": src, "records": len(records),
            "coverage": coverage, "goal": coverage.get("goal"),
            "freshness": payload["freshness"], "capacity": payload["capacity"],
            "budget": payload["budget"], "discovery": disc, "paths": paths}


def _capacity(records: list, scope: dict, cfg: dict) -> dict:
    """视觉容量检查：先报差额，不暗自提高额度、不降门槛。"""
    from . import visual
    candidates = [{"product_key": r.get("product_key"),
                   "subcategory_id": r.get("subcategory_id"),
                   "visual_known": r.get("visual_score") is not None}
                  for r in (records or [])]
    return visual.estimate_capacity(scope or {}, candidates, ledger={}, cfg=cfg)


def _next_action(row: dict) -> str:
    if row["raw"] == 0:
        return "补词/换可用来源后重搜（当前该类无原始采集）"
    if row["pending_availability"] >= row["shortfall"]:
        return "复核这些款的可售状态（链接/官方详情），通过后即计入选款"
    if row["research"] > 0 and row["selected"] == 0:
        return "研究候选视觉分不足 12，需人工复核或换款"
    return "继续补页/别名补搜，或等来源授权后扩量"


# ---------------- 输入装配（T09）：把批次真实状态喂给报告 ----------------

def gap_details_from_tasks(tasks: list) -> dict:
    """逐小类的「已试词 / 已试来源 / 已翻页数 / 停止原因」，用于解释缺口而非猜缺口。"""
    out: dict = {}
    for t in tasks or []:
        sid = t.get("subcategory_id")
        if not sid:
            continue
        d = out.setdefault(sid, {"queries": [], "sources": [], "pages": 0, "reasons": []})
        q = (t.get("query") or "").strip()
        if q and q not in d["queries"]:
            d["queries"].append(q)
        src = t.get("source_id") or t.get("platform")
        if src and src not in d["sources"]:
            d["sources"].append(src)
        pg = t.get("pagination")
        if isinstance(pg, int):
            d["pages"] = max(d["pages"], pg)
        elif isinstance(pg, str) and pg.isdigit():
            d["pages"] = max(d["pages"], int(pg))
        code = t.get("error_code") or t.get("stop_reason")
        if code and code not in d["reasons"]:
            d["reasons"].append(str(code))
    return out


def observations_from_records(records: list) -> list:
    """从评估记录截取探索校验所需的观测快照（不额外发请求）。"""
    return [{"product_key": r.get("product_key"), "title": r.get("title"),
             "platform": r.get("platform"), "url": r.get("product_url"),
             "image_url": r.get("image_url"), "observed_at": r.get("observed_at")}
            for r in (records or [])]


def discovery_from_pending(path: str | None, records: list, scope: dict, *,
                           executed: bool = False, blocked_reason: str | None = None,
                           directions: list | None = None,
                           remaining_directions: int = 0) -> dict:
    """读品类发现产物 → 用**本批真实观测**复核供给，未达标不进候选池。

    历史 `supply_count` 是抽取阶段的口径，不能直接当作「不同商品身份数」；
    这里一律重算 distinct_products / distinct_styles / with_image。
    """
    from .discovery import discovery_summary, validate_discovery_proposal
    raw: dict = {}
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError):
            raw = {}
    obs = observations_from_records(records)
    props = []
    for cand in (raw.get("new_candidates") or []):
        v = validate_discovery_proposal(cand, obs, scope)
        v["extractor_reason"] = cand.get("reason")
        v["extractor_supply_count"] = cand.get("supply_count")
        props.append(v)
    if not (path and os.path.exists(path)):
        # 没有产物 ≠ 没有新小类；只能说没跑
        executed = executed and bool(raw)
    out = discovery_summary(props, executed=bool(executed or raw),
                            blocked_reason=blocked_reason,
                            directions=directions, remaining_directions=remaining_directions,
                            scope=scope)
    out["artifact_path"] = path or ""
    # 全部候选在本批观测里 0 命中 → 多半是「产物来自另一批语料」（例如本批标题以英文为主），
    # 这跟「市场没有供给」是两件事，必须显式说明，否则会被读成「没有新小类」
    if props and not out["pending_confirmation"] and all(
            p.get("distinct_products") == 0 for p in props):
        out["warning"] = ("候选词在本批观测标题中命中 0 件：该产物来自另一批语料，"
                          "需用当前来源重跑探索才能验证供给；本结论不代表市场无供给")
    return out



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
                         "freshness": payload.get("freshness"),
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

    fr = p.get("freshness") or {}
    if fr:
        po = fr.get("product_observation") or {}
        ae = fr.get("availability_evidence") or {}
        out += ["### 数据新鲜度（商品观测 ≠ 可售证据）", "",
                "| 项目 | 情况 |", "|---|---|",
                f"| 商品观测 | {po.get('fresh', 0)}/{fr.get('records', 0)} 件在 "
                f"{fr.get('valid_days')} 天内；最早 {po.get('oldest') or '-'}，"
                f"最新 {po.get('newest') or '-'}（{po.get('verdict')}） |",
                f"| 可售证据 | 有效 {ae.get('fresh_evidence', 0)} 件，"
                f"最新核验 {ae.get('newest') or '-'}；分布 "
                + "、".join(f"{k}:{v}" for k, v in (ae.get("distribution") or {}).items()) + " |",
                "", f"> {fr.get('note', '')}", ""]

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
    pend = d.get("pending_confirmation") or []
    insuff = d.get("insufficient") or []
    if d.get("proposals"):
        out.append(f"- 候选 {len(d['proposals'])} 个：**可提交确认 {len(pend)} 个**，"
                   f"证据不足 {len(insuff)} 个（门槛：≥5 件不同商品且 ≥5 个不同款式、有图）")
        if pend:
            out.append("  - 待确认：" + "、".join(str(c.get("word")) for c in pend[:20]))
        if insuff:
            out.append("  - 证据不足（不进候选池）："
                       + "、".join(str(c.get("word")) for c in insuff[:12])
                       + ("…" if len(insuff) > 12 else ""))
    if d.get("warning"):
        out.append(f"- ⚠️ {d['warning']}")
    if d.get("artifact_path"):
        out.append(f"- 证据来源：`{os.path.basename(str(d['artifact_path']))}`")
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
        out.append(f"- 视觉：目标 {cap.get('target_visual_evals', 0)} 次；"
                   f"已有视觉证据 {cap.get('reusable', 0)} 件（不占新额度）；"
                   f"仍需新评 {cap.get('need_new', 0)} 件；"
                   f"剩余额度 {cap.get('remaining', 0)} 次；"
                   f"缺口 {cap.get('shortfall', 0)} 次 → `{cap.get('verdict')}`")
        if cap.get("shortfall"):
            out.append(f"  - {cap.get('note')}（每小类先拨 "
                       f"{cap.get('fair_quota_per_sub', 0)} 次，超出部分留待追加预算或人工复核）")
    bud = p.get("budget") or {}
    if bud:
        out.append(f"- 请求账本：总量 {bud.get('total', 0)}，已用 {bud.get('used', 0)}，"
                   f"剩余 {bud.get('remaining', 0)}；分桶 "
                   f"{json.dumps(bud.get('buckets') or {}, ensure_ascii=False)}")
    out += ["", "---", "",
            "**口径声明**：`selected` 只算满足 PRD §5.2 的唯一款式（含 7 天内可售证据）；"
            "待可售复核与研究候选均不计入。有缺口时不得表述为「全品类选齐」。"]
    return "\n".join(out)
