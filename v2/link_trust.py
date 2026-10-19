# -*- coding: utf-8 -*-
"""链接证据可信度门禁（事故 INC-20261018-LINKACTIVITY 的根治层）。

事故背景（2026-10-18）：淘宝对所有商品页返回同一 JS 壳页，内嵌**缓存**商品数据
+ 全局样板文案（含「商品已经下架啦」）——静态 HTML 既证明不了在售、也证明不了下架。
旧 `link_check` 通道据此产出 160 条假 VALID，12 件 BUY 全是死链。

本模块定义「什么证据可以放行链接状态」，三条铁律：

1. **静态嗅探（static_sniff）只作诊断**：对任何域名，静态 HTML 都不再自动产出
   VALID/INVALID 的**可信**状态——一律降级为 REQUIRES_REVIEW（待人工/接口核验）。
2. **旧证据不自动升级**：缺方法、缺时间、缺身份的历史记录（含 classify_cached
   的 ok=true）不得成为 VALID/INVALID 的依据。
3. **撤销优先**：一条证据被撤销后，该商品**不得回退**到更早的同类证据；
   撤销记录只增不改（版本化纠错，保留原始证据供追溯）。

放行 VALID 的已验收方法（默认）：仅人工核验 manual_verification。
mtop_detail 在完成在售/下架双对照定标前**不进**已验收集合（防误放行）；
定标后通过 config `link_accepted_methods` 显式追加。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

# 事故编号（撤销记录与报告失效标记共用）
INCIDENT_ID = "INC-20261018-LINKACTIVITY"

# 链接核验方法标识（写入证据 value.method）
METHOD_STATIC_SNIFF = "static_sniff"          # 静态 HTML 嗅探（只作诊断）
METHOD_MTOP_DETAIL = "mtop_detail"            # mtop 详情接口（未定标）
METHOD_MANUAL = "manual_verification"         # 人工核验（点开链接确认在售/下架）

# 默认可自动放行 VALID 的方法集合（可用 cfg["link_accepted_methods"] 覆盖）
DEFAULT_ACCEPTED_METHODS = (METHOD_MANUAL,)
# 可放行 INVALID（一票否决下架）的方法：人工核验，以及定标后的 mtop
DEFAULT_INVALID_METHODS = (METHOD_MANUAL,)

# 活性证据有效期（小时）。工程策略非平台保证：正式进货前必须再次核验。
LINK_EVIDENCE_TTL_HOURS = 24

METHOD_VERSION = "2"

REASON_REVOKED = "REVOKED"
REASON_EXPIRED = "EXPIRED"
REASON_METHOD_NOT_ACCEPTED = "METHOD_NOT_ACCEPTED"
REASON_NO_METHOD = "NO_METHOD_PROVENANCE"
REASON_NO_METHOD_PROVENANCE = REASON_NO_METHOD
REASON_OK = "OK"


def parse_checked_at(value) -> datetime | None:
    """解析证据时间（ISO 8601，容错无时区/尾随 Z）。"""
    if not value or not isinstance(value, str):
        return None
    txt = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _state_of_value(value) -> str | None:
    if isinstance(value, dict):
        s = value.get("state")
        return str(s) if s else None
    if isinstance(value, str) and value:
        return value
    return None


def _method_of_value(value) -> str | None:
    if isinstance(value, dict):
        return value.get("method") or None
    return None


def evidence_verdict(ev: dict, *, revoked_ids: set | frozenset = frozenset(),
                     now: datetime | None = None,
                     accepted_methods=DEFAULT_ACCEPTED_METHODS,
                     invalid_methods=DEFAULT_INVALID_METHODS,
                     ttl_hours: int = LINK_EVIDENCE_TTL_HOURS) -> tuple[str | None, str, str]:
    """对一条 link_state 证据给出可信裁决。

    返回 (trusted_state | None, reason_code, detail)：
      trusted_state 为 None 表示该证据**不能**支撑任何结论性状态，
      上游应把商品按 REQUIRES_REVIEW（待核验）处理。
    """
    eid = str(ev.get("evidence_id") or "")
    value = ev.get("value")
    state = _state_of_value(value)
    if not state:
        return None, REASON_NO_METHOD_PROVENANCE, "证据缺少状态字段"
    if eid and eid in revoked_ids:
        return None, REASON_REVOKED, f"证据已被撤销（{INCIDENT_ID}）"
    method = _method_of_value(value)
    checked = parse_checked_at(ev.get("captured_at"))
    now = now or datetime.now(timezone.utc)
    if method is None:
        # 事故前的旧证据：无方法溯源，不得支撑 VALID/INVALID
        if state in ("VALID", "INVALID"):
            return None, REASON_NO_METHOD_PROVENANCE, \
                "历史证据缺少 method 溯源，不得支撑 VALID/INVALID"
        return state, REASON_OK, "保守状态（REQUIRES_REVIEW/UNREACHABLE/UNVERIFIED）原样放行"
    # 有方法溯源：先看时效
    if checked is None:
        if state in ("VALID", "INVALID"):
            return None, REASON_NO_METHOD_PROVENANCE, "有方法但缺 checked_at 时间，不得支撑结论性状态"
        return state, REASON_OK, "保守状态原样放行（缺时间）"
    if state in ("VALID", "INVALID"):
        age = now - checked
        if age > timedelta(hours=max(1, int(ttl_hours))):
            return None, REASON_EXPIRED, \
                f"证据已超 {ttl_hours}h 有效期（checked_at={ev.get('captured_at')}）"
    if state == "VALID" and method not in accepted_methods:
        return None, REASON_METHOD_NOT_ACCEPTED, \
            f"方法 {method} 未验收，不得自动放行 VALID（已验收：{sorted(accepted_methods)}）"
    if state == "INVALID" and method not in invalid_methods:
        return None, REASON_METHOD_NOT_ACCEPTED, \
            f"方法 {method} 不得自动判 INVALID（已验收：{sorted(invalid_methods)}）"
    return state, REASON_OK, f"方法 {method} 已验收且在有效期内"


def effective_link_map(rows: list, *, revoked_rows: list | None = None,
                       now: datetime | None = None,
                       accepted_methods=DEFAULT_ACCEPTED_METHODS,
                       invalid_methods=DEFAULT_INVALID_METHODS,
                       ttl_hours: int = LINK_EVIDENCE_TTL_HOURS) -> tuple[dict, dict]:
    """从 link_state 证据行计算每个商品的**可信**状态 map。

    规则：
    - 撤销证据整体剔除，且该商品**不得回退**到更早同类证据（统一按待核验处理，
      除非存在**新**的可信证据——按 captured_at 严格大于 revoked_at 判定）。
    - 不可信裁决（撤销/过期/方法未验收/无溯源）→ 该条不产出结论性状态。
    - 同一商品多条证据：按 captured_at 新→旧取第一条**可信**结论。
    返回 (link_map, audit)；audit 供报告/日志披露降级原因统计。
    """
    now = now or datetime.now(timezone.utc)
    revoked_ids: set = set()
    revoked_at: dict[str, str] = {}
    for r in revoked_rows or []:
        eid = str(r.get("evidence_id") or "")
        if eid:
            revoked_ids.add(eid)
            pk = r.get("product_key")
            if pk:
                revoked_at[pk] = max(revoked_at.get(pk, ""), str(r.get("revoked_at") or ""))
    by_key: dict = {}
    for ev in rows:
        if (ev.get("field") or "") != "link_state":
            continue
        pk = ev.get("product_key")
        if not pk:
            continue
        by_key.setdefault(pk, []).append(ev)

    link_map: dict = {}
    audit = {"revoked": 0, "expired": 0, "method_not_accepted": 0,
             "no_method_provenance": 0, "trusted": 0, "products": 0}
    for pk, evs in by_key.items():
        audit["products"] += 1
        ordered = sorted(evs, key=lambda e: str(e.get("captured_at") or ""), reverse=True)
        chosen = None
        for ev in ordered:
            # 撤销后禁止回退：证据时间**严格早于**该商品撤销时点 → 视为已污染。
            # 用严格小于：撤销与「新的人工结论」可能同一秒写入，
            # `<=` 会把新的可信证据误判为回退（2026-10-18 实测踩过）。
            rv_at = revoked_at.get(pk)
            if rv_at and str(ev.get("captured_at") or "") < rv_at:
                if str(ev.get("evidence_id") or "") in revoked_ids:
                    audit["revoked"] += 1
                else:
                    audit["revoked"] += 1  # 早于撤销时点的同类证据同样不可回退
                continue
            state, reason, _detail = evidence_verdict(
                ev, revoked_ids=revoked_ids, now=now,
                accepted_methods=accepted_methods, invalid_methods=invalid_methods,
                ttl_hours=ttl_hours)
            if state is None:
                if reason == REASON_EXPIRED:
                    audit["expired"] += 1
                elif reason in (REASON_METHOD_NOT_ACCEPTED, REASON_NO_METHOD_PROVENANCE):
                    audit["method_not_accepted" if reason == REASON_METHOD_NOT_ACCEPTED
                          else "no_method_provenance"] += 1
                elif reason == REASON_REVOKED:
                    audit["revoked"] += 1
                continue
            chosen = (ev, state)
            break
        if chosen:
            audit["trusted"] += 1
            link_map[pk] = chosen[1]
        else:
            # 无任何可信结论：显式落待核验态，绝不缺省为 VALID
            link_map[pk] = "REQUIRES_REVIEW"
    return link_map, audit


def verify_external_link_map(link_map: dict | None, trusted_map: dict) -> tuple[dict, list]:
    """校验**外部传入**的 link_map（命令行/内存直通路径）。

    结论性状态（VALID/INVALID）必须有可信证据背书；无背书 → 降级
    REQUIRES_REVIEW 并生成说明。这是「命令行重算、直接传 link_map 都不能
    恢复事故前 BUY」的执行点。
    """
    notes: list = []
    if not link_map:
        return {}, notes
    out: dict = {}
    demoted = 0
    for pk, state in link_map.items():
        if state in ("VALID", "INVALID") and trusted_map.get(pk) != state:
            out[pk] = "REQUIRES_REVIEW"
            demoted += 1
        else:
            out[pk] = state
    if demoted:
        notes.append(
            f"链接证据门禁：外部传入 link_map 中 {demoted} 条 VALID/INVALID 无可信证据背书"
            f"（方法未验收/已过期/已撤销/缺溯源），已降级 REQUIRES_REVIEW（{INCIDENT_ID}）")
    return out, notes


def resolve_gate_link(target: str | None, taobao_state: str | None,
                      sourcing_state: str | None) -> tuple[str | None, str | None]:
    """决定「哪个链接态构成门禁」并返回 (gating_state, reference_state)。

    方案 B（店主 2026-10-18 拍板）：报告主链接切到 1688 货源，淘宝降为风格参考。
    - target="sourcing"：门禁看货源链接；货源缺失 → gating_state=None（门禁未完成），
      淘宝态仅作参考（下架不否决，因为不用于采购）。
    - target="taobao"（旧口径）：门禁看淘宝链接，参考态同 gating。
    """
    if (target or "").lower() == "sourcing":
        return sourcing_state, taobao_state
    return taobao_state, taobao_state


def sourcing_evidence_key(offer_id: str | int | None) -> str | None:
    """1688 货源链接证据的 product_key：`1688:<offer_id>`（身份即该 offer）。"""
    if offer_id is None or str(offer_id).strip() == "":
        return None
    return f"1688:{str(offer_id).strip()}"


def check_report_staleness(store, batch_id: str, snapshot: dict) -> tuple[bool, str]:
    """报告入口门禁：快照早于最新撤销时点 → 已失效，拒绝继续使用。"""
    try:
        revs = store.list_revocations(batch_id)
    except Exception:  # noqa: BLE001
        return False, ""
    if not revs:
        return False, ""
    latest = max(str(r.get("revoked_at") or "") for r in revs)
    created = str((snapshot or {}).get("created_at") or "")
    if created and created < latest:
        return True, (f"报告快照（{created}）早于最新证据撤销（{latest}，{INCIDENT_ID}），"
                      f"其中 BUY 结论可能基于已撤销证据：请重跑 analyze 后再出报告")
    return False, ""
