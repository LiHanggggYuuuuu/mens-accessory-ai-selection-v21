# -*- coding: utf-8 -*-
"""逐源真实联调（恢复方案 §8 任务 10）。

对指定小类各发起一次真实搜索，逐项核验：
- 返回码（OK/EMPTY/AUTH/RATE/UNSUPPORTED…）
- 商品 ID 是否稳定、价格能否解析
- 是否有图片字段（1688 search 实测无 image）
- 分页能力（search 无 page 参数，单次约 20 条）
- 1688 自带 stats（totalSales / last30DaysSales / goodRates / categoryName）覆盖率

用法：
    python scripts/verify_sources.py --subs 耳夹,戒指,袖扣
"""
from __future__ import annotations

import argparse
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from v2 import sourcing1688  # noqa: E402
from v2.sourcing_round import filter_relevant, query_for  # noqa: E402


def _num(text):
    try:
        return float(str(text).replace("+", "").replace(",", ""))
    except (TypeError, ValueError):
        return None


def check_one(sid: str, limit: int = 3) -> dict:
    q = query_for(sid)
    oc, rows = sourcing1688.search_category(q, limit=limit, timeout=60)
    kept, dropped = filter_relevant(rows, sid)
    cats = {}
    stats_n = 0
    with_image = 0
    ids, prices = [], []
    for it in oc.items:
        st = it.get("stats") or {}
        if st.get("totalSales") is not None:
            stats_n += 1
        if any(k in it for k in ("image", "imageUrl", "picUrl")):
            with_image += 1
        cn = (st.get("categoryName") or "").strip()
        if cn:
            cats[cn] = cats.get(cn, 0) + 1
        if it.get("id"):
            ids.append(str(it["id"]))
        p = sourcing1688.clean_price(it.get("price"))
        if p is not None:
            prices.append(p)
    return {
        "subcategory": sid, "query": q, "code": oc.code, "count": len(oc.items),
        "unique_ids": len(set(ids)), "price_parsed": len(prices),
        "price_min": min(prices) if prices else None,
        "price_max": max(prices) if prices else None,
        "with_image_field": with_image, "with_stats": stats_n,
        "stats_ratio": round(stats_n / max(1, len(oc.items)), 3),
        "category_names": dict(sorted(cats.items(), key=lambda x: -x[1])[:4]),
        "relevant": len(kept), "off_topic_dropped": dropped,
        "message": oc.message[:120],
        "pagination": "search 子命令无分页参数（单次约 20 条）",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--subs", default="耳夹,戒指,袖扣")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    subs = [s.strip() for s in a.subs.replace("，", ",").split(",") if s.strip()]
    results = [check_one(s) for s in subs]
    payload = {"checked": len(results), "results": results}
    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
    print(json.dumps(payload, ensure_ascii=False, indent=1))
    return 0 if all(r["code"] in ("OK", "EMPTY") for r in results) else 2


if __name__ == "__main__":
    sys.exit(main())
