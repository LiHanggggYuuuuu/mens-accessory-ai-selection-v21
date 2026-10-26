# -*- coding: utf-8 -*-
"""审核结果提交端：把 `审核清单` 页面导出的 JSON 落到项目里。

用法
----
    python scripts/apply_review.py 审核结果_20261026.json            # 预演，只打印不写
    python scripts/apply_review.py 审核结果_20261026.json --apply    # 真写
    python scripts/apply_review.py 审核结果_20261026.json --allow-stale --apply

为什么要有这一层
----------------
页面只在浏览器里记选择（localStorage），**不是提交**。没有这个脚本，
「审完」就停在一台机器的浏览器里，下游（索样、批量采集）看不见。
本脚本是唯一入口，负责三件事：

1. **核对身份**：导出文件里带名单指纹（sha256）。名单改过指纹就变，
   这时拒绝写入 —— 否则等于拿三天前的判断覆盖今天的名单。
2. **核对条目**：每条必须能在当前名单里按**序号+商品名**对上，
   任一条对不上就整体拒绝（不做「跳过无效项继续写」，那会静默丢单）。
3. **留两份档**：
   - ``data/review_decisions/ledger.jsonl`` —— **正本**，追加写，每次审核一条事件，
     带时间戳与名单指纹，不受名单重新生成影响。
   - ``data/reports/选品名单_全量.md`` 第 12 列 —— **镜像**，让人一眼看到审核状态。
     注意：这个 md 是选品脚本生成的，重新跑批会被覆盖；正本永远在 ledger。

判决值只有三个：sample（索样）/ skip（放弃）/ hold（待定）。
不提供「通过/合格」—— 合格与否是视觉分和贡献率的事，审核只决定「这轮要不要索样」。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MD = os.path.join(BASE, "data", "reports", "选品名单_全量.md")
LEDGER_DIR = os.path.join(BASE, "data", "review_decisions")
LEDGER = os.path.join(LEDGER_DIR, "ledger.jsonl")

SCHEMA = "dcc.review_decisions/1"
VERDICTS = {"sample": "索样", "skip": "放弃", "hold": "待定"}


def sha256_of(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def row_key(cat: str, idx: int) -> str:
    """与 make_review_list 同一个键：序号在每个小类里各自从 1 开始，不能只用序号。"""
    return f"{cat}|{idx}"


def load_rows(path: str = MD) -> list[dict]:
    """按序号解析名单（与 make_review_list.parse 同源，但不依赖它）。"""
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
            if len(c) < 14:
                raise SystemExit(
                    f"REFUSE：名单第 {m.group(1)} 号行只有 {len(c)} 段（应为 14），表结构变了，不敢认列")
            rows.append({"idx": int(m.group(1)), "cat": cur, "name": c[2],
                         "status": c[11], "review": c[12], "raw": line})
    return rows


def validate(payload: dict, rows: list[dict], md_sha: str) -> tuple[list[str], list[str]]:
    """返回 (错误, 警告)。有任何错误调用方必须整体拒写。"""
    errors: list[str] = []
    warns: list[str] = []

    if payload.get("schema") != SCHEMA:
        errors.append(f"schema 不是 {SCHEMA}，是 {payload.get('schema')!r}")
    if payload.get("source_sha256") != md_sha:
        errors.append(
            "名单指纹不符：导出时 %s…，当前 %s…\n"
            "    说明名单在导出之后变过（重新跑批或手工改过）。"
            "继续写等于用旧判断覆盖新名单；确认要写请加 --allow-stale"
            % (str(payload.get("source_sha256"))[:16], md_sha[:16]))

    decisions = payload.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        errors.append("decisions 为空或不是数组 —— 页面上一件都没选就导出了？")
        return errors, warns

    by_key = {row_key(r["cat"], r["idx"]): r for r in rows}
    seen: set[str] = set()
    for i, d in enumerate(decisions):
        tag = f"第 {i + 1} 条"
        if not isinstance(d, dict):
            errors.append(f"{tag} 不是对象")
            continue
        idx, cat, name, v = d.get("idx"), d.get("cat"), d.get("name"), d.get("verdict")
        if not isinstance(idx, int):
            errors.append(f"{tag} 序号不是整数：{idx!r}")
            continue
        if not isinstance(cat, str) or not cat.strip():
            errors.append(f"{tag}（#{idx}）缺小类名 —— 序号在小类内才唯一，不能只按序号认")
            continue
        k = row_key(cat.strip(), idx)
        if k in seen:
            errors.append(f"{tag}（{k}）重复出现")
        seen.add(k)
        if v not in VERDICTS:
            errors.append(f"{tag}（{k}）判决 {v!r} 不在 {sorted(VERDICTS)} 里")
        row = by_key.get(k)
        if row is None:
            errors.append(f"{tag}（{k}）在当前名单里找不到这一行")
            continue
        if (name or "").strip() != row["name"].strip():
            errors.append(
                f"{tag}（{k}）商品名对不上：\n"
                f"    导出里：{name!r}\n"
                f"    当前名单：{row['name']!r}")
    return errors, warns


def plan(payload: dict, rows: list[dict]) -> list[dict]:
    by_key = {row_key(r["cat"], r["idx"]): r for r in rows}
    items = []
    for d in payload["decisions"]:
        row = by_key[row_key(d["cat"].strip(), d["idx"])]
        old = row["review"]
        new = VERDICTS[d["verdict"]]
        items.append({"key": row_key(row["cat"], row["idx"]),
                      "idx": row["idx"], "cat": row["cat"], "name": row["name"],
                      "verdict": d["verdict"], "old": old, "new": new,
                      "changed": old != new})
    return sorted(items, key=lambda x: (x["cat"], x["idx"]))


def apply_md(items: list[dict], path: str = MD) -> int:
    """只改第 12 列（店主审核）。返回改写行数。"""
    want = {it["key"]: it["new"] for it in items}
    with open(path, encoding="utf-8") as fh:
        lines = fh.readlines()
    hit = 0
    cur = ""
    for i, line in enumerate(lines):
        if line.startswith("## "):
            cur = line[3:].strip()
            continue
        m = re.match(r"^\|\s*(\d+)\s*\|", line)
        if not m:
            continue
        k = row_key(cur, int(m.group(1)))
        if k not in want:
            continue
        body = line.rstrip("\n")
        c = body.split("|")
        # c[11]=状态（待发起）  c[12]=店主审核（⬜）。写错一格就会把「待发起」覆盖掉。
        if len(c) < 14:
            raise SystemExit(f"REFUSE：名单 {k} 那行只有 {len(c)} 段（应为 14），结构已变，不敢改")
        if c[11].strip() in VERDICTS.values():
            raise SystemExit(
                f"REFUSE：名单 {k} 的「状态」列已被写成 {c[11].strip()!r}，"
                f"说明之前有写入错列。先人工核对这一列，我不覆盖。")
        c[12] = f" {want[k]} "
        lines[i] = "|".join(c) + ("\n" if line.endswith("\n") else "")
        hit += 1
    if hit != len(want):
        raise SystemExit(f"REFUSE：应改 {len(want)} 行，实际只对上 {hit} 行，名单可能与预期不一致")
    tmp = path + ".tmp_write"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.writelines(lines)
    os.replace(tmp, path)
    return hit


def append_ledger(payload: dict, items: list[dict], md_sha: str, src_name: str) -> int:
    os.makedirs(LEDGER_DIR, exist_ok=True)
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    n = 0
    with open(LEDGER, "a", encoding="utf-8") as fh:
        for it in items:
            fh.write(json.dumps({
                "ts": ts,
                "reviewed_at": payload.get("reviewed_at"),
                "source_sha256": md_sha,
                "export_file": src_name,
                "key": it["key"],
                "idx": it["idx"],
                "cat": it["cat"],
                "name": it["name"],
                "verdict": it["verdict"],
                "prev_md_value": it["old"],
            }, ensure_ascii=False) + "\n")
            n += 1
    return n


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把审核清单导出的 JSON 落到项目里")
    ap.add_argument("file", help="页面导出的 JSON 文件")
    ap.add_argument("--apply", action="store_true", help="真写（默认只预演）")
    ap.add_argument("--allow-stale", action="store_true",
                    help="名单指纹变了也照写（慎用，会覆盖新名单上的判断）")
    args = ap.parse_args(argv)

    if not os.path.isfile(args.file):
        print(f"REFUSE：找不到 {args.file}", file=sys.stderr)
        return 2
    if not os.path.isfile(MD):
        print(f"REFUSE：找不到名单 {MD}", file=sys.stderr)
        return 2

    try:
        with open(args.file, encoding="utf-8") as fh:
            payload = json.load(fh)
    except json.JSONDecodeError as exc:
        print(f"REFUSE：不是合法 JSON —— {exc}", file=sys.stderr)
        return 2

    md_sha = sha256_of(MD)
    if args.allow_stale:
        # 明确降级：把指纹对齐到当前，让校验只做条目核对
        payload = dict(payload)
        payload["source_sha256"] = md_sha

    rows = load_rows()
    errors, warns = validate(payload, rows, md_sha)
    for w in warns:
        print(f"WARN {w}")
    if errors:
        print(f"REFUSE：{len(errors)} 条问题，一条都不写：", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 2

    items = plan(payload, rows)
    counts: dict[str, int] = {}
    for it in items:
        counts[it["verdict"]] = counts.get(it["verdict"], 0) + 1
    undecided = len(rows) - len(items)

    print(f"文件 {os.path.basename(args.file)} | 名单指纹 {md_sha[:16]}… 一致")
    print(f"  名单 {len(rows)} 件 | 本次提交 {len(items)} 件"
          f"（索样 {counts.get('sample', 0)} / 放弃 {counts.get('skip', 0)}"
          f" / 待定 {counts.get('hold', 0)}）| 未选 {undecided} 件")
    changed = [it for it in items if it["changed"]]
    print(f"  md 第 12 列需要改 {len(changed)} 行"
          + ("" if undecided == 0 else f"；{undecided} 件保持原样（不替没看过的件表态）"))
    for it in changed[:20]:
        # 序号在小类内才唯一，所以必须带小类打印，否则三行全是 #2
        print(f"    {it['cat']} #{it['idx']:<2} {it['name'][:24]:<26} {it['old']} → {it['new']}")
    if len(changed) > 20:
        print(f"    …… 另 {len(changed) - 20} 行")

    if not args.apply:
        print("\n预演结束，未写任何文件。确认无误后加 --apply 写入。")
        return 0

    n_md = apply_md(items)
    n_led = append_ledger(payload, items, md_sha, os.path.basename(args.file))
    print(f"\n已写：ledger {n_led} 条（{os.path.relpath(LEDGER, BASE)}）"
          f" | 名单第 12 列 {n_md} 行")
    print("提醒：ledger 是正本；名单 md 是生成的，重新跑批会被覆盖。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
