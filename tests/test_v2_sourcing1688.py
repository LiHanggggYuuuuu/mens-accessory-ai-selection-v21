# -*- coding: utf-8 -*-
"""1688 适配器错误分类（恢复方案 §5.3 任务 5）。

核心断言：401 / 429 / 空集 / 坏 JSON / 超时 / CLI 缺失 **互不混淆**，
且空列表只有在「success=true 且结果为空」时才算 EMPTY。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2 import sourcing1688 as s  # noqa: E402
from v2.errors import (AUTH_REQUIRED, EMPTY, INVALID_RESPONSE,  # noqa: E402
                       NETWORK_ERROR, OK, RATE_LIMITED)


class TestParseCliOutput(unittest.TestCase):
    def test_成功返回解析商品(self):
        out = s.parse_cli_output(
            '{"success": true, "markdown": "ok", "data": {"products": ['
            '{"title": "钛钢项链", "price": "¥8.50", "url": "https://detail.1688.com/offer/1.html"}]}}',
            returncode=0, query="男士项链")
        self.assertEqual(out.code, OK)
        self.assertTrue(out.counts_as_success)
        self.assertEqual(out.response_type, s.RT_JSON)
        self.assertEqual(len(out.items), 1)
        rows = s.normalize_items(out.items, "男士项链")
        self.assertEqual(rows[0]["sourcing_cost"], 8.5)
        self.assertIn("钛钢项链", rows[0]["source_shop"])

    def test_success为真但空集才算EMPTY(self):
        out = s.parse_cli_output('{"success": true, "markdown": "", "data": {"products": []}}')
        self.assertEqual(out.code, EMPTY)
        self.assertTrue(out.counts_as_success, "空集属于「查过但没有」，可计入有效搜索")

    def test_AK过期是AUTH不是空集(self):
        out = s.parse_cli_output(
            '{"success": false, "markdown": "❌ AK 无效或已过期\\n\\n请运行: cli.py configure YOUR_AK",'
            ' "data": {}}', returncode=1)
        self.assertEqual(out.code, AUTH_REQUIRED)
        self.assertFalse(out.counts_as_success)
        self.assertEqual(out.items, [])

    def test_业务码401优先于文案(self):
        out = s.parse_cli_output('{"success": false, "code": 401, "markdown": "访问问题"}')
        self.assertEqual(out.code, AUTH_REQUIRED)
        self.assertEqual(out.business_code, 401)

    def test_限流是RATE_LIMITED(self):
        out = s.parse_cli_output('{"success": false, "markdown": "请求被限流，请稍后重试"}')
        self.assertEqual(out.code, RATE_LIMITED)

    def test_HTTP429识别(self):
        out = s.parse_cli_output('{"success": false, "http_status": 429, "markdown": "x"}')
        self.assertEqual(out.code, RATE_LIMITED)
        self.assertEqual(out.http_status, 429)

    def test_坏JSON是INVALID_RESPONSE而非空集(self):
        out = s.parse_cli_output("Traceback (most recent call last): boom", returncode=1)
        self.assertEqual(out.code, INVALID_RESPONSE)
        self.assertEqual(out.response_type, s.RT_NON_JSON)

    def test_前缀日志可容错解析(self):
        raw = '[INFO] 正在搜索...\n{"success": true, "data": {"items": [{"title": "戒指", "price": 3}]}}'
        out = s.parse_cli_output(raw)
        self.assertEqual(out.code, OK)
        self.assertEqual(out.response_type, s.RT_JSON_TRAILING)
        self.assertEqual(s.normalize_items(out.items, "戒指")[0]["sourcing_cost"], 3.0)

    def test_只有markdown表格也能取到货源(self):
        md = ("| # | 商品 | 价格 |\n|---|---|---|\n"
              "| 1 | [钛钢手链](https://detail.1688.com/offer/999.html) | ¥12.8 |")
        out = s.parse_cli_output('{"success": true, "markdown": "%s", "data": {}}'
                                 % md.replace("\n", "\\n"))
        self.assertEqual(out.code, OK)
        rows = s.normalize_items(out.items, "手链")
        self.assertEqual(rows[0]["sourcing_cost"], 12.8)
        self.assertIn("offer/999", rows[0]["offer_url"])

    def test_超时是TIMEOUT(self):
        out = s.parse_cli_output("", "timeout 60s", -1, timed_out=True)
        self.assertEqual(out.code, s.TIMEOUT)

    def test_CLI缺失是CLI_MISSING(self):
        out = s.parse_cli_output("", "No such file", -1, cli_missing=True)
        self.assertEqual(out.code, s.CLI_MISSING)
        self.assertTrue(s.should_stop(out.code))

    def test_非零退出且无输出按stderr归因(self):
        out = s.parse_cli_output("", "HTTP 429 Too Many Requests", 1)
        self.assertEqual(out.code, RATE_LIMITED)

    def test_非零退出无提示归网络错误(self):
        out = s.parse_cli_output("", "", 1)
        self.assertEqual(out.code, NETWORK_ERROR)
        self.assertFalse(out.counts_as_success)

    def test_命令未注册识别为UNSUPPORTED(self):
        # cli.py 用 `except Exception: pass` 吞掉导入错误 → 打印用法并退出 1。
        # 2026-10-19 实测：真实原因是 requests 未安装，search 能力整个没注册。
        usage = ('{"success": false, "markdown": "**1688-shopkeeper 用法**\\n\\n```\\n'
                 'python3 cli.py check        检查配置状态\\n'
                 'python3 cli.py configure    配置 AK\\n```", "data": {}}')
        out = s.parse_cli_output(usage, returncode=1)
        self.assertEqual(out.code, s.UNSUPPORTED)
        self.assertFalse(out.counts_as_success, "能力未注册不得当成「已查询无货」")
        self.assertTrue(s.should_stop(out.code))


class TestNormalize(unittest.TestCase):
    def test_无价格不臆造成本(self):
        rows = s.normalize_items([{"title": "a"}, {"title": "b", "price": "面议"}], "x")
        self.assertEqual(rows, [])

    def test_limit生效(self):
        items = [{"title": str(i), "price": i + 1} for i in range(5)]
        self.assertEqual(len(s.normalize_items(items, "x", limit=2)), 2)

    def test_脏价格清洗(self):
        self.assertEqual(s.clean_price("￥12.50/件"), 12.5)
        self.assertEqual(s.clean_price("1,299.00"), 1299.0)
        self.assertIsNone(s.clean_price(True), "布尔不得当价格")


class TestCircuit(unittest.TestCase):
    def test_认证失败熔断后续品类(self):
        self.assertTrue(s.should_stop(AUTH_REQUIRED))
        self.assertTrue(s.should_stop(s.CLI_MISSING))
        self.assertFalse(s.should_stop(RATE_LIMITED), "限流可重试，不该整批放弃")
        self.assertFalse(s.should_stop(EMPTY), "空集不应触发熔断")

    def test_熔断集合与可重试集合不重叠(self):
        self.assertEqual(s.RETRYABLE & s.CIRCUIT_BREAK, set())


if __name__ == "__main__":
    unittest.main()
