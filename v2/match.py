# -*- coding: utf-8 -*-
"""货源匹配等级（恢复方案 §5.5 / §8 任务 9）。

问题：旧实现允许调用方在报价行里直接写 `match_level=VERIFIED_EQUIVALENT`，
或用「标题相似」这种弱证据升到商品级，于是 1688 搜索观察值被当成同款采购价，
利润维拿到虚高分。

规则（**只按已有证据定级，绝不向上取证**）：

| 证据 | 最高级别 | 能否用于商品级利润 |
|---|---|---|
| 有商品身份 + SKU 观测 | EXACT_SKU | 是 |
| 有商品身份 + 规格观测 | VERIFIED_EQUIVALENT | 是 |
| 有商品身份 + 店主人工确认 | VERIFIED_EQUIVALENT | 是 |
| 有商品身份 + 标题相似 / AI 判同款 | POSSIBLE_MATCH | **否** |
| 只有品类词 | CATEGORY_REFERENCE | 否 |
"""
from __future__ import annotations

import re

from .schemas import (MATCH_CATEGORY_REFERENCE, MATCH_EXACT_SKU, MATCH_POSSIBLE,
                      MATCH_VERIFIED_EQUIVALENT)

# 证据类型（与报告/证据库口径一致）
EV_SKU_OBSERVED = "SKU_OBSERVED"
EV_SPEC_OBSERVED = "SPEC_OBSERVED"
EV_OWNER_CONFIRMED = "OWNER_CONFIRMED"
EV_TITLE_SIMILARITY = "TITLE_SIMILARITY"
EV_AI_JUDGE = "AI_EQUIVALENCE_JUDGE"
EV_KEYWORD_CATEGORY = "KEYWORD_CATEGORY"

#: 弱证据：只能到 POSSIBLE_MATCH，不能支撑商品级利润
WEAK_EVIDENCE = {EV_TITLE_SIMILARITY, EV_AI_JUDGE, EV_KEYWORD_CATEGORY}
#: 强证据：需要商品身份 + 规格/店主确认
STRONG_EVIDENCE = {EV_SKU_OBSERVED, EV_SPEC_OBSERVED, EV_OWNER_CONFIRMED}

#: 可被「证据校验」放行的商品级级别
PRODUCT_GRADE = (MATCH_EXACT_SKU, MATCH_VERIFIED_EQUIVALENT)

REASON_NO_IDENTITY = "NO_PRODUCT_IDENTITY"
REASON_WEAK_EVIDENCE = "WEAK_EVIDENCE_TITLE_OR_KEYWORD_ONLY"
REASON_UNKNOWN_EVIDENCE = "UNKNOWN_EVIDENCE_TYPE"


def level_for(evidence_type: str, *, has_product_identity: bool,
              sku: str = "", spec: str = "") -> tuple[str, str]:
    """按证据类型定级，返回 (级别, 原因)。"""
    ev = (evidence_type or "").strip().upper()
    if not has_product_identity:
        return MATCH_CATEGORY_REFERENCE, REASON_NO_IDENTITY
    if ev == EV_SKU_OBSERVED and str(sku or "").strip():
        return MATCH_EXACT_SKU, "SKU 观测一致"
    if ev == EV_SPEC_OBSERVED and str(spec or "").strip():
        return MATCH_VERIFIED_EQUIVALENT, "规格观测一致"
    if ev == EV_OWNER_CONFIRMED:
        return MATCH_VERIFIED_EQUIVALENT, "店主人工确认同款"
    if ev in WEAK_EVIDENCE:
        return MATCH_POSSIBLE, REASON_WEAK_EVIDENCE
    if not ev:
        # 没写证据类型：最多给 POSSIBLE_MATCH，不允许默认升级
        return MATCH_POSSIBLE, REASON_UNKNOWN_EVIDENCE
    return MATCH_POSSIBLE, REASON_UNKNOWN_EVIDENCE


def verify_declared_level(declared: str | None, *, evidence_type: str,
                          has_product_identity: bool, sku: str = "",
                          spec: str = "") -> tuple[str, str, bool]:
    """校验调用方声明的级别；越级则降级。

    返回 (最终级别, 原因, 是否被降级)。降级必须能被报告解释，不能悄悄发生。
    """
    allowed, reason = level_for(evidence_type, has_product_identity=has_product_identity,
                               sku=sku, spec=spec)
    declared = (declared or "").strip().upper()
    if not declared:
        return allowed, reason, False
    if declared not in (MATCH_EXACT_SKU, MATCH_VERIFIED_EQUIVALENT,
                        MATCH_POSSIBLE, MATCH_CATEGORY_REFERENCE):
        return allowed, f"UNKNOWN_DECLARED_LEVEL:{declared}", True
    if declared in PRODUCT_GRADE and allowed not in PRODUCT_GRADE:
        return allowed, f"DOWNGRADED_FROM_{declared}:{reason}", True
    if declared == MATCH_EXACT_SKU and allowed != MATCH_EXACT_SKU:
        return allowed, f"DOWNGRADED_FROM_EXACT_SKU:{reason}", True
    return declared, reason, False


_RE_TOK = re.compile(r"[\s/\\|,，。·\-_+()（）【】\[\]]+")


def title_similarity(a: str, b: str) -> float:
    """标题字符二元组重合度（0-1）。仅用于**排序/提示**，不用于定级。"""
    def grams(s: str) -> set:
        s = _RE_TOK.sub("", str(s or "").lower())
        return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else ({s} if s else set())

    ga, gb = grams(a), grams(b)
    if not ga or not gb:
        return 0.0
    return round(len(ga & gb) / len(ga | gb), 3)


# ============================================================================
# V2.1 货源匹配判定（PRD V2.1 §5.3/§9，T07 / AC14 / AC15）
# ============================================================================

SOURCING_UNKNOWN = "UNKNOWN"
SOURCING_POSSIBLE = "POSSIBLE_MATCH"
SOURCING_CONFIRMED = "CONFIRMED"
SOURCING_UNAVAILABLE = "UNAVAILABLE"

REASON_NO_OFFER = "NO_PRODUCT_GRADE_OFFER"
REASON_EXPIRED = "OFFER_EXPIRED"
REASON_LINK_UNVERIFIED = "SOURCING_LINK_NOT_VERIFIED"
REASON_LINK_INVALID = "SOURCING_LINK_INVALID"


def _parse(ts):
    from datetime import datetime, timezone
    if not ts:
        return None
    s = str(ts).strip().replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            d = datetime.fromisoformat(s) if fmt is None else datetime.strptime(s, fmt)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def assess_sourcing_match(product: dict, offer: dict | None,
                          evidence: list | None = None, *, cfg: dict | None = None,
                          now: str | None = None) -> dict:
    """判定「这份货源能否支撑这件商品」——不发请求，只按已有证据定级。

    关键区分（AC15）：标题相似 / AI 判同款 → 只能 POSSIBLE_MATCH，
    **不能**支撑商品级利润；类目最低价只是 CATEGORY_REFERENCE。
    """
    from datetime import datetime, timedelta, timezone
    cfg = cfg or {}
    valid_days = int(cfg.get("offer_valid_days", 7))
    nd = _parse(now) or datetime.now(timezone.utc)
    evidence = evidence or []
    target_key = product.get("product_key")

    if not offer:
        return {"sourcing_status": SOURCING_UNKNOWN, "match_level": None,
                "reasons": [REASON_NO_OFFER], "can_use_for_margin": False,
                "offer_expired": False, "evidence_type": None}

    ident = bool(offer.get("product_key") and target_key
                 and str(offer.get("product_key")) == str(target_key))
    ev_type = (offer.get("evidence_type")
               or (offer.get("payload") or {}).get("evidence_type") or "")
    if not ev_type:
        if str(offer.get("sku") or "").strip():
            ev_type = EV_SKU_OBSERVED
        elif str(offer.get("spec") or "").strip():
            ev_type = EV_SPEC_OBSERVED
        elif offer.get("owner_confirmed"):
            ev_type = EV_OWNER_CONFIRMED
        elif offer.get("product_key"):
            ev_type = EV_TITLE_SIMILARITY     # 只有身份关联、没有规格 = 弱证据
        else:
            ev_type = EV_KEYWORD_CATEGORY

    level, why, downgraded = verify_declared_level(
        offer.get("match_level"), evidence_type=ev_type,
        has_product_identity=bool(ident or offer.get("product_key")),
        sku=str(offer.get("sku") or ""), spec=str(offer.get("spec") or ""))

    reasons = [why] if why else []
    if downgraded:
        reasons.append("DECLARED_LEVEL_DOWNGRADED")
    if ev_type == EV_KEYWORD_CATEGORY:
        reasons.append("CATEGORY_REFERENCE_NOT_PRODUCT_COST")

    captured = offer.get("captured_at")
    expired = False
    d = _parse(captured)
    if d is not None and (nd - d) > timedelta(days=valid_days):
        expired = True
        reasons.append(REASON_EXPIRED)
    if offer.get("valid_until"):
        vu = _parse(offer.get("valid_until"))
        if vu is not None and vu < nd:
            expired = True
            if REASON_EXPIRED not in reasons:
                reasons.append(REASON_EXPIRED)

    link_state = str(offer.get("sourcing_link_state") or "").upper()
    if link_state == "INVALID":
        reasons.append(REASON_LINK_INVALID)
        return {"sourcing_status": SOURCING_UNAVAILABLE, "match_level": level,
                "reasons": reasons, "can_use_for_margin": False,
                "offer_expired": expired, "evidence_type": ev_type,
                "downgraded": downgraded}

    product_grade = level in PRODUCT_GRADE
    spec_known = bool(str(offer.get("spec") or "").strip()
                      or offer.get("moq") not in (None, "", "None"))
    if not product_grade:
        status = (SOURCING_POSSIBLE if level == MATCH_POSSIBLE else SOURCING_UNKNOWN)
    elif expired:
        status = SOURCING_POSSIBLE
    elif link_state == "VALID" and spec_known:
        status = SOURCING_CONFIRMED
    else:
        status = SOURCING_POSSIBLE
        if link_state != "VALID":
            reasons.append(REASON_LINK_UNVERIFIED)
        if not spec_known:
            reasons.append("SPEC_OR_MOQ_UNKNOWN")

    return {
        "sourcing_status": status,
        "match_level": level,
        "evidence_type": ev_type,
        "reasons": reasons,
        "downgraded": downgraded,
        "offer_expired": expired,
        # 只有 CONFIRMED 才能进商品级利润；POSSIBLE 只能做参考
        "can_use_for_margin": status == SOURCING_CONFIRMED,
        "link_verified": link_state == "VALID",
        "spec_known": spec_known,
    }
