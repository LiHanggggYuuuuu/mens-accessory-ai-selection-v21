# -*- coding: utf-8 -*-
"""T09：离线派生批次与 V2.1 报告（AC03 / AC17 / AC24 / AC25 / AC28 / AC30）。

全部用临时库 + 临时批次根，不碰真实 data/。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from v2 import config_v2, report_v21
from v2.batch import _bd
from v2.store import Store

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        "%Y-%m-%dT%H:%M:%S+00:00")


def _group(key: str, sub: str, title: str, *, days_ago: float = 1.0,
           image: str = "https://img.example.com/a.jpg") -> dict:
    return {
        "product_key": key, "identity_method": "PLATFORM_ID", "platform": "taobao",
        "platform_product_id": key.split(":")[-1],
        "canonical_url": f"https://item.taobao.com/item.htm?id={key.split(':')[-1]}",
        "title": title, "primary_subcategory_id": sub,
        "secondary_subcategory_ids": [], "classification_status": "QUERY_TARGET",
        "style_group_id": f"sg:{key}",
        "observations": [{
            "source_id": "shopme", "observed_at": _iso(days_ago),
            "product_url": f"https://item.taobao.com/item.htm?id={key.split(':')[-1]}",
            "image_urls": [image], "price": 129.0, "currency": "CNY",
        }],
    }


class _Fixture:
    """临时批次根 + 临时库 + 一个可评估的源批次。"""

    def __init__(self, n_subs_done: int = 2):
        self.root = tempfile.mkdtemp(prefix="v21rep_")
        self.db = os.path.join(self.root, "t.db")
        self.store = Store(self.db)
        self.src = "SRC_V21"
        self.bdir = _bd(self.src, self.root)
        self.bdir.create()
        from v2.categories import load_registry
        self.reg = load_registry()
        self.subs = self.reg.enabled_subcategory_ids()[:n_subs_done]
        groups = []
        for i, sub in enumerate(self.subs):
            for k in range(3):                      # 每个小类 3 款合格款
                key = f"taobao:90{i}{k}"
                groups.append(_group(key, sub, f"设计感男款{ i }{ k } 古巴链"))
                self._evidence(key, sub, score=15.0, days_ago=1.0)
        # 一个视觉分不足的研究候选
        key = "taobao:777"
        groups.append(_group(key, self.subs[0], "基础通货款"))
        self._evidence(key, self.subs[0], score=9.0, days_ago=1.0)
        with open(os.path.join(self.bdir.checkpoints_dir, "groups.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"groups": groups, "depth": {}, "seen": {}}, f,
                      ensure_ascii=False, default=str)
        with open(self.bdir.config_snapshot_path, "w", encoding="utf-8") as f:
            json.dump(config_v2.v2_config(), f, ensure_ascii=False, default=str)

    def _evidence(self, key: str, sub: str, *, score: float, days_ago: float):
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO v2_evidence (evidence_id, batch_id, product_key, "
                    "subcategory_id, field, value, kind, source_id, captured_at, reference) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f"ev-{key}-v", self.src, key, sub,
                     "visual_assessment",
                     json.dumps({"status": "ok", "visual_score": score,
                                 "audience_fit": "yes"}, ensure_ascii=False),
                     "MODEL", "qwen-vl", _iso(days_ago), ""))
        finally:
            conn.close()

    def make_all_selectable(self):
        """给 6 件视觉达标款补「新鲜链接证据」，使其成为 SELECTED。"""
        for i in range(len(self.subs)):
            for k in range(3):
                self.add_link_evidence(f"taobao:90{i}{k}", "VALID", days_ago=0.5)

    def add_link_evidence(self, key: str, state: str, *, days_ago: float):
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO v2_evidence (evidence_id, batch_id, product_key, "
                    "subcategory_id, field, value, kind, source_id, captured_at, reference) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f"ev-{key}-link", self.src, key, "",
                     "link_state", json.dumps({"state": state, "method": "http_head"}),
                     "API", "link_check", _iso(days_ago), "link_check"))
        finally:
            conn.close()

    def generate(self, batch_id: str, **kw):
        """在独立批次上出报告（不给 data_batch_id 就是空批，用于对照）。"""
        return report_v21.generate_v21(
            batch_id, store=self.store, reg=self.reg,
            cfg=config_v2.v2_config(), batches_root=self.root, **kw)

    def derive(self, batch_id: str, **kw):
        """派生批次：数据读 SRC，产物写 batch_id。"""
        kw.setdefault("data_batch_id", self.src)
        kw.setdefault("batch_meta", {"batch_kind": "OFFLINE_REASSESSMENT",
                                     "parent_batch_id": self.src})
        return self.generate(batch_id, **kw)

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


def _json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _text(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def _records(res) -> list:
    return _json(res["paths"]["selection.json"])["records"]


def _h(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class T09OfflineReport(unittest.TestCase):
    def setUp(self):
        self.fx = _Fixture()
        self.addCleanup(self.fx.cleanup)

    def test_AC24_派生批次不覆盖源批次(self):
        src_rep = os.path.join(_bd(self.fx.src, self.fx.root).reports_dir, "recommended.md")
        self.fx.generate(self.fx.src)
        before = {p: _h(p) for p in
                  [os.path.join(_bd(self.fx.src, self.fx.root).reports_dir, n)
                   for n in os.listdir(_bd(self.fx.src, self.fx.root).reports_dir)]}
        self.assertTrue(before, "源批次应先有自己的报告")

        child = "OFF_V21_TEST"
        res = self.fx.generate(child, data_batch_id=self.fx.src,
                               batch_meta={"batch_kind": "OFFLINE_REASSESSMENT",
                                           "parent_batch_id": self.fx.src})
        after = {p: _h(p) for p in before}
        self.assertEqual(before, after, "派生批次不得改动源批次任何报告文件")
        self.assertFalse(os.path.exists(src_rep) and src_rep not in after)

        names = {os.path.basename(p) for p in res["paths"].values()}
        self.assertEqual(names, {"selection.json", "coverage.json", "gaps.json",
                                 "discovery.json", "sources.json", "report.md",
                                 "selection.csv"})
        child_dir = _bd(child, self.fx.root).reports_dir
        for n in names:
            self.assertTrue(os.path.exists(os.path.join(child_dir, n)), n)

    def test_AC17_超期可售证据是STALE不是AVAILABLE(self):
        key = f"taobao:9000"
        self.fx.add_link_evidence(key, "VALID", days_ago=30)
        res = self.fx.derive("OFF_STALE")
        recs = {r["product_key"]: r for r in _records(res)}
        self.assertEqual(recs[key]["availability_status"], "STALE",
                         "30 天前的链接证据不能因为今天重算就变成在售")
        self.assertNotEqual(recs[key]["selection_status"], "SELECTED")

    def test_AC17_新鲜证据才可计入selected(self):
        key = "taobao:9001"
        self.fx.add_link_evidence(key, "VALID", days_ago=0.2)
        res = self.fx.derive("OFF_FRESH")
        recs = {r["product_key"]: r for r in _records(res)}
        self.assertEqual(recs[key]["availability_status"], "AVAILABLE")
        self.assertEqual(recs[key]["selection_status"], "SELECTED")

    def test_视觉分落记录且门槛可信(self):
        self.fx.make_all_selectable()
        res = self.fx.derive("OFF_VIS")
        recs = _records(res)
        sel = [r for r in recs if r["selection_status"] == "SELECTED"]
        self.assertTrue(sel)
        for r in sel:
            self.assertIsNotNone(r["visual_score"], "SELECTED 必须带视觉分，便于复核")
            self.assertGreaterEqual(r["visual_score"], config_v2.selection_min_visual())
            self.assertEqual(r["visual_source"], "MODEL")
        # 9 分款只能当研究候选
        low = [r for r in recs if r["product_key"] == "taobao:777"][0]
        self.assertTrue(low["is_research_candidate"])
        self.assertNotEqual(low["selection_status"], "SELECTED")

    def test_AC03_三层覆盖口径互不冒充(self):
        self.fx.make_all_selectable()
        res = self.fx.derive("OFF_TIERS")
        cov = res["coverage"]
        self.assertEqual(len(res["coverage"]["selected"]["depth"]), 52)
        # 研究候选不得计入 selected
        self.assertLessEqual(cov["selected"]["count"], cov["raw"]["count"])
        self.assertEqual(cov["purchase_ready"]["count"], 0,
                         "没有商品级货源时 purchase_ready 必须是 0")
        self.assertEqual(sum(cov["selected"]["depth_distribution"].values()), 52)
        self.assertEqual(sum(cov["purchase_ready"]["depth_distribution"].values()), 52)

    def test_AC30_未达标不写全品类选齐(self):
        self.fx.make_all_selectable()
        res = self.fx.derive("OFF_GOAL")
        self.assertFalse(res["goal"]["selection_goal_met"])
        md = _text(res["paths"]["report.md"])
        self.assertIn("仍待补齐", md)
        self.assertIn("全品类选齐 否", md)
        self.assertIn("OFFLINE_REASSESSMENT", md)  # 默认来源类型要标出

    def test_报告披露数据新鲜度(self):
        res = self.fx.derive("OFF_FRESHNESS")
        fr = res["freshness"]
        po = fr["product_observation"]
        self.assertEqual(fr["records"], po["fresh"] + po["stale_or_unknown"])
        self.assertGreater(fr["records"], 0)
        md = _text(res["paths"]["report.md"])
        self.assertIn("数据新鲜度", md)
        self.assertIn("商品观测", md)

    def test_缺口逐小类带已试词与下一动作(self):
        self.fx.make_all_selectable()
        res = self.fx.derive("OFF_GAPS")
        gaps = _json(res["paths"]["gaps.json"])
        # 52 个槽位只有 2 类达标 → 必有 50 条缺口
        self.assertEqual(gaps["gap_count"], 50)
        for g in gaps["gaps"]:
            self.assertTrue(g["next_action"])
            self.assertGreaterEqual(g["shortfall"], 1)


class T09Cli(unittest.TestCase):
    """子进程用例：**一律**给 ``--db-path`` 指临时库，不落主库。

    背景（2026-10-26 核查）：``report-v21`` 不给 ``--db-path`` 时
    ``Store(None)`` 落到 ``data/selection.db``，每跑一次就写一条快照。
    实测主库 ``v2_report_snapshots`` 已积了 **32 条同一个 ``NO_SUCH_BATCH_X``**
    （时间从 10-19 15:19 串到 10-25 19:10）—— 全是测试写的，不是业务数据。
    """

    LIVE_DB = os.path.join(BASE, "data", "selection.db")

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="t09cli_")
        self._live_before = self._live_snapshot_count()

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)
        # 守卫：本类任何用例把 --db-path 删掉，这里就会变红
        self.assertEqual(
            self._live_snapshot_count(), self._live_before,
            "测试写了主库 v2_report_snapshots —— 子进程缺 --db-path？")

    @staticmethod
    def _live_snapshot_count() -> int:
        """主库 ``v2_report_snapshots`` 行数（只读）；读不到返回 -1。"""
        if not os.path.isfile(T09Cli.LIVE_DB):
            return -1
        conn = sqlite3.connect(f"file:{T09Cli.LIVE_DB}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT COUNT(*) FROM v2_report_snapshots").fetchone()
        except sqlite3.Error:
            return -1
        finally:
            conn.close()
        return int(row[0] or 0)

    def test_子进程调用必须显式指定库(self):
        """静态守卫：本文件里执行 ``main.py`` 的子进程调用必须带 ``--db-path``。

        与 ``tearDown`` 的分工：tearDown 抓「已经写进去了」，这里抓「新写的用例
        又忘了传」，不必等到污染发生。
        """
        with open(os.path.abspath(__file__), encoding="utf-8") as fh:
            src = fh.read()
        calls = re.findall(r"subprocess\.run\(\s*\[(.*?)\]", src, re.S)
        business = [c for c in calls if "main.py" in c and "--help" not in c]
        self.assertGreaterEqual(
            len(business), 2, f"没解析到子进程调用，守卫本身可能失效：{calls!r}")
        for call in business:
            self.assertIn("--db-path", call,
                          f"子进程调用缺 --db-path，会写主库：{call[:160]!r}")

    def test_AC25_JSON模式失败仍是合法JSON且不含密钥(self):
        out = subprocess.run(
            [sys.executable, "main.py", "report-v21", "--batch-id", "NO_SUCH_BATCH_X",
             "--json",
             "--db-path", os.path.join(self._tmp, "isolated.db"),
             "--batches-root", os.path.join(self._tmp, "batches")],
            cwd=BASE, capture_output=True, text=True)
        # 数据缺失不一定失败；但无论成功失败，stdout 都必须是合法 JSON
        try:
            payload = json.loads(out.stdout.strip() or "null")
        except json.JSONDecodeError as exc:
            self.fail(f"stdout 不是合法 JSON: {exc}: {out.stdout[:200]!r}")
        self.assertIsInstance(payload, dict)
        # 退出码 1 = 不可恢复错误；2 = 部分完成（如目标未达标）；0 = 完成
        self.assertIn(out.returncode, (0, 1, 2))
        self.assertEqual(bool(payload.get("ok")), out.returncode != 1,
                         "ok 字段必须与退出码一致，不能让脚本读到「成功但失败」")
        if "error" in payload:
            self.assertFalse(payload["ok"])
        blob = (out.stdout + out.stderr).lower()
        for leak in ("api_key", "apikey", "authorization:", "bearer ", "secret"):
            self.assertNotIn(leak, blob, f"输出里出现疑似凭证字段: {leak}")

    def test_命令已注册且可枚举(self):
        out = subprocess.run([sys.executable, "main.py", "--help"], cwd=BASE,
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0)
        self.assertIn("report-v21", out.stdout)
        self.assertIn("reassess-v21", out.stdout)

    def test_AC28_仅fixture批次达标不影响真实批次(self):
        fx = _Fixture(n_subs_done=52)
        try:
            # 52 类各 3 件、全部带新鲜可售证据 → 只有这个测试批次能达标
            from v2.categories import load_registry
            reg = load_registry()
            for sub in reg.enabled_subcategory_ids():
                for k in range(3):
                    fx.add_link_evidence(f"taobao:{sub}{k}", "VALID", days_ago=0.5) \
                        if False else None
            fx.make_all_selectable()
            res = fx.derive("FIXTURE_52X3")
            self.assertTrue(res["goal"]["selection_goal_met"],
                            "52 类各 3 件应达标；未达标说明 fixture 或口径有问题")
            # 产物只落在临时根，真实 data/batches 下不应出现该批次
            self.assertFalse(os.path.exists(os.path.join(BASE, "data", "batches", "FIXTURE_52X3")))
        finally:
            fx.cleanup()

    def test_reassess_dryrun不写库(self):
        # reassess-v21 没有 --batches-root 参数，只能隔离库；父批次不存在时
        # 在写批次目录之前就以 rc=1 退出（下面断言的就是这一点）。
        out = subprocess.run([sys.executable, "main.py", "reassess-v21",
                              "--parent", "NO_SUCH_BATCH",
                              "--db-path", os.path.join(self._tmp, "isolated.db")],
                             cwd=BASE, capture_output=True, text=True)
        self.assertEqual(out.returncode, 1, "父批次不存在应返回 1，而不是假装成功")


if __name__ == "__main__":
    unittest.main()
