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


# ---------- 批发价 → 零售价（2026-10-20 补） ----------
# 为什么单列：义乌购报价是**工厂批发价**（实测 ¥0.5–25.5），店主目标价位是**零售 ¥50–300**。
# 两者口径不同，直接比会得出「进价低所以好」的错误结论。真正要回答两件事：
#   ① 这份货要卖进目标带需要多少倍加价？（`required_markup`）
#   ② 按常见倍率加价、扣平台费与运费后，还符合「≥10% 否则一票否决」吗？
#      —— 直接复用本模块的 `compute_contribution`，不另写一套毛利公式。
#
# 纪律：店主 `price_band` 为 `None`（**明确不设限**），本段结果**不得**用于拒款；
# 报告里只能作参考信息。加价倍率是假设值，不是实测。

MARKUP_CONSERVATIVE = 3.5     # 基准批发→零售倍率（2026-10-20 店主拍板取 3.5）
MARKUP_AGGRESSIVE = 5.0       # 高倍率档（对照用，仍为假设）

# ---------- 运费口径：平均值 + 敏感性 ----------
# 运费是**唯一只能等实际采购才知道**的成本项：店主明确说「真正买了才知道」。
# 所以不能只报一个平均值就把结论钉死 —— 固定运费对低价件是致命的
# （¥3 运费对 ¥1 的货 = 吃掉 3 倍进价），必须给出「平均值上下浮动时结论会不会变」。
ASSUMED_SHIPPING_COST = 3.0              # 小件快递首重均值，**假设**，首批采购后回填
SHIPPING_COST_SOURCE = "ASSUMED_AVERAGE_PENDING_ACTUAL"
PLATFORM_FEE_RATE = 0.05                 # 默认估计，非全平台实际费率（PRD §8.3）
SHIPPING_SENSITIVITY_COSTS = (2.0, 2.5, 3.0, 3.5, 4.0)

ROBUST_ALWAYS_PASS = "ALWAYS_PASS"        # 任何运费档都通过 → 结论不依赖运费
ROBUST_SENSITIVE = "SENSITIVE"            # 结论随运费翻转 → 必须等实测
ROBUST_ALWAYS_REJECT = "ALWAYS_REJECT"    # 任何运费档都硬拒 → 运费再低也跑不通，可直接剔

POS_BELOW = "BELOW_BAND"          # 零售区间整体低于目标带下限
POS_WITHIN = "WITHIN_BAND"        # 整体落在带内
POS_ABOVE = "ABOVE_BAND"          # 整体高于带上限
POS_STRADDLE = "STRADDLES_BAND"   # 跨越带的边界
POS_UNKNOWN = "UNKNOWN"           # 缺价或未设价格带


def default_cost_cfg(shipping_cost=None) -> dict:
    """统一成本口径入口，避免各处各写一份 0.05 / 3.0。

    回填时机：首批真实采购拿到运费后，只需改 `ASSUMED_SHIPPING_COST`，
    报告与敏感性分析会一起跟着变（不要再散落硬编码）。
    """
    return {"platform_fee_rate": PLATFORM_FEE_RATE,
            "shipping_cost": (ASSUMED_SHIPPING_COST if shipping_cost is None
                              else float(shipping_cost))}


def _cost_band(price_low, price_high) -> tuple[float, float] | None:
    """整理进价区间；缺值不猜，非法价（≤0）视为无有效进价。"""
    def _f(v):
        try:
            return None if v is None else float(v)
        except (TypeError, ValueError):
            return None

    lo, hi = _f(price_low), _f(price_high)
    if lo is None and hi is None:
        return None
    if lo is None:
        lo = hi
    if hi is None or hi < lo:
        hi = lo
    if lo <= 0:
        return None
    return lo, hi


def estimate_retail(price_low, price_high=None, *, markup: float = MARKUP_CONSERVATIVE) -> dict:
    """按倍率把批发价换算成零售价区间。倍率非法直接抛错（配置错误不该被静默容忍）。"""
    m = float(markup)
    if m <= 0:
        raise ValueError(f"markup 必须为正数，收到 {markup!r}")
    band = _cost_band(price_low, price_high)
    if band is None:
        return {"retail_low": None, "retail_high": None, "markup": m,
                "cost_low": None, "cost_high": None, "reason": "缺有效进价"}
    lo, hi = band
    return {"retail_low": round(lo * m, 2), "retail_high": round(hi * m, 2), "markup": m,
            "cost_low": lo, "cost_high": hi, "reason": ""}


def required_markup(price_low, price_high, band_low) -> float | None:
    """把零售价推过目标带下限所需的**最小**加价倍率（按最高进价算，最乐观）。

    这是判断「货源档次是否匹配」的核心指标：2–4 倍属正常定价空间；
    10 倍以上要靠设计溢价硬拉；50 倍以上不现实（¥0.9 的戒指要 56 倍才够 ¥50）。
    """
    band = _cost_band(price_low, price_high)
    if band is None or band_low is None:
        return None
    try:
        target = float(band_low)
    except (TypeError, ValueError):
        return None
    if target <= 0:
        return None
    return round(target / band[1], 1)


def band_position(retail_low, retail_high, band) -> str:
    """零售区间相对目标价位带的位置。band 为空（店主不设限）→ UNKNOWN。"""
    if not band:
        return POS_UNKNOWN
    try:
        lo_band, hi_band = float(band[0]), float(band[1])
    except (TypeError, ValueError, IndexError):
        return POS_UNKNOWN
    if lo_band > hi_band:
        lo_band, hi_band = hi_band, lo_band
    try:
        rl = float(retail_low)
        rh = float(retail_high) if retail_high is not None else rl
    except (TypeError, ValueError):
        return POS_UNKNOWN
    if rh < lo_band:
        return POS_BELOW
    if rl > hi_band:
        return POS_ABOVE
    if rl < lo_band or rh > hi_band:
        return POS_STRADDLE
    return POS_WITHIN


def retail_economics(price_low, price_high=None, *, markup: float = MARKUP_CONSERVATIVE,
                     band=None, cfg: dict | None = None) -> dict:
    """一件货源的「零售估 / 贡献率 / 价位带落点 / 所需倍率」一次算全。

    贡献率复用 `compute_contribution`（含 5% 费率、¥3 运费、保守/乐观两档），
    仅把「售价」换成按倍率推导的零售价，**不改选款状态**。
    """
    est = estimate_retail(price_low, price_high, markup=markup)
    out = {**est, "band": list(band) if band else None, "band_position": POS_UNKNOWN,
           "required_markup": required_markup(price_low, price_high,
                                              band[0] if band else None),
           "contribution": None, "verdict": VERDICT_UNKNOWN,
           # 键始终存在（缺价时为 None），调用方不必为缺字段写分支
           "conservative_rate": None, "optimistic_rate": None}
    if est["retail_low"] is None:
        return out
    out["band_position"] = band_position(est["retail_low"], est["retail_high"], band)
    con = compute_contribution(price_low=est["retail_low"], price_high=est["retail_high"],
                               cost_low=est["cost_low"], cost_high=est["cost_high"],
                               currency="CNY", cost_currency="CNY", cfg=cfg,
                               match_level=MATCH_EXACT_SKU)
    out["contribution"] = con
    out["verdict"] = con.verdict
    out["conservative_rate"] = con.conservative_base_rate
    out["optimistic_rate"] = con.optimistic_base_rate
    return out


def summarize_retail(rows: list, *, band=None, cfg: dict | None = None,
                     markups: tuple = (MARKUP_CONSERVATIVE, MARKUP_AGGRESSIVE)) -> dict:
    """对一批合格款做价格可行性汇总，供报告直接渲染。

    rows 需含 `price_low` / `price_high`（可选 `product_id` / `title`）。
    """
    cfg = cfg or default_cost_cfg()
    items = []
    for r in rows:
        per = {m: retail_economics(r.get("price_low"), r.get("price_high"),
                                   markup=m, band=band, cfg=cfg) for m in markups}
        items.append({"product_id": r.get("product_id"), "title": r.get("title"),
                      "price_low": r.get("price_low"), "price_high": r.get("price_high"),
                      "required_markup": required_markup(
                          r.get("price_low"), r.get("price_high"), band[0] if band else None),
                      "by_markup": per})
    counts = {}
    for m in markups:
        counts[m] = {v: sum(1 for i in items if i["by_markup"][m].get("verdict") == v)
                     for v in (VERDICT_PASS, VERDICT_CAUTION, VERDICT_HARD_REJECT,
                               VERDICT_UNKNOWN)}
    return {"items": items, "markups": list(markups),
            "band": list(band) if band else None, "counts": counts,
            "shipping_cost": float(cfg.get("shipping_cost", ASSUMED_SHIPPING_COST)),
            "shipping_cost_source": SHIPPING_COST_SOURCE,
            "note": ("加价倍率为假设值，未计退货损耗与推广费；"
                     "运费为平均值假设（待首批采购回填）；"
                     "店主未设价格带，本表不参与选款判定")}


def shipping_sensitivity(rows: list, *, band=None, markup: float = MARKUP_CONSERVATIVE,
                         costs: tuple = SHIPPING_SENSITIVITY_COSTS) -> dict:
    """固定倍率、只改运费，看判定会不会翻转。

    为什么需要：运费是**唯一只能等实际采购才知道**的成本项，且对低价件是致命项
    （¥3 运费对 ¥1 的货＝吃掉 3 倍进价）。只报一个平均值等于把未知当已知；
    本函数回答「平均值上下浮动时，结论稳不稳」。

    `robust` 三档：
    - `ALWAYS_REJECT`：任何运费档都硬拒 → 运费再低也跑不通，可直接剔
    - `ALWAYS_PASS`：任何运费档都通过 → 结论不依赖运费
    - `SENSITIVE`：结论随运费变 → 必须等实测再定
    """
    costs = [float(c) for c in costs]
    if not costs:
        raise ValueError("costs 不能为空")

    items = []
    for r in rows:
        per = {c: retail_economics(r.get("price_low"), r.get("price_high"), markup=markup,
                                   band=band, cfg=default_cost_cfg(c))
               for c in costs}
        verdicts = {per[c].get("verdict") for c in costs}
        if verdicts == {VERDICT_HARD_REJECT}:
            robust = ROBUST_ALWAYS_REJECT
        elif verdicts == {VERDICT_PASS}:
            robust = ROBUST_ALWAYS_PASS
        else:
            robust = ROBUST_SENSITIVE
        # 硬拒 ↔ 非硬拒 的翻越点（取相邻两档的运费区间）
        flips = []
        for i in range(1, len(costs)):
            lo, hi = costs[i - 1], costs[i]
            prev = per[lo].get("verdict") == VERDICT_HARD_REJECT
            cur = per[hi].get("verdict") == VERDICT_HARD_REJECT
            if prev != cur:
                flips.append({"between": [lo, hi], "to": per[hi].get("verdict")})
        items.append({
            "product_id": r.get("product_id"), "title": r.get("title"),
            "price_low": r.get("price_low"), "price_high": r.get("price_high"),
            "required_markup": required_markup(r.get("price_low"), r.get("price_high"),
                                               band[0] if band else None),
            "by_cost": {c: {"retail_low": per[c].get("retail_low"),
                            "conservative_rate": per[c].get("conservative_rate"),
                            "verdict": per[c].get("verdict")} for c in costs},
            "robust": robust, "flips": flips,
        })

    counts_by_cost = {c: {v: sum(1 for i in items if i["by_cost"][c]["verdict"] == v)
                          for v in (VERDICT_PASS, VERDICT_CAUTION, VERDICT_HARD_REJECT,
                                    VERDICT_UNKNOWN)} for c in costs}
    robust_counts = {v: sum(1 for i in items if i["robust"] == v)
                     for v in (ROBUST_ALWAYS_PASS, ROBUST_SENSITIVE, ROBUST_ALWAYS_REJECT)}
    return {"markup": float(markup), "costs": costs, "band": list(band) if band else None,
            "items": items, "counts_by_cost": counts_by_cost, "robust_counts": robust_counts,
            "assumed_shipping_cost": ASSUMED_SHIPPING_COST}


__all__ = ["compute_contribution", "Contribution", "offer_is_expired",
           "is_usable_for_product_margin", "VERDICT_HARD_REJECT", "VERDICT_CAUTION",
           "VERDICT_PASS", "VERDICT_UNKNOWN", "MATCH_EXACT_SKU",
           "MATCH_VERIFIED_EQUIVALENT", "MATCH_POSSIBLE", "MATCH_CATEGORY_REFERENCE",
           "estimate_retail", "required_markup", "band_position", "retail_economics",
           "summarize_retail", "MARKUP_CONSERVATIVE", "MARKUP_AGGRESSIVE",
           "POS_BELOW", "POS_WITHIN", "POS_ABOVE", "POS_STRADDLE", "POS_UNKNOWN",
           "default_cost_cfg", "shipping_sensitivity", "ASSUMED_SHIPPING_COST",
           "SHIPPING_COST_SOURCE", "SHIPPING_SENSITIVITY_COSTS", "PLATFORM_FEE_RATE",
           "ROBUST_ALWAYS_PASS", "ROBUST_SENSITIVE", "ROBUST_ALWAYS_REJECT"]
