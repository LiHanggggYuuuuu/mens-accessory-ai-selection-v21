# -*- coding: utf-8 -*-
"""覆盖指标（PRD §4）。

所有指标仅针对**批次配置快照**，名称及分母可导出；52 只是基线，不得硬编码。
空类目不得贡献覆盖（P01）；AUTH_REQUIRED/BUDGET_EXHAUSTED 不算成功搜索。

T17：单件商品只为一个**主小类**贡献深度，次级标签不重复计数。
"""
from __future__ import annotations

from . import identity
from .categories import Registry, STATUS_UNCLASSIFIED
from .errors import AUTH_REQUIRED, ACCESS_BLOCKED, BUDGET_EXHAUSTED, TIME_EXHAUSTED, OK, EMPTY

SUCCESS_SEARCH_CODES = {OK, EMPTY}
NOT_SUCCESS_CODES = {AUTH_REQUIRED, ACCESS_BLOCKED, BUDGET_EXHAUSTED, TIME_EXHAUSTED}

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
