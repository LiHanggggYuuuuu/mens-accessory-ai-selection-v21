# -*- coding: utf-8 -*-
"""
链接有效性验证 (link_check) — 抓取后必跑（店主两次因"链接打不开"拒绝）

V2 升级（2026-10-11，PRD FR-04 §8.2）：由「二态 ok/not-ok」升级为**四态**——
  VALID / INVALID / REQUIRES_REVIEW / UNREACHABLE
修复 P09：原实现把超时/403 一律记失败、把 200 登录页当作成功。
判定逻辑与 SSRF 防护集中在 v2/links.py；本模块只做批量遍历与产物落盘，
并保持旧字段 `ok/status/reason` 兼容（scorecard 仍可读取）。

用法：
  python link_check.py --products data/input/product-scorecard/real_products.json [--timeout 10]
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
from v2.links import check_product_url  # noqa: E402


def check_url(url: str, timeout: int) -> dict:
    """探测单个 URL 可访问性，返回四态 + 旧字段兼容。

    state=VALID 才视为 ok=True（可进入推荐候选）。
    """
    res = check_product_url(url, timeout=timeout, read_body=False)
    return {
        "ok": res.ok,
        "status": res.status,
        "reason": res.reason,
        "state": res.state,
        "final_url": res.final_url,
        "hops": res.hops,
    }


def main():
    ap = argparse.ArgumentParser(description="链接有效性验证 - 商品链接可访问性检查")
    ap.add_argument("--products", required=True, help="候选商品 JSON 路径")
    ap.add_argument("--out", default=None, help="输出路径（默认同目录 _link_check.json）")
    ap.add_argument("--timeout", type=int, default=10, help="单链接超时秒数（默认 10）")
    args = ap.parse_args()

    with open(args.products, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if isinstance(raw, dict):
        raw = raw.get("data") or raw.get("items") or []
    products = [p for p in raw if isinstance(p, dict) and p.get("product_name")]

    results = []
    ok_count = 0
    for p in products:
        r = check_url(p.get("product_url"), args.timeout)
        r["product_name"] = p["product_name"]
        results.append(r)
        if r["ok"]:
            ok_count += 1
        print(f"  [{'OK ' if r['ok'] else 'BAD'}] {p['product_name'][:24]:<24} "
              f"{r.get('status') or '-'} {r['reason']}", file=sys.stderr)

    out = args.out or re.sub(r"_products\.json$", "_link_check.json", args.products)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)

    states = {}
    for r in results:
        states[r["state"]] = states.get(r["state"], 0) + 1
    print(json.dumps({
        "status": "OK",
        "total": len(results),
        "ok": ok_count,
        "bad": len(results) - ok_count,
        "states": states,
        "output": out,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
