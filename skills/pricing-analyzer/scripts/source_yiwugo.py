"""
义乌购货源适配器（多平台货源 #2）
=================================
通过义乌购官方站内 API（api.yiwugo.com/api/product/list.htm）获取义乌小商品城
真实批发货源。零门槛：无需企业认证/API key，只需访问公开分类页拿 csrf token。

义乌购定位：义乌小商品城官方线上平台，饰品/小商品批发价比 1688 更低，
特别适配本系统的"饰品/配饰"品类。

输出格式与 source_1688.py 完全兼容：
    [{"category": "戒指", "sourcing_cost": 8.5, "source_shop": "义乌购:xx店铺", "offer_url": "..."}]

用法：
    python source_yiwugo.py --category "戒指"                  # 单个品类，输出 stdout
    python source_yiwugo.py --categories "戒指,手链,项链" --output real_sourcing_yiwugo.json

品类 → 义乌购分类页映射（m=市场, f=楼层, s=分类，来自 yiwugo.com 分类导航）：
    戒指/手链/项链/耳饰 → 一区2F珠宝首饰 (m=1001, f=2, s=7)
    头饰/发饰          → 一区2F头饰     (m=1001, f=2, s=6)
    眼镜               → 三区1F眼镜     (m=1004, f=1, s=84)
    皮带               → 四区4F皮带     (m=1006, f=4, s=131)
    帽子               → 四区2F帽类     (m=1006, f=2, s=133)
    领带               → 四区3F领带     (m=1006, f=3, s=45)
    围巾/方巾          → 四区4F围巾     (m=1006, f=4, s=88)
    潮袜               → 四区1F袜类     (m=1006, f=1, s=130)

网络注意：义乌购走 www.yiwugo.com 直连，无需代理特殊处理（与 1688 不同）。
限流：连续请求会被风控（code=-1），适配器内置品类间间隔。
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime

# requests 延迟导入：--help / 参数校验等离线路径不得依赖网络库，
# 否则最小环境里连 argparse 帮助都跑不起来（T31 实测）。
BASE_URL = "https://www.yiwugo.com"
API_URL = f"{BASE_URL}/api/product/list.htm"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "Chrome/120.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 品类关键词 → (m, f, s) 分类页坐标
CATEGORY_MAP = {
    "戒指": ("1001", "2", "7"),
    "手链": ("1001", "2", "7"),
    "项链": ("1001", "2", "7"),
    "耳饰": ("1001", "2", "7"),
    "耳环": ("1001", "2", "7"),
    "头饰": ("1001", "2", "6"),
    "发饰": ("1001", "2", "6"),
    "眼镜": ("1004", "1", "84"),
    "镜框": ("1004", "1", "84"),
    "皮带": ("1006", "4", "131"),
    "帽子": ("1006", "2", "133"),
    "领带": ("1006", "3", "45"),
    "围巾": ("1006", "4", "88"),
    "方巾": ("1006", "4", "88"),
    "袜子": ("1006", "1", "130"),
    "潮袜": ("1006", "1", "130"),
    "胸针": ("1001", "2", "7"),
    "徽章": ("1001", "2", "7"),
    "钥匙扣": ("1001", "2", "7"),
}

DEFAULT_PAGE = "1001_2_7"  # 珠宝首饰（饰品主分类）
PAGE_SIZE = 10  # API 单页返回数（实测固定 10）


def get_csrf(session, m: str, f: str, s: str) -> str:
    """访问分类页，提取 __INITIAL_STATE__ 中的 csrf token"""
    url = f"{BASE_URL}/product_list/i_1_{m}_{f}_{s}.html"
    r = session.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    text = r.text
    marker = "window.__INITIAL_STATE__= "
    idx = text.find(marker)
    if idx < 0:
        raise RuntimeError("分类页未找到 __INITIAL_STATE__")
    idx += len(marker)
    # 括号配对提取完整 JSON
    depth = 0
    start = None
    raw = None
    for i, ch in enumerate(text[idx:idx + 200000], idx):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                raw = text[start:i + 1]
                break
    # 审查 N7（8/21）：括号未闭合时 raw 保持 None，抛明确错误而非 UnboundLocalError
    if raw is None:
        raise RuntimeError("分类页 __INITIAL_STATE__ 解析失败（括号未闭合）")
    return json.loads(raw).get("csrf", "")


def fetch_page(session, csrf: str, m: str, f: str, s: str,
               page: int = 1) -> list:
    """调用商品列表 API，返回商品 dict 列表"""
    params = {"m": m, "f": f, "s": s, "cpage": str(page), "csrf": csrf, "st": "0"}
    r = session.get(API_URL, params=params,
                    headers={**HEADERS, "Referer": f"{BASE_URL}/product_list/i_1_{m}_{f}_{s}.html",
                             "X-CSRF-TOKEN": csrf},
                    timeout=20)
    data = r.json()
    if data.get("code") != "1":
        raise RuntimeError(f"API 返回 code={data.get('code')}（可能被风控，稍后重试）")
    content = data.get("content") or {}
    return content.get("prslist", []) if isinstance(content, dict) else []


def _extract_price(product: dict) -> float:
    """sellPrice 是分，转元；缺失返回 None"""
    raw = product.get("sellPrice")
    if raw is None:
        return None
    try:
        return float(raw) / 100.0
    except (TypeError, ValueError):
        return None


def _match_keywords(title: str, keywords: list) -> bool:
    """标题命中任一品类关键词"""
    return any(kw in title for kw in keywords if kw)


def _core_keyword(category: str) -> str:
    """去掉「男士/女士/潮男/男款/女款」等修饰前缀，得到核心品类词"""
    for prefix in ("男士", "女士", "潮男", "男款", "女款", "男生", "女生", "男", "女"):
        if category.startswith(prefix) and len(category) > len(prefix):
            return category[len(prefix):]
    return category


def fetch_sourcing(category: str, limit: int = 3) -> list:
    """抓取义乌购指定品类的 Top 货源价"""
    try:
        import requests
    except ImportError as e:    # 网络库缺失要报清楚，而不是让调用方猜
        raise RuntimeError("本脚本联网抓取需要 requests 库（pip install requests）；"
                           "离线路径（--help）不受影响") from e
    core = _core_keyword(category)
    m, f, s = CATEGORY_MAP.get(core, DEFAULT_PAGE.split("_"))
    # 品类关键词：核心词 + 短变体（如"项链"→"项链/项"）
    # 审查 N7（8/21）：仅当核心词长度 ≥2 时才取单字变体，且排除单字"领"这类
    # 易误匹配（领结/领巾）的情况——用完整词优先，变体只作补充
    variants = [core]
    if len(core) >= 2:
        variants.append(core[:-1])
    keywords = list(dict.fromkeys(variants))  # 去重保序
    session = requests.Session()
    csrf = get_csrf(session, m, f, s)

    out = []
    seen = set()
    for page in range(1, 4):  # 最多翻 3 页
        try:
            products = fetch_page(session, csrf, m, f, s, page)
        except RuntimeError as e:
            print(f"  ⚠️ 第{page}页: {e}", file=sys.stderr)
            break
        if not products:
            break
        for p in products:
            title = p.get("title", "") or ""
            if not _match_keywords(title, keywords):
                continue
            cost = _extract_price(p)
            if cost is None or cost <= 0:
                continue
            pid = p.get("id")
            if pid in seen:
                continue
            seen.add(pid)
            out.append({
                "category": category,
                "sourcing_cost": cost,
                "source_shop": f"义乌购:{p.get('shopName', '') or '义乌商户'}",
                "offer_url": f"{BASE_URL}/product/{pid}.html",
            })
            if len(out) >= limit:
                return out
        time.sleep(2)  # 翻页间隔防风控
    return out


def main():
    ap = argparse.ArgumentParser(description="义乌购货源适配器")
    ap.add_argument("--category", default=None, help="单个品类词")
    ap.add_argument("--categories", default=None, help="多个品类词，逗号分隔")
    ap.add_argument("--output", default=None, help="输出文件路径（默认 stdout）")
    ap.add_argument("--limit", type=int, default=3, help="每品类取货源码数（默认 3）")
    ap.add_argument("--interval", type=float, default=6.0,
                    help="品类间请求间隔秒数（防风控，默认 6s）")
    args = ap.parse_args()

    cats = []
    if args.category:
        cats.append(args.category)
    if args.categories:
        cats += [c.strip() for c in args.categories.split(",") if c.strip()]
    if not cats:
        print(json.dumps({"status": "ERROR", "message": "请提供 --category 或 --categories"},
                         ensure_ascii=False))
        return 1

    all_sourcing = []
    errors = []
    for i, cat in enumerate(cats):
        if i > 0:
            time.sleep(args.interval)
        try:
            items = fetch_sourcing(cat, args.limit)
            all_sourcing.extend(items)
            print(f"✅ {cat}: {len(items)} 个货源", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{cat}: {e}")
            print(f"⚠️ {cat}: {e}", file=sys.stderr)

    payload = {
        "_fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "_source": "yiwugo.com 官方站内 API（无需 key）",
        "data": all_sourcing,
        "_errors": errors,
    }
    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(json.dumps({"status": "OK", "count": len(all_sourcing),
                          "path": args.output, "errors": errors}, ensure_ascii=False))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
