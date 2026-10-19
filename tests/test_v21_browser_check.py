# -*- coding: utf-8 -*-
"""浏览器能力体检的离线测试（不启动真实浏览器）。"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from v2 import browser_check  # noqa: E402


class _Proc:
    def __init__(self, out="", err="", code=0):
        self.stdout = out
        self.stderr = err
        self.returncode = code


class TestBrowserCheck(unittest.TestCase):
    def test_无node判UNSUPPORTED(self):
        with mock.patch.object(browser_check.shutil, "which", return_value=None):
            res = browser_check.run()
        self.assertEqual(res["verdict"], "UNSUPPORTED")
        self.assertFalse(res["playwright"]["available"])

    def test_正常输出被判BROWSER_OK(self):
        payload = {"verdict": "BROWSER_OK",
                   "playwright": {"available": True}, "chromium": {"available": True},
                   "page": {"http_status": 200, "results_rendered": 60},
                   "login": {"state": "NOT_REQUIRED_FOR_THIS_PAGE"}, "notes": []}
        with mock.patch.object(browser_check.shutil, "which", return_value="node"), \
                mock.patch.object(browser_check.subprocess, "run",
                                  return_value=_Proc(json.dumps(payload))):
            res = browser_check.run()
        self.assertEqual(res["verdict"], "BROWSER_OK")
        self.assertEqual(res["exit_code"], 0)

    def test_探针输出非JSON不冒充成功(self):
        with mock.patch.object(browser_check.shutil, "which", return_value="node"), \
                mock.patch.object(browser_check.subprocess, "run",
                                  return_value=_Proc("<html>oops</html>", "boom", 1)):
            res = browser_check.run()
        self.assertEqual(res["verdict"], "BROWSER_PARTIAL")
        self.assertIn("非 JSON", res["error"])

    def test_超时归PARTIAL(self):
        import subprocess as sp
        with mock.patch.object(browser_check.shutil, "which", return_value="node"), \
                mock.patch.object(browser_check.subprocess, "run",
                                  side_effect=sp.TimeoutExpired(cmd="node", timeout=1)):
            res = browser_check.run()
        self.assertEqual(res["verdict"], "BROWSER_PARTIAL")

    def test_摘要行不泄露凭证(self):
        res = {"verdict": "BROWSER_OK", "playwright": {"available": True},
               "chromium": {"available": True},
               "page": {"http_status": 200, "results_rendered": 60},
               "login": {"state": "NOT_REQUIRED_FOR_THIS_PAGE"}}
        line = browser_check.summary_line(res)
        self.assertIn("BROWSER_OK", line)
        self.assertNotIn("cookie", line.lower())


if __name__ == "__main__":
    unittest.main()
