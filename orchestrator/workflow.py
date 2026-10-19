"""
编排工作流 - 男士配饰 AI 选品系统核心编排器

职责（PRD 6.6 / 8.1 / 8.2）：
- 按 Skill 1 -> 2 -> 3 -> 4 -> 5 顺序编排，链式依赖
- 指数退避重试机制（应对数据源 API 频率限制）
- 单 Skill 失败不崩溃：跳过 + 标注"数据缺失" + 汇总告警
- 输出批次号 batch_id，供审核闭环定位

数据流约定：
- 真实数据由 Agent（LLM）通过 MCP 连接器抓取后写入
  data/input/{skill_name}/ 目录；本编排器只运行算法脚本、收集结果。
- 连接器未接入时对应 Skill 返回 DATA_MISSING，工作流继续，绝不伪造数据。
"""
import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from db.dao import Dao  # noqa: E402
from data_source_adapter import probe_connectors, read_skill_input  # noqa: E402

# Skill 执行链: (名称, 脚本路径, 前置输入)
SKILL_CHAIN = [
    ("cross-platform-trend-insight", "skills/cross-platform-trend-insight/scripts/trend_extractor.py",
     "cross-platform-trend-insight"),
    ("category-opportunity", "skills/category-opportunity/scripts/opportunity_calc.py",
     "category-opportunity"),
    ("pricing-analyzer", "skills/pricing-analyzer/scripts/pricing_calc.py",
     "pricing-analyzer"),
    ("product-scorecard", "skills/product-scorecard/scripts/scorecard.py",
     "product-scorecard"),
    ("competitor-monitor", "skills/competitor-monitor/scripts/competitor_diff.py",
     "competitor-monitor"),
]
# 系统审查 3.2：可选环节——竞品监控无输入属正常（不占 PARTIAL、不进 data_missing），
# 仅 warnings 提示；如需启用由定时任务抓取竞品店铺数据
OPTIONAL_SKILLS = {"competitor-monitor"}

MAX_RETRIES = 3
BACKOFF_BASE = 1.0  # 指数退避基数: 1s -> 2s -> 4s


def new_batch_id() -> str:
    """审查 3.7：批次号加随机后缀，避免同秒重跑冲突（手动+自动化并发混批）"""
    return "B" + datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:4]


def run_script(script: str, args: list, timeout: int = 300) -> (int, str):
    """运行 Skill 算法脚本。
    审查 3.8：脚本只读本地 JSON（无网络调用），确定性失败重试无意义——
    仅对 TimeoutExpired（可能是瞬时系统负载）做指数退避重试。"""
    cmd = [sys.executable, os.path.join(BASE_DIR, script)] + args
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                timeout=timeout, cwd=BASE_DIR,
            )
            if proc.returncode == 0:
                return 0, proc.stdout
            # 非超时失败：确定性错误（数据问题/语法错误），不重试
            return 1, (proc.stderr.strip() or proc.stdout.strip())
        except subprocess.TimeoutExpired:
            if attempt < MAX_RETRIES:
                wait = BACKOFF_BASE * (2 ** (attempt - 1))
                time.sleep(wait)
                continue
            return 1, f"脚本执行超时(>{timeout}s)"
    return 1, "未知错误"


def parse_output(stdout: str) -> dict:
    """解析脚本 stdout 中的 JSON"""
    try:
        # 提取最后一段 JSON
        lines = stdout.strip().splitlines()
        for i in range(len(lines) - 1, -1, -1):
            line = lines[i]
            if line.startswith("{"):
                return json.loads(line)
        return json.loads(stdout)
    except json.JSONDecodeError:
        return {"status": "ERROR", "message": f"脚本输出解析失败: {stdout[:200]}"}


def _check_category_discovery(warnings: list, disc_dir: str = None) -> dict:
    """品类发现检查点（2026-08-23 店主指出"大模型发现新小类没体现"）：
    category_discover.py 是独立脚本，workflow 之前零接入——跑没跑、发现几个新候选
    全靠 Agent 自觉，店主不可见。此函数检查 data/input/category-discovery/ 下的
    raw_titles.json（方向词搜索标题样本）与 pending_categories.json（LLM 提取+供给验证结果），
    输出「品类发现状态」供 summary/清单展示；未执行时显式告警（防静默跳过）。
    disc_dir 可注入（测试用临时目录隔离，默认项目 data/input/category-discovery）。"""
    import os
    disc_dir = disc_dir or os.path.join(BASE_DIR, "data", "input", "category-discovery")
    raw_path = os.path.join(disc_dir, "raw_titles.json")
    pending_path = os.path.join(disc_dir, "pending_categories.json")
    result = {"executed": False, "titles": 0, "new_candidates": [],
              "status": "NOT_EXECUTED"}
    try:
        if os.path.exists(raw_path):
            with open(raw_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            titles = raw.get("data") or []
            result["executed"] = True
            result["titles"] = len(titles)
            result["status"] = "EXECUTED"
        if os.path.exists(pending_path):
            with open(pending_path, "r", encoding="utf-8") as f:
                pending = json.load(f)
            # 2026-08-23：候选携带 evidence（代表商品链接），供店主过目判断
            cands = [c.get("word") for c in pending.get("new_candidates", [])
                     if isinstance(c, dict) and c.get("word")]
            result["new_candidates"] = cands
            result["new_candidate_details"] = [
                {k: c.get(k) for k in ("word", "supply_count", "evidence")}
                for c in pending.get("new_candidates", [])
                if isinstance(c, dict) and c.get("word")]
            if cands:
                result["status"] = "PENDING_REVIEW"
        if not result["executed"]:
            warnings.append(
                "🆕 品类发现：本轮未执行「方向词→LLM 提取新品类」流程（缺少 "
                "data/input/category-discovery/raw_titles.json）。"
                "按流程应先搜大类方向词→LLM 从标题提取新品类→供给验证→店主过目，"
                "动态扩充才会发生。")
        elif result["new_candidates"]:
            warnings.append(
                f"🆕 品类发现：本轮发现 {len(result['new_candidates'])} 个新品类候选"
                f"（{'、'.join(result['new_candidates'][:5])}），待店主过目确认。")
        return result
    except Exception:  # noqa: BLE001
        return result


def _warn_low_field_coverage(warnings: list, data_missing: list) -> None:
    """系统审查 3.3：候选商品关键字段覆盖率统计——低于阈值显式告警，
    避免口碑/竞争/内容缺失时只走静默保守档（用户不直观）。"""
    try:
        result = read_skill_input("product-scorecard", pattern="*_products.json")
        if not result.is_ok():
            return
        products = [p for p in result.data
                    if isinstance(p, dict) and p.get("product_name")]
        if not products:
            return
        n = len(products)
        for field, label in (("positive_rate", "口碑(positive_rate)"),
                             ("competition_count", "竞争(competition_count)"),
                             ("video_count", "内容(video_count)")):
            cov = sum(1 for p in products if p.get(field) is not None) / n
            if cov < 0.5:
                warnings.append(
                    f"⚠️ 候选商品字段覆盖率偏低：{label} 仅 {cov:.0%}（{int(cov*n)}/{n}）。"
                    f"缺失商品该维度将走保守档、置信度降档。")
    except Exception:  # noqa: BLE001
        pass


def _warn_category_coverage(warnings: list) -> dict:
    """品类覆盖度检查（2026-08-21 店主决策简化版）：
    不做比例门禁，改为"双清单提醒"——
    A. 大类全覆盖：11 大类必须都有候选，缺哪个列哪个（提醒，不阻断）
    B. 每小类 ≥3 个：每个大类下每个单品词至少 3 个候选，不足的列出（提醒，不阻断）
    店主可据此判断是"漏抓"还是"该品类供给确实不足"。"""
    try:
        import category_pool as cp
        categories = cp.confirmed_categories()  # 11 大类
        if not categories:
            return {"covered_categories": [], "total_categories": 0,
                    "uncovered_categories": [], "low_supply_words": {}}
        result = read_skill_input("product-scorecard", pattern="*_products.json")
        if not result.is_ok():
            warnings.append(
                "⚠️ 品类覆盖度：本批候选商品为空，无法核对是否覆盖常规池大类。")
            return {"covered_categories": [], "total_categories": len(categories),
                    "uncovered_categories": categories, "low_supply_words": {}}
        # 商品 category → 所属大类（先大类名，再单品词反向归类）+ 单品词命中计数
        cat2words = {c: list(items) for c, items in
                     cp.load_pool().get("confirmed", {}).items()}
        covered_cats = set()
        word_hits = {w: 0 for w in cp.confirmed_flat()}
        for p in result.data:
            if not isinstance(p, dict):
                continue
            cat = (p.get("category") or "").strip().lower()
            # P01 修复（2026-10-11）：空 category 不得泛化匹配。
            # 原 `cat in c.lower()` 在 cat="" 时恒真 → 空品类被统计为覆盖全部大类。
            if not cat:
                continue
            for c, words in cat2words.items():
                cl = c.lower()
                if len(cat) >= 2 and (cl in cat or cat in cl):
                    covered_cats.add(c)
                    continue
                for w in words:
                    wl = w.lower()
                    if wl and (wl in cat):
                        covered_cats.add(c)
                        word_hits[w] = word_hits.get(w, 0) + 1
                        break
        # A. 大类全覆盖提醒
        uncovered_cats = [c for c in categories if c not in covered_cats]
        if uncovered_cats:
            warnings.append(
                f"📋 品类覆盖：{len(categories)} 个大类中缺 {len(uncovered_cats)} 个未覆盖: "
                f"{'、'.join(uncovered_cats)}。请判断是漏抓还是供给不足，"
                f"漏抓请补抓（大模型发散词重试）。")
        else:
            warnings.append(f"✅ 品类覆盖：常规池 {len(categories)} 个大类全部有候选。")
        # B. 每小类 ≥3 个提醒（按大类分组）
        low_by_cat = {}
        for c, words in cat2words.items():
            lacks = [w for w in words if word_hits.get(w, 0) < 3]
            if lacks:
                low_by_cat[c] = lacks
        if low_by_cat:
            parts = []
            for c, lacks in low_by_cat.items():
                parts.append(f"{c}({'、'.join(lacks[:5])}{'…' if len(lacks) > 5 else ''})")
            warnings.append(
                f"📋 小类供给：以下大类的单品词候选 <3 个（供判断深度是否够）: "
                f"{'；'.join(parts[:6])}{'…' if len(parts) > 6 else ''}。"
                f"若候选商品按大类粒度填写 category（如直接写「头饰」），小类计数会偏少，"
                f"属正常情况；选品清单只推荐达标商品，小类覆盖不足不影响批次状态，仅提醒。")
        # C. 候选带图率统计（2026-08-23 修复：候选必须带图，无图款注定上不了推荐线）
        total_cands = [p for p in result.data
                       if isinstance(p, dict) and p.get("product_name")]
        total_with_image = [p for p in total_cands if p.get("image_url")]
        if total_cands:
            img_ratio = len(total_with_image) / len(total_cands)
            warnings.append(
                f"📸 候选带图率：{len(total_with_image)}/{len(total_cands)} "
                f"（{img_ratio:.0%}）——无图候选视觉分走保守档（8 分），"
                f"无法进入推荐清单，抓取时应优先带图款（1688 无图款只作货源价参考）。")
        return {"covered_categories": sorted(covered_cats),
                "total_categories": len(categories),
                "total_candidates": len(total_cands),
                "total_with_image": len(total_with_image),
                "uncovered_categories": uncovered_cats,
                "low_supply_words": low_by_cat}
    except Exception:  # noqa: BLE001
        return {"covered_categories": [], "total_categories": 0,
                "total_candidates": 0, "total_with_image": 0,
                "uncovered_categories": [], "low_supply_words": {}}


def run_workflow(batch_id: str = None, db_path: str = None) -> dict:
    """执行完整工作流，返回汇总结果"""
    dao = Dao(db_path) if db_path else Dao()
    batch_id = batch_id or new_batch_id()
    step_results = {}
    warnings = []
    data_missing = []
    coverage = {"ratio": 1.0, "covered": 0, "total": 0, "uncovered": []}  # 品类覆盖度统计

    # 探测连接器状态（信息性）
    probe = probe_connectors()
    unavailable = [name for name, ok in probe.items() if ok is False]
    unknown = [name for name, ok in probe.items() if ok is None]
    if unknown:
        warnings.append(f"以下数据源连接器状态未检测（Agent 抓取数据后自动更新）: "
                        f"{', '.join(unknown)}；以会话内工具可用性为准。")
    if unavailable:
        warnings.append(f"以下数据源连接器当前不可用: {', '.join(unavailable)}；"
                        f"对应 Skill 将标注数据缺失，工作流继续执行（PRD 8.2 容错）。")

    # 品类发现检查点（2026-08-23：大模型发现新小类必须显式可见，不静默跳过）
    category_discovery = _check_category_discovery(warnings)

    # 流程缺口修复：product-scorecard 执行前检查视觉评估是否已跑
    # （visual.json 缺失 → 评分走视觉保守档 8 分，显式告警而非静默降级）
    visual_checked = False
    for name, script, input_key in SKILL_CHAIN:
        # 检查数据输入是否就绪
        input_check = read_skill_input(input_key)
        if not input_check.is_ok():
            step_results[name] = {"status": "DATA_MISSING", "message": input_check.message}
            # 系统审查 3.2：可选环节（竞品监控）缺失不占 PARTIAL、不进 data_missing
            if name in OPTIONAL_SKILLS:
                warnings.append(f"{name}: 无输入（可选环节，本次跳过）")
            else:
                data_missing.append(f"{name}: {input_check.message}")
            continue
        if name == "product-scorecard" and not visual_checked:
            visual_checked = True
            import glob
            visual_files = glob.glob(os.path.join(
                BASE_DIR, "data", "input", "product-scorecard", "*_visual.json"))
            if not visual_files:
                warnings.append(
                    "⚠️ 未检测到视觉评估结果（*_visual.json 缺失）："
                    "候选商品未运行 visual_assess.py，视觉质感分将按保守档 8 分计，"
                    "置信度相应降档。请确认已执行视觉评估。")
                data_missing.append("product-scorecard: 视觉评估未执行（无 *_visual.json）")
            # 系统审查 3.3：关键字段覆盖率告警（口碑/竞争/内容缺失会静默保守档）
            _warn_low_field_coverage(warnings, data_missing)
            # 用户要求（8/21）：品类覆盖度检查——严格模式，覆盖<50%置 PARTIAL
            # 审查 L4（8/23 全量审计）：coverage 仅在 scorecard 有输入时计算；
            # scorecard 缺失时 category_coverage 为空结构 → check_report_gate 视为
            # 通过（候选为空出清单但无商品，可接受——scorecard 的 DATA_MISSING 兜底提示）
            coverage = _warn_category_coverage(warnings)
        # 运行算法脚本
        code, stdout = run_script(script, ["--batch-id", batch_id, "--db-path", dao.db_path])
        if code != 0:
            step_results[name] = {"status": "ERROR", "message": stdout[:300]}
            warnings.append(f"{name} 执行失败: {stdout[:200]}")
            continue
        result = parse_output(stdout)
        step_results[name] = result
        if result.get("status") == "DATA_MISSING":
            # 系统审查 3.2：可选环节的 DATA_MISSING 只 warnings
            if name in OPTIONAL_SKILLS:
                warnings.append(f"{name}: {result.get('message', '无输入（可选环节）')}")
            else:
                data_missing.append(f"{name}: {result.get('message', '数据缺失')}")

    # 流程缺口修复：候选品类提醒（candidate 池有词 → 提示店主确认）
    try:
        import category_pool as cp
        pool = cp.load_pool()
        candidates = pool.get("candidate") or []
        if candidates:
            warnings.append(
                f"🆕 候选池有新品类待确认: {', '.join(candidates)}。"
                f"回复「纳入 品类A,B」/「拉黑 品类C」，或 python main.py category-pool 查看。")
    except Exception:
        pass

    # 审查 3.13：有缺失/失败环节时 status 置 PARTIAL，调用方可一眼判断本次完整性
    # 复核修复：可选环节（竞品监控）缺失不计入 error_count——可选缺失 = 完全正常
    error_count = sum(1 for name, r in step_results.items()
                      if name not in OPTIONAL_SKILLS
                      and r.get("status") in ("DATA_MISSING", "ERROR"))
    # 流程缺口修复：全部环节失败 → FAILED（区别于 PARTIAL，便于定时任务识别故障）
    summary_status = "FAILED" if error_count >= len(SKILL_CHAIN) else (
        "PARTIAL" if error_count else "OK")
    # 2026-08-21 店主决策：不做比例门禁（避免误伤），覆盖度以双清单提醒呈现
    # （大类全覆盖 + 每小类≥3，见 _warn_category_coverage），不再强制 PARTIAL。
    summary = {
        "status": summary_status,
        "ok_skill_count": len(step_results) - error_count,
        "partial_skill_count": error_count,
        "batch_id": batch_id,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "step_results": step_results,
        "data_missing": data_missing,
        "category_coverage": coverage,  # 品类覆盖度统计（双清单提醒，非门禁）
        "category_discovery": category_discovery,  # 品类发现状态（2026-08-23：不静默）
        "warnings": warnings,
    }
    # 落盘批次结果，供审核与报告使用
    out_dir = os.path.join(BASE_DIR, "data", "output")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, f"{batch_id}_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return summary


def main():
    ap = argparse.ArgumentParser(description="选品工作流编排器")
    ap.add_argument("--batch-id", default=None, help="批次号（默认自动生成）")
    ap.add_argument("--db-path", default=None)
    ap.add_argument("--check", action="store_true", help="仅检查数据源状态，不执行")
    args = ap.parse_args()

    if args.check:
        probe = probe_connectors()
        print(json.dumps({"connectors": probe}, ensure_ascii=False))
        for name, _, input_key in SKILL_CHAIN:
            r = read_skill_input(input_key)
            print(f"[{name}] {r.status}: {r.message}")
        return 0

    summary = run_workflow(args.batch_id, args.db_path)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
