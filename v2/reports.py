# -*- coding: utf-8 -*-
"""报告与快照（PRD FR-06 §10）。

三份清单（必须输出）：
  推荐清单   BUY/STRONG_BUY；保留正式推荐门禁；门禁未过仍可生成标「草稿」的候选摘要
  待验证清单 VERIFY；任何批次都可生成
  覆盖缺口清单 任何批次都必须生成，不可因无推荐而隐藏

另有来源健康表、PASS 原因统计、预算消耗、数据时点、版本。
完整 JSON 含全部商品（**不得**沿用 Top15 截断）；Markdown 摘要可分组限展示。

报告快照保存「编号 → product_key → 数据库旧 ID → assessment_version」映射，
审批引用该快照；重新评分不得让旧报告的「第 3 个」变成另一商品。
"""
from __future__ import annotations

import json
import os
import re
import uuid


def shopme_page_url(product_key: str) -> str:
    """商品在 Shopme 站内的稳定落地页（核对索引信息的辅助入口）。

    注意（2026-10-19 店主实测更正）：搜索接口给 `item.taobao.com`、详情接口给
    `detail.tmall.com`，**同一 id 两个域名打开是同一个页面**，域名差异并不导致
    「已下架」。此前的「域名错配」假设已被证伪——链接打不开只有一个原因：
    商品本身下架 / Shopme 索引已过期。本落地页仅用于核对平台侧的索引信息。
    """
    m = re.match(r"^(taobao|tmall|xhs):([0-9a-zA-Z]+)$", str(product_key or ""))
    if not m:
        return ""
    plat = "xhs" if m.group(1) == "xhs" else "taobao"
    return f"https://shopmeagent.com/product/{plat}/{m.group(2)}"

from .normalize import now_iso
from .schemas import (DECISION_BUY, DECISION_PASS, DECISION_STRONG_BUY, DECISION_VERIFY)

KIND_ALL = "all"
KIND_RECOMMENDED = "recommended"
KIND_VERIFICATION = "verification"
KIND_COVERAGE = "coverage"


def check_formal_gate(coverage: dict, exemptions: list, batch_id: str) -> tuple[bool, list]:
    """正式推荐门禁：**选款**须覆盖全部大类，或该大类有**本轮**用户确认豁免。

    2026-10-19 修正（恢复方案 §5.1）：此前取 `coverage["uncovered_majors"]`，
    那是**原始采集**的大类覆盖——搜到 10 大类就判门禁通过，而最终选款只有 5 大类。
    现在只认 `coverage["selection"]`（SELECTED 商品重算的大类覆盖）。
    缺 `selection` 时按**不通过**处理，避免旧调用方悄悄拿到「全覆盖」。

    豁免必须绑定 batch_id、具体大类、用户确认记录、理由和时间；上轮豁免不得自动继承。
    """
    reasons = []
    # V2.1：`selection_v21` 按款式簇去重、含可售证据门槛，是权威口径；
    # 没有它时回退旧的 selection（记录级），并在原因里标注口径。
    sel = coverage.get("selection_v21") or coverage.get("selection")
    if not isinstance(sel, dict):
        return False, ["缺少选款覆盖（selection）数据，无法确认是否覆盖全部大类"]
    uncovered = list(sel.get("uncovered_majors") or [])
    if not uncovered:
        return True, []
    exempt_majors = {}
    for e in (exemptions or []):
        if e.get("batch_id") != batch_id:
            continue
        if not (e.get("reason") and e.get("confirmed_by") and e.get("confirmed_at")):
            continue
        exempt_majors[e.get("major_id")] = e
    still = [m for m in uncovered if m not in exempt_majors]
    for m in uncovered:
        if m in exempt_majors:
            reasons.append(f"大类「{m}」缺选款但已获本轮店主确认豁免"
                           f"（{exempt_majors[m].get('confirmed_by')}，"
                           f"{exempt_majors[m].get('confirmed_at')}）：{exempt_majors[m].get('reason')}")
    for m in still:
        reasons.append(f"大类「{m}」无合格选款且无本轮豁免")
    return (len(still) == 0), reasons


def load_exemptions(path: str) -> list:
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("exemptions", data if isinstance(data, list) else [])
    return []


def assign_numbers(records: list) -> list:
    """按（决策优先级、score_lower 降序、product_key）稳定编号。"""
    rank = {DECISION_STRONG_BUY: 0, DECISION_BUY: 1, DECISION_VERIFY: 2, DECISION_PASS: 3}
    ordered = sorted(records, key=lambda r: (rank.get(r.get("decision"), 9),
                                             -float(r.get("score_lower") or 0),
                                             str(r.get("product_key") or "")))
    for i, r in enumerate(ordered, start=1):
        r["report_number"] = i
    return ordered


def _pass_summary(records: list) -> dict:
    out = {}
    for r in records:
        if r.get("decision") != DECISION_PASS:
            continue
        reason = r.get("decision_reason") or "未说明"
        key = reason.split("：")[0]
        out.setdefault(key, {"count": 0, "examples": []})
        out[key]["count"] += 1
        if len(out[key]["examples"]) < 3:
            out[key]["examples"].append({"report_number": r.get("report_number"),
                                         "name": r.get("title", "")[:40]})
    return out


def build(batch_id: str, *, records: list, coverage: dict, tasks: list, cfg: dict,
          exemptions: list | None = None, source_health: dict | None = None,
          data_timepoints: list | None = None, gap_reasons: dict | None = None,
          batch_manifest: dict | None = None, extra: dict | None = None) -> dict:
    """生成三清单 + 完整 JSON + 快照（纯数据，落盘由 caller 处理）。"""
    numbered = assign_numbers(records)
    recommended = [r for r in numbered if r.get("decision") in (DECISION_BUY, DECISION_STRONG_BUY)]
    verification = [r for r in numbered if r.get("decision") == DECISION_VERIFY]
    passed = [r for r in numbered if r.get("decision") == DECISION_PASS]

    gate_ok, gate_reasons = check_formal_gate(coverage, exemptions or [], batch_id)
    report_id = f"R-{batch_id}-{uuid.uuid4().hex[:6]}"

    snapshot = {
        "report_id": report_id, "batch_id": batch_id, "created_at": now_iso(),
        "gate_passed": gate_ok, "gate_reasons": gate_reasons,
        "mapping": [{"report_number": r["report_number"], "product_key": r.get("product_key"),
                     "legacy_product_id": r.get("legacy_product_id"),
                     "assessment_version": r.get("assessment_version", 1),
                     "decision": r.get("decision"), "score_lower": r.get("score_lower"),
                     "score_upper": r.get("score_upper")} for r in numbered],
    }
    summary = {
        "batch_id": batch_id, "report_id": report_id, "created_at": now_iso(),
        "formal_gate_passed": gate_ok, "formal_gate_reasons": gate_reasons,
        "counts": {"total": len(numbered), "recommended": len(recommended),
                   "verification": len(verification), "pass": len(passed)},
        "coverage": coverage,
        "gap_reasons": gap_reasons or {},
        "coverage_gaps": coverage.get("depth_shortfall", {}),
        "source_health": source_health or {},
        "pass_summary": _pass_summary(numbered),
        "budget": (batch_manifest or {}).get("budget") or {},
        "data_timepoints": sorted(set(data_timepoints or []))[:50],
        "versions": {"schema_version": "2.0", "report_format": "v2"},
        "products": numbered,            # 完整商品，不做 Top15 截断
    }
    if extra:
        summary.update(extra)
    # 快照自带完整 summary（含全部商品）：report/publish/review 都只读快照，
    # 保证「用户看到的编号」与「审核落到哪个商品」来自同一份不可变数据。
    snapshot["summary"] = summary
    return {"summary": summary, "snapshot": snapshot, "recommended": recommended,
            "verification": verification, "pass": passed, "gate_passed": gate_ok,
            "gate_reasons": gate_reasons, "report_id": report_id}


# ---------- Markdown ----------

def _fmt_bands(r: dict) -> str:
    lo, up = r.get("score_lower"), r.get("score_upper")
    if lo is None:
        return "-"
    if lo == up:
        return f"{lo:.0f}"
    return f"{lo:.0f}–{up:.0f}"


def render_recommended(res: dict, *, batch_id: str, limit: int = 60) -> str:
    cov = res["summary"].get("coverage") or {}
    pr = cov.get("purchase_ready") or {}
    sel = cov.get("selection") or {}
    out = [f"# 可采购清单 — 批次 {batch_id}", ""]
    out.append(f"> 本清单 = **选款合格 + 货源已核验**（采购就绪）。"
               f"当前 {len(res['recommended'])} 件，覆盖 "
               f"{len(pr.get('covered_majors') or [])} 个大类、"
               f"{pr.get('subcategories_covered') or 0} 个小类。")
    if sel.get("count"):
        out.append(f"> 只想要「看得全」的选款清单，请看同目录的 `selection.md`"
                   f"（合格选款 {sel.get('count')} 件，覆盖 "
                   f"{len(sel.get('covered_majors') or [])} 个大类、"
                   f"{sel.get('subcategories_covered')} 个小类，不要求先有货源）。")
    out.append("")
    if not res["gate_passed"]:
        out += ["> ⚠️ **选款覆盖门禁未通过**：以下为「草稿」候选摘要，不表示正式推荐完成。", ""]
        for r in res["gate_reasons"]:
            out.append(f"> - {r}")
        out.append("")
    recs = res["recommended"]
    out.append(f"共 {len(recs)} 件（BUY/STRONG_BUY）；本页展示 {min(limit, len(recs))}，"
               f"共 {len(recs)}。完整数据见 summary.json。")
    if any((r.get("link_gate_target") == "sourcing") for r in recs):
        out += ["", "> 采购链接为 **1688 货源**（门禁对象）；淘宝链接仅作**风格参考**，"
                    "其下架不影响货源有效性。下单前请点开 1688 链接确认在售/库存/价格。"]
    out.append("")
    for r in recs[:limit]:
        out.append(f"## {r['report_number']}. {r.get('title') or '(无标题)'}"
                   f" — {r.get('decision')}｜评分区间 {_fmt_bands(r)}")
        out.append(f"- 商品键：`{r.get('product_key')}`｜平台：{r.get('platform')}")
        if r.get("sourcing_url"):
            out.append(f"- 采购链接（1688 货源）：{r['sourcing_url']}"
                       f"（状态 {r.get('sourcing_link_state') or '未验证'}）")
            ref_state = str(r.get("reference_link_state") or r.get("link_state") or "未验证")
            out.append(f"- 风格参考（淘宝，仅参考）：{r.get('product_url') or '-'}"
                       f"（状态 {ref_state}）")
            if ref_state.upper() == "INVALID":
                out.append("- ⚠️ **原淘宝链接已实测下架**（人工核验）：只能照款式去 1688 找同款，"
                           "不要点原链接下单。")
        else:
            out.append(f"- 链接：{r.get('product_url') or '-'}"
                       f"（状态 {r.get('link_state') or '未验证'}）")
        if r.get("alt_url") and r.get("url_host_mismatch"):
            out.append(f"- 同 id 的另一平台域名：{r['alt_url']}"
                       f"（2026-10-19 实测与淘宝域名同一页面，域名差异不影响打开）")
        if shopme_page_url(r.get("product_key")):
            out.append(f"- Shopme 索引页（核对商品信息）：{shopme_page_url(r.get('product_key'))}")
        out.append(f"- 主图：{'有' if r.get('image_url') else '无'}"
                   + _shopme_detail_line(r))
        out.append(f"- 六维：{_dim_line(r)}")
        out.append(f"- 成本假设：{json.dumps(r.get('cost_assumptions') or {}, ensure_ascii=False)}")
        if r.get("audience_note"):
            out.append(f"- ⚠️ 客群提示：{r['audience_note']}")
        if r.get("verification_notes"):
            out.append(f"- 验证提示：{r['verification_notes']}")
        out.append(f"- 证据完整度：{r.get('evidence_completeness')}｜置信 {r.get('confidence')}")
        out.append("")
    return "\n".join(out)


def render_selection(res: dict, *, batch_id: str, per_sub: int = 3) -> str:
    """全品类选款清单（2026-10-19，恢复方案 §6.1 清单 1）。

    与「可采购清单」的区别：本清单**不要求已有货源**，只要款式符合店主定位与选款门槛。
    每件标注货源状态（CONFIRMED / POSSIBLE_MATCH / UNKNOWN / UNAVAILABLE），
    因此 1688 额度耗尽时仍能看到完整选款，而不是「一件都不出」。
    """
    from .categories import load_registry
    reg = load_registry()
    sel = res["summary"].get("coverage", {}).get("selection") or {}
    prods = [p for p in res["summary"].get("products") or []
             if p.get("selection_status") == "SELECTED"]
    by_sub: dict = {}
    for p in prods:
        sid = p.get("subcategory_id")
        if not sid:
            continue
        by_sub.setdefault(sid, []).append(p)
    for sid in by_sub:
        by_sub[sid].sort(key=lambda p: (
            -(float(p.get("score_upper") or 0)),
            -(float(((p.get("dimensions") or {}).get("visual") or {}).get("score") or 0))))
    out = [f"# 全品类选款清单 — 批次 {batch_id}", "",
           "> 本清单是**选款成果**，不是可下单推荐。每件按视觉分/评分上限排序，"
           "每小类默认展示前 %d 件。" % per_sub,
           "> 采购就绪另见 `recommended.md`（要求货源已核验）。", ""]
    out.append(f"- 合格选款：**{len(prods)} 件**；覆盖 "
               f"**{len(sel.get('covered_majors') or [])}/{reg.enabled_major_ids().__len__()} 大类**、"
               f"**{sel.get('subcategories_covered')}/{len(reg.enabled_subcategory_ids())} 小类**；"
               f"达到每类 {per_sub} 件的小类 {sel.get('subcategories_meeting_target')} 个")
    dist = sel.get("depth_distribution") or {}
    out.append(f"- 每小类件数分布："
               + "｜".join(f"{k} 件 {v} 个小类" for k, v in dist.items()))
    out.append("")
    for major in reg.enabled_major_ids():
        subs = [s for s in reg.enabled_subcategory_ids() if reg.major_of(s) == major]
        items = {s: by_sub.get(s) or [] for s in subs}
        n = sum(len(v) for v in items.values())
        out.append(f"## {major}（{n} 件 / {len([s for s in subs if items[s]])} 小类）")
        out.append("")
        for sid in subs:
            got = items[sid]
            if not got:
                out.append(f"### {sid}（0 件）— 缺口，待补搜")
                continue
            out.append(f"### {sid}（{len(got)} 件，展示 {min(per_sub, len(got))}）")
            for p in got[:per_sub]:
                vis = ((p.get("dimensions") or {}).get("visual") or {}).get("score")
                out.append(f"- {p.get('title') or '(无标题)'}")
                out.append(f"  - ¥{p.get('price_low')}｜视觉 {vis}/20｜评分上限 "
                           f"{p.get('score_upper')}｜{p.get('decision')}"
                           f"｜货源 {p.get('sourcing_status')}"
                           + ("（规格待补）" if p.get("sourcing_status") == "CONFIRMED"
                              and not p.get("spec_known") else ""))
                if p.get("sourcing_url"):
                    out.append(f"  - 货源（1688）：{p['sourcing_url']}"
                               f"（{p.get('sourcing_link_state')}）")
                out.append(f"  - 款式参考：{p.get('product_url') or '-'}"
                           f"（{p.get('reference_link_state') or p.get('link_state')}）")
            out.append("")
    return "\n".join(out)


def _shopme_detail_line(r: dict) -> str:
    """把 Shopme 免鉴权详情压成一行摘要（变体/在库/图/SKU/店铺/原价折扣）。"""
    d = r.get("shopme_detail") or {}
    if not d:
        return ""
    parts = []
    if d.get("variant_count") is not None:
        parts.append(f"变体 {d['variant_count']}")
    if d.get("in_stock_count") is not None:
        parts.append(f"在库 {d['in_stock_count']}")
    if d.get("image_count"):
        parts.append(f"图 {d['image_count']} 张")
    if d.get("sku_count"):
        parts.append(f"SKU {d['sku_count']}")
    if d.get("shop_name"):
        parts.append(f"店铺 {d['shop_name']}")
    try:
        po, dp = d.get("price_original"), d.get("deal_price")
        if po and dp and float(dp) < float(po):
            parts.append(f"原价 ¥{po} → 折后 ¥{dp}")
    except (TypeError, ValueError):
        pass
    return ("（Shopme 详情：" + "，".join(parts) + "）") if parts else ""


def render_verification(res: dict, *, batch_id: str, limit: int = 60) -> str:
    out = [f"# 待验证清单 — 批次 {batch_id}", "",
           f"共 {len(res['verification'])} 件（VERIFY）。VERIFY 不属于已推荐、已通过或可自动采购。", ""]
    items = sorted(res["verification"], key=lambda r: (
        0 if r.get("subcategory_gap") else 1, -float(r.get("score_upper") or 0),
        str(r.get("product_key") or "")))
    out.append(f"本页展示 {min(limit, len(items))}，共 {len(items)}。")
    out.append("")
    for r in items[:limit]:
        out.append(f"## {r['report_number']}. {r.get('title') or '(无标题)'}｜上限 {_fmt_bands(r)}")
        out.append(f"- 缺失项：{', '.join(r.get('missing_fields') or []) or '-'}")
        out.append(f"- 门槛未完成：{', '.join(r.get('missing_gates') or []) or '-'}")
        if r.get("sourcing_url"):
            out.append(f"- 货源链接（1688）：{r['sourcing_url']}"
                       f"（状态 {r.get('sourcing_link_state') or '未验证'}）")
        if shopme_page_url(r.get("product_key")):
            out.append(f"- 商品页（Shopme 落地页）：{shopme_page_url(r.get('product_key'))}")
        if r.get("alt_url") and r.get("url_host_mismatch"):
            out.append(f"- 备用链接（真实平台页）：{r['alt_url']}"
                       + _shopme_detail_line(r))
        out.append(f"- 来源受限：{r.get('source_limits') or '-'}")
        out.append(f"- 下一步任务：{r.get('next_task') or '-'}")
        out.append(f"- 六维：{_dim_line(r)}")
        out.append("")
    return "\n".join(out)


def render_coverage(res: dict, *, batch_id: str, limit: int = 200) -> str:
    c = res["summary"]["coverage"]
    tier = c.get("three_tier") or {}
    raw = tier.get("raw") or {}
    sel = tier.get("selection") or {}
    pur = tier.get("purchase_ready") or {}
    out = [f"# 覆盖缺口清单 — 批次 {batch_id}", "",
           f"- 启用小类：{c.get('enabled_subcategories')}｜启用大类：{c.get('enabled_majors')}",
           "",
           "## 三套覆盖（必须分开看，不能用一个数字代表全部）",
           "",
           "| 口径 | 件数 | 大类 | 达标小类 | 小类达标率 | 每类件数分布 |",
           "|---|---:|---:|---:|---:|---|"]
    for label, blk, note in (("搜到（原始采集）", raw, "未筛选，不能当选款覆盖"),
                             ("符合选款要求", sel, "客群/视觉/分类/规格门槛通过"),
                             ("采购已确认", pur, "另有货源且链接已核验在售")):
        dist = blk.get("depth_distribution") or {}
        # 原始采集没有「按小类达标」概念（未筛选），不能显示 0% 冒充「全部不达标」
        meet = blk.get("subcategories_meeting_target")
        rate = (f"{(blk.get('subcategory_meet_rate') or 0):.0%}"
                if meet is not None else "-")
        out.append(f"| {label} | {blk.get('count', 0)} | "
                   f"{len(blk.get('covered_majors') or [])}/{c.get('enabled_majors')} | "
                   f"{meet if meet is not None else '-'} | {rate} | "
                   + ("｜".join(f"{k}:{v}" for k, v in dist.items()) or "-") + " |")
    out.append("")
    out.append(f"- 说明：搜到={raw.get('note') or '-'}；选款目标每小类 "
               f"{c.get('target_per_subcategory')} 件。")
    out.append(f"- 选款状态分布：{json.dumps(c.get('selection_status_counts') or {}, ensure_ascii=False)}")
    out.append(f"- 货源状态分布：{json.dumps(c.get('sourcing_status_counts') or {}, ensure_ascii=False)}")
    out.append(f"- 选款覆盖大类：{'、'.join(sel.get('covered_majors') or []) or '（无）'}")
    out.append(f"- 选款未覆盖大类：{'、'.join(sel.get('uncovered_majors') or []) or '（无）'}")
    out.append("")
    out += [f"- 计划覆盖率：{c.get('plan_coverage'):.0%}"
            f"（planned {c.get('plan_coverage_detail', {}).get('planned')}"
            f"/{c.get('plan_coverage_detail', {}).get('total')}）",
            f"- 任务核算率：{c.get('task_accounting'):.0%}"
            f"（terminal {c.get('task_accounting_detail', {}).get('terminal')}"
            f"/{c.get('task_accounting_detail', {}).get('planned_tasks')}）",
            f"- 有效搜索覆盖率：{c.get('effective_search_coverage'):.0%}",
            f"- 平台分布：{json.dumps(c.get('platform_distribution') or {}, ensure_ascii=False)}",
            f"- 有效候选：{c.get('valid_candidates')}｜可评估率："
            f"{json.dumps(c.get('evaluable') or {}, ensure_ascii=False)}",
            f"- 新款探索（新颖性）：{json.dumps(c.get('novelty') or {}, ensure_ascii=False)}",
            "", "## 缺口明细（多原因，不统称「数据缺失」）"]
    # 缺口按**选款**口径算（不是原始采集）：SELECTED 商品不足目标件数的小类
    gaps = (sel.get("shortfall") if sel else None) or c.get("depth_shortfall") or {}
    details = res["summary"].get("gap_reasons") or {}
    shown = sorted(gaps)[:limit]
    out.append(f"共 {len(gaps)} 个选款缺口小类；本页展示 {len(shown)}。")
    out.append("")
    for sid in shown:
        d = details.get(sid, {})
        sel_n = (sel.get("depth") or {}).get(sid)
        if d:
            out.append(f"- **{sid}**：选款 {sel_n} 件，缺 {gaps[sid]} 件；已执行 "
                       f"{len(d.get('queries') or [])} 个查询、"
                       f"{d.get('pages', 0)} 页、见 {d.get('seen_records', 0)} 条；"
                       f"原因 {', '.join(d.get('reasons') or ['未说明'])}")
        else:
            # 历史批次没有按小类记录检索过程，如实说「无记录」，不写成「原因未说明」
            out.append(f"- **{sid}**：选款 {sel_n} 件，缺 {gaps[sid]} 件；"
                       f"本批未记录该小类的检索明细（NO_QUERY_RECORD），无法归因")
        if d.get("queries"):
            out.append(f"  - 试过的词：{'、'.join(str(q) for q in d['queries'][:8])}")
    out.append("")
    out.append("## 大类覆盖（原始采集口径；选款口径见上方表格）")
    out.append(f"- 已覆盖：{'、'.join(c.get('covered_majors') or []) or '（无）'}")
    out.append(f"- 未覆盖：{'、'.join(c.get('uncovered_majors') or []) or '（无）'}")
    out.append("")
    out.append("## 来源新增贡献（归因规则固定；执行顺序影响首次发现）")
    for sid, v in (c.get("source_contribution") or {}).items():
        out.append(f"- {sid}: 首次发现 {v.get('first_seen')}｜重叠 {v.get('shared')}"
                   f"｜观察 {v.get('total_observations')}")
    out.append("")
    ps = res["summary"].get("pass_summary") or {}
    out.append("## PASS 原因统计")
    for reason, v in ps.items():
        out.append(f"- {reason}: {v['count']} 件 例：{v['examples']}")
    out.append("")
    out.append("## 来源健康表")
    for sid, v in (res["summary"].get("source_health") or {}).items():
        out.append(f"- {sid}: {v}")
    out.append("")
    out.append("## 预算与数据时点")
    out.append(f"- 预算：{json.dumps(res['summary'].get('budget') or {}, ensure_ascii=False)}")
    out.append(f"- 数据时点：{'、'.join(res['summary'].get('data_timepoints') or []) or '（未知）'}")
    out.append(f"- 版本：{json.dumps(res['summary'].get('versions') or {}, ensure_ascii=False)}")
    return "\n".join(out)


def _dim_line(r: dict) -> str:
    dims = r.get("dimensions") or {}
    parts = []
    for name in ("trend", "competition", "profit", "content", "visual", "reputation"):
        d = dims.get(name)
        if isinstance(d, dict):
            sc = d.get("score")
            parts.append(f"{name}={'-' if sc is None else sc}/{d.get('max_score')}")
        else:
            parts.append(f"{name}=-")
    return " ".join(parts)


def write_reports(batch_dir, res: dict, *, batch_id: str) -> dict:
    """落盘三清单 + summary.json + report_snapshot.json。"""
    from .store import BatchDir
    bd = batch_dir if isinstance(batch_dir, BatchDir) else BatchDir(batch_id)
    reports = bd.reports_dir
    os.makedirs(reports, exist_ok=True)
    paths = {}

    def _w(name, text):
        p = os.path.join(reports, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        paths[name] = p

    _w("selection.md", render_selection(res, batch_id=batch_id))
    _w("recommended.md", render_recommended(res, batch_id=batch_id))
    _w("verification.md", render_verification(res, batch_id=batch_id))
    _w("coverage.md", render_coverage(res, batch_id=batch_id))
    with open(os.path.join(reports, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(res["summary"], f, ensure_ascii=False, indent=2, default=str)
    paths["summary.json"] = os.path.join(reports, "summary.json")
    with open(os.path.join(reports, "report_snapshot.json"), "w", encoding="utf-8") as f:
        json.dump(res["snapshot"], f, ensure_ascii=False, indent=2, default=str)
    paths["report_snapshot.json"] = os.path.join(reports, "report_snapshot.json")
    return paths
