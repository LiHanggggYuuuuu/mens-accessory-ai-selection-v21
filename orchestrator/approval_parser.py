"""
审核指令解析器 - 处理用户对选品清单的审核回复 (v1.1 两步制)

验收标准 AC3：用户的审核指令能被准确解析，并正确更新数据库状态。
验收标准 AC4：系统必须区分"跨平台通过"和"完全通过"两种状态。

支持格式（兼容中英文符号）：
  ✅ 1,3,5              第一步·跨平台通过 → CROSS_PLATFORM_APPROVED
  ❌ 2,4                拒绝 → REJECTED
  ❌ 2 理由: 款式普通     拒绝并记录原因
  抖音✅ 1,3            第二步·抖音验证通过 → FULLY_APPROVED
  抖音❌ 5              第二步·抖音验证不通过 → DOUYIN_REJECTED
  抖音❌ 5 理由: 内容冷门  同上并记录原因
  撤回 1,3 理由: 审核错误 审核撤回（Q3 版本化纠错，必须附理由）→ REVOKED 标记
  修正 1 视觉 16 理由: 已复核  人工修正维度分（限制1）→ 重算总分/推荐/置信度
  恢复 1 理由: 重新审核        撤回后重新进入待审（限制2）→ 打回 PENDING
  🔄 重新分析            触发工作流重跑
"""
import argparse
import json
import os
import re
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
from db.dao import Dao  # noqa: E402
from config import SCORECARD_MAX_PRODUCTS as PUSH_LIMIT  # noqa: E402（复审核查 4.2：与报告推送数统一）

APPROVE_PATTERNS = [
    r"[✅✔️✓👍][\s:：,，、;；]*([\d\s,，、;；]+)",
    r"通过[\s:：,，、;；]*([\d\s,，、;；]+)",
    r"同意[\s:：,，、;；]*([\d\s,，、;；]+)",
]
REJECT_PATTERNS = [
    r"[❌✖️×👎][\s:：,，、;；]*([\d\s,，、;；]+)",
    r"拒绝[\s:：,，、;；]*([\d\s,，、;；]+)",
    r"不同意[\s:：,，、;；]*([\d\s,，、;；]+)",
]
REJECT_REASON_PATTERN = r"理由[\s:：]+([^\n]+)"
# Q3 (2026-08-31)：撤回指令（版本化纠错）。支持「撤回/撤销/取消通过/revert」+ 编号 + 可选理由/批次
REVOKE_PATTERNS = [
    r"(?:撤回|撤销|取消通过|取消审核|revert|revoke)[\s:：,，、;；]*([\d\s,，、;；]+)",
    r"(?:撤回|撤销)[\s:：]*([\d\s,，、;；]+)",
]
# 撤回批次号二次确认（可选）：`撤回 1,3 批次: W20260823C` / `撤回 1,3 @W20260823C`
REVOKE_BATCH_PATTERN = r"(?:批次|batch|@)\s*[:：]?\s*([A-Za-z0-9_-]+)"
# 限制1 (2026-08-31)：人工修正维度分——`修正 1 视觉 16 理由: 已复核`
FIX_PATTERN = (r"修正[\s:：]*(\d+)[\s,，、;；]+"
               r"(视觉|口碑|趋势|竞争|利润|内容|visual|reputation|trend|competition|profit|content)"
               r"[\s:：]*(\d{1,2})")
FIX_DIM_MAP = {"visual": "视觉", "reputation": "口碑", "trend": "趋势",
               "competition": "竞争", "profit": "利润", "content": "内容"}
# 限制2 (2026-08-31)：撤回后重新审核——`恢复 1 理由: 重新审核`
RECOVER_PATTERNS = [
    r"(?:恢复|重新审核|取消撤回|unretract)[\s:：,，、;；]*([\d\s,，、;；]+)",
]
# 抖音验证前缀（第二步）：抖音/dy/douyin
DOUYIN_PREFIX_PATTERN = r"^(抖音|抖|dy|douyin)[\s:：]*"

RESUME_TRIGGERS = ["重新分析", "重跑", "rerun", "重新来"]

# 全部通过指令（跨平台第一步批量通过）
ALL_APPROVE_TRIGGERS = [
    "全部通过", "全部同意", "全通过", "全部批准", "都通过", "全部审核通过",
    "all", "approve all", "通过全部", "全部✅", "全部 ✅",
]


def _extract_numbers(text: str, patterns: list) -> list:
    nums = []
    for pat in patterns:
        for m in re.finditer(pat, text):
            for tok in re.split(r"[\s,，、;；]+", m.group(1)):
                tok = tok.strip()
                if tok.isdigit():
                    nums.append(int(tok))
    return sorted(set(nums))


def parse_review_command(command: str) -> dict:
    """
    解析审核指令（v1.1 两步制）。
    返回: {"action": "CROSS_PLATFORM_APPROVE"|"REJECT"|"FULLY_APPROVE"|"DOUYIN_REJECT"|"ALL_APPROVE"|"RESUME"|"UNKNOWN",
          "numbers": [...], "reason": str, "status": 目标状态}
    """
    command = (command or "").strip()
    for trigger in RESUME_TRIGGERS:
        if trigger in command:
            return {"action": "RESUME", "numbers": [], "reason": "", "status": "RESUME"}

    # Q3 (2026-08-31)：撤回指令（版本化纠错）——在拒绝/通过判定之前拦截
    revoke_nums = _extract_numbers(command, REVOKE_PATTERNS)
    if revoke_nums:
        m = re.search(REJECT_REASON_PATTERN, command)
        reason = m.group(1).strip() if m else ""
        m_batch = re.search(REVOKE_BATCH_PATTERN, command)
        target_batch = m_batch.group(1) if m_batch else None
        return {"action": "REVOKE", "numbers": revoke_nums, "reason": reason,
                "status": "REVOKED", "batch_hint": target_batch}

    # 限制1 (2026-08-31)：人工修正维度分——`修正 1 视觉 16 理由: 已复核`
    m_fix = re.search(FIX_PATTERN, command)
    if m_fix:
        dim = FIX_DIM_MAP.get(m_fix.group(2), m_fix.group(2))
        m_reason = re.search(REJECT_REASON_PATTERN, command)
        return {"action": "FIX", "numbers": [int(m_fix.group(1))], "dim": dim,
                "score": int(m_fix.group(3)),
                "reason": m_reason.group(1).strip() if m_reason else "",
                "status": "MANUAL_FIX"}

    # 限制2 (2026-08-31)：撤回后重新审核——`恢复 1 理由: 重新审核`
    recover_nums = _extract_numbers(command, RECOVER_PATTERNS)
    if recover_nums:
        m_reason = re.search(REJECT_REASON_PATTERN, command)
        return {"action": "RECOVER", "numbers": recover_nums,
                "reason": m_reason.group(1).strip() if m_reason else "",
                "status": "RECOVER"}

    # 审查 2.3：抖音第二步只认"指令以抖音/dy/douyin 开头"。
    # 不再用"前 6 字符包含抖音"判断——会误伤第一步拒绝理由（如"❌1 抖音上不火"）。
    is_douyin = bool(re.match(DOUYIN_PREFIX_PATTERN, command))

    # 抖音 + 全部（第二步·抖音验证批量通过）—— 必须在跨平台"全部通过"之前判定
    if is_douyin and any(t in command.lower() for t in ALL_APPROVE_TRIGGERS):
        return {"action": "ALL_FULLY_APPROVE", "numbers": [], "reason": "",
                "status": "FULLY_APPROVED"}

    # 全部通过（跨平台）：批次内所有待审商品执行第一步通过
    for trigger in ALL_APPROVE_TRIGGERS:
        if trigger in command.lower():
            return {"action": "ALL_APPROVE", "numbers": [], "reason": "",
                    "status": "CROSS_PLATFORM_APPROVED"}

    reason = ""
    m = re.search(REJECT_REASON_PATTERN, command)
    if m:
        reason = m.group(1).strip()

    if is_douyin:
        approve_nums = _extract_numbers(command, APPROVE_PATTERNS)
        reject_nums = _extract_numbers(command, REJECT_PATTERNS)
        reject_nums = [n for n in reject_nums if n not in approve_nums]
        if approve_nums:
            return {"action": "FULLY_APPROVE", "numbers": approve_nums, "reason": "",
                    "status": "FULLY_APPROVED"}
        if reject_nums:
            return {"action": "DOUYIN_REJECT", "numbers": reject_nums, "reason": reason,
                    "status": "DOUYIN_REJECTED"}
        return {"action": "UNKNOWN", "numbers": [], "reason": reason, "status": ""}

    # 第一步·跨平台审核
    approve_nums = _extract_numbers(command, APPROVE_PATTERNS)
    reject_nums = _extract_numbers(command, REJECT_PATTERNS)
    reject_nums = [n for n in reject_nums if n not in approve_nums]
    if approve_nums:
        return {"action": "CROSS_PLATFORM_APPROVE", "numbers": approve_nums, "reason": "",
                "status": "CROSS_PLATFORM_APPROVED"}
    if reject_nums:
        return {"action": "REJECT", "numbers": reject_nums, "reason": reason,
                "status": "REJECTED"}
    return {"action": "UNKNOWN", "numbers": [], "reason": reason, "status": ""}


def apply_review(dao: Dao, batch_id: str, command: str) -> dict:
    """应用审核指令到数据库（AC3/AC4），返回执行结果"""
    parsed = parse_review_command(command)
    result = {
        "action": parsed["action"],
        "numbers": parsed["numbers"],
        "reason": parsed["reason"],
        "updated": [],
        "message": "",
    }

    if parsed["action"] == "ALL_APPROVE":
        # 全部通过：批次内所有待审商品 → CROSS_PLATFORM_APPROVED
        products = dao.get_products_by_batch(batch_id)
        pending = [p for p in products if p["status"] == "PENDING"]
        if not pending:
            result["message"] = f"批次 {batch_id} 没有待审核商品（可能已全部审核）"
            return result
        for p in pending:
            if dao.update_product_status(p["id"], "CROSS_PLATFORM_APPROVED",
                                         None, batch_id):
                result["updated"].append(
                    {"number": "-", "product": p["product_name"],
                     "status": "CROSS_PLATFORM_APPROVED"})
        result["message"] = (f"已批量跨平台通过 {len(result['updated'])} 个商品"
                             f"（原待审 {len(pending)} 个，全部通过）")
    elif parsed["action"] == "ALL_FULLY_APPROVE":
        # 抖音批量通过：批次内所有跨平台通过的商品 → FULLY_APPROVED
        products = dao.get_products_by_batch(batch_id)
        approved = [p for p in products if p["status"] == "CROSS_PLATFORM_APPROVED"]
        if not approved:
            result["message"] = (f"批次 {batch_id} 没有待抖音验证的商品"
                                 f"（需先完成跨平台审核 ✅）")
            return result
        for p in approved:
            if dao.update_product_status(p["id"], "FULLY_APPROVED", None, batch_id):
                result["updated"].append(
                    {"number": "-", "product": p["product_name"],
                     "status": "FULLY_APPROVED"})
        result["message"] = (f"已批量抖音验证通过 {len(result['updated'])} 个商品，"
                             f"正式纳入选品集")
    elif parsed["action"] == "REVOKE":
        # Q3 (2026-08-31)：审核撤回（版本化纠错——补上"手滑审错"的补偿通道）
        # 批次号二次确认：指令若显式带批次且与当前批次不符 → 拒绝（防误撤其他批次）
        if parsed.get("batch_hint") and parsed["batch_hint"] != batch_id:
            result["message"] = (f"撤回指令指定批次「{parsed['batch_hint']}」与当前批次"
                                 f"「{batch_id}」不一致，已拒绝执行")
            return result
        if not parsed["reason"]:
            result["message"] = ("撤回必须附理由（格式: `撤回 1,3 理由: 审核错误`），"
                                 "已拒绝执行——撤回是版本化纠错，必须有据可查")
            return result
        numbered = dao.numbered_recommended_products(batch_id)
        if not numbered:
            result["message"] = f"批次 {batch_id} 下没有推荐商品，请先运行工作流"
            return result
        numbered = numbered[:PUSH_LIMIT] if PUSH_LIMIT else numbered
        num_map = {item["number"]: item["product"] for item in numbered}
        failures = []
        for n in parsed["numbers"]:
            p = num_map.get(n)
            if not p:
                failures.append(f"编号 {n} 超出推送范围（清单仅 {len(numbered)} 个商品）")
                continue
            if dao.retract_product(p["id"], parsed["reason"], batch_id):
                result["updated"].append(
                    {"number": n, "product": p["product_name"], "status": "REVOKED"})
            else:
                failures.append(f"#{n}({p['product_name']}) 状态「{p['status']}」不可撤回"
                                f"（PENDING 无结论 / 已撤回 / 无理由），已跳过")
        parts = []
        if result["updated"]:
            parts.append(f"已撤回 {len(result['updated'])} 个商品: "
                         + ", ".join(f"#{u['number']}→{u['status']}"
                                     for u in result["updated"]))
        if failures:
            parts.append(f"{len(failures)} 个未处理: " + "; ".join(failures))
        result["message"] = "；".join(parts) if parts else "无操作"
    elif parsed["action"] == "FIX":
        # 限制1 (2026-08-31)：人工修正维度分（店主复核后给出真实值）
        numbered = dao.numbered_recommended_products(batch_id)
        if not numbered:
            result["message"] = f"批次 {batch_id} 下没有推荐商品，请先运行工作流"
            return result
        numbered = numbered[:PUSH_LIMIT] if PUSH_LIMIT else numbered
        num_map = {item["number"]: item["product"] for item in numbered}
        n = parsed["numbers"][0]
        p = num_map.get(n)
        if not p:
            result["message"] = f"编号 {n} 超出推送范围（清单仅 {len(numbered)} 个商品）"
            return result
        fix = dao.fix_product_dimension(p["id"], parsed["dim"], parsed["score"],
                                        parsed["reason"] or "人工复核", batch_id)
        if fix["ok"]:
            result["updated"].append(
                {"number": n, "product": p["product_name"],
                 "status": f"MANUAL_FIX({parsed['dim']}:{fix['old']}→{fix['new']})"})
            result["message"] = fix["message"]
        else:
            result["message"] = fix["message"]
    elif parsed["action"] == "RECOVER":
        # 限制2 (2026-08-31)：撤回后重新进入审核流程（打回 PENDING，审计日志保留）
        numbered = dao.numbered_recommended_products(batch_id)
        if not numbered:
            result["message"] = f"批次 {batch_id} 下没有推荐商品，请先运行工作流"
            return result
        numbered = numbered[:PUSH_LIMIT] if PUSH_LIMIT else numbered
        num_map = {item["number"]: item["product"] for item in numbered}
        failures = []
        for n in parsed["numbers"]:
            p = num_map.get(n)
            if not p:
                failures.append(f"编号 {n} 超出推送范围（清单仅 {len(numbered)} 个商品）")
                continue
            if dao.recover_product(p["id"], parsed["reason"] or "重新审核", batch_id):
                result["updated"].append(
                    {"number": n, "product": p["product_name"], "status": "PENDING"})
            else:
                failures.append(f"#{n}({p['product_name']}) 未处于撤回状态，无需恢复")
        parts = []
        if result["updated"]:
            parts.append(f"已恢复 {len(result['updated'])} 个商品为待审核（PENDING）: "
                         + ", ".join(f"#{u['number']}" for u in result["updated"]))
        if failures:
            parts.append(f"{len(failures)} 个未处理: " + "; ".join(failures))
        result["message"] = "；".join(parts) if parts else "无操作"
    elif parsed["action"] in ("CROSS_PLATFORM_APPROVE", "REJECT",
                              "FULLY_APPROVE", "DOUYIN_REJECT"):
        # 审查 2.1：编号基准与报告一致 —— 只对推荐商品（STRONG_BUY/BUY）编号
        numbered = dao.numbered_recommended_products(batch_id)
        if not numbered:
            result["message"] = f"批次 {batch_id} 下没有推荐商品，请先运行工作流"
            return result
        # 复审核查 4.2：审核端与报告统一截断（仅推送范围内编号有效）。
        # 2026-08-23 修复：PUSH_LIMIT=None 时不截断（与清单一致，全部达标商品可审核）
        numbered = numbered[:PUSH_LIMIT] if PUSH_LIMIT else numbered
        num_map = {item["number"]: item["product"] for item in numbered}
        failures = []
        for n in parsed["numbers"]:
            p = num_map.get(n)
            if not p:
                failures.append(f"编号 {n} 超出推送范围（清单仅 {len(numbered)} 个商品）")
                continue
            status = parsed["status"]
            comment = "" if parsed["action"] in ("CROSS_PLATFORM_APPROVE", "FULLY_APPROVE") \
                else parsed["reason"]
            # 抖音验证步骤：FULLY_APPROVED / DOUYIN_REJECTED 记录抖音备注
            douyin_notes = comment if parsed["action"] in ("FULLY_APPROVE", "DOUYIN_REJECT") else None
            # 审查 2.2：状态机白名单校验（终态不可回退/已拒绝不可复活），非法流转给出提示
            ok = dao.update_product_status(p["id"], status, comment or None, batch_id,
                                           douyin_notes=douyin_notes)
            if ok:
                result["updated"].append(
                    {"number": n, "product": p["product_name"], "status": status})
            else:
                failures.append(f"#{n}({p['product_name']}) 当前状态「{p['status']}」"
                                f"不允许流转到「{status}」，已跳过")
        # 复审核查 4.1：成功与失败信息拼接，不互相覆盖（防失败提示丢失）
        parts = []
        if result["updated"]:
            parts.append(f"已更新 {len(result['updated'])} 个商品: "
                         + ", ".join(f"#{u['number']}→{u['status']}"
                                     for u in result["updated"]))
        if failures:
            parts.append(f"{len(failures)} 个未处理: " + "; ".join(failures))
        result["message"] = "；".join(parts) if parts else "无操作"
    elif parsed["action"] == "RESUME":
        # 审查 L1（8/23 全量审计）：RESUME 半实现——只打印提示不触发重跑，
        # 用户指令无实际效果。修复：cmd_review 检测到 RESUME 后调用 run_workflow
        # 重跑同批次（input 已保留可复用）；apply_review 这里返回请求标记。
        result["action"] = "RESUME"
        result["resume_batch"] = batch_id
        result["message"] = "已收到「重新分析」指令，将重跑工作流（需 input 数据仍在 data/input）"
    else:
        result["message"] = ("未能识别审核指令。请使用：\n"
                             "  第一步(跨平台): `✅ 1,3,5` 或 `❌ 2,4 理由: xxx`\n"
                             "  第二步(抖音): `抖音✅ 1,3` 或 `抖音❌ 5 理由: xxx`\n"
                             "  审核纠错: `撤回 1,3 理由: 审核错误`（版本化撤回，必须附理由）\n"
                             "  人工修正: `修正 1 视觉 16 理由: 已复核`（修正维度分并重算）\n"
                             "  恢复审核: `恢复 1 理由: 重新审核`（撤回后重新进入待审）\n"
                             "  重跑: `🔄 重新分析`")
    return result


def main():
    ap = argparse.ArgumentParser(description="处理选品清单审核指令 (v1.1 两步制)")
    ap.add_argument("--command", required=True, help="审核指令，如: 抖音✅ 1,3")
    ap.add_argument("--batch-id", default=None, help="批次号（默认取最近一次）")
    ap.add_argument("--db-path", default=None)
    args = ap.parse_args()

    dao = Dao(args.db_path) if args.db_path else Dao()
    batch_id = args.batch_id or dao.get_latest_batch_id()
    if not batch_id:
        print(json.dumps({"error": "数据库中暂无工作流批次，请先运行工作流"},
                         ensure_ascii=False))
        return 1
    result = apply_review(dao, batch_id, args.command)
    result["batch_id"] = batch_id
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
