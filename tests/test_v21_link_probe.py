# -*- coding: utf-8 -*-
"""链接可打开性核验封装的不变量（不启动浏览器）。

关键纪律：环境不具备或核验失败时，必须返回 available=False 并说明，
**不能**把「没核验」写成「打不开」，也不能写成「能打开」。
"""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from v2 import link_probe  # noqa: E402

ITEMS = [{"product_id": "1", "title": "泰银开口戒指", "product_url": "https://x/1.html"},
         {"product_id": "2", "title": "复古戒指", "product_url": "https://x/2.html"}]


class TestLinkProbe(unittest.TestCase):
    def test_无链接时不算未核验(self):
        out = link_probe.probe([])
        self.assertTrue(out["available"])
        self.assertEqual(out["total"], 0)
        self.assertEqual(out["openable"], 0)
        self.assertEqual(out["results"], [])

    def test_没有node时如实标未核验(self):
        with mock.patch.object(link_probe, "node_bin", return_value=""):
            out = link_probe.probe(ITEMS)
        self.assertFalse(out["available"])
        self.assertIsNone(out["openable"])          # 不能是 0（0 会被读成「全打不开」）
        self.assertIn("未核验", out["note"])

    def test_解析输出并把unconfirmed改名为unverified(self):
        payload = {"checked_at": "t", "total": 2, "openable": 1, "unconfirmed": 1,
                   "broken": 0, "results": [{"product_id": "1", "verdict": "OPENABLE"}]}
        fake = subprocess.CompletedProcess(args=[], returncode=0,
                                           stdout=json.dumps(payload), stderr="")
        with mock.patch.object(link_probe, "node_bin", return_value=sys.executable), \
                mock.patch.object(link_probe, "SCRIPT", __file__), \
                mock.patch.object(link_probe.subprocess, "run", return_value=fake):
            out = link_probe.probe(ITEMS)
        self.assertTrue(out["available"])
        self.assertEqual(out["openable"], 1)
        self.assertEqual(out["unverified"], 1)     # 与报告口径统一
        self.assertNotIn("unconfirmed", out)

    def test_超时不算打不开(self):
        with mock.patch.object(link_probe, "node_bin", return_value=sys.executable), \
                mock.patch.object(link_probe, "SCRIPT", __file__), \
                mock.patch.object(link_probe.subprocess, "run",
                                  side_effect=subprocess.TimeoutExpired(cmd="node", timeout=1)):
            out = link_probe.probe(ITEMS)
        self.assertFalse(out["available"])
        self.assertIsNone(out["broken"])
        self.assertIn("超时", out["note"])

    def test_退出码非0如实标未完成(self):
        fake = subprocess.CompletedProcess(args=[], returncode=2,
                                           stdout='{"status":"NO_PLAYWRIGHT"}', stderr="")
        with mock.patch.object(link_probe, "node_bin", return_value=sys.executable), \
                mock.patch.object(link_probe, "SCRIPT", __file__), \
                mock.patch.object(link_probe.subprocess, "run", return_value=fake):
            out = link_probe.probe(ITEMS)
        self.assertFalse(out["available"])
        self.assertIn("exit=2", out["note"])

    def test_无product_url的条目被跳过(self):
        with mock.patch.object(link_probe, "node_bin", return_value=""):
            out = link_probe.probe([{"product_id": "9", "title": "x", "product_url": ""}])
        self.assertTrue(out["available"])
        self.assertEqual(out["total"], 0)


if __name__ == "__main__":
    unittest.main()
