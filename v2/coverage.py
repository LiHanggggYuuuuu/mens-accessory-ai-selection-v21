# -*- coding: utf-8 -*-
"""覆盖指标（PRD §4）。

所有指标仅针对**批次配置快照**，名称及分母可导出；52 只是基线，不得硬编码。
空类目不得贡献覆盖（P01）；AUTH_REQUIRED/BUDGET_EXHAUSTED 不算成功搜索。

T17：单件商品只为一个**主小类**贡献深度，次级标签不重复计数。

2026-10-19（恢复方案 §8 任务 3/4）新增**三套覆盖口径**，禁止用一个数字代表全部：

  raw            搜到：采集通道返回并去重的商品（load_groups）
  selected       符合选款要求：客群/品类/视觉/规格/分类等选款门槛通过
  purchase_ready 采购已确认：另有商品级货源 + 货源链接经人工核验在售

`check_formal_gate()` 只看 selected；raw 覆盖 100% 不代表选款覆盖 100%。

同时新增两个**互相独立**的状态（不再让 SELECTED 直接等于旧 BUY）：

  selection_status  SELECTED / NEEDS_REVIEW / REJECTED
  sourcing_status   UNKNOWN / POSSIBLE_MATCH / CONFIRMED / UNAVAILABLE
"""
from __future__ import annotations

from . import identity
from .categories import Registry, STATUS_UNCLASSIFIED
from .errors import AUTH_REQUIRED, ACCESS_BLOCKED, BUDGET_EXHAUSTED, TIME_EXHAUSTED, OK, EMPTY

SUCCESS_SEARCH_CODES = {OK, EMPTY}
NOT_SUCCESS_CODES = {AUTH_REQUIRED, ACCESS_BLOCKED, BUDGET_EXHAUSTED, TIME_EXHAUSTED}

# ---- 选款状态（与采购状态分离）----
SELECTED = "SELECTED"
NEEDS_REVIEW = "NEEDS_REVIEW"
REJECTED = "REJECTED"
SELECTION_STATUSES = (SELECTED, NEEDS_REVIEW, REJECTED)

# ---- 货源状态 ----
SOURCING_CONFIRMED = "CONFIRMED"
SOURCING_POSSIBLE = "POSSIBLE_MATCH"
SOURCING_UNKNOWN = "UNKNOWN"
SOURCING_UNAVAILABLE = "UNAVAILABLE"
SOURCING_STATUSES = (SOURCING_CONFIRMED, SOURCING_POSSIBLE,
                     SOURCING_UNKNOWN, SOURCING_UNAVAILABLE)


# 一条有效候选的判定（PRD §4）
REASON_NO_IDENTITY = "NO_STABLE_IDENTITY"
REASON_NO_TITLE = "NO_TITLE"
REASON_UNCLASSIFIED = "UNCLASSIFIED"
REASON_BLOCKED = "BLOCKED_CATEGORY"
REASON_LINK_INVALID = "LINK_INVALID"
REASON_PLATFORM_UNKNOWN = "PLATFORM_UNKNOWN"


def is_valid_candidate(group, reg: Registry, link_map: dict | None = None) -> tuple[bool, str]:
    """判断商品组是否为「有效候选」。返回 (是否有效, 原因)。"""
    if not group.product_key:
        return False, REASON_NO_IDENTITY
    if not (group.title or "").strip():
        return False, REASON_NO_TITLE
    if group.classification_status == STATUS_UNCLASSIFIED or not group.primary_subcategory_id:
        return False, REASON_UNCLASSIFIED
    if group.primary_subcategory_id in reg.blocked:
        return False, REASON_BLOCKED
    if group.platform == identity.PLATFORM_UNKNOWN:
        return False, REASON_PLATFORM_UNKNOWN
    if link_map:
        state = link_map.get(group.product_key)
        if state == "INVALID":
            return False, REASON_LINK_INVALID
    return True, ""


def subcategory_depth(groups: list, reg: Registry) -> dict:
    """每个小类的**有效独立候选数**——只按主小类计数（T17：次级标签不重复计）。"""
    depth = {sid: 0 for sid in reg.enabled_subcategory_ids()}
    for g in groups:
        sid = g.primary_subcategory_id
        if sid in depth:
            depth[sid] += 1
    return depth


def platform_distribution(groups: list) -> dict:
    """按商品**真实平台**统计（不按调用入口数量，PRD §4）。"""
    dist = {}
    for g in groups:
        dist[g.platform] = dist.get(g.platform, 0) + 1
    return dist


def source_contribution(groups: list) -> dict:
    """来源新增贡献：来源引入的唯一商品数及与其他源重叠数。

    「首次发现」按 observations 顺序归因（执行顺序影响结果，须在报告说明）。
    """
    contrib = {}
    for g in groups:
        sources = [o.source_id for o in g.observations]
        seen = set()
        for i, sid in enumerate(sources):
            if sid in seen:
                continue
            seen.add(sid)
            c = contrib.setdefault(sid, {"first_seen": 0, "shared": 0, "total_observations": 0})
            c["total_observations"] += 1
            if i == 0:
                c["first_seen"] += 1
            else:
                c["shared"] += 1
    return contrib


def compute_coverage(groups: list, reg: Registry, tasks: list,
                     *, target: int = 3, link_map: dict | None = None,
                     image_map: dict | None = None, price_map: dict | None = None,
                     prev_batch_groups: list | None = None) -> dict:
    """计算 PRD §4 全部指标。tasks 为任务记录列表（含 status/error_code/round）。"""
    enabled_subs = reg.enabled_subcategory_ids()
    enabled_majors = reg.enabled_major_ids()

    valid_groups = []
    invalid_reasons = {}
    for g in groups:
        ok, why = is_valid_candidate(g, reg, link_map)
        if ok:
            valid_groups.append(g)
        else:
            invalid_reasons[why] = invalid_reasons.get(why, 0) + 1

    depth = subcategory_depth(valid_groups, reg)
    covered_majors = set()
    for g in valid_groups:
        mid = reg.major_of(g.primary_subcategory_id)
        if mid:
            covered_majors.add(mid)

    # 计划覆盖率：有任务或明确计划级阻塞记录的小类 / 启用小类
    planned = set()
    blocked_plan = set()
    for t in tasks:
        sid = t.get("subcategory_id")
        if not sid:
            continue
        if t.get("status") == "BLOCKED" and t.get("error_code") in (AUTH_REQUIRED, ACCESS_BLOCKED):
            blocked_plan.add(sid)
            planned.add(sid)
        else:
            planned.add(sid)
    plan_coverage = len(planned) / len(enabled_subs) if enabled_subs else 0.0

    # 任务核算率：终态任务 / 已计划任务
    terminal = {"SUCCEEDED", "EMPTY", "BLOCKED", "FAILED", "SKIPPED"}
    finished = [t for t in tasks if t.get("status") in terminal]
    task_accounting = len(finished) / len(tasks) if tasks else 1.0

    # 有效搜索覆盖率：至少一项正常完成搜索的小类 / 启用小类
    searched_subs = {t.get("subcategory_id") for t in tasks
                     if t.get("status") in ("SUCCEEDED", "EMPTY")}
    effective_search = len(searched_subs & set(enabled_subs)) / len(enabled_subs) if enabled_subs else 0.0

    meet = {sid: (depth.get(sid, 0) >= target) for sid in enabled_subs}
    sub_meet_rate = sum(1 for v in meet.values() if v) / len(enabled_subs) if enabled_subs else 0.0

    major_coverage = len(covered_majors) / len(enabled_majors) if enabled_majors else 0.0

    # 可评估率（有图 / 有价，可计入已发现但单列）
    with_image = 0
    with_price = 0
    for g in valid_groups:
        urls = []
        for o in g.observations:
            urls.extend(o.image_urls or [])
        if urls or (image_map and image_map.get(g.product_key)):
            with_image += 1
        if price_map and price_map.get(g.product_key):
            with_price += 1

    n = len(valid_groups)
    novelty = {"comparable": False, "new_products": None, "note": "无稳定历史基线，不可比较"}
    if prev_batch_groups:
        prev_keys = {g.product_key for g in prev_batch_groups}
        novelty = {"comparable": True,
                   "new_products": len([g for g in valid_groups
                                        if g.product_key not in prev_keys]),
                   "prev_count": len(prev_keys),
                   "note": ""}

    return {
        "enabled_subcategories": len(enabled_subs),
        "enabled_majors": len(enabled_majors),
        "plan_coverage": round(plan_coverage, 4),
        "plan_coverage_detail": {"planned": len(planned), "blocked_plan": len(blocked_plan),
                                 "total": len(enabled_subs)},
        "task_accounting": round(task_accounting, 4),
        "task_accounting_detail": {"terminal": len(finished), "planned_tasks": len(tasks)},
        "effective_search_coverage": round(effective_search, 4),
        "effective_search_detail": {"searched": len(searched_subs & set(enabled_subs)),
                                    "total": len(enabled_subs)},
        "subcategory_meet_rate": round(sub_meet_rate, 4),
        "target_per_subcategory": target,
        "depth": depth,
        "depth_shortfall": {sid: target - depth.get(sid, 0)
                            for sid in enabled_subs if depth.get(sid, 0) < target},
        "major_coverage": round(major_coverage, 4),
        "covered_majors": sorted(covered_majors),
        "uncovered_majors": [m for m in enabled_majors if m not in covered_majors],
        "platform_distribution": platform_distribution(valid_groups),
        "source_contribution": source_contribution(valid_groups),
        "valid_candidates": n,
        "invalid_reasons": invalid_reasons,
        "evaluable": {"with_image": with_image, "with_price": with_price,
                      "image_ratio": round(with_image / n, 4) if n else 0.0,
                      "price_ratio": round(with_price / n, 4) if n else 0.0},
        "novelty": novelty,
    }


def gap_reasons(coverage: dict, tasks: list) -> dict:
    """每个缺口小类的**多原因**解释（PRD §10.2，禁止统称「数据缺失」）。"""
    by_sub = {}
    for t in tasks:
        sid = t.get("subcategory_id")
        if not sid:
            continue
        entry = by_sub.setdefault(sid, {"queries": [], "pages": 0, "errors": set(),
                                        "stop_reasons": set(), "records": 0})
        entry["queries"].append(t.get("query"))
        pag = t.get("pagination") or {}
        entry["pages"] += int(pag.get("pages") or 1)
        if t.get("error_code"):
            entry["errors"].add(t["error_code"])
        if t.get("stop_reason"):
            entry["stop_reasons"].add(t["stop_reason"])
        entry["records"] += int(t.get("records") or 0)

    out = {}
    for sid, short in (coverage.get("depth_shortfall") or {}).items():
        info = by_sub.get(sid, {"queries": [], "pages": 0, "errors": set(), "stop_reasons": set(),
                                "records": 0})
        reasons = []
        if not info["queries"]:
            reasons.append("NO_ENABLED_SOURCE" if not coverage.get("source_contribution")
                           else "UNCLASSIFIED")
        if "AUTH_REQUIRED" in info["errors"]:
            reasons.append("AUTH_REQUIRED")
        if "ACCESS_BLOCKED" in info["errors"]:
            reasons.append("ACCESS_BLOCKED")
        if "NETWORK_ERROR" in info["errors"]:
            reasons.append("NETWORK_ERROR")
        if "BUDGET_EXHAUSTED" in info["stop_reasons"]:
            reasons.append("BUDGET_EXHAUSTED")
        if "TIME_EXHAUSTED" in info["stop_reasons"]:
            reasons.append("TIME_EXHAUSTED")
        if info["records"] == 0 and info["queries"]:
            reasons.append("NO_MATCH_IN_SAMPLE")
        if coverage["depth"].get(sid, 0) > 0 and short > 0:
            reasons.append("INSUFFICIENT_RELEVANT_ITEMS")
        if coverage["depth"].get(sid, 0) == 0 and info["records"] > 0:
            reasons.append("MISSING_EVIDENCE")
        out[sid] = {
            "shortfall": short,
            "queries": info["queries"],
            "pages": info["pages"],
            "seen_records": info["records"],
            "reasons": reasons or ["INSUFFICIENT_RELEVANT_ITEMS"],
        }
    return out


# ---------- 选款状态 / 货源状态（2026-10-19，恢复方案 §8 任务 4） ----------

def _scoring_gates():
    """延迟导入，避免 coverage ←→ scoring 的模块级循环。"""
    from . import scoring
    return scoring


def selection_status(*, decision: str, hard_rejects: list | None,
                     missing_gates: list | None, visual_score,
                     min_visual: float | None = None,
                     link_gate_target: str = "sourcing") -> tuple[str, str]:
    """选款状态：只看**选款门槛**，不看货源。

    REJECTED      硬性不符合（客群/黑名单/贡献率<10%/链接实测失效）
    NEEDS_REVIEW  选款门槛未完成（缺品类/缺图或缺视觉/缺规格/客群不可判定）
                  或视觉分低于选款门槛
    SELECTED      选款门槛全部通过（货源状态另行计算，可能仍未采购就绪）

    返回 (状态, 原因)。原因用于报告解释，不改变计数。
    """
    sc = _scoring_gates()
    missing = set(missing_gates or [])
    if hard_rejects:
        return REJECTED, "硬性不符合：" + "；".join(hard_rejects)
    # 货源链接门禁不属于选款门槛；旧口径（taobao）下链接即商品链接，属真实来源门槛
    sourcing_gate = "LINK_VALID" if (link_gate_target or "") == "sourcing" else ""
    sel_gates = {sc.GATE_CATEGORY, sc.GATE_PRIMARY_IMAGE_VISUAL, sc.GATE_SIZE_SPEC,
                 sc.GATE_AUDIENCE, sc.GATE_AUDIENCE_REVIEW}
    if not sourcing_gate:
        sel_gates.add("LINK_VALID")
    hit = sorted(missing & sel_gates)
    if hit:
        return NEEDS_REVIEW, "选款门槛未完成：" + "；".join(hit)
    if min_visual is not None and (visual_score is None or float(visual_score) < float(min_visual)):
        if visual_score is None:
            return NEEDS_REVIEW, "视觉未评估（不按合格计）"
        return NEEDS_REVIEW, f"视觉分{float(visual_score):.0f} < 选款门槛{float(min_visual):.0f}"
    return SELECTED, "选款门槛全部通过" + ("（采购另行核验）" if sourcing_gate else "")


def sourcing_status(*, offer: dict | None, match_level: str | None = None,
                    sourcing_link_state: str | None = None,
                    spec: str | None = None, moq=None,
                    manual_source_confirmed: bool = False) -> tuple[str, str]:
    """货源状态：把「搜到的报价」与「同款推断」分开，未核实不冒充可下单。

    UNAVAILABLE   货源链接已实测失效（不能再采购）
    CONFIRMED     商品级匹配 + 货源链接人工核验在售 + （有规格/起订量 **或** 店主确认过该货源）
    POSSIBLE_MATCH 有商品级匹配，但链接未核验 / 只有 AI 同款推断且规格未知
    UNKNOWN       没有商品级报价（仅品类参考价不算）
    """
    from .schemas import MATCH_LEVELS_PRODUCT_GRADE
    if (sourcing_link_state or "").upper() == "INVALID":
        return SOURCING_UNAVAILABLE, "货源链接已实测失效"
    level = match_level or ((offer or {}).get("match_level"))
    if not offer or level not in MATCH_LEVELS_PRODUCT_GRADE:
        return SOURCING_UNKNOWN, ("无商品级货源（品类参考价不可用于利润）" if not offer
                                  else f"匹配级别 {level or '-'} 不足以支撑商品级成本")
    has_spec = bool(str(spec or "").strip()) or moq not in (None, "", "None")
    if (sourcing_link_state or "").upper() == "VALID":
        if has_spec:
            return SOURCING_CONFIRMED, "货源已人工核验在售，且有规格/起订量"
        if manual_source_confirmed:
            return SOURCING_CONFIRMED, "货源已人工核验在售，店主确认过该货源（规格待补）"
        return SOURCING_POSSIBLE, "货源在售已核验，但同款性/规格未经确认"
    if has_spec:
        return SOURCING_POSSIBLE, "有商品级匹配与规格，但货源链接未核验在售"
    return SOURCING_POSSIBLE, "有商品级匹配，但链接未核验且规格未知"


def coverage_of_records(records: list, reg: Registry, target: int = 3, *,
                        statuses: tuple[str, ...] = (SELECTED,),
                        field: str = "selection_status") -> dict:
    """按状态过滤后重算覆盖（selected / purchase_ready 共用）。"""
    picked = [r for r in records if (r.get(field) in statuses)]
    enabled_subs = reg.enabled_subcategory_ids()
    enabled_majors = reg.enabled_major_ids()
    depth = {sid: 0 for sid in enabled_subs}
    covered_majors = set()
    per_major: dict = {}
    for r in picked:
        sid = r.get("subcategory_id")
        if sid not in depth:
            continue
        depth[sid] += 1
        mid = reg.major_of(sid)
        if mid:
            covered_majors.add(mid)
            per_major[mid] = per_major.get(mid, 0) + 1
    dist = {"0": 0, "1": 0, "2": 0, "3+": 0}
    for sid in enabled_subs:
        n = depth[sid]
        dist["0" if n == 0 else "1" if n == 1 else "2" if n == 2 else "3+"] += 1
    n_sub = max(1, len(enabled_subs))
    return {
        "count": len(picked),
        "field": field,
        "statuses": list(statuses),
        "target_per_subcategory": target,
        "depth": depth,
        "subcategories_covered": len([s for s in enabled_subs if depth[s] > 0]),
        "subcategories_meeting_target": len([s for s in enabled_subs if depth[s] >= target]),
        "subcategory_meet_rate": round(
            len([s for s in enabled_subs if depth[s] >= target]) / n_sub, 4),
        "major_coverage": round(len(covered_majors) / len(enabled_majors), 4)
        if enabled_majors else 0.0,
        "covered_majors": sorted(covered_majors),
        "uncovered_majors": [m for m in enabled_majors if m not in covered_majors],
        "per_major": per_major,
        "depth_distribution": dist,   # 每小类 0/1/2/3+ 件的小类数
        "shortfall": {s: target - depth[s] for s in enabled_subs if depth[s] < target},
    }


def three_tier_coverage(records: list, reg: Registry, target: int = 3) -> dict:
    """raw / selected / purchase-ready 三套覆盖，报告必须并列展示。"""
    selected = coverage_of_records(records, reg, target,
                                   statuses=(SELECTED,), field="selection_status")
    purchase = coverage_of_records(records, reg, target,
                                   statuses=(SOURCING_CONFIRMED,), field="sourcing_status")
    rejected = len([r for r in records if r.get("selection_status") == REJECTED])
    review = len([r for r in records if r.get("selection_status") == NEEDS_REVIEW])
    return {
        "raw": {"count": len(records)},
        "selection": selected,
        "purchase_ready": purchase,
        "selection_status_counts": {SELECTED: selected["count"], NEEDS_REVIEW: review,
                                    REJECTED: rejected},
        "sourcing_status_counts": {
            s: len([r for r in records if r.get("sourcing_status") == s])
            for s in SOURCING_STATUSES},
    }

