# -*- coding: utf-8 -*-
"""义乌购商品级采集（免鉴权）。

定位与边界
----------
- 走**公开站内搜索/详情接口**（与浏览器页面同一套接口），不需要 API key；
- 只采集公开商品字段：商品身份、标题、主图、店铺、报价区间、起订量、规格、库存；
- **不**把搜索命中数（numfound）当作市场供给或销量；
- **不**把 HTTP 200 当可售证据：可售结论只来自平台字段（sellFlag/goodsflag/stock 等），
  且缺失时返回 UNKNOWN，不猜「在售」也不猜「下架」；
- 解析失败 → 抛 YiwugoError（PARSE），绝不静默返回空列表冒充「平台没有货」。

接口事实（2026-10-19 实测，Chromium 页面同源请求）
------------------------------------------------
- 搜索页：``/search?q=<关键词>``（前端渲染），结果由 ``/api/search/s.htm`` 返回；
- 搜索请求必须带 ``x-csrf-token``（值 = cookie ``csrfToken``）与 ``source=pc&appid=6``，
  否则返回 ``{"code":-1,"msg":"非法请求"}``；
- 单页最多 60 条（``pageSize=60``），``cpage`` 为页码；
- 详情：``/api/product/detail.htm?productId=<id>``，返回 SKU（价格/库存）与规格属性。

字段口径
--------
- ``sellPrice``/``maxPrice``/SKU ``price`` 单位均为**分**，统一转元；
- ``priceType=3`` 表示价格区间（实测 sellPrice 为区间下限、maxPrice 为上限）；
- ``startNumber``（搜索接口里叫 ``startNum``）是起订量，不是库存；
- ``sellCounts`` 是平台侧成交计数，**时间窗未知**，不得当「月销」使用。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote, urljoin

BASE_URL = "https://www.yiwugo.com"
SEARCH_PAGE = BASE_URL + "/search?q="
SEARCH_API = BASE_URL + "/api/search/s.htm"
DETAIL_API = BASE_URL + "/api/product/detail.htm"

DEFAULT_PAGE_SIZE = 60          # 实测上限 60
MAX_PAGE_SIZE = 60
# 报价合理性上限（元）：实测存在 sellPrice=99999999 分（999999.99 元）的占位价，
# 这类值不是真实报价，必须置空并显式标注，不能当成「很贵的货源」参与利润计算。
MAX_SANE_PRICE = 100000.0
# 库存合理性上限（件）：实测出现 9996275、214982509 这类不可能的数量，
# 只能当「有货」信号，不能当真实库存写进采购判断。
MAX_SANE_STOCK = 1000000

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
}

# 错误分类（与 v2.errors 的语义对齐，但不引入依赖，便于脚本单独调用）
ERR_NETWORK = "NETWORK_ERROR"
ERR_BLOCKED = "ACCESS_BLOCKED"
ERR_PARSE = "INVALID_RESPONSE"
ERR_EMPTY_RESPONSE = "EMPTY"

# 可售状态
AVAIL_AVAILABLE = "AVAILABLE"
AVAIL_UNAVAILABLE = "UNAVAILABLE"
AVAIL_UNKNOWN = "UNKNOWN"

# 可售证据分级（2026-10-19 实测：28% 商品详情**没有 SKU 节点**，库存根本拿不到）
# 目的：把「有 SKU 但库存 0」（真无货）与「没有 SKU 节点」（库存不可得）分开，
#      不能让「拿不到」被读成「没货」，也不能让「上架在售」被读成「有货」。
TIER_IN_STOCK = "IN_STOCK"
TIER_OUT_OF_STOCK = "OUT_OF_STOCK"
TIER_ON_SALE_NO_STOCK_FIELD = "ON_SALE_NO_STOCK_FIELD"
TIER_BLOCKED = "BLOCKED"
TIER_UNKNOWN = "UNKNOWN"


def availability_tier(*, state: str, sku_count: int, sku_stock: int) -> str:
    """按「状态 + SKU 节点是否可得」判定证据等级（只描述证据强度，不改状态语义）。"""
    if state == AVAIL_AVAILABLE:
        return TIER_IN_STOCK
    if state == AVAIL_UNAVAILABLE:
        return TIER_BLOCKED
    if sku_count <= 0:
        # 在售字段齐全但没有 SKU 节点 —— 平台没给库存，不能推断为有货或无货
        return TIER_ON_SALE_NO_STOCK_FIELD
    if sku_stock <= 0:
        return TIER_OUT_OF_STOCK          # 有 SKU 节点且库存为 0：平台明确没货
    return TIER_UNKNOWN                   # 有库存但缺在售字段：证据不闭合


class YiwugoError(RuntimeError):
    """带错误分类的采集失败；调用方据此区分「网络/风控/解析/空」。"""

    def __init__(self, code: str, message: str, *, http_status: int | None = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.http_status = http_status


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _fen_to_yuan(raw) -> float | None:
    """分 → 元；缺失/非法/明显占位价返回 None（不写 0 冒充免费）。"""
    if raw in (None, "", 0, "0"):
        return None
    try:
        value = float(raw) / 100.0
    except (TypeError, ValueError):
        return None
    if value <= 0 or value > MAX_SANE_PRICE:
        return None
    return round(value, 2)


def _clean_text(raw) -> str:
    s = str(raw or "")
    s = re.sub(r"[\r\n\t]+", " ", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def _is_abnormal_price(raw) -> bool:
    """平台占位价（如 999999.99 元）——不是真实报价，必须显式标注。"""
    try:
        return float(raw) / 100.0 > MAX_SANE_PRICE
    except (TypeError, ValueError):
        return False


def new_session():
    """新建会话（延迟导入 requests：离线 --help 不依赖网络库）。"""
    try:
        import requests
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise YiwugoError(
            ERR_NETWORK,
            "需要 requests 库：pip install -r requirements.txt"
            "（本项目唯一外部依赖，义乌购通道靠它发请求）") from exc
    session = requests.Session()
    session.headers.update(HEADERS)
    return session


def bootstrap(session, keyword: str = "戒指") -> str:
    """访问搜索页，拿 cookie ``csrfToken``（接口必需），返回 token。"""
    import requests

    url = SEARCH_PAGE + quote(keyword)
    try:
        resp = session.get(url, timeout=20)
    except requests.RequestException as exc:
        raise YiwugoError(ERR_NETWORK, f"搜索页请求失败: {exc}") from exc
    if resp.status_code >= 400:
        raise YiwugoError(ERR_BLOCKED, f"搜索页 HTTP {resp.status_code}",
                          http_status=resp.status_code)
    token = ""
    try:
        token = (session.cookies.get("csrfToken") or "").strip()
    except Exception:  # noqa: BLE001 - 某些 Session 实现无 cookies 属性
        token = ""
    if not token:
        # 兜底：从页面 __INITIAL_STATE__ 读 csrf（与 cookie 同值）
        m = re.search(r'window\.__INITIAL_STATE__=\s*(\{.*?\});?</script>', resp.text, re.S)
        if m:
            try:
                token = str(json.loads(m.group(1)).get("csrf") or "")
            except json.JSONDecodeError:
                token = ""
    if not token:
        raise YiwugoError(ERR_BLOCKED, "未取得 csrf token（页面结构可能已变更）")
    return token


def _check_payload(data, *, what: str) -> dict:
    if not isinstance(data, dict):
        raise YiwugoError(ERR_PARSE, f"{what} 返回非 JSON 对象: {type(data).__name__}")
    code = str(data.get("code"))
    if code == "1":
        content = data.get("content")
        if not isinstance(content, dict):
            raise YiwugoError(ERR_PARSE, f"{what} content 结构异常")
        return content
    if code == "-1":
        raise YiwugoError(ERR_BLOCKED, f"{what} 被拒绝: {data.get('msg') or data}")
    raise YiwugoError(ERR_PARSE, f"{what} 返回 code={code}: {data.get('msg', '')}")


def search_page(session, keyword: str, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE,
                sort: str = "0", csrf: str | None = None) -> dict:
    """按关键词抓取一页商品，返回 {keyword,page,numfound,items,has_next,...}。"""
    import requests

    keyword = (keyword or "").strip()
    if not keyword:
        raise ValueError("keyword 不能为空")
    page = max(1, int(page or 1))
    page_size = min(MAX_PAGE_SIZE, max(1, int(page_size or DEFAULT_PAGE_SIZE)))
    token = csrf or bootstrap(session, keyword)
    params = {
        "q": keyword, "appid": "6", "cpage": str(page), "pageSize": str(page_size),
        "checkLabel": "1", "searchMethod": "embedding", "source": "pc",
        "userinfo": "", "imei": "", "st": str(sort or "0"),
    }
    try:
        resp = session.get(SEARCH_API, params=params, timeout=25,
                           headers={"Referer": SEARCH_PAGE + quote(keyword),
                                    "x-csrf-token": token})
    except requests.RequestException as exc:
        raise YiwugoError(ERR_NETWORK, f"搜索请求失败: {exc}") from exc
    if resp.status_code in (401, 403):
        raise YiwugoError(ERR_BLOCKED, f"搜索接口 HTTP {resp.status_code}",
                          http_status=resp.status_code)
    if resp.status_code >= 400:
        raise YiwugoError(ERR_NETWORK, f"搜索接口 HTTP {resp.status_code}",
                          http_status=resp.status_code)
    try:
        data = resp.json()
    except ValueError as exc:
        raise YiwugoError(ERR_PARSE, f"搜索响应非 JSON（前 120 字：{resp.text[:120]}）") from exc

    content = _check_payload(data, what="搜索接口")
    raw_items = content.get("prslist")
    if not isinstance(raw_items, list):
        raise YiwugoError(ERR_PARSE, "搜索接口缺少 prslist 列表（结构可能已变更）")
    try:
        numfound = int(content.get("numfound") or 0)
    except (TypeError, ValueError):
        numfound = 0
    items = [normalize_search_item(it, keyword=keyword) for it in raw_items
             if isinstance(it, dict)]
    items = [it for it in items if it.get("product_id") and it.get("title")]
    fetched_at = _now_iso()
    for it in items:
        it["observed_at"] = fetched_at
    return {
        "keyword": keyword, "page": page, "page_size": page_size, "sort": str(sort or "0"),
        # 命中数只作检索规模参考，不是供给量/销量
        "numfound": numfound, "numfound_is_supply": False,
        "raw_count": len(raw_items), "items": items,
        "has_next": bool(items) and page * page_size < numfound,
        "observed_at": fetched_at,
    }


def normalize_search_item(raw: dict, *, keyword: str = "") -> dict:
    """搜索条目 → 标准商品记录（字段缺失保留 None，不补零、不猜）。"""
    pid = raw.get("id")
    product_id = str(pid) if pid not in (None, "") else None
    pictures = []
    for key in ("picture1", "picture2", "picture3", "picture4", "picture"):
        url = raw.get(key)
        if url and "yiwugo_default" not in str(url) and url not in pictures:
            pictures.append(str(url))
    price_low = _fen_to_yuan(raw.get("sellPrice"))
    price_high = _fen_to_yuan(raw.get("maxPrice"))
    if price_high is not None and price_low is not None and price_high < price_low:
        price_low, price_high = price_high, price_low
    start_num = raw.get("startNum")
    try:
        start_num = int(start_num) if start_num not in (None, "") else None
    except (TypeError, ValueError):
        start_num = None
    return {
        "product_id": product_id,
        "product_key": f"yiwugo:{product_id}" if product_id else None,
        "platform": "yiwugo",
        "title": _clean_text(raw.get("title")),
        "product_url": f"{BASE_URL}/product/detail/{product_id}.html" if product_id else None,
        "image_url": pictures[0] if pictures else None,
        "image_urls": pictures,
        "price": price_low,
        "price_low": price_low,
        "price_high": price_high,
        "price_raw": {"sellPrice_fen": raw.get("sellPrice"),
                      "maxPrice_fen": raw.get("maxPrice"),
                      "priceType": raw.get("priceType")},
        "price_type": str(raw.get("priceType") or ""),
        "price_abnormal": _is_abnormal_price(raw.get("sellPrice")),
        "start_num": start_num,
        "spec": raw.get("spec"),
        "material": raw.get("material"),
        "metric": raw.get("metric"),
        "shop_name": _clean_text(raw.get("shopName")),
        "shop_id": raw.get("shopId"),
        "sell_counts": raw.get("sellCounts"),
        "sell_counts_window": "UNKNOWN",
        "search_keyword": keyword,
        "source_id": "yiwugo",
        "detail_fetched": False,
    }


def search(session, keyword: str, *, pages: int = 1,
           page_size: int = DEFAULT_PAGE_SIZE, sort: str = "0",
           interval: float = 3.0, csrf: str | None = None, start_page: int = 1,
           sleep=time.sleep) -> dict:
    """连续抓取 N 页（从 start_page 起）；按商品 id 去重，记录每页来源页码（可审计）。

    start_page 必须生效：外层要第 N 页时不能每次都从第 1 页重抓
    （旧适配器正是在这里失效，导致「第 2 页」其实是第 1 页）。
    """
    token = csrf or bootstrap(session, keyword)
    pages = max(1, int(pages or 1))
    start_page = max(1, int(start_page or 1))
    seen: dict = {}
    page_rows = []
    errors = []
    for page in range(start_page, start_page + pages):
        if page > start_page and interval:
            sleep(interval)
        try:
            res = search_page(session, keyword, page=page, page_size=page_size,
                              sort=sort, csrf=token)
        except YiwugoError as exc:
            errors.append({"page": page, "code": exc.code, "message": exc.message})
            break                       # 风控/网络中断：保留已抓到的不丢
        page_rows.append({"page": page, "raw_count": res["raw_count"],
                          "count": len(res["items"]), "numfound": res["numfound"]})
        for it in res["items"]:
            key = it.get("product_id")
            if not key:
                continue
            if key in seen:
                seen[key]["seen_pages"].append(page)
                continue
            it = dict(it)
            it["first_page"] = page
            it["seen_pages"] = [page]
            seen[key] = it
        if not res["has_next"]:
            break
    items = list(seen.values())
    return {
        "keyword": keyword, "requested_pages": pages, "start_page": start_page,
        "page_size": page_size,
        "sort": str(sort or "0"), "pages": page_rows, "items": items,
        "unique_count": len(items), "errors": errors,
        "status": "OK" if not errors else ("PARTIAL" if items else "FAILED"),
        "observed_at": _now_iso(),
    }


def parse_detail(payload: dict) -> dict:
    """解析详情响应为商品级记录（价格区间/SKU/库存/规格/可售字段）。"""
    content = _check_payload(payload, what="详情接口")
    detail = content.get("detail")
    if not isinstance(detail, dict):
        raise YiwugoError(ERR_PARSE, "详情接口缺少 detail 对象")
    vo = detail.get("productDetailVO")
    if not isinstance(vo, dict) or vo.get("id") in (None, ""):
        raise YiwugoError(ERR_PARSE, "详情接口缺少 productDetailVO.id")

    product_id = str(vo["id"])
    skus = [s for s in (detail.get("productPropertySkuBoList") or []) if isinstance(s, dict)]
    sku_prices = [_fen_to_yuan(s.get("price")) for s in skus]
    sku_prices = [p for p in sku_prices if p is not None]
    sku_stock = 0
    for s in skus:
        try:
            sku_stock += int(s.get("stock") or 0)
        except (TypeError, ValueError):
            continue

    price_low = _fen_to_yuan(vo.get("sellPrice"))
    price_high = _fen_to_yuan(vo.get("maxPrice"))
    if sku_prices:
        low = min(sku_prices)
        high = max(sku_prices)
        price_low = low if price_low is None else min(price_low, low)
        price_high = high if price_high is None else max(price_high, high)
    if price_low is not None and price_high is not None and price_high < price_low:
        price_low, price_high = price_high, price_low

    images = []
    for key in ("picture1", "picture2", "picture3", "picture4", "picture"):
        url = vo.get(key)
        if url and "yiwugo_default" not in str(url) and url not in images:
            images.append(str(url))
    for pic in (detail.get("sdiProductsPicList") or []):
        if not isinstance(pic, dict):
            continue
        for key in ("picture1", "picture2"):
            url = pic.get(key)
            if url and url not in images:
                images.append(str(url))

    props = {}
    for item in (detail.get("productExtendList") or []):
        if isinstance(item, dict) and item.get("name"):
            props[str(item["name"])] = _clean_text(item.get("value"))

    specs = []
    for s in skus:
        label = _clean_text(s.get("propertyValues") or "")
        if label and label not in specs:
            specs.append(label)

    start_number = vo.get("startNumber")
    try:
        start_number = int(start_number) if start_number not in (None, "") else None
    except (TypeError, ValueError):
        start_number = None

    availability = availability_from_detail(content, sku_stock=sku_stock,
                                            sku_count=len(skus))
    return {
        "product_id": product_id,
        "product_key": f"yiwugo:{product_id}",
        "platform": "yiwugo",
        "title": _clean_text(vo.get("title")),
        "product_url": f"{BASE_URL}/product/detail/{product_id}.html",
        "image_url": images[0] if images else None,
        "image_urls": images,
        "price": price_low,
        "price_low": price_low,
        "price_high": price_high,
        "price_type": str(vo.get("priceType") or ""),
        "price_raw": {"sellPrice_fen": vo.get("sellPrice"), "maxPrice_fen": vo.get("maxPrice"),
                      "sku_prices_fen": [s.get("price") for s in skus][:20]},
        "price_abnormal": _is_abnormal_price(vo.get("sellPrice")),
        "start_num": start_number,
        "sku_count": len(skus),
        "sku_stock": sku_stock,
        "stock_abnormal": sku_stock > MAX_SANE_STOCK,
        "specs": specs[:20],
        "spec": "; ".join(specs[:3]) if specs else None,
        "material": props.get("材质"),
        "attributes": props,
        "metric": vo.get("metric"),
        "sell_counts": detail.get("sellCounts") if detail.get("sellCounts") is not None
        else vo.get("saleNumber"),
        "sell_counts_window": "UNKNOWN",
        "availability": availability,
        "detail_fetched": True,
        "detail_observed_at": _now_iso(),
        "detail_updated_at": str(vo.get("updateTime") or ""),
    }


def availability_from_detail(content: dict, *, sku_stock: int,
                             sku_count: int | None = None) -> dict:
    """按平台字段判定可售；证据不足时 UNKNOWN（不拿 HTTP 200 充数）。

    实测字段：content.sellflag / content.canshow / content.notBuy / content.banShop，
    productDetailVO.sellFlag / goodsflag。仅当全部为「在售」且存在库存时判 AVAILABLE。

    `sku_count` 用于区分「有 SKU 但库存 0」（真无货）与「没有 SKU 节点」（库存不可得），
    结果写进 `tier`，不改变 `state` 语义（下游判定保持兼容）。
    """
    evidence = {
        "sellflag": content.get("sellflag"),
        "sellFlag": (content.get("detail") or {}).get("productDetailVO", {}).get("sellFlag")
        if isinstance(content.get("detail"), dict) else None,
        "canshow": content.get("canshow"),
        "notBuy": content.get("notBuy"),
        "banShop": content.get("banShop"),
        "goodsflag": (content.get("detail") or {}).get("productDetailVO", {}).get("goodsflag")
        if isinstance(content.get("detail"), dict) else None,
        "sku_stock": sku_stock,
        "sku_count": sku_count,
    }

    def _out(state: str, reason: str) -> dict:
        return {"state": state, "reason": reason, "evidence": evidence,
                "tier": availability_tier(state=state,
                                          sku_count=int(sku_count or 0),
                                          sku_stock=sku_stock),
                "method": "PLATFORM_DETAIL"}

    blocked = (str(evidence["notBuy"] or "0") not in ("0", "False", "false")
               or bool(evidence["banShop"]))
    if blocked:
        return _out(AVAIL_UNAVAILABLE, "平台字段标记不可购买/店铺受限")
    on_sale_flag = str(evidence["sellflag"] or evidence["sellFlag"] or "")
    can_show = evidence["canshow"]
    if on_sale_flag == "1" and can_show is True and sku_stock > 0:
        return _out(AVAIL_AVAILABLE,
                    f"平台详情 sellflag=1、canshow=true、SKU 库存 {sku_stock}")
    if on_sale_flag in ("", "None") or can_show is None:
        return _out(AVAIL_UNKNOWN, "详情缺少可售字段")
    if not sku_count:
        return _out(AVAIL_UNKNOWN,
                    f"在售字段齐全（sellflag={on_sale_flag}, canshow={can_show}），"
                    "但详情无 SKU 节点，库存不可得")
    return _out(AVAIL_UNKNOWN,
                f"可售字段未同时满足在售条件（sellflag={on_sale_flag}, "
                f"canshow={can_show}, stock={sku_stock}）")


def detail(session, product_id: str, *, csrf: str | None = None) -> dict:
    """抓取并解析单个商品详情。"""
    import requests

    pid = str(product_id or "").strip()
    if not pid:
        raise ValueError("product_id 不能为空")
    token = csrf or bootstrap(session)
    url = f"{DETAIL_API}?productId={pid}"
    try:
        resp = session.get(url, timeout=25,
                           headers={"Referer": f"{BASE_URL}/product/detail/{pid}.html",
                                    "x-csrf-token": token})
    except requests.RequestException as exc:
        raise YiwugoError(ERR_NETWORK, f"详情请求失败: {exc}") from exc
    if resp.status_code in (401, 403):
        raise YiwugoError(ERR_BLOCKED, f"详情接口 HTTP {resp.status_code}",
                          http_status=resp.status_code)
    if resp.status_code >= 400:
        raise YiwugoError(ERR_NETWORK, f"详情接口 HTTP {resp.status_code}",
                          http_status=resp.status_code)
    try:
        payload = resp.json()
    except ValueError as exc:
        raise YiwugoError(ERR_PARSE, "详情响应非 JSON") from exc
    rec = parse_detail(payload)
    rec["detail_url"] = resp.url if hasattr(resp, "url") else url
    return rec


def product_page_url(product_id: str) -> str:
    return urljoin(BASE_URL + "/", f"product/detail/{product_id}.html")
