# -*- coding: utf-8 -*-
"""Shopme 降级通道 → V1（旧链路）输入适配器。

背景：`/mcp/goods/*` 自 2026-10-07 起要求官方 API key，但 `/api/search/hybrid`
免鉴权且返回同一商品库（`scripts/shopme_fetch.mjs --channel alt` 已封装）。
旧链路（V1.7.8）的 5 个 Skill 只吃 `data/input/{skill}/*.json` 的简单 JSON，
本脚本把 Shopme 搜索原始结果映射成那套格式，从而在不依赖 MCP 工具的情况下
让 V1 链路重新跑起来。

用法：
    node scripts/shopme_fetch.mjs search --channel alt --pages 2 --limit 30 \
        --keyword "男士项链,男士戒指,..." --out data/input_v1_20261019/shopme_raw.json

    python scripts/shopme_to_v1_input.py --raw data/input_v1_20261019/shopme_raw.json \
        --out-dir data/input

产出（V1 约定文件名）：
    cross-platform-trend-insight/real_search_跨平台趋势.json
    category-opportunity/real_stats_品类.json
    pricing-analyzer/real_prices_价格.json
    product-scorecard/real_products_候选商品.json

重要口径（与 docs/数据源局限 一致，不伪造）：
- `sales_volume` 数据源只给文本标签（"热销商品"）→ 退化为 1/0 二值代理；
- `avg_monthly_sales` / `sales_growth` / `video_count` 拿不到 → 如实写 0；
- 1688 货源不在此脚本内（需另跑 source_1688 或人工回填），故不产出 sourcing 文件。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

# 搜索词 → 细分类（与 config.SEED_KEYWORDS / 品类分类学对齐）
KEYWORD_CATEGORY = {
    "男士项链": "男士项链",
    "男士戒指": "男士戒指",
    "男士手链": "男士手链",
    "男士手表": "男士手表",
    "男士帽子": "男士帽子",
    "男士墨镜": "男士墨镜",
    "男士耳钉": "男士耳钉",
    "男士皮带": "男士皮带",
    "男士潮袜": "男士潮袜",
    "男士胸针": "男士胸针",
    "男士钥匙扣": "男士钥匙扣",
    "男士方巾": "男士方巾",
    "男士头巾": "男士头巾",
    "裤链": "裤链",
}

# 商品名 → 细分类的补充规则（搜索词命中失败时兜底）
# 顺序敏感：更具体的品类必须排在泛化品类之前（`wallet chain` 属于裤链而非项链）
NAME_RULES = [
    (r"裤链|腰链|wallet chain|pants chain|key chain for pants", "裤链"),
    (r"钥匙扣|挂件|keychain|keyring|key ring", "男士钥匙扣"),
    (r"胸针|徽章|brooch|lapel pin|badge", "男士胸针"),
    (r"方巾|头巾|bandana|scarf|handkerchief", "男士方巾"),
    (r"耳钉|耳环|earring|stud", "男士耳钉"),
    (r"袜|sock", "男士潮袜"),
    (r"皮带|腰带|belt", "男士皮带"),
    (r"手表|腕表|watch", "男士手表"),
    (r"手链|手串|手镯|bracelet|bangle", "男士手链"),
    (r"戒指|ring", "男士戒指"),
    (r"墨镜|眼镜|sunglass|glasses", "男士墨镜"),
    (r"帽子|帽|cap|hat|beanie", "男士帽子"),
    (r"项链|颈链|necklace|choker|neck chain|pendant", "男士项链"),
]

# 店主明确排除：女款/情侣/学生感/童饰（2026-08-15、08-19、08-20 审核反馈）
EXCLUDE_PAT = re.compile(
    r"(女士|女款|女式|女性|girl|women's|womens|lady|ladies|"
    r"情侣|couple|学生|school|甜美|可爱|cute|kawaii|lolita|公主|千金|蕾丝|少女|妈妈|"
    r"儿童|kids|children|baby|童装)", re.I)
# unisex/中性/男女 不算女款（店主客群包含中性款）
UNISEX_PAT = re.compile(r"(unisex|中性|男女|male and female|for men and women)", re.I)
# 非配饰品类（降级通道相关性弱会夹带；「口罩链」属挂饰，不算）
NON_ACCESSORY_PAT = re.compile(r"口罩(?!链)|消毒|洗手|纸巾|数据线|充电", re.I)


def _is_female_only(text: str) -> bool:
    """含「女」但不含「男/中性」→ 女性专属款，剔除。

    降级通道会混入大量女款（如「袜子女中筒」「女式耳环」），
    单靠「女士/女款」等词漏得多，故按「女」字 + 无「男」判定。
    同时含「男」「男女」「中性」的视为可做（店主客群含中性款）。
    """
    if not text or "女" not in text:
        return False
    return not re.search(r"男|中性", text)


def norm(text: str) -> str:
    return (text or "").strip()


def pick_category(item: dict) -> str:
    """优先用命中的搜索词，其次按商品名规则兜底。"""
    kw = norm(item.get("keyword"))
    if kw in KEYWORD_CATEGORY:
        # 搜索词命中但商品名明显属于别类时，以名称为准（降级通道相关性弱，会夹带）
        name = f"{item.get('name') or ''} {item.get('original_name') or ''}"
        for pat, cat in NAME_RULES:
            if re.search(pat, name, re.I):
                return cat
        return KEYWORD_CATEGORY[kw]
    name = f"{item.get('name') or ''} {item.get('original_name') or ''}"
    for pat, cat in NAME_RULES:
        if re.search(pat, name, re.I):
            return cat
    return kw or "未分类"


def is_excluded(item: dict) -> bool:
    text = f"{item.get('name') or ''} {item.get('original_name') or ''}"
    if NON_ACCESSORY_PAT.search(text):
        return True
    if UNISEX_PAT.search(text):
        return False
    if EXCLUDE_PAT.search(text):
        return True
    return _is_female_only(text)


def price_of(item: dict) -> float | None:
    for key in ("price_cny", "price"):
        raw = item.get(key)
        if raw in (None, ""):
            continue
        try:
            return round(float(str(raw).replace("¥", "").replace(",", "").strip()), 2)
        except (TypeError, ValueError):
            continue
    return None


def sales_binary(item: dict) -> int:
    """数据源只给文本标签/0 → 1/0 二值代理（不伪造数值）。"""
    txt = str(item.get("sales_volume") or "")
    if txt in ("", "0", "0.0", "None"):
        return 0
    return 1


def product_url(item: dict) -> str:
    pid = str(item.get("product_id") or "").strip()
    if pid:
        return f"https://item.taobao.com/item.htm?id={pid}"
    return norm(item.get("url"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True, action="append",
                    help="shopme_fetch.mjs 的 --out 文件；可重复指定多份（自动合并去重）")
    ap.add_argument("--out-dir", default="data/input", help="V1 输入根目录")
    ap.add_argument("--min-price", type=float, default=0.0)
    ap.add_argument("--max-price", type=float, default=0.0)
    ap.add_argument("--job", default="real",
                    help="任务前缀（决定 product-scorecard 文件名，须匹配 *_products.json）")
    args = ap.parse_args()

    groups = []
    for path in args.raw:
        payload = json.load(open(path, encoding="utf-8"))
        groups.extend(payload.get("data") or [])
    flat: list[dict] = []
    for g in groups:
        for p in g.get("products") or []:
            p = dict(p)
            p.setdefault("keyword", g.get("keyword"))
            flat.append(p)

    seen, rows = set(), []
    dropped_excluded = dropped_price = dropped_dup = 0
    for p in flat:
        pid = str(p.get("product_id") or "")
        if not pid or pid in seen:
            dropped_dup += 1
            continue
        seen.add(pid)
        if is_excluded(p):
            dropped_excluded += 1
            continue
        price = price_of(p)
        if price is None or price <= 0:
            dropped_price += 1
            continue
        if args.min_price and price < args.min_price:
            dropped_price += 1
            continue
        if args.max_price and price > args.max_price:
            dropped_price += 1
            continue
        rows.append({
            "product_id": pid,
            "name": norm(p.get("original_name")) or norm(p.get("name")),
            "name_en": norm(p.get("name")),
            "category": pick_category(p),
            "price": price,
            "sales_volume": sales_binary(p),
            "image": norm(p.get("image")),
            "url": product_url(p),
            "shop": norm(p.get("shop_name")),
        })

    # --- 1) 趋势/内容：每条商品一条（title/snippet/url/platform） ---
    trend = [{
        "title": r["name"],
        "snippet": f"{r['category']} 男士配饰 淘宝",
        "url": r["url"],
        "platform": "淘宝",
    } for r in rows]

    # --- 2) 品类统计：供给数=真实抓取条数；销量/增长拿不到写 0 ---
    by_cat: dict[str, list] = {}
    for r in rows:
        by_cat.setdefault(r["category"], []).append(r)
    stats = [{
        "category": cat,
        "supply_count": len(items),
        "avg_monthly_sales": 0,
        "sales_growth": 0.0,
    } for cat, items in sorted(by_cat.items())]

    # --- 3) 价格：每个商品一条（pricing_calc 自行分桶） ---
    prices = [{"category": r["category"], "price": r["price"],
               "sales_volume": r["sales_volume"]} for r in rows]

    # --- 4) 评分卡候选：全部商品（含口碑字段留空 → 走保守口径） ---
    products = [{
        "product_name": r["name"],
        "category": r["category"],
        "price": r["price"],
        "sales_volume": r["sales_volume"],
        "source_platform": "淘宝",
        "image_url": r["image"],
        "product_url": r["url"],
        "competition_count": len(by_cat[r["category"]]),
        "video_count": 0,
        "product_id": r["product_id"],
        "shop_name": r["shop"],
    } for r in rows]

    out = {
        "cross-platform-trend-insight/real_search_跨平台趋势.json": trend,
        "category-opportunity/real_stats_品类.json": stats,
        "pricing-analyzer/real_prices_价格.json": prices,
        # 注意：workflow 用 pattern="*_products.json" 找候选商品，文件名必须以 _products.json 结尾
        f"product-scorecard/{args.job}_products.json": products,
    }
    for rel, data in out.items():
        path = os.path.join(args.out_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"写出 {path} ({len(data)} 条)")

    print(json.dumps({
        "raw_items": len(flat), "kept": len(rows),
        "categories": {k: len(v) for k, v in sorted(by_cat.items())},
        "dropped_duplicate": dropped_dup,
        "dropped_excluded_female_couple_student": dropped_excluded,
        "dropped_price_invalid": dropped_price,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
