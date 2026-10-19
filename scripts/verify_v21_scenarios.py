# -*- coding: utf-8 -*-
"""V2.1 七类场景实测（不是「应该会」，是「跑过一遍」）。

覆盖：成功 / 无数据 / 无授权 / 预算耗尽 / 新类待确认 / 未知销量 / 无货源。
每项都调真实实现（contract / budget / discovery / selection / coverage），
结果写 `data/reports/V2.1_场景实测.md`，便于回执引用。

用法：python scripts/verify_v21_scenarios.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from v2 import config_v2, contract, discovery, selection  # noqa: E402
from v2.budget import BudgetLedger  # noqa: E402


def _ok() -> dict:
    r = contract.normalize_source_response(
        "shopme", {"data": {"items": [{"title": "钛钢男士古巴链", "price": 129}]}},
        {"http_status": 200, "platform": "taobao"})
    return {"name": "①成功", "expect": "OK + 有 items", "status": r["status"],
            "basis": r["classification_basis"], "items": len(r["items"]),
            "pass": r["status"] == "OK" and len(r["items"]) == 1}


def _empty() -> dict:
    r = contract.normalize_source_response(
        "shopme", {"data": {"items": []}}, {"http_status": 200, "platform": "taobao"})
    return {"name": "②无数据", "expect": "EMPTY（可补词，不是错误）", "status": r["status"],
            "basis": r["classification_basis"], "items": 0, "pass": r["status"] == "EMPTY"}


def _auth() -> dict:
    r = contract.normalize_source_response("shopme", {"detail": "Unauthorized"},
                                           {"http_status": 401})
    from v2.registry import get_source
    s = get_source("shopme")
    passed = (r["status"] == "AUTH_REQUIRED"
              and getattr(s, "auth_status", "") == "AUTH_REQUIRED"
              and getattr(s, "live_verified", True) is False)
    return {"name": "③无授权", "expect": "AUTH_REQUIRED + 注册表 auth=AUTH_REQUIRED + live_verified=false",
            "status": r["status"], "basis": r["classification_basis"],
            "registry_auth": getattr(s, "auth_status", None),
            "live_verified": getattr(s, "live_verified", None), "pass": passed}


def _quota() -> dict:
    tmp = tempfile.mkdtemp(prefix="v21budget_")
    cfg = config_v2.v2_config()
    cfg["total_request_budget"] = 3            # 小额度，便于触发耗尽
    cfg["enrich_reserve"] = 1
    cfg["explore_budget_ratio"] = 0.0
    led = BudgetLedger(os.path.join(tmp, "b.db"), "BQ", cfg)
    caps = config_v2.budget_buckets(cfg)
    allowed = []
    for i in range(caps["BASE_GAP"] + 1):
        allowed.append(led.reserve(task_id=f"t{i}", source_id="shopme",
                                   bucket="BASE_GAP", attempt=1, units=1)["allowed"])
    st = led.state()
    quota_resp = contract.normalize_source_response(
        "shopme", {"error": "daily quota exhausted"},
        {"http_status": 200, "error": "daily quota exhausted"})
    passed = (allowed[-1] is False and st["used"] == caps["BASE_GAP"]
              and quota_resp["status"] == "QUOTA_EXHAUSTED")
    return {"name": "④预算耗尽", "expect": "第 N+1 次拒绝 + 账本不重置 + QUOTA_EXHAUSTED",
            "status": quota_resp["status"], "basis": quota_resp["classification_basis"],
            "bucket_caps": caps, "used": st["used"], "remaining": st["remaining"],
            "last_allowed": allowed[-1], "pass": passed,
            "note": "重试复用原桶、缓存命中 units=0，账本只累加不重置"}


def _discovery() -> dict:
    scope = {"subcategories": ["项链"], "majors": {}}
    obs = [{"product_key": f"taobao:{i}", "title": f"狗牌项链 军牌风 第{i}款",
            "image_url": f"https://img/{i}.jpg"} for i in range(6)]
    one = discovery.validate_discovery_proposal({"word": "狗牌项链"}, obs, scope)
    few = discovery.validate_discovery_proposal({"word": "狗牌项链"}, obs[:2], scope)
    summ = discovery.discovery_summary([one], executed=True, scope=scope)
    passed = (one["status"] == "PENDING_CONFIRMATION" and one["affects_scope"] is False
              and few["status"] == "INSUFFICIENT_EVIDENCE"
              and summ["status"] == "EXECUTED" and summ["scope_unchanged"] is True)
    return {"name": "⑤新类待确认", "expect": "6款→PENDING_CONFIRMATION 且不改分母；2款→证据不足",
            "status": one["status"], "distinct": one["distinct_products"],
            "insufficient_case": few["status"], "scope_slots": summ["confirmed_slots"],
            "pass": passed}


def _unknown_sales() -> dict:
    item = contract.normalize_item(
        {"title": "钛钢男士项链", "price": 129, "sales": "热销商品",
         "product_id": "123", "platform": "taobao"},
        source_id="shopme", platform="taobao")
    passed = (item.get("monthly_sales") is None and item.get("sales_raw") == "热销商品"
              and item.get("competition_count") is None
              and item.get("observed_supply_count") is None)
    return {"name": "⑥未知销量", "expect": "monthly_sales=null 且保留原文；不写 0/1，不把样本数当竞争数",
            "monthly_sales": item.get("monthly_sales"),
            "sales_raw": item.get("sales_raw"),
            "competition_count": item.get("competition_count"),
            "observed_supply_count": item.get("observed_supply_count"), "pass": passed}


def _no_sourcing() -> dict:
    cfg = config_v2.v2_config()
    prod = {"product_key": "taobao:999", "platform": "taobao", "title": "设计感钛钢古巴链",
            "subcategory_id": "古巴链", "classification_status": "CONFIRMED",
            "image_url": "https://img/x.jpg",
            "visual": {"status": "ok", "visual_score": 16, "audience_fit": "yes"},
            "observed_at": "2099-01-01T00:00:00+08:00"}
    # 有新鲜可售证据、**没有** 1688 货源：选款应通过，采购不应就绪（AC14）
    from datetime import datetime, timezone
    fresh = (datetime.now(timezone.utc) - __import__("datetime").timedelta(hours=2)) \
        .strftime("%Y-%m-%dT%H:%M:%S+00:00")
    evidence = [{"evidence_id": "ev-link", "field": "link_state",
                 "value": {"state": "VALID", "method": "http_head"},
                 "captured_at": fresh, "product_key": "taobao:999"}]
    sel = selection.evaluate_selection(prod, evidence, cfg)
    pur = selection.purchase_ready(sel, {"product_grade_offer": False}, margin_passed=None)
    passed = (sel["selection_status"] == "SELECTED" and pur["purchase_ready"] is False
              and "P01_PRODUCT_GRADE_OFFER" in pur["missing"])
    return {"name": "⑦无货源", "expect": "仍可 SELECTED；purchase_ready=false 且列出缺项",
            "selection": sel["selection_status"], "purchase_ready": pur["purchase_ready"],
            "missing": pur["missing"], "pass": passed}


def main() -> int:
    rows = [_ok(), _empty(), _auth(), _quota(), _discovery(), _unknown_sales(), _no_sourcing()]
    ok = sum(1 for r in rows if r["pass"])
    out_dir = os.path.join(BASE, "data", "reports")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "V2.1_场景实测.md")
    lines = ["# V2.1 七类场景实测", "",
             f"共 {len(rows)} 项，通过 {ok} 项。生成命令：`python scripts/verify_v21_scenarios.py`", "",
             "| 场景 | 期望 | 实测 | 判定 |", "|---|---|---|---|"]
    for r in rows:
        got = {k: v for k, v in r.items() if k not in ("name", "expect", "pass")}
        lines.append(f"| {r['name']} | {r['expect']} | `{json.dumps(got, ensure_ascii=False)}` | "
                     f"{'PASS' if r['pass'] else 'FAIL'} |")
    lines += ["", "> 口径：以上均为对真实实现的调用结果，不是预期描述。"
                  "④ 的额度账本用临时库，跑完即弃，不影响 `data/selection.db`。"]
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    print(json.dumps({"ok": ok == len(rows), "passed": ok, "total": len(rows),
                      "path": path,
                      "detail": [{"name": r["name"], "pass": r["pass"]} for r in rows]},
                     ensure_ascii=False, indent=2))
    return 0 if ok == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
