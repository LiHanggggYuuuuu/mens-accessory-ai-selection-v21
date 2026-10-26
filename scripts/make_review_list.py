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

审核结果的提交路径
------------------
页面只是采集端。点完 -> 点「导出 JSON」-> 得到 ``审核结果_*.json`` ->
跑 ``python scripts/apply_review.py <那个文件>``（默认只预演，加 ``--apply`` 才写）。
接收端会逐条核对序号与商品名是否与当前名单一致，不一致拒绝写入（防止拿旧导出覆盖新名单）。
"""
from __future__ import annotations

import hashlib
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

VERDICT_LABEL = {"sample": "索样", "skip": "放弃", "hold": "待定"}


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


def source_sha(path: str = SRC) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def parse(path: str = SRC) -> list[dict]:
    rows: list[dict] = []
    cur = ""
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if line.startswith("## "):
                cur = line[3:].strip()
                continue
            m = re.match(r"^\|\s*(\d+)\s*\|", line)
            if not m:
                continue
            c = [x.strip() for x in line.split("|")]
            # 12 列 + 首尾空串 = 14 段。c[11] 是「状态（待发起）」，c[12] 才是「店主审核」。
            if len(c) < 14:
                raise ValueError(f"名单第 {m.group(1)} 号行只有 {len(c)} 段，表结构变了")
            rows.append({
                "idx": int(m.group(1)),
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
                "status": c[11],
                "review": c[12],
            })
    return rows


def row_key(row: dict) -> str:
    """全局唯一键。

    名单里的「序号」是**每个小类各自从 1 开始**的（实测最大到 5，42 行只有 5 个不同序号），
    直接拿序号当身份会让 18 个「#1」互相覆盖。所以键是「小类|序号」，
    商品名只作第二重校验，不单独当键（标题可能被截断）。
    """
    return f"{row['cat']}|{row['idx']}"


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

CARD_TPL = """
      <div class="card" data-key="{key}" data-idx="{idx}" data-cat="{cat_attr}" data-name="{name_attr}">
        <a class="thumb" href="{link}" target="_blank" rel="noopener">{img}</a>
        <div class="body">
          <div class="cat">{cat} · #{idx}</div>
          <div class="name">{name}</div>
          <div class="facts">
            <span class="sc {sc_cls}">视觉 {score}</span>
            <span>批发 {wholesale}</span>
            <span>3.5× 零售 {retail}</span>
            <span class="mg {mg_cls}">贡献 {mg}</span>
            <span>运费 {ship}</span>
          </div>
          {note_html}
          <div class="acts">
            <button type="button" data-v="sample">索样</button>
            <button type="button" data-v="skip">放弃</button>
            <button type="button" data-v="hold">待定</button>
            <span class="cur" data-cur>未选</span>
            <a href="{link}" target="_blank" rel="noopener">开链接 ↗</a>
          </div>
        </div>
      </div>"""


def _card(r: dict) -> str:
    mg = f"{r['margin']:.0f}%" if r["margin"] is not None else "—"
    img = (f'<img loading="lazy" src="{html.escape(r["img"])}" alt="">'
           if r["img"] else '<div class="noimg">无图</div>')
    note_html = (f'<div class="note">{html.escape(r["note"])}</div>'
                 if r["note"] not in ("—", "") else "")
    return CARD_TPL.format(
        key=html.escape(row_key(r), quote=True),
        idx=r["idx"],
        cat_attr=html.escape(r["cat"], quote=True),
        name_attr=html.escape(r["name"][:60], quote=True),
        link=html.escape(r["link"], quote=True),
        img=img,
        cat=html.escape(r["cat"]),
        name=html.escape(r["name"]),
        sc_cls="hard" if r["score"] >= 14 else "edge",
        score=r["score"],
        wholesale=html.escape(r["wholesale"]),
        retail=html.escape(r["retail"]),
        mg=mg,
        mg_cls="neg" if (r["margin"] is not None and r["margin"] < 0) else "",
        ship=html.escape(r["ship"]),
        note_html=note_html,
    )


PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>选品审核清单 · 2026-10-26</title>
<style>
  :root { --bg:#f7f7f8; --card:#fff; --line:#e3e4e8; --ink:#1c1d22; --dim:#6b6f7a;
           --a:#0f7b3f; --b:#8a5a00; --c:#a02020; --edge:#b26b00; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--ink);
          font:14px/1.55 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
          padding-bottom:150px; }
  header { position:sticky; top:0; z-index:9; background:#fff;
            border-bottom:1px solid var(--line); padding:14px 20px; }
  h1 { margin:0 0 6px; font-size:17px; }
  .stats { display:flex; gap:18px; flex-wrap:wrap; color:var(--dim); font-size:13px; }
  .stats b { color:var(--ink); font-size:15px; }
  .banner { margin:10px 0 0; padding:9px 12px; background:#fff8e6;
             border:1px solid #f0dcae; border-radius:6px; font-size:12.5px; color:#5c4a12; }
  main { padding:18px 20px 20px; max-width:1080px; margin:0 auto; }
  section.grp { margin-bottom:30px; }
  h2 { font-size:15px; margin:0 0 4px; }
  .gA h2 { color:var(--a); } .gB h2 { color:var(--b); } .gC h2 { color:var(--c); }
  .cnt { color:var(--dim); font-weight:400; font-size:13px; }
  .why { margin:0 0 12px; color:var(--dim); font-size:12.5px; }
  .card { display:flex; gap:14px; background:var(--card); border:1px solid var(--line);
           border-radius:10px; padding:12px; margin-bottom:10px; }
  .thumb { flex:0 0 96px; height:96px; border-radius:8px; overflow:hidden;
            background:#eef0f3; display:block; }
  .thumb img { width:100%; height:100%; object-fit:cover; }
  .noimg { display:flex; align-items:center; justify-content:center;
            height:100%; color:var(--dim); font-size:12px; }
  .body { flex:1; min-width:0; }
  .cat { color:var(--dim); font-size:12px; }
  .name { font-weight:600; margin:2px 0 6px; word-break:break-all; }
  .facts { display:flex; gap:12px; flex-wrap:wrap; font-size:12.5px; color:var(--dim); }
  .sc { padding:1px 6px; border-radius:4px; font-weight:600; }
  .sc.hard { background:#e3f5e9; color:var(--a); }
  .sc.edge { background:#fdf0dd; color:var(--edge); }
  .mg { font-weight:600; color:var(--ink); }
  .mg.neg { color:var(--c); }
  .note { margin-top:5px; font-size:12px; color:var(--dim); }
  .acts { margin-top:8px; display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  .acts button { font:inherit; font-size:12.5px; padding:3px 10px; border-radius:6px;
                  border:1px solid var(--line); background:#fff; cursor:pointer; }
  .acts button:hover { border-color:#b9bcc4; }
  .acts button.on { background:#1c1d22; color:#fff; border-color:#1c1d22; }
  .cur { font-size:12px; color:var(--dim); }
  .acts a { font-size:12.5px; color:#0a5cc4; text-decoration:none; }
  .card[data-v="sample"] { border-color:#9ed3b1; background:#f5fbf7; }
  .card[data-v="skip"] { opacity:.45; }
  .card[data-v="hold"] { border-color:#f0dcae; background:#fffdf6; }
  footer { color:var(--dim); font-size:12px; padding:0 20px 20px; max-width:1080px; margin:0 auto; }

  /* 底部提交栏 */
  .bar { position:fixed; left:0; right:0; bottom:0; z-index:20; background:#fff;
          border-top:1px solid var(--line); box-shadow:0 -2px 10px rgba(0,0,0,.06);
          padding:10px 20px; }
  .bar-in { max-width:1080px; margin:0 auto; }
  .bar-row { display:flex; gap:14px; align-items:center; flex-wrap:wrap; font-size:13px; }
  .bar b { font-size:15px; }
  .bar .grow { flex:1; }
  .bar button { font:inherit; font-size:13px; padding:7px 16px; border-radius:7px;
                 border:1px solid var(--line); background:#fff; cursor:pointer; }
  .bar button.primary { background:#0a5cc4; color:#fff; border-color:#0a5cc4;
                         font-weight:600; }
  .bar button:disabled { opacity:.45; cursor:not-allowed; }
  .warn { color:var(--c); font-size:12px; }
  .hint { color:var(--dim); font-size:12px; }
  #outwrap { display:none; margin-top:8px; }
  #outwrap textarea { width:100%; height:120px; font:12px/1.4 Consolas,monospace;
                       border:1px solid var(--line); border-radius:6px; padding:8px;
                       background:#fbfbfc; resize:vertical; }
</style></head><body>
<header>
  <h1>选品审核清单 · 2026-10-26</h1>
  <div class="stats">
    <span>合计 <b>@@TOTAL@@</b> 件</span>
    <span>建议索样 <b>@@NA@@</b></span>
    <span>需判断 <b>@@NB@@</b></span>
    <span>线下 <b>@@NC@@</b></span>
    <span>视觉 ≥14（硬过线）<b>@@NHARD@@</b></span>
    <span>视觉 12–13（边界件）<b>@@NEDGE@@</b></span>
  </div>
  <div class="banner">分组只按<b>文档自己写的门槛</b>（贡献率 10%、运费 ¥2–4 敏感性）排，
  不改任何判定。视觉 12–13 的 @@NEDGE@@ 件按试点结论 §4.3 属于「N=3 判错率约 10%」的区间，
  <b>它们进这份名单本身就不代表证据闭合</b>。选完在页面底部<b>导出 JSON</b>，
  再跑 <code>python scripts/apply_review.py &lt;导出的文件&gt;</code> 才算提交。</div>
</header>
<main>@@SECTIONS@@</main>
<footer>来源：data/reports/选品名单_全量.md（覆盖 cov1–cov5，@@TOTAL@@ 件 / @@NCAT@@ 个小类）。
图取自 data/cache/visual_images/ 本地缓存。价格口径：零售 = 批发 × 3.5，贡献率含平台费 5% + 运费 ¥3（假设均值）。
名单指纹 sha256 = @@SHA@@（提交时用它防「拿旧导出覆盖新名单」）。</footer>

<div class="bar"><div class="bar-in">
  <div class="bar-row">
    <span>已选 <b id="n-decided">0</b> / @@TOTAL@@</span>
    <span class="hint">索样 <span id="n-sample">0</span> · 放弃 <span id="n-skip">0</span> · 待定 <span id="n-hold">0</span></span>
    <span class="grow"></span>
    <span id="store-warn" class="warn"></span>
    <button type="button" id="btn-export" class="primary">导出 JSON</button>
    <button type="button" id="btn-copy">复制 JSON</button>
    <button type="button" id="btn-reset">清空</button>
  </div>
  <div class="hint" id="howto">导出后得到 <code>审核结果_*.json</code>，
    在项目根跑 <code>python scripts/apply_review.py 该文件</code> 预演，确认无误再加 <code>--apply</code> 写入。</div>
  <div id="outwrap">
    <textarea id="out" readonly spellcheck="false"></textarea>
    <div class="hint">下载被拦（预览面板常见）时，全选上面的文本复制，自己存成 .json 文件即可。</div>
  </div>
</div></div>

<script>
(function () {
  var KEY = 'dcc-review-20261026';
  var LABEL = { sample: '索样', skip: '放弃', hold: '待定' };
  var saved = {};
  var storeOk = true;
  try {
    var raw = localStorage.getItem(KEY);
    if (raw) saved = JSON.parse(raw) || {};
  } catch (e) { storeOk = false; }

  var cards = Array.prototype.slice.call(document.querySelectorAll('.card'));
  // 键是「小类|序号」：名单里序号是按小类各自从 1 开始的，只用序号会互相覆盖
  var meta = cards.map(function (c) {
    return { key: c.dataset.key, idx: parseInt(c.dataset.idx, 10),
             cat: c.dataset.cat, name: c.dataset.name };
  });

  function persist() {
    if (!storeOk) return false;
    try { localStorage.setItem(KEY, JSON.stringify(saved)); return true; }
    catch (e) { storeOk = false; return false; }
  }

  function paint(c) {
    var key = c.dataset.key, v = saved[key];
    var cur = c.querySelector('[data-cur]');
    Array.prototype.forEach.call(c.querySelectorAll('button[data-v]'), function (b) {
      b.classList.toggle('on', b.dataset.v === v);
    });
    if (cur) cur.textContent = v ? ('已选：' + LABEL[v]) : '未选';
    if (v) { c.setAttribute('data-v', v); } else { c.removeAttribute('data-v'); }
  }

  function tally() {
    var n = { sample: 0, skip: 0, hold: 0 };
    Object.keys(saved).forEach(function (k) { if (n[saved[k]] !== undefined) n[saved[k]]++; });
    var d = n.sample + n.skip + n.hold;
    document.getElementById('n-decided').textContent = d;
    document.getElementById('n-sample').textContent = n.sample;
    document.getElementById('n-skip').textContent = n.skip;
    document.getElementById('n-hold').textContent = n.hold;
    document.getElementById('btn-export').disabled = d === 0;
    document.getElementById('btn-copy').disabled = d === 0;
    return n;
  }

  function buildJson() {
    var n = tally();
    var out = { schema: 'dcc.review_decisions/1', reviewed_at: new Date().toISOString(),
                source_sha256: '@@SHA@@', source: 'data/reports/选品名单_全量.md',
                counts: { sample: n.sample, skip: n.skip, hold: n.hold,
                          undecided: cards.length - (n.sample + n.skip + n.hold) },
                decisions: [] };
    meta.forEach(function (m) {
      var v = saved[m.key];
      if (v) out.decisions.push({ key: m.key, idx: m.idx, cat: m.cat,
                                   name: m.name, verdict: v });
    });
    return JSON.stringify(out, null, 2);
  }

  cards.forEach(function (c) {
    paint(c);
    Array.prototype.forEach.call(c.querySelectorAll('button[data-v]'), function (b) {
      b.addEventListener('click', function (ev) {
        ev.preventDefault(); ev.stopPropagation();
        var key = c.dataset.key, v = b.dataset.v;
        if (saved[key] === v) { delete saved[key]; } else { saved[key] = v; }
        persist(); paint(c); tally();
      });
    });
  });

  if (!storeOk) {
    document.getElementById('store-warn').textContent = '此环境禁用了本地存储，刷新会丢选择 —— 审完请立刻导出。';
  }

  document.getElementById('btn-export').addEventListener('click', function () {
    var text = buildJson();
    var name = '审核结果_' + new Date().toISOString().slice(0, 10).replace(/-/g, '') + '.json';
    var ok = false;
    try {
      var blob = new Blob([text], { type: 'application/json' });
      var url = URL.createObjectURL(blob);
      var a = document.createElement('a');
      a.href = url; a.download = name;
      document.body.appendChild(a); a.click(); document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 4000);
      ok = true;
    } catch (e) { ok = false; }
    var wrap = document.getElementById('outwrap');
    wrap.style.display = 'block';
    document.getElementById('out').value = text;
    document.getElementById('howto').textContent = ok
      ? ('已尝试下载 ' + name + '；若没看到文件，用下面的文本自己保存。下一步：python scripts/apply_review.py ' + name + ' --apply')
      : ('下载被拦，请复制下面的文本，存成 ' + name + ' 后跑 python scripts/apply_review.py ' + name + ' --apply');
  });

  document.getElementById('btn-copy').addEventListener('click', function () {
    var text = buildJson();
    var wrap = document.getElementById('outwrap');
    wrap.style.display = 'block';
    document.getElementById('out').value = text;
    var ta = document.getElementById('out');
    ta.select();
    var done = false;
    try { done = document.execCommand('copy'); } catch (e) { done = false; }
    document.getElementById('howto').textContent = done
      ? '已复制到剪贴板，粘进一个 .json 文件后跑 python scripts/apply_review.py 该文件 --apply'
      : '复制未成功，请在上面文本框里手动全选复制。';
  });

  document.getElementById('btn-reset').addEventListener('click', function () {
    if (!window.confirm('清空本页所有选择？（只清本机记录，不影响已提交的结果）')) return;
    saved = {}; persist();
    cards.forEach(paint); tally();
    document.getElementById('outwrap').style.display = 'none';
  });

  tally();
})();
</script>
</body></html>"""


def render(rows: list[dict]) -> str:
    for r in rows:
        r["bucket"] = bucket(r)
    groups = {k: sorted([r for r in rows if r["bucket"] == k],
                        key=lambda r: -(r["margin"] if r["margin"] is not None else -999))
              for k in GROUPS}

    hard = [r for r in rows if r["score"] >= 14]
    edge = [r for r in rows if r["score"] < 14]

    sections = []
    for key in ("A", "B", "C"):
        title, why = GROUPS[key]
        items = groups[key]
        if not items:
            continue
        sections.append(
            f'\n    <section class="grp g{key}">\n'
            f'      <h2>{title} <span class="cnt">{len(items)} 件</span></h2>\n'
            f'      <p class="why">{why}</p>\n'
            f'      {"".join(_card(r) for r in items)}\n'
            f'    </section>')

    cats = len({r["cat"] for r in rows})
    tokens = {
        "@@SECTIONS@@": "".join(sections),
        "@@TOTAL@@": str(len(rows)),
        "@@NA@@": str(len(groups["A"])),
        "@@NB@@": str(len(groups["B"])),
        "@@NC@@": str(len(groups["C"])),
        "@@NHARD@@": str(len(hard)),
        "@@NEDGE@@": str(len(edge)),
        "@@NCAT@@": str(cats),
        "@@SHA@@": source_sha(),
    }
    out = PAGE
    for k, v in tokens.items():
        out = out.replace(k, v)
    return out


def main() -> int:
    if not os.path.isfile(SRC):
        print(f"REFUSE：找不到名单 {SRC}", file=sys.stderr)
        return 2
    rows = parse()
    if not rows:
        print("REFUSE：名单一条都没解析出来（表格结构可能已变）", file=sys.stderr)
        return 2
    keys = [row_key(r) for r in rows]
    if len(set(keys)) != len(keys):
        dup = sorted({k for k in keys if keys.count(k) > 1})
        print(f"REFUSE：「小类|序号」有重复 {dup}", file=sys.stderr)
        return 2
    names = [r["name"] for r in rows]
    if len(set(names)) != len(names):
        print(f"REFUSE：商品名有重复 {sorted({n for n in names if names.count(n) > 1})}",
              file=sys.stderr)
        return 2
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    page = render(rows)
    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write(page)
    counts: dict[str, int] = {}
    for r in rows:
        counts[bucket(r)] = counts.get(bucket(r), 0) + 1
    print(f"WROTE {OUT}")
    print(f"  {len(rows)} 件 | 建议索样 {counts.get('A', 0)} | 需判断 {counts.get('B', 0)} "
          f"| 线下 {counts.get('C', 0)}")
    no_img = [r["name"][:20] for r in rows if not r["img"]]
    print(f"  缺图 {len(no_img)} 件 | 名单指纹 {source_sha()[:16]}…")
    # 自检：占位符必须全部替换掉，漏一个就是页面里出现 @@XXX@@ 字样
    left = re.findall(r"@@[A-Z]+@@", page)
    if left:
        print(f"REFUSE：占位符没替换完 {sorted(set(left))}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
