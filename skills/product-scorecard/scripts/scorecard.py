"""
Skill 4: 选品评分卡 - 六维评分（贾真五步选品法 & 蝉妈妈诊断逻辑蒸馏）

六维（总分 100）：
  趋势分(15)   - 品类在当批趋势中的方向
  竞争分(15)   - 同款竞品数
  利润分(20)   - 毛利率（公式沿用 Skill 3，选品首要）
  内容分(10)   - 同款视频数 + 场景词加成
  视觉质感分(20) - 视觉大模型评估设计感/质感/风格/尺码（新增）
  口碑分(20)   - 真实评价正面率/负面信号（新增）

结论: >=80 STRONG_BUY, >=65 BUY, else PASS；仅输出 BUY 及以上。
仅处理真实数据；无输入则 DATA_MISSING，视觉/口碑缺失按保守档计并降置信度，绝不伪造。
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
from db.dao import Dao, connection  # noqa: E402
from data_source_adapter import read_skill_input, to_float, to_int  # noqa: E402
from config import OWNER_PREFERENCES  # noqa: E402  系统审查 2.1：店主偏好接线
# 审查 C1（8/23 全量审计）：费率/运费统一走 config，消除双轨硬编码漂移
from config import PLATFORM_FEE_RATE, SHIPPING_COST  # noqa: E402

SCENE_WORDS = ["工装", "健身", "约会", "通勤", "婚礼", "商务", "户外", "机车", "度假"]
STYLE_WHITELIST = {"美式复古", "极简", "暗黑", "老钱风", "嘻哈", "工装", "日系", "街头潮流", "其他"}

# 六维满分（reasoning 展示用）
MAX_SCORES = {"trend": 15, "competition": 15, "profit": 20,
              "content": 10, "visual": 20, "reputation": 20}


def load_products() -> (list, str):
    result = read_skill_input("product-scorecard", pattern="*_products.json")
    if not result.is_ok():
        return None, result.message
    products = [p for p in result.data if isinstance(p, dict) and p.get("product_name")]
    return products, None


def load_visual_map() -> dict:
    """读取视觉评估结果，构建 {product_name: 视觉记录} 映射"""
    result = read_skill_input("product-scorecard", pattern="*_visual.json")
    if not result.is_ok():
        return {}
    return {v["product_name"]: v for v in result.data
            if isinstance(v, dict) and v.get("product_name")}


def load_link_map() -> dict:
    """读取链接验证结果（审查 3.2：代码级兜底——BAD 链接商品强制 PASS，
    不依赖 Agent 手动剔除），构建 {product_name: {ok, reason}} 映射"""
    result = read_skill_input("product-scorecard", pattern="*_link_check.json")
    if not result.is_ok():
        return {}
    return {v["product_name"]: v for v in result.data
            if isinstance(v, dict) and v.get("product_name")}


def margin_of(price, cost) -> float:
    """毛利率（沿用 Skill 3 公式）。审查 3.6：价格/成本先防御转换"""
    price = to_float(price)
    cost = to_float(cost)
    if not price or not cost:
        return None
    return (price - cost - price * PLATFORM_FEE_RATE - SHIPPING_COST) / price


def trend_score_of(dao: Dao, category: str, batch_id: str) -> (int, str):
    """趋势分（0-15）：品类与当批趋势关键词双向匹配"""
    with connection(dao.db_path) as conn:
        rows = conn.execute(
            "SELECT keyword, trend_direction FROM trends WHERE batch_id = ?", (batch_id,)
        ).fetchall()
    if not rows:
        return 6, "本批无趋势数据"
    score_map = {"UP": 15, "STABLE": 10, "DOWN": 4}
    for row in rows:
        kw = row["keyword"] or ""
        if not kw:
            continue
        if kw in category or category in kw:
            direction = row["trend_direction"]
            return score_map.get(direction, 6), f"品类「{kw}」处于{direction}趋势"
    return 6, "品类未在本期趋势榜单中"


def competition_score_of(count: int) -> (int, str):
    """竞争分（0-15）"""
    if count is None:
        return 6, "竞品数量未知"
    if count < 100:
        return 15, f"同款仅{count}件，竞争极小"
    if count < 500:
        return 12, f"同款{count}件，竞争适中"
    if count < 2000:
        return 9, f"同款{count}件，竞争偏大"
    if count < 5000:
        return 6, f"同款{count}件，竞争激烈"
    return 3, f"同款{count}件，红海"


def profit_score_of(margin: float) -> (int, str):
    """利润分（0-20），毛利是选品首要维度，满档最高"""
    if margin is None:
        return 8, "毛利未知"
    if margin >= 0.30:
        return 20, f"毛利率{margin:.0%}达标"
    if margin >= 0.20:
        return 15, f"毛利率{margin:.0%}尚可"
    if margin >= 0.15:
        return 10, f"毛利率{margin:.0%}偏低"
    if margin >= 0.10:
        return 5, f"毛利率{margin:.0%}接近红线"
    return 0, f"毛利率{margin:.0%}不达标"


def content_score_of(video_count: int, title: str) -> (int, str):
    """内容分（0-10）"""
    if video_count is None:
        base, note = 3, "同款视频数未知"
    elif video_count >= 500:
        base, note = 9, f"同款视频{video_count}个，内容热度高"
    elif video_count >= 100:
        base, note = 7, f"同款视频{video_count}个，内容热度中"
    elif video_count >= 20:
        base, note = 5, f"同款视频{video_count}个，内容热度低"
    else:
        base, note = 3, f"同款视频{video_count}个，内容冷门"
    scene = [w for w in SCENE_WORDS if w in (title or "")]
    if scene:
        base = min(base + 1, 10)
        note += f"；含场景词({','.join(scene)})"
    return base, note


def visual_score_of(visual: dict) -> (int, str):
    """视觉质感分（0-20）。视觉大模型评估设计感/质感/风格/尺码。
    Q1 修复（2026-08-31）：未评估（无图/无 Key/调用失败）→ 返回 None——
    由调用方按保守 0 分计并标记 missing_dims。不再伪装成 8 分，
    避免"未验证"与"真实低分"在分数上无法区分。"""
    if not visual or visual.get("status") != "ok":
        reason = ((visual or {}).get("reason") or "").strip()
        suffix = f"({reason})" if reason else ""   # Nit2：空 reason 省略括号
        return None, f"视觉未评估{suffix}（未验证，按保守 0 分计）"
    score = visual.get("visual_score")
    if score is None:
        return None, "视觉分缺失（未验证，按保守 0 分计）"
    style = visual.get("style_tag", "")
    tag = f"，风格:{style}" if style else ""
    return score, f"设计感{visual.get('design_score')}/质感{visual.get('texture_score')}/尺码{visual.get('size_score')}{tag}"


def reputation_score_of(positive_rate, negative_signals) -> (int, str):
    """口碑分（0-20）。正面率分段 + 负面信号扣分。
    Q1 修复（2026-08-31）：无数据 → 返回 None（未验证不参与计分，调用方按保守
    0 分计并标记 missing_dims）——不再与"真实差口碑"共用 8 分，避免"新品无评价"
    与"被漏搜的差口碑款"两类商品在分数上无法区分。"""
    rate = to_float(positive_rate)
    if rate is None:
        return None, "口碑数据未知（未验证，按保守 0 分计）"
    if rate >= 0.9:
        base, note = 20, f"好评率{rate:.0%}，口碑极佳"
    elif rate >= 0.8:
        base, note = 16, f"好评率{rate:.0%}，口碑良好"
    elif rate >= 0.7:
        base, note = 12, f"好评率{rate:.0%}，口碑一般"
    elif rate >= 0.6:
        base, note = 8, f"好评率{rate:.0%}，口碑偏低"
    else:
        base, note = 4, f"好评率{rate:.0%}，口碑差"
    # 审查 2.2：负面信号类型防御——字符串按单条处理，避免按字符数扣分/拆字
    if isinstance(negative_signals, str):
        negs = [negative_signals]
    else:
        negs = [s for s in (negative_signals or []) if isinstance(s, str)]
    if negs:
        base = max(0, base - 2 * len(negs))
        note += f"；负面信号:{'、'.join(negs)}"
    return base, note


def build_reasoning(name: str, dims: dict, notes: dict) -> str:
    parts = [f"「{name}」"]
    for key in ["trend", "competition", "profit", "content", "visual", "reputation"]:
        parts.append(f"{notes[key]}({dims[key]}/{MAX_SCORES[key]})")
    return "；".join(parts)


def owner_preference_adjust(name, style_tag, price, v_score, v_note, total):
    """店主偏好接线（系统审查 2.1）——让 8/20 定稿的方法论真正驱动选品：
    1) style_tag 命中店主拒绝风格（reject_style 中的风格名）→ 视觉分降档 -6（下限 0）
    2) 商品名含拒绝描述词（太土/老套/廉价等）→ 总分降权 -3
    （2026-08-21 店主决策：去掉价位带降权——未有真实销售数据前不设价格上限，
    避免把低价真实品类（裤链/方巾等）误伤；价格带仅作市场参考，见 pricing-analyzer）
    返回 (v_score, v_note, total, extra_notes)"""
    prefs = OWNER_PREFERENCES or {}
    reject_style = prefs.get("reject_style") or []
    reject_styles = {s for s in reject_style if s in STYLE_WHITELIST}
    reject_words = [s for s in reject_style if s not in STYLE_WHITELIST]
    extra = []
    old_v_score = v_score

    if style_tag in reject_styles:
        v_score = max(0, v_score - 6)
        v_note = f"{v_note}；命中店主拒绝风格「{style_tag}」"
        # 复核修复：风格拒绝降视觉分时联动 total（否则只"看起来"降、总分不变）
        total += v_score - old_v_score
        extra.append(f"命中店主拒绝风格「{style_tag}」，视觉分降档")
    if any(w in (name or "") for w in reject_words):
        total -= 3
        hit = [w for w in reject_words if w in (name or "")]
        extra.append(f"标题含店主拒绝描述「{'、'.join(hit)}」，降权")
    # 注：price 参数保留签名兼容，不再参与降权（2026-08-21）
    return v_score, v_note, total, extra


def main():
    ap = argparse.ArgumentParser(description="选品评分卡 - 六维评分")
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--db-path", default=None)
    # 审查 C1（8/23 全量审计）：min-score 默认值统一走 config（原硬编码 65）
    from config import SCORECARD_MIN_SCORE as _CFG_MIN_SCORE  # noqa: E402
    ap.add_argument("--min-score", type=float, default=_CFG_MIN_SCORE)
    # 2026-08-23 修复：max_products 默认不再截断（None=全部输出）。
    # 根因：门禁要求"推荐覆盖 10/10 大类"，而 15 个截断把新补的耳饰/腕饰/挂饰等
    # 达标款（65-70 分）全隐藏了——清单看起来永远只有老几样，与"品类选全"门禁矛盾。
    # 实测：W20260823C 有 33 个达标商品，15 截断隐藏 18 个（含眼镜框/素圈/锁骨链/腰链/耳钉等关键品类）。
    # 保留参数兼容（单独脚本调用可限制），默认全部输出。
    ap.add_argument("--max-products", type=int, default=None)
    args = ap.parse_args()

    dao = Dao(args.db_path) if args.db_path else Dao()
    products, err = load_products()
    if products is None:
        print(json.dumps({"status": "DATA_MISSING", "products": [],
                          "message": f"候选商品数据缺失，已跳过本 Skill。原因: {err}"},
                         ensure_ascii=False))
        return 0

    visual_map = load_visual_map()
    link_map = load_link_map()   # 审查 3.2：链接验证结果（BAD 强制 PASS）

    scored = []
    link_excluded = []           # 因链接无效被剔除的商品（输出可见，不静默）
    for p in products:
        category = p.get("category") or ""
        name = p["product_name"]
        # 审查 3.2：链接无效 → 强制 PASS（代码级兜底，不依赖 Agent 手动剔除）
        link = link_map.get(name)
        link_bad = link is not None and not link.get("ok")
        if link_bad:
            link_excluded.append({"product_name": name,
                                  "reason": (link.get("reason") or "链接不可访问")})
        t_score, t_note = trend_score_of(dao, category, args.batch_id)
        comp_count = to_int(p.get("competition_count"))
        video_count = to_int(p.get("video_count"))
        sales_volume = to_int(p.get("sales_volume"))
        price_f = to_float(p.get("price"))
        c_score, c_note = competition_score_of(comp_count)
        cost = p.get("sourcing_cost")
        if cost is None:
            cat = dao.get_category_by_name(category)
            if cat and cat.get("estimated_cost") is not None:
                cost = cat["estimated_cost"]
        margin = margin_of(price_f, cost)
        pr_score, pr_note = profit_score_of(margin)
        co_score, co_note = content_score_of(video_count, name)
        visual = visual_map.get(name)
        v_score, v_note = visual_score_of(visual)
        rp_score, rp_note = reputation_score_of(p.get("positive_rate"),
                                                p.get("negative_signals"))
        # Q1 修复：未验证维按保守 0 分计，并记录 missing_dims（报告层据此显示"—"
        # 与"数据完整度横幅"，不再让"无数据"伪装成分数）
        missing_dims = []
        if v_score is None:
            v_score, missing_dims = 0, missing_dims + ["视觉"]
        if rp_score is None:
            rp_score, missing_dims = 0, missing_dims + ["口碑"]
        # 限制4 (2026-08-31)：分数区间半宽 = 未验证维满分和的一半（置信度量化）
        # 注意：missing_dims 存中文维名，满分映射到 MAX_SCORES
        _DIM_FULL = {"视觉": MAX_SCORES["visual"], "口碑": MAX_SCORES["reputation"]}
        uncertainty = sum(_DIM_FULL[d] for d in missing_dims if d in _DIM_FULL) / 2
        total = t_score + c_score + pr_score + co_score + v_score + rp_score

        # 系统审查 2.1：店主偏好接线（拒绝风格降视觉分 / 拒绝描述词降权；价带降权已于 8-21 移除）
        style_tag = (visual or {}).get("style_tag")
        v_score, v_note, total, pref_notes = owner_preference_adjust(
            name, style_tag, price_f, v_score, v_note, total)

        recommendation = "STRONG_BUY" if total >= 80 else ("BUY" if total >= 65 else "PASS")
        if link_bad:
            recommendation = "PASS"

        dims = {"trend": t_score, "competition": c_score, "profit": pr_score,
                "content": co_score, "visual": v_score, "reputation": rp_score}
        notes = {"trend": t_note, "competition": c_note, "profit": pr_note,
                 "content": co_note, "visual": v_note, "reputation": rp_note}
        reasoning = build_reasoning(name, dims, notes)
        if pref_notes:
            reasoning += "；" + "；".join(pref_notes)
        if link_bad:
            reasoning = f"链接无效已剔除（{(link.get('reason') or '不可访问')}）；" + reasoning

        # 置信度：六个数据点任一缺失即降档（视觉/口碑缺失常见于数据源未接入）
        missing_count = sum(1 for v in (comp_count, video_count, cost) if v is None)
        if visual is None or visual.get("status") != "ok":
            missing_count += 1
        if p.get("positive_rate") is None:
            missing_count += 1
        confidence = "HIGH" if missing_count == 0 else ("MEDIUM" if missing_count <= 2 else "LOW")
        core_keyword = category or name[:12]
        verification_prompt = (
            f"请在抖音搜索「{core_keyword}」，查看前 10 条视频的点赞量和"
            f"评论区反馈，判断该内容在抖音是否有潜力"
        )
        # style_tag 已在偏好接线处定义（267 行），此处复用

        # 幂等（8/21 修复）：同批次同商品已存在 → 更新评分，不重复入库（不覆盖审核状态）
        existing = dao.get_product_by_batch_and_name(args.batch_id, name)
        if existing:
            # 审查 S1（8/21）：已审核商品（非 PENDING）保留原 recommendation，
            # 避免重评降 PASS 后编号漂移——已通过商品在清单中"凭空消失"。
            # 只更新评分字段，推荐结论以审核时为准；reasoning 标注说明。
            final_recommendation = recommendation
            if existing.get("status") not in ("PENDING", None):
                final_recommendation = existing.get("recommendation") or recommendation
                reasoning = (f"（已审核商品，评分已更新但推荐结论保留：{final_recommendation}）；"
                             + reasoning)
            dao.update_product_scores(
                existing["id"],
                trend_score=t_score, competition_score=c_score, profit_score=pr_score,
                content_score=co_score, differentiation_score=0,
                visual_score=v_score, reputation_score=rp_score, style_tag=style_tag,
                total_score=total, recommendation=final_recommendation, reasoning=reasoning,
                confidence_level=confidence, sourcing_cost=cost, price=price_f,
                verification_prompt=verification_prompt,
                missing_dims=missing_dims,   # Q1 修复：未验证维标记持久化（报告层消费）
                uncertainty=uncertainty,     # 限制4：分数区间半宽
                # 审查 N1（8/21）：幂等命中时刷新链接/平台/销量（链接修复场景）
                product_url=p.get("product_url"),
                image_url=p.get("image_url"),
                # 审查 R1（8/21 复核）：幂等命中不传"未知"默认值——缺字段时传 None，
                # 被 update 的 None 过滤拦截 → 保留 DB 中已入库的真实平台（防留痕被覆盖）
                source_platform=p.get("source_platform"),
                sales_volume=sales_volume,
                # 审查 S2（8/21）：本次无货源价时显式清空旧成本，防展示残留
                force_none={"sourcing_cost"} if cost is None else None,
            )
            recommendation = final_recommendation
            pid = existing["id"]
        else:
            pid = dao.insert_product(
                product_name=name,
                category_id=category,
                source_platform=p.get("source_platform", "未知"),
                price=price_f,
                sales_volume=sales_volume,
                image_url=p.get("image_url"),
                product_url=p.get("product_url"),
                sourcing_cost=cost,
                trend_score=t_score, competition_score=c_score, profit_score=pr_score,
                content_score=co_score, differentiation_score=0,
                visual_score=v_score, reputation_score=rp_score, style_tag=style_tag,
                total_score=total, recommendation=recommendation, reasoning=reasoning,
                confidence_level=confidence,
                douyin_verified=False,
                # 审查 N4（8/21）：data_sources 不再写死，取商品实际来源平台
                data_sources=[p.get("source_platform", "未知")] if p.get("source_platform") else [],
                verification_prompt=verification_prompt,
                missing_dims=missing_dims,   # Q1 修复：未验证维标记持久化
                uncertainty=uncertainty,     # 限制4：分数区间半宽
                batch_id=args.batch_id,
            )
        scored.append({
            "product_id": pid,
            "product_name": name,
            "category": category,
            "price": price_f,
            "image_url": p.get("image_url"),
            "product_url": p.get("product_url"),
            "sourcing_cost": cost,
            "total_score": total,
            "uncertainty": uncertainty,
            "confidence_level": confidence,
            "style_tag": style_tag,
            "dimensions": dims,
            "missing_dims": missing_dims,
            "recommendation": recommendation,
            "reasoning": reasoning,
            "douyin_verified": False,
            "verification_prompt": verification_prompt,
        })

    scored.sort(key=lambda x: -x["total_score"])
    scored = [s for s in scored if s["recommendation"] in ("STRONG_BUY", "BUY")
              and s["total_score"] >= args.min_score]
    # 2026-08-23 修复：默认不截断（None=全部达标商品输出）。
    # 截断会隐藏新补品类（耳饰/腕饰/挂饰等）的达标款，与门禁"推荐覆盖全大类"矛盾。
    if args.max_products:
        scored = scored[: args.max_products]

    print(json.dumps({
        "status": "OK" if scored else "DATA_MISSING",
        "batch_id": args.batch_id,
        "products": scored,
        "link_excluded": link_excluded,   # 审查 3.2：链接无效被剔除的商品（不静默）
        "message": "" if scored else "无商品达到推荐阈值",
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
