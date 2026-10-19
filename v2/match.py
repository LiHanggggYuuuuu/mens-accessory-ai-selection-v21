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
