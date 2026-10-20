# -*- coding: utf-8 -*-
"""全品类覆盖跑批：目标「52 个小类每个至少 1 件合格」。

与试点脚本的关系
----------------
复用 `scripts/pilot_no_shopme.py` 的采集/详情/视觉/判定函数（通过 importlib 载入，
不改动试点产物），只补三件它没有的东西：

1. **52 小类的搜索词**（`v2/search_keywords.py`），试点只有 10 个词；
2. **两种数据来源**：`existing` = 直接复用已有 1199 条搜索观测（零搜索成本），
   `search` = 用词表现抓；
3. **逐类「有没有 1 件」的判定**，以及额度耗尽时明确标 `DEFERRED`，
   **绝不把「没跑」写成「没有货」**。

用法
----
    python scripts/full_coverage.py --plan                     # 只出计划与成本估算
    python scripts/full_coverage.py --tag p1 --source existing --budget 100 --per-sub 12

产物（`data/` 已被 gitignore）：
    data/full_coverage/work/{tag}/{小类}.json     逐类结果（断点续跑用）
    data/full_coverage/reports/{tag}/coverage.md  报告
    data/full_coverage/reports/{tag}/coverage.csv 逐类汇总
"""
from __future__ import annotations

import argparse
import csv
import glob
import importlib.util
import json
import os
import sys
import time
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, os.path.join(BASE_DIR, "skills", "product-scorecard", "scripts"))

from v2 import config_v2, selection, taxonomy  # noqa: E402
from v2 import search_keywords as skw  # noqa: E402
from v2.categories import load_registry  # noqa: E402
from v2.store import Store  # noqa: E402

import visual_assess  # noqa: E402  (skills/product-scorecard/scripts 已在 sys.path)

ROOT = os.path.join(BASE_DIR, "data", "full_coverage")
# 已有搜索观测（试点第三轮 full10 的原始返回），复用时不产生搜索请求
EXISTING_RAW_DIR = os.path.join(BASE_DIR, "data", "pilot_no_shopme", "raw", "full10")

# 逐类状态（互斥，用于汇总「52 类里有多少已经至少有 1 件」）
ST_OK = "OK_GE1"                  # A 级：至少 1 件「归属确定」的合格款
ST_OK_AMB = "OK_AMBIGUOUS"        # 有合格款，但全部标题还能归到别的小类（不算达标）
ST_PENDING = "PENDING_AVAIL"      # 视觉过线但缺可售证据（备选，一步可复核）
ST_RESEARCH = "RESEARCH_ONLY"     # 视觉 8–11（备选，需人工看图）
ST_LOW_VISUAL = "LOW_VISUAL"      # 评了，但全部 <8
ST_NO_VISUAL = "NO_VISUAL"        # 该评没评上（额度/下载失败）
ST_NO_CANDIDATE = "NO_CANDIDATE"  # 采到 0 条符合本小类的
ST_DEFERRED = "DEFERRED"          # 本批额度不够，未处理

ST_CN = {
    ST_OK: "A级合格",
    ST_OK_AMB: "A-·归属存疑",
    ST_PENDING: "备选·缺可售",
    ST_RESEARCH: "备选·视觉8-11",
    ST_LOW_VISUAL: "视觉全低",
    ST_NO_VISUAL: "未评上",
    ST_NO_CANDIDATE: "无候选",
    ST_DEFERRED: "额度不足未跑",
}


def _load_pilot():
    """载入试点脚本以复用其函数；不改其文件，只覆盖模块级参数。"""
    path = os.path.join(BASE_DIR, "scripts", "pilot_no_shopme.py")
    spec = importlib.util.spec_from_file_location("pilot_reuse", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PILOT = _load_pilot()


def pool_subs() -> list[tuple[str, str]]:
    """[(大类, 小类)]，顺序按品类池。"""
    path = os.path.join(BASE_DIR, "data", "category_pool.json")
    with open(path, encoding="utf-8") as f:
        pool = json.load(f)
    return [(major, sub) for major, subs in pool["confirmed"].items() for sub in subs]


def load_existing(sub: str) -> list[dict]:
    """从已有搜索观测里筛出属于该小类的候选（不加一次搜索请求）。"""
    seen: dict = {}
    for path in sorted(glob.glob(os.path.join(EXISTING_RAW_DIR, "*.json"))):
        if "detail" in os.path.basename(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        for it in payload.get("items") or []:
            seen.setdefault(it["product_id"], it)
    return _filter_candidates(seen.values(), sub)


def _filter_candidates(items, sub: str) -> list[dict]:
    """与试点 collect_sub 同一套闸门：品类命中、非服装、非明确女款、有图。"""
    out = []
    for it in items:
        sid, _ = taxonomy.classify_subcategory(it.get("title") or "")
        if taxonomy.is_apparel(it.get("title") or ""):
            continue
        if sid != sub:
            continue
        female_only, needs_review = PILOT.audience_flags(it.get("title") or "")
        if female_only:
            continue
        if not it.get("image_url"):
            continue
        it = dict(it)
        it["audience_needs_review"] = needs_review
        out.append(it)
    return out


def search_now(sub: str, tag: str) -> tuple[list[dict], list[dict]]:
    """现抓（按词表）。返回 (候选, 查询记录)。"""
    session = PILOT.yiwugo.new_session()
    col = PILOT.collect_sub(session, sub, skw.keywords_for(sub))
    return col["matched"], col["queries"]


def prewarm(cands: list, *, interval: float = 0.25, rounds: int = 2) -> dict:
    """把候选图限速落到本地缓存，评估阶段只读本地文件。

    2026-10-19 实测：义乌购图片 CDN 对突发下载返回 403（几分钟自愈）。若边评估边下载，
    撞上限流那一批会被记成「视觉缺失」，在报告里看起来像「设计不达标」——结论就错了。
    这里前置下载并限速，失败再补轮，把「下载问题」与「评分问题」彻底分开。
    """
    cache = visual_assess.image_cache_dir()
    seen, urls = set(), []
    for it in cands:
        u = it.get("image_url")
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
    ok, failed = 0, list(urls)
    for _ in range(max(1, rounds)):
        if not failed:
            break
        still = []
        for u in failed:
            try:
                visual_assess.localize_image(u, cache_dir=cache)
                ok += 1
            except Exception:  # noqa: BLE001  # 任何下载问题都不该中断整批
                still.append(u)
            if interval:
                time.sleep(interval)
        failed = still
    return {"total": len(urls), "cached": ok, "failed": len(failed)}


def ambiguous_count(products: list) -> int:
    """标题同时命中 ≥2 个**具体款式词**的件数（通用词不算竞争类）。"""
    n = 0
    for p in products or []:
        if len(taxonomy.matched_specific_subcategories(p.get("title") or "")) > 1:
            n += 1
    return n


def evidence_stats(selected: list, sub: str) -> dict:
    """合格款的证据强度分布：硬证据 / 歧义 / 只靠通用词。"""
    stats = {"solid": 0, "ambiguous": 0, "generic_only": 0}
    for p in selected or []:
        q = taxonomy.evidence_quality(p.get("title") or "", sub)
        if q == taxonomy.EV_SOLID:
            stats["solid"] += 1
        elif q == taxonomy.EV_AMBIGUOUS:
            stats["ambiguous"] += 1
        elif q == taxonomy.EV_GENERIC_ONLY:
            stats["generic_only"] += 1
    return stats


def accumulate_used(rows: list) -> int:
    """一批结果已消耗的视觉件数（额度用量的唯一来源）。

    续跑时必须靠它继承已用量：否则同一 tag 断点重跑会重新领满 100 件，
    实际消耗变成 2 倍，且报告里的 `visual_used` 与真实调用对不上。
    """
    total = 0
    for r in rows or []:
        try:
            total += int((r or {}).get("visual_used") or 0)
        except (TypeError, ValueError):
            continue
    return total


def classify_sub_result(res: dict, cfg: dict, evidence: dict | None = None) -> tuple[str, str]:
    """把一个 evaluate_sub 的结果归到一个状态，并给出人话原因。

    `evidence` 是合格款的证据强度分布（见 `evidence_stats`）。
    实测教训（2026-10-20）：棒球帽唯一「合格」款标题是「画家帽…贝雷帽」，
    只靠通用词「帽子」命中的件也不算定性证据 —— 按它们宣布达标就是虚报覆盖。
    """
    f = res["funnel"]
    rows = res["products"]
    if f["selected"] >= 1:
        ev = evidence or {"solid": f["selected"], "ambiguous": 0, "generic_only": 0}
        if ev.get("solid", 0) >= 1:
            return ST_OK, (f"合格 {f['selected']} 款"
                           f"（归属确定 {ev['solid']} 款）")
        parts = []
        if ev.get("ambiguous"):
            parts.append(f"款式堆词 {ev['ambiguous']} 款")
        if ev.get("generic_only"):
            parts.append(f"仅通用词命中 {ev['generic_only']} 款")
        return ST_OK_AMB, (f"合格 {f['selected']} 款但都不是定性证据（"
                           + "、".join(parts) + "），需人工确认归属")
    if f["visual_in_budget"] == 0:
        return ST_NO_VISUAL, "所有候选都未进入视觉额度或图片下载失败"
    if f["pending_availability"] >= 1:
        return ST_PENDING, f"视觉过线 {f['pending_availability']} 件但缺可售证据"
    if f["research_only"] >= 1:
        lo = cfg.get("research_min_visual", 8)
        return ST_RESEARCH, f"有 {f['research_only']} 件落在 {lo}–11 分"
    scored = [r.get("visual_score") for r in rows if r.get("visual_score") is not None]
    top = max(scored) if scored else None
    return ST_LOW_VISUAL, (f"视觉最高 {top} 分" if top is not None else "无有效视觉分")


def run_one(sub: str, major: str, *, source: str, per_sub: int, budget_left: int,
            cfg: dict, store, reg, tag: str, do_prewarm: bool = True) -> dict:
    t0 = time.time()
    queries: list = []
    if source == "existing":
        cands = load_existing(sub)
        raw_unique = len(cands)
    else:
        cands, queries = search_now(sub, tag)
        raw_unique = len(cands)

    if not cands:
        return {"sub": sub, "major": major, "source": source, "status": ST_NO_CANDIDATE,
                "reason": "该小类采集到 0 条符合品类的商品（可能搜索词未带出，不等于无货）",
                "funnel": {}, "selected": [], "products": [], "queries": queries,
                "elapsed": round(time.time() - t0, 1), "candidates": 0}

    # 与试点同序：优先带图、标题短（更像单品而非堆词）
    cands = sorted(cands, key=lambda x: (0 if x.get("image_url") else 1,
                                         len(x.get("title") or "")))
    warm = {"total": 0, "cached": 0, "failed": 0}
    if do_prewarm:
        warm = prewarm(cands[:max(1, per_sub)])
        print(f"  图片预热 {warm['cached']}/{warm['total']}，失败 {warm['failed']}",
              flush=True)
    res = PILOT.evaluate_sub(sub, cands, cfg, store, reg,
                             visual_budget_left=budget_left)
    res["funnel"]["raw_unique"] = raw_unique
    used = res["funnel"]["visual_in_budget"]
    ev = evidence_stats(res["selected"], sub)
    status, reason = classify_sub_result(res, cfg, evidence=ev)
    return {"sub": sub, "major": major, "source": source, "status": status,
            "reason": reason, "funnel": res["funnel"], "selected": res["selected"],
            "products": res["products"], "queries": queries, "candidates": raw_unique,
            "visual_used": used, "prewarm": warm,
            "ambiguous": ambiguous_count(res["products"]),
            "evidence": ev,
            "elapsed": round(time.time() - t0, 1)}


def plan(per_sub: int, repeats: int, only: set[str] | None, source: str) -> list[dict]:
    """出计划：每类走哪条来源、能供多少件、预估成本。"""
    out = []
    for major, sub in pool_subs():
        if only and sub not in only:
            continue
        have = len(load_existing(sub)) if source in ("auto", "existing") else 0
        if source == "existing":
            src = "existing"
        elif source == "search":
            src = "search"
        else:
            # auto：已有 ≥ per_sub 条就直接复用，否则现抓
            src = "existing" if have >= per_sub else "search"
        n_items = min(per_sub, have) if src == "existing" else per_sub
        out.append({"major": major, "sub": sub, "source": src, "have": have,
                    "items": n_items, "calls": n_items * max(1, repeats)})
    return out


def reclassify(tag: str, cfg: dict) -> list[dict]:
    """只按已存结果重算状态，不调用模型也不发请求。

    用途：判据变更（例如新增「归属确定才算达标」）后修正历史批次，
    避免为了改一个判定再花几百次视觉调用。
    """
    work_dir = os.path.join(ROOT, "work", tag)
    rows = []
    for path in sorted(glob.glob(os.path.join(work_dir, "*.json"))):
        with open(path, encoding="utf-8") as f:
            row = json.load(f)
        if row.get("status") == ST_DEFERRED:
            rows.append(row)
            continue
        funnel = row.get("funnel") or {}
        for k in ("selected", "visual_in_budget", "pending_availability",
                  "research_only", "visual_pass_12"):
            funnel.setdefault(k, 0)
        products = row.get("products") or []
        selected = row.get("selected") or []
        ev = evidence_stats(selected, row.get("sub") or os.path.splitext(
            os.path.basename(path))[0])
        row["funnel"] = funnel
        row["ambiguous"] = ambiguous_count(products)
        row["evidence"] = ev
        row["status"], row["reason"] = classify_sub_result(
            {"funnel": funnel, "selected": selected, "products": products},
            cfg, evidence=ev)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(row, f, ensure_ascii=False, indent=2)
        rows.append(row)
    return rows


def render_report(rows: list[dict], meta: dict) -> str:
    L = []
    A = [r for r in rows if r["status"] == ST_OK]
    A2 = [r for r in rows if r["status"] == ST_OK_AMB]
    B = [r for r in rows if r["status"] in (ST_PENDING, ST_RESEARCH)] + A2
    Z = [r for r in rows if r["status"] in (ST_LOW_VISUAL, ST_NO_VISUAL, ST_NO_CANDIDATE)]
    D = [r for r in rows if r["status"] == ST_DEFERRED]
    L.append(f"# 全品类覆盖跑批（{meta['tag']}）")
    L.append("")
    L.append(f"- 品类池 **{meta['pool_total']} 小类**；本批处理 **{len(rows)}** 类"
             f"（未处理 {meta['pool_total'] - len(rows)} 类）")
    L.append(f"- **A 级（至少 1 款归属确定的合格款）{len(A)} 类**；"
             f"A- 归属存疑 **{len(A2)} 类**；B 级（缺可售证据 / 视觉 8–11）"
             f"**{len(B) - len(A2)} 类**；无 A/B **{len(Z)} 类**；额度不足未跑 **{len(D)} 类**")
    L.append(f"- 参数：每类 {meta['per_sub']} 件、每件评 {meta['repeats']} 次、"
             f"本批视觉额度 {meta['budget']} 件（实际用 {meta['visual_used']}）")
    L.append(f"- 耗时 {meta['elapsed']} 秒；来源："
             f"existing {sum(1 for r in rows if r['source'] == 'existing')} 类、"
             f"search {sum(1 for r in rows if r['source'] == 'search')} 类")
    warm_t = sum((r.get("prewarm") or {}).get("total", 0) for r in rows)
    warm_ok = sum((r.get("prewarm") or {}).get("cached", 0) for r in rows)
    amb = sum(int(r.get("ambiguous") or 0) for r in rows)
    if warm_t:
        L.append(f"- 图片预热 **{warm_ok}/{warm_t}** 张落本地缓存"
                 "（先下载再评分，避免把 CDN 限流记成「视觉不达标」）")
    if amb:
        L.append(f"- 标题命中 ≥2 个小类（款式堆词）**{amb} 件**：这些件只能算「可能属于」，"
                 "不足以单独证明某类有货，A 级明细里逐件标注")
    L.append("")
    L.append("> **未跑 ≠ 没有货**。`DEFERRED` 是额度用完，`NO_CANDIDATE` 是搜索词没带出来；"
             "两者都不构成「该小类无供给」的结论。")
    L.append("> **B 级不等于合格**：`PENDING_AVAIL` 缺的是可售证据，`RESEARCH_ONLY` 视觉没到 12 分。")
    L.append("")
    L.append("## 逐类结果")
    L.append("")
    L.append("| 大类 | 小类 | 来源 | 候选 | 详情 | 视觉评上 | 过12分 | 合格 | 备选 | 状态 | 说明 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        f = r.get("funnel") or {}
        alt = ""
        if r["status"] == ST_PENDING:
            alt = str(f.get("pending_availability") or "")
        elif r["status"] == ST_RESEARCH:
            alt = str(f.get("research_only") or "")
        L.append(f"| {r['major']} | {r['sub']} | {r['source']} | {r.get('candidates', 0)} | "
                 f"{f.get('detail_checked', 0)} | {f.get('visual_ok', 0)} | "
                 f"{f.get('visual_pass_12', 0)} | {f.get('selected', 0)} | {alt} | "
                 f"{ST_CN.get(r['status'], r['status'])} | {r['reason']} |")
    L.append("")
    if A:
        L.append("## A 级明细（可直接进名单）")
        L.append("")
        L.append("| 小类 | 视觉 | 报价 | 起订 | 库存档 | 商品 | 链接 | 归属 |")
        L.append("|---|---|---|---|---|---|---|---|")
        for r in A:
            for p in r["selected"]:
                price = (f"¥{p['price_low']}" if p.get("price_high") in (None, p.get("price_low"))
                         else f"¥{p['price_low']}–{p['price_high']}")
                q = taxonomy.evidence_quality(p.get("title") or "", r["sub"])
                if q == taxonomy.EV_SOLID:
                    belong = "确定"
                elif q == taxonomy.EV_AMBIGUOUS:
                    others = [s for s in taxonomy.matched_specific_subcategories(
                        p.get("title") or "") if s != r["sub"]]
                    belong = f"⚠️ 也像{'/'.join(others) or '别类'}"
                else:
                    belong = "⚠️ 仅通用词命中"
                L.append(f"| {r['sub']} | {p['visual_score']:.0f} | {price} | "
                         f"{p['start_num'] or '—'} | {p.get('availability_tier') or '—'} | "
                         f"{p['title'][:40]} | [详情]({p['product_url']}) | {belong} |")
        L.append("")
    if B:
        L.append("## B 级清单（需一步人工确认，不算合格）")
        L.append("")
        L.append("| 小类 | 类型 | 件数 | 说明 |")
        L.append("|---|---|---|---|")
        for r in B:
            L.append(f"| {r['sub']} | {ST_CN[r['status']]} | "
                     f"{(r.get('funnel') or {}).get('pending_availability') or (r.get('funnel') or {}).get('research_only') or 0} | "
                     f"{r['reason']} |")
        L.append("")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description="全品类覆盖跑批（52 小类各求至少 1 件）")
    ap.add_argument("--tag", default="", help="本批标记，决定产物目录")
    ap.add_argument("--plan", action="store_true", help="只出计划与成本估算")
    ap.add_argument("--subs", default="", help="只跑指定小类，逗号分隔")
    ap.add_argument("--source", choices=("auto", "existing", "search"), default="auto")
    ap.add_argument("--per-sub", type=int, default=12, help="每类详情/视觉件数上限")
    ap.add_argument("--budget", type=int, default=0, help="本批视觉件额度（0=读配置）")
    ap.add_argument("--repeats", type=int, default=3, help="每件视觉评估次数（取中位）")
    ap.add_argument("--resume", action="store_true", help="跳过已有结果的小类")
    ap.add_argument("--no-prewarm", action="store_true",
                    help="跳过图片预热（默认先限速下载，避免 403 被记成视觉不达标）")
    ap.add_argument("--reclassify", action="store_true",
                    help="只按已存结果重算状态（不调模型、不发请求），用于判据变更后修正历史批次")
    args = ap.parse_args()

    only = {s.strip() for s in args.subs.split(",") if s.strip()}
    cfg = config_v2.v2_config()
    budget = args.budget or int(cfg.get("visual_call_limit", 100))

    if args.plan:
        plan_rows = plan(args.per_sub, args.repeats, only, args.source)
        by_src: dict = {}
        for p in plan_rows:
            by_src.setdefault(p["source"], []).append(p)
        print(f"小类 {len(plan_rows)} 个；每类 {args.per_sub} 件；每件评 {args.repeats} 次")
        for src, items in by_src.items():
            need = sum(i["items"] for i in items)
            print(f"  来源 {src:8}：{len(items):2} 类，需 {need:3} 件，"
                  f"{need * max(1, args.repeats):4} 次视觉调用")
        total_items = sum(p["items"] for p in plan_rows)
        total_calls = sum(p["calls"] for p in plan_rows)
        batches = -(-total_items // budget)
        print(f"合计 {total_items} 件 / {total_calls} 次调用；按 {budget} 件/批需 "
              f"**{batches} 批**；按实测 18 秒/次估算约 "
              f"{total_calls * 18 / 3600:.1f} 小时（不含详情与搜索）")
        print("\n各小类：")
        for p in plan_rows:
            print(f"  {p['major']:5} {p['sub']:6} 来源={p['source']:8} "
                  f"已有={p['have']:3} 取={p['items']:2}")
        return 0

    if not args.tag:
        print("跑批必须给 --tag（产物按标记隔离，避免互相覆盖）", file=sys.stderr)
        return 2

    if args.reclassify:
        rows = reclassify(args.tag, cfg)
        report_dir = os.path.join(ROOT, "reports", args.tag)
        os.makedirs(report_dir, exist_ok=True)
        old = {}
        meta_path = os.path.join(report_dir, "coverage.json")
        if os.path.exists(meta_path):
            with open(meta_path, encoding="utf-8") as f:
                old = (json.load(f) or {}).get("meta") or {}
        meta = {"tag": args.tag, "pool_total": len(pool_subs()),
                "per_sub": old.get("per_sub", args.per_sub),
                "repeats": old.get("repeats", args.repeats),
                "budget": old.get("budget", budget),
                "visual_used": accumulate_used(rows),
                "elapsed": old.get("elapsed", 0),
                "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "config_hash": config_v2.config_hash(cfg)}
        md = render_report(rows, meta)
        with open(os.path.join(report_dir, "coverage.md"), "w", encoding="utf-8") as f:
            f.write(md)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"meta": meta, "rows": rows}, f, ensure_ascii=False, indent=2)
        print(md)
        print(f"\n重算完成（未调用模型）：{len(rows)} 类")
        return 0

    work_dir = os.path.join(ROOT, "work", args.tag)
    report_dir = os.path.join(ROOT, "reports", args.tag)
    db_dir = os.path.join(ROOT, "db")
    for d in (work_dir, report_dir, db_dir, os.path.join(ROOT, "raw", args.tag)):
        os.makedirs(d, exist_ok=True)

    # 复用试点函数，但产物与参数独立
    PILOT.RAW_DIR = os.path.join(ROOT, "raw", args.tag)
    PILOT.MAX_DETAIL_PER_SUB = args.per_sub
    PILOT.MAX_VISUAL_PER_SUB = args.per_sub
    PILOT.VISUAL_REPEATS = max(1, args.repeats)
    PILOT.BATCH_ID = f"FULL_COVERAGE_{args.tag}"
    PILOT.VISUAL_STATS.update({"items": 0, "attempts": 0, "recovered": 0})

    store = Store(os.path.join(db_dir, f"coverage_{args.tag}.db"))
    reg = load_registry()
    targets = [(m, s) for m, s in pool_subs() if not only or s in only]

    started = time.time()
    rows = []
    for major, sub in targets:
        out_path = os.path.join(work_dir, f"{sub}.json")
        if args.resume and os.path.exists(out_path):
            with open(out_path, encoding="utf-8") as f:
                rows.append(json.load(f))
            continue
        # 额度用量的唯一来源是 rows 本身：续跑、跳类都不会重复领满
        visual_used = accumulate_used(rows)
        left = budget - visual_used
        if left <= 0:
            row = {"sub": sub, "major": major, "source": "—", "status": ST_DEFERRED,
                   "reason": f"本批 {budget} 件视觉额度已用完，留到下一批",
                   "funnel": {}, "selected": [], "products": [], "queries": [],
                   "candidates": 0, "visual_used": 0}
        else:
            src = args.source
            if src == "auto":
                src = "existing" if len(load_existing(sub)) >= args.per_sub else "search"
            print(f"=== {major}/{sub}（来源 {src}）===", flush=True)
            row = run_one(sub, major, source=src, per_sub=args.per_sub,
                          budget_left=left, cfg=cfg, store=store, reg=reg,
                          tag=args.tag, do_prewarm=not args.no_prewarm)
            print(f"  -> {row['status']} {row['reason']}（{row['elapsed']}s）", flush=True)
        rows.append(row)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(row, f, ensure_ascii=False, indent=2)

    visual_used = accumulate_used(rows)

    meta = {
        "tag": args.tag, "pool_total": len(pool_subs()), "per_sub": args.per_sub,
        "repeats": args.repeats, "budget": budget, "visual_used": visual_used,
        "elapsed": round(time.time() - started, 1),
        "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "config_hash": config_v2.config_hash(cfg),
    }
    md = render_report(rows, meta)
    with open(os.path.join(report_dir, "coverage.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(report_dir, "coverage.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "rows": rows}, f, ensure_ascii=False, indent=2)
    with open(os.path.join(report_dir, "coverage.csv"), "w", encoding="utf-8-sig",
              newline="") as f:
        w = csv.writer(f)
        w.writerow(["major", "sub", "source", "status", "candidates", "detail",
                    "visual_ok", "pass12", "selected", "pending", "research", "reason"])
        for r in rows:
            fn = r.get("funnel") or {}
            w.writerow([r["major"], r["sub"], r["source"], r["status"],
                        r.get("candidates", 0), fn.get("detail_checked", 0),
                        fn.get("visual_ok", 0), fn.get("visual_pass_12", 0),
                        fn.get("selected", 0), fn.get("pending_availability", 0),
                        fn.get("research_only", 0), r["reason"]])
    print(md)
    print(f"\n报告：{os.path.relpath(os.path.join(report_dir, 'coverage.md'), BASE_DIR)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
