# -*- coding: utf-8 -*-
"""六维评分区间与推荐决策（PRD FR-05 §9.2/§9.3）。

修复 P05：原实现「视觉/口碑缺失按 0 分计入」，总分最多 60，低于 65 推荐线——
把「未知」与「不值得做」混为一类。V2：

- 每维分别存 score/max_score/evidence_ids/availability/method_version；未知 score=null。
- 取消历史「8 分」默认值与趋势/竞争/内容的固定保守分。
- earned = 已有有效证据维度得分之和；unknown_max = 未知维度权重之和
  score_lower = clamp(earned + 已证实偏好扣分, 0, 100)
  score_upper = clamp(earned + unknown_max + 已证实偏好扣分, 0, 100)
  evidence_completeness = 已有有效证据维度权重之和 / 100
- 不再输出缺乏统计依据的 `总分±不确定度`。
- decision 与人工审核 status 分离：STRONG_BUY/BUY/VERIFY/PASS。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .schemas import (DECISION_BUY, DECISION_PASS, DECISION_STRONG_BUY, DECISION_VERIFY,
                      DimensionScore)
from .pricing import VERDICT_HARD_REJECT

DIM_WEIGHTS = {"trend": 15, "competition": 15, "profit": 20, "content": 10,
               "visual": 20, "reputation": 20}
SCENE_WORDS = ["工装", "健身", "约会", "通勤", "婚礼", "商务", "户外", "机车", "度假"]
AVAILABLE = "AVAILABLE"
UNKNOWN = "UNKNOWN"
CONFLICTED = "CONFLICTED"
STALE = "STALE"

# 关键门槛
GATE_LINK_VALID = "LINK_VALID"
GATE_PRIMARY_IMAGE_VISUAL = "PRIMARY_IMAGE_VISUAL"
GATE_SIZE_SPEC = "SIZE_SPEC"
GATE_OFFER_MATCHED = "PRODUCT_GRADE_OFFER"
GATE_AUDIENCE = "AUDIENCE_CLASSIFIABLE"
# 品类未识别（无小类）：品类适配、风格规则、品类级趋势/竞争/内容全都无法校验，
# 因此不能作为 BUY 放行（2026-10-18 加，配套方案 A 的宽松口径）。
GATE_CATEGORY = "CATEGORY_CLASSIFIED"
# 标题客群信号冲突/学生感：视觉模型只评设计质量、不判性别定位，
# 因此这类商品必须人工复核后才能放行（2026-10-18 加）。
GATE_AUDIENCE_REVIEW = "AUDIENCE_NEEDS_REVIEW"

# 客群标题信号（2026-10-18）：店主定位 20-30 岁年轻男性。
# 视觉大模型实测会把「for Women」的女款波西米亚项链判为 audience_fit=yes，
# 所以性别必须靠标题硬信号兜一层。
TITLE_FEMALE_RE = re.compile(
    r"(for\s+women|women'?s|womens|female|ladies|lady|for\s+girls?|girls?'s?|"
    r"女士|女款|女性|女式|少女|女装|闺蜜)", re.I)
TITLE_MALE_RE = re.compile(
    r"(for\s+men|men'?s|mens|male|for\s+boys?|男士|男款|男性|男式|unisex|男女|中性)", re.I)
# 学生感 / 情侣款：店主 8/20 明确「韩版学生感款式不符合定位」
TITLE_STUDENT_RE = re.compile(r"(student|school\s+style|校服|学生|校园|情侣|couple)", re.I)


def title_audience_flags(title: str) -> dict:
    """从标题提取客群硬信号。

    female_only: 只出现女性词、没有任何男性/中性词 → 明确女款，一票否决。
    needs_review: 带学生/情侣感 → 保留但不得直接 BUY（店主 8/20：学生感/情侣款不符合定位）。
        注意：标题同时出现 Men 与 Women 通常只是电商通用写法（男女皆可），
        不据此降级，否则会把大量正常男款误伤成待复核。
    """
    t = title or ""
    female = bool(TITLE_FEMALE_RE.search(t))
    male = bool(TITLE_MALE_RE.search(t))
    student = bool(TITLE_STUDENT_RE.search(t))
    return {
        "female": female, "male": male, "student": student,
        "female_only": female and not male,
        "needs_review": student,
    }

METHOD_VERSION = "scorecard-v2"


# ---------- 单维映射（复用现有"证据有效时"的分档） ----------

def score_trend(direction: str | None, matched_keyword: str = "") -> DimensionScore:
    if not direction:
        return DimensionScore("trend", None, DIM_WEIGHTS["trend"], UNKNOWN,
                              note="本批无匹配趋势数据（未知，不补保守分）")
    mapping = {"UP": 15, "STABLE": 10, "DOWN": 4}
    return DimensionScore("trend", mapping.get(direction, None), DIM_WEIGHTS["trend"],
                          AVAILABLE, note=f"匹配趋势词「{matched_keyword}」方向 {direction}")


def score_competition(count) -> DimensionScore:
    if count is None:
        return DimensionScore("competition", None, DIM_WEIGHTS["competition"], UNKNOWN,
                              note="同款竞品数未知")
    if count < 100:
        s, n = 15, f"同款仅{count}件"
    elif count < 500:
        s, n = 12, f"同款{count}件，竞争适中"
    elif count < 2000:
        s, n = 9, f"同款{count}件，竞争偏大"
    elif count < 5000:
        s, n = 6, f"同款{count}件，竞争激烈"
    else:
        s, n = 3, f"同款{count}件，红海"
    return DimensionScore("competition", s, DIM_WEIGHTS["competition"], AVAILABLE, note=n)


def score_profit(base_contribution_rate: float | None, note: str = "") -> DimensionScore:
    """利润维改为基于**基础贡献率**（PRD §9.2 复用证据有效时的映射）。"""
    if base_contribution_rate is None:
        return DimensionScore("profit", None, DIM_WEIGHTS["profit"], UNKNOWN,
                              note=note or "基础贡献率未知（缺商品级货源匹配/价格）")
    r = base_contribution_rate
    if r >= 0.30:
        s = 20
    elif r >= 0.20:
        s = 15
    elif r >= 0.15:
        s = 10
    elif r >= 0.10:
        s = 5
    else:
        s = 0
    return DimensionScore("profit", s, DIM_WEIGHTS["profit"], AVAILABLE,
                          note=f"基础贡献率{r:.0%}")


def score_content(video_count, title: str = "") -> DimensionScore:
    if video_count is None:
        return DimensionScore("content", None, DIM_WEIGHTS["content"], UNKNOWN,
                              note="同款视频数未知")
    if video_count >= 500:
        base, note = 9, f"同款视频{video_count}个"
    elif video_count >= 100:
        base, note = 7, f"同款视频{video_count}个"
    elif video_count >= 20:
        base, note = 5, f"同款视频{video_count}个"
    else:
        base, note = 3, f"同款视频{video_count}个"
    scene = [w for w in SCENE_WORDS if w in (title or "")]
    if scene:
        base = min(base + 1, 10)
        note += f"；含场景词({','.join(scene)})"
    return DimensionScore("content", base, DIM_WEIGHTS["content"], AVAILABLE, note=note)


def score_visual(visual: dict | None) -> DimensionScore:
    """视觉只评价图像可见的设计/观感/风格；**不能**证实材质/尺码真实性。"""
    if not visual or visual.get("status") != "ok":
        reason = ((visual or {}).get("reason") or "").strip()
        return DimensionScore("visual", None, DIM_WEIGHTS["visual"], UNKNOWN,
                              note=f"视觉未评估（{reason}）" if reason else "视觉未评估")
    sc = visual.get("visual_score")
    if sc is None:
        return DimensionScore("visual", None, DIM_WEIGHTS["visual"], UNKNOWN, note="视觉分缺失")
    style = visual.get("style_tag") or ""
    return DimensionScore("visual", sc, DIM_WEIGHTS["visual"], AVAILABLE,
                          note=(f"设计{visual.get('design_score')}/质感{visual.get('texture_score')}"
                                f"/尺码{visual.get('size_score')}" + (f"，风格{style}" if style else "")),
                          )


def score_reputation(positive_rate, negative_signals=None) -> DimensionScore:
    if positive_rate is None:
        return DimensionScore("reputation", None, DIM_WEIGHTS["reputation"], UNKNOWN,
                              note="口碑数据未知")
    try:
        r = float(positive_rate)
    except (TypeError, ValueError):
        return DimensionScore("reputation", None, DIM_WEIGHTS["reputation"], UNKNOWN,
                              note="口碑数据非法")
    if r >= 0.9:
        base, note = 20, f"好评率{r:.0%}"
    elif r >= 0.8:
        base, note = 16, f"好评率{r:.0%}"
    elif r >= 0.7:
        base, note = 12, f"好评率{r:.0%}"
    elif r >= 0.6:
        base, note = 8, f"好评率{r:.0%}"
    else:
        base, note = 4, f"好评率{r:.0%}"
    negs = [negative_signals] if isinstance(negative_signals, str) else list(negative_signals or [])
    negs = [s for s in negs if isinstance(s, str)]
    if negs:
        base = max(0, base - 2 * len(negs))
        note += f"；负面信号:{'、'.join(negs)}"
    return DimensionScore("reputation", base, DIM_WEIGHTS["reputation"], AVAILABLE, note=note)


# ---------- 偏好扣分（只对已观察到的事实） ----------

STYLE_WHITELIST = {"美式复古", "极简", "暗黑", "老钱风", "嘻哈", "工装", "日系", "街头潮流", "其他"}


def preference_adjust(*, title: str, style_tag: str | None, dims: dict, cfg: dict):
    """返回 (dims, delta, notes)。未知风格不扣拒绝风格分（PRD §9.2）。"""
    prefs = (cfg.get("owner_preferences") or {})
    reject_style = prefs.get("reject_style") or []
    reject_styles = {s for s in reject_style if s in STYLE_WHITELIST}
    reject_words = [s for s in reject_style if s not in STYLE_WHITELIST]
    notes = []
    delta = 0
    v = dims.get("visual")
    if v is not None and v.score is not None and style_tag and style_tag in reject_styles:
        new = max(0, v.score - 6)
        delta += new - v.score
        v.score = new
        v.note = (v.note + f"；命中店主拒绝风格「{style_tag}」，视觉分降档").strip("；")
        notes.append(f"命中店主拒绝风格「{style_tag}」，视觉分降档")
    if reject_words:
        hit = [w for w in reject_words if w in (title or "")]
        if hit:
            delta -= 3
            notes.append(f"标题含店主拒绝描述「{'、'.join(hit)}」，降权")
    return dims, delta, notes


# ---------- 边界与决策 ----------

def clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


@dataclass
class AssessmentResult:
    dims: dict
    score_lower: float
    score_upper: float
    evidence_completeness: float
    decision: str
    decision_reason: str
    missing_gates: list = field(default_factory=list)
    hard_rejects: list = field(default_factory=list)
    preference_delta: float = 0.0
    preference_notes: list = field(default_factory=list)
    confidence: str = "LOW"


def is_known(d) -> bool:
    """维度是否属于「已有有效证据」。

    PRD §9.3：只有 availability=AVAILABLE 且 score 非空才算有有效证据。
    STALE（过期）/ CONFLICTED（冲突）与 UNKNOWN 一样不进入 earned，
    只把权重计入 unknown_max，避免用失效证据把下限抬高。
    """
    return d.score is not None and d.availability == AVAILABLE


def combine(dims: dict, *, preference_delta: float = 0.0) -> tuple[float, float, float]:
    earned = 0.0
    unknown_max = 0.0
    known_weight = 0.0
    for name, d in dims.items():
        if is_known(d):
            earned += d.score
            known_weight += d.max_score
        else:
            unknown_max += d.max_score
    lower = clamp(earned + preference_delta)
    upper = clamp(earned + unknown_max + preference_delta)
    return lower, upper, round(known_weight / 100.0, 4)


def decide(*, lower: float, upper: float, missing_gates: list, hard_rejects: list,
           cfg: dict, dims: dict | None = None) -> tuple[str, str]:
    threshold = float(cfg.get("score_threshold", 65))
    strong = float(cfg.get("score_strong", 80))
    if hard_rejects:
        return DECISION_PASS, "硬性不符合：" + "；".join(hard_rejects)
    if upper < threshold:
        return DECISION_PASS, (f"当前评分规则下即使补齐未知维也达不到阈值"
                              f"（上限 {upper:.0f} < {threshold:.0f}）")
    if missing_gates:
        return DECISION_VERIFY, "关键门槛未完成：" + "；".join(missing_gates)
    if lower >= strong:
        return DECISION_STRONG_BUY, f"门槛完成且下限 {lower:.0f} ≥ {strong:.0f}"
    if lower >= threshold:
        return DECISION_BUY, f"门槛完成且下限 {lower:.0f} ≥ {threshold:.0f}"
    # 方案A（2026-10-18 店主拍板）：门禁全过、但市场维（趋势/竞争/内容）批次性
    # 无数据导致下限注定低于阈值时，用**个体证据硬条件**判 BUY：
    #   利润维有有效分（贡献率≥10%；<10% 已在此前走硬拒）+ 视觉分 ≥ buy_min_visual。
    # 市场热度缺口在报告层以置信区间披露（lower±unknown/2），不冒充有数据。
    min_visual = cfg.get("buy_min_visual")
    if min_visual is not None and dims:
        market_unknown = all(
            name in dims and not is_known(dims[name])
            for name in ("trend", "competition", "content"))
        vis, prof = dims.get("visual"), dims.get("profit")
        if (market_unknown and vis is not None and is_known(vis)
                and vis.score is not None and vis.score >= float(min_visual)
                and prof is not None and is_known(prof)
                and prof.score is not None and prof.score >= 5):
            return DECISION_BUY, (
                f"门禁全过+贡献率≥10%+视觉{vis.score:.0f}≥{float(min_visual):.0f}"
                f"（市场维缺数据按方案A口径；下限 {lower:.0f}/上限 {upper:.0f}）")
    return DECISION_VERIFY, f"下限 {lower:.0f} < {threshold:.0f} ≤ 上限 {upper:.0f}"


def confidence_of(completeness: float, *, stale_or_conflicted: bool = False) -> str:
    if completeness >= 0.80:
        grade = "HIGH"
    elif completeness >= 0.60:
        grade = "MEDIUM"
    else:
        grade = "LOW"
    if stale_or_conflicted and grade == "HIGH":
        grade = "MEDIUM"
    return grade


def assess(*, title: str, visual: dict | None, positive_rate, negative_signals,
           competition_count, video_count, trend_direction=None, trend_keyword="",
           base_contribution_rate=None, profit_note="", style_tag=None,
           gates_missing: list | None = None, hard_rejects: list | None = None,
           cfg: dict | None = None) -> AssessmentResult:
    """六维评估 + 决策。未知维不参与 earned，只抬升上限。"""
    cfg = cfg or {}
    dims = {
        "trend": score_trend(trend_direction, trend_keyword),
        "competition": score_competition(competition_count),
        "profit": score_profit(base_contribution_rate, profit_note),
        "content": score_content(video_count, title),
        "visual": score_visual(visual),
        "reputation": score_reputation(positive_rate, negative_signals),
    }
    dims, delta, pref_notes = preference_adjust(title=title, style_tag=style_tag, dims=dims,
                                                cfg=cfg)
    lower, upper, completeness = combine(dims, preference_delta=delta)
    decision, reason = decide(lower=lower, upper=upper,
                              missing_gates=list(gates_missing or []),
                              hard_rejects=list(hard_rejects or []), cfg=cfg,
                              dims=dims)
    stale_or_conflicted = any(d.availability in (STALE, CONFLICTED) for d in dims.values())
    return AssessmentResult(dims=dims, score_lower=lower, score_upper=upper,
                            evidence_completeness=completeness, decision=decision,
                            decision_reason=reason,
                            missing_gates=list(gates_missing or []),
                            hard_rejects=list(hard_rejects or []),
                            preference_delta=delta, preference_notes=pref_notes,
                            confidence=confidence_of(completeness,
                                                     stale_or_conflicted=stale_or_conflicted))


def queue_sort_key(item: dict) -> tuple:
    """待验证清单排序：小类缺口优先 → 缺失任务可解决程度 → score_upper → product_key。"""
    solvable_rank = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}.get(item.get("solvability", "LOW"), 2)
    return (0 if item.get("subcategory_gap") else 1, solvable_rank,
            -float(item.get("score_upper") or 0), str(item.get("product_key") or ""))


def hard_rejects_for(*, category_blocked: bool, link_state: str | None,
                     audience_mismatch: bool, contribution_verdict: str | None,
                     category: str = "") -> list:
    out = []
    if category_blocked:
        out.append(f"品类黑名单：{category}")
    if link_state == "INVALID":
        out.append("已验证链接失效")
    if audience_mismatch:
        out.append("明确客群不符")
    if contribution_verdict == VERDICT_HARD_REJECT:
        out.append("已验证基础贡献率 < 10%")
    return out
