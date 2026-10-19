# -*- coding: utf-8 -*-
"""按小类轮询 1688 货源，并出「配额回执」（恢复方案 §8 任务 6）。

与旧做法的区别：
- 先搜 0 件的小类，再搜不足目标的，最后才扩量；
- 每次查询都落状态（code/候选数/时间），重跑只补未完成的类；
- 命中缓存不消耗额度；
- 预算耗尽时**逐条列出**没搜的类，而不是笼统说「配额耗尽」。

用法：
    python scripts/sourcing_round.py --batch-id FULL_20261011 --budget 20
    python scripts/sourcing_round.py --batch-id FULL_20261011 --budget 50 --dry-run
    python scripts/sourcing_round.py --batch-id FULL_20261011 --budget 20 --no-cache

输出：
    data/sourcing/{batch}/offers_{date}.json     货源行（按小类去重，含 subcategory_id）
    data/batches/{batch}/sourcing_state.json     轮询状态（断点续跑）
    data/batches/{batch}/货源轮询回执_{date}.md   回执（含未完成项与原因）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from v2 import sourcing1688, sourcing_round  # noqa: E402
from v2.categories import load_registry  # noqa: E402

DONE_CODES = {"OK", "EMPTY"}


def _read_needs(batch_id: str, reg) -> dict:
    """已有货源件数：优先读最新报告的选款深度，缺失则全 0。"""
    path = os.path.join(BASE, "data", "batches", batch_id, "reports", "summary.json")
    depth = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                summ = json.load(f)
            depth = (((summ.get("coverage") or {}).get("selection") or {})
                     .get("depth") or {})
        except (OSError, json.JSONDecodeError):
            depth = {}
    return {sid: int(depth.get(sid) or 0) for sid in reg.enabled_subcategory_ids()}


def _make_search_fn(cache_dir: str, use_cache: bool, per_sub: int, timeout: float):
    stats = {"cache_hit": 0, "network": 0}

    def _search(query: str):
        if use_cache:
            hit = sourcing_round.load_cache(cache_dir, query)
            if hit and hit.get("code") in DONE_CODES:
                stats["cache_hit"] += 1
                oc = sourcing1688.Outcome(code=hit.get("code"), query=query,
                                          items=hit.get("items") or [],
                                          response_type="CACHE")
                rows = (sourcing1688.normalize_items(oc.items, query, per_sub)
                        if oc.ok else [])
                return oc, rows
        stats["network"] += 1
        oc, rows = sourcing1688.search_category(query, limit=per_sub, timeout=timeout)
        if use_cache and oc.code in DONE_CODES:
            sourcing_round.save_cache(cache_dir, query, oc.code, oc.items)
        return oc, rows

    return _search, stats


def main() -> int:
    ap = argparse.ArgumentParser(description="按小类轮询 1688 货源")
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--budget", type=int, default=20, help="本轮最多网络查询数（缓存不计）")
    ap.add_argument("--per-sub", type=int, default=3, help="每小类保留货源码数")
    ap.add_argument("--target", type=int, default=3, help="每小类目标件数（决定优先级）")
    ap.add_argument("--interval", type=float, default=6.0, help="请求间隔秒数")
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--cache-dir", default=os.path.join(BASE, "data", "cache", "sourcing1688"))
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="只打印本轮计划，不请求")
    ap.add_argument("--refilter", action="store_true",
                    help="只按缓存重算相关度并重写货源文件，不请求 1688")
    a = ap.parse_args()

    reg = load_registry()
    needs = _read_needs(a.batch_id, reg)
    state_path = os.path.join(BASE, "data", "batches", a.batch_id, "sourcing_state.json")
    state = sourcing_round.load_state(state_path)
    if a.refilter:
        # 只按缓存重算相关度，不消耗任何 1688 配额
        date = datetime.now().strftime("%Y%m%d")
        out_dir = os.path.join(BASE, "data", "sourcing", a.batch_id)
        os.makedirs(out_dir, exist_ok=True)
        offers_path = os.path.join(out_dir, f"offers_{date}.json")
        merged, off_topic, no_cache = {}, 0, []
        for sid, st in (state.get("subs") or {}).items():
            q = st.get("query") or sourcing_round.query_for(sid)
            hit = sourcing_round.load_cache(a.cache_dir, q, ttl_hours=None)
            if not hit:
                no_cache.append(sid)
                continue
            rows = (sourcing1688.normalize_items(hit.get("items") or [], q, a.per_sub * 6)
                    if hit.get("code") in DONE_CODES else [])
            kept, dropped = sourcing_round.filter_relevant(rows, sid)
            off_topic += dropped
            merged[sid] = sourcing_round.merge_offers([], kept, sid, q, a.per_sub)
            st.update({"relevant": len(kept), "off_topic": dropped,
                       "offers_saved": len(merged[sid])})
        sourcing_round.save_state(state_path, state)
        flat = [row for rows in merged.values() for row in rows]
        with open(offers_path, "w", encoding="utf-8") as f:
            json.dump({"_fetched_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                       "_batch_id": a.batch_id,
                       "_note": "1688 搜索观察值；同款性未核实前只能算 POSSIBLE_MATCH",
                       "offers": flat}, f, ensure_ascii=False, indent=1)
        print(json.dumps({"mode": "refilter", "offers": len(flat),
                          "covered_subcategories": len([v for v in merged.values() if v]),
                          "off_topic_dropped": off_topic,
                          "no_cache": no_cache[:10], "n_no_cache": len(no_cache),
                          "offers_path": offers_path}, ensure_ascii=False))
        return 0

    done = {sid for sid, v in (state.get("subs") or {}).items()
            if v.get("code") in DONE_CODES}
    planned = sourcing_round.plan(needs, done, budget=a.budget, target=a.target)

    if a.dry_run:
        print(json.dumps({
            "batch_id": a.batch_id, "budget": a.budget, "already_done": len(done),
            "planned": [{"subcategory_id": s, "query": sourcing_round.query_for(s),
                         "existing": needs.get(s, 0)} for s in planned],
            "remaining_after": sourcing_round.exhausted(
                needs, done | set(planned), budget=0, target=a.target),
        }, ensure_ascii=False, indent=1))
        return 0

    search_fn, stats = _make_search_fn(a.cache_dir, not a.no_cache,
                                       a.per_sub * 6, a.timeout)
    t0 = time.time()
    results, summary = sourcing_round.run_round(
        needs, done, search_fn, budget=a.budget, per_sub=a.per_sub * 6,
        target=a.target, interval=a.interval)
    elapsed = round(time.time() - t0, 1)

    # 先过品类词闸门，再合并（顺序不能反：先合并会把礼帽算进「头巾」的货源）
    off_topic_total = 0
    for r in results:
        kept, dropped = sourcing_round.filter_relevant(r.offers, r.subcategory_id)
        r.offers = kept
        r.relevant_count = len(kept)
        r.off_topic = dropped
        off_topic_total += dropped

    # 合并已有货源（断点续跑不丢上一轮结果）
    out_dir = os.path.join(BASE, "data", "sourcing", a.batch_id)
    os.makedirs(out_dir, exist_ok=True)
    date = datetime.now().strftime("%Y%m%d")
    offers_path = os.path.join(out_dir, f"offers_{date}.json")
    merged: dict = {}
    if os.path.exists(offers_path):
        try:
            with open(offers_path, "r", encoding="utf-8") as f:
                for row in (json.load(f).get("offers") or []):
                    sid = row.get("subcategory_id")
                    # 历史行也要过同一道闸门（旧版未过滤，不能带病续用）
                    ok, _ = sourcing_round.filter_relevant([row], sid)
                    if ok:
                        merged.setdefault(sid, []).append(ok[0])
        except (OSError, json.JSONDecodeError):
            merged = {}
    for r in results:
        merged[r.subcategory_id] = sourcing_round.merge_offers(
            merged.get(r.subcategory_id) or [], r.offers,
            r.subcategory_id, r.query, a.per_sub)

    now_iso = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    for r in results:
        state.setdefault("subs", {})[r.subcategory_id] = {
            **r.to_dict(), "at": now_iso,
            "relevant": getattr(r, "relevant_count", 0),
            "off_topic": getattr(r, "off_topic", 0),
            "offers_saved": len(merged.get(r.subcategory_id) or []),
        }
    state["_off_topic_total"] = state.get("_off_topic_total", 0) + off_topic_total
    sourcing_round.save_state(state_path, state)

    flat = [row for rows in merged.values() for row in rows]
    with open(offers_path, "w", encoding="utf-8") as f:
        json.dump({"_fetched_at": now_iso, "_batch_id": a.batch_id,
                   "_note": "1688 搜索观察值；同款性未核实前只能算 POSSIBLE_MATCH",
                   "offers": flat}, f, ensure_ascii=False, indent=1)

    # 回执
    covered = {sid for sid in needs if needs.get(sid, 0) > 0}
    lines = [f"# 1688 货源轮询回执 — 批次 {a.batch_id}", "",
             f"- 时间：{now_iso}｜耗时 {elapsed}s｜预算 {a.budget} 次｜实际网络请求 "
             f"{stats['network']} 次（缓存命中 {stats['cache_hit']}）",
             f"- 本轮执行 {summary['executed']} 个小类"
             + (f"；**{summary['stopped_by']} 触发熔断**，其后 "
                f"{summary['skipped_after_stop']} 个未执行" if summary["stopped_by"] else ""),
             f"- 结果码分布：{json.dumps(summary['by_code'], ensure_ascii=False)}",
             f"- 货源条目：{len(flat)} 条，覆盖 {len([r for r in merged.values() if r])} 个小类"
             + (f"；另有 {off_topic_total} 条标题不含品类词已被剔除" if off_topic_total else ""), ""]
    no_offer = [s for s in needs if not merged.get(s)]
    lines.append(f"## 仍无货源的小类（{len(no_offer)}）")
    lines.append("")
    for sid in no_offer:
        st = (state.get("subs") or {}).get(sid) or {}
        if st:
            note = f"- {sid}：已查（{st.get('code')}），候选 {st.get('count', 0)} 条"
            if st.get("off_topic"):
                note += (f"，其中 {st['off_topic']} 条标题不含该品类词已剔除"
                         f"（相关 {st.get('relevant', 0)} 条）")
            if st.get("offers_saved", 0) == 0:
                note += " → 需换搜索词或人工找货"
            lines.append(note)
        else:
            lines.append(f"- {sid}：**未查询**（预算或熔断）")
    lines.append("")
    rest = summary.get("not_planned") or []
    if rest:
        lines.append(f"## 预算外未执行（{len(rest)}）")
        lines.append("")
        for r in rest:
            lines.append(f"- {r['subcategory_id']}（{r['bucket']}）")
        lines.append("")
    lines.append("> 口径：1688 搜索价只是**观察值**，同款性未经规格核实前，"
                 "不能单独作为商品级利润依据（见 POSSIBLE_MATCH 定义）。")
    receipt = os.path.join(BASE, "data", "batches", a.batch_id,
                           f"货源轮询回执_{date}.md")
    os.makedirs(os.path.dirname(receipt), exist_ok=True)
    with open(receipt, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(json.dumps({"batch_id": a.batch_id, "executed": summary["executed"],
                      "stopped_by": summary["stopped_by"],
                      "offers": len(flat), "covered_subcategories": len([r for r in merged.values() if r]),
                      "still_missing": len(no_offer), "not_planned": len(rest),
                      "cache_hit": stats["cache_hit"], "network": stats["network"],
                      "offers_path": offers_path, "receipt": receipt,
                      "state": state_path}, ensure_ascii=False))
    return 0 if not summary["stopped_by"] else 3


if __name__ == "__main__":
    sys.exit(main())
