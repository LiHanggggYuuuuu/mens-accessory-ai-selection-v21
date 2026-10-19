# -*- coding: utf-8 -*-
"""边界件补评：视觉分落在 11–13 的件由 N=3 补到 N=5，重算判定与报告。

为什么（2026-10-19 实测）：96 件三次评分完全一致只有 7%，极差均值 2.61（最大 10），
**24% 在三次内跨过 12 分门槛**。中位取 3 次仍有约 15% 判定翻转率，而翻转全部集中在
11–13 这一段；14 分以上、10 分以下极难翻。所以补评只打边界件，成本 +2 次/件。

口径：
- 样本 = 原 N 次（已落盘的 `visual_samples`） + 本次补评次数，合并后取中位；
  这样是「同一分布下多采两个独立样本」，比全套重评 5 次便宜 60%，且不丢已有证据；
- 图片走本地缓存（`prewarm_images.py` 已预热），补评**不新增下载**；
- 额度口径不变：`visual_call_limit` 是「件/批」，同一件重复评估不额外占额度，
  故件数不变、只增调用次数；
- 未进边界区间的件一律沿用原分，不重算数据源、不改任何观测时点；
- 补评样本落盘（`borderline_samples.json`），中断或改判定逻辑后重跑**不再调模型**；
- **一致性地雷（已踩过）**：重跑 `evaluate_selection` 时若把客群/服装等标志写死成
  False，会让原本「客群需复核」的件静默变成合格（实测放行了含「韩版」「情侣」的 2 件）。
  故本脚本一律从同批 raw 详情恢复这些标志，并对「分数未变却状态变了」的件直接报错退出。

用法：
    python scripts/borderline_reassess.py data/pilot_no_shopme/reports/full10 \
        --out-tag borderline5 --low 11 --high 13 --extra 2
"""
import argparse
import csv
import json
import os
import statistics
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def _load_pilot(out_tag: str):
    """加载试点模块；先设环境变量，保证模块级路径落在本次产物子目录。"""
    os.environ["PILOT_OUT_TAG"] = out_tag
    os.environ["PILOT_RUN_TAG"] = out_tag
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "pilot_borderline", os.path.join(BASE, "scripts", "pilot_no_shopme.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _merge_samples(old: list, new: list, threshold: int) -> dict:
    """合并两批有效样本，返回中位与过线比例（失败样本已在外层剔除）。"""
    merged = [int(x) for x in (old or [])] + [int(x) for x in new if x is not None]
    if not merged:
        return {}
    med = statistics.median(merged)
    passed = sum(1 for x in merged if x >= threshold)
    return {
        "samples": merged,
        "valid_samples": len(merged),
        "visual_score": med,
        "pass_ratio": round(passed / len(merged), 2),
        "unstable": len({x >= threshold for x in merged}) > 1,
    }


def _raw_dir_for(src_dir: str) -> str:
    """同批 raw 详情目录：reports/<tag> → raw/<tag>，不存在则回退到 raw 根。"""
    tag = os.path.basename(os.path.normpath(src_dir))
    root = os.path.join(BASE, "data", "pilot_no_shopme", "raw")
    cand = os.path.join(root, tag)
    return cand if os.path.isdir(cand) else root


def _audience_flags(raw_dir: str, sub: str, pid: str) -> dict:
    """从同批 raw 详情恢复客群/服装标志——绝不在重判定时写死 False。"""
    import glob
    path = os.path.join(raw_dir, f"{sub}__detail__{pid}.json")
    files = [path] if os.path.exists(path) else glob.glob(
        os.path.join(raw_dir, f"{sub}__detail__{pid}*.json"))
    for f in files:
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        return {"audience_needs_review": bool(d.get("audience_needs_review")),
                "audience_female_only": bool(d.get("audience_female_only")),
                "is_apparel": bool(d.get("is_apparel"))}
    return {}


def _norm_status(s: str) -> str:
    """同簇重复件在重排代表权前后会改叫 DUPLICATE_CLUSTER，比对时归一。"""
    return "SELECTED" if s == "SELECTED_DUPLICATE_CLUSTER" else s


def main() -> int:
    ap = argparse.ArgumentParser(description="边界件补评到 N 次")
    ap.add_argument("src", help="源 reports 目录（含 pilot_result.json）")
    ap.add_argument("--out-tag", default="borderline5", help="产物子目录名")
    ap.add_argument("--low", type=int, default=11, help="边界区间下界（含）")
    ap.add_argument("--high", type=int, default=13, help="边界区间上界（含）")
    ap.add_argument("--extra", type=int, default=2, help="每件补评次数")
    ap.add_argument("--refresh", action="store_true", help="忽略样本缓存，重新调模型")
    args = ap.parse_args()

    src_dir = args.src if os.path.isabs(args.src) else os.path.join(BASE, args.src)
    src_json = os.path.join(src_dir, "pilot_result.json")
    if not os.path.exists(src_json):
        print(f"缺少 {src_json}")
        return 2
    out_dir = os.path.join(os.path.dirname(os.path.normpath(src_dir)), args.out_tag)
    os.makedirs(out_dir, exist_ok=True)

    pilot = _load_pilot(args.out_tag)
    with open(src_json, encoding="utf-8") as f:
        result = json.load(f)
    meta = result["meta"]

    from v2.categories import load_registry
    from v2 import config_v2, selection, identity

    cfg = config_v2.v2_config()
    reg = load_registry()
    threshold = int(config_v2.selection_min_visual(cfg))
    raw_dir = _raw_dir_for(src_dir)

    # 0) 挑边界件
    targets = []
    for cat in result["categories"]:
        for row in cat["products"]:
            if row.get("visual_status") != "ok":
                continue
            score = row.get("visual_score")
            if score is not None and args.low <= score <= args.high:
                targets.append((cat["subcategory"], row))

    # 1) 补评（有缓存则复用该件，缺的件才调模型；`--refresh` 全量重评）
    cache_path = os.path.join(out_dir, "borderline_samples.json")
    samples: dict = {}
    if os.path.exists(cache_path) and not args.refresh:
        with open(cache_path, encoding="utf-8") as f:
            samples = json.load(f).get("samples", {})
        print(f"复用补评样本缓存：{len(samples)} 件")
    else:
        legacy = os.path.join(out_dir, "borderline_diff.json")
        if os.path.exists(legacy) and not args.refresh:
            with open(legacy, encoding="utf-8") as f:
                old = json.load(f)
            samples = {d["product_id"]: {"old": d["old_samples"],
                                         "new": d["new_samples"]} for d in old["items"]}
            print(f"从历史 diff 回收补评样本：{len(samples)} 件")

    todo = [(sub, row) for sub, row in targets if row["product_id"] not in samples]
    if todo:
        import visual_assess
        print(f"需补评 {len(todo)} 件（其余复用缓存）")
        for sub, row in todo:
            new = []
            for i in range(args.extra):
                if i:
                    time.sleep(2.0)
                r = visual_assess.assess_one(
                    {"product_name": row["title"], "image_url": row.get("image_url")})
                if r.get("status") == "ok" and r.get("visual_score") is not None:
                    new.append(int(r["visual_score"]))
                else:
                    new.append(None)
                print(f"  {sub:6} {row['product_id']} 补评 {len(new)}/{args.extra}"
                      f" -> {r.get('visual_score', r.get('reason'))}")
            samples[row["product_id"]] = {
                "old": list(row.get("visual_samples") or []), "new": new}
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump({"samples": samples}, f, ensure_ascii=False, indent=2)

    # 2) 应用样本
    diffs, applied = [], 0
    for sub, row in targets:
        s = samples.get(row["product_id"])
        if not s:
            continue
        new_valid = [x for x in (s.get("new") or []) if x is not None]
        merged = _merge_samples(s.get("old") or [], new_valid, threshold)
        if not merged:
            continue
        before = row.get("visual_score")
        row["visual_samples_old"] = s.get("old")
        row.update({"visual_samples": merged["samples"],
                    "visual_valid_samples": merged["valid_samples"],
                    "visual_score": merged["visual_score"],
                    "visual_pass_ratio": merged["pass_ratio"],
                    "visual_agreement": merged["pass_ratio"],
                    "visual_unstable": merged["unstable"],
                    "visual_repeats": merged["valid_samples"]})
        applied += 1
        diffs.append({"subcategory": sub, "product_id": row["product_id"],
                      "title": row["title"], "old_samples": s.get("old"),
                      "new_samples": s.get("new"), "old_score": before,
                      "new_score": merged["visual_score"],
                      "old_pass": before >= threshold,
                      "new_pass": merged["visual_score"] >= threshold})

    # 3) 按新分重跑选款判定（客群/服装标志从 raw 恢复，绝不写死 False）
    before_status, missing_flags = {}, []
    for cat in result["categories"]:
        sub = cat["subcategory"]
        for row in cat["products"]:
            before_status[(sub, row["product_id"])] = _norm_status(row.get("selection_status"))
            flags = _audience_flags(raw_dir, sub, row["product_id"])
            if not flags:
                missing_flags.append(f"{sub}/{row['product_id']}")
            ts = row.get("observed_at") or ""
            av_state = row.get("availability") or "UNKNOWN"
            evidence = [{
                "evidence_id": f"EV-PILOT-{row['product_key']}-{ts}",
                "product_key": row["product_key"], "subcategory_id": sub,
                "field": "availability",
                "value": {"state": av_state, "reason": row.get("availability_reason", ""),
                          "method": "PLATFORM_DETAIL"},
                "kind": "API_OBSERVED", "source_id": "yiwugo", "captured_at": ts,
                "reference": row.get("product_url", ""),
            }, {
                "evidence_id": f"EV-PILOT-LINK-{row['product_key']}-{ts}",
                "product_key": row["product_key"], "subcategory_id": sub,
                "field": "link_state",
                "value": {"state": "VALID" if av_state == selection.AVAIL_AVAILABLE
                          else "REQUIRES_REVIEW",
                          "reason": row.get("availability_reason", ""),
                          "method": "PLATFORM_DETAIL"},
                "kind": "API_OBSERVED", "source_id": "yiwugo", "captured_at": ts,
                "reference": row.get("product_url", ""),
            }]
            product = {
                "product_key": row["product_key"], "platform": "yiwugo",
                "title": row["title"], "subcategory_id": sub,
                "classification_status": "QUERY_TARGET",
                "image_url": row.get("image_url"),
                "audience_female_only": flags.get("audience_female_only", False),
                "audience_needs_review": flags.get("audience_needs_review", True),
                "is_apparel": flags.get("is_apparel", False),
                "visual": {"status": "ok" if row.get("visual_status") == "ok" else "missing",
                           "visual_score": row.get("visual_score"),
                           "style_tag": row.get("style_tag")},
                "dedup_status": identity.DEDUP_UNIQUE,
                "observed_at": row.get("observed_at"),
            }
            res = selection.evaluate_selection(product, evidence, cfg, reg=reg)
            row["selection_status"] = res.get("selection_status")
            row["selection_reason"] = res.get("selection_reason")
            row["qualified_pending_availability"] = res.get("qualified_pending_availability")
            row["rule_results"] = res.get("rule_results")

    # 4) 一致性地雷检查：分数没变的件，状态不许变
    regressions = []
    for cat in result["categories"]:
        sub = cat["subcategory"]
        for row in cat["products"]:
            if (sub, row["product_id"]) in before_status:
                old = before_status[(sub, row["product_id"])]
                new = _norm_status(row.get("selection_status"))
                changed_score = any(d["product_id"] == row["product_id"]
                                    and d["old_score"] != d["new_score"] for d in diffs)
                if old != new and not changed_score:
                    regressions.append({"sub": sub, "id": row["product_id"],
                                        "old": old, "new": new,
                                        "reason": str(row.get("selection_reason"))[:80]})
    if regressions:
        print("❌ 判定漂移（分数未变却改了状态），已中止，不覆盖产物：")
        print(json.dumps({"regressions": regressions, "missing_flags": missing_flags[:5]},
                         ensure_ascii=False, indent=1))
        return 3

    # 5) 重算同款代表权与漏斗
    for cat in result["categories"]:
        rows = cat["products"]
        pilot.mark_style_representatives(rows)
        selected = [r for r in rows if r["selection_status"] == selection.SELECTED
                    and r["style_representative"]]
        research = [r for r in rows
                    if (r["visual_score"] or 0) >= cfg.get("research_min_visual", 8)
                    and (r["visual_score"] or 0) < threshold]
        cat["selected"] = selected
        cat["funnel"].update({
            "visual_pass_12": sum(1 for r in rows if (r["visual_score"] or 0) >= threshold),
            "visual_borderline": sum(1 for r in rows if r.get("visual_unstable")),
            "unique_styles": len({r["style_cluster"] for r in rows if r["style_cluster"]}),
            "selected": len(selected),
            "pending_availability": sum(1 for r in rows
                                        if r.get("qualified_pending_availability")),
            "research_only": len(research),
        })
        cat["blocker"] = pilot.diagnose_blocker(cat["funnel"])

    result["total_selected"] = sum(c["funnel"]["selected"] for c in result["categories"])
    calls = sum(len([x for x in (v.get("new") or []) if x is not None])
                for v in samples.values()) + sum(
        len([x for x in (v.get("new") or []) if x is None]) for v in samples.values())
    result["meta"]["visual_repeats"] = 3 + args.extra
    result["meta"]["borderline_reassess"] = {
        "items": applied, "extra_per_item": args.extra,
        "repeats": result["meta"]["visual_repeats"], "range": [args.low, args.high],
        "calls": calls, "failed_calls": [
            {"product_id": pid, "count": sum(1 for x in (v.get("new") or []) if x is None)}
            for pid, v in samples.items() if any(x is None for x in (v.get("new") or []))],
        "regressions": [], "missing_flags": missing_flags,
        "source": os.path.relpath(src_dir, BASE),
    }
    result["meta"]["visual_attempts"] = int(meta.get("visual_attempts") or 0) + calls
    result["meta"]["run"] = args.out_tag

    # 6) 落盘：结果 + 逐件对照 + 报告 + CSV
    path = os.path.join(out_dir, "pilot_result.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    with open(os.path.join(out_dir, "borderline_diff.json"), "w", encoding="utf-8") as f:
        json.dump({"range": [args.low, args.high], "extra": args.extra, "items": diffs},
                  f, ensure_ascii=False, indent=2)

    md = pilot.render_report(result, result["meta"])
    with open(os.path.join(out_dir, "pilot_report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(out_dir, "pilot_funnel.csv"), "w", encoding="utf-8-sig",
              newline="") as f:
        w = csv.writer(f)
        w.writerow(["subcategory", "major", "raw_unique", "matched", "detail_checked",
                    "visual_ok", "visual_missing_transient", "visual_not_assessed",
                    "visual_pass_12", "availability_available", "in_stock",
                    "on_sale_no_stock_field", "out_of_stock",
                    "unique_styles", "selected", "gap", "blocker"])
        for r in result["categories"]:
            fu = r["funnel"]
            w.writerow([r["subcategory"], r["major"], fu["raw_unique"], fu["matched"],
                        fu["detail_checked"], fu["visual_ok"],
                        fu["visual_missing_transient"], fu["visual_not_assessed"],
                        fu["visual_pass_12"], fu["availability_available"],
                        fu.get("availability_in_stock", 0),
                        fu.get("availability_no_stock_field", 0),
                        fu.get("availability_out_of_stock", 0),
                        fu["unique_styles"], fu["selected"],
                        max(0, pilot.TARGET - fu["selected"]), r["blocker"]])

    flips = [d for d in diffs if d["old_pass"] != d["new_pass"]]
    print()
    print(json.dumps({
        "out": os.path.relpath(out_dir, BASE),
        "borderline_items": applied, "extra_calls": calls,
        "missing_raw_flags": len(missing_flags),
        "flips": [{"sub": d["subcategory"], "id": d["product_id"],
                   "old": d["old_score"], "new": d["new_score"],
                   "verdict": f"{'过' if d['old_pass'] else '不过'}->"
                              f"{'过' if d['new_pass'] else '不过'}"} for d in flips],
        "met": sum(1 for c in result["categories"] if c["funnel"]["selected"] >= pilot.TARGET),
        "of": len(result["categories"]),
        "total_selected": result["total_selected"],
        "selection": {c["subcategory"]: c["funnel"]["selected"]
                      for c in result["categories"]},
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
