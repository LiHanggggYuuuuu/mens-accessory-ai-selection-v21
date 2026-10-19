"""
审核链路单元测试（依据代码审查报告 20260807 的 P0 问题设计）

覆盖：
1. 审查 2.1 编号映射：报告与审核编号基准一致（推荐商品才编号）
2. 审查 2.3 抖音前缀：第一步拒绝理由含"抖音"不被误判为第二步
3. 审查 2.2 状态机：终态不可回退、已拒绝不可复活、非法流转被拒绝
4. 审查 2.4 成本回退：商品无货源价时回退品类成本并入库

运行：python -m unittest discover -s tests -v
"""
import gc
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.dao import Dao  # noqa: E402
from orchestrator.approval_parser import apply_review, parse_review_command  # noqa: E402


def _safe_cleanup(db_path):
    """Windows 上 sqlite3 连接句柄延迟释放，重试删除"""
    for _ in range(5):
        try:
            if os.path.exists(db_path):
                os.unlink(db_path)
            return
        except PermissionError:
            gc.collect()
            import time
            time.sleep(0.1)


class ApprovalTestBase(unittest.TestCase):
    """临时库 + 构造含 PASS 商品的批次（模拟审查报告实证场景）"""

    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)  # 让 Dao 自行建库
        self.dao = Dao(self.db_path)
        self.batch = "BTEST"
        # 品类（供成本回退）
        self.dao.insert_category("男士钛钢项链", 90, 12, "+45%", 0.8, batch_id=self.batch)
        # 3 个商品：1 个 PASS（未推送）+ 2 个推荐
        self.dao.insert_product(
            product_name="未推送的PASS商品", category_id="男士钛钢项链",
            price=9.9, total_score=40, recommendation="PASS", batch_id=self.batch)
        self.dao.insert_product(
            product_name="推荐商品A", category_id="男士钛钢项链",
            price=39.9, total_score=80, recommendation="STRONG_BUY",
            batch_id=self.batch)
        self.dao.insert_product(
            product_name="推荐商品B", category_id="男士钛钢项链",
            price=49.9, total_score=75, recommendation="BUY", batch_id=self.batch)

    def tearDown(self):
        del self.dao
        gc.collect()
        _safe_cleanup(self.db_path)

    def _products(self):
        return self.dao.get_products_by_batch(self.batch)


class TestNumbering(ApprovalTestBase):
    """审查 2.1：编号基准必须与报告一致（只对推荐商品编号）"""

    def test_编号只覆盖推荐商品(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        self.assertEqual(len(numbered), 2)
        self.assertEqual(numbered[0]["number"], 1)
        self.assertEqual(numbered[1]["number"], 2)
        self.assertNotIn("未推送的PASS商品",
                         [i["product"]["product_name"] for i in numbered])

    def test_审核按推荐编号命中(self):
        # 用户按报告发 ✅ 2 → 应命中"推荐商品B"，而不是 PASS 商品
        result = apply_review(self.dao, self.batch, "✅ 2")
        self.assertEqual(result["action"], "CROSS_PLATFORM_APPROVE")
        self.assertEqual(len(result["updated"]), 1)
        self.assertEqual(result["updated"][0]["product"], "推荐商品B")
        # PASS 商品保持 PENDING
        pass_prod = [p for p in self._products()
                     if p["product_name"] == "未推送的PASS商品"][0]
        self.assertEqual(pass_prod["status"], "PENDING")


class TestDouyinPrefix(ApprovalTestBase):
    """审查 2.3：抖音前缀只认"指令开头"，拒绝理由里的"抖音"不误判"""

    def test_拒绝理由含抖音属于第一步(self):
        parsed = parse_review_command("❌ 1 抖音上不火")
        self.assertEqual(parsed["action"], "REJECT")
        self.assertEqual(parsed["status"], "REJECTED")

    def test_抖音开头才是第二步(self):
        parsed = parse_review_command("抖音✅ 1")
        self.assertEqual(parsed["action"], "FULLY_APPROVE")
        parsed2 = parse_review_command("抖音❌ 2 理由: 内容冷门")
        self.assertEqual(parsed2["action"], "DOUYIN_REJECT")

    def test_全部指令区分抖音与非抖音(self):
        self.assertEqual(parse_review_command("全部通过")["action"], "ALL_APPROVE")
        self.assertEqual(parse_review_command("抖音全部通过")["action"], "ALL_FULLY_APPROVE")


class TestMessage(ApprovalTestBase):
    """审查 4.1：审核 message 成功与失败信息拼接，不互相覆盖（防失败提示丢失）"""

    def test_部分成功与超范围并存(self):
        # 批次 2 个推荐商品；✅ 1,99 → 1 成功 + 99 超范围，两条信息都必须出现
        result = apply_review(self.dao, self.batch, "✅ 1,99")
        self.assertEqual(len(result["updated"]), 1)
        self.assertIn("已更新 1 个商品", result["message"])
        self.assertIn("未处理", result["message"])
        self.assertIn("编号 99", result["message"])

    def test_全部失败提示不丢失(self):
        # 全部超范围 → 无成功项，失败提示仍完整
        result = apply_review(self.dao, self.batch, "✅ 99")
        self.assertEqual(len(result["updated"]), 0)
        self.assertIn("未处理", result["message"])
        self.assertIn("编号 99", result["message"])
        self.assertNotIn("已更新 0", result["message"])  # 无成功时不出现成功文案

    def test_非法流转提示保留(self):
        # 商品 1 推到终态 FULLY_APPROVED 后再 ✅ → 拒绝提示应保留
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED", batch_id=self.batch)
        self.dao.update_product_status(pid, "FULLY_APPROVED", batch_id=self.batch)
        result = apply_review(self.dao, self.batch, "✅ 1")
        self.assertEqual(len(result["updated"]), 0)
        self.assertIn("不允许流转", result["message"])
        self.assertIn("未处理", result["message"])


class TestResume(ApprovalTestBase):
    """审查 L1（8/23 全量审计）：「🔄 重新分析」返回 RESUME + resume_batch，
    cmd_review 据此触发 run_workflow 重跑（修复前半实现：只打印不执行）"""

    def test_重新分析返回RESUME与批次(self):
        result = apply_review(self.dao, self.batch, "🔄 重新分析")
        self.assertEqual(result["action"], "RESUME")
        self.assertEqual(result["resume_batch"], self.batch)
        self.assertIn("重新分析", result["message"])

    def test_重跑触发词也识别(self):
        result = apply_review(self.dao, self.batch, "重跑")
        self.assertEqual(result["action"], "RESUME")
        self.assertEqual(result["resume_batch"], self.batch)


class TestStateMachine(ApprovalTestBase):
    """审查 2.2：状态机流转白名单"""

    def test_正常流转(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.assertTrue(self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED",
                                                       batch_id=self.batch))
        self.assertTrue(self.dao.update_product_status(pid, "FULLY_APPROVED",
                                                       batch_id=self.batch))
        p = [x for x in self._products() if x["id"] == pid][0]
        self.assertEqual(p["status"], "FULLY_APPROVED")
        self.assertTrue(p["douyin_verified"])

    def test_终态不可回退(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED", batch_id=self.batch)
        self.dao.update_product_status(pid, "FULLY_APPROVED", batch_id=self.batch)
        # FULLY_APPROVED 后再 ✅ → 拒绝（返回 False，状态不变）
        ok = self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED", batch_id=self.batch)
        self.assertFalse(ok)
        p = [x for x in self._products() if x["id"] == pid][0]
        self.assertEqual(p["status"], "FULLY_APPROVED")

    def test_已拒绝不可复活(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[1]["product"]["id"]
        self.dao.update_product_status(pid, "REJECTED", batch_id=self.batch)
        # REJECTED 后再 抖音✅ → 拒绝
        ok = self.dao.update_product_status(pid, "FULLY_APPROVED", batch_id=self.batch)
        self.assertFalse(ok)
        p = [x for x in self._products() if x["id"] == pid][0]
        self.assertEqual(p["status"], "REJECTED")

    def test_跳步被拒绝(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        # PENDING 直接 抖音✅ → 拒绝（必须先跨平台通过）
        ok = self.dao.update_product_status(pid, "FULLY_APPROVED", batch_id=self.batch)
        self.assertFalse(ok)


class TestIdempotentUpsert(unittest.TestCase):
    """审查 S3（8/21）：幂等 upsert + 编号漂移修复的回归防线"""

    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        self.input_dir = tempfile.mkdtemp(prefix="sel_input_")
        skill_dir = os.path.join(self.input_dir, "product-scorecard")
        os.makedirs(skill_dir, exist_ok=True)
        # 候选商品：高分商品（STRONG_BUY 档）
        with open(os.path.join(skill_dir, "real_products.json"), "w", encoding="utf-8") as f:
            json.dump([{
                "product_name": "钛钢嘻哈戒指",
                "category": "男士戒指",
                "price": 88.0,
                "sales_volume": 500,
                "competition_count": 6,
                "video_count": 80,
                "positive_rate": 0.9,
                "negative_signals": [],
            }], f, ensure_ascii=False)
        with open(os.path.join(skill_dir, "real_visual.json"), "w", encoding="utf-8") as f:
            json.dump([{
                "product_name": "钛钢嘻哈戒指",
                "status": "ok",
                "visual_score": 18,
                "design_score": 9, "texture_score": 9, "size_score": 0,
                "has_size_param": False, "style_tag": "嘻哈",
            }], f, ensure_ascii=False)

    def tearDown(self):
        _safe_cleanup(self.db_path)
        import shutil
        shutil.rmtree(self.input_dir, ignore_errors=True)

    def _run_scorecard(self, batch: str):
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "skills", "product-scorecard", "scripts", "scorecard.py")
        env = dict(os.environ)
        env["SELECTION_INPUT_DIR"] = self.input_dir
        env["SELECTION_DB_PATH"] = self.db_path
        proc = subprocess.run(
            [sys.executable, script, "--batch-id", batch, "--db-path", self.db_path],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, msg=f"scorecard 崩溃: {proc.stderr[:300]}")
        return json.loads(proc.stdout)

    def test_同批跑两次仅一行入库(self):
        """审查 S3：同批次跑 2 次 → products 表仅 1 行（防重复入库）"""
        self._run_scorecard("IDEM1")
        self._run_scorecard("IDEM1")
        dao = Dao(self.db_path)
        rows = [p for p in dao.get_products_by_batch("IDEM1")
                if p["product_name"] == "钛钢嘻哈戒指"]
        self.assertEqual(len(rows), 1, "幂等失败：同批次重复入库")

    def test_重跑货源缺失清空旧成本(self):
        """审查 S2：同批重跑时货源缺失（None）→ DB 旧成本被清空，不残留展示"""
        # 先手动造一条带旧成本的记录（模拟上一轮有货源）
        dao = Dao(self.db_path)
        pid = dao.insert_product(
            product_name="钛钢嘻哈戒指", batch_id="IDEM3",
            price=88.0, sourcing_cost=3.5, recommendation="BUY", status="PENDING")
        self.assertEqual([p for p in dao.get_products_by_batch("IDEM3")
                          if p["product_name"] == "钛钢嘻哈戒指"][0]["sourcing_cost"], 3.5)
        # 重跑 scorecard（本次无货源数据 → cost 为 None → force_none 清空）
        self._run_scorecard("IDEM3")
        row = [p for p in dao.get_products_by_batch("IDEM3")
               if p["product_name"] == "钛钢嘻哈戒指"][0]
        self.assertIsNone(row["sourcing_cost"], "重跑货源缺失时旧成本应清空（不残留）")

    def test_重跑缺source_platform不覆盖已有平台(self):
        """审查 R1（8/21 复核）：幂等命中时输入缺 source_platform → 保留 DB 真实平台，
        不被"未知"覆盖（数据源留痕不丢失）"""
        dao = Dao(self.db_path)
        pid = dao.insert_product(
            product_name="钛钢嘻哈戒指", batch_id="IDEM4",
            price=88.0, sourcing_cost=3.5, recommendation="BUY",
            status="PENDING", source_platform="淘宝")
        # 输入 JSON 缺 source_platform 字段（模拟仅修补链接的重跑）
        with open(os.path.join(self.input_dir, "product-scorecard", "real_products.json"),
                  "w", encoding="utf-8") as f:
            json.dump([{
                "product_name": "钛钢嘻哈戒指",
                "category": "男士戒指",
                "price": 88.0,
                "sales_volume": 500,
                "competition_count": 6,
                "video_count": 80,
                "positive_rate": 0.9,
                "negative_signals": [],
                # 注意：故意不含 source_platform
            }], f, ensure_ascii=False)
        self._run_scorecard("IDEM4")
        row = [p for p in dao.get_products_by_batch("IDEM4")
               if p["product_name"] == "钛钢嘻哈戒指"][0]
        self.assertEqual(row["source_platform"], "淘宝",
                         "输入缺 source_platform 时不得覆盖 DB 中已有平台")

    def test_已审核商品重评降PASS保留推荐编号(self):
        """审查 S1：FULLY_APPROVED 商品重评后仍保留原 recommendation（编号不漂移）"""
        out1 = self._run_scorecard("IDEM2")
        dao = Dao(self.db_path)
        row = [p for p in dao.get_products_by_batch("IDEM2")
               if p["product_name"] == "钛钢嘻哈戒指"][0]
        # 动态记录首次推荐结论（BUY/STRONG_BUY 皆可），后续断言保留它
        orig_rec = row["recommendation"]
        self.assertIn(orig_rec, ("STRONG_BUY", "BUY"))
        self.assertTrue(len(out1["products"]) >= 1, "首次评分应推荐该商品")
        # 审核到终态
        self.assertTrue(dao.update_product_status(row["id"], "CROSS_PLATFORM_APPROVED",
                                                  batch_id="IDEM2"))
        self.assertTrue(dao.update_product_status(row["id"], "FULLY_APPROVED",
                                                  batch_id="IDEM2"))
        # 重评：评分降到 PASS 档（把视觉分改为 0 → total 下降），但仍保留推荐结论
        with open(os.path.join(self.input_dir, "product-scorecard", "real_visual.json"),
                  "w", encoding="utf-8") as f:
            json.dump([{
                "product_name": "钛钢嘻哈戒指",
                "status": "ok",
                "visual_score": 0,
                "design_score": 0, "texture_score": 0, "size_score": 0,
                "has_size_param": False, "style_tag": "嘻哈",
            }], f, ensure_ascii=False)
        out2 = self._run_scorecard("IDEM2")
        row2 = [p for p in dao.get_products_by_batch("IDEM2")
                if p["product_name"] == "钛钢嘻哈戒指"][0]
        # 核心断言：已审核商品推荐结论保留（编号基准不漂移）
        self.assertEqual(row2["status"], "FULLY_APPROVED", "审核状态不得被覆盖")
        self.assertEqual(row2["recommendation"], orig_rec,
                         "已审核商品重评不得降 PASS（编号会漂移）")
        # 仍出现在推荐编号视图中
        numbered = dao.numbered_recommended_products("IDEM2")
        names = [i["product"]["product_name"] for i in numbered]
        self.assertIn("钛钢嘻哈戒指", names, "已通过商品不应从清单消失")
        # 重评后评分应下降（证明评分字段确实更新了，只是推荐结论保留）
        self.assertLess(row2["total_score"], row["total_score"])
        self.assertIsNotNone(out2, "scorecard 应正常输出")


class TestCostFallback(unittest.TestCase):
    """复审核查 3.3：真·调用 scorecard 脚本验证 2.4 成本回退入库（不再手工模拟）"""

    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        self.input_dir = tempfile.mkdtemp(prefix="sel_input_")
        skill_dir = os.path.join(self.input_dir, "product-scorecard")
        os.makedirs(skill_dir, exist_ok=True)
        # 候选商品：不带 sourcing_cost（触发品类成本回退）；带口碑字段
        with open(os.path.join(skill_dir, "real_products.json"), "w", encoding="utf-8") as f:
            json.dump([{
                "product_name": "极简钛钢男士项链",
                "category": "男士钛钢项链",
                "price": 39.9,
                "sales_volume": 12000,
                "competition_count": 12,
                "video_count": 100,
                "differentiation_flags": [],
                "positive_rate": 0.92,
                "negative_signals": [],
            }], f, ensure_ascii=False)
        # 视觉评估结果（v1.2 视觉维度）
        with open(os.path.join(skill_dir, "real_visual.json"), "w", encoding="utf-8") as f:
            json.dump([{
                "product_name": "极简钛钢男士项链",
                "status": "ok",
                "visual_score": 16,
                "design_score": 7, "texture_score": 7, "size_score": 2,
                "has_size_param": True, "style_tag": "极简",
            }], f, ensure_ascii=False)
        # 品类记录：estimated_cost 已由 Skill 3 更新为 3.5
        dao = Dao(self.db_path)
        dao.insert_category("男士钛钢项链", 90, 12, "+45%", 0.8,
                            estimated_cost=3.5, expected_margin=0.88,
                            batch_id="BT")

    def tearDown(self):
        _safe_cleanup(self.db_path)
        import shutil
        shutil.rmtree(self.input_dir, ignore_errors=True)

    def test_scorecard回退品类成本并入库(self):
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "skills", "product-scorecard", "scripts", "scorecard.py")
        env = dict(os.environ)
        env["SELECTION_INPUT_DIR"] = self.input_dir
        env["SELECTION_DB_PATH"] = self.db_path
        proc = subprocess.run(
            [sys.executable, script, "--batch-id", "BT", "--db-path", self.db_path],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, msg=f"scorecard 崩溃: {proc.stderr[:300]}")
        out = json.loads(proc.stdout)
        self.assertEqual(out["status"], "OK")
        self.assertEqual(len(out["products"]), 1)
        # 断言：入库的成本 = 回退后的品类成本 3.5（而非 None）
        self.assertEqual(out["products"][0]["sourcing_cost"], 3.5)
        # 数据库断言
        dao = Dao(self.db_path)
        saved = [p for p in dao.get_products_by_batch("BT")
                 if p["product_name"] == "极简钛钢男士项链"][0]
        self.assertEqual(saved["sourcing_cost"], 3.5)
        # 置信度应为 HIGH（成本补齐）
        self.assertEqual(saved["confidence_level"], "HIGH")
        # 审查 2.4：直接断言六维分数入库值（防止算分公式错但链路不崩仍绿）
        self.assertEqual(saved["visual_score"], 16)
        self.assertEqual(saved["reputation_score"], 20)


class TestRevoke(ApprovalTestBase):
    """Q3 (2026-08-31)：审核撤回——版本化纠错（补上"手滑审错"的补偿通道）"""

    def test_撤回指令解析(self):
        parsed = parse_review_command("撤回 1,3 理由: 审核错误")
        self.assertEqual(parsed["action"], "REVOKE")
        self.assertEqual(parsed["numbers"], [1, 3])
        self.assertEqual(parsed["reason"], "审核错误")

    def test_审核通过后撤回保留原状态(self):
        """撤回不改写历史：status 保留（CROSS_PLATFORM_APPROVED），仅打撤回标记"""
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED", batch_id=self.batch)
        result = apply_review(self.dao, self.batch, "撤回 1 理由: 手滑通过")
        self.assertEqual(len(result["updated"]), 1)
        self.assertEqual(result["updated"][0]["status"], "REVOKED")
        p = [x for x in self._products() if x["id"] == pid][0]
        self.assertIsNotNone(p["retracted_at"], "撤回应打时间戳标记")
        self.assertEqual(p["status"], "CROSS_PLATFORM_APPROVED", "原审核状态不得改写")
        logs = self.dao.get_review_logs()
        self.assertIn("REVOKED", [l["action"] for l in logs], "撤回必须留审计日志")

    def test_撤回必须附理由(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED", batch_id=self.batch)
        result = apply_review(self.dao, self.batch, "撤回 1")
        self.assertEqual(len(result["updated"]), 0)
        self.assertIn("必须附理由", result["message"])

    def test_批次号不一致拒绝执行(self):
        result = apply_review(self.dao, self.batch, "撤回 1 批次: OTHER 理由: 审错批次")
        self.assertEqual(len(result["updated"]), 0)
        self.assertIn("不一致", result["message"])

    def test_PENDING不可撤回(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]  # 仍为 PENDING
        self.assertFalse(self.dao.retract_product(pid, "测试"))
        p = [x for x in self._products() if x["id"] == pid][0]
        self.assertIsNone(p["retracted_at"])

    def test_已撤回不可重复撤回(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED", batch_id=self.batch)
        self.dao.update_product_status(pid, "FULLY_APPROVED", batch_id=self.batch)
        self.assertTrue(self.dao.retract_product(pid, "第一次撤回", self.batch))
        self.assertFalse(self.dao.retract_product(pid, "第二次撤回", self.batch))

    def test_撤回商品禁止任何流转_P1(self):
        """审查 P1 (2026-08-31)：撤回的 CROSS 商品不得被「抖音✅」推成 FULLY_APPROVED——
        撤回标记必须真正冻结商品，否则 Q3 纠错半失效"""
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        # CROSS 通过 → 店主撤回（CROSS 场景是 P1 漏洞所在）
        self.assertTrue(self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED",
                                                       batch_id=self.batch))
        self.assertTrue(self.dao.retract_product(pid, "审错了", self.batch))
        # 撤回后：抖音✅ 推进必须被拒绝
        ok = self.dao.update_product_status(pid, "FULLY_APPROVED", batch_id=self.batch)
        self.assertFalse(ok, "撤回商品禁止任何状态流转（含抖音推进）")
        p = [x for x in self._products() if x["id"] == pid][0]
        self.assertEqual(p["status"], "CROSS_PLATFORM_APPROVED", "状态不得被推进")
        self.assertIsNotNone(p["retracted_at"], "撤回标记必须保留")
        # 撤回后：跨平台重新审核也必须被拒绝
        ok2 = self.dao.update_product_status(pid, "REJECTED", batch_id=self.batch)
        self.assertFalse(ok2, "撤回商品连重新拒绝也不允许（必须先恢复）")
        # 走恢复 → 才可重新流转（PENDING → CROSS → FULLY 两步）
        self.assertTrue(self.dao.recover_product(pid, "重新审核", self.batch))
        self.assertTrue(self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED",
                                                       batch_id=self.batch))
        self.assertTrue(self.dao.update_product_status(pid, "FULLY_APPROVED",
                                                       batch_id=self.batch))

    def test_恢复重置抖音验证标记_P3(self):
        """审查 P3 (2026-08-31)：恢复打回 PENDING 时 douyin_verified 必须重置，
        避免 PENDING + 已抖音验证 的矛盾状态"""
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED", batch_id=self.batch)
        self.dao.update_product_status(pid, "FULLY_APPROVED", batch_id=self.batch)
        self.assertTrue(self.dao.retract_product(pid, "撤回", self.batch))
        self.assertTrue(self.dao.recover_product(pid, "重审", self.batch))
        p = [x for x in self._products() if x["id"] == pid][0]
        self.assertFalse(p["douyin_verified"], "恢复为 PENDING 后抖音验证标记必须为 FALSE")


class TestMissingDims(unittest.TestCase):
    """Q1 (2026-08-31)：未验证维不再伪装成 8 分——标记 missing_dims、按 0 分计、置信度降档"""

    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        self.input_dir = tempfile.mkdtemp(prefix="sel_input_")
        os.makedirs(os.path.join(self.input_dir, "product-scorecard"), exist_ok=True)

    def tearDown(self):
        _safe_cleanup(self.db_path)
        import shutil
        shutil.rmtree(self.input_dir, ignore_errors=True)

    def _run_scorecard(self, batch: str):
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "skills", "product-scorecard", "scripts", "scorecard.py")
        env = dict(os.environ)
        env["SELECTION_INPUT_DIR"] = self.input_dir
        env["SELECTION_DB_PATH"] = self.db_path
        proc = subprocess.run(
            [sys.executable, script, "--batch-id", batch, "--db-path", self.db_path],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, msg=f"scorecard 崩溃: {proc.stderr[:300]}")
        return json.loads(proc.stdout)

    def _write_products(self, product: dict):
        with open(os.path.join(self.input_dir, "product-scorecard", "real_products.json"),
                  "w", encoding="utf-8") as f:
            json.dump([product], f, ensure_ascii=False)

    def test_视觉缺失标记并计0分(self):
        """无 *_visual.json → missing_dims 含"视觉"、visual_score=0、置信度 MEDIUM"""
        self._write_products({
            "product_name": "无视觉评估商品", "category": "男士戒指",
            "price": 88.0, "sales_volume": 500,
            "competition_count": 6, "video_count": 80,
            "positive_rate": 0.9, "negative_signals": [],
        })
        self._run_scorecard("MD1")
        row = [p for p in Dao(self.db_path).get_products_by_batch("MD1")
               if p["product_name"] == "无视觉评估商品"][0]
        md = json.loads(row["missing_dims"])
        self.assertIn("视觉", md)
        self.assertNotIn("口碑", md)
        self.assertEqual(row["visual_score"], 0, "未验证维按保守 0 分计（不再伪装成 8 分）")
        self.assertEqual(row["reputation_score"], 20, "有口碑数据时正常计分不受影响")
        self.assertEqual(row["confidence_level"], "MEDIUM", "缺失维应触发置信度降档")
        self.assertEqual(row["uncertainty"], 10, "视觉缺失 → 区间半宽 = 视觉满分 20 / 2")

    def test_口碑缺失标记并计0分(self):
        """无 positive_rate → missing_dims 含"口碑"、reputation_score=0"""
        self._write_products({
            "product_name": "无口碑评估商品", "category": "男士戒指",
            "price": 88.0, "sales_volume": 500,
            "competition_count": 6, "video_count": 80,
        })
        with open(os.path.join(self.input_dir, "product-scorecard", "real_visual.json"),
                  "w", encoding="utf-8") as f:
            json.dump([{
                "product_name": "无口碑评估商品", "status": "ok", "visual_score": 18,
                "design_score": 9, "texture_score": 9, "size_score": 0,
                "has_size_param": False, "style_tag": "嘻哈",
            }], f, ensure_ascii=False)
        self._run_scorecard("MD2")
        row = [p for p in Dao(self.db_path).get_products_by_batch("MD2")
               if p["product_name"] == "无口碑评估商品"][0]
        md = json.loads(row["missing_dims"])
        self.assertIn("口碑", md)
        self.assertEqual(row["reputation_score"], 0)
        self.assertEqual(row["visual_score"], 18, "有视觉数据时正常计分不受影响")


class TestManualFixAndRecover(ApprovalTestBase):
    """限制1/限制2 (2026-08-31)：人工修正维度分 + 撤回后恢复审核"""

    def test_修正指令解析(self):
        parsed = parse_review_command("修正 1 视觉 16 理由: 已复核")
        self.assertEqual(parsed["action"], "FIX")
        self.assertEqual(parsed["numbers"], [1])
        self.assertEqual(parsed["dim"], "视觉")
        self.assertEqual(parsed["score"], 16)
        self.assertEqual(parsed["reason"], "已复核")

    def test_修正重算总分与推荐(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        before = [x for x in self._products() if x["id"] == pid][0]
        fix = self.dao.fix_product_dimension(pid, "视觉", 16, "复核通过", self.batch)
        self.assertTrue(fix["ok"])
        after = [x for x in self._products() if x["id"] == pid][0]
        old_v = before["visual_score"] or 0
        self.assertEqual(after["visual_score"], 16)
        self.assertAlmostEqual(after["total_score"],
                               before["total_score"] + (16 - old_v))
        # 修正后 recommendation 按新总分重算（16 分视觉拉高 → 至少 BUY）
        self.assertIn(after["recommendation"], ("STRONG_BUY", "BUY"))
        # review_logs 记录 MANUAL_FIX 且含「视觉:旧→16」
        logs = self.dao.get_review_logs()
        fix_log = [l for l in logs if l["action"] == "MANUAL_FIX"]
        self.assertEqual(len(fix_log), 1)
        self.assertIn(f"视觉:{old_v}→16", fix_log[0]["user_comment"])

    def test_修正分数范围校验(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.assertFalse(self.dao.fix_product_dimension(pid, "视觉", 25)["ok"])
        self.assertFalse(self.dao.fix_product_dimension(pid, "口碑", -1)["ok"])
        self.assertFalse(self.dao.fix_product_dimension(pid, "不存在", 10)["ok"])

    def test_修正清除missing_dims标记(self):
        # 先给商品打上 missing_dims=["视觉"]，修正后该维应被移除
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.dao.update_product_scores(pid, missing_dims=["视觉"], uncertainty=10)
        fix = self.dao.fix_product_dimension(pid, "视觉", 16, "复核", self.batch)
        self.assertTrue(fix["ok"])
        row = [x for x in self._products() if x["id"] == pid][0]
        md = json.loads(row["missing_dims"]) if row["missing_dims"] else []
        self.assertNotIn("视觉", md, "人工复核后该维不再是未验证")
        self.assertEqual(row["uncertainty"], 0, "无剩余缺失维 → 区间归零")

    def test_恢复指令解析与执行(self):
        parsed = parse_review_command("恢复 1 理由: 重新审核")
        self.assertEqual(parsed["action"], "RECOVER")
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.dao.update_product_status(pid, "CROSS_PLATFORM_APPROVED", batch_id=self.batch)
        self.assertTrue(self.dao.retract_product(pid, "手滑", self.batch))
        self.assertTrue(self.dao.recover_product(pid, "重新审核", self.batch))
        row = [x for x in self._products() if x["id"] == pid][0]
        self.assertEqual(row["status"], "PENDING", "恢复后重新进入待审")
        self.assertIsNone(row["retracted_at"])
        logs = self.dao.get_review_logs()
        self.assertIn("RECOVER", [l["action"] for l in logs])

    def test_未撤回不可恢复(self):
        numbered = self.dao.numbered_recommended_products(self.batch)
        pid = numbered[0]["product"]["id"]
        self.assertFalse(self.dao.recover_product(pid, "测试", self.batch))


if __name__ == "__main__":
    unittest.main()
