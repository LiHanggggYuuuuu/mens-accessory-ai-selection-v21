# -*- coding: utf-8 -*-
"""M3/M4 验收测试：T10-T16、T24-T30（PRD §16）。"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from v2 import batch as vb  # noqa: E402
from v2 import categories as cats  # noqa: E402
from v2 import migrate, opportunity, pricing, reports, scoring, visual  # noqa: E402
from v2.collectors import _slug  # noqa: E402
from v2.registry import load_sources  # noqa: E402
from v2.store import BatchDir, Store  # noqa: E402


def _cfg(**over):
    from v2 import config_v2
    c = config_v2.v2_config()
    c.update({"target_per_subcategory": 5, "base_sources": 1, "max_pages_per_query_source": 1,
              "page_size": 10, "total_request_budget": 50, "enrich_reserve": 5,
              "explore_budget_ratio": 0.0, "explore_directions": [], "max_retries": 0})
    c.update(over)
    return c


def _item(pid, name, price="199.0", category="", platform="taobao"):
    return {"source_platform": platform, "platform": platform,
            "platform_product_id": str(pid), "product_name": name, "price": price,
            "category": category,
            "product_url": f"https://item.taobao.com/item.htm?id={pid}",
            "image_url": f"https://img.example.com/{pid}.jpg"}


def _visual(score=16, style="嘻哈"):
    return {"status": "ok", "visual_score": score, "design_score": 7, "texture_score": 6,
            "size_score": 3, "style_tag": style}


class TestScoring(unittest.TestCase):
    """T10 / T11 / T12：评分区间与决策。"""

    def test_T10_缺失维不补默认分(self):
        res = scoring.assess(title="某戒指", visual=None, positive_rate=None,
                             negative_signals=[], competition_count=50, video_count=100,
                             trend_direction="UP", trend_keyword="戒指",
                             base_contribution_rate=0.35, gates_missing=["LINK_VALID"])
        self.assertIsNone(res.dims["visual"].score, "视觉未知不得补 0/8 分")
        self.assertIsNone(res.dims["reputation"].score)
        self.assertLess(res.score_lower, res.score_upper, "未知维应抬升上限")
        self.assertEqual(res.evidence_completeness, round((15 + 15 + 20 + 10) / 100, 4))
        self.assertEqual(res.decision, "VERIFY", "门槛未完成 → VERIFY（不是补默认分）")

    def test_T11_上下界与BUY_STRONG_BUY(self):
        # availability 必须显式给：默认 UNKNOWN 表示「没有有效证据」，
        # 不能靠 score 非空来冒充已知（PRD §9.3 的「有效证据」口径）。
        lo, up, comp = scoring.combine({
            "trend": scoring.DimensionScore("trend", 15, 15, scoring.AVAILABLE),
            "competition": scoring.DimensionScore("competition", 15, 15, scoring.AVAILABLE),
            "profit": scoring.DimensionScore("profit", 20, 20, scoring.AVAILABLE),
            "content": scoring.DimensionScore("content", 10, 10, scoring.AVAILABLE),
            "visual": scoring.DimensionScore("visual", 20, 20, scoring.AVAILABLE),
            "reputation": scoring.DimensionScore("reputation", None, 20, scoring.UNKNOWN),
        })
        self.assertEqual(lo, 80, "已知 5 维之和")
        self.assertEqual(up, 100, "未知口碑维全权重抬升上限")
        self.assertEqual(comp, 0.8)
        d1, _ = scoring.decide(lower=65, upper=65, missing_gates=[], hard_rejects=[],
                               cfg={"score_threshold": 65, "score_strong": 80})
        d2, _ = scoring.decide(lower=80, upper=80, missing_gates=[], hard_rejects=[],
                               cfg={"score_threshold": 65, "score_strong": 80})
        self.assertEqual(d1, "BUY")
        self.assertEqual(d2, "STRONG_BUY")
        # 过期/冲突证据不得把下限抬高（否则等于用失效证据下结论）
        lo3, up3, comp3 = scoring.combine({
            "trend": scoring.DimensionScore("trend", 15, 15, scoring.AVAILABLE),
            "visual": scoring.DimensionScore("visual", 18, 20, scoring.STALE),
        })
        self.assertEqual(lo3, 15, "STALE 证据不计入 earned")
        self.assertEqual(up3, 35)
        self.assertEqual(comp3, 0.15)
        # 边界不越界
        lo2, up2, _ = scoring.combine({
            "trend": scoring.DimensionScore("trend", 200, 15, scoring.AVAILABLE)})
        self.assertLessEqual(up2, 100)
        self.assertGreaterEqual(lo2, 0)

    def test_T12_上限不足与低利润硬拒(self):
        d, reason = scoring.decide(lower=40, upper=60, missing_gates=[], hard_rejects=[],
                                   cfg={"score_threshold": 65, "score_strong": 80})
        self.assertEqual(d, "PASS")
        self.assertIn("上限", reason)
        hard = scoring.hard_rejects_for(category_blocked=False, link_state="VALID",
                                        audience_mismatch=False,
                                        contribution_verdict=pricing.VERDICT_HARD_REJECT)
        self.assertIn("基础贡献率 < 10%", hard[0])
        d2, _ = scoring.decide(lower=90, upper=95, missing_gates=[], hard_rejects=hard,
                               cfg={"score_threshold": 65, "score_strong": 80})
        self.assertEqual(d2, "PASS", "硬性不符合优先于分数")
        # 未知利润 ≠ 低利润
        unknown = scoring.score_profit(None)
        self.assertIsNone(unknown.score)
        self.assertEqual(unknown.availability, "UNKNOWN")

    def test_T17_方案A_市场维缺失时的个体证据BUY口径(self):
        """方案A（2026-10-18 店主拍板）：门禁全过 + 市场三维全未知 +
        贡献率≥10% + 视觉≥buy_min_visual → BUY；任一条件不满足仍 VERIFY。"""
        cfg = {"score_threshold": 65, "score_strong": 80, "buy_min_visual": 12}
        dims_ok = {
            "trend": scoring.score_trend(None, ""),
            "competition": scoring.score_competition(None),
            "content": scoring.score_content(None),
            "profit": scoring.score_profit(0.15),          # 贡献率15% → 10分
            "visual": scoring.DimensionScore("visual", 12, 20, scoring.AVAILABLE),
            "reputation": scoring.score_reputation(None, None),
        }
        d, reason = scoring.decide(lower=22, upper=100, missing_gates=[],
                                   hard_rejects=[], cfg=cfg, dims=dims_ok)
        self.assertEqual(d, "BUY", "方案A：个体证据达标即 BUY")
        self.assertIn("方案A", reason)
        # 视觉不达标 → 仍 VERIFY
        dims_low = dict(dims_ok)
        dims_low["visual"] = scoring.DimensionScore("visual", 11, 20, scoring.AVAILABLE)
        d2, _ = scoring.decide(lower=21, upper=100, missing_gates=[],
                               hard_rejects=[], cfg=cfg, dims=dims_low)
        self.assertEqual(d2, "VERIFY", "视觉 < buy_min_visual 不放水")
        # 利润未知 → 仍 VERIFY（≥10% 硬线靠硬拒兜底，但方案A要求利润有有效分）
        dims_nop = dict(dims_ok)
        dims_nop["profit"] = scoring.score_profit(None)
        d3, _ = scoring.decide(lower=12, upper=100, missing_gates=[],
                               hard_rejects=[], cfg=cfg, dims=dims_nop)
        self.assertEqual(d3, "VERIFY", "利润维无有效分不适用方案A")
        # 市场维有数据（非未知）→ 回到纯阈值口径，方案A不触发
        dims_mkt = dict(dims_ok)
        dims_mkt["trend"] = scoring.score_trend("UP", "x")
        d4, _ = scoring.decide(lower=30, upper=100, missing_gates=[],
                               hard_rejects=[], cfg=cfg, dims=dims_mkt)
        self.assertEqual(d4, "VERIFY", "市场维有数据时走原口径")
        # 配置关闭（buy_min_visual=None）→ 不触发
        d5, _ = scoring.decide(lower=22, upper=100, missing_gates=[],
                               hard_rejects=[], cfg={"score_threshold": 65},
                               dims=dims_ok)
        self.assertEqual(d5, "VERIFY")
        # 门禁未完成 → 永远先 VERIFY
        d6, _ = scoring.decide(lower=22, upper=100, missing_gates=["LINK_VALID"],
                               hard_rejects=[], cfg=cfg, dims=dims_ok)
        self.assertEqual(d6, "VERIFY")


class TestPricing(unittest.TestCase):
    """T13 / T14：货源匹配与贡献率口径。"""

    def test_T13_品类参考价不得算商品级利润(self):
        r = pricing.compute_contribution(price_low="199", cost_low="50",
                                        match_level=pricing.MATCH_CATEGORY_REFERENCE,
                                        currency="CNY", cost_currency="CNY",
                                        cfg={"platform_fee_rate": 0.05, "shipping_cost": 3})
        self.assertFalse(r.product_grade)
        self.assertIsNone(r.base_rate)
        self.assertEqual(r.unknown_reason, "MATCH_LEVEL_NOT_PRODUCT_GRADE")
        usable, why = pricing.is_usable_for_product_margin(
            {"match_level": "CATEGORY_REFERENCE", "captured_at": "2026-10-11T00:00:00+08:00"})
        self.assertFalse(usable)
        self.assertEqual(why, "MATCH_LEVEL_NOT_PRODUCT_GRADE")

    def test_T14_区间报价取保守情景(self):
        cfg = {"platform_fee_rate": 0.05, "shipping_cost": 3, "packaging_cost": 1,
               "inbound_freight_share": 1}
        r = pricing.compute_contribution(price_low="100", price_high="200",
                                        cost_low="30", cost_high="50",
                                        match_level=pricing.MATCH_EXACT_SKU,
                                        currency="CNY", cost_currency="CNY", cfg=cfg)
        self.assertTrue(r.product_grade)
        self.assertIsNotNone(r.conservative_base_rate)
        self.assertIsNotNone(r.optimistic_base_rate)
        self.assertLess(r.conservative_base_rate, r.optimistic_base_rate,
                        "保守情景必须不高于乐观情景")
        # 保守：(100-50-5-5)/100 = 0.40
        self.assertAlmostEqual(r.conservative_base_rate, 0.40, places=3)
        # 情景贡献率 ≤ 基础贡献率
        self.assertLessEqual(r.scenario_rate, r.base_rate)
        # 币种不明 → 未知，不默认换算
        r2 = pricing.compute_contribution(price_low="100", cost_low="30",
                                         match_level=pricing.MATCH_EXACT_SKU,
                                         currency=None, cost_currency="CNY", cfg=cfg)
        self.assertIsNone(r2.base_rate)
        self.assertEqual(r2.unknown_reason, "CURRENCY_UNKNOWN")

    def test_T14_报价过期不可用(self):
        usable, why = pricing.is_usable_for_product_margin(
            {"match_level": "EXACT_SKU", "captured_at": "2020-01-01T00:00:00+08:00"}, valid_days=7)
        self.assertFalse(usable)
        self.assertEqual(why, "OFFER_EXPIRED")


class TestOpportunity(unittest.TestCase):
    """T15 / T16：机会含义修正。"""

    def test_T15_供给5_12_30_50不再全部100(self):
        recs = [{"subcategory_id": f"c{s}", "observed_supply_count": s, "growth": None,
                 "growth_reason": "NO_BASELINE"} for s in (5, 12, 30, 50)]
        out = opportunity.rank_opportunities(recs)
        for item in out["items"]:
            self.assertIsNone(item["opportunity_score"] or None,
                              "无依据不得给出机会分")
            self.assertNotEqual(item["ranking_basis"], "蓝海")
        self.assertEqual(len(out["groups"][opportunity.GROUP_RESEARCH]), 4,
                         "无增长无内容证据 → 待研究，不给蓝海结论")
        self.assertTrue(out["ranking_basis"])

    def test_T16_不可比与零基线(self):
        prev = {"source_id": "shopme", "plan_version": "v1", "metric": "supply",
                "window_days": 7, "coverage": 0.8, "observed_supply_count": 10}
        cur = dict(prev, window_days=30, observed_supply_count=20)
        g = opportunity.compute_growth(prev, cur)
        self.assertIsNone(g["growth"])
        self.assertEqual(g["reason"], opportunity.GROWTH_NOT_COMPARABLE)
        prev0 = dict(prev, observed_supply_count=0)
        g2 = opportunity.compute_growth(prev0, prev)
        self.assertIsNone(g2["growth"])
        self.assertEqual(g2["reason"], opportunity.GROWTH_NO_BASELINE)
        self.assertIn("新增", g2["note"])
        # 同口径可比
        g3 = opportunity.compute_growth(prev, dict(prev, observed_supply_count=15))
        self.assertEqual(g3["growth"], 0.5)

    def test_命名不得改名(self):
        self.assertEqual(opportunity.observed_supply_count({"supply_count": 7}), 7)
        out = opportunity.rank_opportunities([{"subcategory_id": "耳夹",
                                               "observed_supply_count": 7}])
        self.assertIn("非市场供给总数", out["metrics"]["observed_supply_count"])


class TestVisualBudget(unittest.TestCase):
    """T24 / T25：视觉预算与缓存。"""

    def _groups(self, n, subs):
        out = []
        for i in range(n):
            sub = subs[i % len(subs)]
            out.append({"product_key": f"taobao:{i}", "primary_subcategory_id": sub,
                        "observations": [{"image_urls": [f"https://img/{i}.jpg"]}]})
        return out

    def test_T24_70件预算60公平选取(self):
        groups = self._groups(70, ["耳夹", "袖扣", "戒指"])
        plan = visual.plan_visual(groups, limit=60, cache={})
        self.assertEqual(len(plan.selected), 60)
        self.assertEqual(len(plan.deferred), 10)
        self.assertTrue(all(r == "BUDGET_EXCEEDED" for _k, r in plan.deferred))
        picked = [k for k, _ in plan.selected]
        self.assertTrue(any(int(k.split(":")[1]) >= 15 for k in picked),
                        "不得隐式只取前 15 件")
        # 公平性：三个小类都被覆盖
        subs = {g["primary_subcategory_id"] for g in groups
                if g["product_key"] in picked}
        self.assertEqual(len(subs), 3)

    def test_T24_无图显式标记未评估(self):
        groups = [{"product_key": "taobao:1", "primary_subcategory_id": "耳夹",
                   "observations": [{"image_urls": []}]}]
        plan = visual.plan_visual(groups, limit=10, cache={})
        self.assertEqual(plan.selected, [])
        self.assertEqual(plan.deferred[0][1], "NO_IMAGE")

    def test_T25_版本变化缓存失效且旧证据可追溯(self):
        cache = {}
        visual.store_result(cache, "https://img/1.jpg", "m1", "p1", {"visual_score": 16})
        self.assertIsNotNone(visual.lookup(cache, "https://img/1.jpg", "m1", "p1"))
        self.assertIsNone(visual.lookup(cache, "https://img/1.jpg", "m2", "p1"),
                          "模型版本变化 → 缓存失效")
        self.assertTrue(visual.version_changed(cache, "https://img/1.jpg", "m1", "p1", "m2", "p1"))
        self.assertIsNotNone(visual.lookup(cache, "https://img/1.jpg", "m1", "p1"),
                             "旧版本证据仍可追溯")
        # 命中缓存的商品不计入预算
        groups = [{"product_key": "taobao:1", "primary_subcategory_id": "耳夹",
                   "observations": [{"image_urls": ["https://img/1.jpg"]}]}]
        plan = visual.plan_visual(groups, limit=1, cache=cache, model_version="m1",
                                  prompt_version="p1")
        self.assertEqual(len(plan.cached_hits), 1)
        self.assertEqual(len(plan.selected), 0)


class TestReportsAndMigrate(unittest.TestCase):
    """T26-T30。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="v2m4_")
        self.db = os.path.join(self.tmp, "t.db")
        self.batches_root = os.path.join(self.tmp, "batches")
        self.fixture_dir = os.path.join(self.tmp, "fixtures")
        os.makedirs(self.batches_root, exist_ok=True)
        self.store = Store(self.db)
        self.reg = cats.load_registry()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_batch(self, batch_id, subs=("耳夹",), n=2, cfg=None):
        for s in subs:
            items = [_item(1000 + i, f"{s}款{i}", category=s) for i in range(n)]
            d = os.path.join(self.fixture_dir, "shopme")
            os.makedirs(d, exist_ok=True)
            key = _slug(f"{s}||10")
            with open(os.path.join(d, f"search__{key}__p1.json"), "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False)
        cfg = cfg or _cfg()
        vb.plan_batch(batch_id, store=self.store, cfg=cfg, reg=self.reg, categories=list(subs),
                      sources=load_sources(), batches_root=self.batches_root)
        vb.collect(batch_id, store=self.store, cfg=cfg, reg=self.reg,
                   fixture_dir=self.fixture_dir, sources=load_sources(),
                   time_limit_seconds=60, batches_root=self.batches_root)
        return cfg

    def test_T26_无推荐也生成待验证与缺口报告(self):
        cfg = self._run_batch("RPT001")
        out = vb.analyze("RPT001", store=self.store, reg=self.reg, cfg=cfg,
                         batches_root=self.batches_root)
        for name in ("recommended.md", "verification.md", "coverage.md",
                     "summary.json", "report_snapshot.json"):
            self.assertTrue(os.path.exists(out["paths"][name]), name)
        self.assertEqual(out["counts"]["recommended"], 0, "门槛不足不应有正式推荐")
        self.assertFalse(out["gate_passed"], "缺大类覆盖 → 门禁未过")
        with open(out["paths"]["recommended.md"], encoding="utf-8") as f:
            text = f.read()
        self.assertIn("草稿", text)
        self.assertIn("门禁未通过", text)
        with open(out["paths"]["coverage.md"], encoding="utf-8") as f:
            self.assertIn("缺口", f.read())
        # 完整 JSON 不做 Top15 截断
        with open(out["paths"]["summary.json"], encoding="utf-8") as f:
            full = json.load(f)
        self.assertEqual(len(full["products"]), out["counts"]["total"])

    def test_T27_重评不改历史快照编号(self):
        cfg = self._run_batch("RPT002")
        first = vb.analyze("RPT002", store=self.store, reg=self.reg, cfg=cfg,
                           batches_root=self.batches_root)
        snap1 = self.store.get_report_snapshot(first["report_id"])
        self.assertTrue(snap1["payload"]["mapping"])
        # 新增商品后重跑
        with open(os.path.join(self.fixture_dir, "shopme",
                               f"search__{_slug('耳夹||10')}__p1.json"), encoding="utf-8") as f:
            items = json.load(f)
        items.append(_item(9999, "耳夹新款", category="耳夹"))
        with open(os.path.join(self.fixture_dir, "shopme",
                               f"search__{_slug('耳夹||10')}__p1.json"), "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
        second = vb.analyze("RPT002", store=self.store, reg=self.reg, cfg=cfg,
                            batches_root=self.batches_root)
        snap2 = self.store.get_report_snapshot(second["report_id"])
        self.assertNotEqual(snap1["report_id"], snap2["report_id"])
        old = self.store.get_report_snapshot(first["report_id"])
        self.assertEqual(old["payload"]["mapping"], snap1["payload"]["mapping"],
                         "历史报告编号映射不得被重评改写")

    def test_T28_上轮豁免不得自动继承(self):
        cfg = self._run_batch("RPT003")
        out = vb.analyze("RPT003", store=self.store, reg=self.reg, cfg=cfg,
                         batches_root=self.batches_root)
        self.assertFalse(out["gate_passed"])
        # 2026-10-19：门禁只看「选款覆盖」selection，不再认原始采集的顶层 uncovered_majors
        cvg = {"selection": {"uncovered_majors": ["头饰", "耳饰"]}}
        ok0, _ = reports.check_formal_gate({"uncovered_majors": ["头饰", "耳饰"]},
                                           [], "RPT003")
        self.assertFalse(ok0, "缺 selection 的旧口径必须按不通过处理（不得悄悄放行）")
        stale = [{"batch_id": "OLD_BATCH", "major_id": "头饰", "reason": "上轮原因",
                  "confirmed_by": "店主", "confirmed_at": "2026-10-01T10:00:00+08:00"}]
        ok, reasons = reports.check_formal_gate(cvg, stale, "RPT003")
        self.assertFalse(ok, "上轮豁免不得继承")
        both = stale + [{"batch_id": "RPT003", "major_id": "头饰", "reason": "真实供给不足",
                         "confirmed_by": "店主", "confirmed_at": "2026-10-11T10:00:00+08:00"}]
        ok2, reasons2 = reports.check_formal_gate(cvg, both, "RPT003")
        self.assertFalse(ok2, "仍有未豁免大类")
        both.append({"batch_id": "RPT003", "major_id": "耳饰", "reason": "真实供给不足",
                     "confirmed_by": "店主", "confirmed_at": "2026-10-11T10:00:00+08:00"})
        ok3, _ = reports.check_formal_gate(cvg, both, "RPT003")
        self.assertTrue(ok3, "本轮全部豁免后可过门禁")
        # 缺确认记录不得算豁免
        bad = [{"batch_id": "RPT003", "major_id": "头饰"}, {"batch_id": "RPT003", "major_id": "耳饰"}]
        ok4, _ = reports.check_formal_gate(cvg, bad, "RPT003")
        self.assertFalse(ok4, "豁免必须绑定理由与确认记录")

    def _legacy_db(self, path):
        schema = os.path.join(BASE_DIR, "db", "schema.sql")
        conn = sqlite3.connect(path)
        try:
            with open(schema, "r", encoding="utf-8") as f:
                conn.executescript(f.read())
            with conn:
                for i in range(3):
                    conn.execute("INSERT INTO products (id, batch_id, product_name, product_url, "
                                 "source_platform, status, total_score, recommendation) "
                                 "VALUES (?,?,?,?,?,?,?,?)",
                                 (f"p{i}", "W20260917", "同名商品" if i < 2 else f"商品{i}",
                                  f"https://item.taobao.com/item.htm?id={i}" if i != 2 else None,
                                  "淘宝", "FULLY_APPROVED", 88, "BUY"))
                conn.execute("INSERT INTO review_logs (id, batch_id, product_id, action, "
                             "user_comment) VALUES (?,?,?,?,?)",
                             ("log1", "W20260917", "p0", "CROSS_PLATFORM_APPROVED", "通过"))
        finally:
            conn.close()

    def test_T29_迁移两次幂等且保留ID与审核日志(self):
        db = os.path.join(self.tmp, "legacy.db")
        self._legacy_db(db)
        dry = migrate.dry_run(db)
        self.assertIn("v2_products", dry["new_tables"])
        self.assertEqual(dry["legacy"]["total"], 3)
        self.assertEqual(dry["legacy"]["unresolvable"], 1, "无 ID 无 URL 应记为不可解析")
        r1 = migrate.apply(db, backup_dir=os.path.join(self.tmp, "bk"))
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["product_key_filled"], 2)
        self.assertEqual(r1["legacy_marked"], 1)
        conn = sqlite3.connect(db)
        try:
            ids = [r[0] for r in conn.execute("SELECT id FROM products ORDER BY id").fetchall()]
            statuses = [r[0] for r in conn.execute("SELECT status FROM products").fetchall()]
            logs = conn.execute("SELECT COUNT(*) FROM review_logs").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(ids, ["p0", "p1", "p2"])
        self.assertEqual(set(statuses), {"FULLY_APPROVED"})
        self.assertEqual(logs, 1)
        r2 = migrate.apply(db, do_backup=False)
        self.assertEqual(r2["product_key_filled"], 0, "二次迁移不得重复回填")
        self.assertEqual(r2["legacy_marked"], 0)
        self.assertTrue(r2["idempotent_check"]["stable"])
        v = migrate.verify(db)
        self.assertEqual(v["integrity_check"], "ok")
        self.assertEqual(v["legacy_records"], 1)
        self.assertEqual(v["orphan_review_logs"], 0)

    def test_T30_迁移中断可恢复与回滚说明(self):
        db = os.path.join(self.tmp, "legacy2.db")
        self._legacy_db(db)
        bk = migrate.backup(db, os.path.join(self.tmp, "bk2"))
        self.assertEqual(bk["integrity_check"], "ok")

        # 断点演练：让身份解析在 product_key 回填阶段抛错，模拟迁移中途中断
        # （注意：不能用 `with conn:` + DDL 来模拟——Python 3.6+ 的 DDL 走 autocommit，
        #   那样回滚不掉，测的是 sqlite 而非本项目迁移逻辑）
        with mock.patch.object(migrate, "_legacy_scan",
                               return_value={"total": 3, "resolvable": 2, "unresolvable": 1,
                                             "samples": [], "columns": []}), \
                mock.patch.object(migrate, "product_key",
                                  side_effect=RuntimeError("模拟中断：回填阶段异常")):
            with self.assertRaises(RuntimeError):
                migrate.apply(db, do_backup=False)

        # 1) 库仍完整可用，旧行 / 状态 / 审核日志不丢，且无半成品回填
        v = migrate.verify(db)
        self.assertEqual(v["integrity_check"], "ok")
        conn = sqlite3.connect(db)
        try:
            ids = [r[0] for r in conn.execute("SELECT id FROM products ORDER BY id").fetchall()]
            statuses = [r[0] for r in conn.execute("SELECT status FROM products").fetchall()]
            logs = conn.execute("SELECT COUNT(*) FROM review_logs").fetchone()[0]
            keys = conn.execute("SELECT COUNT(*) FROM products WHERE product_key IS NOT NULL "
                                "AND product_key<>''").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(ids, ["p0", "p1", "p2"], "中断不得丢行")
        self.assertEqual(set(statuses), {"FULLY_APPROVED"})
        self.assertEqual(logs, 1, "审核日志不得丢")
        self.assertEqual(keys, 0, "中断事务不得留下半成品回填")

        # 2) 重跑迁移即可续跑完成（幂等且可恢复）
        r = migrate.apply(db, do_backup=False)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["product_key_filled"], 2)
        self.assertEqual(migrate.verify(db)["legacy_records"], 1)

        # 3) 恢复备份演练
        restore = os.path.join(self.tmp, "restored.db")
        shutil.copy2(bk["backup_path"], restore)
        conn = sqlite3.connect(restore)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM review_logs").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()

        # 4) 切回 legacy 的指引存在
        self.assertIn("pipeline=legacy", migrate.rollback_instructions()["preferred"])


if __name__ == "__main__":
    unittest.main()
