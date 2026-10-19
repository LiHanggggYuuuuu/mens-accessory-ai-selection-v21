"""
1688 官方货源适配器
=========================================================
通过官方开源 Skill next-1688/1688-shopkeeper 的 CLI 获取 1688 真实货源价，
输出格式与货源输入约定完全兼容：
    [{"category": "男士戒指", "sourcing_cost": 8.5, "source_shop": "1688:xx店铺", "offer_url": "..."}]

用法：
    python source_1688.py --category "男士戒指"                 # 单个品类，输出 stdout
    python source_1688.py --categories "戒指,手链,项链" --output real_sourcing.json

依赖：
    external/1688-shopkeeper/ 已克隆并配置 AK（cli.py configure <API_KEY>）
    注意：API Key 7 天自动失效，失效后需重新获取并 configure

网络注意：
    本机代理（127.0.0.1:7897）会拦截 ainext.1688.com 请求，必须 NO_PROXY 直连。
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime

# scripts/source_1688.py → 上四级 = 项目根（skills/pricing-analyzer/scripts/）
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
SHOPKEEPER_CLI = os.path.join(BASE_DIR, "external", "1688-shopkeeper", "cli.py")
PYTHON = sys.executable

# 2026-09-17 修复：本机网络环境已变更——原 127.0.0.1:7897 代理早已不存在，
# 当前环境必须经本地代理（HTTPS_PROXY）才能出网，而原实现强制清空
# HTTP_PROXY/HTTPS_PROXY 并把 *.1688.com 加入 NO_PROXY（直连），
# 导致适配器 100% 报「Unable to connect to proxy 127.0.0.1:7897」。
# 现改为**继承调用方的代理设置**（不覆盖、不强制直连）——需要直连时由调用方
# 自行设置 NO_PROXY，脚本不再替调用方做网络策略决策。
NO_PROXY_ENV = {}


def run_cli(args: list) -> dict:
    """调用 1688-shopkeeper CLI，返回 JSON dict
    注意：不传 cwd（cli.py 内部用 __file__ 定位，Windows 中文路径下传 cwd 会 WinError 267）"""
    env = dict(os.environ)
    env.update(NO_PROXY_ENV)
    proc = subprocess.run(
        [PYTHON, SHOPKEEPER_CLI] + args,
        capture_output=True, text=True, encoding="utf-8",
        timeout=120, env=env,
    )
    if proc.returncode != 0:
        return {"success": False, "markdown": proc.stderr.strip() or proc.stdout.strip(), "data": {}}
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        # 兼容 stdout 尾部混入日志的情况：取最后一个 { 开头的完整 JSON
        raw = proc.stdout
        idx = raw.rfind("{")
        if idx >= 0:
            try:
                return json.loads(raw[idx:])
            except json.JSONDecodeError:
                pass
        return {"success": False, "markdown": f"输出解析失败: {raw[:300]}", "data": {}}


def fetch_sourcing(category: str, limit: int = 3) -> list:
    """搜索单个品类的 1688 货源，返回货源列表（与旧 linkfox 格式兼容）"""
    result = run_cli(["search", "--query", category])
    if not result.get("success"):
        raise RuntimeError(f"1688 search 失败[{category}]: {result.get('markdown', '')[:200]}")

    products = result.get("data", {}).get("products", []) or []
    out = []
    for p in products[:limit]:
        if not isinstance(p, dict):
            continue
        cost = p.get("price")
        if cost is None:
            continue
        # 审查 N7（8/21）：价格可能带 ¥/￥/元/件 等后缀，统一清洗后取首个数字
        cost_text = str(cost).replace("¥", "").replace("￥", "").replace("元", "").strip()
        try:
            cost = float(cost_text)
        except ValueError:
            continue
        out.append({
            "category": category,
            "sourcing_cost": cost,
            "source_shop": f"1688:{p.get('title', '')[:40]}" if p.get("title") else "1688",
            "offer_url": p.get("url", ""),
        })
    return out


def main():
    ap = argparse.ArgumentParser(description="1688 官方货源适配器")
    ap.add_argument("--category", default=None, help="单个品类词")
    ap.add_argument("--categories", default=None, help="多个品类词，逗号分隔")
    ap.add_argument("--output", default=None, help="输出文件路径（默认 stdout）")
    ap.add_argument("--limit", type=int, default=3, help="每品类取货源码数（默认 3）")
    ap.add_argument("--interval", type=float, default=8.0,
                    help="品类间请求间隔秒数（防 1688 限流，默认 8s）")
    args = ap.parse_args()

    cats = []
    if args.category:
        cats.append(args.category)
    if args.categories:
        cats += [c.strip() for c in args.categories.split(",") if c.strip()]
    if not cats:
        print(json.dumps({"status": "ERROR", "message": "请提供 --category 或 --categories"},
                         ensure_ascii=False))
        return 1

    all_sourcing = []
    errors = []
    for i, cat in enumerate(cats):
        if i > 0:
            time.sleep(args.interval)  # 防限流：连续请求会被 1688 静默降级为空结果
        try:
            items = fetch_sourcing(cat, args.limit)
            all_sourcing.extend(items)
            print(f"✅ {cat}: {len(items)} 个货源", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{cat}: {e}")
            print(f"⚠️ {cat}: {e}", file=sys.stderr)

    payload = {
        "_fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "_source": "1688-shopkeeper(官方开源 Skill)",
        "data": all_sourcing,
        "_errors": errors,
    }

    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(json.dumps({"status": "OK", "count": len(all_sourcing),
                          "path": args.output, "errors": errors}, ensure_ascii=False))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
