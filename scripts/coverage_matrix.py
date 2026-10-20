# -*- coding: utf-8 -*-
"""52 小类覆盖矩阵 + 自主发现候选（零采集成本，只读已有数据）。

为什么需要这个脚本：
试点只做了 10 个小类，但**10 大类是各抽 1 个**，小类层面只覆盖 19%。
这份矩阵回答三件事：
  1. 52 个小类里，哪些已有商品、哪些一件没有（缺口在哪）
  2. 已采的 1199 条商品实际横跨多少个小类（搜索会带出邻近品类，这部分被丢弃了）
  3. 不属于 52 小类的商品里，有没有值得新增的品类（自主发现的证据）

纪律：
- **0 商品 ≠ 市场没有**。本数据只来自 10 个搜索词，某类为 0 只说明「我们的词没带出它」。
- 未归类商品里大量是无关类目（义乌购相关性差），只能按候选词表分组，不做无监督挖掘
  （n-gram 会把「罩男」「士内」这类切片噪声当品类词）。
"""
import collections
import glob
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from v2 import taxonomy  # noqa: E402

POOL = os.path.join(BASE, "data", "category_pool.json")
RAW_DIR = os.environ.get("COV_RAW_DIR") or os.path.join(
    BASE, "data", "pilot_no_shopme", "raw", "full10")
RESULT = os.environ.get("COV_RESULT") or os.path.join(
    BASE, "data", "pilot_no_shopme", "reports", "borderline5", "pilot_result.json")
OUT_MD = os.environ.get("COV_OUT") or os.path.join(
    BASE, "data", "pilot_no_shopme", "reports", "coverage_matrix.md")

# 52 小类之外的候选品类（男性配饰领域的人工判断词表）。
# 不用无监督 n-gram：实测噪声极高，会把「罩男」「晒面」「士内」当品类词。
NEW_CATEGORY_GROUPS = [
    ("防护面罩/脖套", ["面罩", "脖套", "围脖", "面巾", "护颈", "脸罩"]),
    ("发带/头带", ["发带", "束发", "头带", "发箍"]),
    ("发帽/骑行帽", ["发帽", "打底帽", "骑行帽", "包头帽"]),
    ("领结/领花", ["领结", "领花"]),
    ("手套/袖套", ["手套", "袖套", "护臂"]),
    ("脚链/脚环", ["脚链", "脚环", "脚踝链"]),
    ("腰包/胸包", ["腰包", "胸包"]),
]
# 明显不属于「男士配饰」的类目，只用于统计噪声比例，不参与候选
IRRELEVANT = ["内裤", "内衣", "T恤", "外套", "羽绒", "瑜伽服", "充气", "纽扣",
              "连衣裙", "短裙", "鞋子", "拖鞋", "打火机"]


def load_pool() -> dict:
    with open(POOL, encoding="utf-8") as f:
        return json.load(f)["confirmed"]


def load_titles(raw_dir: str) -> dict:
    """去重后的商品（只读搜索结果页，不读详情）。"""
    rows = {}
    for path in sorted(glob.glob(os.path.join(raw_dir, "*.json"))):
        if "detail" in os.path.basename(path):
            continue
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for it in data.get("items") or []:
            rows[it["product_id"]] = it
    return rows


def load_pilot(result_path: str) -> tuple[set, dict]:
    """试点做过的小类，以及每类的合格款数。"""
    if not os.path.exists(result_path):
        return set(), {}
    with open(result_path, encoding="utf-8") as f:
        res = json.load(f)
    done = {c["subcategory"] for c in res["categories"]}
    qualified = {c["subcategory"]: c["funnel"]["selected"] for c in res["categories"]}
    return done, qualified


def classify_new(title: str) -> str:
    for name, kws in NEW_CATEGORY_GROUPS:
        if any(k in title for k in kws):
            return name
    if any(k in title for k in IRRELEVANT):
        return "非配饰(噪声)"
    return "其他未归类"


def build(pool: dict, rows: dict, done: set, qualified: dict) -> dict:
    by_sub = collections.Counter()
    for it in rows.values():
        sub, _ = taxonomy.classify_subcategory(it["title"])
        if sub:
            by_sub[sub] += 1

    majors = []
    for major, subs in pool.items():
        line = {"major": major, "total": len(subs), "rows": []}
        for sub in subs:
            line["rows"].append({
                "sub": sub, "products": by_sub.get(sub, 0),
                "piloted": sub in done, "qualified": qualified.get(sub, 0),
            })
        line["piloted"] = sum(1 for r in line["rows"] if r["piloted"])
        line["with_products"] = sum(1 for r in line["rows"] if r["products"] > 0)
        majors.append(line)

    unclassified = [it for it in rows.values()
                    if not taxonomy.classify_subcategory(it["title"])[0]]
    groups = collections.Counter()
    samples = collections.defaultdict(list)
    for it in unclassified:
        g = classify_new(it["title"])
        groups[g] += 1
        if len(samples[g]) < 3:
            samples[g].append({"title": it["title"][:52],
                               "price_low": it.get("price_low"),
                               "product_id": it["product_id"]})
    return {"majors": majors, "total_products": len(rows),
            "classified": len(rows) - len(unclassified),
            "unclassified": len(unclassified),
            "unclassified_groups": groups, "unclassified_samples": samples,
            "subs_covered_by_data": len(by_sub)}


def render(m: dict, pool: dict) -> str:
    L = []
    done_n = sum(1 for x in m["majors"] for r in x["rows"] if r["piloted"])
    total_sub = sum(x["total"] for x in m["majors"])
    L.append("# 52 小类覆盖矩阵（基于现有数据，零采集成本）")
    L.append("")
    L.append(f"- 品类池合计 **{len(m['majors'])} 大类 / {total_sub} 小类**")
    L.append(f"- 试点实际做过 **{done_n} 个小类**（每大类各抽 1 个）= "
             f"**{done_n / total_sub * 100:.1f}% 的小类覆盖**，剩余 "
             f"**{total_sub - done_n} 个未做**")
    L.append(f"- 已采商品 **{m['total_products']} 条**（去重），其中 "
             f"**{m['classified']} 条**能归入小类、"
             f"**{m['unclassified']} 条**归不进（{m['unclassified'] / m['total_products'] * 100:.1f}%）")
    L.append(f"- **重要口径**：这批数据横跨 **{m['subs_covered_by_data']} 个小类**，"
             "远超实际做的 10 个——搜索邻近品类时会顺带返回别的小类商品，"
             "但这些商品当时被丢弃了（只保留目标小类）")
    L.append("")
    L.append("> ⚠️ **0 商品 ≠ 市场没有**。本数据只来自 10 个搜索词，"
             "某小类为 0 只说明「我们的搜索词没带出它」，不代表该品类无货。")
    L.append("")
    L.append("> ⚠️ **本矩阵只反映「不依赖 Shopme 试点」的覆盖**，不是项目整体覆盖。"
             "V2.1 父批次（FULL_20261011）历史上已达标的小类（棒球帽、墨镜、眼镜框、古巴链、"
             "蛇骨链、印章戒、徽章、领针、方巾、bandana）另计；本工作树无父批次产物，"
             "因此**没有合并计算，也没有据此推断项目整体覆盖**。")
    L.append("")
    L.append("## 1. 按大类看覆盖")
    L.append("")
    L.append("| 大类 | 小类数 | 已做 | 数据里出现过的小类 | 覆盖率 |")
    L.append("|---|---|---|---|---|")
    for x in m["majors"]:
        L.append(f"| {x['major']} | {x['total']} | {x['piloted']} | "
                 f"{x['with_products']} | {x['piloted'] / x['total'] * 100:.0f}% |")
    L.append("")
    L.append("## 2. 52 小类逐项")
    L.append("")
    L.append("`商品数` = 现有 1199 条里能归到该小类的商品数（0 说明没搜到，不是没有）；"
             "`已做` = 是否进了试点；`合格` = 该小类最终合格款数。")
    L.append("")
    L.append("| 大类 | 小类 | 商品数 | 已做 | 合格 | 优先级 |")
    L.append("|---|---|---|---|---|---|")
    for x in m["majors"]:
        for r in x["rows"]:
            if r["piloted"]:
                pri = "已做"
            elif r["products"] >= 20:
                pri = "**可直采**"
            elif r["products"] > 0:
                pri = "需补搜索"
            else:
                pri = "需新搜索词"
            L.append(f"| {x['major']} | {r['sub']} | {r['products']} | "
                     f"{'✅' if r['piloted'] else '—'} | {r['qualified'] or '—'} | {pri} |")
    L.append("")
    L.append("## 3. 缺口分三类（决定补采成本）")
    L.append("")
    ready = [(x["major"], r["sub"], r["products"]) for x in m["majors"]
             for r in x["rows"] if not r["piloted"] and r["products"] >= 20]
    need_search = [(x["major"], r["sub"], r["products"]) for x in m["majors"]
                   for r in x["rows"] if not r["piloted"] and 0 < r["products"] < 20]
    none_yet = [(x["major"], r["sub"], r["products"]) for x in m["majors"]
                for r in x["rows"] if not r["piloted"] and r["products"] == 0]
    L.append(f"### 3.1 数据里已有足够商品，可直接进详情+视觉（{len(ready)} 类）")
    L.append("")
    if ready:
        L.append("| 大类 | 小类 | 已有商品 |")
        L.append("|---|---|---|")
        for maj, sub, n in sorted(ready, key=lambda t: -t[2]):
            L.append(f"| {maj} | {sub} | {n} |")
    else:
        L.append("（无）")
    L.append("")
    L.append(f"### 3.2 有少量商品，补搜索后可用（{len(need_search)} 类）")
    L.append("")
    L.append("、".join(f"{sub}({n})" for _m, sub, n in need_search) or "（无）")
    L.append("")
    L.append(f"### 3.3 现有数据完全没有，必须换搜索词（{len(none_yet)} 类）")
    L.append("")
    L.append("、".join(sub for _m, sub, _n in none_yet) or "（无）")
    L.append("")
    L.append("## 4. 自主发现：不属于 52 小类的商品")
    L.append("")
    g = m["unclassified_groups"]
    L.append("| 分组 | 商品数 | 说明 |")
    L.append("|---|---|---|")
    for name, n in g.most_common():
        note = {"非配饰(噪声)": "完全无关类目，说明来源站相关性差",
                "其他未归类": "未命中任何已知/候选品类词"}.get(name, "**候选新小类**")
        L.append(f"| {name} | {n} | {note} |")
    L.append("")
    cand = [(k, v) for k, v in g.items()
            if k not in ("非配饰(噪声)", "其他未归类")]
    if cand:
        L.append("### 4.1 候选新小类（需店主确认是否纳入）")
        L.append("")
        for name, n in sorted(cand, key=lambda t: -t[1]):
            L.append(f"**{name}**（{n} 件）")
            L.append("")
            for s in m["unclassified_samples"].get(name, []):
                price = f"¥{s['price_low']}" if s.get("price_low") else "价格缺"
                L.append(f"- {s['title']}（{price}）")
            L.append("")
    L.append("### 4.2 为什么自主发现之前没产出")
    L.append("")
    L.append("1. 试点脚本**没有接入** `v2/discovery.py`（该模块的 "
             "`validate_discovery_proposal` / `discovery_summary` 在业务代码里零调用点）")
    L.append("2. 品类池 `candidate` 为 **0 条**，没有待确认候选可喂给发现环节")
    L.append("3. 即便接上，信噪比也低：未归类商品里"
             f"**{g.get('非配饰(噪声)', 0)} 件是完全无关类目**"
             f"（内裤/充气服/瑜伽服/纽扣等），真候选只有 "
             f"**{sum(n for _k, n in cand)} 件**（占全部商品的 "
             f"{sum(n for _k, n in cand) / m['total_products'] * 100:.1f}%）")
    L.append("")
    L.append("→ 结论：自主发现**能产出，但产出很少**，且必须人工确认才算数。"
             "指望它自动扩品类不现实；它的价值是「补漏」而不是「扩张」。")
    L.append("")
    return "\n".join(L)


def main() -> int:
    pool = load_pool()
    rows = load_titles(RAW_DIR)
    done, qualified = load_pilot(RESULT)
    if not rows:
        print(f"没有可用数据：{RAW_DIR}")
        return 1
    m = build(pool, rows, done, qualified)
    md = render(m, pool)
    os.makedirs(os.path.dirname(OUT_MD), exist_ok=True)
    with open(OUT_MD, "w", encoding="utf-8") as f:
        f.write(md)
    total_sub = sum(x["total"] for x in m["majors"])
    print(f"商品 {m['total_products']} 条 / 小类 {total_sub} / "
          f"已做 {sum(1 for x in m['majors'] for r in x['rows'] if r['piloted'])} / "
          f"数据横跨 {m['subs_covered_by_data']} 小类")
    print(f"未归类 {m['unclassified']} 条 -> {dict(m['unclassified_groups'].most_common(4))}")
    print(f"报告：{os.path.relpath(OUT_MD, BASE)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
