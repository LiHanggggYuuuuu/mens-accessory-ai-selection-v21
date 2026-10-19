# -*- coding: utf-8 -*-
"""V2.1 选款规则（PRD V2.1 §5.1–§5.3，T02）。

**选款合格 ≠ 货源已确认 ≠ 可以采购 ≠ 我已审批**。本模块只回答第一个问题：

- 不发任何网络请求，只消费已有证据；
- 1688 货源缺失**不阻塞** SELECTED（AC14）；
- 可售证据必须新鲜（默认 7 天），超期是 STALE 而不是「有效」（AC17）；
- 视觉门槛 12/20；8 分只进 research_candidates，不计正式覆盖（AC18）；
- 人工审核可替代模型判断，但必须记录操作人/理由/图像版本，不能无图通过。

状态与规则 ID 固定，报告与测试引用同一套常量，避免「说了但没算」。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import config_v2
from .categories import STATUS_UNCLASSIFIED, Registry
from .identity import DEDUP_CLUSTER_MERGED, DEDUP_SUSPECTED, DEDUP_UNIQUE, DEDUP_UNRESOLVED

RULE_VERSION = "selection-v21"

SELECTED = "SELECTED"
NEEDS_REVIEW = "NEEDS_REVIEW"
REJECTED = "REJECTED"

AVAIL_AVAILABLE = "AVAILABLE"
AVAIL_UNAVAILABLE = "UNAVAILABLE"
AVAIL_UNKNOWN = "UNKNOWN"
AVAIL_ACCESS_BLOCKED = "ACCESS_BLOCKED"
AVAIL_STALE = "STALE"

PASS = "PASS"
FAIL = "FAIL"
UNKNOWN_ = "UNKNOWN"

# 规则 ID（选款层）
R_IDENTITY = "S01_IDENTITY"
R_TITLE = "S02_TITLE"
R_CATEGORY = "S03_CATEGORY"
R_IMAGE = "S04_IMAGE"
R_VISUAL = "S05_VISUAL"
R_AUDIENCE = "S06_AUDIENCE"
R_AVAILABILITY = "S07_AVAILABILITY"
R_DEDUP = "S08_DEDUP"
# 硬拒（REJECTED，不可用「待复核」绕过）
H_BLOCKED = "H01_BLOCKED_CATEGORY"
H_FEMALE_ONLY = "H02_FEMALE_ONLY_TITLE"
H_APPAREL = "H03_NOT_ACCESSORY"
H_OFFLINE = "H04_CONFIRMED_UNAVAILABLE"

# 采购层（不属于选款，仅用于解释「为什么还不能下单」）
P_OFFER = "P01_PRODUCT_GRADE_OFFER"
P_SPEC = "P02_SPEC_OR_MOQ"
P_LINK = "P03_SOURCING_LINK_VERIFIED"
P_MARGIN = "P04_MARGIN_PASS"
P_SAMPLE = "P05_SAMPLE_VERIFIED"

# 索样节点状态（选款合格 ≠ 摸过实物；视觉分只评图，必须留这道闸门）
SAMPLE_NOT_REQUESTED = "NOT_REQUESTED"
SAMPLE_REQUESTED = "REQUESTED"
SAMPLE_RECEIVED = "RECEIVED"
SAMPLE_VERIFIED = "VERIFIED"      # 实物与图一致、可批量下单
SAMPLE_REJECTED = "REJECTED"      # 实物质感不符，淘汰
SAMPLE_STATES = (SAMPLE_NOT_REQUESTED, SAMPLE_REQUESTED, SAMPLE_RECEIVED,
                 SAMPLE_VERIFIED, SAMPLE_REJECTED)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = str(ts).strip().replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            if fmt is None:
                d = datetime.fromisoformat(s)
            else:
                d = datetime.strptime(s, fmt)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _now(now: str | None) -> datetime:
    d = _parse(now) if now else None
    return d or datetime.now(timezone.utc)


def _fresh(ts: str | None, now: datetime, days: int) -> tuple[bool, str]:
    d = _parse(ts)
    if d is None:
        return False, "无观测时点"
    if (now - d) > timedelta(days=days):
        return False, f"观测于 {d.date().isoformat()}，已超过 {days} 天有效期"
    return True, ""


def _ev_fields(evidence: list) -> dict:
    out: dict = {}
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        f = e.get("field") or ""
        out.setdefault(f, []).append(e)
    return out


def availability_of(evidence: list, cfg: dict, *, now: str | None = None,
                    link_state: str | None = None) -> dict:
    """从证据推导可售状态（PRD §5.1 availability_status / AC16 / AC17）。

    优先级：显式 availability 证据 → link_state 证据 → 调用方给的 link_state。
    HTTP 200、搜索摘要、孤立的 in_stock 字段都**不**算可售证据（PRD §5.2.5）。
    """
    days = int(cfg.get("selection_observation_valid_days", 7))
    nd = _now(now)
    fields = _ev_fields(evidence)

    def pick(candidates):
        """取最新一条；新鲜度按证据自身 captured_at 判。"""
        best = None
        for e in candidates:
            val = e.get("value")
            if isinstance(val, dict):
                state = val.get("availability") or val.get("state")
            else:
                state = val
            state = str(state or "").upper()
            if state == "VALID":          # link_trust 的证据值口径
                state = AVAIL_AVAILABLE
            elif state == "INVALID":
                state = AVAIL_UNAVAILABLE
            elif state == "REQUIRES_REVIEW":
                continue                  # 待复核不是可售证据，也不是下架
            if state not in (AVAIL_AVAILABLE, AVAIL_UNAVAILABLE, AVAIL_ACCESS_BLOCKED):
                continue
            d = _parse(e.get("captured_at"))
            if best is None or (d and (best[0] is None or d > best[0])):
                best = (d, state, e)
        return best

    for field in ("availability", "link_state"):
        best = pick(fields.get(field, []))
        if not best:
            continue
        d, state, ev = best
        ok, why = _fresh(ev.get("captured_at"), nd, days)
        if state in (AVAIL_UNAVAILABLE, AVAIL_ACCESS_BLOCKED):
            # 明确下架/受限是历史事实，不因超期变成「未知」——只是不能再当「在售」
            return {"status": state, "reason": (ev.get("reference") or "")[:120],
                    "observed_at": ev.get("captured_at"), "evidence_id": ev.get("evidence_id"),
                    "stale": not ok}
        if not ok:
            return {"status": AVAIL_STALE, "reason": why,
                    "observed_at": ev.get("captured_at"), "evidence_id": ev.get("evidence_id"),
                    "stale": True}
        return {"status": AVAIL_AVAILABLE, "reason": "7 天内有效可售证据",
                "observed_at": ev.get("captured_at"), "evidence_id": ev.get("evidence_id"),
                "stale": False}

    if link_state:
        state = str(link_state).upper()
        if state == "VALID":
            return {"status": AVAIL_AVAILABLE, "reason": "调用方提供的有效链接证据",
                    "observed_at": None, "evidence_id": None, "stale": False}
        if state == "INVALID":
            return {"status": AVAIL_UNAVAILABLE, "reason": "链接实测失效",
                    "observed_at": None, "evidence_id": None, "stale": False}
    return {"status": AVAIL_UNKNOWN, "reason": "无可售证据（搜索摘要/HTTP 200 不足以证明在售）",
            "observed_at": None, "evidence_id": None, "stale": False}


def human_visual_review(evidence: list, cfg: dict, *, now: str | None = None) -> dict | None:
    """人工视觉复核证据（USER_PROVIDED）：必须含操作人/理由/图像版本，且在有效期内。"""
    days = int(cfg.get("selection_observation_valid_days", 7))
    nd = _now(now)
    for e in _ev_fields(evidence).get("visual_review", []):
        v = e.get("value")
        if not isinstance(v, dict):
            continue
        try:
            score = float(v.get("score"))
        except (TypeError, ValueError):
            continue
        if not (v.get("operator") and v.get("reason") and v.get("image_version")):
            continue
        ok, _why = _fresh(e.get("captured_at"), nd, days)
        if not ok:
            continue
        return {"score": score, "operator": v.get("operator"),
                "reason": v.get("reason"), "image_version": v.get("image_version"),
                "captured_at": e.get("captured_at")}
    return None


def evaluate_selection(product: dict, evidence: list, cfg: dict | None = None, *,
                       now: str | None = None, reg: Registry | None = None) -> dict:
    """判定单件商品的选款状态。返回状态、逐条规则结果与原因。

    `product` 需含：product_key、title、subcategory_id/classification_status、
    image_url、visual（{status, visual_score, audience_fit} 或 None）、
    style_cluster_id/dedup_status（可选）。
    """
    cfg = cfg or config_v2.v2_config()
    min_vis = config_v2.selection_min_visual(cfg)
    research_vis = float(cfg.get("research_min_visual", 8) or 8)
    days = int(cfg.get("selection_observation_valid_days", 7))
    nd = _now(now)
    rules: dict = {}

    def rule(rid: str, status: str, reason: str = "") -> None:
        rules[rid] = {"status": status, "reason": reason}

    reasons: list = []

    # --- 硬拒（先判，避免「待复核」掩盖明确不符合） ---
    hard: list = []
    blocked = set(cfg.get("blocked_categories") or []) | set(
        getattr(reg, "blocked", []) or [])
    sid = product.get("subcategory_id") or ""
    if sid and sid in blocked:
        hard.append(H_BLOCKED)
        rule(H_BLOCKED, FAIL, f"品类黑名单：{sid}")
    if product.get("audience_female_only"):
        hard.append(H_FEMALE_ONLY)
        rule(H_FEMALE_ONLY, FAIL, "标题仅有女性词（定位 20-30 岁男性）")
    if product.get("is_apparel"):
        hard.append(H_APPAREL)
        rule(H_APPAREL, FAIL, "标题判定为服装，非配饰")

    # --- 身份/标题/分类/图片/视觉/客群/可售/去重 ---
    if not product.get("product_key") or (product.get("platform") == "unknown"):
        rule(R_IDENTITY, FAIL, "缺稳定商品身份或平台未知")
        reasons.append("缺稳定商品身份或平台未知")
    else:
        rule(R_IDENTITY, PASS)

    title = (product.get("title") or "").strip()
    rule(R_TITLE, PASS if title else FAIL, "" if title else "缺标题")

    status = (product.get("classification_status") or "").upper()
    if not sid or status == STATUS_UNCLASSIFIED:
        rule(R_CATEGORY, UNKNOWN_, "未归类，不覆盖任何类")
        reasons.append("品类未识别")
    elif status not in ("CONFIRMED", "ALIAS", "QUERY_TARGET"):
        rule(R_CATEGORY, UNKNOWN_, f"分类状态 {status} 需复核")
        reasons.append(f"分类状态 {status} 需复核")
    else:
        rule(R_CATEGORY, PASS, f"主小类 {sid}（{status}）")

    image = product.get("image_url")
    rule(R_IMAGE, PASS if image else FAIL, "" if image else "无可用主图")

    visual = product.get("visual") or {}
    model_score = (visual.get("visual_score")
                   if visual.get("status") == "ok" else None)
    human = human_visual_review(evidence, cfg, now=now)
    visual_score = float(human["score"]) if human else (
        float(model_score) if model_score is not None else None)
    visual_source = "HUMAN" if human else ("MODEL" if model_score is not None else None)
    if not image:
        rule(R_VISUAL, UNKNOWN_, "无图不能通过视觉门槛")
    elif visual_score is None:
        rule(R_VISUAL, UNKNOWN_, "视觉未评估")
        reasons.append("视觉未评估")
    elif visual_score < research_vis:
        rule(R_VISUAL, FAIL, f"视觉分{visual_score:.0f} < 研究候选线{research_vis:.0f}")
        reasons.append(f"视觉分{visual_score:.0f} 低于研究候选线")
    elif visual_score < min_vis:
        rule(R_VISUAL, UNKNOWN_, f"视觉分{visual_score:.0f} < 正式选款门槛{min_vis:.0f}"
                                  "（可作为研究候选，不计正式覆盖）")
        reasons.append(f"视觉分{visual_score:.0f} 未达正式门槛{min_vis:.0f}")
    else:
        rule(R_VISUAL, PASS, f"视觉{visual_score:.0f}≥{min_vis:.0f}（{visual_source}）")

    if product.get("audience_needs_review"):
        rule(R_AUDIENCE, UNKNOWN_, "标题含学生感/情侣款信号，需店主复核")
        reasons.append("客群信号需复核（学生感/情侣款）")
    elif product.get("audience_unknown"):
        rule(R_AUDIENCE, UNKNOWN_, "客群不可判定")
        reasons.append("客群不可判定")
    else:
        rule(R_AUDIENCE, PASS)

    avail = availability_of(evidence, cfg, now=now, link_state=product.get("link_state"))
    if avail["status"] == AVAIL_AVAILABLE:
        rule(R_AVAILABILITY, PASS, avail["reason"])
    elif avail["status"] == AVAIL_UNAVAILABLE:
        rule(R_AVAILABILITY, FAIL, avail["reason"] or "确认下架")
        hard.append(H_OFFLINE)
    elif avail["status"] == AVAIL_STALE:
        rule(R_AVAILABILITY, UNKNOWN_, f"可售证据超期：{avail['reason']}")
        reasons.append("可售证据超期（STALE），需重新核验后再计入正式选款")
    elif avail["status"] == AVAIL_ACCESS_BLOCKED:
        rule(R_AVAILABILITY, UNKNOWN_, "访问受限，不能当作在售或下架")
        reasons.append("访问受限")
    else:
        rule(R_AVAILABILITY, UNKNOWN_, avail["reason"])
        reasons.append("无可售证据")

    dedup = (product.get("dedup_status") or DEDUP_UNIQUE).upper()
    if dedup == DEDUP_SUSPECTED:
        rule(R_DEDUP, UNKNOWN_, "疑似重复款未审定，最多计 1 件")
        reasons.append("疑似与已选款重复，待审定")
    elif dedup == DEDUP_UNRESOLVED:
        rule(R_DEDUP, UNKNOWN_, "去重未完成")
    elif dedup == DEDUP_CLUSTER_MERGED:
        rule(R_DEDUP, PASS, "与其他链接/颜色同簇，按 1 款计数")
    else:
        rule(R_DEDUP, PASS)

    # --- 汇总 ---
    if hard:
        status_out = REJECTED
        summary = "硬性不符合：" + "；".join(rules[h]["reason"] for h in hard if h in rules)
    elif any(r["status"] == FAIL for r in rules.values()):
        status_out = REJECTED
        summary = "；".join(r["reason"] for r in rules.values() if r["status"] == FAIL)
    elif any(r["status"] == UNKNOWN_ for r in rules.values()):
        status_out = NEEDS_REVIEW
        summary = "；".join(dict.fromkeys(reasons)) or "选款门槛未完成"
    else:
        status_out = SELECTED
        summary = "选款门槛全部通过（采购另行核验）"

    provisional = (status_out == NEEDS_REVIEW
                   and visual_score is not None and visual_score >= min_vis
                   and all(rules[k]["status"] == PASS for k in
                           (R_IDENTITY, R_TITLE, R_CATEGORY, R_IMAGE, R_VISUAL, R_AUDIENCE, R_DEDUP))
                   and rules[R_AVAILABILITY]["status"] != PASS
                   and rules[R_AVAILABILITY]["status"] != FAIL)
    return {
        "rule_version": RULE_VERSION,
        "selection_status": status_out,
        "selection_reason": summary,
        "selection_reasons": list(dict.fromkeys(reasons)),
        "rule_results": rules,
        "availability_status": avail["status"],
        "availability_reason": avail["reason"],
        "availability_observed_at": avail["observed_at"],
        "visual_score": visual_score,
        "visual_source": visual_source,
        "selection_min_visual": min_vis,
        "research_min_visual": research_vis,
        "is_research_candidate": bool(visual_score is not None and visual_score >= research_vis
                                      and visual_score < min_vis),
        # 除「可售证据」外全部达标：正式选款待复核，**不计入** selected
        "qualified_pending_availability": bool(provisional),
        "hard_rejects": hard,
        "observed_at": product.get("observed_at"),
        "observation_fresh": _fresh(product.get("observed_at"), nd, days)[0],
        "dedup_status": dedup,
    }


def normalize_sample_status(value) -> str:
    """索样状态归一：未知/非法值一律落到 NOT_REQUESTED，**绝不当成已验样**。

    为什么必须严格：视觉分只评商品图（义乌购多为精修图，¥1.5 的合金件能拿 14 分），
    实物与图不一致是这类货源的主要风险。把空值读成「已验样」等于放行未摸过的货。
    """
    v = str(value or "").strip().upper()
    return v if v in SAMPLE_STATES else SAMPLE_NOT_REQUESTED


def purchase_ready(selection: dict, sourcing: dict, *, margin_passed: bool | None,
                   require_sample: bool = False) -> dict:
    """采购就绪：SELECTED + 商品级货源 + 报价规格 + 有效链接 + 利润通过（§5.3）。

    `require_sample=True` 时再加一道 `P05_SAMPLE_VERIFIED`：合格只能说明「图看着行」，
    真实下单前必须验过样品。默认关闭以保持旧口径（存量调用方不因新增闸门而中断），
    **正式采购链路必须显式开启**。
    """
    checks = {
        P_OFFER: bool(sourcing.get("product_grade_offer")),
        P_SPEC: bool(sourcing.get("spec_known")),
        P_LINK: str(sourcing.get("sourcing_link_state") or "").upper() == "VALID",
        P_MARGIN: margin_passed is True,
    }
    sample_state = normalize_sample_status(sourcing.get("sample_status"))
    if require_sample:
        checks[P_SAMPLE] = sample_state == SAMPLE_VERIFIED
    selected = selection.get("selection_status") == SELECTED
    ok = selected and all(checks.values())
    missing = [k for k, v in checks.items() if not v]
    if not selected:
        missing.insert(0, "SELECTION_NOT_SELECTED")
    return {"purchase_ready": bool(ok), "checks": checks, "missing": missing,
            "sample_status": sample_state,
            "reason": "可采购" if ok else "未就绪：" + "、".join(missing)}


def summarize(statuses: list) -> dict:
    """一批状态汇总（报告顶部状态行用）。"""
    out = {SELECTED: 0, NEEDS_REVIEW: 0, REJECTED: 0}
    for s in statuses:
        if s in out:
            out[s] += 1
    return out


def selection_rule_table() -> list:
    """规则分类表：每条规则属于选款/采购/两者，供报告与 Skill 引用。"""
    return [
        {"rule": R_IDENTITY, "layer": "selection", "desc": "稳定商品身份 + 已知平台"},
        {"rule": R_TITLE, "layer": "selection", "desc": "有原始标题"},
        {"rule": R_CATEGORY, "layer": "selection", "desc": "归类到已确认主小类"},
        {"rule": R_IMAGE, "layer": "selection", "desc": "有可用主图"},
        {"rule": R_VISUAL, "layer": "selection", "desc": "视觉 ≥ selection_min_visual（默认12）"},
        {"rule": R_AUDIENCE, "layer": "selection", "desc": "客群可判定且非明确女款"},
        {"rule": R_AVAILABILITY, "layer": "selection", "desc": "7 天内有商品级可售证据"},
        {"rule": R_DEDUP, "layer": "selection", "desc": "款式去重，同簇只计 1 款"},
        {"rule": P_OFFER, "layer": "purchase", "desc": "有商品级货源（SKU/规格/店主确认）"},
        {"rule": P_SPEC, "layer": "purchase", "desc": "有规格或起订量"},
        {"rule": P_LINK, "layer": "purchase", "desc": "货源链接已核验在售"},
        {"rule": P_MARGIN, "layer": "purchase", "desc": "基础贡献率 ≥10%"},
        {"rule": P_SAMPLE, "layer": "purchase",
         "desc": "样品已验（实物与图一致）；仅 require_sample=True 时生效"},
    ]
