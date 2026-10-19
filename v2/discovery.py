# -*- coding: utf-8 -*-
"""新小类探索与证据门槛（PRD V2.1 §10，T08 / AC19–AC22）。

三条纪律：
1. **样本少 ≠ 市场没供给**：已确认小类不因「只搜到 2 件」被移出分母，只记缺口。
2. **5 件门槛只管「能否提交确认」**，且必须是**不同商品身份**——同款多链接/多颜色不算。
3. 没跑就说没跑：`NOT_EXECUTED` 不等于 `EXECUTED_NO_PROPOSAL`，更不等于「没有新小类」。
"""
from __future__ import annotations

from .identity import dedupe_clusters, style_cluster_key

EXECUTED = "EXECUTED"
EXECUTED_NO_PROPOSAL = "EXECUTED_NO_PROPOSAL"
BLOCKED_AUTH = "BLOCKED_AUTH"
BLOCKED_BUDGET = "BLOCKED_BUDGET"
NOT_EXECUTED = "NOT_EXECUTED"

REASON_TOO_FEW_DISTINCT = "TOO_FEW_DISTINCT_PRODUCTS"
REASON_DUPLICATES = "MOSTLY_DUPLICATE_STYLES"
REASON_ARTICLE_ONLY = "ARTICLE_ONLY_NO_PRODUCT"
REASON_NO_EVIDENCE = "NO_OBSERVATION_EVIDENCE"


def validate_discovery_proposal(proposal: dict, observations: list, scope: dict,
                                *, min_supply: int = 5) -> dict:
    """校验一条新小类候选是否有足够真实供给证据。

    `observations`：[{product_key, title, platform, image_url, url, observed_at}]
    `proposal`：{word, reason, ...}

    返回证据是否充分、真实去重供给数、缺失项。**不改变当前常规池与批次分母**。
    """
    word = str((proposal or {}).get("word") or "").strip()
    confirmed = set((scope or {}).get("subcategories") or [])
    blocked = set((scope or {}).get("blocked") or [])
    hits = [o for o in (observations or [])
            if word and word.lower() in str(o.get("title") or "").lower()]
    ids = {o.get("product_key") for o in hits if o.get("product_key")}
    clusters = dedupe_clusters([
        {"product_key": o.get("product_key"),
         "style_cluster_id": style_cluster_key(o.get("title"), o.get("image_url"))}
        for o in hits])
    with_image = len([o for o in hits if o.get("image_url")])
    missing = []
    if not hits:
        missing.append(REASON_NO_EVIDENCE)
    if len(ids) < min_supply:
        missing.append(REASON_TOO_FEW_DISTINCT)
    elif len(clusters) < min_supply:
        missing.append(REASON_DUPLICATES)
    if hits and not with_image:
        missing.append(REASON_ARTICLE_ONLY)

    evidence_sufficient = (len(ids) >= min_supply and len(clusters) >= min_supply
                           and with_image > 0 and word not in blocked)
    return {
        "word": word,
        "is_new": word not in confirmed,
        "already_confirmed": word in confirmed,
        "blocked": word in blocked,
        "distinct_products": len(ids),
        "distinct_styles": len(clusters),
        "with_image": with_image,
        "supply_scope": "OBSERVED_SAMPLE",
        "min_supply": min_supply,
        "missing": missing,
        "evidence_sufficient": evidence_sufficient,
        # 证据充分也只是「可提交确认」，未确认前不改分母（AC20）
        "status": ("PENDING_CONFIRMATION" if evidence_sufficient
                   else "INSUFFICIENT_EVIDENCE"),
        "affects_scope": False,
        "representatives": [
            {k: o.get(k) for k in ("product_key", "title", "url", "image_url", "observed_at")}
            for o in hits[:3]],
        "note": ("销量未知不等于没销量；本判定只说明「证据是否够提交确认」，"
                 "不代表有市场需求"),
    }


def discovery_summary(proposals: list, *, executed: bool = False,
                      blocked_reason: str | None = None,
                      budget_exhausted: bool = False,
                      directions: list | None = None,
                      remaining_directions: int = 0,
                      scope: dict | None = None) -> dict:
    """探索状态汇总：四种状态严格分开，不用「没有新小类」代替「没执行」。"""
    if blocked_reason in (BLOCKED_AUTH, "AUTH_REQUIRED", "ACCESS_BLOCKED"):
        status = BLOCKED_AUTH
        reason = "可用来源要求授权，探索未取得真实标题"
    elif not executed:
        status = NOT_EXECUTED
        reason = blocked_reason or "本轮未执行探索（预算或时间切片用尽）"
    elif budget_exhausted:
        status = BLOCKED_BUDGET
        reason = "探索预算用尽，剩余方向待续跑"
    elif not proposals:
        status = EXECUTED_NO_PROPOSAL
        reason = "已执行，本轮没有达到证据门槛的新小类"
    else:
        status = EXECUTED
        reason = ""
    confirmed = list((scope or {}).get("subcategories") or [])
    return {
        "status": status,
        "reason": reason,
        "executed": bool(executed),
        "directions": list(directions or []),
        "remaining_directions": int(remaining_directions),
        "proposal_count": len(proposals or []),
        "proposals": proposals or [],
        "pending_confirmation": [p for p in (proposals or [])
                                 if p.get("status") == "PENDING_CONFIRMATION"],
        "insufficient": [p for p in (proposals or [])
                         if p.get("status") == "INSUFFICIENT_EVIDENCE"],
        # 未确认前分母不变（AC20）
        "scope_unchanged": True,
        "confirmed_slots": len(confirmed),
        "note": ("新小类需店主确认后才进入下一分类版本；本批分母保持 "
                 f"{len(confirmed)} 个槽位不变"),
    }
