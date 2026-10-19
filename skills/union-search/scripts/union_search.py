"""
union-search: 淘宝联盟 / 京东联盟 / 多多进宝 全网搜品脚本

定位：扩平台数据源（替代"基本只用淘宝"现状）。三个平台均以"推广者"身份搜索
全网商品，**无需店铺卖家身份**——注册推广联盟账号即可（免费）。

凭证（环境变量，勿硬编码）：
    TAOBAO_APPKEY / TAOBAO_SECRET / TAOBAO_ADZONE_ID   # 淘宝联盟（pub.alimama.com）
    JD_APPKEY / JD_SECRET                               # 京东联盟（union.jd.com）
    PDD_CLIENT_ID / PDD_CLIENT_SECRET / PDD_PID         # 多多进宝（jinbao.pinduoduo.com）

用法：
    python union_search.py check
        # 检查三平台凭证是否齐全（缺什么列什么）
    python union_search.py search --platform taobao --keyword 古巴链 [--limit 20] [--output f.json]
    python union_search.py search --platform jd --keyword 古巴链
    python union_search.py search --platform pdd --keyword 古巴链

输出：统一商品 JSON 列表（对齐 data/input/product-scorecard 的 real_products 字段，
含 source_platform 平台标注），可直接由 Agent 落盘 data/input 后跑 main.py run。
口碑/内容字段留空 → 评分卡走"未验证保守 0 分 + missing_dims 标记"（Q1 机制），
不伪造数据。

签名实现参考：xwapi（github342466/xwapi，三平台签名薄封装）+ 各平台官方协议。
"""
import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime

# requests 延迟导入：--help / --dry-run 等离线路径不得因缺网络库而失败（T31 实测）。
# 联网函数内部各自 import requests，缺失时报清楚，而不是让 --help 直接退出。
def _requests():
    try:
        import requests
        return requests
    except ImportError as e:
        raise RuntimeError("缺少 requests 库：pip install requests") from e

# ---------------- 凭证 ----------------
ENV_KEYS = {
    "taobao": ("TAOBAO_APPKEY", "TAOBAO_SECRET", "TAOBAO_ADZONE_ID"),
    "jd": ("JD_APPKEY", "JD_SECRET"),
    "pdd": ("PDD_CLIENT_ID", "PDD_CLIENT_SECRET", "PDD_PID"),
}
PLATFORM_NAMES = {"taobao": "淘宝", "jd": "京东", "pdd": "拼多多"}


def creds_for(platform: str) -> dict:
    keys = ENV_KEYS[platform]
    return {k: os.environ.get(k, "").strip() for k in keys}


def missing_creds(platform: str) -> list:
    return [k for k, v in creds_for(platform).items() if not v]


# ---------------- 签名（与 xwapi / 官方协议一致） ----------------

def _md5_hex(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest().upper()


def _sorted_concat(params: dict, secret: str) -> str:
    """MD5(secret + 按 key 排序拼接 key+value + secret) 的公共底座（京东/拼多多）"""
    base = secret
    for k in sorted(params.keys()):
        base += f"{k}{params[k]}"
    base += secret
    return base


def tb_sign(params: dict, secret: str) -> str:
    """淘宝 TOP 协议签名：MD5(secret + 排序键值 + secret)，值不编码（直接拼接）"""
    return _md5_hex(_sorted_concat(params, secret))


# ---------------- 各平台搜索 ----------------

def search_taobao(keyword: str, limit: int = 20, page: int = 1) -> list:
    """淘宝客 tbk.dg.material.optional（搜索全网商品，需 adzone_id）

    V2（2026-10-11）：新增 page 参数（修 P03 固定首页）；补 platform_product_id
    （num_iid）使商品身份稳定，不再依赖标题。
    """
    c = creds_for("taobao")
    params = {
        "method": "taobao.tbk.dg.material.optional",  # TOP API 全名（tbk.* 需 taobao. 前缀，真机验证修正）
        "app_key": c["TAOBAO_APPKEY"],
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "format": "json",
        "v": "2.0",
        "sign_method": "md5",
        "q": keyword,
        "adzone_id": c["TAOBAO_ADZONE_ID"],
        "page_size": min(limit, 100),
        "page_no": max(1, int(page)),
        "fields": "num_iid,title,zk_final_price,volume,item_url,pict_url,shop_title",
    }
    params["sign"] = tb_sign(params, c["TAOBAO_SECRET"])
    r = _requests().post("https://eco.taobao.com/router/rest", data=params, timeout=30)
    r.raise_for_status()
    body = r.json()
    if "error_response" in body:
        e = body["error_response"]
        raise RuntimeError(f"淘宝 API 错误: {e.get('msg') or e.get('code')} "
                           f"{e.get('sub_msg') or ''}".strip())
    resp = body.get("tbk_dg_material_optional_response") or {}
    items = ((resp.get("result_list") or {}).get("tbk_dg_material_optional")) or []
    out = []
    for it in items:
        try:
            price = float(it.get("zk_final_price") or 0)
        except (TypeError, ValueError):
            price = None
        num_iid = it.get("num_iid")
        out.append({
            "source_id": "taobao_union",
            "source_platform": "淘宝",
            "platform": "taobao",
            "platform_product_id": str(num_iid) if num_iid not in (None, "") else None,
            "product_name": it.get("title"),
            "price": price,
            "sales_volume": _to_int(it.get("volume")),
            "sales_metric_window": "UNKNOWN",
            "competition_count": None,
            "video_count": None,
            "product_url": it.get("item_url"),
            "image_url": it.get("pict_url"),
            "shop_name": it.get("shop_title"),
            "positive_rate": None,
            "negative_signals": [],
            "page": page,
        })
    return out


def search_jd(keyword: str, limit: int = 20, page: int = 1) -> list:
    """京东联盟 jd.union.open.goods.query（搜索全网商品）

    V2：新增 page（pageIndex）；补 platform_product_id（skuId）；标注销量口径
    inOrderCount30Days（30 天）以免与其他来源窗口混用。
    """
    c = creds_for("jd")
    param_json = json.dumps({
        "goodsReqDTO": {"keyword": keyword, "pageIndex": max(1, int(page)),
                        "pageSize": min(limit, 100), "sortName": "inOrderCount30Days"}
    }, ensure_ascii=False)
    params = {
        "method": "jd.union.open.goods.query",
        "app_key": c["JD_APPKEY"],
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "v": "1.0",
        "sign_method": "md5",
        "format": "json",
        "param_json": param_json,
    }
    params["sign"] = _md5_hex(_sorted_concat(params, c["JD_SECRET"]))
    r = _requests().get("https://router.jd.com/api", params=params, timeout=30)
    r.raise_for_status()
    body = r.json()
    if "error_response" in body:
        e = body["error_response"]
        raise RuntimeError(f"京东 API 错误: {e.get('zh_desc') or e.get('en_desc') or e.get('code')}")
    resp = body.get("jd_union_open_goods_query_response") or {}
    result = resp.get("result")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            result = None
    goods = ((result or {}).get("goodsList")) or []
    out = []
    for g in goods:
        imgs = ((g.get("imageInfo") or {}).get("imageList")) or []
        sku_id = g.get("skuId") or g.get("goodsId")
        out.append({
            "source_id": "jd_union",
            "source_platform": "京东",
            "platform": "jd",
            "platform_product_id": str(sku_id) if sku_id not in (None, "") else None,
            "product_name": g.get("goodsName"),
            "price": _to_float(((g.get("priceInfo") or {}).get("price"))),
            "sales_volume": _to_int(g.get("inOrderCount30Days")),
            "sales_metric_window": "30D",
            "competition_count": None,
            "video_count": None,
            "product_url": g.get("materialUrl"),
            "image_url": imgs[0].get("url") if imgs else None,
            "shop_name": ((g.get("shopInfo") or {}).get("shopName")),
            "positive_rate": None,
            "negative_signals": [],
            "page": page,
        })
    return out


def search_pdd(keyword: str, limit: int = 20, page: int = 1) -> list:
    """多多进宝 pdd.ddk.goods.search（搜索全网商品，需 pid 拿推广链接）

    V2：新增 page；分转元（min_group_price/100）；**ID 与 URL 分离**——
    goods_id 作身份，goods_url 作链接（原实现把 goods_id 当 URL）；sales_tip
    为模糊销量文本，保留 sales_raw 供下界解析，不当作精确值。
    """
    c = creds_for("pdd")
    params = {
        "type": "pdd.ddk.goods.search",
        "client_id": c["PDD_CLIENT_ID"],
        "timestamp": int(time.time()),
        "data_type": "JSON",
        "version": "V1",
        "keyword": keyword,
        "pid": c["PDD_PID"],
        "page": max(1, int(page)),
        "page_size": min(limit, 100),
    }
    params["sign"] = _md5_hex(_sorted_concat(params, c["PDD_CLIENT_SECRET"]))
    r = _requests().post("https://gw-api.pinduoduo.com/api/router", data=params, timeout=30)
    r.raise_for_status()
    body = r.json()
    if "error_response" in body:
        e = body["error_response"]
        raise RuntimeError(f"拼多多 API 错误: {e.get('error_msg') or e.get('error_code')}")
    resp = (body.get("goods_search_response") or {}).get("goods_list") or []
    out = []
    for g in resp:
        price_fen = _to_float(g.get("min_group_price"))
        goods_id = g.get("goods_id")
        out.append({
            "source_id": "pdd_union",
            "source_platform": "拼多多",
            "platform": "pdd",
            "platform_product_id": str(goods_id) if goods_id not in (None, "") else None,
            "product_name": g.get("goods_name"),
            # 拼多多价格单位为分 → 分转元
            "price": round(price_fen / 100, 2) if price_fen is not None else None,
            "sales_volume": None,                       # 模糊销量不做精确值
            "sales_raw": g.get("sales_tip"),            # 如 "已拼10万+件" → 下界解析
            "sales_metric_window": "UNKNOWN",
            "competition_count": None,
            "video_count": None,
            "product_url": g.get("goods_url"),          # 不再回退为 goods_id
            "image_url": g.get("goods_image_url"),
            "shop_name": g.get("mall_name") or g.get("goods_owner") or "拼多多",
            "positive_rate": None,
            "negative_signals": [],
            "page": page,
        })
    return out


# ---------------- 工具 ----------------

def _to_float(v):
    try:
        return float(v) if v is not None and str(v).strip() else None
    except (TypeError, ValueError):
        return None


def _to_int(v):
    if v is None:
        return None
    s = str(v).replace(",", "").replace("+", "").strip()
    if not s:
        return None
    # 兼容 "1.2k" / "已拼10万+件" 等脏格式
    import re
    m = re.search(r"\d+(?:\.\d+)?", s)
    if not m:
        return None
    num = float(m.group())
    if "k" in s.lower() or "千" in s:
        num *= 1000
    elif "万" in s:
        num *= 10000
    return int(num)


# ---------------- CLI ----------------

def cmd_check() -> int:
    print("=== 联盟凭证检查 ===")
    ok = True
    for p in ("taobao", "jd", "pdd"):
        miss = missing_creds(p)
        if miss:
            ok = False
            print(f"  ❌ {PLATFORM_NAMES[p]}: 缺 {', '.join(miss)}")
        else:
            print(f"  ✅ {PLATFORM_NAMES[p]}: 凭证齐全")
    if not ok:
        print("\n注册地址（均为免费推广者身份）：")
        print("  淘宝联盟: pub.alimama.com → 获取 AppKey/Secret/adzone_id")
        print("  京东联盟: union.jd.com → 开放平台创建应用")
        print("  多多进宝: jinbao.pinduoduo.com → 开放平台创建应用")
    return 0 if ok else 1


def cmd_search(platform: str, keyword: str, limit: int, output: str, dry_run: bool,
               page: int = 1) -> int:
    if platform not in PLATFORM_NAMES:
        print(f"未知平台: {platform}（支持: taobao/jd/pdd）")
        return 1
    miss = missing_creds(platform)
    if miss:
        print(f"❌ {PLATFORM_NAMES[platform]} 凭证缺失: {', '.join(miss)}")
        print("   先运行: python union_search.py check")
        return 1
    page = max(1, int(page))
    # dry-run：只打印请求参数与签名，不发请求（用于官方测试工具对照/排障）
    if dry_run:
        if platform == "taobao":
            c = creds_for("taobao")
            params = {
                "method": "taobao.tbk.dg.material.optional",
                "app_key": c["TAOBAO_APPKEY"],
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "format": "json", "v": "2.0", "sign_method": "md5",
                "q": keyword, "adzone_id": c["TAOBAO_ADZONE_ID"],
                "page_size": str(min(limit, 100)), "page_no": str(page),
                "fields": "num_iid,title,zk_final_price,volume,item_url,pict_url,shop_title",
            }
            params["sign"] = tb_sign(params, c["TAOBAO_SECRET"])
        elif platform == "jd":
            c = creds_for("jd")
            params = {
                "method": "jd.union.open.goods.query",
                "app_key": c["JD_APPKEY"],
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "v": "1.0", "sign_method": "md5", "format": "json",
                "param_json": json.dumps({"goodsReqDTO": {"keyword": keyword,
                                                          "pageIndex": page,
                                                          "pageSize": min(limit, 100)}},
                                         ensure_ascii=False),
            }
            params["sign"] = _md5_hex(_sorted_concat(params, c["JD_SECRET"]))
        else:
            c = creds_for("pdd")
            params = {
                "type": "pdd.ddk.goods.search", "client_id": c["PDD_CLIENT_ID"],
                "timestamp": int(time.time()), "data_type": "JSON", "version": "V1",
                "keyword": keyword, "pid": c["PDD_PID"], "page": str(page),
                "page_size": str(min(limit, 100)),
            }
            params["sign"] = _md5_hex(_sorted_concat(params, c["PDD_CLIENT_SECRET"]))
        print(f"=== {PLATFORM_NAMES[platform]} 请求参数（dry-run，未发送）===")
        for k in sorted(params):
            print(f"  {k} = {params[k]}")
        print("\n将以上参数填入官方测试工具可复现；若测试工具同样报权限错，则确认为平台侧授权/配额问题。")
        return 0
    try:
        fn = {"taobao": search_taobao, "jd": search_jd, "pdd": search_pdd}[platform]
        items = fn(keyword, limit, page)
    except Exception as e:  # noqa: BLE001 — 网络/API 错误统一呈现
        print(f"❌ 搜索失败（{PLATFORM_NAMES[platform]}）: {e}")
        return 1
    if output:
        os.makedirs(os.path.dirname(output) or ".", exist_ok=True)
        with open(output, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
        print(f"✅ 已写入 {len(items)} 条 → {output}")
    else:
        print(json.dumps(items, ensure_ascii=False, indent=2))
    return 0


def main():
    ap = argparse.ArgumentParser(description="联盟 API 全网搜品（淘宝/京东/拼多多）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="检查三平台凭证是否齐全")
    p_search = sub.add_parser("search", help="搜索商品")
    p_search.add_argument("--platform", required=True, choices=["taobao", "jd", "pdd"])
    p_search.add_argument("--keyword", required=True)
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--page", type=int, default=1,
                          help="页码（V2 新增，修复固定首页问题）")
    p_search.add_argument("--output", default=None)
    p_search.add_argument("--dry-run", action="store_true",
                          help="只打印请求参数与签名（官方测试工具对照用），不发请求")
    args = ap.parse_args()
    if args.cmd == "check":
        return cmd_check()
    return cmd_search(args.platform, args.keyword, args.limit, args.output, args.dry_run,
                      getattr(args, "page", 1))


if __name__ == "__main__":
    sys.exit(main())
