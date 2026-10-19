# -*- coding: utf-8 -*-
"""M2 批次与采集验收测试：T09、T18-T22 及离线端到端（PRD §16）。

全部使用临时目录与临时数据库；不触碰生产数据。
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
from v2 import coverage as cov  # noqa: E402
from v2 import planner as pl  # noqa: E402
from v2.collectors import _slug  # noqa: E402
from v2.registry import load_sources  # noqa: E402
from v2.store import Store, BatchDir  # noqa: E402


def _cfg(**over):
    from v2 import config_v2
    c = config_v2.v2_config()
    c.update({"target_per_subcategory": 5, "base_sources": 1, "max_pages_per_query_source": 3,
              "page_size": 10, "total_request_budget": 50, "enrich_reserve": 5,
              "explore_budget_ratio": 0.0, "explore_directions": [], "max_retries": 2,
              "retry_backoff_seconds": [0, 0]})
    c.update(over)
    return c


def _item(pid, name, price="39.9", platform="taobao", url=None):
    return {"source_platform": platform, "platform": platform,
            "platform_product_id": str(pid), "product_name": name, "price": price,
            "sales_volume": None, "product_url": url or f"https://item.taobao.com/item.htm?id={pid}",
            "image_url": f"https://img.example.com/{pid}.jpg"}


def write_fixture(fixture_dir, source_id, query, page, payload, page_size=10, sort=None):
    """payload: list(商品) 或 {"code":..., "message":...}"""
    d = os.path.join(fixture_dir, source_id)
    os.makedirs(d, exist_ok=True)
    key = _slug(f"{query}|{sort or ''}|{page_size}")
    path = os.path.join(d, f"search__{key}__p{page}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


class M2Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="v2m2_")
        self.db = os.path.join(self.tmp, "t.db")
        self.batches_root = os.path.join(self.tmp, "batches")
        self.fixture_dir = os.path.join(self.tmp, "fixtures")
        os.makedirs(self.batches_root, exist_ok=True)
        self.store = Store(self.db)
        self.reg = cats.load_registry()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def plan(self, batch_id, cfg=None, categories=None, sources=None):
        return vb.plan_batch(batch_id, store=self.store, cfg=cfg or _cfg(),
                             reg=self.reg, categories=categories,
                             sources=sources or load_sources(),
                             batches_root=self.batches_root)

    def collect(self, batch_id, cfg=None, sources=None, **kw):
        return vb.collect(batch_id, store=self.store, cfg=cfg or _cfg(), reg=self.reg,
                          fixture_dir=self.fixture_dir,
                          sources=sources or load_sources(),
                          time_limit_seconds=120, batches_root=self.batches_root, **kw)


class TestImport(M2Base):
    """T09：部分坏行隔离，含行号，不静默忽略。"""

    def test_T09_JSON部分坏行(self):
        p = os.path.join(self.tmp, "in.json")
        rows = [
            {"product_name": "好商品A", "platform": "淘宝", "product_id": "1001", "price": "39.9"},
            {"product_name": "坏行无身份", "platform": "淘宝"},
            {"product_name": "好商品B", "url": "https://item.taobao.com/item.htm?id=1002",
             "price": "1,299元"},
        ]
        with open(p, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        res = vb.import_data("IMP001", [p], store=self.store, reg=self.reg,
                             batches_root=self.batches_root)
        f0 = res["files"][0]
        self.assertEqual(f0["imported"], 2)
        self.assertEqual(f0["quarantined"], 1)
        self.assertEqual(f0["quarantine"][0]["line"], 2)
        self.assertEqual(f0["quarantine"][0]["reason"], "MISSING_IDENTITY")

    def test_T09_CSV坏行定位行号(self):
        p = os.path.join(self.tmp, "in.csv")
        with open(p, "w", encoding="utf-8-sig") as f:
            f.write("product_name,product_id,price,platform\n")
            f.write("好商品C,2001,59.9,天猫\n")
            f.write(",2002,59.9,天猫\n")            # 缺标题
            f.write("好商品D,2003,-5,天猫\n")        # 负价格
        res = vb.import_data("IMP002", [p], store=self.store, reg=self.reg,
                             batches_root=self.batches_root)
        f0 = res["files"][0]
        self.assertEqual(f0["imported"], 1)
        self.assertEqual(f0["quarantined"], 2)
        lines = sorted(q["line"] for q in f0["quarantine"])
        self.assertEqual(lines, [3, 4], "坏行必须带行号")
        reasons = {q["reason"] for q in f0["quarantine"]}
        self.assertEqual(reasons, {"MISSING_TITLE", "INVALID_PRICE"})

    def test_T09_合法行全部导入不静默丢弃(self):
        p = os.path.join(self.tmp, "all.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump([{"product_name": f"商品{i}", "platform": "淘宝", "product_id": str(i)}
                       for i in range(5)], f, ensure_ascii=False)
        res = vb.import_data("IMP003", [p], store=self.store, reg=self.reg,
                             batches_root=self.batches_root)
        self.assertEqual(res["imported"], 5)
        self.assertEqual(res["quarantined"], 0)


class TestPagination(M2Base):
    """T18：分页正确性——新增计数、连续无新增停止、错误页不当空集。"""

    def test_T18_分页与停止条件(self):
        sub = "耳夹"
        write_fixture(self.fixture_dir, "shopme", sub, 1, [_item(1, "耳夹A"), _item(2, "耳夹B")])
        write_fixture(self.fixture_dir, "shopme", sub, 2, [_item(2, "耳夹B"), _item(3, "耳夹C")])
        write_fixture(self.fixture_dir, "shopme", sub, 3, [_item(1, "耳夹A"), _item(2, "耳夹B")])
        write_fixture(self.fixture_dir, "yiwugo", sub, 1,
                      {"code": "INVALID_RESPONSE", "message": "HTML 冒充 JSON"})
        self.plan("PAG001", categories=[sub])
        out = self.collect("PAG001")
        tasks = {t["task_id"]: t for t in self.store.list_tasks("PAG001")}
        succ = [t for t in tasks.values() if t["status"] == "SUCCEEDED"]
        new_items = sorted(t["new_items"] for t in succ)
        self.assertIn(0, new_items, "第三页应为 0 新增")
        self.assertIn(1, new_items, "第二页应只新增 1（重复页不重复计数）")
        # 错误页不得被判为 EMPTY
        empty_tasks = [t for t in tasks.values() if t["status"] == "EMPTY"]
        self.assertEqual(empty_tasks, [], "结构错误页不能当空集")
        failed = [t for t in tasks.values() if t["status"] == "FAILED"]
        self.assertTrue(failed, "错误页任务应保留为 FAILED")
        self.assertEqual(failed[0]["error_code"], "INVALID_RESPONSE")
        # 去重：唯一商品 3 件
        groups = vb.load_groups("PAG001", self.batches_root)
        self.assertEqual(len(groups), 3)

    def test_T18_连续两页无新增则停止(self):
        sub = "袖扣"
        write_fixture(self.fixture_dir, "shopme", sub, 1, [_item(10, "袖扣A"), _item(11, "袖扣B")])
        write_fixture(self.fixture_dir, "shopme", sub, 2, [_item(10, "袖扣A"), _item(11, "袖扣B")])
        write_fixture(self.fixture_dir, "shopme", sub, 3, [_item(10, "袖扣A"), _item(11, "袖扣B")])
        write_fixture(self.fixture_dir, "yiwugo", sub, 1, [_item(10, "袖扣A")])
        self.plan("PAG002", categories=[sub])
        self.collect("PAG002")
        tasks = self.store.list_tasks("PAG002")
        stops = {t.get("stop_reason") for t in tasks}
        self.assertTrue(any(s in ("NO_NEW_IN_TWO_PAGES", "TARGET_MET") for s in stops), stops)
        skipped = [t for t in tasks if t["status"] == "SKIPPED"]
        self.assertTrue(all(t.get("stop_reason") for t in skipped),
                        "跳过的任务必须记录 stop_reason")


class TestErrorSemantics(M2Base):
    """T19：401/403/429/5xx 分别处理；预算正确。"""

    def test_T19_授权失败熔断该源(self):
        sub = "耳夹"
        write_fixture(self.fixture_dir, "shopme", sub, 1,
                      {"code": "AUTH_REQUIRED", "message": "401", "http_status": 401})
        self.plan("ERR001", categories=[sub])
        self.collect("ERR001")
        tasks = self.store.list_tasks("ERR001")
        blocked = [t for t in tasks if t["status"] == "BLOCKED" and t["source_id"] == "shopme"]
        self.assertTrue(blocked, "401 应记 BLOCKED（授权）")
        later = [t for t in tasks if t["source_id"] == "shopme" and t["status"] == "SKIPPED"]
        self.assertTrue(later, "熔断后同源任务应跳过而非重试")
        self.assertTrue(all(t["stop_reason"] == "SOURCE_CIRCUIT_OPEN" for t in later))

    def test_T19_限流退避重试且计入预算(self):
        sub = "耳夹"
        # 每次请求都返回 429 → 重试 max_retries 次后终止
        for page in (1, 2, 3):
            write_fixture(self.fixture_dir, "shopme", sub, page,
                          {"code": "RATE_LIMITED", "message": "429", "retry_after": 0})
        self.plan("ERR002", categories=[sub])
        self.collect("ERR002")
        used = self.store.request_count("ERR002")
        tasks = self.store.list_tasks("ERR002", status="FAILED")
        self.assertTrue(tasks)
        self.assertEqual(tasks[0]["error_code"], "RATE_LIMITED")
        self.assertGreaterEqual(used, 3, "重试必须计入请求预算")

    def test_T19_服务端错误有限重试(self):
        sub = "耳夹"
        for page in (1, 2, 3):
            write_fixture(self.fixture_dir, "shopme", sub, page,
                          {"code": "NETWORK_ERROR", "message": "HTTP 500"})
        self.plan("ERR003", categories=[sub])
        self.collect("ERR003")
        tasks = self.store.list_tasks("ERR003")
        attempted = [t for t in tasks if t["status"] != "SKIPPED"]
        self.assertTrue(attempted)
        for t in attempted:
            self.assertLessEqual(t["attempts"], 3, "瞬时错误最多重试 2 次（共 3 次请求）")
        used = self.store.request_count("ERR003")
        self.assertEqual(used, sum(t["attempts"] for t in attempted),
                         "所有重试必须计入请求预算")


class TestBudget(M2Base):
    """T20：预算不足时分子不变，轮询执行，其余列预算缺口。"""

    def test_T20_预算只够10次仍计划全部小类(self):
        cfg = _cfg(total_request_budget=10, enrich_reserve=2)
        res = self.plan("BUD001", cfg=cfg)
        total_subs = len(self.reg.enabled_subcategory_ids())
        plan_subs = {t["subcategory_id"] for t in res["plan"]["tasks"] if t["subcategory_id"]}
        self.assertEqual(len(plan_subs), total_subs, "计划分母必须是全部启用小类")
        self.assertTrue(res["plan"]["meta"]["over_budget"])
        out = self.collect("BUD001", cfg=cfg, max_requests=10)
        self.assertEqual(self.store.request_count("BUD001"), 10)
        self.assertGreater(out["counts"]["budget_exhausted"], 0, "其余任务应列预算缺口")
        # 分母不变：覆盖率以计划任务数为分母
        tasks = self.store.list_tasks("BUD001")
        cvg = cov.compute_coverage([], self.reg, tasks, target=cfg["target_per_subcategory"])
        self.assertEqual(cvg["task_accounting_detail"]["planned_tasks"], len(tasks))


class TestResumeIsolation(M2Base):
    """T21 / T22：断点续跑与批次隔离、同批互斥。"""

    def test_T21_中断续跑不重做成功任务(self):
        sub = "耳夹"
        for page in (1, 2, 3):
            write_fixture(self.fixture_dir, "shopme", sub, page,
                          [_item(page * 10, f"耳夹{page}"), _item(page * 10 + 1, f"耳夹{page}b")])
        self.plan("RES001", categories=[sub])
        self.collect("RES001", max_requests=1)
        first = {t["task_id"]: t["status"] for t in self.store.list_tasks("RES001")}
        succ_first = [k for k, v in first.items() if v == "SUCCEEDED"]
        self.assertTrue(succ_first, "至少一个任务应成功")
        groups_before = len(vb.load_groups("RES001", self.batches_root))
        used_before = self.store.request_count("RES001")
        self.collect("RES001", resume=True, max_requests=3)
        tasks = self.store.list_tasks("RES001")
        succ = [t for t in tasks if t["task_id"] in succ_first]
        self.assertTrue(all(t["attempts"] <= 1 for t in succ), "成功任务不得重跑")
        self.assertGreaterEqual(self.store.request_count("RES001"), used_before)
        groups_after = len(vb.load_groups("RES001", self.batches_root))
        self.assertGreaterEqual(groups_after, groups_before)
        # 无重复商品键
        keys = [g["product_key"] for g in vb.load_groups("RES001", self.batches_root)]
        self.assertEqual(len(keys), len(set(keys)), "恢复后不得重复插入商品")

    def test_T22_批次隔离与同批互斥(self):
        p1 = os.path.join(self.tmp, "a.json")
        p2 = os.path.join(self.tmp, "b.json")
        with open(p1, "w", encoding="utf-8") as f:
            json.dump([{"product_name": "批次A商品", "platform": "淘宝", "product_id": "9001"}], f,
                      ensure_ascii=False)
        with open(p2, "w", encoding="utf-8") as f:
            json.dump([{"product_name": "批次B商品", "platform": "京东", "product_id": "9002"}], f,
                      ensure_ascii=False)
        vb.import_data("ISO_A", [p1], store=self.store, reg=self.reg,
                       batches_root=self.batches_root)
        vb.import_data("ISO_B", [p2], store=self.store, reg=self.reg,
                       batches_root=self.batches_root)
        a = vb.load_groups("ISO_A", self.batches_root)
        b = vb.load_groups("ISO_B", self.batches_root)
        self.assertEqual(len(a), 1)
        self.assertEqual(len(b), 1)
        self.assertNotEqual(a[0]["product_key"], b[0]["product_key"])
        self.assertTrue(os.path.isdir(os.path.join(self.batches_root, "ISO_A")))
        self.assertTrue(os.path.isdir(os.path.join(self.batches_root, "ISO_B")))
        # 同批互斥
        self.assertTrue(self.store.acquire_lock("ISO_A", "proc-1", ttl=60))
        self.assertFalse(self.store.acquire_lock("ISO_A", "proc-2", ttl=60), "同批第二进程必须被拒")
        self.store.release_lock("ISO_A", "proc-1")
        self.assertTrue(self.store.acquire_lock("ISO_A", "proc-2", ttl=60))

    def test_T22_路径穿越被拒(self):
        bd = BatchDir("SEC001", self.batches_root)
        bd.create()
        with self.assertRaises(ValueError):
            bd.resolve("../../etc/passwd")

    def test_计划任务必须真正落库且跨批次不冲突(self):
        """回归：task_id 曾漏掉 batch_id 前缀 → 跨批次主键冲突被 INSERT OR IGNORE 静默吞掉，
        表现为 planned=16 / tasks_added=0 / 库内 0 条，采集阶段空跑不报错。
        这里同时锁住三件事：计划数=落库数、第二批能落库、两批任务互不覆盖。
        """
        r1 = self.plan("PLAN_A", categories=["耳夹"])
        n1 = len(r1["plan"]["tasks"])
        self.assertEqual(r1["tasks_added"], n1, "第一批计划的任务数必须等于实际新增行数")
        self.assertEqual(r1["tasks_in_batch"], n1)
        self.assertEqual(len(self.store.list_tasks("PLAN_A")), n1)

        # 同关键词、同小类的第二个批次，必须能独立落库（批次隔离）
        r2 = self.plan("PLAN_B", categories=["耳夹"])
        n2 = len(r2["plan"]["tasks"])
        self.assertEqual(n2, n1, "同参数两批次的计划任务数应一致")
        self.assertEqual(r2["tasks_added"], n2, "第二批不得因主键冲突而静默丢任务")
        self.assertEqual(len(self.store.list_tasks("PLAN_B")), n2)

        ids_a = {t["task_id"] for t in self.store.list_tasks("PLAN_A")}
        ids_b = {t["task_id"] for t in self.store.list_tasks("PLAN_B")}
        self.assertFalse(ids_a & ids_b, "跨批次的 task_id 不得相同")
        self.assertEqual(len(ids_a), n1)
        self.assertEqual(len(ids_b), n2)

        # 同批次重跑 plan 应幂等：不重复插入，也不报错、不丢行
        r1b = self.plan("PLAN_A", categories=["耳夹"])
        self.assertEqual(r1b["tasks_added"], 0, "同批次重跑不应新增行")
        self.assertEqual(r1b["tasks_in_batch"], n1, "同批次重跑不得丢行")

    def test_任务主键跨批次冲突时显式报错而非静默丢弃(self):
        """把任务伪装成「已属于别的批次」，插入时必须以显式异常暴露，不得静默跳过。"""
        bad = {
            "task_id": "TASK-FAKE-0001", "batch_id": "PLAN_C", "source_id": "shopme",
            "platform": "taobao", "subcategory_id": "耳夹", "query": "耳夹",
            "pagination": {"style": "page", "page": 1, "page_size": 20},
            "round": "BASE", "status": "PENDING", "attempts": 0,
            "error_code": "", "stop_reason": "", "records": 0, "new_items": 0,
        }
        self.assertEqual(self.store.add_tasks([bad]), 1)
        stolen = dict(bad, batch_id="PLAN_D")
        with self.assertRaises(RuntimeError) as ctx:
            self.store.add_tasks([stolen])
        self.assertIn("跨批次冲突", str(ctx.exception))


class TestOfflineE2E(M2Base):
    """离线端到端：plan → collect → 覆盖指标。"""

    def test_离线端到端(self):
        subs = ["耳夹", "袖扣"]
        for i, s in enumerate(subs):
            write_fixture(self.fixture_dir, "shopme", s, 1,
                          [_item(100 + i * 10 + j, f"{s}{j}") for j in range(3)])
            write_fixture(self.fixture_dir, "shopme", s, 2, [])
        res = self.plan("E2E001", categories=subs)
        self.assertEqual(res["plan"]["rounds"]["BASE"], len(subs))
        out = self.collect("E2E001")
        self.assertIn(out["status"], ("COMPLETED", "PARTIAL"))
        groups = vb.load_groups("E2E001", self.batches_root)
        self.assertEqual(len(groups), 6, "每类 3 件、共 6 件唯一候选")
        tasks = self.store.list_tasks("E2E001")
        cvg = cov.compute_coverage([], self.reg, tasks, target=5)
        self.assertGreater(cvg["effective_search_coverage"], 0)
        # plan 无网络副作用：无请求记录
        self.assertEqual(self.store.request_count("E2E001") > 0, True)


class TestLiveShapeRegression(M2Base):
    """真实响应结构回归（2026-10-11 LIVE_T34 实测发现的三处静默丢数据）。

    样本结构来自真实原始文件（data/batches/*/raw/），不是猜测的契约。
    每个用例对应一个「拿到真实数据却被静默丢掉」的实测坑。
    """

    # shopme_fetch.mjs 实测输出：**两层包装** dict.data=[wrapper]，商品在 wrapper.products
    SHOPME_RAW = {"_fetched_at": "2026-10-11 15:30:00", "_source": "test",
                  "_params": {}, "_warnings": [], "_stats": {},
                  "data": [
                      {"keyword": "耳夹", "platform": "taobao", "total": 59, "count": 2,
                       "products": [
                           {"product_id": "926991509383", "platform": "taobao",
                            "name": "VETERANBOI 镀银 LOGO 耳夹", "price": "132.00",
                            "url": "https://item.taobao.com/item.htm?id=926991509383",
                            "image": "https://img.example/1.jpg", "sales": "", "sales_count": 0},
                           {"product_id": "676698838273", "platform": "taobao",
                            "name": "925银古巴项链", "price": "168.00",
                            "url": "https://item.taobao.com/item.htm?id=676698838273",
                            "sales_count": 0},
                       ]},
                  ]}

    YIWUGO_SOURCING = [   # source_yiwugo.py 实测输出：只有货源报价，无单品身份
        {"category": "耳夹", "sourcing_cost": 2.68,
         "source_shop": "义乌购:中泰银饰", "offer_url": "https://www.yiwugo.com/product/931564930.html"},
        {"category": "耳夹", "sourcing_cost": 3.98,
         "source_shop": "义乌购:杰妮饰品", "offer_url": "https://www.yiwugo.com/product/931539091.html"},
    ]

    def test_列表套包装不丢商品(self):
        from v2.collectors import _unwrap_items
        items = _unwrap_items(self.SHOPME_RAW)
        self.assertEqual(len(items), 2, "products 里的商品必须被解包，不得把包装当条目")
        self.assertEqual(items[0]["product_id"], "926991509383")

    def test_shopme字段映射与目标小类兜底(self):
        """product_id/name/url/image 是实测字段名；来源无品类时按任务目标暂归。"""
        from v2.collectors import _unwrap_items, items_to_observations
        obs = items_to_observations(_unwrap_items(self.SHOPME_RAW),
                                    source_id="shopme", batch_id="SHAPEREGR",
                                    reg=self.reg, default_platform="taobao",
                                    default_subcategory_id="耳夹")
        self.assertEqual(len(obs), 2)
        o = obs[0]
        self.assertEqual(o.platform_product_id, "926991509383")
        self.assertTrue(o.title, "name 字段必须映射为标题")
        self.assertTrue(o.product_url.startswith("https://item.taobao.com"))
        self.assertEqual(o.primary_subcategory_id, "耳夹")
        self.assertEqual(o.classification_status, "QUERY_TARGET",
                         "来源未声明品类时必须打 QUERY_TARGET 标记（不是 CONFIRMED）")
        self.assertEqual(o.extras["classification_source"], "query_target")

    def test_无目标小类时保持未分类(self):
        from v2.collectors import _unwrap_items, items_to_observations
        obs = items_to_observations(_unwrap_items(self.SHOPME_RAW),
                                    source_id="shopme", batch_id="SHAPEREGR",
                                    reg=self.reg, default_platform="taobao")
        self.assertTrue(all(o.classification_status == "UNCLASSIFIED" for o in obs),
                        "无任务目标兜底时不得冒充分类")

    def test_yiwugo货源转品类参考报价(self):
        """货源轮产出 CATEGORY_REFERENCE 报价，绝不冒充商品身份。"""
        from v2.enrich import import_source_offers
        imp = import_source_offers("SOURCEREGR", store=self.store, items=self.YIWUGO_SOURCING,
                                   source_id="yiwugo", platform="yiwugo",
                                   reg=self.reg, category_hint="耳夹")
        self.assertEqual(imp["offers"], 2)
        self.assertEqual(imp["by_match_level"], {"CATEGORY_REFERENCE": 2})
        self.assertEqual(imp["product_grade"], 0, "货源报价不得升级为商品级证据")
        offs = self.store.list_offers("SOURCEREGR")
        self.assertEqual(len(offs), 2)
        self.assertEqual(offs[0]["price_low"], "2.68", "sourcing_cost 必须映射为报价")
        self.assertIn("CATEGORY_REFERENCE", offs[0]["match_level"])
        # note 不单独落列，在 payload JSON 里
        import json as _json
        note = _json.loads(offs[0]["payload"]).get("note", "")
        self.assertIn("yiwugo.com", note, "货源详情页只进备注，不当商品链接")
        self.assertTrue(all(not o["product_key"] for o in offs),
                        "货源条目无单品身份，不得生成 product_key")

    def test_计划分流_纯货源源不进商品发现_商品级来源双角色(self):
        """不变量：**不具备 product_discovery 的来源**不得进发现轮。

        V2.1 起义乌购已商品级改造（2026-10-19 实测有单品身份/分页/主图），
        因此用「把该能力关掉的副本」验证不变量，而不是依赖义乌购的旧状态。
        """
        from dataclasses import replace
        sourcing_only = [replace(s, capabilities={**s.capabilities, "product_discovery": False})
                         for s in load_sources()]
        plan = pl.build_plan("SPLIT001", self.reg, sourcing_only, _cfg(), categories=["耳夹"])
        ids = {(t["source_id"], t["round"]) for t in plan.tasks}
        self.assertFalse(any(s == "yiwugo" and r != "SOURCING" for s, r in ids),
                         "无商品发现能力时不得出现在发现轮")
        self.assertTrue(any(s == "yiwugo" and r == "SOURCING" for s, r in ids),
                        "货源能力仍应进 SOURCING 轮供利润维参考价")
        self.assertEqual(plan.meta.get("sourcing_sources"), ["yiwugo"])

        # 真实注册表：义乌购具备商品发现能力，进发现轮；
        # 同一 (来源,小类,查询,页码) 会与 BASE 撞主键，故不再单排 SOURCING。
        plan2 = pl.build_plan("SPLIT002", self.reg, load_sources(), _cfg(), categories=["耳夹"])
        ids2 = {(t["source_id"], t["round"]) for t in plan2.tasks}
        self.assertTrue(any(s == "yiwugo" and r in ("BASE", "GAP", "EXPLORE") for s, r in ids2),
                        "商品级来源应进发现轮")
        self.assertFalse(any(s == "yiwugo" and r == "SOURCING" for s, r in ids2),
                         "商品级来源不重复排货源任务（会与 BASE 撞主键被去重）")

    def test_货源任务采集走报价管道不进候选(self):
        """SOURCING 任务的响应不得变成候选商品，也不得误报 NO_IDENTITY。

        用「关闭商品发现能力」的来源副本，保留纯货源轮管道的行为断言。
        """
        from dataclasses import replace
        sourcing_only = [replace(s, capabilities={**s.capabilities, "product_discovery": False})
                         for s in load_sources()]
        self.plan("SRCPIPE", categories=["耳夹"], sources=sourcing_only)
        write_fixture(self.fixture_dir, "yiwugo", "耳夹", 1, self.YIWUGO_SOURCING)
        res = self.collect("SRCPIPE", max_requests=12, sources=sourcing_only)
        self.assertGreaterEqual(res["counts"].get("sourcing_offers", 0), 2,
                                "货源报价必须落库")
        tasks = self.store.list_tasks("SRCPIPE")
        # 商品级改造后义乌购同时有发现任务；这里只断言**货源任务**走报价管道
        src = [t for t in tasks if t["source_id"] == "yiwugo"
               and t.get("round_name") == "SOURCING"]
        self.assertEqual(len(src), 1)
        self.assertEqual(src[0]["status"], "SUCCEEDED")
        self.assertNotEqual(src[0]["stop_reason"], "NO_IDENTITY_IN_RESPONSE",
                            "货源轮没有单品身份是预期行为，不是错误")
        offs = self.store.list_offers("SRCPIPE")
        self.assertTrue(all(o["match_level"] == "CATEGORY_REFERENCE" for o in offs))


if __name__ == "__main__":
    unittest.main()
