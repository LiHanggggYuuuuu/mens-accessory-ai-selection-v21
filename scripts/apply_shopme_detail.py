# -*- coding: utf-8 -*-
"""把 Shopme seo-summary 详情写进证据库（免鉴权详情补充）。

背景：`/mcp/goods/detail` 需官方 API key（401），但 `GET /unified/goods/seo-summary`
仍免鉴权可用，能给出：真实平台 URL、价格/原价/折扣价、变体数、在库数、多图、店铺。

本脚本把 `scripts/shopme_detail.mjs` 的产出落成 `v2_evidence` 的 `shopme_detail` 字段，
供 analyze 时消费（补图、补价格、修正链接域名）。

用法：
  python scripts/apply_shopme_detail.py --batch-id FULL_20261011 --detail <detail.json> [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from v2.enrich import _evidence  # noqa: E402
from v2.schemas import API_OBSERVED  # noqa: E402
from v2.store import Store  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--detail", required=True, help="shopme_detail.mjs 的输出 JSON")
    ap.add_argument("--db-path", default=None)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    raw = json.loads(Path(a.detail).read_text(encoding="utf-8"))
    items = raw.get("items") or {}
    ok_items = {k: v for k, v in items.items() if isinstance(v, dict) and v.get("ok")}
    print(f"详情文件：{len(items)} 条，可用 {len(ok_items)} 条")

    store = Store(a.db_path)
    existing = {e["product_key"] for e in store.list_evidence(a.batch_id)
                if e.get("field") == "shopme_detail"}

    evs, skipped, host_stat = [], 0, {}
    for pid, d in ok_items.items():
        pk = f"taobao:{pid}"
        url = d.get("product_url") or ""
        if not url:
            skipped += 1
            continue
        host_stat[d.get("true_host") or "?"] = host_stat.get(d.get("true_host") or "?", 0) + 1
        value = {
            "product_id": pid,
            "product_url": url,
            "true_host": d.get("true_host"),
            "price": d.get("price"),
            "price_original": d.get("price_original"),
            "deal_price": d.get("deal_price"),
            "variant_count": d.get("variant_count"),
            "in_stock_count": d.get("in_stock_count"),
            "image_count": d.get("image_count"),
            "images": (d.get("images") or [])[:5],
            "sku_count": d.get("sku_count"),
            "shop_name": ((d.get("shop") or {}).get("name") or ""),
            "sales_volume": d.get("sales_volume"),
            "method": "shopme_seo_summary",
            "method_version": "2026-10-18",
            "endpoint": "GET /unified/goods/seo-summary",
        }
        evs.append(_evidence(
            a.batch_id, pk, "shopme_detail", value, API_OBSERVED, "shopme_seo_summary",
            reference=url,
            note=f"免鉴权详情补充；真实平台域名 {d.get('true_host')}"))

    print(f"待写入 {len(evs)} 条（已有 {len(existing)} 条将按内容覆盖），跳过 {skipped}")
    print("真实平台域名分布:", host_stat)
    if a.dry_run:
        for e in evs[:3]:
            print(" 样例:", e.product_key, json.dumps(e.value, ensure_ascii=False)[:150])
        return 0
    n = store.insert_evidence(a.batch_id, evs)
    print(f"已写入 {n} 条 shopme_detail 证据")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
