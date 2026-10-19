# -*- coding: utf-8 -*-
"""用已有结果 JSON 重出报告（补可售分级、链接核验、CSV）。

适用场景：结果 JSON 是在某项能力接入之前生成的（如 tier / link_check 缺字段），
不想重跑采集时，用本脚本把缺失字段补齐并重渲染报告。不新增任何观测。

用法：
    python scripts/finalize_pilot_report.py data/pilot_no_shopme/reports/stable3
"""
import csv
import glob
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def _load_pilot():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "pilot_finalize", os.path.join(BASE, "scripts", "pilot_no_shopme.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: finalize_pilot_report.py <reports 目录>")
        return 2
    rdir = sys.argv[1] if os.path.isabs(sys.argv[1]) else os.path.join(BASE, sys.argv[1])
    path = os.path.join(rdir, "pilot_result.json")
    pilot = _load_pilot()
    with open(path, encoding="utf-8") as f:
        result = json.load(f)
    meta = result["meta"]
    # 子目录名即运行标记（reports/stable3 → stable3），避免报告里写死 run2
    tag = os.path.basename(os.path.normpath(rdir))
    if tag and tag not in ("reports",):
        meta["run"] = tag

    # 1) 可售分级：从同批 raw 详情补齐 sku_count 后计算 tier
    raw_dir = pilot.RAW_DIR
    filled = 0
    for cat in result["categories"]:
        for r in cat["products"]:
            if r.get("availability_tier"):
                continue
            hint = os.path.join(raw_dir, f"{cat['subcategory']}__detail__{r['product_id']}.json")
            sku_count = sku_stock = 0
            state = r.get("availability") or "UNKNOWN"
            for f in glob.glob(hint) or []:
                try:
                    with open(f, encoding="utf-8") as fh:
                        d = json.load(fh)
                except (OSError, json.JSONDecodeError):
                    continue
                sku_count = int(d.get("sku_count") or 0)
                sku_stock = int(d.get("sku_stock") or 0)
                state = (d.get("availability") or {}).get("state") or state
            r["availability_tier"] = pilot.yiwugo.availability_tier(
                state=state, sku_count=sku_count, sku_stock=sku_stock)
            filled += 1

    # 2) 漏斗里的分级计数同步
    for cat in result["categories"]:
        rows = cat["products"]
        cat["funnel"]["availability_in_stock"] = sum(
            1 for r in rows if r.get("availability_tier") == pilot.yiwugo.TIER_IN_STOCK)
        cat["funnel"]["availability_no_stock_field"] = sum(
            1 for r in rows
            if r.get("availability_tier") == pilot.yiwugo.TIER_ON_SALE_NO_STOCK_FIELD)
        cat["funnel"]["availability_out_of_stock"] = sum(
            1 for r in rows if r.get("availability_tier") == pilot.yiwugo.TIER_OUT_OF_STOCK)

    # 3) 链接核验（真实浏览器；仅合格款）
    selected = [p for c in result["categories"] for p in c["selected"]]
    if not meta.get("link_check") and selected:
        meta["link_check"] = pilot.link_probe.probe(
            [{"product_id": p["product_id"], "title": p["title"],
              "product_url": p["product_url"]} for p in selected])

    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    # 4) 重渲染报告 + CSV
    md = pilot.render_report(result, meta)
    with open(os.path.join(rdir, "pilot_report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(rdir, "pilot_funnel.csv"), "w", encoding="utf-8-sig",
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

    print(json.dumps({"report": os.path.relpath(os.path.join(rdir, "pilot_report.md"), BASE),
                      "tier_filled": filled,
                      "link_check": {k: meta.get("link_check", {}).get(k)
                                     for k in ("available", "total", "openable",
                                               "unverified", "broken")},
                      "total_selected": result["total_selected"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
