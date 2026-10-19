"""
清单报告生成器 - 将工作流结果格式化为可审核的 Markdown 清单

验收标准 AC2：推送的清单必须包含完整的"推荐理由"，不能只有干瘪的数据。
商品按编号 1..N 排列，供审核指令（✅1,3,5 / ❌2,4）定位。
审查 2.1：编号与审核端共用 dao.numbered_recommended_products，保证基准一致。
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
from db.dao import Dao  # noqa: E402
from config import PLATFORM_FEE_RATE, SHIPPING_COST, SCORECARD_MAX_PRODUCTS  # noqa: E402


def md_escape(text: str) -> str:
    """审查 3.9：Markdown 注入防护——转义竖线与换行，避免破坏表格/排版"""
    if not text:
        return ""
    return str(text).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def safe_url(url: str) -> str:
    """审查 3.9：URL scheme 白名单——仅允许 http(s)://，防 javascript: 等注入"""
    if not url or not isinstance(url, str):
        return ""
    return url if re.match(r"^https?://", url) else ""


def format_batch_report(dao: Dao, batch_id: str) -> str:
    trends = dao.get_trends_by_batch(batch_id)
    categories = dao.get_categories_by_batch(batch_id)
    products = dao.get_products_by_batch(batch_id)

    lines = []
    lines.append("# 🧢 男士配饰 AI 选品清单")
    lines.append("")
    lines.append(f"- **批次号**: `{batch_id}`")
    lines.append(f"- **生成时间**: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    lines.append(f"- **候选商品**: {len(products)} 个")
    # 系统审查 3.4：审核批次提示——防止店主审旧批次时指令落到新批次
    lines.append(f"> 🔔 **当前审核批次：{batch_id}**。审核指令（✅/❌）默认作用于本批次，"
                 f"如审核其他批次请注明批次号。")
    lines.append("")

    # ---- 数据缺失标注 ----
    summary_path = os.path.join(BASE_DIR, "data", "output", f"{batch_id}_summary.json")
    missing = []
    summary = {}
    if os.path.exists(summary_path):
        try:
            with open(summary_path, "r", encoding="utf-8") as f:
                summary = json.load(f)
            missing = summary.get("data_missing", [])
        except (json.JSONDecodeError, OSError):
            pass
    if missing:
        lines.append("> ⚠️ **数据缺失提示**：以下环节本次未能获取数据（连接器未接入），"
                     "对应分析已跳过，不影响其余环节：")
        for m in missing:
            lines.append(f"> - {m}")
        lines.append("")

    # ---- 数据完整度横幅（Q2 修复 2026-08-31：未验证维不再伪装成分数，
    #      店主一眼看到"这份清单基于多完整的数据"）----
    dim_stats = {"视觉": 0, "口碑": 0}
    for p in products:
        try:
            md = json.loads(p.get("missing_dims")) if p.get("missing_dims") else []
        except (json.JSONDecodeError, TypeError):
            md = []
        for d in md:
            if d in dim_stats:
                dim_stats[d] += 1
    dim_parts = [f"{k}未验证 {dim_stats[k]}/{len(products)}"
                 for k in dim_stats if dim_stats[k]]
    if dim_parts:
        lines.append(f"> 📊 **数据完整度**：{'；'.join(dim_parts)}。"
                     f"未验证维按保守 0 分计入总分、置信度已降档，"
                     f"对应维度在清单中显示「—」，请人工复核后再上架。")
        lines.append("")

    # ---- 品类覆盖提醒（审查 L4 修复：店主决策"双清单提醒"必须渲染进清单文档）----
    coverage = summary.get("category_coverage") or {}
    if isinstance(coverage, dict) and coverage.get("total_categories"):
        uncovered = coverage.get("uncovered_categories") or []
        low = coverage.get("low_supply_words") or {}
        lines.append("> 📋 **品类覆盖提醒**：")
        if uncovered:
            lines.append(f"> - 未覆盖大类（{len(uncovered)}/{coverage.get('total_categories')}）: "
                         f"{'、'.join(uncovered)}（漏抓请补抓；供给不足需店主确认记录原因）")
        else:
            lines.append(f"> - ✅ 常规池 {coverage.get('total_categories')} 个大类全部有候选")
        # 2026-08-23：展示店主已确认的报告记录（豁免原因），供复核
        # H3（8/23 审查）：只渲染与 11 大类交集的部分——豁免文件里写错的无关类不产生噪音
        exempt_path = os.path.join(BASE_DIR, "data", "input", "_category_exempt.json")
        if os.path.exists(exempt_path):
            try:
                with open(exempt_path, "r", encoding="utf-8") as f:
                    ed = json.load(f)
                er = ed.get("reasons") or {}
                all_cats = set(coverage.get("covered_categories", [])) | \
                    set(coverage.get("uncovered_categories", []))
                for c, why in er.items():
                    if c in all_cats:
                        lines.append(f"> - 📢 已向店主报告：**{c}** 未覆盖，原因：{why}")
            except (OSError, json.JSONDecodeError):
                pass
        if low:
            parts = []
            for c, lacks in low.items():
                parts.append(f"{c}({'、'.join(lacks[:5])}{'…' if len(lacks) > 5 else ''})")
            lines.append(f"> - 小类候选<3个（深度参考）: {'；'.join(parts[:6])}"
                         f"{'…' if len(parts) > 6 else ''}")
        else:
            lines.append("> - ✅ 各大类小类候选均 ≥3 个")
        lines.append("")

    # ---- 品类发现状态（2026-08-23：大模型发现新小类必须显式可见，不静默）----
    disc = summary.get("category_discovery") or {}
    if disc:
        lines.append("> 🆕 **品类发现状态**：")
        if disc.get("status") == "PENDING_REVIEW":
            cands = disc.get("new_candidates") or []
            details = disc.get("new_candidate_details") or []
            # 2026-08-23：候选附 evidence（代表商品链接），店主可点开实物判断是否纳入
            if details:
                for c in details:
                    w = c.get("word", "")
                    sc = c.get("supply_count")
                    ev = c.get("evidence") or {}
                    if ev.get("url"):
                        thumb = f" ![代表图]({ev['image']})" if ev.get("image") else ""
                        lines.append(
                            f"> - **{w}**（供给{sc if sc is not None else '?'}）"
                            f"｜[代表商品🔗]({ev['url']}){thumb}")
                    else:
                        lines.append(f"> - **{w}**（供给{sc if sc is not None else '?'}）"
                                     f"（无代表商品链接）")
                lines.append(f"> - 待店主过目确认（回复「纳入 A,B」进常规池 /「丢弃 C」）")
            else:
                lines.append(f"> - 发现 **{len(cands)}** 个新品类候选"
                             f"（{'、'.join(cands[:8])}），待店主过目确认"
                             f"（回复「纳入 A,B」进常规池 /「丢弃 C」）")
        elif disc.get("executed"):
            lines.append(f"> - ✅ 已执行方向词搜索（{disc.get('titles', 0)} 条标题样本），"
                         f"本轮无新品类候选（供给验证未通过或已在常规池）")
        else:
            lines.append("> - ⚠️ **本轮未执行品类发现**——缺少标题样本，"
                         "动态扩充未发生（按流程应先搜大类方向词→LLM 提取新品类）")
        lines.append("")

    # ---- 趋势概览 ----
    if trends:
        lines.append("## 📈 本期趋势（跨平台）")
        lines.append("| 关键词 | 热度 | 方向 | 来源平台 | 抖音验证 |")
        lines.append("|--------|------|------|----------|----------|")
        direction_icon = {"UP": "🔼", "DOWN": "🔽", "STABLE": "➡️"}
        for t in trends[:10]:
            platforms = t.get("source_platforms") or "未知"
            dy = t.get("douyin_verified") or "UNVERIFIED"
            lines.append(f"| {t['keyword']} | {t['heat_score']} | "
                         f"{direction_icon.get(t['trend_direction'], t['trend_direction'])} | "
                         f"{platforms} | {dy} |")
        lines.append("")

    # ---- 品类与价格带 ----
    if categories:
        lines.append("## 🎯 推荐品类与价格带")
        lines.append("| 品类 | 机会分 | 建议价格带 | 进货成本 | 预期毛利 |")
        lines.append("|------|--------|-----------|----------|----------|")
        # 审查 L3（8/23 全量审计）：去掉 [:8] 截断——10 大类应全部展示，
        # 与"品类选全"叙事一致（原按机会分排序截断会隐藏后 2 大类）
        for c in categories:
            band = "-"
            if c["best_pricing_band_min"] is not None:
                band = f"¥{c['best_pricing_band_min']}-{c['best_pricing_band_max']}"
            margin = f"{int(c['expected_margin'] * 100)}%" if c["expected_margin"] is not None else "-"
            cost = f"¥{c['estimated_cost']}" if c["estimated_cost"] is not None else "-"
            lines.append(f"| {c['category_name']} | {c['opportunity_score'] or '-'} | {band} | "
                         f"{cost} | {margin} |")
        lines.append("")

    # ---- 商品清单 (核心，含推荐理由 AC2 + 抖音验证提示 v1.1) ----
    # 审查 2.1：编号基准与审核端共用 dao.numbered_recommended_products
    numbered = dao.numbered_recommended_products(batch_id)
    # P4 修复 (2026-08-31 审查)：曾通过但当前评分不足的商品不静默——
    # fix 人工改分/重评使 recommendation 降至 PASS 后，商品退出编号清单，
    # 需显式提示店主复核（维持通过 or 撤回）
    demoted = [p for p in products
               if p["status"] in ("CROSS_PLATFORM_APPROVED", "FULLY_APPROVED")
               and (p.get("recommendation") or "") == "PASS"]
    if demoted:
        lines.append("> ⚠️ **曾通过但当前评分不足**（人工修正/重评后推荐结论降至 PASS，"
                     "已不在下方推荐清单）：")
        for p in demoted:
            lines.append(f"> - {md_escape(p['product_name'])}（总分 {p.get('total_score')}，"
                         f"状态 {p['status']}）——请复核：维持通过，或撤回处理")
        lines.append("")
    if numbered:
        lines.append("## 🛍️ 推荐商品清单（请审核）")
        lines.append("")
        rank_icon = {1: "🥇", 2: "🥈", 3: "🥉"}
        status_badge = {
            "CROSS_PLATFORM_APPROVED": "✅跨平台已通过",
            "FULLY_APPROVED": "🏆完全通过",
            "REJECTED": "❌已拒绝",
            "DOUYIN_REJECTED": "🚫抖音不适用",
            "PENDING": "⏳待审核",
        }
        # 2026-08-23 修复：SCORECARD_MAX_PRODUCTS=None 时不截断（全部达标商品进清单，
        # 与门禁"推荐覆盖全大类"一致——15 截断会隐藏新补品类达标款）
        items = numbered[:SCORECARD_MAX_PRODUCTS] if SCORECARD_MAX_PRODUCTS else numbered
        for item in items:
            i, p = item["number"], item["product"]
            rec = p["recommendation"]
            rec_badge = {"STRONG_BUY": "🔴 强推", "BUY": "🟡 推荐"}.get(rec, rec)
            price = f"¥{p['price']}" if p["price"] is not None else "未知"
            margin = ""
            if p["price"] and p["sourcing_cost"]:
                # 审查 3.11：毛利口径统一走 config，避免魔法数字漂移
                m = (p["price"] - p["sourcing_cost"]
                     - p["price"] * PLATFORM_FEE_RATE - SHIPPING_COST) / p["price"]
                margin = f"｜毛利≈{m:.0%}"
            icon = rank_icon.get(i, "")
            if p.get("retracted_at"):
                st = "↩️已撤回"
            else:
                st = status_badge.get(p["status"], p["status"])
            confidence = f" ｜置信度:{p['confidence_level'] or 'N/A'}"
            # 审查 3.9/Nit3：数据源 JSON 解析展示，避免原始字符串
            try:
                src = json.loads(p["data_sources"]) if p.get("data_sources") else []
                sources_str = "、".join(src) if src else "跨平台"
            except (json.JSONDecodeError, TypeError):
                sources_str = p.get("data_sources") or "跨平台"
            sources = f" ｜数据源:{sources_str}"
            # 审查 3.9：商品名 Markdown 转义（竖线/换行破坏表格与排版）
            name_escaped = md_escape(p["product_name"])
            lines.append(f"### {i}. {icon} {name_escaped}  `{rec_badge}` `{st}`")
            lines.append("")
            lines.append(f"- 💰 **售价**: {price} {margin}{confidence}{sources}")
            if p["sales_volume"]:
                lines.append(f"- 🔥 **销量**: {p['sales_volume']}")
            # 审查 2.1：六维摘要（含满分标注），移除已退役的差异化分；旧批次缺视觉/口碑显示 "-"
            # Q2 修复 (2026-08-31)：missing_dims 标记的维度显示 "—/满分"（未验证≠得分），
            # 不再显示保守分数伪装——与顶部数据完整度横幅呼应
            try:
                md = set(json.loads(p["missing_dims"])) if p.get("missing_dims") else set()
            except (json.JSONDecodeError, TypeError):
                md = set()

            def _dim(v, full, missing=False):
                if missing:
                    return f"—/{full}"
                return f"{v:.0f}/{full}" if v is not None else f"-/{full}"

            # 限制4 (2026-08-31)：置信度量化——总分后显示 ±区间（未验证维满分和的一半）
            unc = p.get("uncertainty") or 0
            unc_suffix = f" ±{unc:.0f}" if unc else ""
            lines.append(f"- ⭐ **综合评分**: **{p['total_score']}/100**{unc_suffix} "
                         f"(趋势{_dim(p.get('trend_score'), 15)} "
                         f"竞争{_dim(p.get('competition_score'), 15)} "
                         f"利润{_dim(p.get('profit_score'), 20)} "
                         f"内容{_dim(p.get('content_score'), 10)} "
                         f"视觉{_dim(p.get('visual_score'), 20, '视觉' in md)} "
                         f"口碑{_dim(p.get('reputation_score'), 20, '口碑' in md)})")
            lines.append(f"- 📝 **推荐理由**: {md_escape(p['reasoning'])}")
            if p["verification_prompt"]:
                lines.append(f"- 🎬 **抖音验证提示**: {md_escape(p['verification_prompt'])}")
            if p["image_url"]:
                # 审查 3.9：URL 仅允许 http(s)，防 javascript: 等注入
                link = safe_url(p["product_url"] or p["image_url"])
                if link:
                    lines.append(f"- 🖼️ [商品链接]({link})")
            lines.append("")

        # ---- 两步制审核指引 ----
        lines.append("---")
        lines.append("## ✅ 审核方式（两步制）")
        lines.append("### 第一步 · 跨平台审核")
        lines.append("请在下方对话框直接回复，例如：")
        lines.append("")
        lines.append("- `✅ 1,3,5` → 跨平台通过（状态: CROSS_PLATFORM_APPROVED）")
        lines.append("- `❌ 2,4 理由: 款式普通` → 拒绝并记录原因（状态: REJECTED）")
        lines.append("")
        lines.append("### 第二步 · 抖音人工验证")
        lines.append("请按各商品的「抖音验证提示」在抖音搜索确认后回复：")
        lines.append("")
        lines.append("- `抖音✅ 1,3` → 抖音验证通过（状态: FULLY_APPROVED，正式纳入选品集）")
        lines.append("- `抖音❌ 5 理由: 内容冷门` → 抖音不适用（状态: DOUYIN_REJECTED）")
        lines.append("")
        lines.append("### 审核纠错 · 撤回（Q3 新增 2026-08-31）")
        lines.append("审核失误（手滑通过/误拒）可**版本化撤回**——原状态保留可追溯，不再视为有效结论：")
        lines.append("")
        lines.append("- `撤回 1,3 理由: 审核错误` → 商品标记「↩️已撤回」（必须附理由，防手滑）")
        lines.append("- `撤回 1,3 批次: W20260823C 理由: 审错批次` → 显式指定批次，防止误撤")
        lines.append("")
        lines.append("### 人工修正与恢复（2026-08-31 新增）")
        lines.append("- `修正 1 视觉 16 理由: 已复核` → 人工修正维度分并重算总分/推荐/置信度"
                     "（缺数据时给「—」的维度，可复核后手动补分）")
        lines.append("- `恢复 1 理由: 重新审核` → 撤回的商品重新进入待审（打回 PENDING，审计日志保留）")
        lines.append("")
        lines.append("- `🔄 重新分析` → 触发工作流重跑")
        lines.append("")
        lines.append(f"> 共 {len(numbered)} 个推荐商品（另有 {len(products) - len(numbered)} 个未达阈值未推送）。"
                     f"⚠️ 数据基于跨平台代理（无抖音原生数据），上架前请务必完成抖音人工验证。")
    else:
        lines.append("## 🛍️ 推荐商品清单")
        lines.append("")
        lines.append("> 本次没有产生达到推荐阈值的商品，或商品数据源未接入。"
                     "请先确认 cn-ecommerce-search 连接器已配置。")

    # ---- 候选品类推荐（品类发现闭环：每次跑完推送候选，店主「纳入/拉黑」确认）----
    try:
        import category_pool as cp
        pool = cp.load_pool()
        candidates = pool.get("candidate") or []
        # 品类发现小结（2026-08-21 改进：无论是否有候选都输出，动态扩充闭环可见）
        lines.append("")
        lines.append("## 🆕 品类发现小结")
        lines.append("")
        if candidates:
            lines.append("> 候选池有 **%d** 个新品类待确认（大模型从真实数据发现，经数据源验证）。"
                         "回复「纳入 品类A,品类B」**直接纳入常规池**（一次确认到位），"
                         "或「拉黑 品类C」排除：" % len(candidates))
            lines.append("")
            for c in candidates:
                lines.append(f"- 🔍 **{c}**")
            lines.append("")
            lines.append("> 执行：`python category_discover.py commit --items 品类A,品类B` 或 `--block 品类C`")
        else:
            lines.append("> 本次未发现新的候选品类（或候选池为空）。"
                         "品类范围由常规池 11 大类驱动，新品类经「大类搜索→LLM 提取→店主确认」"
                         "确认后直接进常规池（2026-08-21 简化：无二次确认）。")
        lines.append("")
    except Exception:
        # 候选品类读取失败不影响主清单
        pass

    return "\n".join(lines)


def check_report_gate(coverage: dict, exempt_path: str = None,
                      recommended_categories: list = None) -> tuple:
    """品类选全硬门禁（2026-08-23 升级：全大类覆盖 + 推荐覆盖，店主决策）。
    返回 (passed, reasons, exempt_reasons)：
    1) 候选商品总数 ≥ CANDIDATE_MIN_COUNT
    2) 候选覆盖 ≥ CANDIDATE_MIN_CATEGORIES（11/11 全部大类）
    3) **推荐商品覆盖 ≥ RECOMMEND_MIN_CATEGORIES（11/11）**——清单每个大类都要有推荐
    4) 未覆盖大类不静默：确认真实供给不足的大类须由店主确认后写入豁免文件
       （data/input/_category_exempt.json 含 reasons）作为"已报告记录"；否则拒绝出清单
    不达标拒绝生成清单（main.py cmd_report 调用）。"""
    from config import (CANDIDATE_MIN_COUNT, CANDIDATE_MIN_CATEGORIES,
                        RECOMMEND_MIN_CATEGORIES, CANDIDATE_IMAGE_RATIO,
                        CATEGORY_EXEMPT)
    reasons = []
    if not coverage or not coverage.get("total_categories"):
        # 无 coverage 数据（历史批次/未 run）——无法校验，视为通过
        return True, [], {}
    total = coverage.get("total_candidates", 0)
    if total < CANDIDATE_MIN_COUNT:
        reasons.append(
            f"候选商品仅 {total} 个（需 ≥{CANDIDATE_MIN_COUNT}，按每品类 ≥3 抓取）")
    # 候选带图率校验（2026-08-23 修复：候选必须带图，无图款视觉保守档上不了推荐线，
    # 会导致"候选有但推荐无"——带图率不足直接拒绝，从源头杜绝凑数无图款）
    total_img = coverage.get("total_with_image", total)
    if total and total_img < total * CANDIDATE_IMAGE_RATIO:
        reasons.append(
            f"候选带图率 {total_img}/{total}（需 ≥{CANDIDATE_IMAGE_RATIO:.0%}）——"
            f"无图候选视觉分走保守档无法推荐，请优先抓取带图款"
            f"（1688 无图款只作货源价参考）")
    covered = len(coverage.get("covered_categories", []))
    total_cats = coverage.get("total_categories", 0)
    # 先读豁免文件（店主已确认的"报告记录"），候选与推荐缺失都扣除
    exempt_cats = set(CATEGORY_EXEMPT)
    invalid_exempt = []
    exempt_reasons = {}
    if exempt_path and os.path.exists(exempt_path):
        try:
            with open(exempt_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            cats = data.get("categories") or []
            reasons_map = data.get("reasons") or {}
            # 审查 G2（8/21）：豁免必须显式记录原因（reasons 一一对应），
            # 缺原因的豁免视为无效——防"记录原因防偷懒"被绕过
            valid = [c for c in cats if reasons_map.get(c)]
            invalid_exempt = [c for c in cats if not reasons_map.get(c)]
            exempt_cats |= set(valid)
            exempt_reasons = {c: reasons_map[c] for c in valid}
        except (OSError, json.JSONDecodeError):
            pass
    if covered < CANDIDATE_MIN_CATEGORIES:
        reasons.append(f"候选大类覆盖 {covered}/{total_cats}（需 {CANDIDATE_MIN_CATEGORIES}）")
    # 推荐覆盖校验（2026-08-23：清单里每个大类都要有推荐商品；店主确认的豁免类除外）
    # H2（8/23 审查）：不再降级"候选当推荐"——不传推荐时视为空集（推荐覆盖 0，更严格）。
    # 生产调用方 main.py 总是传真实推荐；历史批次无 coverage 数据已在上面提前 return。
    if recommended_categories is None:
        recommended_categories = []
    all_cats = set(coverage.get("covered_categories", [])) | \
        set(coverage.get("uncovered_categories", []))
    rec_covered = set(recommended_categories)
    # H1（8/23 审查）：豁免类必须与 all_cats（11 大类）取交集——
    # 否则豁免文件写"不存在的类"可把数量凑满 11 绕过推荐覆盖校验。
    exempt_valid = exempt_cats & all_cats
    missing_rec = sorted((all_cats - rec_covered) - exempt_valid)
    if len((rec_covered & all_cats) | exempt_valid) < RECOMMEND_MIN_CATEGORIES:
        reasons.append(
            f"推荐覆盖不足（需 {RECOMMEND_MIN_CATEGORIES} 大类）——缺: "
            f"{'、'.join(missing_rec[:8])}{'…' if len(missing_rec) > 8 else ''}，"
            f"这些大类在清单里没有推荐商品，且无店主确认记录")
    # 未覆盖大类扣除豁免（店主确认记录），否则拒绝
    real_uncovered = [c for c in (coverage.get("uncovered_categories") or [])
                      if c not in exempt_cats]
    if real_uncovered:
        reasons.append(
            f"未覆盖大类（无店主确认记录）: {'、'.join(real_uncovered)}"
            f"——请向店主报告原因（试过什么词/供给多少），店主确认后写入"
            f" _category_exempt.json 才允许缺失")
    if invalid_exempt:
        reasons.append(f"豁免文件缺 reasons 原因，记录无效（请补全原因）: "
                       f"{'、'.join(invalid_exempt)}")
    return (not reasons), reasons, exempt_reasons


def main():
    ap = argparse.ArgumentParser(description="生成选品清单 Markdown")
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--db-path", default=None)
    args = ap.parse_args()

    dao = Dao(args.db_path) if args.db_path else Dao()
    report = format_batch_report(dao, args.batch_id)
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
