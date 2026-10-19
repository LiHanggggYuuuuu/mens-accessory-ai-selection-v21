# -*- coding: utf-8 -*-
"""V2 报告编号 → 旧库两步审核（PRD §15「保持原有两步人工审核」）。

**做法**：不重写审核引擎。V2 只在最外层做一件事——
把用户按 **V2 报告编号** 说的指令，翻译成 **旧库编号**，再原样交给既有的
`orchestrator.approval_parser.apply_review`。

这样保证：

- 指令语法（✅/❌/抖音✅/抖音❌/撤回/恢复/修正/全部通过）由**同一个解析器**解析；
- 状态机（PENDING → CROSS_PLATFORM_APPROVED → FULLY_APPROVED，终态不可回退）、
  撤回版本化、修正回流、`review_logs` 审计，全部由**同一段引擎代码**写入；
- V2 唯一引入的差异是「编号怎么找商品」，而这正是 T27 要管的漂移点。

翻译后的指令会**回环自检**：重新解析一次，确认 action / numbers / dim 与翻译前一致，
不一致就拒绝执行（宁可报错，也不要把审核打到别的商品上）。
"""
from __future__ import annotations

from .publish import _now
from .schemas import DECISION_BUY, DECISION_STRONG_BUY


def _report_mapping(store, report_id: str | None, batch_id: str) -> list:
    snap = (store.get_report_snapshot(report_id) if report_id
            else store.latest_report_snapshot(batch_id))
    if not snap:
        return []
    return (snap.get("payload") or {}).get("mapping") or []


def translate_command(command: str, mapping: list, legacy_numbers: dict) -> tuple[str, list]:
    """把报告编号指令翻译成旧库编号指令。

    mapping: [{report_number, product_key, ...}]
    legacy_numbers: {product_key: 旧库编号}
    返回 (翻译后指令, 无法翻译的报告编号列表)
    """
    from orchestrator.approval_parser import parse_review_command

    parsed = parse_review_command(command)
    action = parsed["action"]
    if action in ("ALL_APPROVE", "ALL_FULLY_APPROVE", "RESUME", "UNKNOWN"):
        return command, []

    num2key = {m.get("report_number"): m.get("product_key") for m in mapping}
    nums, unresolved = [], []
    for n in parsed.get("numbers") or []:
        key = num2key.get(n)
        legacy = legacy_numbers.get(key) if key else None
        if legacy is None:
            unresolved.append(n)
        elif legacy not in nums:
            nums.append(legacy)
    if unresolved:
        return command, unresolved
    if not nums:
        return command, []

    joined = ",".join(str(n) for n in sorted(nums))
    reason = parsed.get("reason") or ""
    if action == "CROSS_PLATFORM_APPROVE":
        out = f"✅ {joined}"
    elif action == "REJECT":
        out = f"❌ {joined} 理由: {reason}"
    elif action == "FULLY_APPROVE":
        out = f"抖音✅ {joined}"
    elif action == "DOUYIN_REJECT":
        out = f"抖音❌ {joined} 理由: {reason}"
    elif action == "REVOKE":
        out = f"撤回 {joined} 理由: {reason}"
    elif action == "RECOVER":
        out = f"恢复 {joined} 理由: {reason}"
    elif action == "FIX":
        out = f"修正 {joined} {parsed.get('dim')} {parsed.get('score')} 理由: {reason}"
    else:
        return command, []

    # 回环自检：翻译必须保持语义，否则拒绝执行
    again = parse_review_command(out)
    if again["action"] != action or sorted(again.get("numbers") or []) != sorted(nums):
        raise RuntimeError(f"审核指令翻译自检失败：{command!r} → {out!r}")
    if action == "FIX" and again.get("score") != parsed.get("score"):
        raise RuntimeError(f"修正指令翻译自检失败：{command!r} → {out!r}")
    return out, []


def review(batch_id: str, command: str, *, store=None, dao=None, report_id: str | None = None,
           db_path: str | None = None) -> dict:
    """执行 V2 批次的两步审核（等价于旧流程，仅编号来源不同）。"""
    from db.dao import Dao
    from orchestrator.approval_parser import apply_review
    from .store import Store

    store = store or Store()
    dao = dao or (Dao(db_path) if db_path else Dao())

    mapping = _report_mapping(store, report_id, batch_id)
    if not mapping:
        return {"batch_id": batch_id, "action": "NO_REPORT",
                "message": f"批次 {batch_id} 还没有报告快照，无法把报告编号对应到商品；"
                           f"请先运行 analyze 生成报告并 publish 到审核库",
                "updated": [], "numbers": []}

    numbered = dao.numbered_recommended_products(batch_id)
    legacy_numbers = {n["product"]["product_key"]: n["number"] for n in numbered
                      if n["product"].get("product_key")}
    if not legacy_numbers:
        # 尚未 publish：报告里有推荐但审核库里没有可审对象
        recs = [m for m in mapping if m.get("decision") in (DECISION_BUY, DECISION_STRONG_BUY)]
        if recs:
            return {"batch_id": batch_id, "action": "NOT_PUBLISHED",
                    "message": f"批次 {batch_id} 有 {len(recs)} 件推荐，但审核库里没有对应商品；"
                               f"请先运行 `python main.py publish --batch-id {batch_id}`",
                    "updated": [], "numbers": []}

    translated, unresolved = translate_command(command, mapping, legacy_numbers)
    if unresolved:
        return {"batch_id": batch_id, "action": "UNRESOLVED_NUMBERS",
                "message": f"编号 {unresolved} 在本批报告里找不到对应商品（或未发布到审核库），"
                           f"整条指令未执行——不做部分执行，避免审核错位",
                "unresolved": unresolved, "updated": [], "numbers": []}

    res = apply_review(dao, batch_id, translated)
    res["batch_id"] = batch_id
    res["translated_command"] = translated
    res["report_id"] = report_id
    res["reviewed_at"] = _now()
    return res
