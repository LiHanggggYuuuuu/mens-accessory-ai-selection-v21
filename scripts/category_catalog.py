"""品类清单：打印/导出 10 大类 × 52 小类的明细（零采集成本，只读已有产物）。

数据来源：
- `data/category_pool.json`  —— 三态品类池（confirmed/candidate/blocked），唯一权威
- `data/pilot_no_shopme/reports/coverage_matrix.md` —— 各小类在现有商品里的数量与是否做过

用途：回答「现在有几大类几小类、每类做到哪一步」，避免再去翻覆盖矩阵或凭记忆报数。
"""
import json
import os
import re

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POOL = os.path.join(BASE, "data", "category_pool.json")
MATRIX = os.path.join(BASE, "data", "pilot_no_shopme", "reports", "coverage_matrix.md")
OUT_MD = os.path.join(BASE, "data", "pilot_no_shopme", "reports", "category_catalog.md")

_ROW = re.compile(r"\| (\S+) \| (\S+) \| (\d+) \| (—|✅) \| (—|\d+) \|")


def load_pool(path: str = POOL) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_matrix(path: str = MATRIX) -> dict:
    """解析覆盖矩阵的 52 行明细 -> {(大类, 小类): (商品数, 是否做过, 合格数或'—')}。"""
    rows: dict = {}
    if not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = _ROW.match(line)
            if m:
                rows[(m.group(1), m.group(2))] = (
                    int(m.group(3)), m.group(4) == "✅", m.group(5))
    return rows


def build_catalog(pool: dict, rows: dict) -> dict:
    """组装清单。缺失的小类不会被静默丢掉，会保留并标 missing=True。"""
    majors = []
    total = 0
    for major, subs in (pool.get("confirmed") or {}).items():
        items = []
        for sub in subs:
            total += 1
            n, done, ok = rows.get((major, sub), (None, False, "—"))
            items.append({
                "major": major, "sub": sub, "goods": n, "done": done,
                "selected": None if ok in ("—", None) else int(ok),
                "missing": n is None,
            })
        majors.append({"major": major, "subs": items})
    done_total = sum(1 for m in majors for i in m["subs"] if i["done"])
    return {
        "majors": majors,
        "major_count": len(majors),
        "sub_count": total,
        "done_count": done_total,
        "selected_total": sum(i["selected"] or 0 for m in majors for i in m["subs"]),
        "candidate": list(pool.get("candidate") or []),
        "blocked": list(pool.get("blocked") or []),
    }


def render_markdown(cat: dict) -> str:
    L = []
    L.append("# 品类清单（10 大类 / 52 小类）")
    L.append("")
    L.append(f"- 品类池 **{cat['major_count']} 大类 / {cat['sub_count']} 小类**"
             f"（`data/category_pool.json` 的 confirmed）")
    L.append(f"- 不依赖 Shopme 试点做过 **{cat['done_count']}/{cat['sub_count']} 小类**"
             f" = **{cat['done_count'] / cat['sub_count'] * 100:.1f}%**")
    L.append(f"- 试点合格款合计 **{cat['selected_total']} 款**（仅来自已做的 "
             f"{cat['done_count']} 个小类）")
    L.append(f"- 待确认候选 **{len(cat['candidate'])} 条**；黑名单 **{len(cat['blocked'])} 条**"
             f"（{'、'.join(cat['blocked']) or '无'}）")
    L.append("")
    L.append("> `商品数` = 现有 1199 条试点数据里能归到该小类的件数，**0 只说明本次搜索词没带出来，"
             "不代表市场没有**。")
    L.append("> `合格` 仅统计本轮试点，不含 V2.1 父批次历史成绩。")
    L.append("")
    L.append("| 大类 | 小类数 | 已做 | 合格款 |")
    L.append("|---|---|---|---|")
    for m in cat["majors"]:
        done = sum(1 for i in m["subs"] if i["done"])
        sel = sum(i["selected"] or 0 for i in m["subs"])
        L.append(f"| {m['major']} | {len(m['subs'])} | {done} | {sel} |")
    L.append(f"| **合计** | **{cat['sub_count']}** | **{cat['done_count']}** "
             f"| **{cat['selected_total']}** |")
    L.append("")
    L.append("## 逐类明细")
    L.append("")
    L.append("| 大类 | 小类 | 商品数 | 试点做过 | 合格 | 补采优先级 |")
    L.append("|---|---|---|---|---|---|")
    for m in cat["majors"]:
        for i in m["subs"]:
            if i["done"]:
                pri = "已做"
            elif i["goods"] is None or i["goods"] == 0:
                pri = "需新搜索词"
            elif i["goods"] >= 20:
                pri = "**可直采**"
            else:
                pri = "需补搜索"
            goods = "?" if i["goods"] is None else str(i["goods"])
            L.append(f"| {i['major']} | {i['sub']} | {goods} | "
                     f"{'✅' if i['done'] else '—'} | "
                     f"{'—' if i['selected'] is None else i['selected']} | {pri} |")
    L.append("")
    return "\n".join(L)


def main() -> None:
    cat = build_catalog(load_pool(), load_matrix())
    md = render_markdown(cat)
    os.makedirs(os.path.dirname(OUT_MD), exist_ok=True)
    with open(OUT_MD, "w", encoding="utf-8") as f:
        f.write(md)
    print(md)
    print(f"已写出 {os.path.relpath(OUT_MD, BASE)}")


if __name__ == "__main__":
    main()
