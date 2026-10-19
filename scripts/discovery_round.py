# -*- coding: utf-8 -*-
"""新小类发现：把真实抓取标题灌进发现流程（恢复方案 §8 任务 8）。

此前每批都报 `category_discovery: NOT_EXECUTED`，原因是缺
`data/input/category-discovery/raw_titles.json`。本脚本用**已抓到的真实标题**
（shopme_fetch 的 --out 文件）补齐这一环，随后可接 LLM 提取与店主过目。

链路：
    raw_*.json --(本脚本)--> raw_titles.json --(category_discover.py extract)-->
    pending_categories.json --(stage)--> 店主过目 -> commit 入池

用法：
    python scripts/discovery_round.py --raw data/input_v1_20261019/shopme_raw.json \
        --raw data/input_v1_20261019/shopme_raw2.json --extract
    python scripts/discovery_round.py --stage-only     # 只展示待确认清单

注意：`commit` 属于**店主决策**，本脚本不会自动入池。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
DISCOVERY_DIR = os.path.join(BASE, "data", "input", "category-discovery")
RAW_TITLES = os.path.join(DISCOVERY_DIR, "raw_titles.json")
PENDING = os.path.join(DISCOVERY_DIR, "pending_categories.json")


def build_titles(paths: list, limit: int = 800) -> dict:
    """从抓取结果提取标题样本（保留搜索方向词，便于追溯证据来源）。"""
    seen, data = set(), []
    for path in paths:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        for g in payload.get("data") or []:
            kw = g.get("keyword") or ""
            for p in g.get("products") or []:
                title = (p.get("original_name") or p.get("name") or "").strip()
                if not title or title in seen:
                    continue
                seen.add(title)
                data.append({"title": title, "keyword": kw, "platform": "淘宝",
                             "product_id": str(p.get("product_id") or "")})
                if len(data) >= limit:
                    return {"_source": "shopme_fetch(免鉴权降级通道)", "data": data}
    return {"_source": "shopme_fetch(免鉴权降级通道)", "data": data}


# 非配饰领域：LLM 会从「混合标题池」里抽出潮玩/数码/防护用品，这些不属于本店品类
_NON_ACCESSORY = re.compile(
    r"公仔|玩偶|吧唧|立牌|盲盒|手办|收纳|耳机|数据线|充电|雨伞|雨衣|"
    r"口罩(?!链)|面罩|贴纸|抱枕", re.I)


def _already_covered(word: str) -> bool:
    """候选词是否已能归入 52 小类（即不是「新」品类）。"""
    from v2.taxonomy import classify_subcategory
    sid, _ = classify_subcategory(word)
    return sid is not None


def verify_candidates(pending: dict, titles: list, min_supply: int,
                      cap: int = 20) -> dict:
    """用标题样本回填供给数并过滤（LLM 会一次给上百个词，必须过三道门）。

    三道门：① 配饰领域（剔除潮玩/数码/防护用品）；② 不是已有小类的同义词；
    ③ 本批标题样本内出现 ≥ min_supply 次。

    口径诚实说明：这里统计的是**本批标题样本内**的出现次数（OBSERVED_SAMPLE），
    不是平台真实在售数；阈值只用于筛掉「提了一次」的长尾词。
    """
    kept, dropped_low, dropped_domain, dropped_covered = [], 0, 0, 0
    for c in pending.get("new_candidates") or []:
        word = (c.get("word") or "").strip()
        if not word:
            continue
        if _NON_ACCESSORY.search(word):
            dropped_domain += 1
            continue
        if _already_covered(word):
            dropped_covered += 1
            continue
        n = sum(1 for t in titles if word.lower() in (t.get("title") or "").lower())
        if n < min_supply:
            dropped_low += 1
            continue
        examples = [t for t in titles
                    if word.lower() in (t.get("title") or "").lower()][:2]
        kept.append({**c, "supply_count": n, "supply_scope": "OBSERVED_SAMPLE",
                     "evidence": {"titles": [e.get("title") for e in examples],
                                  "keyword": (examples[0].get("keyword") if examples else ""),
                                  "product_ids": [e.get("product_id") for e in examples]}})
    kept.sort(key=lambda c: -int(c.get("supply_count") or 0))
    pending["new_candidates"] = kept[:cap]
    pending["_verify"] = {
        "min_supply": min_supply, "kept": len(kept[:cap]),
        "dropped_below_threshold": dropped_low,
        "dropped_non_accessory_domain": dropped_domain,
        "dropped_already_covered": dropped_covered,
        "capped_out": max(0, len(kept) - cap),
        "scope": "OBSERVED_SAMPLE：本批标题样本出现次数，非平台在售总数",
    }
    pending["note"] = ("已按配饰领域 + 已有小类 + 供给门槛三重过滤：保留 %d 个候选；"
                       "共剔除 低频 %d / 非配饰 %d / 已覆盖 %d。"
                       "请店主回复「纳入 A,B」或「拉黑 C」。"
                       % (len(kept[:cap]), dropped_low, dropped_domain, dropped_covered))
    return pending


def main() -> int:
    ap = argparse.ArgumentParser(description="新小类发现：标题样本 → LLM 提取 → 店主过目")
    ap.add_argument("--raw", action="append", default=[], help="shopme_fetch --out 文件，可重复")
    ap.add_argument("--limit", type=int, default=800, help="标题样本上限")
    ap.add_argument("--extract", action="store_true", help="写完后立即调用 LLM 提取")
    ap.add_argument("--verify", action="store_true",
                    help="按标题样本回填供给数并过滤（≥min_supply），再展示待确认清单")
    ap.add_argument("--min-supply", type=int, default=5,
                    help="候选品类在标题样本内的最小出现次数")
    ap.add_argument("--stage-only", action="store_true", help="只展示待确认清单，不重建标题")
    a = ap.parse_args()

    os.makedirs(DISCOVERY_DIR, exist_ok=True)

    if a.verify:
        if not os.path.exists(PENDING):
            print(json.dumps({"status": "NO_PENDING",
                              "message": "无 pending_categories.json，先跑 --extract"},
                             ensure_ascii=False))
            return 1
        with open(PENDING, "r", encoding="utf-8") as f:
            pending = json.load(f)
        with open(RAW_TITLES, "r", encoding="utf-8") as f:
            titles = (json.load(f).get("data") or [])
        pending = verify_candidates(pending, titles, a.min_supply)
        with open(PENDING, "w", encoding="utf-8") as f:
            json.dump(pending, f, ensure_ascii=False, indent=1)
        print(json.dumps({"status": "OK", "kept": len(pending["new_candidates"]),
                          "verify": pending["_verify"],
                          "pending_file": PENDING}, ensure_ascii=False))
        return subprocess.call([sys.executable,
                                os.path.join(BASE, "category_discover.py"), "stage"])

    if a.stage_only:
        if not os.path.exists(PENDING):
            print(json.dumps({"status": "NO_PENDING",
                              "message": "无 pending_categories.json，先跑 --extract"},
                             ensure_ascii=False))
            return 1
        return subprocess.call([sys.executable,
                                os.path.join(BASE, "category_discover.py"), "stage"])

    if not a.raw:
        print(json.dumps({"status": "ERROR", "message": "至少一个 --raw"},
                         ensure_ascii=False))
        return 1

    payload = build_titles(a.raw, a.limit)
    with open(RAW_TITLES, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(json.dumps({"status": "OK", "raw_titles": len(payload["data"]),
                      "path": RAW_TITLES}, ensure_ascii=False))

    if a.extract:
        rc = subprocess.call([sys.executable,
                              os.path.join(BASE, "category_discover.py"), "extract"])
        if rc != 0:
            print(json.dumps({"status": "EXTRACT_FAILED", "returncode": rc,
                              "hint": "检查 DEEPSEEK_API_KEY / 网络；"
                                      "raw_titles.json 已生成，可稍后重跑 --extract"},
                             ensure_ascii=False))
            return rc
        # 提取成功即展示待确认清单（不含入池动作）
        subprocess.call([sys.executable,
                         os.path.join(BASE, "category_discover.py"), "stage"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
