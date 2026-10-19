# -*- coding: utf-8 -*-
"""义乌购商品级采集的离线测试（不发网络请求）。

fixture 只用于**解析/分页/错误分类**验证；试点结果不得混入 fixture。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2 import yiwugo  # noqa: E402


class _Resp:
    def __init__(self, payload=None, *, status=200, text=None, url="https://www.yiwugo.com/api"):
        self._payload = payload
        self.status_code = status
        self.text = text if text is not None else "{}"
        self.url = url

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _Cookies:
    def __init__(self, token="tok-123"):
        self._token = token

    def get(self, name, default=None):
        return self._token if name == "csrfToken" else default


class _Session:
    """按 URL 路由的假会话：记录调用参数，便于断言分页/头。"""

    def __init__(self, search_pages=None, detail_payload=None, search_error=None):
        self.headers = {}
        self.cookies = _Cookies()
        self.search_pages = search_pages or {}
        self.detail_payload = detail_payload
        self.search_error = search_error
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
        if "api/product/detail.htm" in url:
            return _Resp(self.detail_payload, url=url)
        if "api/search/s.htm" in url:
            if self.search_error is not None:
                return self.search_error
            page = int((params or {}).get("cpage", 1))
            return _Resp(self.search_pages.get(page, {"code": "1", "content": {"numfound": 0,
                                                                              "prslist": []}}))
        return _Resp({"code": "1", "content": {}}, text="<html></html>")


def _item(pid, title, *, price=350, max_price=None, start=2, picture=None, shop="某厂"):
    return {
        "id": pid, "title": title, "sellPrice": price, "maxPrice": max_price,
        "startNum": start, "priceType": "1", "metric": "个",
        "shopName": shop, "shopId": 1, "sellCounts": 12,
        "picture1": picture or f"https://img.example/{pid}.jpg",
        "picture2": "https://static.yiwugo.com/yiwugou/ywgimages/yiwugo_default.jpg",
        "spec": None, "material": None,
    }


def _search_payload(items, *, numfound=100):
    return {"code": "1", "content": {"numfound": numfound, "prslist": items,
                                     "searchPara": {}, "subMarketList": []}}


class TestSearchPagination(unittest.TestCase):
    def test_真实分页_第二页来自第二页且跨页去重(self):
        s = _Session(search_pages={
            1: _search_payload([_item(1, "A款"), _item(2, "B款")], numfound=100),
            2: _search_payload([_item(2, "B款"), _item(3, "C款")], numfound=100),
        })
        res = yiwugo.search(s, "开口戒", pages=3, page_size=2, interval=0)
        self.assertEqual(res["status"], "OK")
        self.assertEqual([p["page"] for p in res["pages"]], [1, 2, 3],
                         "numfound=100/每页2条 → 请求 3 页应真的翻 3 页")
        self.assertEqual([it["product_id"] for it in res["items"]], ["1", "2", "3"])
        b = next(it for it in res["items"] if it["product_id"] == "2")
        self.assertEqual(b["first_page"], 1, "重复款保留首次出现页")
        self.assertEqual(b["seen_pages"], [1, 2])
        # 页码确实传给了接口，不是每次抓第 1 页
        pages_called = [c["params"].get("cpage") for c in s.calls if "s.htm" in c["url"]]
        self.assertEqual(pages_called, ["1", "2", "3"])

    def test_start_page生效_外层要第N页不重抓第1页(self):
        s = _Session(search_pages={1: _search_payload([_item(1, "A")]),
                                   2: _search_payload([_item(9, "Z")])})
        res = yiwugo.search(s, "开口戒", pages=1, page_size=5, start_page=2, interval=0)
        self.assertEqual([p["page"] for p in res["pages"]], [2])
        self.assertEqual([it["product_id"] for it in res["items"]], ["9"])
        pages_called = [c["params"].get("cpage") for c in s.calls if "s.htm" in c["url"]]
        self.assertEqual(pages_called, ["2"], "第 N 页请求必须带 cpage=N")

    def test_必须带csrf头与pc参数(self):
        s = _Session(search_pages={1: _search_payload([_item(1, "A")])})
        yiwugo.search(s, "贝雷帽", pages=1, page_size=1, interval=0)
        call = next(c for c in s.calls if "s.htm" in c["url"])
        self.assertEqual(call["headers"].get("x-csrf-token"), "tok-123")
        self.assertEqual(call["params"].get("source"), "pc")
        self.assertEqual(call["params"].get("appid"), "6")
        self.assertEqual(call["params"].get("searchMethod"), "embedding")

    def test_命中数不当供给量(self):
        s = _Session(search_pages={1: _search_payload([_item(1, "A")], numfound=35449)})
        res = yiwugo.search(s, "戒指", pages=1, page_size=60, interval=0)
        self.assertFalse(res["pages"][0].get("numfound_is_supply", False))

    def test_分页中断保留已抓结果(self):
        s = _Session(search_pages={1: _search_payload([_item(1, "A")], numfound=100)})
        s.search_pages[2] = {"code": "-1", "msg": "非法请求"}
        res = yiwugo.search(s, "戒指", pages=3, page_size=1, interval=0)
        self.assertEqual(res["status"], "PARTIAL")
        self.assertEqual(len(res["items"]), 1, "第 2 页失败不得丢掉第 1 页")
        self.assertEqual(res["errors"][0]["page"], 2)


class TestNormalize(unittest.TestCase):
    def test_价格区间与起订量和图片(self):
        it = yiwugo.normalize_search_item(
            _item(952415359, "钛钢开口戒", price=350, max_price=520, start=2,
                  picture="https://img.example/a.png"), keyword="开口戒")
        self.assertEqual(it["product_key"], "yiwugo:952415359")
        self.assertEqual((it["price_low"], it["price_high"]), (3.5, 5.2))
        self.assertEqual(it["start_num"], 2, "起订量不得丢")
        self.assertEqual(it["image_url"], "https://img.example/a.png")
        self.assertEqual(len(it["image_urls"]), 1, "默认占位图必须剔除")
        self.assertTrue(it["product_url"].startswith("https://www.yiwugo.com/product/detail/"))
        self.assertEqual(it["sell_counts_window"], "UNKNOWN")

    def test_缺价不写零(self):
        raw = _item(1, "无价商品")
        raw["sellPrice"] = None
        it = yiwugo.normalize_search_item(raw)
        self.assertIsNone(it["price"])
        self.assertIsNone(it["price_low"])

    def test_占位价不算真实报价(self):
        """实测存在 sellPrice=99999999 分（999999.99 元）的占位价。"""
        it = yiwugo.normalize_search_item(_item(1, "占位价商品", price=99999999))
        self.assertIsNone(it["price_low"], "占位价必须置空，不能当真实报价")
        self.assertTrue(it["price_abnormal"])

    def test_标题里的指令不被执行(self):
        raw = _item(2, "__import__('os').system('echo hacked') 戒指")
        it = yiwugo.normalize_search_item(raw)
        self.assertIn("__import__", it["title"], "标题只当文本保存，不做任何求值")


class TestErrors(unittest.TestCase):
    def test_非法请求归ACCESS_BLOCKED(self):
        s = _Session(search_error=_Resp({"code": "-1", "msg": "非法请求"}))
        with self.assertRaises(yiwugo.YiwugoError) as ctx:
            yiwugo.search_page(s, "戒指", csrf="tok")
        self.assertEqual(ctx.exception.code, yiwugo.ERR_BLOCKED)

    def test_缺prslist归PARSE不冒充没货(self):
        s = _Session(search_error=_Resp({"code": "1", "content": {"numfound": 10}}))
        with self.assertRaises(yiwugo.YiwugoError) as ctx:
            yiwugo.search_page(s, "戒指", csrf="tok")
        self.assertEqual(ctx.exception.code, yiwugo.ERR_PARSE)

    def test_非JSON归PARSE(self):
        s = _Session(search_error=_Resp(None, text="<html>502</html>"))
        with self.assertRaises(yiwugo.YiwugoError) as ctx:
            yiwugo.search_page(s, "戒指", csrf="tok")
        self.assertEqual(ctx.exception.code, yiwugo.ERR_PARSE)

    def test_403归ACCESS_BLOCKED(self):
        s = _Session(search_error=_Resp({}, status=403))
        with self.assertRaises(yiwugo.YiwugoError) as ctx:
            yiwugo.search_page(s, "戒指", csrf="tok")
        self.assertEqual(ctx.exception.code, yiwugo.ERR_BLOCKED)

    def test_无csrf时报明确错误(self):
        s = _Session()
        s.cookies = _Cookies(token="")
        with self.assertRaises(yiwugo.YiwugoError) as ctx:
            yiwugo.bootstrap(s, "戒指")
        self.assertEqual(ctx.exception.code, yiwugo.ERR_BLOCKED)


DETAIL_OK = {
    "code": "1",
    "content": {
        "sellflag": "1", "canshow": True, "notBuy": 0, "banShop": False,
        "sellType": "1", "smallnum": 2,
        "detail": {
            "productDetailVO": {
                "id": 985848180, "title": "磨砂开口戒", "sellPrice": 350, "maxPrice": 520,
                "priceType": "3", "startNumber": 2, "sellFlag": "1", "goodsflag": "1",
                "metric": "个", "updateTime": "20260702151954",
                "picture1": "https://img.example/p1.jpg",
                "picture3": "https://static.yiwugo.com/yiwugou/ywgimages/yiwugo_default.jpg",
            },
            "productPropertySkuBoList": [
                {"price": 500, "stock": 300, "propertyNames": "规格",
                 "propertyValues": "JZ5210;开口可调节"},
                {"price": 520, "stock": 200, "propertyValues": "JZ5211;闭口"},
            ],
            "productExtendList": [{"name": "材质", "value": "铜"}],
            "sdiProductsPicList": [{"picture1": "https://img.example/p2.jpg"}],
            "sellCounts": 22,
        },
    },
}


class TestDetail(unittest.TestCase):
    def test_详情字段与SKU库存(self):
        rec = yiwugo.parse_detail(DETAIL_OK)
        self.assertEqual(rec["product_key"], "yiwugo:985848180")
        self.assertEqual(rec["price_low"], 3.5, "展示价 3.5 低于 SKU 5.0 → 下限取更低者")
        self.assertEqual(rec["price_high"], 5.2)
        self.assertEqual(rec["sku_count"], 2)
        self.assertEqual(rec["sku_stock"], 500)
        self.assertEqual(rec["start_num"], 2)
        self.assertEqual(rec["material"], "铜")
        self.assertIn("开口可调节", rec["spec"])
        self.assertTrue(rec["image_url"].startswith("https://img.example/"))
        self.assertNotIn("yiwugo_default", "".join(rec["image_urls"]))

    def test_可售字段齐全才是AVAILABLE(self):
        av = yiwugo.parse_detail(DETAIL_OK)["availability"]
        self.assertEqual(av["state"], yiwugo.AVAIL_AVAILABLE)
        self.assertEqual(av["method"], "PLATFORM_DETAIL")

    def test_notBuy标记为不可售(self):
        payload = {
            "code": "1",
            "content": {**DETAIL_OK["content"], "notBuy": 1},
        }
        av = yiwugo.parse_detail(payload)["availability"]
        self.assertEqual(av["state"], yiwugo.AVAIL_UNAVAILABLE)

    def test_缺可售字段保持UNKNOWN(self):
        payload = {
            "code": "1",
            "content": {**DETAIL_OK["content"], "sellflag": None,
                        "canshow": None,
                        "detail": {**DETAIL_OK["content"]["detail"],
                                   "productDetailVO": {
                                       **DETAIL_OK["content"]["detail"]["productDetailVO"],
                                       "sellFlag": None}}},
        }
        av = yiwugo.parse_detail(payload)["availability"]
        self.assertEqual(av["state"], yiwugo.AVAIL_UNKNOWN,
                         "字段缺失不得猜在售，也不得猜下架")

    def test_详情结构异常归PARSE(self):
        with self.assertRaises(yiwugo.YiwugoError):
            yiwugo.parse_detail({"code": "1", "content": {}})

    def test_无SKU节点时标注库存不可得而非没货(self):
        """实测 28% 商品详情无 SKU 节点：库存根本拿不到，不能算「没货」。"""
        payload = {
            "code": "1",
            "content": {**DETAIL_OK["content"],
                        "detail": {**DETAIL_OK["content"]["detail"],
                                   "productPropertySkuBoList": []}},
        }
        av = yiwugo.parse_detail(payload)["availability"]
        self.assertEqual(av["state"], yiwugo.AVAIL_UNKNOWN)
        self.assertEqual(av["tier"], yiwugo.TIER_ON_SALE_NO_STOCK_FIELD)
        self.assertIn("库存不可得", av["reason"])

    def test_有SKU但库存0才算没货(self):
        payload = {
            "code": "1",
            "content": {**DETAIL_OK["content"],
                        "detail": {**DETAIL_OK["content"]["detail"],
                                   "productPropertySkuBoList": [
                                       {"price": 150, "stock": 0, "propertyValues": "银色"}]}},
        }
        av = yiwugo.parse_detail(payload)["availability"]
        self.assertEqual(av["state"], yiwugo.AVAIL_UNKNOWN)
        self.assertEqual(av["tier"], yiwugo.TIER_OUT_OF_STOCK)

    def test_库存数值异常被标记但仍算有货(self):
        """实测出现 9996275 / 214982509 这类不可能库存：数量不可信，但有货信号成立。"""
        payload = {
            "code": "1",
            "content": {**DETAIL_OK["content"],
                        "detail": {**DETAIL_OK["content"]["detail"],
                                   "productPropertySkuBoList": [
                                       {"price": 150, "stock": 9996275,
                                        "propertyValues": "银色"}]}},
        }
        rec = yiwugo.parse_detail(payload)
        self.assertTrue(rec["stock_abnormal"])
        self.assertEqual(rec["availability"]["state"], yiwugo.AVAIL_AVAILABLE)
        self.assertEqual(rec["availability"]["tier"], yiwugo.TIER_IN_STOCK)

    def test_有库存时分级为IN_STOCK(self):
        av = yiwugo.parse_detail(DETAIL_OK)["availability"]
        self.assertEqual(av["tier"], yiwugo.TIER_IN_STOCK)

    def test_不可购买分级为BLOCKED(self):
        payload = {"code": "1", "content": {**DETAIL_OK["content"], "banShop": True}}
        av = yiwugo.parse_detail(payload)["availability"]
        self.assertEqual(av["tier"], yiwugo.TIER_BLOCKED)


class TestCategoryKeywords(unittest.TestCase):
    def test_不再把戒指截成戒(self):
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "skills", "pricing-analyzer", "scripts"))
        import source_yiwugo
        words = source_yiwugo.keywords_for("戒指")
        self.assertIn("戒指", words)
        self.assertNotIn("戒", words, "单字截断会误匹配警戒/戒尺等无关商品")
        for w in words:
            self.assertGreaterEqual(len(w), 2)

    def test_男士前缀剥离但保留完整词(self):
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "skills", "pricing-analyzer", "scripts"))
        import source_yiwugo
        self.assertEqual(source_yiwugo.keywords_for("男士开口戒")[0], "开口戒")


if __name__ == "__main__":
    unittest.main()
