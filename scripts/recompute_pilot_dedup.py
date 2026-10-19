# -*- coding: utf-8 -*-
"""按修正后的「代表款按分数优先」规则重算试点结果（不重新采集）。

背景：run 时同簇代表按遇到顺序取，低分件会占住簇、高分件被判重复丢掉。
本脚本只重算 rows 的代表权与合格款计数，观测/评分/可售证据一律沿用原值。

用法：
    python scripts/recompute_pilot_dedup.py data/pilot_no_shopme/reports/stable3/pilot_result.json
"""
import json
import os
import shutil
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def _load_pilot():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "pilot_dedup", os.path.join(BASE, "scripts", "pilot_no_shopme.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: recompute_pilot_dedup.py <pilot_result.json>")
        return 2
    path = sys.argv[1] if os.path.isabs(sys.argv[1]) else os.path.join(BASE, sys.argv[1])
    pilot = _load_pilot()

    with open(path, encoding="utf-8") as f:
        result = json.load(f)

    print(f"{'小类':8} {'旧合格':>6} {'新合格':>6} {'旧款式':>6} {'新款式':>6}")
    old_total = new_total = 0
    for cat in result["categories"]:
        rows = cat["products"]
        old_selected = cat["funnel"]["selected"]
        old_styles = cat["funnel"]["unique_styles"]

        # 复位代表权与「重复簇」状态，再按新规则重算
        for r in rows:
            if r.get("selection_status") == "SELECTED_DUPLICATE_CLUSTER":
                r["selection_status"] = "SELECTED"
            r.pop("dedup_note", None)
        pilot.mark_style_representatives(rows)

        selected = [r for r in rows if r["selection_status"] == "SELECTED"
                    and r["style_representative"]]
        cat["selected"] = selected
        cat["funnel"]["selected"] = len(selected)
        cat["funnel"]["unique_styles"] = len(
            {r["style_cluster"] for r in rows if r["style_cluster"]})
        cat["blocker"] = pilot.diagnose_blocker(cat["funnel"])

        old_total += old_selected
        new_total += len(selected)
        flag = "" if old_selected == len(selected) else "  <- 修正"
        print(f"{cat['subcategory']:8} {old_selected:>6} {len(selected):>6} "
              f"{old_styles:>6} {cat['funnel']['unique_styles']:>6}{flag}")

    met = sum(1 for c in result["categories"] if c["funnel"]["selected"] >= pilot.TARGET)
    result["total_selected"] = new_total
    result.setdefault("meta", {})["dedup_rule"] = "score_priority_recomputed"
    result["meta"]["dedup_note"] = ("同簇代表按「视觉分优先→可售优先」重算；"
                                    "观测/评分/证据沿用原批，未重新采集")

    bak = path + ".pre_dedupfix"
    shutil.copy2(path, bak)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print()
    print(json.dumps({"old_total": old_total, "new_total": new_total,
                      "met": met, "of": len(result["categories"]),
                      "backup": os.path.relpath(bak, BASE)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
