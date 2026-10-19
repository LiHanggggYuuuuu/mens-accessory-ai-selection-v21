# -*- coding: utf-8 -*-
"""竞品快照差异（PRD §16 T32）。

原实现的两个问题：

1. **把「本次没抓到」当成「商品下架」**。抓取抓一半时，上期有、本期没有的商品
   会被默默当成消失。V2 只在**本次覆盖已确认完整**、且该商品被**明确确认不存在**
   时才判下架；否则一律进 `unavailable`（原因：本次未覆盖）。
2. **销量口径不同也照比**。上期是「累计销量」、本期是「近30天销量」时环比没有意义，
   会报出假的暴涨/暴跌。V2 要求两期 `sales_metric_window` 一致才做增长比较，
   否则记 `NOT_COMPARABLE`，不下结论。

本模块是纯函数，不碰数据库，便于契约测试。
"""
from __future__ import annotations

from decimal import Decimal

DROP_THRESHOLD = Decimal("0.05")
SURGE_THRESHOLD = Decimal("0.50")

COVERAGE_COMPLETE = "COMPLETE"
COVERAGE_PARTIAL = "PARTIAL"

REASON_NOT_IN_CURRENT_CRAWL = "NOT_IN_CURRENT_CRAWL"
REASON_CONFIRMED_GONE = "CONFIRMED_GONE"
REASON_METRIC_WINDOW_MISMATCH = "SALES_METRIC_WINDOW_MISMATCH"
REASON_NO_BASELINE = "NO_BASELINE"


def _dec(v) -> Decimal | None:
    if v in (None, "", "None"):
        return None
    try:
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        return None


def diff_shop(prev_rows: list, cur_rows: list, *, coverage: str = COVERAGE_COMPLETE,
              prev_window: str | None = None, cur_window: str | None = None) -> dict:
    """对比同一店铺两期快照。"""
    prev_by_name = {r.get("product_name"): r for r in prev_rows if r.get("product_name")}
    cur_by_name = {r.get("product_name"): r for r in cur_rows if r.get("product_name")}
    complete = (coverage == COVERAGE_COMPLETE)
    windows_match = (prev_window or "UNKNOWN") == (cur_window or "UNKNOWN") \
        and (prev_window or "UNKNOWN") != "UNKNOWN"

    new_arrivals, price_drops, surge_alerts, unavailable, notes = [], [], [], [], []
    if not complete:
        notes.append("本次抓取未完整：上期有、本期未见的商品不判下架，仅列入 unavailable")
    if not windows_match and prev_rows:
        notes.append(f"销量口径不一致（上期 {prev_window or '未知'} / 本期 "
                     f"{cur_window or '未知'}）：本期不做销量增长比较，不报暴涨")

    for name, cur in cur_by_name.items():
        prev = prev_by_name.get(name)
        if prev is None:
            new_arrivals.append({"product_name": name, "price": cur.get("price"),
                                 "note": "上期未出现" if complete
                                 else "上期未出现（本期覆盖不完整，仍可确认是新增）"})
            continue
        cp, pp = _dec(cur.get("price")), _dec(prev.get("price"))
        if pp is not None and cp is not None and pp > 0 and Decimal(0) < cp <= pp * (1 - DROP_THRESHOLD):
            price_drops.append({"product_name": name, "from_price": float(pp),
                                "to_price": float(cp),
                                "drop_pct": f"{int((pp - cp) / pp * 100)}%"})
        cv_raw = cur.get("sales_volume")
        pv_raw = prev.get("sales_volume")
        cv, pv = _dec(cv_raw), _dec(pv_raw)
        # 只有两期销量口径**都被声明且一致**时才做增长比较
        if not windows_match:
            if cv is not None and pv is not None:
                notes.append(f"{name}: 销量口径不同/未声明，未做增长判断"
                             f"（{REASON_METRIC_WINDOW_MISMATCH}）")
            continue
        if pv is None or pv <= 0 or cv is None:
            continue
        if cv >= pv * (1 + SURGE_THRESHOLD):
            surge_alerts.append({"product_name": name, "sales_volume": float(cv),
                                 "prev_sales_volume": float(pv),
                                 "metric_window": cur_window,
                                 "action": "建议触发评分（竞品同口径销量显著增长，可能为选品盲区）"})

    for name, prev in prev_by_name.items():
        if name in cur_by_name:
            continue
        confirmed_gone = complete and bool(prev.get("confirmed_absent"))
        unavailable.append({
            "product_name": name,
            "reason": REASON_CONFIRMED_GONE if confirmed_gone else REASON_NOT_IN_CURRENT_CRAWL,
            "action": "可判为下架/移除" if confirmed_gone
                      else "仅说明本次未抓到，**不得**据此判下架；需下轮复核",
        })

    return {"coverage": coverage, "windows_match": windows_match,
            "new_arrivals": new_arrivals, "price_drops": price_drops,
            "surge_alerts": surge_alerts, "unavailable": unavailable,
            "notes": notes}


def diff_snapshots(prev_shops: dict, cur_shops: dict, *, coverage: str = COVERAGE_COMPLETE,
                   windows: dict | None = None) -> dict:
    """prev_shops / cur_shops: {shop_name: {"products": [...], "sales_metric_window": str}}"""
    windows = windows or {}
    out = {"coverage": coverage, "shops": {}, "new_arrivals": [], "price_drops": [],
           "surge_alerts": [], "unavailable": [], "notes": []}
    for shop in sorted(set(prev_shops) | set(cur_shops)):
        p = (prev_shops.get(shop) or {}).get("products") or []
        c = (cur_shops.get(shop) or {}).get("products") or []
        pw = windows.get(shop, (None, None))[0] if isinstance(windows.get(shop), tuple) \
            else (prev_shops.get(shop) or {}).get("sales_metric_window")
        cw = windows.get(shop, (None, None))[1] if isinstance(windows.get(shop), tuple) \
            else (cur_shops.get(shop) or {}).get("sales_metric_window")
        d = diff_shop(p, c, coverage=coverage, prev_window=pw, cur_window=cw)
        out["shops"][shop] = d
        for k in ("new_arrivals", "price_drops", "surge_alerts", "unavailable"):
            for item in d[k]:
                out[k].append(dict(item, shop_name=shop))
        out["notes"] += [f"{shop}: {n}" for n in d["notes"]]
    return out
