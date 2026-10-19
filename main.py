"""
男士配饰 AI 选品系统 - 统一入口

用法：
  python main.py init-db               初始化数据库
  python main.py check                 检查数据源连接器状态
  python main.py run                   运行完整选品工作流 (Skill 1-5)
  python main.py report --batch-id B..  生成选品清单 Markdown
  python main.py review --command "✅ 1,3,5"   处理审核指令
  python main.py review --command "🔄 重新分析"
  python main.py status                查看选品库统计
  python main.py competitors-init      初始化竞品店铺列表（来自 config.py）
"""
import argparse
import json
import os
import re
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from db.dao import Dao, init_db, backup_db  # noqa: E402
from data_source_adapter import probe_connectors, read_skill_input  # noqa: E402
from orchestrator.workflow import run_workflow  # noqa: E402
from orchestrator.report_formatter import format_batch_report, check_report_gate  # noqa: E402
from orchestrator.approval_parser import apply_review  # noqa: E402
# 审查 N3（8/23 全量审计）：link_check 模块级导入（原 cmd_review_check 内联 sys.path）
sys.path.insert(0, os.path.join(BASE_DIR, "skills", "product-scorecard", "scripts"))  # noqa: E402
from link_check import check_url  # noqa: E402

BATCH_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


def resolve_batch_id(args, dao: Dao) -> str:
    """统一批次解析 + 审查 3.10：batch_id 仅允许字母数字下划线连字符，防路径穿越"""
    batch_id = args.batch_id or dao.get_latest_batch_id()
    if not batch_id:
        print("数据库中暂无工作流批次，请先运行: python main.py run")
        return None
    if not BATCH_ID_PATTERN.match(batch_id):
        print(f"⚠️ 非法批次号: {batch_id}（仅允许字母/数字/_/-）")
        return None
    return batch_id


def cmd_init_db(args):
    # 流程缺口修复：清库/重建前自动备份（防止历史审核状态丢失）
    backup_db()
    init_db()
    print("✅ 数据库初始化完成（已自动备份原库到 data/backups/）")


def cmd_check(args):
    # V2（2026-10-11）：--json/--live/--source 走注册表体检；无参数维持旧行为
    if getattr(args, "json", False) or getattr(args, "live", False) or getattr(args, "source", None):
        from v2 import cli as v2cli
        return v2cli.cmd_check(args)
    probe = probe_connectors()
    print("=== 数据源连接器状态 ===")
    for name, ok in probe.items():
        if ok is True:
            print(f"  {name}: 🟢 可用")
        elif ok is False:
            print(f"  {name}: 🔴 未接入")
        else:
            print(f"  {name}: ⚪ 未检测（Agent 抓取数据后自动更新）")
    print("\n=== 各 Skill 数据输入 ===")
    for skill in ["cross-platform-trend-insight", "category-opportunity", "pricing-analyzer",
                  "product-scorecard", "competitor-monitor"]:
        r = read_skill_input(skill)
        print(f"  [{skill}] {r.status}: {r.message}")
    if not any(probe.values()):
        print("\n💡 提示：连接器状态显示不可用/未检测时，不代表工具不可用——"
              "以会话内能否调用 MCP 工具搜到数据为准。真实状态在 Agent 抓取后写入 _probe.json。")


def _clean_input_dir(input_dir: str, retries: int = 3) -> bool:
    """清理 data/input 的 skill 子目录（带重试——Windows 上子进程文件句柄延迟释放
    会导致 rmtree 静默失败）。
    流程缺口修复（系统审查 2.2）：**保留 _probe.json**（连接器真实状态），
    只删 skill 子目录——否则每轮 run 后连接器状态归零，check 永远显示"未检测"。"""
    import shutil
    import time
    for i in range(retries):
        try:
            for item in os.listdir(input_dir):
                p = os.path.join(input_dir, item)
                if os.path.isdir(p):
                    shutil.rmtree(p)
            return True
        except OSError:
            if i < retries - 1:
                time.sleep(0.5)
    return False


def cmd_browser_check(args):
    """[V2.1] 浏览器能力体检：Playwright/Chromium/页面渲染/登录状态。

    只报能力与页面状态，**不读取、不输出**任何 cookie 或账号凭证。
    退出码：0=BROWSER_OK，2=可用但未完全渲染/需人工，3=UNSUPPORTED。
    """
    from v2 import browser_check
    res = browser_check.run(getattr(args, "url", None),
                            timeout=int(getattr(args, "timeout", 90) or 90))
    print(json.dumps(res, ensure_ascii=False, indent=2 if not getattr(args, "json", False) else None))
    if not getattr(args, "json", False):
        print(browser_check.summary_line(res), file=sys.stderr)
    return 0 if res.get("verdict") == "BROWSER_OK" else (
        3 if res.get("verdict") == "UNSUPPORTED" else 2)


def cmd_run(args):
    dao = Dao()
    summary = run_workflow(args.batch_id, dao.db_path)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary["data_missing"]:
        print("\n⚠️ 数据缺失环节（不影响已完成的环节）：")
        for m in summary["data_missing"]:
            print(f"  - {m}")
    batch_id = summary["batch_id"]
    print(f"\n📋 生成清单: python main.py report --batch-id {batch_id}")
    # 流程缺口修复：运行成功后自动清理 data/input（数据已入库/落盘，防旧数据污染下一轮）
    # 审查 3.1：仅 OK/PARTIAL 时清理；FAILED 保留 input 供排查（避免重跑需重新抓取）
    if not getattr(args, "keep_input", False):
        input_dir = os.path.join(BASE_DIR, "data", "input")
        if os.path.isdir(input_dir):
            if summary["status"] == "FAILED":
                print(f"⚠️ 本次运行 FAILED，保留 data/input 供排查（修复后重跑无需重新抓取）")
            elif _clean_input_dir(input_dir):
                print("🧹 已自动清理 data/input（防旧数据污染下一轮；如需保留用 --keep-input）")
            else:
                print("⚠️ data/input 清理失败（文件可能被占用），请手动删除后重试")


def _recommended_categories(summary: dict, dao: "Dao" = None,
                            batch_id: str = None) -> list:
    """提取推荐商品（BUY/STRONG_BUY）覆盖的**大类**。
    2026-08-23 店主决策：推荐清单也必须覆盖全部大类，缺类要报告。
    品类词 → 大类名 转换（category_pool confirmed 反向映射，与 coverage 口径一致）。
    H4（8/23 审查）：summary 的 products 被 scorecard max_products 截断（默认 15），
    会漏掉排名靠后的推荐款（如新补的耳饰/腕饰/挂饰款）→ 门禁误报"缺类"。
    修复（8/23）：优先从 DB 读全量 BUY/STRONG_BUY（权威数据源），
    summary 快照仅作兜底（无 dao 时）。"""
    import category_pool as cp
    pool = cp.load_pool()
    word2cat = {}
    for cat, words in pool.get("confirmed", {}).items():
        word2cat[cat] = cat  # 大类名本身
        for w in words:
            word2cat[w] = cat  # 大类下单品词 → 大类
    prods = []
    if dao is not None and batch_id:
        # 优先：DB 全量推荐（不受 max_products 截断影响）
        try:
            rows = dao.get_products_by_batch(batch_id)
            prods = [{"recommendation": p.get("recommendation"),
                      "category": _cat_name_of(dao, p)} for p in rows]
        except Exception:  # noqa: BLE001
            prods = []
    if not prods:
        # 兜底：summary 快照
        sc = summary.get("step_results", {}).get("product-scorecard", {})
        prods = sc.get("products", []) or []
    cats = set()
    for p in prods:
        if p.get("recommendation") in ("STRONG_BUY", "BUY"):
            c = (p.get("category") or "").strip()
            # P01 修复（2026-10-11）：空品类不得泛化匹配（原 `c in w` 在 c="" 时恒真）
            if not c:
                continue
            cat = word2cat.get(c)
            if not cat:
                # 包含匹配兜底（如"男士戒指"含"戒指"）
                for w, cc in word2cat.items():
                    if w and len(w) >= 2 and (w in c):
                        cat = cc
                        break
            if cat:
                cats.add(cat)
    return sorted(cats)


def _cat_name_of(dao: "Dao", p: dict) -> str:
    """DB 商品行 → 品类名。category_id 存储品类词字符串（如"棒球帽"）时直接返回；
    若是 UUID 外键则关联品类表；取不到返回空。"""
    try:
        cat_id = p.get("category_id")
        if not cat_id:
            return p.get("category") or ""
        # 直接是品类词（dao 存储约定：category_id 字段存品类词字符串）
        if isinstance(cat_id, str) and not _is_uuid(cat_id):
            return cat_id
        rows = dao.get_categories_by_batch(p.get("batch_id") or "")
        for c in rows:
            if c["id"] == cat_id:
                return c["category_name"]
        return ""
    except Exception:  # noqa: BLE001
        return p.get("category") or ""


def _is_uuid(s: str) -> bool:
    """判断字符串是否为 UUID（品类表外键）"""
    return len(s) == 32 and all(ch in "0123456789abcdef" for ch in s.lower())


def cmd_report(args):
    dao = Dao(args.db_path) if getattr(args, "db_path", None) else Dao()
    batch_id = resolve_batch_id(args, dao)
    if not batch_id:
        return
    # 品类选全硬门禁（2026-08-23 升级：候选+推荐全 10 大类（「其他」已删除））——不达标拒绝生成清单
    summary = {}
    summary_path = os.path.join(BASE_DIR, "data", "output", f"{batch_id}_summary.json")
    if os.path.exists(summary_path):
        try:
            with open(summary_path, "r", encoding="utf-8") as f:
                summary = json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    passed, reasons, _exempt_reasons = check_report_gate(
        summary.get("category_coverage") or {},
        exempt_path=os.path.join(BASE_DIR, "data", "input", "_category_exempt.json"),
        recommended_categories=_recommended_categories(summary, dao, batch_id))
    if not passed:
        print("🔴 选品门禁未通过，拒绝生成清单：")
        for r in reasons:
            print(f"  - {r}")
        print()
        print("请补抓后重跑：python main.py run --batch-id <同一批次号>")
        print("  · 候选需覆盖全部 10 大类（每品类 ≥3 个，总数达标）")
        print("  · **推荐商品也需覆盖全部 10 大类**（清单里每个大类都要有推荐）")
        print("  · 若某大类确认真实供给不足，必须先向店主报告原因（试过什么词/供给多少），")
        print("    店主确认后写 data/input/_category_exempt.json")
        print("    （{\"categories\": [\"大类名\"], \"reasons\": {\"大类名\": \"原因\"}}）")
        print("  · 若为旧批次（V1.6.4 之前已生成清单）仅重看历史，可忽略门禁——"
              "门禁只约束新批次出清单")
        return 1  # 审查 G1（8/21）：失败退出码 1，脚本化场景可感知"清单未生成"
    report = format_batch_report(dao, batch_id)
    out_dir = os.path.join(BASE_DIR, "data", "output")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{batch_id}_清单.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(report)
    print(report)
    print(f"\n📄 清单已保存: {path}")
    return 0


def cmd_review(args):
    dao = Dao(args.db_path) if getattr(args, "db_path", None) else Dao()
    batch_id = resolve_batch_id(args, dao)
    if not batch_id:
        return
    result = apply_review(dao, batch_id, args.command)
    print(json.dumps({**result, "batch_id": batch_id}, ensure_ascii=False))
    # 审查 L1（8/23 全量审计）：「🔄 重新分析」必须真正触发重跑，而非只打印提示
    if result.get("action") == "RESUME":
        print(f"\n🔄 收到「重新分析」，重跑批次 {batch_id} ...")
        summary = run_workflow(batch_id=batch_id)
        print(f"\n✅ 重跑完成: status={summary.get('status')} | "
              f"ok={summary.get('ok_skill_count')} | "
              f"partial={summary.get('partial_skill_count')}")
        print(f"📋 重新生成清单: python main.py report --batch-id {batch_id}")
    if result["action"] == "UNKNOWN":
        print("\n💡 支持的审核格式：")
        print("  ✅ 1,3,5             通过 1/3/5 号商品")
        print("  ❌ 2,4 理由: xxx      拒绝 2/4 号商品并记录原因")
        print("  撤回 1,3 理由: xx     版本化撤回（纠错）")
        print("  修正 1 视觉 16 理由: xx  人工修正维度分并重算")
        print("  恢复 1 理由: xx       撤回后重新进入待审")
        print("  🔄 重新分析           触发工作流重跑")


def cmd_review_check(args):
    """已通过商品链接复检（系统审查 3.1：FULLY_APPROVED 也会失效，
    如 8/19 古巴链链接挂掉）——复用 link_check 探测，失效的标注建议复核"""
    dao = Dao()
    pros = dao.get_products_by_status("FULLY_APPROVED")
    with_url = [p for p in pros if p.get("product_url")]
    results = []
    for p in with_url:
        r = check_url(p["product_url"], timeout=10)
        r["product_name"] = p["product_name"]
        r["batch_id"] = p.get("batch_id")
        results.append(r)
    bad = [r for r in results if not r["ok"]]
    print(f"=== 已通过商品链接复检 ===\nFULLY_APPROVED: {len(pros)}（有链接 {len(with_url)}）| 链接失效: {len(bad)}")
    for r in bad:
        print(f"  ⚠️ [{r.get('batch_id')}] {r['product_name']}: {r.get('reason')}（建议人工复核/下架）")
    if not bad:
        print("✅ 已通过商品链接全部正常")
    # 落盘复检结果
    out = os.path.join(BASE_DIR, "data", "output", "review_check.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"checked_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
                   "total": len(results), "bad": bad}, f, ensure_ascii=False, indent=1)
    print(f"📄 复检结果已落盘: {out}")


def cmd_status(args):
    dao = Dao()
    print("=== 选品库统计 (v1.1 两步制) ===")
    print(f"  候选商品总数: {dao.count_products()}")
    for status in ("PENDING", "CROSS_PLATFORM_APPROVED", "FULLY_APPROVED",
                   "REJECTED", "DOUYIN_REJECTED"):
        print(f"  {status}: {len(dao.get_products_by_status(status))}")
    latest = dao.get_latest_batch_id()
    print(f"  最近批次: {latest or '无'}")
    logs = dao.get_review_logs(limit=10)
    if logs:
        print("\n=== 最近审核记录 ===")
        for log in logs:
            print(f"  [{log['reviewed_at']}] {log['action']} "
                  f"product={log['product_id'][:8]} comment={log['user_comment'] or '-'}")


def cmd_diagnose(args):
    """限制3 (2026-08-31)：口碑/视觉分可信度诊断——
    用店主「修正」指令的回流（MANUAL_FIX 日志）评估模型评分偏差，回答
    "我的口碑分/视觉分到底靠不靠谱"（此前无任何准召验证）。"""
    dao = Dao(args.db_path) if getattr(args, "db_path", None) else Dao()
    fixes = [l for l in dao.get_review_logs(limit=100000) if l["action"] == "MANUAL_FIX"]
    stats = {}   # dim -> {"n", "deltas", "abs"}
    for log in fixes:
        m = re.match(r"(视觉|口碑|趋势|竞争|利润|内容):(\d+(?:\.\d+)?)→(\d+)",
                     (log["user_comment"] or "").strip())
        if not m:
            continue
        dim, old, new = m.group(1), float(m.group(2)), int(m.group(3))
        s = stats.setdefault(dim, {"n": 0, "deltas": [], "abs": []})
        s["n"] += 1
        s["deltas"].append(new - old)
        s["abs"].append(abs(new - old))
    print("=== 人工修正回流诊断（模型评分偏差）===")
    if not stats:
        print("  暂无人工修正记录。用 `修正 <编号> <维度> <分数> 理由: xx` 修正过维度分后，")
        print("  本命令会用你的修正评估模型评分偏差——修正越多，诊断越可信。")
        return 0
    for dim, s in stats.items():
        mean_delta = sum(s["deltas"]) / s["n"]
        mean_abs = sum(s["abs"]) / s["n"]
        print(f"  {dim}分: 样本 {s['n']} 条 | 平均修正量 {mean_delta:+.1f} 分 | "
              f"平均绝对偏差 {mean_abs:.1f} 分")
        if mean_delta > 1.5:
            print(f"    ⚠️ 你平均把{dim}分上调 {mean_delta:.1f} 分——模型评分系统性偏低（保守）。"
                  f"建议：选品时对该维别太苛刻，或重跑批次后放宽阈值")
        elif mean_delta < -1.5:
            print(f"    ⚠️ 你平均把{dim}分下调 {-mean_delta:.1f} 分——模型评分系统性偏高（乐观）。"
                  f"建议：对该维提高警惕，重点人工复核该维高分商品")
        else:
            print(f"    ✅ 模型{dim}分偏差在 ±1.5 分以内，基本可信")
    return 0


def cmd_competitors_init(args):
    from config import COMPETITOR_SHOPS
    dao = Dao()
    existing = {c["shop_name"] for c in dao.get_active_competitors()}
    added = 0
    for comp in COMPETITOR_SHOPS:
        if comp["shop_name"] not in existing:
            dao.insert_competitor(**comp)
            added += 1
    print(f"✅ 竞品店铺初始化完成，新增 {added} 家（当前共 "
          f"{len(dao.get_active_competitors())} 家）")


def cmd_category_pool(args):
    """品类池管理（2026-08-20 三态品类池）：
    --list 查看；--confirm "A,B" 纳入；--block "C" 拉黑"""
    import category_pool as cp
    if args.confirm:
        items = [x.strip() for x in args.confirm.split(",") if x.strip()]
        result = cp.confirm(items)
        for k, v in result.items():
            print(f"  {k}: {v}")
        print("✅ 已纳入常规池")
    elif args.block:
        items = [x.strip() for x in args.block.split(",") if x.strip()]
        result = cp.block(items)
        for k, v in result.items():
            print(f"  {k}: {v}")
        print("✅ 已拉黑")
    elif args.list or (not args.confirm and not args.block):
        # 复核：保留 --list 显式入口（用户 CLI 用法），无参也走此分支
        s = cp.summary()
        print(f"=== 品类池 ===\n常规池词数: {s['confirmed_count']}")
        print(f"候选池(待确认): {s['candidate'] or '（空）'}")
        print(f"黑名单: {s['blocked']}")


def _v2_handler(name: str):
    """延迟导入 V2 CLI 处理器（避免旧命令启动即依赖 V2 模块）。"""
    def _run(args):
        from v2 import cli as v2cli
        return getattr(v2cli, name)(args)
    return _run


def main():
    ap = argparse.ArgumentParser(description="男士配饰 AI 选品系统")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init-db", help="初始化数据库")
    p_check = sub.add_parser("check", help="检查数据源状态（--json/--live 走 V2 注册表体检）")
    p_check.add_argument("--json", action="store_true", help="输出 JSON（stdout 仅放结果）")
    p_check.add_argument("--live", action="store_true",
                         help="在线体检（发少量请求验证权限/结构/能力）")
    p_check.add_argument("--source", default=None, help="只体检指定 source_id")
    p_bw = sub.add_parser("browser-check",
                          help="[V2.1] 浏览器能力体检（Playwright/Chromium/页面渲染）")
    p_bw.add_argument("--url", default=None, help="要打开的目标页面（默认义乌购搜索页）")
    p_bw.add_argument("--timeout", type=int, default=90, help="体检超时秒数（默认 90）")
    p_bw.add_argument("--json", action="store_true", help="单行 JSON 输出")
    p_run = sub.add_parser("run", help="运行完整工作流")
    p_run.add_argument("--batch-id", default=None)
    p_run.add_argument("--keep-input", action="store_true",
                       help="运行后保留 data/input（默认自动清理防旧数据污染）")
    p_report = sub.add_parser("report", help="生成选品清单")
    p_report.add_argument("--batch-id", default=None)
    p_report.add_argument("--db-path", default=None)
    p_review = sub.add_parser("review", help="处理审核指令")
    p_review.add_argument("--command", required=True)
    p_review.add_argument("--batch-id", default=None)
    p_review.add_argument("--db-path", default=None)
    sub.add_parser("status", help="查看选品库统计")
    sub.add_parser("review-check", help="已通过商品链接复检（FULLY_APPROVED 失效检查）")
    p_diag = sub.add_parser("diagnose", help="口碑/视觉分可信度诊断（人工修正回流分析）")
    p_diag.add_argument("--db-path", default=None)
    sub.add_parser("competitors-init", help="初始化竞品店铺")
    p_cat = sub.add_parser("category-pool", help="品类池管理（三态：纳入/拉黑/查看）")
    p_cat.add_argument("--confirm", default=None, help="纳入常规池，逗号分隔，如 渔夫帽链,脏辫绳")
    p_cat.add_argument("--block", default=None, help="拉黑品类，逗号分隔")
    p_cat.add_argument("--list", action="store_true", help="查看品类池（默认）")

    # ---- V2 命令（PRD FR-07 §11.2 目标 CLI）----
    p_plan = sub.add_parser("plan", help="[V2] 生成批次搜索计划（无网络副作用）")
    p_plan.add_argument("--batch-id", required=True)
    p_plan.add_argument("--profile", default="balanced")
    p_plan.add_argument("--categories", default=None, help="逗号分隔小类（标准 ID 或别名）")
    p_plan.add_argument("--db-path", default=None)
    p_plan.add_argument("--json", action="store_true")

    p_collect = sub.add_parser("collect", help="[V2] 执行采集与缺口补抓（不触发审核）")
    p_collect.add_argument("--batch-id", required=True)
    p_collect.add_argument("--resume", action="store_true", help="续跑同批未完成任务")
    p_collect.add_argument("--categories", default=None)
    p_collect.add_argument("--fixture-dir", default=None, help="离线 fixture 目录（契约/离线验收）")
    p_collect.add_argument("--max-requests", type=int, default=None, help="本次最多请求数")
    p_collect.add_argument("--time-limit", type=int, default=None, help="软时长上限（秒）")
    p_collect.add_argument("--db-path", default=None)
    p_collect.add_argument("--json", action="store_true")

    p_imp = sub.add_parser("import-data", help="[V2] 导入授权数据文件（JSON/CSV）到指定批次")
    p_imp.add_argument("--batch-id", required=True)
    p_imp.add_argument("--source", default="manual_import")
    p_imp.add_argument("--file", action="append", default=None, help="可重复指定")
    p_imp.add_argument("--platform", default=None, help="缺省平台")
    p_imp.add_argument("--db-path", default=None)
    p_imp.add_argument("--json", action="store_true")

    p_bst = sub.add_parser("batch-status", help="[V2] 查看批次状态/任务/预算")
    p_bst.add_argument("--batch-id", required=True)
    p_bst.add_argument("--db-path", default=None)
    p_bst.add_argument("--json", action="store_true")

    p_enr = sub.add_parser("enrich", help="[V2] 补证据：链接核验/视觉评估/货源报价/口碑")
    p_enr.add_argument("--batch-id", required=True)
    p_enr.add_argument("--live", action="store_true",
                       help="启用真实网络核验与真实视觉评估（默认全部记「未核验/未评估」）")
    p_enr.add_argument("--offers", action="append", default=None,
                       help="货源报价文件（JSON），可重复指定")
    p_enr.add_argument("--quality", action="append", default=None,
                       help="口碑/内容证据文件（JSON），可重复指定")
    p_enr.add_argument("--link-max-checks", type=int, default=0, help="本次最多真实核验条数")
    p_enr.add_argument("--visual-budget", type=int, default=None, help="视觉评估预算件数")
    p_enr.add_argument("--db-path", default=None)
    p_enr.add_argument("--json", action="store_true")

    p_an = sub.add_parser("analyze", help="[V2] 六维评估并生成推荐/待验证/缺口三清单")
    p_an.add_argument("--batch-id", required=True)
    p_an.add_argument("--exemptions", default=None, help="本轮大类豁免确认文件（JSON）")
    p_an.add_argument("--batches-root", default=None)
    p_an.add_argument("--db-path", default=None)
    p_an.add_argument("--json", action="store_true")

    p_vs = sub.add_parser("verify-sourcing",
                          help="[V2] 人工核验 1688 货源链接（批量记录 24h 有效证据）")
    p_vs.add_argument("--batch-id", required=True)
    p_vs.add_argument("--all", action="store_true", help="本批全部有货源链接的商品")
    p_vs.add_argument("--product-key", default="", help="逗号分隔 product_key 或 offer_id")
    p_vs.add_argument("--state", default="VALID", choices=["VALID", "INVALID"])
    p_vs.add_argument("--note", default=None)
    p_vs.add_argument("--db-path", default=None)
    p_vs.add_argument("--json", action="store_true")

    p_vl = sub.add_parser("verify-link",
                          help="[V2] 人工核验原链接（淘宝/天猫）活性，记录 24h 有效证据")
    p_vl.add_argument("--batch-id", required=True)
    p_vl.add_argument("--product-key", default="", help="逗号分隔 product_key 或平台商品 id")
    p_vl.add_argument("--report-numbers", default="",
                      help="按报告编号核验（逗号分隔，如 1,3,5）")
    p_vl.add_argument("--state", default="VALID", choices=["VALID", "INVALID"])
    p_vl.add_argument("--revoke-previous", action="store_true",
                      help="撤销该商品此前的结论性证据（版本化纠错，保留原记录）")
    p_vl.add_argument("--note", default=None)
    p_vl.add_argument("--db-path", default=None)
    p_vl.add_argument("--json", action="store_true")

    p_rep2 = sub.add_parser("report-snapshot", help="[V2] 按快照重出某一份清单")
    p_rep2.add_argument("--batch-id", required=True)
    p_rep2.add_argument("--report-id", default=None)
    p_rep2.add_argument("--kind", default="all",
                        choices=["all", "recommended", "verification", "coverage"])
    p_rep2.add_argument("--batches-root", default=None)
    p_rep2.add_argument("--db-path", default=None)
    p_rep2.add_argument("--json", action="store_true")

    p_pub = sub.add_parser("publish", help="[V2] 把推荐发布到审核库（供原有两步审核定位）")
    p_pub.add_argument("--batch-id", required=True)
    p_pub.add_argument("--report-id", default=None)
    p_pub.add_argument("--dry-run", action="store_true")
    p_pub.add_argument("--db-path", default=None)
    p_pub.add_argument("--json", action="store_true")

    p_rv2 = sub.add_parser("review-v2", help="[V2] 两步审核（报告编号自动对应到商品）")
    p_rv2.add_argument("--command", required=True)
    p_rv2.add_argument("--batch-id", required=True)
    p_rv2.add_argument("--report-id", default=None)
    p_rv2.add_argument("--db-path", default=None)
    p_rv2.add_argument("--json", action="store_true")

    p_mig = sub.add_parser("migrate", help="[V2] 老库增量迁移（默认执行，可 --dry-run/--verify）")
    p_mig.add_argument("--db-path", default=None)
    p_mig.add_argument("--dry-run", action="store_true", help="只预演，不改库")
    p_mig.add_argument("--verify", action="store_true", help="迁移后完整性/记录数/关联检查")
    p_mig.add_argument("--rollback-info", action="store_true", help="回滚步骤（切回 legacy）")
    p_mig.add_argument("--backup-dir", default=None)
    p_mig.add_argument("--no-backup", action="store_true", help="跳过备份（演练用，慎用）")
    p_mig.add_argument("--json", action="store_true")

    p_v21 = sub.add_parser("report-v21",
                           help="[V2.1] 三层覆盖报告（raw/合格选款/可采购，不发网络请求）")
    p_v21.add_argument("--batch-id", required=True)
    p_v21.add_argument("--data-batch-id", default=None,
                       help="数据取自该批次，产物写在 --batch-id（派生批次用法）")
    p_v21.add_argument("--discovery", default=None, help="新小类探索产物 JSON")
    p_v21.add_argument("--exemptions", default=None, help="槽位豁免清单")
    p_v21.add_argument("--use-current-cfg", action="store_true",
                       help="用当前配置（默认沿用批次配置快照）")
    p_v21.add_argument("--batches-root", default=None)
    p_v21.add_argument("--db-path", default=None)
    p_v21.add_argument("--json", action="store_true")

    p_ras = sub.add_parser("reassess-v21",
                           help="[V2.1] 离线派生批次（重算口径，不覆盖源批次）")
    p_ras.add_argument("--parent", required=True, help="源批次 ID")
    p_ras.add_argument("--batch-id", default=None, help="新批次 ID（默认 OFF_V21_<日期>）")
    p_ras.add_argument("--discovery", default=None)
    p_ras.add_argument("--exemptions", default=None)
    p_ras.add_argument("--db-path", default=None)
    p_ras.add_argument("--apply", action="store_true", help="真正执行（默认 dry-run）")

    args = ap.parse_args()
    handler = {
        "init-db": cmd_init_db,
        "check": cmd_check,
        "browser-check": cmd_browser_check,
        "run": cmd_run,
        "report": cmd_report,
        "review": cmd_review,
        "status": cmd_status,
        "review-check": cmd_review_check,
        "diagnose": cmd_diagnose,
        "competitors-init": cmd_competitors_init,
        "category-pool": cmd_category_pool,
        "plan": _v2_handler("cmd_plan"),
        "collect": _v2_handler("cmd_collect"),
        "import-data": _v2_handler("cmd_import_data"),
        "batch-status": _v2_handler("cmd_batch_status"),
        "enrich": _v2_handler("cmd_enrich"),
        "analyze": _v2_handler("cmd_analyze"),
        "verify-sourcing": _v2_handler("cmd_verify_sourcing"),
        "verify-link": _v2_handler("cmd_verify_link"),
        "report-snapshot": _v2_handler("cmd_report"),
        "publish": _v2_handler("cmd_publish"),
        "review-v2": _v2_handler("cmd_review"),
        "migrate": _v2_handler("cmd_migrate"),
        "report-v21": _v2_handler("cmd_report_v21"),
        "reassess-v21": _v2_handler("cmd_reassess_v21"),
    }[args.cmd]
    # 审查 G1（8/21）：透传 cmd 返回值 → sys.exit(main()) 承接退出码，
    # 门禁拒绝等失败场景 shell/CI/定时脚本可通过退出码感知（不再静默返回 0）
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
