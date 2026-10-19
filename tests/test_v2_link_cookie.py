# -*- coding: utf-8 -*-
"""链接核验 cookie 支持（2026-10-17 店主拍板：提供淘宝 cookie 复检）。

回归锁定两条：
1. check_product_url(cookie=...) 必须把 cookie 放进请求头（否则复检与无 cookie 无异）；
2. enrich_links 在 secrets 文件/env 有 cookie 时自动携带，无 cookie 时如实提示。
"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2 import links  # noqa: E402
from v2.enrich import enrich_links  # noqa: E402


class _CookieHandler(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):  # noqa: N802
        _CookieHandler.seen.append(self.headers.get("Cookie") or "")
        body = json.dumps({"item": "x", "加入购物车": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # noqa: D102
        pass


class TestLinkCookie(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _CookieHandler.seen = []
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _CookieHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def _guard(self, url, allow_domains=None):
        from urllib.parse import urlsplit
        host = (urlsplit(url).hostname or "").lower()
        if host in ("127.0.0.1", "localhost"):
            return True, "OK"
        return links.assert_public_url(url, allow_domains=allow_domains)

    def test_check_product_url_携带cookie请求头(self):
        res = links.check_product_url(f"http://127.0.0.1:{self.port}/item",
                                      timeout=5, guard=self._guard, cookie="t=abc; v=1")
        self.assertEqual(res.state, links.VALID)
        self.assertEqual(_CookieHandler.seen[-1], "t=abc; v=1")

    def test_不传cookie时不携带请求头(self):
        links.check_product_url(f"http://127.0.0.1:{self.port}/item",
                                timeout=5, guard=self._guard)
        self.assertEqual(_CookieHandler.seen[-1], "")

    def test_load_link_cookie_读secrets文件(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "c.txt")
            with open(p, "w", encoding="utf-8") as f:
                f.write(" cookieX=1 ")
            self.assertEqual(links.load_link_cookie(p), "cookieX=1")
        # 显式路径缺失 → 回落到项目 secrets 文件（存在则为其内容，否则为空再回落 env）
        self.assertEqual(links.load_link_cookie(os.path.join("no", "such", "path")),
                         links.load_link_cookie())

    def test_enrich_links_有cookie自动携带_无cookie如实提示(self):
        groups = [{"product_key": "taobao:1", "title": "t",
                   "primary_subcategory_id": "项链",
                   "observations": [{"product_url": f"http://127.0.0.1:{self.port}/item"}]}]

        class _NullStore:
            def insert_evidence(self, *a, **k):  # noqa: D102
                pass

        checker = lambda url, allow_domains=None, cookie=None: (  # noqa: E731
            links.check_product_url(url, timeout=5, guard=self._guard, cookie=cookie)
            if cookie else links.check_product_url(url, timeout=5, guard=self._guard))
        # 显式 cookie → 请求头携带
        res = enrich_links("B", groups, store=_NullStore(), checker=checker,
                           live=True, cookie="ck=1")
        self.assertTrue(res["cookie_used"])
        self.assertEqual(_CookieHandler.seen[-1], "ck=1")
        self.assertEqual(res["link_map"]["taobao:1"], links.VALID)
        # 无 cookie（注入的读取函数返回空，模拟 secrets 文件与 env 均未配置）→ 如实提示
        old = os.environ.pop("TAOBAO_COOKIE", None)
        try:
            from unittest import mock
            with mock.patch.object(links, "load_link_cookie", return_value=""):
                res2 = enrich_links("B", groups, store=_NullStore(), checker=checker, live=True)
            self.assertFalse(res2["cookie_used"])
            self.assertTrue(any("cookie" in n for n in res2["notes"]))
        finally:
            if old is not None:
                os.environ["TAOBAO_COOKIE"] = old

    def test_注入核验器不支持cookie参数_不包装且如实提示(self):
        groups = [{"product_key": "taobao:1", "title": "t",
                   "primary_subcategory_id": "项链",
                   "observations": [{"product_url": f"http://127.0.0.1:{self.port}/item"}]}]

        class _NullStore:
            def insert_evidence(self, *a, **k):  # noqa: D102
                pass

        def narrow_checker(url, allow_domains=None):  # 故意不带 cookie 形参
            return links.check_product_url(url, timeout=5, guard=self._guard)

        res = enrich_links("B", groups, store=_NullStore(), checker=narrow_checker, live=True)
        self.assertFalse(res["cookie_used"])
        self.assertTrue(any("不支持 cookie" in n for n in res["notes"]))


class TestSniffLogin(unittest.TestCase):
    """2026-10-17 实测修复：真实商品页导航栏含「登录」被误判登录页。

    嗅探规则：强登录特征（rgv587_flag/passport/login 域/TMD 壳页等）或
    <title> 命中登录词 → 登录/验证页；泛词「登录」只作兜底，不再一票否决。
    """

    REAL_ITEM = (
        "<title>商品详情</title>"
        "<div class='nav'>亲，请登录 免费注册</div>"
        "<div>加入购物车 立即购买 已售 100</div>"
    )
    LOGIN_SHELL = (
        "<script>var host='https://login.taobao.com/member/login.jhtml';"
        "window._config_={'action':'login'}</script><!--rgv587_flag:sm-->"
    )
    TITLE_LOGIN = "<title>淘宝网 - 登录</title><div>表单</div>"
    REAL_WITH_SDK = (
        "<title>商品详情</title>"
        "<script src='//g.alicdn.com/mtb/sdk/punish-report.js'></script>"
        "<div>加入购物车 已售 100</div>"
    )

    def test_真实商品页含SDK的punish字样_不误判(self):
        """2026-10-17 二次实测：正常页内嵌 SDK 脚本名含 'punish'，不得据此判登录页。"""
        state, _ = links._sniff_state(200, self.REAL_WITH_SDK)
        self.assertEqual(state, links.VALID)

    def test_真实商品页含登录导航词_不误判(self):
        state, reason = links._sniff_state(200, self.REAL_ITEM)
        self.assertEqual(state, links.VALID)
        self.assertIn("商品特征", reason)

    def test_强登录特征壳页_仍判登录页(self):
        state, _ = links._sniff_state(200, self.LOGIN_SHELL)
        self.assertEqual(state, links.REQUIRES_REVIEW)

    def test_标题登录页_仍判登录页(self):
        state, _ = links._sniff_state(200, self.TITLE_LOGIN)
        self.assertEqual(state, links.REQUIRES_REVIEW)

    def test_下架页_优先判INVALID(self):
        gone = "<title>商品详情</title>该商品已删除<div>请先登录</div>"
        state, reason = links._sniff_state(200, gone)
        self.assertEqual(state, links.INVALID)
        self.assertIn("下架", reason)


if __name__ == "__main__":
    unittest.main()
