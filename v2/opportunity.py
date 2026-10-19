# -*- coding: utf-8 -*-
"""趋势与机会含义修正（PRD FR-05 §9.1）。

修复 P07：原公式 `(growth + 0.5) / ln(supply + 1) × 潜力 × 1000` 在增长为 0、
供给 5/12/30/50 时全部得 100 → 机会分饱和，样本少被误当蓝海。

V2 规则：
- 商品搜索返回数量命名为 `observed_supply_count`（只代表当前样本），
  **不**改名为市场供给总数，也不用其倒数代表竞争优势。
- 标题/摘要词频形成 `sample_attention`（不直接称市场热度），按唯一证据文档去重。
- 只有「同来源、同计划版本、同指标定义、同时间窗口长度且有效覆盖相近」的两期数据
  才可算变化；否则 `growth=null, reason=NOT_COMPARABLE`。
- 上期数值为 0 → 增长率未定义，显示「新增/无基线」，不除以 0、不默认无限增长。
- 移除旧的「未知增长 +0.5 再除以样本供给数」公式。
- 分组排序（不强造统一蓝海分）：A 有同口径增长 → 按增长降序；
  B 无增长但有同口径内容证据 → 按样本关注度降序；C 其余 → 待研究。
"""
from __future__ import annotations

import re
from collections import Counter

GROWTH_OK = "COMPARABLE"
GROWTH_NOT_COMPARABLE = "NOT_COMPARABLE"
GROWTH_NO_BASELINE = "NO_BASELINE"

GROUP_GROWTH = "A_GROWTH_RANKED"
GROUP_ATTENTION = "B_ATTENTION_RANKED"
GROUP_RESEARCH = "C_TO_RESEARCH"

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[A-Za-z]{3,}")


def observed_supply_count(record: dict) -> int | None:
    """观测到的样本供给数。**不得**改名为市场供给总数。"""
    v = record.get("observed_supply_count")
    if v is None:
        v = record.get("supply_count")
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def sample_attention(docs: list) -> dict:
    """标题/摘要词频 → 样本关注度。按**唯一证据文档**去重，不做市场热度声明。"""
    counts = Counter()
    seen = set()
    for d in docs:
        doc_id = d.get("doc_id") or d.get("url") or d.get("id")
        if doc_id in seen:
            continue
        seen.add(doc_id or f"_anon{len(seen)}")
        text = f"{d.get('title', '')} {d.get('summary', '')}"
        for tok in _TOKEN_RE.findall(text):
            if any(ch.isdigit() for ch in tok):
                continue
            counts[tok] += 1
    return {"unique_documents": len(seen), "top_tokens": counts.most_common(20),
            "note": "样本关注度（非市场热度）；按唯一证据文档去重"}


def compute_growth(prev: dict | None, cur: dict) -> dict:
    """同口径两期比较。返回 {growth, reason, comparable, note}。"""
    if prev is None:
        return {"growth": None, "reason": GROWTH_NO_BASELINE, "comparable": False,
                "note": "无上期数据"}
    keys = ("source_id", "plan_version", "metric", "window_days")
    for k in keys:
        if prev.get(k) != cur.get(k):
            return {"growth": None, "reason": GROWTH_NOT_COMPARABLE, "comparable": False,
                    "note": f"口径不一致: {k}（{prev.get(k)} vs {cur.get(k)}）"}
    # 有效覆盖相近（相差不超过 20%）
    pv, cv = prev.get("coverage"), cur.get("coverage")
    if pv and cv and abs(pv - cv) / max(pv, cv) > 0.2:
        return {"growth": None, "reason": GROWTH_NOT_COMPARABLE, "comparable": False,
                "note": f"有效覆盖差异过大（{pv} vs {cv}）"}
    p, c = observed_supply_count(prev), observed_supply_count(cur)
    if p is None or c is None:
        return {"growth": None, "reason": GROWTH_NOT_COMPARABLE, "comparable": False,
                "note": "缺少数值"}
    if p == 0:
        return {"growth": None, "reason": GROWTH_NO_BASELINE, "comparable": True,
                "note": f"上期为 0 → 新增（本期 {c}），不计算增长率"}
    return {"growth": round((c - p) / p, 4), "reason": GROWTH_OK, "comparable": True,
            "note": ""}


def rank_opportunities(records: list, *, content_evidence: dict | None = None) -> dict:
    """可解释排序（不强造统一蓝海分）。

    content_evidence: {subcategory_id: [ {doc_id,title,summary}, ... ]}
    返回 {"groups": {...}, "ranking_basis": str, "items": [...]}
    """
    content_evidence = content_evidence or {}
    items = []
    for r in records:
        sid = r.get("subcategory_id") or r.get("category")
        if not sid:
            continue
        growth = r.get("growth")
        growth_reason = r.get("growth_reason", GROWTH_NO_BASELINE)
        docs = content_evidence.get(sid) or []
        att = sample_attention(docs)
        items.append({
            "subcategory_id": sid,
            "observed_supply_count": observed_supply_count(r),
            "growth": growth if growth_reason == GROWTH_OK else None,
            "growth_reason": growth_reason,
            "growth_note": r.get("growth_note", ""),
            "sample_attention": att,
            "has_content_evidence": bool(att["unique_documents"]),
            "opportunity_score": r.get("legacy_opportunity_score"),   # 仅历史展示
            "ranking_basis": "",
        })

    group_a = [i for i in items if i["growth"] is not None]
    group_b = [i for i in items if i["growth"] is None and i["has_content_evidence"]]
    group_c = [i for i in items if i["growth"] is None and not i["has_content_evidence"]]

    for i in group_a:
        i["ranking_basis"] = "同口径观测供给变化（growth，降序）"
    for i in group_b:
        i["ranking_basis"] = "同口径内容证据的样本关注度（降序）"
    for i in group_c:
        i["ranking_basis"] = "无同口径增长/内容证据 → 待研究"

    group_a.sort(key=lambda x: (-x["growth"], x["subcategory_id"]))
    group_b.sort(key=lambda x: (-x["sample_attention"]["unique_documents"],
                                -x["sample_attention"]["top_tokens"][0][1]
                                if x["sample_attention"]["top_tokens"] else 0,
                                x["subcategory_id"]))
    group_c.sort(key=lambda x: x["subcategory_id"])

    return {
        "groups": {GROUP_GROWTH: group_a, GROUP_ATTENTION: group_b,
                   GROUP_RESEARCH: group_c},
        "ranking_basis": ("A 组按同口径增长降序；B 组按同口径内容证据的样本关注度降序；"
                          "C 组待研究。不同分组不比较虚构百分制分数；并列按标准小类 ID 稳定排序。"),
        "items": group_a + group_b + group_c,
        "metrics": {
            "observed_supply_count": "商品搜索返回数量（样本），非市场供给总数",
            "sample_attention": "标题/摘要词频（唯一证据文档去重），非市场热度",
            "growth": "仅同来源/同计划版本/同指标/同窗口长度且覆盖相近的两期可比",
        },
    }
