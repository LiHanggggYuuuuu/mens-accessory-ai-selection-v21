# -*- coding: utf-8 -*-
"""M3 验收测试：补漏与补证据（PRD §15 M3、§16 T13/T14/T24/T25 的端到端部分）。

覆盖三条链路：链接核验 / 视觉评估 / 货源报价，以及「缺证据不得伪装成有证据」
这一贯穿性纪律。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from v2 import batch as vb  # noqa: E402
from v2 import categories as cats  # noqa: E402
from v2 import enrich  # noqa: E402
from v2 import links as links_mod  # noqa: E402
from v2 import scoring, visual  # noqa: E402
from v2.collectors import _slug  # noqa: E402
from v2.registry import load_sources  # noqa: E402
from v2.store import Store  # noqa: E402


def _cfg(**over):
    from v2 import config_v2
    c = config_v2.v2_config()
    c.update({"target_per_subcategory": 5, "base_sources": 1, "max_pages_per_query_source": 1,
              "page_size": 10, "total_request_budget": 50, "enrich_reserve": 5,
              "explore_budget_ratio": 0.0, "explore_directions": [], "max_retries": 0})
    c.update(over)
    return c


def _item(pid, name, price="199.0", category=""):
    return {"source_platform": "taobao", "platform": "taobao",
            "platform_product_id": str(pid), "product_name": name, "price": price,
            "category": category,
            "product_url": f"https://item.taobao.com/item.htm?id={pid}",
            "image_url": f"https://img.example.com/{pid}.jpg"}


_DEFAULT_URL = object()


def _group(pid, sub, *, url=_DEFAULT_URL, image=None, extras=None):
    if url is _DEFAULT_URL:
        url = f"https://item.taobao.com/item.htm?id={pid}"
    imgs = [image] if image else [f"https://img/{pid}.jpg"]
    return {"product_key": f"taobao:{pid}", "identity_method": "platform_id",
            "platform": "taobao", "platform_product_id": str(pid), "title": f"{sub}款{pid}",
            "primary_subcategory_id": sub, "classification_status": "CONFIRMED",
            "observations": [{"product_url": url, "image_urls": imgs,
                              "extras": extras or {}}]}


class TestLinkEnrichment(unittest.TestCase):
    """链接核验：未核验 ≠ 已核验通过。"""

    def test_未注入核验器_一律UNVERIFIED(self):
        gs = [_group(1, "耳夹"), _group(2, "耳夹", url=None)]
        res = enrich.enrich_links("B1", gs, store=None, live=False)
        self.assertEqual(set(res["link_map"].values()), {enrich.UNVERIFIED})
        self.assertEqual(res["checked"], 0)
        self.assertEqual(res["unverified"], 2)
        self.assertTrue(res["notes"], "必须明说未做真实核验")
        self.assertNotIn("VALID", res["states"], "未核验不得写成 VALID")

    def test_注入核验器_按四态记录且未核验仍保留(self):
        seen = []

        def fake_checker(url, allow_domains=None):
            seen.append(url)
            state = links_mod.VALID if "id=1" in url else links_mod.INVALID
            return links_mod.LinkResult(state, status=200, reason=f"stub {state}")

        gs = [_group(1, "耳夹"), _group(2, "耳夹"), _group(3, "耳夹", url=None)]
        res = enrich.enrich_links("B1", gs, store=None, checker=fake_checker)
        self.assertEqual(res["states"].get(links_mod.VALID), 1)
        self.assertEqual(res["states"].get(links_mod.INVALID), 1)
        self.assertEqual(res["states"].get(enrich.UNVERIFIED), 1, "无链接者不得被算成已核验")
        self.assertEqual(len(seen), 2)

    def test_核验上限外的商品明确标记而非静默丢弃(self):
        def fake_checker(url, allow_domains=None):
            return links_mod.LinkResult(links_mod.VALID, status=200, reason="stub")

        gs = [_group(i, "耳夹") for i in range(1, 6)]
        res = enrich.enrich_links("B1", gs, store=None, checker=fake_checker, max_checks=2)
        self.assertEqual(res["checked"], 2)
        self.assertEqual(res["unverified"], 3)
        self.assertEqual(len(res["link_map"]), 5, "所有商品都必须有链接态，不得丢件")

    def test_证据落库且带时点(self):
        tmp = tempfile.mkdtemp(prefix="v2m3_")
        try:
            store = Store(os.path.join(tmp, "t.db"))
            res = enrich.enrich_links("B1", [_group(1, "耳夹")], store=store, live=False)
            ev = store.list_evidence("B1")
            self.assertEqual(res["evidence"], 1)
            self.assertEqual(len(ev), 1)
            self.assertEqual(ev[0]["field"], "link_state")
            self.assertTrue(ev[0]["captured_at"], "证据必须带捕获时点")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestVisualEnrichment(unittest.TestCase):
    """视觉评估：公平预算、显式未评估、缓存不重复计费。"""

    def test_未启用评估器_视觉保持未知且不补分(self):
        gs = [_group(i, "耳夹") for i in range(1, 4)]
        res = enrich.enrich_visual("B1", gs, store=None, live=False)
        self.assertEqual(res["assessed"], 0)
        for m in res["visual_map"].values():
            self.assertEqual(m["status"], "missing")
        d = scoring.score_visual(res["visual_map"]["taobao:1"])
        self.assertIsNone(d.score, "未评估 → score=None，不得补 0/默认分")
        self.assertEqual(d.availability, "UNKNOWN")

    def test_注入评估器_公平预算且超预算显式列出(self):
        gs = [_group(i, sub) for i, sub in
              enumerate(["耳夹"] * 20 + ["袖扣"] * 20 + ["戒指"] * 20, start=1)]
        calls = []

        def fake_assess(url):
            calls.append(url)
            return {"status": "ok", "visual_score": 16, "design_score": 8,
                    "texture_score": 4, "size_score": 4, "style_tag": "嘻哈"}

        res = enrich.enrich_visual("B1", gs, store=None, assess_fn=fake_assess, budget=30)
        self.assertEqual(res["assessed"], 30)
        self.assertEqual(len(calls), 30)
        self.assertEqual(len(res["deferred"]), 30)
        self.assertTrue(all(d["reason"] == "BUDGET_EXCEEDED" for d in res["deferred"]))
        picked = list(res["visual_map"])
        # 公平性：三个小类都必须被评估到（不能只吃前 N 件）
        got = {g["primary_subcategory_id"] for g in gs if g["product_key"] in picked}
        self.assertEqual(got, {"耳夹", "袖扣", "戒指"}, "三小类都应入选")
        self.assertTrue(any(int(k.split(":")[1]) > 15 for k in picked), "不得隐式只取前 15 件")

    def test_无图显式标记且不消耗预算(self):
        gs = [_group(1, "耳夹", image=None), _group(2, "耳夹")]
        gs[0]["observations"][0]["image_urls"] = []
        calls = []
        res = enrich.enrich_visual("B1", gs, store=None,
                                   assess_fn=lambda u: calls.append(u) or {"status": "ok"}, budget=1)
        self.assertEqual(len(calls), 1, "只有有图的那件消耗预算")
        self.assertEqual([d["reason"] for d in res["deferred"]], ["NO_IMAGE"])

    def test_缓存命中不重复调用且版本变化失效(self):
        tmp = tempfile.mkdtemp(prefix="v2m3v_")
        try:
            cache_path = os.path.join(tmp, "vcache.json")
            gs = [_group(1, "耳夹", image="https://img/a.jpg")]
            calls = []
            r1 = enrich.enrich_visual("B1", gs, store=None, cache_path=cache_path,
                                      assess_fn=lambda u: calls.append(u) or
                                      {"status": "ok", "visual_score": 12}, budget=5)
            self.assertEqual(r1["assessed"], 1)
            r2 = enrich.enrich_visual("B1", gs, store=None, cache_path=cache_path,
                                      assess_fn=lambda u: calls.append(u) or
                                      {"status": "ok", "visual_score": 12}, budget=5)
            self.assertEqual(len(calls), 1, "命中缓存不得再次调用模型")
            self.assertEqual(r2["cached"], 1)
            self.assertEqual(r2["visual_map"]["taobao:1"]["visual_score"], 12)
            # 模型版本变化 → 缓存失效 → 重新评估
            r3 = enrich.enrich_visual("B1", gs, store=None, cache_path=cache_path,
                                      model_version="qwen-vl-v2",
                                      assess_fn=lambda u: calls.append(u) or
                                      {"status": "ok", "visual_score": 18}, budget=5)
            self.assertEqual(len(calls), 2)
            self.assertEqual(r3["visual_map"]["taobao:1"]["visual_score"], 18)
            entries = visual.load_cache(cache_path)
            versions = {e["model_version"] for e in entries.values()}
            self.assertEqual(versions, {"qwen-vl-default", "qwen-vl-v2"},
                             "旧版本证据仍可追溯（不删除）")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_评估器抛错不中断整批(self):
        gs = [_group(i, "耳夹") for i in range(1, 4)]

        def boom(url):
            if "id=2" in url or ":2" in url or url.endswith("2.jpg"):
                raise RuntimeError("模型挂了")
            return {"status": "ok", "visual_score": 10}

        res = enrich.enrich_visual("B1", gs, store=None, assess_fn=boom, budget=5)
        self.assertEqual(res["assessed"], 2)
        self.assertEqual(res["failed"], 1)
        self.assertIn("RuntimeError", res["visual_map"]["taobao:2"]["reason"])


class TestOffers(unittest.TestCase):
    """货源报价：匹配级别只按已有证据定，不向上取证。"""

    def setUp(self):
        self.reg = cats.load_registry()

    def test_无身份条目只能是品类参考(self):
        offers, rejected = enrich.offers_from_rows(
            [{"category": "耳夹", "price": "8.5", "platform": "1688"}],
            source_id="alibaba_1688", default_platform="1688", reg=self.reg)
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].match_level, "CATEGORY_REFERENCE")
        self.assertIsNone(offers[0].product_key)
        self.assertEqual(offers[0].subcategory_id, "耳夹")
        self.assertEqual(rejected, [])

    def test_有SKU有身份才是EXACT_SKU(self):
        offers, _ = enrich.offers_from_rows(
            [{"platform_product_id": "1", "platform": "taobao", "sku": "S-17",
              "price": "20", "category": "耳夹"}],
            source_id="manual_import", reg=self.reg)
        self.assertEqual(offers[0].match_level, "EXACT_SKU")
        self.assertTrue(offers[0].product_key)

    def test_无身份无品类被隔离不静默丢弃(self):
        offers, rejected = enrich.offers_from_rows(
            [{"price": "9"}, {"category": "耳夹", "price": "8"}],
            source_id="manual_import", reg=self.reg)
        self.assertEqual(len(offers), 1)
        self.assertEqual(rejected[0]["reason"], "NO_IDENTITY_AND_NO_CATEGORY")

    def test_非法价格被隔离(self):
        offers, rejected = enrich.offers_from_rows(
            [{"category": "耳夹", "price": "abc"}], source_id="s", reg=self.reg)
        self.assertEqual(offers, [])
        self.assertIn("INVALID_PRICE", [r["reason"] for r in rejected])

    def test_offer_key确定性(self):
        rows = [{"platform_product_id": "1", "platform": "taobao", "sku": "S",
                 "price": "20", "category": "耳夹"}]
        a, _ = enrich.offers_from_rows(rows, source_id="m", reg=self.reg)
        b, _ = enrich.offers_from_rows(rows, source_id="m", reg=self.reg)
        self.assertEqual(a[0].offer_key, b[0].offer_key, "同一报价必须得到同一 key")

    def test_货源来源条目最高只能到品类参考(self):
        rows = enrich.offers_from_source_items(
            [{"product_url": "https://detail.1688.com/offer/1.html", "num_iid": "1",
              "price": "6.5"}], source_id="alibaba_1688", platform="1688",
            reg=self.reg, category_hint="戒指")
        self.assertEqual(rows[0]["match_level"], "CATEGORY_REFERENCE")


class TestQualityFacts(unittest.TestCase):
    """口碑/内容证据：商品级优先，品类级兜底且必须标记范围。"""

    def setUp(self):
        self.reg = cats.load_registry()

    def test_品类级口碑带scope标记(self):
        res = enrich.import_quality("B1", store=None,
                                    rows=[{"subcategory_id": "耳夹", "positive_rate": 0.88,
                                           "negative_signals": ["易掉色"]}], reg=self.reg)
        self.assertEqual(res["quality_map"]["sub::耳夹"]["reputation_scope"], "category")
        d = scoring.score_reputation(0.88, ["易掉色"])
        self.assertEqual(d.score, 14, "好评率 88% → 16 分，减 1 个负面信号 × 2 = 14")

    def test_商品级覆盖品类级(self):
        res = enrich.import_quality("B1", store=None, rows=[
            {"subcategory_id": "耳夹", "positive_rate": 0.7},
            {"product_key": "taobao:9", "positive_rate": 0.95}], reg=self.reg)
        self.assertEqual(res["quality_map"]["taobao:9"]["positive_rate"], 0.95)
        self.assertEqual(res["quality_map"]["taobao:9"]["reputation_scope"], "product")

    def test_无身份行被隔离(self):
        res = enrich.import_quality("B1", store=None, rows=[{"positive_rate": 0.9}], reg=self.reg)
        self.assertEqual(res["rejected"], 1)
        self.assertEqual(res["quality_map"], {})


class TestEnrichEndToEnd(unittest.TestCase):
    """走完整链路：采集 → 补证据 → 评分，验证利润维是否真的从无到有。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="v2m3e_")
        self.store = Store(os.path.join(self.tmp, "t.db"))
        self.batches_root = os.path.join(self.tmp, "batches")
        self.fixture_dir = os.path.join(self.tmp, "fixtures")
        os.makedirs(self.batches_root, exist_ok=True)
        self.reg = cats.load_registry()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, batch_id, subs=("耳夹",), n=2, prices="199.0"):
        for s in subs:
            items = [_item(1000 + i, f"{s}款{i}", price=prices, category=s) for i in range(n)]
            d = os.path.join(self.fixture_dir, "shopme")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, f"search__{_slug(f'{s}||10')}__p1.json"),
                      "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False)
        cfg = _cfg()
        vb.plan_batch(batch_id, store=self.store, cfg=cfg, reg=self.reg, categories=list(subs),
                      sources=load_sources(), batches_root=self.batches_root)
        vb.collect(batch_id, store=self.store, cfg=cfg, reg=self.reg,
                   fixture_dir=self.fixture_dir, sources=load_sources(),
                   time_limit_seconds=60, batches_root=self.batches_root)
        return cfg

    def test_只有品类参考价时利润维保持未知(self):
        cfg = self._run("M3A")
        groups = vb.load_groups("M3A", self.batches_root)
        self.assertTrue(groups)
        enrich.enrich("M3A", store=self.store, groups=groups, cfg=cfg, reg=self.reg,
                      offer_rows=[{"category": "耳夹", "price": "8.5", "platform": "1688"}])
        out = vb.analyze("M3A", store=self.store, reg=self.reg, cfg=cfg,
                         batches_root=self.batches_root)
        with open(out["paths"]["summary.json"], encoding="utf-8") as f:
            full = json.load(f)
        for p in full["products"]:
            self.assertIsNone(p["base_contribution_rate"], "品类参考价不得算出商品级贡献率")
            self.assertIsNone(p["dimensions"]["profit"]["score"])
            self.assertIn("PRODUCT_GRADE_OFFER", p["missing_gates"])

    def test_商品级报价使利润维可评分且硬拒生效(self):
        cfg = self._run("M3B")
        groups = vb.load_groups("M3B", self.batches_root)
        key = groups[0]["product_key"]
        pid = groups[0]["platform_product_id"]
        enrich.enrich("M3B", store=self.store, groups=groups, cfg=cfg, reg=self.reg,
                      offer_rows=[{"platform": "taobao", "platform_product_id": pid,
                                   "sku": "ONE-SIZE", "category": "耳夹",
                                   "price": "40", "currency": "CNY"}],
                      quality_rows=[{"product_key": key, "positive_rate": 0.92,
                                     "competition_count": 80, "video_count": 150}])
        out = vb.analyze("M3B", store=self.store, reg=self.reg, cfg=cfg,
                         batches_root=self.batches_root)
        with open(out["paths"]["summary.json"], encoding="utf-8") as f:
            full = json.load(f)
        by_key = {p["product_key"]: p for p in full["products"]}
        p = by_key[key]
        self.assertIsNotNone(p["base_contribution_rate"])
        self.assertIsNotNone(p["dimensions"]["profit"]["score"])
        self.assertEqual(p["reputation_scope"], "product")
        self.assertIsNotNone(p["dimensions"]["reputation"]["score"])
        # 其余商品仍无利润依据 → 不得被"顺带"给分
        for k, other in by_key.items():
            if k != key:
                self.assertIsNone(other["dimensions"]["profit"]["score"], f"{k} 不该有利润分")

    def test_低贡献率商品被硬拒(self):
        cfg = self._run("M3C")
        groups = vb.load_groups("M3C", self.batches_root)
        pid = groups[0]["platform_product_id"]
        enrich.enrich("M3C", store=self.store, groups=groups, cfg=cfg, reg=self.reg,
                      offer_rows=[{"platform": "taobao", "platform_product_id": pid,
                                   "sku": "S", "category": "耳夹", "price": "190"}],
                      quality_rows=[{"product_key": groups[0]["product_key"],
                                     "positive_rate": 0.95}])
        out = vb.analyze("M3C", store=self.store, reg=self.reg, cfg=cfg,
                         batches_root=self.batches_root)
        with open(out["paths"]["summary.json"], encoding="utf-8") as f:
            full = json.load(f)
        p = [x for x in full["products"]
             if x["product_key"] == groups[0]["product_key"]][0]
        self.assertEqual(p["contribution_verdict"], "HARD_REJECT")
        self.assertEqual(p["decision"], "PASS")
        self.assertTrue(any("基础贡献率 < 10%" in r for r in p["hard_rejects"]))

    def test_尺码参数只认SKU不认视觉(self):
        cfg = self._run("M3D")
        groups = vb.load_groups("M3D", self.batches_root)
        g0 = groups[0]
        pid = g0["platform_product_id"]
        # 视觉说图片里看到尺码，但没有 SKU 规格 → 仍应判缺尺码参数
        enrich.enrich("M3D", store=self.store, groups=groups, cfg=cfg, reg=self.reg,
                      assess_fn=lambda u: {"status": "ok", "visual_score": 18,
                                           "has_size_param": True, "size_score": 4,
                                           "design_score": 8, "texture_score": 6,
                                           "style_tag": "嘻哈"})
        has_size, _src = enrich.size_spec_of(g0)
        self.assertFalse(has_size)
        offers, _ = enrich.offers_from_rows(
            [{"platform": "taobao", "platform_product_id": pid, "sku": "S",
              "price": "40", "category": "耳夹"}], source_id="m", reg=self.reg)
        self.reg_marker = None
        # 带 SKU 规格的报价 → 尺码参数可得
        enrich.import_offers("M3D", store=self.store, rows=[
            {"platform": "taobao", "platform_product_id": pid, "sku": "S17-19",
             "spec": "指圈17-19mm可调节", "price": "40", "category": "耳夹"}], reg=self.reg)
        out = vb.analyze("M3D", store=self.store, reg=self.reg, cfg=cfg,
                         batches_root=self.batches_root)
        with open(out["paths"]["summary.json"], encoding="utf-8") as f:
            full = json.load(f)
        p = [x for x in full["products"] if x["product_key"] == g0["product_key"]][0]
        self.assertTrue(p["size_spec"], "SKU/规格里的尺码参数应被采信")

    def test_未核验链接使LINK_VALID门槛未完成而非通过(self):
        cfg = self._run("M3E")
        groups = vb.load_groups("M3E", self.batches_root)
        enrich.enrich("M3E", store=self.store, groups=groups, cfg=cfg, reg=self.reg, live=False)
        out = vb.analyze("M3E", store=self.store, reg=self.reg, cfg=cfg,
                         batches_root=self.batches_root)
        with open(out["paths"]["summary.json"], encoding="utf-8") as f:
            full = json.load(f)
        for p in full["products"]:
            self.assertEqual(p["link_state"], enrich.UNVERIFIED)
            self.assertIn("LINK_VALID", p["missing_gates"])
            self.assertNotEqual(p["decision"], "BUY")


if __name__ == "__main__":
    unittest.main()


class TestAudienceGate(unittest.TestCase):
    """2026-10-11 店主确认口径：视觉评估加 audience_fit（20-30 岁男性适配）。

    yes/no 都算「客群可判定」（消 AUDIENCE 门禁）；no 一票否决；unsure 不算可判定。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="v2m3aud_")
        self.store = Store(os.path.join(self.tmp, "t.db"))
        self.batches_root = os.path.join(self.tmp, "batches")
        self.fixture_dir = os.path.join(self.tmp, "fixtures")
        os.makedirs(self.batches_root, exist_ok=True)
        self.reg = cats.load_registry()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, batch_id, audience_fit):
        cfg = dict(_cfg())
        cfg["owner_preferences"] = {}
        n = 4
        # category 留空：来源不声明品类 → 观测走 QUERY_TARGET 兜底 →
        # 分类状态不在 (CONFIRMED, ALIAS)，客群门禁完全由视觉 audience_fit 决定
        items = [_item(2000 + i, f"耳夹款{i}", price="199.0") for i in range(n)]
        d = os.path.join(self.fixture_dir, "shopme")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"search__{_slug('耳夹||10')}__p1.json"),
                  "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
        vb.plan_batch(batch_id, store=self.store, cfg=cfg, reg=self.reg,
                      categories=["耳夹"], sources=load_sources(),
                      batches_root=self.batches_root)
        vb.collect(batch_id, store=self.store, cfg=cfg, reg=self.reg,
                   fixture_dir=self.fixture_dir, sources=load_sources(),
                   time_limit_seconds=60, batches_root=self.batches_root)
        groups = vb.load_groups(batch_id, self.batches_root)
        enrich.enrich(batch_id, store=self.store, groups=groups, cfg=cfg, reg=self.reg,
                      checker=lambda u: links_mod.LinkResult(
                          state=links_mod.VALID, status=200, final_url=u,
                          reason="ok", hops=0, checks=[]),
                      assess_fn=lambda u: {"status": "ok", "visual_score": 18,
                                           "design_score": 7, "texture_score": 7,
                                           "size_score": 4, "has_size_param": True,
                                           "style_tag": "嘻哈",
                                           "audience_fit": audience_fit,
                                           "audience_reason": "测试",
                                           "model_version": "test", "prompt_version": "v2"},
                      visual_budget=10)
        return cfg

    def test_audience_no一票否决(self):
        cfg = self._run("AUD_NO", "no")
        out = vb.analyze("AUD_NO", store=self.store, reg=self.reg, cfg=cfg,
                         batches_root=self.batches_root)
        with open(out["paths"]["summary.json"], encoding="utf-8") as f:
            full = json.load(f)
        for p in full["products"]:
            self.assertEqual(p["decision"], "PASS",
                             "视觉判定明显不符 20-30 男性客群必须硬拒（PASS=硬性不符合）")
            self.assertIn("明确客群不符", p["decision_reason"])

    def test_audience_yes消除客群门禁(self):
        cfg = self._run("AUD_YES", "yes")
        out = vb.analyze("AUD_YES", store=self.store, reg=self.reg, cfg=cfg,
                         batches_root=self.batches_root)
        with open(out["paths"]["summary.json"], encoding="utf-8") as f:
            full = json.load(f)
        for p in full["products"]:
            self.assertNotIn("AUDIENCE_CLASSIFIABLE", p["missing_gates"],
                             "视觉给出 audience_fit=yes 后客群门禁必须消除")

    def test_audience_unsure不算可判定(self):
        cfg = self._run("AUD_UNSURE", "unsure")
        out = vb.analyze("AUD_UNSURE", store=self.store, reg=self.reg, cfg=cfg,
                         batches_root=self.batches_root)
        with open(out["paths"]["summary.json"], encoding="utf-8") as f:
            full = json.load(f)
        for p in full["products"]:
            self.assertIn("AUDIENCE_CLASSIFIABLE", p["missing_gates"],
                          "unsure 不得冒充客群已判定")

    def test_assess_with_qwen解析audience字段(self):
        import subprocess as sp
        from unittest import mock
        fake = json.dumps({"design_score": 6, "texture_score": 7,
                           "style_tag": "嘻哈", "has_size_param": False,
                           "audience_fit": "no", "audience_reason": "女款耳饰"},
                          ensure_ascii=False)
        with mock.patch.object(sp, "run") as mr:
            mr.return_value.returncode = 0
            mr.return_value.stdout = fake
            r = enrich.assess_with_qwen("https://example/img.jpg")
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["audience_fit"], "no")
        self.assertEqual(r["audience_reason"], "女款耳饰")
        self.assertEqual(r["prompt_version"], "visual-prompt-v2")
        # 非法值必须降为 unsure（不冒充判定）
        with mock.patch.object(sp, "run") as mr2:
            mr2.return_value.returncode = 0
            mr2.return_value.stdout = json.dumps({"design_score": 6, "texture_score": 7,
                                                  "style_tag": "嘻哈",
                                                  "has_size_param": False,
                                                  "audience_fit": "maybe"})
            r2 = enrich.assess_with_qwen("https://example/img.jpg")
        self.assertEqual(r2["audience_fit"], "unsure")


if __name__ == "__main__":
    unittest.main()
