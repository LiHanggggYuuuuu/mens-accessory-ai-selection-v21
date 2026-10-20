# -*- coding: utf-8 -*-
"""10 小类试点：不依赖 Shopme 的义乌购商品级选品验收（PRD 补充 §5）。

范围与纪律
----------
- 只采**真实观测**（义乌购站内搜索 + 详情），fixture 不参与结果；
- 独立数据库/缓存/报告目录：`data/pilot_no_shopme/`，不读写生产库；
- 每小类目标 3 个**不同合格款式**（视觉 ≥12/20、品类匹配、非服装、非明确女款、
  7 天内有商品级可售证据、同款只计 1 款）；
- 只报漏斗与缺口，不因未达标而降低门槛，也不把「没抓到」写成「没有货」。

用法：
    python scripts/pilot_no_shopme.py                 # 全量 10 类
    python scripts/pilot_no_shopme.py --only 耳夹,裤链
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, os.path.join(BASE_DIR, "skills", "product-scorecard", "scripts"))

from v2 import (browser_check, config_v2, identity, link_probe, pricing, selection,
                taxonomy, visual, yiwugo)  # noqa: E402
from v2.categories import load_registry  # noqa: E402
from v2.store import Store  # noqa: E402

PILOT_ROOT = os.path.join(BASE_DIR, "data", "pilot_no_shopme")
# 产物隔离：PILOT_OUT_TAG 非空时，raw/reports/db 全部落到该标记的子路径，
# 正式跑（run2）与补充采样（如 widen）互不覆盖。
OUT_TAG = os.environ.get("PILOT_OUT_TAG", "").strip()

DB_PATH = (os.path.join(PILOT_ROOT, "db", f"pilot_{OUT_TAG}.db") if OUT_TAG
           else os.path.join(PILOT_ROOT, "db", "pilot.db"))
RAW_DIR = os.path.join(PILOT_ROOT, "raw", OUT_TAG) if OUT_TAG else os.path.join(PILOT_ROOT, "raw")
REPORT_DIR = (os.path.join(PILOT_ROOT, "reports", OUT_TAG) if OUT_TAG
              else os.path.join(PILOT_ROOT, "reports"))
CACHE_DIR = os.path.join(PILOT_ROOT, "cache")

BATCH_ID = "PILOT_NO_SHOPME_20261019"
TARGET = 3
# 报告用的**参考**价位带：店主口述目标成交价 ¥50–300。
# 注意这不是配置闸门——`price_band` 保持 None（明确不设限），
# 本常量只用于「批发价能不能做成这个价位」的信息性测算，绝不参与合格判定。
REFERENCE_PRICE_BAND = (50, 300)
SAMPLE_CN = {
    selection.SAMPLE_NOT_REQUESTED: "未索样",
    selection.SAMPLE_REQUESTED: "已索样",
    selection.SAMPLE_RECEIVED: "已到样",
    selection.SAMPLE_VERIFIED: "已验样",
    selection.SAMPLE_REJECTED: "样不合格",
}
# 运行标记：run1 因视觉额度浪费 + 瞬时失败被判定不可用（产物已备份），run2 起带重试
RUN_TAG = os.environ.get("PILOT_RUN_TAG") or OUT_TAG or "run2"

# (小类, 期望大类, 搜索词序列)；大类用于核对分类口径，不改分类池
PILOT_SUBS = [
    ("贝雷帽", "头饰", ["贝雷帽 男", "贝雷帽"]),
    ("耳夹", "耳饰", ["耳夹 男", "耳夹"]),
    ("毛衣链", "颈饰", ["毛衣链 男", "毛衣链"]),
    ("护腕", "腕饰", ["护腕 男", "运动护腕"]),
    ("开口戒", "指饰", ["开口戒 男", "开口戒指"]),
    ("裤链", "腰饰", ["裤链 男", "金属裤链"]),
    ("潮袜", "脚部", ["潮袜 男", "中筒袜 男"]),
    ("肩章", "服饰小物", ["肩章 男", "肩章"]),
    ("屁帘", "挂饰", ["屁帘 男", "屁帘"]),
    ("bandana", "颈巾方巾", ["bandana 男", "bandana"]),
]

MAX_DETAIL_PER_SUB = int(os.environ.get("PILOT_DETAIL_PER_SUB", 6))   # 与视觉额度对齐，避免「查了详情却无视觉额度」
MAX_VISUAL_PER_SUB = int(os.environ.get("PILOT_VISUAL_PER_SUB", 6))   # 每类最多 6 件进视觉（额度是「件/批」）
SEARCH_PAGES = 2
DETAIL_INTERVAL = 0.8
# 视觉调用是**瞬时性**失败（实测同一张图重试即成功），必须重试：
# 不重试会把「调用失败」误记成「视觉不达标」，直接压低合格款数。
VISUAL_RETRY_BACKOFF = (5, 15)   # 第 2、3 次尝试前的等待秒数（共最多 3 次尝试）
# 每件重复评估次数：>1 时取中位数（实测单次评分 σ≈2.26，20% 跨门槛翻转）。
# 注意：cost 按倍数增长，额度仍按「件」计，但真实调用次数 = 件数 × repeats。
VISUAL_REPEATS = int(os.environ.get("PILOT_VISUAL_REPEATS", 1))


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def _dump(path: str, payload) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


MALE_MARKERS = ("男款", "男士", "男生", "男装", "男", "男友", "潮男", "unisex", "中性")
REJECT_WORDS = ("情侣", "学生", "韩版", "女款", "女士", "女")


def audience_flags(title: str) -> tuple[bool, bool]:
    """返回 (female_only, needs_review)。

    只按标题做确定性判断：出现女性词且无男性标记 → 明确女款；
    出现拒绝词（情侣/学生/韩版）→ 需店主复核（不直接判死）。
    """
    t = (title or "").lower()
    male = any(m.lower() in t for m in MALE_MARKERS)
    female_words = ("女款", "女士", "女性", "女生", "女")
    female = any(w in title for w in female_words)
    female_only = female and not male
    needs_review = any(w in t for w in (r.lower() for r in REJECT_WORDS[:3]))
    return female_only, needs_review


def collect_sub(session, sub: str, keywords: list) -> dict:
    """抓取并筛选该小类的候选（只保留标题确实属于目标小类的商品）。"""
    raw_items: dict = {}
    queries = []
    for kw in keywords:
        if len(raw_items) >= MAX_DETAIL_PER_SUB * 3:
            break
        try:
            res = yiwugo.search(session, kw, pages=SEARCH_PAGES, page_size=60,
                                interval=3.0, start_page=1)
        except yiwugo.YiwugoError as exc:
            queries.append({"query": kw, "status": "FAILED", "code": exc.code,
                            "message": exc.message})
            continue
        _dump(os.path.join(RAW_DIR, f"{sub}__{kw.replace(' ', '_')}.json"), res)
        queries.append({"query": kw, "status": res["status"], "unique": res["unique_count"],
                        "numfound": (res["pages"] or [{}])[0].get("numfound"),
                        "errors": res["errors"]})
        for it in res["items"]:
            raw_items.setdefault(it["product_id"], it)
        if sum(1 for it in raw_items.values()
               if taxonomy.classify_subcategory(it["title"])[0] == sub) >= MAX_DETAIL_PER_SUB * 2:
            break

    matched, rejected = [], {"apparel": 0, "other_category": 0, "female_only": 0,
                             "no_image": 0}
    for it in raw_items.values():
        sid, _kw = taxonomy.classify_subcategory(it["title"])
        if taxonomy.is_apparel(it["title"]):
            rejected["apparel"] += 1
            continue
        if sid != sub:
            rejected["other_category"] += 1
            continue
        female_only, needs_review = audience_flags(it["title"])
        if female_only:
            rejected["female_only"] += 1
            continue
        if not it.get("image_url"):
            rejected["no_image"] += 1
            continue
        it = dict(it)
        it["audience_needs_review"] = needs_review
        matched.append(it)
    return {"sub": sub, "raw": len(raw_items), "matched": matched,
            "rejected": rejected, "queries": queries}


def fetch_detail(session, it: dict) -> dict:
    rec = dict(it)
    try:
        detail = yiwugo.detail(session, it["product_id"])
    except yiwugo.YiwugoError as exc:
        rec["detail_error"] = {"code": exc.code, "message": exc.message}
        rec["availability"] = {"state": yiwugo.AVAIL_UNKNOWN, "reason": f"详情失败: {exc.code}"}
        return rec
    rec.update({k: detail[k] for k in
                ("image_urls", "price_low", "price_high", "start_num", "spec", "material",
                 "sku_count", "sku_stock", "availability", "sell_counts", "detail_observed_at")})
    av = dict(rec.get("availability") or {})
    if not av.get("tier"):
        av["tier"] = yiwugo.availability_tier(
            state=av.get("state") or yiwugo.AVAIL_UNKNOWN,
            sku_count=int(rec.get("sku_count") or 0),
            sku_stock=int(rec.get("sku_stock") or 0))
        rec["availability"] = av
    if detail.get("image_url"):
        rec["image_url"] = detail["image_url"]
        rec["price"] = detail.get("price_low")
    return rec


VISUAL_STATS = {"items": 0, "attempts": 0, "recovered": 0}


def _assess_once(it: dict):
    import visual_assess  # noqa: E402  skills/product-scorecard/scripts
    return visual_assess.assess_one({"product_name": it["title"],
                                     "image_url": it["image_url"]})


def assess_visual(items: list, cfg: dict, budget_left: int | None = None) -> dict:
    """按小类上限评估；瞬时失败重试，仍失败如实记 missing 并保留原因。

    额度口径：`visual_call_limit` 是「件/批」，同一件重试或重复评估不额外占额度。
    `budget_left` 是本批**剩余件额度**，由主循环逐类递减——只靠每类上限时，
    参数一调（10 类 × 10 件）就会冲破全批总额度。
    """
    limit = min(MAX_VISUAL_PER_SUB, int(cfg.get("visual_call_limit", 60)))
    if budget_left is not None:
        limit = min(limit, max(0, int(budget_left)))
    out = {}
    for it in items[:limit]:
        if VISUAL_REPEATS > 1:
            # 稳定性模式：一件评 N 次取中位数（失败样本不补 0）
            import visual_assess  # noqa: E402

            r = visual_assess.assess_stable(
                {"product_name": it["title"], "image_url": it["image_url"]},
                repeats=VISUAL_REPEATS, interval=2.0, threshold=12)
            VISUAL_STATS["attempts"] += int(r.get("attempts") or VISUAL_REPEATS)
            VISUAL_STATS["items"] += 1
            if r.get("status") != "ok":
                VISUAL_STATS["recovered"] += 0
            out[it["product_key"]] = r
            _log(f"    visual {it['product_id']} -> {r.get('status')} "
                 f"{r.get('visual_score', '-')} 样本{r.get('samples')} "
                 f"pass_ratio={r.get('pass_ratio')}")
            continue

        r, attempts = None, 0
        for wait in (0,) + VISUAL_RETRY_BACKOFF:
            if wait:
                time.sleep(wait)
            attempts += 1
            VISUAL_STATS["attempts"] += 1
            r = _assess_once(it)
            if r.get("status") == "ok":
                if attempts > 1:
                    VISUAL_STATS["recovered"] += 1
                break
        VISUAL_STATS["items"] += 1
        r = dict(r or {"status": "missing", "reason": "未返回结果"})
        r["attempts"] = attempts
        out[it["product_key"]] = r
        _log(f"    visual {it['product_id']} -> {r.get('status')} "
             f"{r.get('visual_score', '-')} (尝试 {attempts}) "
             f"{'' if r.get('status') == 'ok' else r.get('reason', '')[:60]}")
    return out


def mark_style_representatives(rows: list) -> None:
    """同簇只计 1 款，且由该簇里**最强**的一件当代表（原地修改 rows）。

    坑（2026-10-19 实测）：按遇到顺序取代表，会让低分件占住簇、高分件被判重复丢掉
    （裤链 13 分被 11 分挤掉、耳夹 12 分被 10 分挤掉），直接少算合格款。
    """
    seen = set()
    order = sorted(rows, key=lambda r: (
        -(r.get("visual_score") if r.get("visual_score") is not None else -1),
        0 if r.get("availability") == selection.AVAIL_AVAILABLE else 1,
    ))
    for r in order:
        cid = r.get("style_cluster")
        r["style_representative"] = True
        if cid and cid in seen:
            r["style_representative"] = False
            r["dedup_note"] = "与已计款式同簇（颜色/尺码/重复链接），不重复计数"
            if r.get("selection_status") == selection.SELECTED:
                r["selection_status"] = "SELECTED_DUPLICATE_CLUSTER"
        elif cid:
            seen.add(cid)
    for r in rows:                       # 输出仍按原顺序，仅代表权变了
        r.setdefault("style_representative", True)


def evaluate_sub(sub: str, candidates: list, cfg: dict, store: Store, reg,
                 visual_budget_left: int | None = None) -> dict:
    session = yiwugo.new_session()
    detailed = []
    for i, it in enumerate(candidates[:MAX_DETAIL_PER_SUB]):
        if i:
            time.sleep(DETAIL_INTERVAL)
        detailed.append(fetch_detail(session, it))
        _dump(os.path.join(RAW_DIR, f"{sub}__detail__{it['product_id']}.json"),
              detailed[-1])

    visual_map = assess_visual(detailed, cfg, budget_left=visual_budget_left)

    rows, evidence_rows = [], []
    for it in detailed:
        pk = it["product_key"]
        in_budget = pk in visual_map
        vis = visual_map.get(pk) or {"status": "missing", "reason": "未进入视觉额度（超出每类上限）"}
        av = it.get("availability") or {"state": yiwugo.AVAIL_UNKNOWN, "reason": "无详情"}
        ts = it.get("detail_observed_at") or it["observed_at"]
        evidence = [{
            "evidence_id": f"EV-PILOT-{pk}-{ts}",
            "product_key": pk, "subcategory_id": sub, "field": "availability",
            "value": {"state": av["state"], "reason": av.get("reason", ""),
                      "method": av.get("method", "PLATFORM_DETAIL"),
                      "detail_evidence": av.get("evidence", {})},
            "kind": "API_OBSERVED", "source_id": "yiwugo", "captured_at": ts,
            "reference": it.get("product_url", ""),
        }, {
            "evidence_id": f"EV-PILOT-LINK-{pk}-{ts}",
            "product_key": pk, "subcategory_id": sub, "field": "link_state",
            "value": {"state": "VALID" if av["state"] == yiwugo.AVAIL_AVAILABLE else "REQUIRES_REVIEW",
                      "reason": av.get("reason", ""), "method": "PLATFORM_DETAIL"},
            "kind": "API_OBSERVED", "source_id": "yiwugo", "captured_at": ts,
            "reference": it.get("product_url", ""),
        }]
        evidence_rows.extend(evidence)

        product = {
            "product_key": pk, "platform": "yiwugo", "title": it["title"],
            "subcategory_id": sub,
            # 来源未声明类目：标题匹配 + 以该类为检索目标 → QUERY_TARGET（不冒充 CONFIRMED）
            "classification_status": "QUERY_TARGET",
            "image_url": it.get("image_url"),
            "audience_female_only": False,      # 已在 collect_sub 硬剔除
            "audience_needs_review": it.get("audience_needs_review", False),
            "is_apparel": False,
            "visual": {"status": "ok" if vis.get("status") == "ok" else "missing",
                       "visual_score": vis.get("visual_score"),
                       "style_tag": vis.get("style_tag")},
            "dedup_status": identity.DEDUP_UNIQUE,
            "observed_at": it.get("observed_at"),
        }
        res = selection.evaluate_selection(product, evidence, cfg, reg=reg)
        rows.append({
            "product_key": pk, "product_id": it["product_id"], "title": it["title"],
            "image_url": it.get("image_url"), "product_url": it.get("product_url"),
            "price_low": it.get("price_low"), "price_high": it.get("price_high"),
            "start_num": it.get("start_num"), "sku_stock": it.get("sku_stock"),
            "spec": it.get("spec"), "material": it.get("material"),
            "visual_score": res.get("visual_score"), "visual_status": vis.get("status"),
            "visual_reason": vis.get("reason"), "visual_attempts": vis.get("attempts", 0),
            "visual_reason_code": vis.get("reason_code"),
            "visual_in_budget": in_budget,
            "visual_samples": vis.get("samples"),
            "visual_pass_ratio": vis.get("pass_ratio", vis.get("agreement")),
            "visual_unstable": bool(vis.get("unstable")),
            "style_tag": vis.get("style_tag"),
            "availability": res.get("availability_status"),
            "availability_reason": res.get("availability_reason"),
            "availability_tier": (it.get("availability") or {}).get("tier"),
            "selection_status": res.get("selection_status"),
            "selection_reason": res.get("selection_reason"),
            "qualified_pending_availability": res.get("qualified_pending_availability"),
            "rule_results": res.get("rule_results"),
            "style_cluster": identity.style_cluster_key(it["title"], it.get("image_url")),
            "observed_at": it.get("observed_at"),
        })

    # 款式去重：同簇只计 1 款，由该簇里最强的一件当代表
    mark_style_representatives(rows)

    # 落库（独立 DB）
    from v2.identity import Observation

    obs = [Observation(source_id="yiwugo", platform="yiwugo",
                       platform_product_id=r["product_id"], product_url=r["product_url"],
                       title=r["title"],
                       price_raw=str(r["price_low"] if r["price_low"] is not None else ""),
                       image_urls=[r["image_url"]] if r["image_url"] else [],
                       primary_subcategory_id=sub,
                       classification_status="QUERY_TARGET",
                       observed_at=r["observed_at"], batch_id=BATCH_ID,
                       raw_ref=f"raw/{sub}__detail__{r['product_id']}.json",
                       extras={"shop_name": "", "moq": r["start_num"],
                               "spec": r["spec"], "material": r["material"],
                               "price_high_reported": r["price_high"]})
            for r in rows]
    dedup = identity.dedupe(obs)
    store.upsert_products(BATCH_ID, dedup.groups)
    store.insert_observations(BATCH_ID, dedup.groups)
    store.insert_evidence(BATCH_ID, evidence_rows)
    for i, r in enumerate(rows):
        store.save_assessment(BATCH_ID, r["product_key"], 1, r)

    selected = [r for r in rows if r["selection_status"] == selection.SELECTED
                and r["style_representative"]]
    pending = [r for r in rows if r.get("qualified_pending_availability")]
    research = [r for r in rows if (r["visual_score"] or 0) >= cfg.get("research_min_visual", 8)
                and (r["visual_score"] or 0) < cfg.get("selection_min_visual", 12)]
    return {
        "subcategory": sub,
        "funnel": {
            "raw_unique": None,   # 由调用方填入
            "detail_checked": len(rows),
            "visual_ok": sum(1 for r in rows if r["visual_status"] == "ok"),
            "visual_in_budget": sum(1 for r in rows if r.get("visual_in_budget")),
            "visual_missing_image": sum(1 for r in rows
                                        if r.get("visual_in_budget")
                                        and r.get("visual_status") != "ok"
                                        and str(r.get("visual_reason_code") or "")
                                        .startswith("IMAGE_")),
            "visual_missing_transient": sum(1 for r in rows if r.get("visual_in_budget")
                                            and r["visual_status"] != "ok"),
            "visual_not_assessed": sum(1 for r in rows if not r.get("visual_in_budget")),
            "visual_pass_12": sum(1 for r in rows if (r["visual_score"] or 0) >= 12),
            "visual_borderline": sum(1 for r in rows if r.get("visual_unstable")),
            "availability_available": sum(1 for r in rows
                                          if r["availability"] == selection.AVAIL_AVAILABLE),
            "availability_in_stock": sum(1 for r in rows
                                         if r.get("availability_tier") == yiwugo.TIER_IN_STOCK),
            "availability_no_stock_field": sum(
                1 for r in rows
                if r.get("availability_tier") == yiwugo.TIER_ON_SALE_NO_STOCK_FIELD),
            "availability_out_of_stock": sum(
                1 for r in rows if r.get("availability_tier") == yiwugo.TIER_OUT_OF_STOCK),
            "unique_styles": len({r["style_cluster"] for r in rows if r["style_cluster"]}),
            "selected": len(selected),
            "pending_availability": len(pending),
            "research_only": len(research),
        },
        "selected": selected,
        "products": rows,
    }


def diagnose_blocker(f: dict, target: int = TARGET) -> str:
    """未达标原因：把每一道没过的闸门都列出来，不只报第一个。

    区分「视觉没评」与「视觉评了不达标」——前者是额度/失败，不能当不合格证据。
    """
    if f.get("selected", 0) >= target:
        return ""
    if f.get("matched", 0) == 0:
        return "站内搜索无该小类的男款供给（标题匹配 0）"
    limits = []
    if f.get("detail_checked", 0) < target:
        limits.append(f"详情仅核验 {f['detail_checked']} 件")
    if f.get("availability_available", 0) < target:
        limits.append(f"可售字段可用仅 {f['availability_available']}/{f['detail_checked']} 件")
    if f.get("visual_pass_12", 0) < target:
        limits.append(f"视觉≥12 仅 {f['visual_pass_12']} 件（已评 {f.get('visual_ok', 0)}）")
    if f.get("unique_styles", 0) < target:
        limits.append(f"不同款式仅 {f['unique_styles']} 个")
    if not limits and f.get("visual_pass_12", 0) >= target:
        # 过线款够数却凑不齐合格：被可售证据或同款去重折掉了，必须说清楚
        limits.append(f"过线 {f['visual_pass_12']} 件但仅 {f.get('selected', 0)} 件可用"
                      f"（其余卡在可售证据或同款去重）")
    text = "；".join(limits) if limits else "达标款式不足目标数"
    missed = (f.get("visual_missing_transient", 0) or 0) + (f.get("visual_not_assessed", 0) or 0)
    if missed:
        text += (f"（视觉：调用失败 {f.get('visual_missing_transient', 0)} 件、"
                 f"超额度未评 {f.get('visual_not_assessed', 0)} 件）")
    return text


def render_report(result: dict, meta: dict) -> str:
    lines = [
        "# 不依赖 Shopme 的 10 小类试点报告",
        "",
        f"- 批次：`{BATCH_ID}`（独立库 `{meta.get('db_path', 'data/pilot_no_shopme/db/pilot.db')}`，"
        f"未触碰生产库）；运行标记 `{meta.get('run', '-')}`",
        f"- 生成时间：{meta['finished_at']}；耗时 {meta['elapsed_seconds']} 秒",
        f"- 数据源：义乌购站内搜索 + 详情（免鉴权）；每请求间隔 ≥3 秒",
        f"- 请求用量：搜索 {meta['search_requests']} 次、详情 {meta['detail_requests']} 次；"
        f"视觉 {meta['visual_calls']} 件（额度上限 {meta['visual_limit']} 件/批），"
        f"实际调用 {meta.get('visual_attempts', 0)} 次（含重试，重试救回 {meta.get('visual_recovered', 0)} 件）",
        f"- 浏览器体检：{meta['browser']['verdict']}"
        f"（playwright={meta['browser'].get('playwright', {}).get('available')}，"
        f"渲染商品卡 {meta['browser'].get('page', {}).get('results_rendered')}）",
        f"- 采样上限：每类最多 {meta.get('detail_per_sub', MAX_DETAIL_PER_SUB)} 件详情、"
        f"{meta.get('visual_per_sub', MAX_VISUAL_PER_SUB)} 件视觉 —— 合格数只代表**该样本**，"
        "不等于该类市场全貌",
    ]
    if meta.get("visual_limit_overridden"):
        lines.append(f"- ⚠️ 本批视觉额度被显式放宽到 {meta['visual_limit']} 件/批"
                     "（配置默认 60），属**补充采样**，不代表默认预算下的结果")
    repeats = int(meta.get("visual_repeats", 1) or 1)
    if repeats > 1:
        lines.append(f"- 视觉判定：每件重复 {repeats} 次取**中位数**（单次评分 σ≈2.3，"
                     "不重复会把噪声当结论）")
    br = meta.get("borderline_reassess")
    if br:
        lo, hi = br.get("range", [11, 13])
        lines.append(f"- 边界件补评：视觉分 {lo}–{hi} 的 **{br['items']} 件**"
                     f"在原 3 次样本上各补 {br['extra_per_item']} 次，合并 {br['repeats']} 次取中位"
                     f"（补评调用 {br['calls']} 次，失败 {len(br.get('failed_calls') or [])} 次；"
                     f"图片走本地缓存，未新增下载；件数不变故不占新额度）")
        lines.append("- 只对边界区间补评，其余件沿用原分 —— 这是**定向降噪**，"
                     "不代表全样本都达到了 5 次证据强度")
    lines.extend(["", "## 1. 结论", ""])
    total_subs = len(result["categories"])
    met = [r for r in result["categories"] if r["funnel"]["selected"] >= TARGET]
    lines.append(f"- {total_subs} 类中 **{len(met)}/{total_subs}** 达到"
                 f"「每类 {TARGET} 个不同合格款式」；"
                 f"合计合格款 **{result['total_selected']}** 个。")
    lines.append(f"- 缺口：**{total_subs - len(met)} 类**未达标；未达标原因见下表最后一列。")
    lines.append("- 口径：选款合格 ≠ 货源已确认 ≠ 可采购（本批未做采购审批，`purchase_ready` 恒为 0）。")
    tier_sum = {k: sum(r["funnel"].get(k, 0) for r in result["categories"])
                for k in ("availability_in_stock", "availability_no_stock_field",
                          "availability_out_of_stock")}
    if any(tier_sum.values()):
        lines.append(f"- 可售证据分级：有库存 **{tier_sum['availability_in_stock']}** 件、"
                     f"在售但无 SKU 节点（库存不可得） **{tier_sum['availability_no_stock_field']}** 件、"
                     f"有 SKU 但库存为 0 **{tier_sum['availability_out_of_stock']}** 件"
                     "（第三类才算「没货」，第二类只是「拿不到」）")
    border = [(r["subcategory"], p) for r in result["categories"] for p in r["products"]
              if p.get("visual_unstable")]
    if border:
        lines.append(f"- 边界件：**{len(border)} 件**重复评估分数跨 12 分门槛，"
                     "已按中位数判定，建议人工复核：" +
                     "、".join(f"{s}/{p['product_id']}" for s, p in border[:10]) +
                     ("…" if len(border) > 10 else ""))
    lines.append("")
    lines.append("## 2. 每条小类漏斗")
    lines.append("")
    lines.append("| 小类 | 大类 | 搜索去重 | 品类+客群筛后 | 详情核验 | 视觉已评 | 视觉缺失 | 视觉≥12 | 可售可用 | 不同款式 | 合格款 | 缺口 | 未达标主因 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in result["categories"]:
        f = r["funnel"]
        gap = max(0, TARGET - f["selected"])
        miss = f["visual_missing_transient"] + f["visual_not_assessed"]
        lines.append(
            f"| {r['subcategory']} | {r['major']} | {f['raw_unique']} | {f['matched']} | "
            f"{f['detail_checked']} | {f['visual_ok']}/{f['detail_checked']} | {miss} | "
            f"{f['visual_pass_12']} | "
            f"{f['availability_available']} | {f['unique_styles']} | **{f['selected']}** | "
            f"{gap} | {r['blocker'] or '—'} |")
    lines.append("")
    # ---- 价格可行性：批发价 → 零售价 → 贡献率（信息性，不参与判定） ----
    ref_band = meta.get("price_band") or REFERENCE_PRICE_BAND
    sel_rows = [p for r in result["categories"] for p in r["selected"]]
    if sel_rows:
        econ = pricing.summarize_retail(sel_rows, band=ref_band,
                                        markups=(pricing.MARKUP_CONSERVATIVE,
                                                 pricing.MARKUP_AGGRESSIVE))
        m3, m5 = pricing.MARKUP_CONSERVATIVE, pricing.MARKUP_AGGRESSIVE
        lines.append("## 2.3 批发价 × 加价倍率 → 能不能做成目标零售价（信息性，不参与判定）")
        lines.append("")
        lines.append(f"- 店主 `price_band` 为 `None`（**明确不设限**）；本节按口述目标成交价 "
                     f"¥{ref_band[0]}–{ref_band[1]} 作**参考**测算，"
                     "**不改任何合格状态**")
        lines.append(f"- 加价倍率：基准 **{m3:g} 倍**（店主 2026-10-20 拍板）、"
                     f"对照 {m5:g} 倍（假设）；成本口径 "
                     f"{pricing.PLATFORM_FEE_RATE * 100:g}% 平台费 + "
                     f"¥{pricing.ASSUMED_SHIPPING_COST:g} 运费"
                     "（**平均值假设，待首批采购实测回填**）；未计退货损耗与推广费，估算偏乐观")
        lines.append("")
        lines.append(f"| 商品 | 批发价 | {m3:g} 倍零售 | {m3:g} 倍贡献率 | "
                     f"{m5:g} 倍零售 | {m5:g} 倍贡献率 | 进带所需倍率 |")
        lines.append("|---|---|---|---|---|---|---|")
        for it in econ["items"]:
            e3, e5 = it["by_markup"][pricing.MARKUP_CONSERVATIVE], \
                it["by_markup"][pricing.MARKUP_AGGRESSIVE]
            price = (f"¥{it['price_low']}" if it.get("price_high") in (None, it.get("price_low"))
                     else f"¥{it['price_low']}–{it['price_high']}")
            r3 = (f"¥{e3['retail_low']:.2f}" if e3.get("retail_high") in (None, e3.get("retail_low"))
                  else f"¥{e3['retail_low']:.2f}–{e3['retail_high']:.2f}")
            r5 = (f"¥{e5['retail_low']:.2f}" if e5.get("retail_high") in (None, e5.get("retail_low"))
                  else f"¥{e5['retail_low']:.2f}–{e5['retail_high']:.2f}")

            def _rate(e):
                if e.get("conservative_rate") is None:
                    return "—"
                mark = " ✅" if e.get("verdict") == pricing.VERDICT_PASS else (
                    " ⚠️" if e.get("verdict") == pricing.VERDICT_CAUTION else " ❌")
                return f"{e['conservative_rate'] * 100:.1f}%{mark}"

            lines.append(f"| {str(it.get('title'))[:26]} | {price} | {r3} | {_rate(e3)} | "
                         f"{r5} | {_rate(e5)} | {it['required_markup'] or '—'} 倍 |")
        lines.append("")
        c3 = econ["counts"][pricing.MARKUP_CONSERVATIVE]
        c5 = econ["counts"][pricing.MARKUP_AGGRESSIVE]
        over = [it for it in econ["items"]
                if it["required_markup"] and it["required_markup"] >= 10]
        lines.append(f"- {m3:g} 倍加价：通过 {c3[pricing.VERDICT_PASS]} 款、谨慎 "
                     f"{c3[pricing.VERDICT_CAUTION]} 款、**贡献率 <10% 硬拒 "
                     f"{c3[pricing.VERDICT_HARD_REJECT]} 款**")
        lines.append(f"- {m5:g} 倍加价：通过 {c5[pricing.VERDICT_PASS]} 款、谨慎 "
                     f"{c5[pricing.VERDICT_CAUTION]} 款、硬拒 "
                     f"{c5[pricing.VERDICT_HARD_REJECT]} 款")
        if over:
            lines.append(f"- **{len(over)} 款需要 ≥10 倍加价才能进目标价位带**"
                         f"（最高 {max(i['required_markup'] for i in over)} 倍）"
                         "—— 这不是定价策略问题，是货源档次与目标客单价结构性错配，"
                         "靠调倍率解决不了")
        for m in (m3, m5):
            pos = {}
            for it in econ["items"]:
                pp = it["by_markup"][m].get("band_position")
                pos[pp] = pos.get(pp, 0) + 1
            if not any(pos.values()):
                continue
            lines.append(f"- {m:g} 倍加价后的价位落点：带内 **{pos.get(pricing.POS_WITHIN, 0)}** 款、"
                         f"仍低于带下限 **{pos.get(pricing.POS_BELOW, 0)}** 款、"
                         f"跨越边界 {pos.get(pricing.POS_STRADDLE, 0)} 款"
                         f"（低于下限＝即便 {m:g} 倍也卖不上 ¥{ref_band[0]}，不是倍率能解决）")
        lines.append("- 反直觉但重要：**视觉分最高 ≠ 越能赚钱**。"
                     f"¥0.5–0.9 的戒指视觉 15 分，却因 ¥3 固定运费在 {m3:g} 倍加价下贡献率为负；"
                     "低客单价配固定运费，本身就是亏损结构")
        lines.append("")
    # ---- 2.4 运费敏感性：平均值不可靠时，哪些款还能定 ----
    if sel_rows:
        sens = pricing.shipping_sensitivity(sel_rows, band=ref_band)
        costs = sens["costs"]
        lines.append("### 2.4 运费敏感性：平均值上下浮动，结论会不会翻转")
        lines.append("")
        lines.append(f"- 运费取平均值 **¥{pricing.ASSUMED_SHIPPING_COST:g}**（小件首重常见区间 "
                     f"¥{costs[0]:g}–{costs[-1]:g}）。**这是假设不是实测**——"
                     "首批采购后才能回填，改 `pricing.ASSUMED_SHIPPING_COST` 重跑即可")
        lines.append(f"- 在整个 ¥{costs[0]:g}–{costs[-1]:g} 区间内：**任何运费都通过 "
                     f"{sens['robust_counts'][pricing.ROBUST_ALWAYS_PASS]} 款**、"
                     f"**任何运费都亏 {sens['robust_counts'][pricing.ROBUST_ALWAYS_REJECT]} 款**、"
                     f"结论随运费翻转 {sens['robust_counts'][pricing.ROBUST_SENSITIVE]} 款")
        lines.append("")
        head = " | ".join(f"¥{c:g}" for c in costs)
        lines.append(f"| 商品 | 批发价 | {head} | 结论 |")
        lines.append("|---|---|" + "---|" * len(costs) + "---|")
        marks = {pricing.VERDICT_PASS: "✅", pricing.VERDICT_CAUTION: "⚠️",
                 pricing.VERDICT_HARD_REJECT: "❌", pricing.VERDICT_UNKNOWN: "—"}
        label = {pricing.ROBUST_ALWAYS_PASS: "运费不影响",
                 pricing.ROBUST_ALWAYS_REJECT: "**任何运费都亏**",
                 pricing.ROBUST_SENSITIVE: "等实测"}
        for it in sens["items"]:
            cells = " | ".join(marks.get(it["by_cost"][c]["verdict"], "?") for c in costs)
            price = (f"¥{it['price_low']}" if it.get("price_high") in (None, it.get("price_low"))
                     else f"¥{it['price_low']}–{it['price_high']}")
            tag = label[it["robust"]]
            if it["flips"]:
                f0 = it["flips"][0]["between"]
                tag += f"（¥{f0[0]:g}→¥{f0[1]:g} 间翻转）"
            lines.append(f"| {str(it['title'])[:24]} | {price} | {cells} | {tag} |")
        lines.append("")
        lines.append("- **怎么用这张表**：标「运费不影响」的款可以直接进名单；"
                     "标「任何运费都亏」的款不用等运费实测就能剔；"
                     "只有标「等实测」的款才依赖首批采购后的真实运费")
        lines.append("")
    lines.append("## 3. 合格款明细")
    lines.append("")
    for r in result["categories"]:
        if not r["selected"]:
            continue
        lines.append(f"### {r['subcategory']}（{r['major']}）")
        lines.append("")
        lines.append("| 商品 | 视觉 | 报价 | 起订 | 库存 | 索样 | 链接 |")
        lines.append("|---|---|---|---|---|---|---|")
        for p in r["selected"]:
            price = (f"¥{p['price_low']}–{p['price_high']}" if p.get("price_high") not in (None, p.get("price_low"))
                     else f"¥{p['price_low']}")
            lines.append(f"| {p['title'][:38]} | {p['visual_score']:.0f} | {price} | "
                         f"{p['start_num'] or '—'} | {p['sku_stock'] or '—'} | "
                         f"{SAMPLE_CN.get(str(p.get('sample_status') or 'NOT_REQUESTED'), '未索样')} | "
                         f"[详情]({p['product_url']}) |")
        lines.append("")
    lines.append("> 索样状态全批为 `NOT_REQUESTED`：**合格只代表图看着行**，"
                 "义乌购商品图多为精修图，下单前必须先验样（`P05_SAMPLE_VERIFIED`）。")
    lines.append("")
    lk = meta.get("link_check") or {}
    lines.append("## 3.1 链接可打开性核验（真实浏览器）")
    lines.append("")
    if not lk.get("available"):
        lines.append(f"- 未核验：{lk.get('note') or '环境不具备'}（**不推断为打不开**）")
    elif not lk.get("total"):
        lines.append("- 本批无合格款，无需核验。")
    else:
        lines.append(f"- 共核验 {lk['total']} 条：可打开 **{lk.get('openable')}**、"
                     f"打开但标题未确认 {lk.get('unverified')}、打不开 **{lk.get('broken')}**")
        lines.append("")
        lines.append("| 商品 | HTTP | 页面标题 | 有价格 | 有采购入口 | 下架提示 | 结论 |")
        lines.append("|---|---|---|---|---|---|---|")
        for r in lk.get("results", []):
            lines.append(
                f"| {str(r.get('product_id'))} | {r.get('http_status')} | "
                f"{(r.get('page_title') or '')[:30]} | {'是' if r.get('price_hit') else '否'} | "
                f"{'是' if r.get('buy_hint') else '否'} | "
                f"{'、'.join(r.get('delisted_hint') or []) or '无'} | {r.get('verdict')} |")
    lines.append("")
    lines.append("## 4. 缺口与原因（按类）")
    lines.append("")
    for r in result["categories"]:
        if r["funnel"]["selected"] >= TARGET:
            continue
        lines.append(f"### {r['subcategory']}：{r['funnel']['selected']}/{TARGET}")
        lines.append("")
        lines.append(f"- 主因：{r['blocker'] or '未定位'}")
        lines.append(f"- 搜索词与命中：{json.dumps(r['queries'], ensure_ascii=False)}")
        lines.append(f"- 筛除：{json.dumps(r['rejected'], ensure_ascii=False)}")
        for p in r["products"]:
            lines.append(f"  - {p['title'][:36]}｜视觉 {p['visual_score']}｜"
                         f"可售 {p['availability']}｜{p['selection_status']}：{p['selection_reason'][:60]}")
        lines.append("")
    lines.append("## 4.1 视觉缺失清单（不计入「视觉不达标」，单独披露）")
    lines.append("")
    missing = [(r["subcategory"], p) for r in result["categories"] for p in r["products"]
               if p.get("visual_status") != "ok"]
    if not missing:
        lines.append("- 无：所有进入详情核验的商品都拿到了视觉评分。")
    else:
        n_over = sum(1 for _s, p in missing if not p.get("visual_in_budget"))
        n_img = sum(1 for _s, p in missing
                    if str(p.get("visual_reason_code") or "").startswith("IMAGE_"))
        n_other = len(missing) - n_over - n_img
        lines.append(f"- 合计 **{len(missing)} 件**无视觉分（超额度未评 {n_over} 件、"
                     f"图片下载失败 {n_img} 件、模型调用失败 {n_other} 件）。")
        if n_img:
            lines.append("- ⚠️ 图片下载失败**不等于视觉不达标**：这些商品根本没送到模型。"
                         "图片 CDN 会对突发下载量返回 403，本次已用本地缓存 + 退避重试处理；"
                         "仍有残留说明当时限流较重，应重跑而不是判定为不合格。")
        lines.append("")
        lines.append("| 小类 | 商品 | 尝试次数 | 原因 |")
        lines.append("|---|---|---|---|")
        for sub, p in missing:
            lines.append(f"| {sub} | {p['title'][:32]} | {p.get('visual_attempts', 0)} | "
                         f"{(p.get('visual_reason') or '—')[:60]} |")
    lines.append("")
    lines.append("## 5. 口径与限制")
    lines.append("")
    lines.append("- 合格款 = 视觉 ≥12/20、标题属目标小类、非服装、非明确女款、"
                 "7 天内有商品级可售字段（sellflag/canshow/库存）、同款只计 1 款。")
    lines.append("- 义乌购 `numfound` 只是检索命中数，不当市场供给或销量；`sellCounts` 时间窗未知，未参与判断。")
    lines.append("- 可售证据分三级：`IN_STOCK`（有 SKU 且有库存）／`ON_SALE_NO_STOCK_FIELD`"
                 "（在售字段齐全但无 SKU 节点，库存不可得）／`OUT_OF_STOCK`（有 SKU 但库存 0）。"
                 "选款只认 `IN_STOCK`，另两级均进复核，不按「没货」处理。")
    lines.append("- 视觉评估为模型判断（Qwen-VL），只评设计/质感/尺码可见性，"
                 "**不含客群匹配**；客群仅按标题确定性规则初筛。")
    lines.append(f"- 视觉额度是「件/批」（`visual_call_limit`），本批每类最多 "
                 f"{MAX_VISUAL_PER_SUB} 件进评估；超出额度的详情件如实标「未评估」，"
                 "**不当作视觉不达标**。调用失败按 5s/15s 退避重试，重试不额外占额度。")
    lines.append("- 本批全部来自真实观测，无 fixture 混入；未刷新任何历史观测时点。")
    lines.append("- 未做采购核验：`purchase_ready` 恒 0，报价与库存为平台当次返回值，进货前需复验。")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="10 小类试点（义乌购商品级）")
    ap.add_argument("--only", default=None, help="只跑指定小类，逗号分隔")
    args = ap.parse_args()

    only = {s.strip() for s in (args.only or "").split(",") if s.strip()}
    subs = [s for s in PILOT_SUBS if not only or s[0] in only]

    for d in (RAW_DIR, REPORT_DIR, CACHE_DIR, os.path.dirname(DB_PATH)):
        os.makedirs(d, exist_ok=True)
    store = Store(DB_PATH)
    cfg = config_v2.v2_config()
    # 补充采样可显式放宽视觉额度（默认严守配置 100 件/批）；放宽事实写进 meta 与报告
    visual_limit_override = os.environ.get("PILOT_VISUAL_LIMIT", "").strip()
    if visual_limit_override:
        cfg = dict(cfg)
        cfg["visual_call_limit"] = int(visual_limit_override)
    reg = load_registry()

    mapping_errors = []
    for sub, major, _kw in PILOT_SUBS:
        actual = reg.major_of(sub)
        if actual != major:
            mapping_errors.append({"sub": sub, "expected": major, "actual": actual})

    started = time.time()
    VISUAL_STATS.update({"items": 0, "attempts": 0, "recovered": 0})
    store.upsert_batch({"batch_id": BATCH_ID, "status": "PILOT_RUNNING",
                        "config_hash": config_v2.config_hash(cfg),
                        "category_snapshot": {"pilot_subcategories": [s[0] for s in subs]},
                        "config_snapshot": {"selection_policy_version":
                                            cfg.get("selection_policy_version")}})
    browser = browser_check.run()

    search_requests = detail_requests = visual_calls = 0
    categories = []
    for sub, major, keywords in subs:
        _log(f"=== {sub}（{major}）===")
        session = yiwugo.new_session()
        col = collect_sub(session, sub, keywords)
        search_requests += max(1, len(col["queries"]))
        _log(f"  原始 {col['raw']} 条，命中 {len(col['matched'])} 条，筛除 {col['rejected']}")

        # 优先带图、标题短（更像单品而非堆词），保持搜索相关性顺序
        cands = sorted(col["matched"], key=lambda x: (0 if x.get("image_url") else 1,
                                                      len(x["title"])))
        res = evaluate_sub(sub, cands, cfg, store, reg,
                           visual_budget_left=int(cfg.get("visual_call_limit", 60)) - visual_calls)
        detail_requests += res["funnel"]["detail_checked"]
        visual_calls += res["funnel"]["visual_in_budget"]
        res["funnel"]["raw_unique"] = col["raw"]
        res["funnel"]["matched"] = len(col["matched"])
        res["rejected"] = col["rejected"]
        res["queries"] = col["queries"]
        res["major"] = major

        f = res["funnel"]
        res["blocker"] = diagnose_blocker(f)
        _log(f"  合格 {f['selected']}/{TARGET}；{res['blocker'] or '达标'}")
        categories.append(res)

    total_selected = sum(r["funnel"]["selected"] for r in categories)
    # 链接可打开性：店主硬指标，只对合格款用真实浏览器核验（环境不具备则如实标未核验）
    _log("=== 链接可打开性核验（真实浏览器）===")
    link_check = link_probe.probe(
        [{"product_id": p["product_id"], "title": p["title"], "product_url": p["product_url"]}
         for r in categories for p in r["selected"]])
    _log(f"  {link_check.get('openable')}/{link_check.get('total')} 可打开；"
         f"未核验={link_check.get('unverified')}；失败={link_check.get('broken')}")
    finished = _now()
    meta = {
        "batch_id": BATCH_ID, "run": RUN_TAG,
        "started_at": datetime.fromtimestamp(started).astimezone()
        .isoformat(timespec="seconds"), "finished_at": finished,
        "elapsed_seconds": round(time.time() - started, 1),
        "search_requests": search_requests, "detail_requests": detail_requests,
        "visual_calls": visual_calls, "visual_limit": cfg.get("visual_call_limit"),
        "visual_limit_overridden": bool(visual_limit_override),
        "detail_per_sub": MAX_DETAIL_PER_SUB, "visual_per_sub": MAX_VISUAL_PER_SUB,
        "visual_repeats": VISUAL_REPEATS,
        "visual_attempts": VISUAL_STATS["attempts"],
        "visual_recovered": VISUAL_STATS["recovered"],
        "browser": browser, "mapping_errors": mapping_errors,
        "link_check": link_check,
        # 价格带取配置原值（店主未设限时是 None），报告据此决定是否展示价位落点
        "price_band": cfg.get("price_band"),
        "db_path": os.path.relpath(DB_PATH, BASE_DIR).replace(os.sep, "/"),
    }
    result = {"batch_id": BATCH_ID, "target_per_sub": TARGET,
              "categories": categories, "total_selected": total_selected,
              "meta": meta}
    _dump(os.path.join(REPORT_DIR, "pilot_result.json"), result)
    with open(os.path.join(REPORT_DIR, "pilot_report.md"), "w", encoding="utf-8") as f:
        f.write(render_report(result, meta))
    with open(os.path.join(REPORT_DIR, "pilot_funnel.csv"), "w", encoding="utf-8-sig",
              newline="") as f:
        w = csv.writer(f)
        w.writerow(["subcategory", "major", "raw_unique", "matched", "detail_checked",
                    "visual_ok", "visual_missing_transient", "visual_not_assessed",
                    "visual_pass_12", "availability_available",
                    "unique_styles", "selected", "gap", "blocker"])
        for r in categories:
            fu = r["funnel"]
            w.writerow([r["subcategory"], r["major"], fu["raw_unique"], fu["matched"],
                        fu["detail_checked"], fu["visual_ok"],
                        fu["visual_missing_transient"], fu["visual_not_assessed"],
                        fu["visual_pass_12"],
                        fu["availability_available"], fu["unique_styles"], fu["selected"],
                        max(0, TARGET - fu["selected"]), r["blocker"]])
    store.upsert_batch({"batch_id": BATCH_ID, "status": "PILOT_DONE",
                        "config_hash": config_v2.config_hash(cfg)})
    store.save_report_snapshot(f"RPT-{BATCH_ID}", BATCH_ID, "pilot", result)

    print(json.dumps({"batch_id": BATCH_ID, "total_selected": total_selected,
                      "met": sum(1 for r in categories if r["funnel"]["selected"] >= TARGET),
                      "of": len(categories), "elapsed_seconds": meta["elapsed_seconds"],
                      "report": os.path.relpath(os.path.join(REPORT_DIR, "pilot_report.md"),
                                                BASE_DIR)},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
