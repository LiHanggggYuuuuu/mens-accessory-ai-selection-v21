"""1688 官方货源适配器（CLI 外壳）
=========================================================
真正的解析/错误分类在 `v2/sourcing1688.py`（可单测）。本文件只负责命令行参数、
逐品类节流与落盘，避免「401 / 429 / 空集 / 坏 JSON」被压成同一个空列表。

输出格式与货源输入约定兼容：
    [{"category": "男士戒指", "sourcing_cost": 8.5, "source_shop": "1688:xx", "offer_url": "..."}]

用法：
    python source_1688.py --category "男士戒指"
    python source_1688.py --categories "戒指,手链,项链" --output real_sourcing.json

依赖：
    external/1688-shopkeeper/ 已克隆并配置 AK（cli.py configure <API_KEY>）
    注意：API Key 7 天自动失效，失效后需重新 configure

网络注意：
    本适配器**不覆盖**代理设置（2026-09-17 环境变更：原强制清空代理导致 100% 失败）。
    需要直连时由调用方设置 NO_PROXY。
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

# scripts/source_1688.py → 上四级 = 项目根
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from v2.sourcing1688 import (AUTH_REQUIRED, CLI_MISSING, EMPTY, RETRYABLE,  # noqa: E402
                             search_category, should_stop)


def main():
    ap = argparse.ArgumentParser(description="1688 官方货源适配器")
    ap.add_argument("--category", default=None, help="单个品类词")
    ap.add_argument("--categories", default=None, help="多个品类词，逗号分隔")
    ap.add_argument("--output", default=None, help="输出文件路径（默认 stdout）")
    ap.add_argument("--limit", type=int, default=3, help="每品类取货源码数（默认 3）")
    ap.add_argument("--interval", type=float, default=8.0,
                    help="品类间请求间隔秒数（防 1688 限流，默认 8s）")
    ap.add_argument("--timeout", type=float, default=60.0, help="单次调用超时秒数")
    ap.add_argument("--retries", type=int, default=1, help="限流/网络类错误的重试次数")
    args = ap.parse_args()

    cats = []
    if args.category:
        cats.append(args.category)
    if args.categories:
        cats += [c.strip() for c in args.categories.split(",") if c.strip()]
    if not cats:
        print(json.dumps({"status": "ERROR", "message": "请提供 --category 或 --categories",
                          "code": "INVALID_RESPONSE"}, ensure_ascii=False))
        return 1

    all_sourcing, statuses = [], []
    stopped_by = None
    for i, cat in enumerate(cats):
        if i > 0:
            time.sleep(args.interval)  # 防限流：连续请求会被 1688 静默降级为空结果
        oc, rows = search_category(cat, limit=args.limit, timeout=args.timeout)
        attempt = 0
        while oc.code in RETRYABLE and attempt < args.retries:
            attempt += 1
            time.sleep(min(2 ** attempt, 8))
            oc, rows = search_category(cat, limit=args.limit, timeout=args.timeout)
        all_sourcing.extend(rows)
        statuses.append({**oc.to_dict(), "attempts": attempt + 1})

        if oc.ok:
            print(f"✅ {cat}: {len(rows)} 个货源", file=sys.stderr)
        elif oc.code == EMPTY:
            print(f"⚪ {cat}: 无匹配（已成功查询）", file=sys.stderr)
        else:
            print(f"⚠️ {cat}: {oc.code} {oc.message[:120]}", file=sys.stderr)
        if should_stop(oc.code):
            stopped_by = oc.code
            rest = cats[i + 1:]
            print(f"⛔ 触发熔断（{oc.code}）：剩余 {len(rest)} 个品类不再请求，"
                  f"避免把「{oc.code}」误记成「这些品类都没货」", file=sys.stderr)
            for c in rest:
                statuses.append({"code": "SKIPPED", "query": c, "count": 0,
                                 "message": f"上游 {oc.code} 熔断，未执行", "returncode": None,
                                 "business_success": None, "business_code": None,
                                 "http_status": None, "response_type": "", "stdout_len": 0,
                                 "stderr_len": 0, "duration_ms": 0, "attempts": 0})
            break

    ok_n = sum(1 for s in statuses if s["code"] == "OK")
    empty_n = sum(1 for s in statuses if s["code"] == "EMPTY")
    fail_n = len(statuses) - ok_n - empty_n
    summary = {
        "categories": len(statuses), "ok": ok_n, "empty": empty_n, "failed": fail_n,
        "stopped_by": stopped_by,
        "data_completeness": ("COMPLETE" if fail_n == 0 else
                             "PARTIAL" if ok_n + empty_n > 0 else "FAILED"),
    }
    payload = {
        "_fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "_source": "1688-shopkeeper(官方开源 Skill)",
        "_summary": summary,
        "_status": statuses,
        "data": all_sourcing,
    }

    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(json.dumps({"status": "OK" if fail_n == 0 else "PARTIAL",
                          "count": len(all_sourcing), "path": args.output,
                          "_summary": summary}, ensure_ascii=False))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    # 认证类失败必须非零退出，否则自动化会把「AK 过期」当成功继续跑
    if stopped_by in (AUTH_REQUIRED, CLI_MISSING):
        return 2
    return 0 if fail_n == 0 else 3


if __name__ == "__main__":
    sys.exit(main())
