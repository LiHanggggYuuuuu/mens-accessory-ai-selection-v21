# -*- coding: utf-8 -*-
"""选品名单 → 可看的审核清单（单文件 HTML）。

为什么要有这个
--------------
``data/reports/选品名单_全量.md`` 是给机器读的：42 行表格，图和链接都是 markdown。
人要看这 42 件时必须逐条点开链接，而**审核的关键恰恰是图**（义乌购是工厂图，
视觉分评的是图不是实物）。所以这里把名单渲染成能一次看完的页面。

本脚本**不改任何判定**：视觉分、贡献率、运费敏感全部照抄名单，只做分组与排序。
唯一新增的是「按文档自己的一票否决线（贡献率 <10%）把件分到线下」——
分组是为了让人先看有意义的，**不是**宣布它们不合格。
"""
from __future__ import annotations

import html
import json
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "data", "reports", "选品名单_全量.md")
OUT = os.path.join(BASE, "data", "reports", "审核清单_20261026.html")

#: 文档自己的门槛：贡献率 <10% 一票否决（试点结论 §2.3 明确写「仅供排查」）
MARGIN_FLOOR = 10.0
#: 「建议索样」同时要求运费不敏感
SHIP_CLEAR = "全过"


def _num(text: str) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", text or "")
    return float(m.group()) if m else None


def _img_path(cell: str) -> str:
    """``[图](data\\cache\\visual_images\\x.jpg)`` → 相对 reports/ 的 URL。"""
    m = re.search(r"\]\(([^)]+)\)", cell or "")
    if not m:
        return ""
    raw = m.group(1).replace("\\", "/")
    # md 里写的是相对项目根的路径（data/cache/...），本页在 data/reports/
    if raw.startswith("data/"):
        raw = "../" + raw[len("data/"):]
    return raw


def _link(cell: str) -> str:
    m = re.search(r"\]\(([^)]+)\)", cell or "")
    return m.group(1) if m else ""


def parse(path: str = SRC) -> list[dict]:
    rows: list[dict] = []
    cur = ""
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if line.startswith("## "):
                cur = line[3:].strip()
                continue
            if not re.match(r"^\|\s*\d+\s*\|", line):
                continue
            c = [x.strip() for x in line.split("|")]
            if len(c) < 12:
                continue
            rows.append({
                "cat": cur,
                "name": c[2],
                "score": int(_num(c[3]) or 0),
                "wholesale": c[4],
                "retail": c[5],
                "margin_text": c[6],
                "margin": _num(c[6]),
                "ship": c[7],
                "note": c[8],
                "img": _img_path(c[9]),
                "link": _link(c[10]),
            })
    return rows


def bucket(row: dict) -> str:
    """分组：A 建议索样 / B 需判断 / C 一票否决线以下。"""
    m, ship = row["margin"], row["ship"]
    if m is None:
        return "B"
    if m < MARGIN_FLOOR:
        return "C"
    if m >= 30 and ship == SHIP_CLEAR:
        return "A"
    return "B"


GROUPS = {
    "A": ("建议先索样", "贡献率 ≥30% 且运费在 ¥2–4 全过 —— 现在就能进名单，不必等运费实测"),
    "B": ("需要你判断", "贡献率 10–30%，或运费会影响结论 —— 索样前值得先看图"),
    "C": ("一票否决线以下", "贡献率 <10%（文档自己的门槛），多为 ¥1 上下的货被 ¥3 运费吃穿"),
}


def render(rows: list[dict]) -> str:
    for r in rows:
        r["bucket"] = bucket(r)
    groups = {k: sorted([r for r in rows if r["bucket"] == k],
                        key=lambda r: -(r["margin"] if r["margin"] is not None else -999))
              for k in GROUPS}

    hard = [r for r in rows if r["score"] >= 14]
    edge = [r for r in rows if r["score"] < 14]

    def card(r: dict) -> str:
        m = f"{r['margin']:.0f}%" if r["margin"] is not None else "—"
        cls = "neg" if (r["margin"] is not None and r["margin"] < 0) else ""
        img = (f'<img loading="lazy" src="{html.escape(r["img"])}" alt="">'
               if r["img"] else '<div class="noimg">无图</div>')
        return f"""
      <div class="card" data-id="{html.escape(r['name'][:40])}">
        <a class="thumb" href="{html.escape(r['link'])}" target="_blank" rel="noopener">{img}</a>
        <div class="body">
          <div class="cat">{html.escape(r['cat'])}</div>
          <div class="name">{html.escape(r['name'])}</div>
          <div class="facts">
            <span class="sc {'hard' if r['score'] >= 14 else 'edge'}">视觉 {r['score']}</span>
            <span>批发 {html.escape(r['wholesale'])}</span>
            <span>3.5× 零售 {html.escape(r['retail'])}</span>
            <span class="mg {cls}">贡献 {m}</span>
            <span>运费 {html.escape(r['ship'])}</span>
          </div>
          {f'<div class="note">{html.escape(r["note"])}</div>' if r['note'] not in ('—', '') else ''}
          <div class="acts">
            <button data-v="sample">索样</button>
            <button data-v="skip">放弃</button>
            <button data-v="hold">待定</button>
            <a href="{html.escape(r['link'])}" target="_blank" rel="noopener">开链接 ↗</a>
          </div>
        </div>
      </div>"""

    sections = []
    for key in ("A", "B", "C"):
        title, why = GROUPS[key]
        items = groups[key]
        if not items:
            continue
        sections.append(f"""
    <section class="grp g{key}">
      <h2>{title} <span class="cnt">{len(items)} 件</span></h2>
      <p class="why">{why}</p>
      {''.join(card(r) for r in items)}
    </section>""")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>选品审核清单 · 2026-10-26</title>
<style>
  :root {{ --bg:#f7f7f8; --card:#fff; --line:#e3e4e8; --ink:#1c1d22; --dim:#6b6f7a;
           --a:#0f7b3f; --b:#8a5a00; --c:#a02020; --edge:#b26b00; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--ink);
          font:14px/1.55 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }}
  header {{ position:sticky; top:0; z-index:9; background:#fff;
            border-bottom:1px solid var(--line); padding:14px 20px; }}
  h1 {{ margin:0 0 6px; font-size:17px; }}
  .stats {{ display:flex; gap:18px; flex-wrap:wrap; color:var(--dim); font-size:13px; }}
  .stats b {{ color:var(--ink); font-size:15px; }}
  .banner {{ margin:10px 0 0; padding:9px 12px; background:#fff8e6;
             border:1px solid #f0dcae; border-radius:6px; font-size:12.5px; color:#5c4a12; }}
  main {{ padding:18px 20px 60px; max-width:1080px; margin:0 auto; }}
  section.grp {{ margin-bottom:30px; }}
  h2 {{ font-size:15px; margin:0 0 4px; }}
  .gA h2 {{ color:var(--a); }} .gB h2 {{ color:var(--b); }} .gC h2 {{ color:var(--c); }}
  .cnt {{ color:var(--dim); font-weight:400; font-size:13px; }}
  .why {{ margin:0 0 12px; color:var(--dim); font-size:12.5px; }}
  .card {{ display:flex; gap:14px; background:var(--card); border:1px solid var(--line);
           border-radius:10px; padding:12px; margin-bottom:10px; }}
  .thumb {{ flex:0 0 96px; height:96px; border-radius:8px; overflow:hidden;
            background:#eef0f3; display:block; }}
  .thumb img {{ width:100%; height:100%; object-fit:cover; }}
  .noimg {{ display:flex; align-items:center; justify-content:center;
            height:100%; color:var(--dim); font-size:12px; }}
  .body {{ flex:1; min-width:0; }}
  .cat {{ color:var(--dim); font-size:12px; }}
  .name {{ font-weight:600; margin:2px 0 6px; word-break:break-all; }}
  .facts {{ display:flex; gap:12px; flex-wrap:wrap; font-size:12.5px; color:var(--dim); }}
  .sc {{ padding:1px 6px; border-radius:4px; font-weight:600; }}
  .sc.hard {{ background:#e3f5e9; color:var(--a); }}
  .sc.edge {{ background:#fdf0dd; color:var(--edge); }}
  .mg {{ font-weight:600; color:var(--ink); }}
  .mg.neg {{ color:var(--c); }}
  .note {{ margin-top:5px; font-size:12px; color:var(--dim); }}
  .acts {{ margin-top:8px; display:flex; gap:8px; align-items:center; }}
  .acts button {{ font:inherit; font-size:12.5px; padding:3px 10px; border-radius:6px;
                  border:1px solid var(--line); background:#fff; cursor:pointer; }}
  .acts button:hover {{ border-color:#b9bcc4; }}
  .acts a {{ font-size:12.5px; color:#0a5cc4; text-decoration:none; }}
  .card[data-v="sample"] {{ border-color:#9ed3b1; background:#f5fbf7; }}
  .card[data-v="skip"] {{ opacity:.45; }}
  .card[data-v="hold"] {{ border-color:#f0dcae; background:#fffdf6; }}
  footer {{ color:var(--dim); font-size:12px; padding:0 20px 40px; max-width:1080px; margin:0 auto; }}
</style></head><body>
<header>
  <h1>选品审核清单 · 2026-10-26</h1>
  <div class="stats">
    <span>合计 <b>{len(rows)}</b> 件</span>
    <span>建议索样 <b>{len(groups['A'])}</b></span>
    <span>需判断 <b>{len(groups['B'])}</b></span>
    <span>线下 <b>{len(groups['C'])}</b></span>
    <span>视觉 ≥14（硬过线）<b>{len(hard)}</b></span>
    <span>视觉 12–13（边界件）<b>{len(edge)}</b></span>
  </div>
  <div class="banner">分组只按<b>文档自己写的门槛</b>（贡献率 10%、运费 ¥2–4 敏感性）排，
  不改任何判定。视觉 12–13 的 {len(edge)} 件按试点结论 §4.3 属于「N=3 判错率约 10%」的区间，
  <b>它们进这份名单本身就不代表证据闭合</b>。点「索样/放弃/待定」只在本地记，不会回写任何库。</div>
</header>
<main>{''.join(sections)}</main>
<footer>来源：data/reports/选品名单_全量.md（覆盖 cov1–cov5，42 件 / 18 个小类）。
图取自 data/cache/visual_images/ 本地缓存。价格口径：零售 = 批发 × 3.5，贡献率含平台费 5% + 运费 ¥3（假设均值）。</footer>
<script>
  const KEY = 'dcc-review-20261026';
  const saved = JSON.parse(localStorage.getItem(KEY) || '{{}}');
  document.querySelectorAll('.card').forEach(c => {{
    const id = c.dataset.id;
    if (saved[id]) c.dataset.v = saved[id];
    c.querySelectorAll('button[data-v]').forEach(b => {{
      b.onclick = () => {{
        const v = b.dataset.v;
        if (c.dataset.v === v) {{ delete c.dataset.v; delete saved[id]; }}
        else {{ c.dataset.v = v; saved[id] = v; }}
        localStorage.setItem(KEY, JSON.stringify(saved));
      }};
    }});
  }});
</script>
</body></html>"""


def main() -> int:
    if not os.path.isfile(SRC):
        print(f"REFUSE：找不到名单 {SRC}", file=sys.stderr)
        return 2
    rows = parse()
    if not rows:
        print("REFUSE：名单一条都没解析出来（表格结构可能已变）", file=sys.stderr)
        return 2
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write(render(rows))
    counts: dict[str, int] = {}
    for r in rows:
        counts[bucket(r)] = counts.get(bucket(r), 0) + 1
    print(f"WROTE {OUT}")
    print(f"  {len(rows)} 件 | 建议索样 {counts.get('A', 0)} | 需判断 {counts.get('B', 0)} "
          f"| 线下 {counts.get('C', 0)}")
    no_img = [r["name"][:20] for r in rows if not r["img"]]
    print(f"  缺图 {len(no_img)} 件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
