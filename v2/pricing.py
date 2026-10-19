# -*- coding: utf-8 -*-
"""货源匹配与贡献率口径（PRD FR-04 §8.3）。

修复 P06：原实现以「同品类最低价」作为商品成本并可回退给具体商品，
把不同规格/起订量/品质混用，利润偏高。V2 引入匹配级别：

  EXACT_SKU / VERIFIED_EQUIVALENT → 可用于商品级利润
  POSSIBLE_MATCH / CATEGORY_REFERENCE → 只能作类目参考，不得获得利润评分

指标（用 Decimal，禁用二进制浮点累计金额）：
  基础贡献额 = 实际拟售单价 - 已匹配采购单价 - 平台费用 - 单件履约成本
  基础贡献率 = 基础贡献额 / 实际拟售单价
  情景贡献率 = (基础贡献额 - 营销成本 - 退货损耗 - 其他逐件费用) / 实际拟售单价
  平台费用   = 拟售单价 × 已配置费率
  单件履约成本 = 发货运费 + 包装 + 采购运费分摊（分列，防止重复计算）

售价/成本为区间时计算保守与乐观情景；推荐门槛按**保守基础贡献率**执行。
现有 5% 费率与 3 元运费是「待店主核实的默认估计」，非全平台实际费率。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from .normalize import parse_money
from .schemas import (MATCH_CATEGORY_REFERENCE, MATCH_EXACT_SKU, MATCH_LEVELS_PRODUCT_GRADE,
                      MATCH_POSSIBLE, MATCH_VERIFIED_EQUIVALENT)

VERDICT_HARD_REJECT = "HARD_REJECT"        # 基础贡献率 < 10%
VERDICT_CAUTION = "CAUTION"                # 10% – 30%
VERDICT_PASS = "PASS"                      # >= 30%
VERDICT_UNKNOWN = "UNKNOWN"                # 关键成本缺失


@dataclass
class Contribution:
    product_grade: bool
    match_level: str
    currency: str | None = None
    base_amount: str | None = None          # Decimal 字符串（保守情景）
    base_rate: float | None = None
    conservative_base_rate: float | None = None
    optimistic_base_rate: float | None = None
    scenario_rate: float | None = None
    verdict: str = VERDICT_UNKNOWN
    unknown_reason: str = ""
    assumptions: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)


def _dec(v) -> Decimal | None:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return v
    p = parse_money(v)
    if p.status in ("EXACT", "LOWER_BOUND"):
        return p.value if p.status == "EXACT" else p.low
    if p.status == "RANGE":
        return p.low
    return None


def compute_contribution(*, price_low, price_high=None, cost_low, cost_high=None,
                         match_level: str = MATCH_CATEGORY_REFERENCE,
                         currency: str | None = "CNY", cfg: dict | None = None,
                         cost_currency: str | None = None) -> Contribution:
    """计算基础/情景贡献率。区间输入给出保守与乐观两档。"""
    cfg = cfg or {}
    fee_rate = Decimal(str(cfg.get("platform_fee_rate", 0.05)))
    ship = Decimal(str(cfg.get("shipping_cost", 3.0)))
    pack = Decimal(str(cfg.get("packaging_cost", 0.0)))
    inbound = Decimal(str(cfg.get("inbound_freight_share", 0.0)))
    marketing = Decimal(str(cfg.get("marketing_cost", 0.0)))
    returns = Decimal(str(cfg.get("return_loss_estimate", 0.0)))
    other = Decimal(str(cfg.get("other_per_unit_cost", 0.0)))

    res = Contribution(product_grade=match_level in MATCH_LEVELS_PRODUCT_GRADE,
                       match_level=match_level)
    res.assumptions = {
        "platform_fee_rate": float(fee_rate), "shipping_cost": float(ship),
        "packaging_cost": float(pack), "inbound_freight_share": float(inbound),
        "marketing_cost": float(marketing), "return_loss_estimate": float(returns),
        "other_per_unit_cost": float(other),
        "fee_rate_note": "待店主核实的默认估计，非全平台实际费率（PRD §8.3）",
    }
    if not res.product_grade:
        res.unknown_reason = "MATCH_LEVEL_NOT_PRODUCT_GRADE"
        res.notes.append("未确认匹配（同类最低报价属类目参考），不得获得利润评分")
        return res
    if currency is None or cost_currency is None and cost_currency is not None:
        pass
    # 币种：不同币种未取得带时点汇率前不合并（PRD §7.1）
    if currency is None or cost_currency is None:
        res.unknown_reason = "CURRENCY_UNKNOWN"
        res.notes.append("币种不明，不得默认按人民币/美元换算")
        return res
    if currency != cost_currency:
        res.unknown_reason = "CURRENCY_MISMATCH"
        res.notes.append(f"币种不一致（售价 {currency} / 成本 {cost_currency}），不合并计算")
        return res

    pl = _dec(price_low)
    ph = _dec(price_high) if price_high is not None else pl
    cl = _dec(cost_low)
    ch = _dec(cost_high) if cost_high is not None else cl
    if pl is None or cl is None:
        res.unknown_reason = "MISSING_PRICE_OR_COST"
        return res
    if ph is None:
        ph = pl
    if ch is None:
        ch = cl
    if pl <= 0 or ph <= 0:
        res.unknown_reason = "NON_POSITIVE_PRICE"
        return res

    per_unit_fulfil = ship + pack + inbound
    res.assumptions["per_unit_fulfilment"] = float(per_unit_fulfil)

    def rate(price: Decimal, cost: Decimal) -> Decimal:
        fee = price * fee_rate
        base = price - cost - fee - per_unit_fulfil
        return base / price

    # 保守：最高采购价 + 最低售价；乐观：最低采购价 + 最高售价
    cons = rate(pl, ch)
    opti = rate(ph, cl)
    base_cons = pl - ch - pl * fee_rate - per_unit_fulfil
    res.conservative_base_rate = float(round(cons, 4))
    res.optimistic_base_rate = float(round(opti, 4))
    res.base_rate = res.conservative_base_rate
    res.base_amount = str(base_cons)
    res.currency = currency
    # 情景贡献率（保守情景下再扣营销/退货/其他）
    scen = (base_cons - marketing - returns - other) / pl
    res.scenario_rate = float(round(scen, 4))
    if res.conservative_base_rate < 0.10:
        res.verdict = VERDICT_HARD_REJECT
    elif res.conservative_base_rate < 0.30:
        res.verdict = VERDICT_CAUTION
    else:
        res.verdict = VERDICT_PASS
    if pl != ph or cl != ch:
        res.notes.append("售价/成本为区间：已计算保守与乐观情景，推荐门槛按保守值")
    return res


def offer_is_expired(captured_at: str | None, valid_days: int = 7,
                     now: datetime | None = None) -> bool:
    """报价有效期默认 7 天；超期需刷新或人工确认（PRD §8.3）。"""
    if not captured_at:
        return True
    from .normalize import to_iso8601
    iso = to_iso8601(captured_at)
    if not iso:
        return True
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return True
    now = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (now - dt).days >= valid_days


def is_usable_for_product_margin(offer: dict, *, valid_days: int = 7) -> tuple[bool, str]:
    """报价是否可用于商品级利润测算。"""
    level = (offer or {}).get("match_level")
    if level not in MATCH_LEVELS_PRODUCT_GRADE:
        return False, "MATCH_LEVEL_NOT_PRODUCT_GRADE"
    if offer_is_expired(offer.get("captured_at"), valid_days):
        return False, "OFFER_EXPIRED"
    return True, ""


__all__ = ["compute_contribution", "Contribution", "offer_is_expired",
           "is_usable_for_product_margin", "VERDICT_HARD_REJECT", "VERDICT_CAUTION",
           "VERDICT_PASS", "VERDICT_UNKNOWN", "MATCH_EXACT_SKU",
           "MATCH_VERIFIED_EQUIVALENT", "MATCH_POSSIBLE", "MATCH_CATEGORY_REFERENCE"]
