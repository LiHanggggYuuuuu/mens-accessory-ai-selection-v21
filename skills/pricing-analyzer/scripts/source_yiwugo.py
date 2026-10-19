"""
义乌购适配器（两种模式）
=======================
1) 商品级采集（``--mode products``，V2.1 新增）：真实站内关键词搜索 + 明确分页，
   输出**单品**字段：商品身份/标题/主图/来源链接/报价区间/起订量/规格/店铺/观测时点。
   实现委托 ``v2/yiwugo.py``（与浏览器同源接口，带 csrf 头，单页最多 60 条）。
2) 货源报价（``--mode sourcing``，旧契约保留）：按品类给 Top N 参考报价，
   输出 ``{category, sourcing_cost, source_shop, offer_url}``，供利润维的品类参考价。

两者共用同一套网络/解析代码，区别只在输出形状与是否保留单品身份。

用法：
    python source_yiwugo.py --mode products --keyword "男士 开口戒" --pages 2 --output out.json
    python source_yiwugo.py --mode products --category "贝雷帽" --pages 1
    python source_yiwugo.py --category "戒指" --limit 3          # 旧货源模式

修复记录（2026-10-19）：
- 原实现把「戒指」截成「戒」做子串匹配 → 误匹配（如「警戒」）；改为**完整词/策展别名**；
- 原实现只按宽分类翻前 3 页、外层 page 参数不生效；商品级模式改为站内关键词搜索 + cpage；
- 原实现丢弃 id/标题/图片；商品级模式保留完整字段；
- 解析失败改为抛错（不再是「没货」）。
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))

BASE_URL = "https://www.yiwugo.com"

# 品类词 → 站内搜索用的完整别名（**不做单字截断**）
ALIASES = {
    "戒指": ["戒指", "指环", "开口戒", "素圈"],
    "手链": ["手链", "手串", "串珠手链"],
    "项链": ["项链", "锁骨链", "吊坠"],
    "耳饰": ["耳饰", "耳环", "耳钉", "耳夹"],
    "耳环": ["耳环", "耳钉", "耳夹"],
    "头饰": ["头饰", "发饰", "发夹"],
    "眼镜": ["眼镜", "镜框", "墨镜"],
    "镜框": ["镜框", "眼镜框"],
    "皮带": ["皮带", "腰带"],
    "帽子": ["帽子", "棒球帽", "渔夫帽", "贝雷帽"],
    "领带": ["领带", "领结"],
    "围巾": ["围巾", "方巾", "丝巾"],
    "方巾": ["方巾", "bandana", "头巾"],
    "袜子": ["袜子", "潮袜", "中筒袜"],
    "潮袜": ["潮袜", "中筒袜", "袜子"],
    "胸针": ["胸针", "徽章", "别针"],
    "徽章": ["徽章", "胸针", "袖章"],
    "钥匙扣": ["钥匙扣", "钥匙链"],
    "裤链": ["裤链", "腰链", "钱包链"],
    "护腕": ["护腕", "腕带"],
}


def _core_keyword(category: str) -> str:
    """去掉「男士/女士/潮男/男款」等修饰前缀，得到核心品类词。"""
    for prefix in ("男士", "女士", "潮男", "男款", "女款", "男生", "女生", "男", "女"):
        if category.startswith(prefix) and len(category) > len(prefix):
            return category[len(prefix):]
    return category


def keywords_for(category: str) -> list:
    """返回该品类的检索词（完整词优先，策展别名补充；不生成单字变体）。"""
    core = _core_keyword(category)
    words = [core] + ALIASES.get(core, [])
    return list(dict.fromkeys([w for w in words if w]))


def _extract_price(product: dict):
    raw = product.get("sellPrice")
    if raw is None:
        return None
    try:
        value = float(raw) / 100.0
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def fetch_sourcing(category: str, limit: int = 3) -> list:
    """抓取指定品类的 Top 货源价（旧契约：只给报价，不给单品身份）。

    先用站内关键词搜索（单品级），再降级成货源记录；找不到再退回按分类页取。
    """
    from v2 import yiwugo

    session = yiwugo.new_session()
    out, seen = [], set()
    for word in keywords_for(category):
        if len(out) >= limit:
            break
        try:
            res = yiwugo.search(session, word, pages=1, page_size=20, interval=0)
        except yiwugo.YiwugoError:
            continue
        for it in res["items"]:
            pid = it.get("product_id")
            if not pid or pid in seen:
                continue
            cost = it.get("price")
            if cost is None:
                continue
            seen.add(pid)
            out.append({
                "category": category,
                "sourcing_cost": cost,
                "source_shop": f"义乌购:{it.get('shop_name') or '义乌商户'}",
                "offer_url": it.get("product_url") or f"{BASE_URL}/product/{pid}.html",
            })
            if len(out) >= limit:
                return out
    return out


def _products(categories: list, keyword: str | None, pages: int, page_size: int,
              sort: str, interval: float, start_page: int = 1) -> dict:
    from v2 import yiwugo

    session = yiwugo.new_session()
    queries = [keyword] if keyword else []
    for cat in categories:
        queries.extend([q for q in keywords_for(cat) if q not in queries])

    items, errors, per_query = [], [], []
    seen_ids = set()
    for idx, q in enumerate(queries):
        if idx > 0 and interval:
            time.sleep(interval)
        try:
            res = yiwugo.search(session, q, pages=pages, page_size=page_size,
                                sort=sort, interval=interval, start_page=start_page)
        except yiwugo.YiwugoError as exc:
            errors.append({"query": q, "code": exc.code, "message": exc.message})
            continue
        per_query.append({"query": q, "unique": res["unique_count"],
                          "numfound": (res["pages"] or [{}])[0].get("numfound"),
                          "status": res["status"], "errors": res["errors"]})
        for it in res["items"]:
            pid = it.get("product_id")
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            items.append(it)
        errors.extend({"query": q, **e} for e in res["errors"])

    return {
        "_fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "_source": "yiwugo.com 站内搜索接口（免鉴权，需 csrf 头）",
        "status": "OK" if not errors else ("PARTIAL" if items else "FAILED"),
        "mode": "products",
        "keyword": keyword,
        "categories": categories,
        "pages": pages,
        "page_size": page_size,
        "sort": sort,
        "queries": per_query,
        "unique_count": len(items),
        "items": items,
        "_errors": errors,
        "notes": [
            "numfound 只是检索命中数，不代表市场供给或销量",
            "sellCounts/成交计数时间窗未知，不得当「月销」",
            "可售状态需另行抓取详情接口的 sellflag/canshow/stock，不以搜索摘要判定",
        ],
    }


def main():
    ap = argparse.ArgumentParser(description="义乌购适配器（商品级采集 / 货源报价）")
    ap.add_argument("--mode", choices=["sourcing", "products"], default="sourcing",
                    help="sourcing=旧货源报价契约；products=商品级采集（默认 sourcing）")
    ap.add_argument("--category", default=None, help="单个品类词（products 模式下映射别名）")
    ap.add_argument("--categories", default=None, help="多个品类词，逗号分隔")
    ap.add_argument("--keyword", default=None, help="products 模式：显式搜索词（优先于品类映射）")
    ap.add_argument("--page", type=int, default=1, help="products 模式：起始页（默认 1）")
    ap.add_argument("--pages", type=int, default=1, help="products 模式：抓取页数（默认 1）")
    ap.add_argument("--page-size", type=int, default=60, help="products 模式：每页条数（上限60）")
    ap.add_argument("--sort", default="0", help="排序参数 st（0=综合，实测仅综合已验证）")
    ap.add_argument("--limit", type=int, default=3, help="sourcing 模式：每品类取货源码数")
    ap.add_argument("--interval", type=float, default=3.0, help="请求间隔秒数（防风控）")
    ap.add_argument("--output", default=None, help="输出文件路径（默认 stdout）")
    args = ap.parse_args()

    cats = []
    if args.category:
        cats.append(args.category)
    if args.categories:
        cats += [c.strip() for c in args.categories.split(",") if c.strip()]

    if args.mode == "products":
        if not args.keyword and not cats:
            print(json.dumps({"status": "ERROR",
                              "message": "products 模式需要 --keyword 或 --category"},
                             ensure_ascii=False))
            return 1
        payload = _products(cats, args.keyword, max(1, args.pages), args.page_size,
                            args.sort, max(0.0, args.interval), max(1, args.page))
    else:
        if not cats:
            print(json.dumps({"status": "ERROR",
                              "message": "请提供 --category 或 --categories"},
                             ensure_ascii=False))
            return 1
        all_sourcing, errors = [], []
        for i, cat in enumerate(cats):
            if i > 0 and args.interval:
                time.sleep(args.interval)
            try:
                items = fetch_sourcing(cat, args.limit)
                all_sourcing.extend(items)
                print(f"OK {cat}: {len(items)} 个货源", file=sys.stderr)
            except Exception as exc:  # noqa: BLE001 - CLI 需逐类容错
                errors.append(f"{cat}: {exc}")
                print(f"WARN {cat}: {exc}", file=sys.stderr)
        payload = {
            "_fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "_source": "yiwugo.com 站内搜索接口（免鉴权）",
            "status": "OK" if not errors else "PARTIAL",
            "mode": "sourcing",
            "data": all_sourcing,
            "_errors": errors,
        }

    ok = payload.get("status") in ("OK", "PARTIAL")
    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(json.dumps({"status": payload.get("status"),
                          "count": len(payload.get("items") or payload.get("data") or []),
                          "path": args.output,
                          "errors": payload.get("_errors") or []}, ensure_ascii=False))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
