"""
品类发现（category_discover）单元测试 — 审查 P4（2026-08-21）

覆盖：
1. P1：commit 拒绝未过目词（pending 不存在 / 词不在待确认列表 / 供给不足）
2. P1：commit 接受已过目且供给达标的词 → 写入候选池
3. P5：discard 留痕（_discarded 记录）
4. 覆盖度门禁基准 = 大类（11 大类），区分度恢复（审查 P2）

运行：python -m unittest tests.test_category_discover -v
"""
import gc
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

# 测试用独立目录（避免污染真实 data/input）
_TEST_POOL_PATH = os.path.join(tempfile.gettempdir(), "sel_test_category_pool.json")
config.CATEGORY_POOL_PATH = _TEST_POOL_PATH

import category_pool as cp  # noqa: E402
import category_discover as cd  # noqa: E402

# 审查 T1（8/21 复核）：DISCOVERY_DIR/PENDING_FILE 也必须重定向到临时目录——
# 否则测试读写真实 data/input/category-discovery/，受限环境（沙箱删除 fail-closed）
# 必 error 且反复污染真实数据。与品类池重定向同款处理。
_TEST_DISCOVERY_DIR = tempfile.mkdtemp(prefix="sel_discover_")
cd.DISCOVERY_DIR = _TEST_DISCOVERY_DIR
cd.PENDING_FILE = os.path.join(_TEST_DISCOVERY_DIR, "pending_categories.json")


def _cleanup_test_dirs():
    """清理测试临时目录（进程退出时调用）

    2026-10-11 加固：改为删除**本模块自己的临时池文件**（_TEST_POOL_PATH），
    不再使用可变的全局 `config.CATEGORY_POOL_PATH`。
    原因：其他测试模块可能在运行期临时把该全局指回真实池文件，
    届时 atexit 会误删生产的 `data/category_pool.json`（已实际发生并已恢复）。
    """
    shutil.rmtree(_TEST_DISCOVERY_DIR, ignore_errors=True)
    for _ in range(5):
        try:
            if os.path.exists(_TEST_POOL_PATH):
                os.unlink(_TEST_POOL_PATH)
            return
        except (PermissionError, FileNotFoundError):
            gc.collect()
            import time
            time.sleep(0.1)


import atexit  # noqa: E402
atexit.register(_cleanup_test_dirs)


def _reset_pool():
    """重置测试品类池：11 大类骨架 + 空候选 + 空黑名单"""
    pool = {"confirmed": {
        "头饰": ["棒球帽", "墨镜", "镜框"],
        "耳饰": ["耳环"],
        "颈饰": ["项链", "锁骨链"],
        "腕饰": ["手链", "手表"],
        "指饰": ["戒指"],
        "腰饰": ["皮带", "裤链"],
        "脚部": ["潮袜"],
        "服饰小物": ["胸针", "徽章"],
        "挂饰": ["钥匙扣", "屁帘"],
        "颈巾方巾": ["方巾"],
    }, "candidate": [], "blocked": []}
    with open(config.CATEGORY_POOL_PATH, "w", encoding="utf-8") as f:
        json.dump(pool, f, ensure_ascii=False, indent=2)


def _write_pending(new_candidates: list, discarded: list = None):
    """构造待确认文件"""
    os.makedirs(cd.DISCOVERY_DIR, exist_ok=True)
    pending = {"_status": "PENDING_REVIEW", "new_candidates": new_candidates}
    if discarded:
        pending["_discarded"] = discarded
    with open(cd.PENDING_FILE, "w", encoding="utf-8") as f:
        json.dump(pending, f, ensure_ascii=False, indent=2)


def _rm_pending():
    if os.path.exists(cd.PENDING_FILE):
        os.unlink(cd.PENDING_FILE)


class TestCommitGate(unittest.TestCase):
    """审查 P1：commit 强制校验「店主过目」"""

    def setUp(self):
        _reset_pool()
        _rm_pending()

    def tearDown(self):
        _rm_pending()
        for _ in range(5):
            try:
                os.unlink(_TEST_POOL_PATH)
                break
            except (PermissionError, FileNotFoundError):
                gc.collect()
                import time
                time.sleep(0.1)

    def test_pending不存在时commit被拒(self):
        """P1 复现场景：pending 文件不存在，任意词 commit 必须被拒绝"""
        args = type("Args", (), {"items": "未过目测试词"})()
        code = cd.cmd_commit(args)
        self.assertEqual(code, 1)
        # 候选池不得被污染
        self.assertEqual(cp.load_pool()["candidate"], [])

    def test_词不在待确认列表时被拒(self):
        _write_pending([{"word": "腰封", "supply_count": 12, "reason": "测试"}])
        args = type("Args", (), {"items": "束腰"})()
        code = cd.cmd_commit(args)
        self.assertEqual(code, 1)
        self.assertEqual(cp.load_pool()["candidate"], [])

    def test_供给不足被拒(self):
        """审查 P3：supply_count < MIN_SUPPLY 拒绝写入"""
        _write_pending([{"word": "腰封", "supply_count": 2, "reason": "测试"}])
        args = type("Args", (), {"items": "腰封"})()
        code = cd.cmd_commit(args)
        self.assertEqual(code, 1)
        self.assertEqual(cp.load_pool()["candidate"], [])

    def test_已过目且供给达标直接纳入常规池(self):
        """2026-08-21 简化（店主决策：不做双层确认）：
        commit 直接进常规池（confirmed），不再写候选池"""
        _write_pending([{"word": "腰封", "supply_count": 12, "reason": "测试"}])
        args = type("Args", (), {"items": "腰封"})()
        code = cd.cmd_commit(args)
        self.assertEqual(code, 0)
        self.assertNotIn("腰封", cp.load_pool()["candidate"], "简化后不再写候选池")
        self.assertIn("腰封", cp.confirmed_flat(), "应直接进常规池（confirmed）")


class TestDiscardTrace(unittest.TestCase):
    """审查 P5：discard 留痕"""

    def setUp(self):
        _reset_pool()
        _write_pending([
            {"word": "腰封", "supply_count": 12, "reason": "机能风"},
            {"word": "束腰", "supply_count": 8, "reason": "户外"},
        ])

    def tearDown(self):
        _rm_pending()
        for _ in range(5):
            try:
                os.unlink(_TEST_POOL_PATH)
                break
            except (PermissionError, FileNotFoundError):
                gc.collect()
                import time
                time.sleep(0.1)

    def test_discard记录_被丢弃词(self):
        args = type("Args", (), {"items": "束腰"})()
        cd.cmd_discard(args)
        with open(cd.PENDING_FILE, "r", encoding="utf-8") as f:
            pending = json.load(f)
        self.assertNotIn("束腰", [c.get("word") for c in pending["new_candidates"]])
        self.assertIn("束腰", [d.get("word") for d in pending.get("_discarded", [])])
        self.assertIn("discarded_at", pending["_discarded"][0])


class TestCoverageGate(unittest.TestCase):
    """审查 T2（8/21 复核）：P2 覆盖度门禁行为单测——大类基准 + 反向归类。
    直接调 workflow._warn_category_coverage（patch read_skill_input），验证：
    - 4 商品覆盖 4 大类 → ratio=80% 不触发 PARTIAL
    - 1 商品覆盖 1 大类 → ratio=20% 触发 PARTIAL
    - category='男士戒指' 反向归入 '指饰'"""

    def setUp(self):
        _reset_pool()
        import orchestrator.workflow as wf
        self.wf = wf
        self._orig = wf.read_skill_input

    def tearDown(self):
        self.wf.read_skill_input = self._orig
        for _ in range(5):
            try:
                os.unlink(_TEST_POOL_PATH)
                break
            except (PermissionError, FileNotFoundError):
                gc.collect()
                import time
                time.sleep(0.1)

    def _call(self, categories: list):
        # patch workflow 命名空间中的 read_skill_input（from data_source_adapter import 直接绑定）
        from data_source_adapter import DataResult

        def fake_read(skill_name, pattern="*_products.json"):
            return DataResult(status="OK", data=[
                {"product_name": f"测试{i}", "category": c}
                for i, c in enumerate(categories)])

        self.wf.read_skill_input = fake_read
        return self.wf._warn_category_coverage([])

    def test_大类全覆盖时无未覆盖大类(self):
        """多商品覆盖全部大类 → uncovered_categories 为空（2026-08-21 简化版）"""
        cov = self._call(["男士戒指", "项链", "手链", "皮带", "棒球帽",
                          "潮袜", "胸针", "屁帘", "方巾", "耳环"])
        self.assertEqual(cov["uncovered_categories"], [])

    def test_缺大类时列出未覆盖(self):
        """只有 1 大类 → uncovered_categories 列出其余大类（提醒不阻断）"""
        cov = self._call(["男士戒指"])
        self.assertNotIn("指饰", cov["uncovered_categories"])  # 戒指归入指饰
        self.assertIn("头饰", cov["uncovered_categories"])     # 其余大类列为未覆盖

    def test_小类不足3个时提醒(self):
        """单品词候选 <3 个 → low_supply_words 分组列出（2026-08-21 新增）"""
        cov = self._call(["男士戒指", "男士戒指", "男士戒指"])  # 3 个同品类
        self.assertNotIn("指饰", cov.get("low_supply_words", {}).get("指饰", []) or [])
        # 其他小类（如棒球帽）应为不足
        self.assertIn("棒球帽", cov.get("low_supply_words", {}).get("头饰", []))

    def test_2个商品小类不足3个时提醒(self):
        """审查 L1（8/21）：双重计数修复——2 个「男士戒指」商品 word_hits=2 <3 → 必须报指饰不足。
        修复前双重计数 word_hits=4 ≥3 误判达标，该用例可暴露 L1。"""
        cov = self._call(["男士戒指", "男士戒指"])
        self.assertIn("戒指", cov.get("low_supply_words", {}).get("指饰", []))

    def test_反向归类戒指入指饰(self):
        """审查 P2：category='男士戒指' 应经单品词'戒指'反向归入'指饰'"""
        cov = self._call(["男士戒指"])
        self.assertNotIn("指饰", cov["uncovered_categories"])

    def test_品类发现未执行时显式告警(self):
        """2026-08-23：品类发现检查点——无 raw_titles.json → status=NOT_EXECUTED + 告警
        （防止 Agent 静默跳过'大模型发现新小类'环节，店主不可见）"""
        import orchestrator.workflow as wf
        disc_dir = tempfile.mkdtemp(prefix="sel_disc_empty_")
        try:
            w = []
            r = wf._check_category_discovery(w, disc_dir=disc_dir)
            self.assertEqual(r["status"], "NOT_EXECUTED")
            self.assertFalse(r["executed"])
            self.assertTrue(any("品类发现" in x for x in w))
        finally:
            shutil.rmtree(disc_dir, ignore_errors=True)

    def test_品类发现有待确认候选时提示(self):
        """2026-08-23：pending_categories 有 new_candidates → status=PENDING_REVIEW + 候选词"""
        import orchestrator.workflow as wf
        disc_dir = tempfile.mkdtemp(prefix="sel_disc_pending_")
        try:
            with open(os.path.join(disc_dir, "raw_titles.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"data": [{"title": "机能风战术腰封"}]}, f,
                          ensure_ascii=False)
            with open(os.path.join(disc_dir, "pending_categories.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"_status": "PENDING_REVIEW",
                           "new_candidates": [{"word": "腰封",
                                               "supply_count": 12}]},
                          f, ensure_ascii=False)
            w = []
            r = wf._check_category_discovery(w, disc_dir=disc_dir)
            self.assertEqual(r["status"], "PENDING_REVIEW")
            self.assertIn("腰封", r["new_candidates"])
            self.assertTrue(any("新品类候选" in x for x in w))
        finally:
            shutil.rmtree(disc_dir, ignore_errors=True)

    def test_品类发现候选携带evidence链接(self):
        """2026-08-23：候选带 evidence（代表商品链接）→ 检查点输出 new_candidate_details，
        店主可点开实物判断是否纳入"""
        import orchestrator.workflow as wf
        disc_dir = tempfile.mkdtemp(prefix="sel_disc_evid_")
        try:
            with open(os.path.join(disc_dir, "raw_titles.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"data": [{"title": "卡通金属胸针 男女配饰"}]}, f,
                          ensure_ascii=False)
            with open(os.path.join(disc_dir, "pending_categories.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"_status": "PENDING_REVIEW",
                           "new_candidates": [{
                               "word": "卡通胸针", "supply_count": 21,
                               "evidence": {"title": "樱木花道卡通胸针",
                                            "url": "https://item.taobao.com/item.htm?id=1",
                                            "image": "https://img.alicdn.com/x.jpg"}}]},
                          f, ensure_ascii=False)
            w = []
            r = wf._check_category_discovery(w, disc_dir=disc_dir)
            details = r.get("new_candidate_details") or []
            self.assertEqual(len(details), 1)
            self.assertEqual(details[0]["word"], "卡通胸针")
            self.assertEqual(details[0]["supply_count"], 21)
            self.assertEqual(details[0]["evidence"]["url"],
                             "https://item.taobao.com/item.htm?id=1")
        finally:
            shutil.rmtree(disc_dir, ignore_errors=True)


class _FakeDao:
    """format_batch_report 用到的 dao 查询全部返回空（渲染回归测试用）"""

    def get_trends_by_batch(self, batch_id):
        return []

    def get_categories_by_batch(self, batch_id):
        return []

    def get_products_by_batch(self, batch_id):
        return []

    def numbered_recommended_products(self, batch_id):
        return []


class TestReportCoverageRender(unittest.TestCase):
    """审查 L5/L4（8/21）：品类覆盖提醒必须渲染进清单文档（format_batch_report 回归）。
    L4 修复前清单只有 data_missing，无 warnings/category_coverage——店主看不到覆盖提醒。"""

    def setUp(self):
        import orchestrator.report_formatter as rf
        self.rf = rf
        self._orig_base = rf.BASE_DIR
        self.tmp = tempfile.mkdtemp(prefix="sel_report_")
        rf.BASE_DIR = self.tmp  # 重定向输出目录，避免写真实 data/output

    def tearDown(self):
        self.rf.BASE_DIR = self._orig_base
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_summary(self, batch_id: str, coverage: dict):
        out_dir = os.path.join(self.tmp, "data", "output")
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, f"{batch_id}_summary.json"),
                  "w", encoding="utf-8") as f:
            json.dump({"status": "OK", "data_missing": [],
                       "category_coverage": coverage}, f, ensure_ascii=False)

    def test_覆盖缺口渲染进清单(self):
        """有未覆盖大类 + 小类不足 → 清单文档出现「品类覆盖提醒」段落"""
        self._write_summary("T_REP1", {
            "covered_categories": ["指饰", "头饰"], "total_categories": 10,
            "uncovered_categories": ["耳饰", "腕饰", "颈饰"],
            "low_supply_words": {"头饰": ["棒球帽", "渔夫帽"]},
        })
        report = self.rf.format_batch_report(_FakeDao(), "T_REP1")
        self.assertIn("品类覆盖提醒", report)
        self.assertIn("未覆盖大类（3/10）", report)
        self.assertIn("耳饰", report)
        self.assertIn("棒球帽", report)

    def test_无覆盖缺口输出ok行(self):
        """全部大类覆盖且小类达标 → 输出 ✅ 行（提醒段落仍存在，闭环可见）"""
        self._write_summary("T_REP2", {
            "covered_categories": ["指饰"], "total_categories": 10,
            "uncovered_categories": [], "low_supply_words": {},
        })
        report = self.rf.format_batch_report(_FakeDao(), "T_REP2")
        self.assertIn("品类覆盖提醒", report)
        self.assertIn("全部有候选", report)
        self.assertIn("均 ≥3 个", report)


class TestReportGate(unittest.TestCase):
    """品类选全硬门禁（2026-08-23 升级：候选+推荐双 10/10 全大类）：
    - 候选总数 < 30 → 拒绝
    - 候选大类覆盖 < 10 → 拒绝
    - 推荐大类覆盖 < 10 → 拒绝（2026-08-23 店主决策：清单每个大类都要有推荐）
    - 未覆盖大类无店主确认记录 → 拒绝；有记录（含 reasons）→ 放行
    - 豁免（报告记录）缺 reasons → 无效"""

    _ALL = ["头饰", "耳饰", "颈饰", "腕饰", "指饰", "腰饰",
            "脚部", "服饰小物", "挂饰", "颈巾方巾"]  # 2026-08-23：「其他」已删除，10 大类
    _ALL_BUT_ONE = _ALL[:-1]  # 9/10

    def _cov(self, covered, total_candidates=40, uncovered=None):
        return {"covered_categories": covered, "total_categories": 10,
                "total_candidates": total_candidates,
                "uncovered_categories": uncovered or
                [c for c in self._ALL if c not in covered]}

    def test_候选不足被拒(self):
        """16 候选（真实 W20260821F 情况）< 30 → 拒绝出清单"""
        import orchestrator.report_formatter as rf
        passed, reasons, _ = rf.check_report_gate({
            "covered_categories": ["头饰", "指饰"], "total_categories": 10,
            "total_candidates": 16, "uncovered_categories": [],
        })
        self.assertFalse(passed)
        self.assertTrue(any("候选商品仅 16" in r for r in reasons))

    def test_候选大类覆盖不足被拒(self):
        """候选覆盖 9/10（缺「颈巾方巾」）→ 2026-08-23 起不再豁免，拒绝"""
        import orchestrator.report_formatter as rf
        passed, reasons, _ = rf.check_report_gate(
            self._cov(self._ALL_BUT_ONE))
        self.assertFalse(passed)
        self.assertTrue(any("候选大类覆盖 9/10" in r for r in reasons))

    def test_候选全大类通过(self):
        """候选 10/10 + 推荐 10/10 → 通过"""
        import orchestrator.report_formatter as rf
        passed, reasons, _ = rf.check_report_gate(
            self._cov(self._ALL), recommended_categories=self._ALL)
        self.assertTrue(passed, f"应通过，reasons={reasons}")

    def test_推荐覆盖不足被拒(self):
        """候选 10/10 但推荐只覆盖 7 大类（耳饰/腕饰/挂饰缺）→ 拒绝。
        2026-08-23 店主决策核心：清单里每个大类都要有推荐商品"""
        import orchestrator.report_formatter as rf
        rec = ["头饰", "颈饰", "指饰", "腰饰", "脚部", "服饰小物", "颈巾方巾"]
        passed, reasons, _ = rf.check_report_gate(
            self._cov(self._ALL), recommended_categories=rec)
        self.assertFalse(passed)
        self.assertTrue(any("推荐覆盖不足" in r for r in reasons))
        self.assertTrue(any("耳饰" in r for r in reasons))

    def test_推荐覆盖不足有报告记录可放行(self):
        """推荐缺「耳饰」但店主确认记录原因（报告机制）→ 放行"""
        import orchestrator.report_formatter as rf
        exempt = os.path.join(tempfile.gettempdir(), "sel_exempt_rec.json")
        with open(exempt, "w", encoding="utf-8") as f:
            json.dump({"categories": ["耳饰"],
                       "reasons": {"耳饰": "男士耳钉供给少，仅 1 款设计感达标，其余无图"}},
                      f, ensure_ascii=False)
        try:
            rec = [c for c in self._ALL if c != "耳饰"]
            passed, reasons, _ = rf.check_report_gate(
                self._cov(self._ALL), exempt_path=exempt,
                recommended_categories=rec)
            self.assertTrue(passed, f"店主确认后应放行，reasons={reasons}")
        finally:
            os.unlink(exempt)

    def test_豁免文件缺原因视为无效(self):
        """审查 G2（8/21）：豁免文件 categories 有词但 reasons 缺对应原因 → 无效（拒绝）。
        防"记录原因防偷懒"被绕过：豁免必须显式记录原因"""
        import orchestrator.report_formatter as rf
        exempt = os.path.join(tempfile.gettempdir(), "sel_exempt_bad.json")
        with open(exempt, "w", encoding="utf-8") as f:
            json.dump({"categories": ["颈巾方巾"], "reasons": {}}, f,
                      ensure_ascii=False)
        try:
            passed, reasons, _ = rf.check_report_gate(
                self._cov(self._ALL_BUT_ONE), exempt_path=exempt)
            self.assertFalse(passed, "缺 reasons 的豁免应无效")
            self.assertTrue(any("缺 reasons" in r for r in reasons))
        finally:
            os.unlink(exempt)

    def test_豁免文件写不存在的类不能绕过推荐覆盖(self):
        """审查 H1（8/23）：豁免文件写"不存在的类"（不在 11 大类内）不得凑满 11 绕过门禁。
        推荐覆盖 10/11 缺「耳饰」+ 豁免"不存在的类" → 必须仍拒绝（真实缺失类未被豁免记录）"""
        import orchestrator.report_formatter as rf
        exempt = os.path.join(tempfile.gettempdir(), "sel_exempt_h1.json")
        with open(exempt, "w", encoding="utf-8") as f:
            json.dump({"categories": ["不存在的类"],
                       "reasons": {"不存在的类": "测试"}}, f, ensure_ascii=False)
        try:
            rec = [c for c in self._ALL if c != "耳饰"]  # 推荐缺耳饰
            passed, reasons, _ = rf.check_report_gate(
                self._cov(self._ALL), exempt_path=exempt,
                recommended_categories=rec)
            self.assertFalse(passed, "豁免不存在的类不得绕过推荐覆盖门禁")
            self.assertTrue(any("推荐覆盖不足" in r for r in reasons))
            self.assertTrue(any("耳饰" in r for r in reasons))
        finally:
            os.unlink(exempt)

    def test_无coverage数据视为通过(self):
        """历史批次无 coverage 字段 → 跳过门禁（不阻断历史清单重新生成）"""
        import orchestrator.report_formatter as rf
        passed, reasons, _ = rf.check_report_gate({})
        self.assertTrue(passed)
        self.assertEqual(reasons, [])

    def test_候选带图率不足被拒(self):
        """2026-08-23 修复：候选带图率 <80% → 拒绝（无图款视觉保守档上不了推荐线）"""
        import orchestrator.report_formatter as rf
        passed, reasons, _ = rf.check_report_gate({
            "covered_categories": ["头饰", "指饰", "腰饰", "脚部", "挂饰",
                                   "耳饰", "颈饰", "腕饰", "服饰小物", "颈巾方巾"],
            "total_categories": 10, "total_candidates": 30,
            "total_with_image": 20,  # 20/30 = 67% < 80%
            "uncovered_categories": [],
        })
        self.assertFalse(passed)
        self.assertTrue(any("带图率" in r for r in reasons))

    def test_候选带图率达标通过(self):
        """候选带图率 ≥80% → 通过（其余维度达标时）"""
        import orchestrator.report_formatter as rf
        passed, reasons, _ = rf.check_report_gate({
            "covered_categories": ["头饰", "指饰", "腰饰", "脚部", "挂饰",
                                   "耳饰", "颈饰", "腕饰", "服饰小物", "颈巾方巾"],
            "total_categories": 10, "total_candidates": 30,
            "total_with_image": 26,  # 26/30 = 87% ≥ 80%
            "uncovered_categories": [],
        }, recommended_categories=["头饰", "指饰", "腰饰", "脚部", "挂饰",
                                   "耳饰", "颈饰", "腕饰", "服饰小物", "颈巾方巾"])
        self.assertTrue(passed, f"带图率达标应通过，reasons={reasons}")

    def test_旧批次无带图字段视为通过(self):
        """V1.6.9 之前批次无 total_with_image → 不触发带图率校验（兼容历史）"""
        import orchestrator.report_formatter as rf
        passed, reasons, _ = rf.check_report_gate({
            "covered_categories": ["头饰", "指饰", "腰饰", "脚部", "挂饰",
                                   "耳饰", "颈饰", "腕饰", "服饰小物", "颈巾方巾"],
            "total_categories": 10, "total_candidates": 30,
            "uncovered_categories": [],
        }, recommended_categories=["头饰", "指饰", "腰饰", "脚部", "挂饰",
                                   "耳饰", "颈饰", "腕饰", "服饰小物", "颈巾方巾"])
        self.assertTrue(passed, f"旧批次应通过，reasons={reasons}")

    def test_推荐不再截断15个(self):
        """2026-08-23 修复：SCORECARD_MAX_PRODUCTS=None（不截断）——
        15 个截断会隐藏新补品类（耳饰/腕饰/挂饰）达标款，与门禁'推荐覆盖全大类'矛盾。
        33 个达标商品必须全部进入清单（实测 W20260823C：15 截断隐藏 18 个关键品类款）"""
        from config import SCORECARD_MAX_PRODUCTS
        self.assertIsNone(SCORECARD_MAX_PRODUCTS,
                          "SCORECARD_MAX_PRODUCTS 必须为 None（不截断推荐）")


if __name__ == "__main__":
    unittest.main()
