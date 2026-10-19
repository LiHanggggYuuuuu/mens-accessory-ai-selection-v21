# -*- coding: utf-8 -*-
"""回填 1688 货源链接（方案 B：报告主链接切到货源）。

来源：v2_offers.payload.note 里的 detailUrl（匹配管线写入，27/27 可回溯）。
动作：把 detail_url / offer_id 写入 payload（幂等）；生成待人工确认清单
      data/batches/<batch>/sourcing_links.md 与 .json。

用法：python scripts/backfill_offer_links.py --batch-id FULL_20261011 [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2.store import BATCHES_DIR, Store  # noqa: E402

URL_RE = re.compile(r"(https://detail\.1688\.com/offer/(\d+)\.html)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--db-path", default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    store = Store(args.db_path)
    offers = store.list_offers(args.batch_id)
    filled, missing, already = [], [], 0
    for o in offers:
        # list_offers 返回 payload 原文（JSON 字符串），先解析再加字段
        raw = o.get("payload")
        if isinstance(raw, str):
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {}
        elif isinstance(raw, dict):
            payload = dict(raw)
        else:
            payload = {}
        if not o.get("product_key") or str(o["product_key"]).startswith("sub::"):
            continue
        if payload.get("detail_url"):
            already += 1
            continue
        m = URL_RE.search(payload.get("note") or "")
        if not m:
            missing.append(o["offer_key"])
            continue
        payload["detail_url"] = m.group(1)
        payload["offer_id"] = m.group(2)
        filled.append((o["offer_key"], o["product_key"], m.group(1), m.group(2)))
        if not args.dry_run:
            conn = __import__("v2.store", fromlist=["db_connect"]).db_connect(store.db_path)
            try:
                with conn:
                    conn.execute("UPDATE v2_offers SET payload=? WHERE offer_key=?",
                                 (json.dumps(payload, ensure_ascii=False), o["offer_key"]))
            finally:
                conn.close()
    # 生成人工确认清单（只列商品级、有货源的）
    rows = []
    for o in store.list_offers(args.batch_id):
        raw = o.get("payload")
        payload = json.loads(raw) if isinstance(raw, str) else (raw or {})
        if payload.get("detail_url") and o.get("product_key") \
                and not str(o["product_key"]).startswith("sub::"):
            rows.append({"product_key": o["product_key"],
                         "offer_id": payload.get("offer_id"),
                         "detail_url": payload["detail_url"],
                         "price_low": o.get("price_low"), "price_high": o.get("price_high"),
                         "match_level": o.get("match_level")})
    rows.sort(key=lambda r: r["product_key"])
    bdir = os.path.join(BATCHES_DIR, args.batch_id)
    os.makedirs(bdir, exist_ok=True)
    with open(os.path.join(bdir, "sourcing_links.json"), "w", encoding="utf-8") as f:
        json.dump({"batch_id": args.batch_id, "count": len(rows), "items": rows},
                  f, ensure_ascii=False, indent=1)
    md = [f"# 1688 货源链接核对清单 — {args.batch_id}", "",
          f"共 {len(rows)} 件。点开每个链接确认**在售/有库存**，全部确认后回复"
          f"「货源全部在售」，我会批量记录 24h 有效证据并重出报告。", ""]
    for i, r in enumerate(rows, 1):
        md.append(f"{i}. `{r['product_key']}` ¥{r['price_low']}｜{r['detail_url']}")
    with open(os.path.join(bdir, "sourcing_links.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md))
    print(json.dumps({"filled": len(filled), "already": already,
                      "missing": missing, "total_with_link": len(rows),
                      "dry_run": args.dry_run}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
