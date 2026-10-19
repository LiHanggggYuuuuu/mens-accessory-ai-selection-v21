# -*- coding: utf-8 -*-
"""预热视觉图片缓存：把试点结果里的 image_url 限速下载到本地。

为什么单独一步（2026-10-19 实测）：义乌购图片 CDN 对突发下载量限流（返回 403，
几分钟自愈）。若边评估边下载，一旦某一类撞上限流，该类整段会被记成「视觉缺失」，
看起来像「模型判定不达标」，实际图根本没送到模型。

把下载前置并限速，评估阶段就只读本地文件，结果可解释、可复现。

用法：
  python scripts/prewarm_images.py --result data/pilot_no_shopme/reports/full10/pilot_result.json
  python scripts/prewarm_images.py --result ... --interval 0.3 --rounds 3
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, os.path.join(BASE_DIR, "skills", "product-scorecard", "scripts"))

import visual_assess  # noqa: E402


def collect_urls(result: dict) -> list:
    seen, urls = set(), []
    for cat in result.get("categories") or []:
        for row in cat.get("products") or []:
            url = row.get("image_url")
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def main() -> int:
    ap = argparse.ArgumentParser(description="预热视觉图片缓存")
    ap.add_argument("--result", required=True, help="pilot_result.json 路径")
    ap.add_argument("--interval", type=float, default=0.3, help="每次下载间隔秒数")
    ap.add_argument("--rounds", type=int, default=3, help="失败件最多补几轮")
    args = ap.parse_args()

    result = json.load(open(args.result, encoding="utf-8"))
    urls = collect_urls(result)
    cache = visual_assess.image_cache_dir()
    print(f"待下载 {len(urls)} 张 → 缓存目录 {cache}")

    failed = list(urls)
    for rnd in range(1, args.rounds + 1):
        if not failed:
            break
        still, ok = [], 0
        for i, url in enumerate(failed, 1):
            try:
                visual_assess.localize_image(url, cache_dir=cache)
                ok += 1
            except visual_assess.ImageFetchError as exc:
                still.append(url)
                print(f"  [FAIL] {exc.reason} {url[:70]}", flush=True)
            if args.interval:
                time.sleep(args.interval)
            if i % 10 == 0:
                print(f"  第 {rnd} 轮 {i}/{len(failed)}，成功 {ok}，失败 {len(still)}",
                      flush=True)
        print(f"第 {rnd} 轮完成：成功 {ok}，仍失败 {len(still)}", flush=True)
        failed = still

    total_ok = len(urls) - len(failed)
    print(f"\n结果：{total_ok}/{len(urls)} 张已缓存；未缓存 {len(failed)} 张")
    for url in failed:
        print(f"  - {url}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
