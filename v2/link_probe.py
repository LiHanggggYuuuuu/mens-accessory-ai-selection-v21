# -*- coding: utf-8 -*-
"""商品链接可打开性核验（封装 scripts/link_probe.mjs）。

为什么需要：店主多次因「链接打不开」否决商品；详情接口 200、可售字段齐全，
都不能证明人在浏览器里能看到这个商品页。这里用真实 Chromium 打开页面取证据。

纪律：
- 只打开公开商品页，不读取、不输出任何 cookie/凭证；
- 无 node / 无 playwright 时返回 `available=False`，**不推断「打不开」**。
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(BASE_DIR, "scripts", "link_probe.mjs")


def node_bin() -> str:
    """找 node：环境变量 → PATH → WorkBuddy 托管版本（取最高）。"""
    env = os.environ.get("NODE_BIN")
    if env and os.path.exists(env):
        return env
    found = shutil.which("node")
    if found:
        return found
    pattern = os.path.join(os.path.expanduser("~"), ".workbuddy", "binaries", "node",
                           "versions", "*", "node.exe")
    hits = sorted(glob.glob(pattern), reverse=True)
    return hits[0] if hits else ""


def node_path_env() -> str:
    default = os.path.join(os.path.expanduser("~"), ".workbuddy", "binaries", "node",
                           "workspace", "node_modules")
    current = os.environ.get("NODE_PATH", "")
    return current + os.pathsep + default if current else default


def probe(items: list, *, timeout_ms: int = 45000, timeout: int = 600) -> dict:
    """逐件打开商品页。items 需含 product_id / product_url / title。

    返回 {"available": bool, "total": n, "openable": n, "unverified": n,
          "broken": n, "results": [...]}；环境不具备时 available=False 且不编造结论。
    """
    items = [it for it in (items or []) if it.get("product_url")]
    if not items:
        return {"available": True, "total": 0, "openable": 0, "unverified": 0,
                "broken": 0, "results": [], "note": "无待核验链接"}

    node = node_bin()
    if not node or not os.path.exists(SCRIPT):
        return {"available": False, "total": len(items), "openable": None,
                "unverified": None, "broken": None, "results": [],
                "note": "未找到 node 或 link_probe.mjs，本次未核验（不推断为打不开）"}

    payload = [{"product_id": str(it.get("product_id") or ""),
                "title": it.get("title") or "",
                "product_url": it["product_url"]} for it in items]
    fd, path = tempfile.mkstemp(suffix=".json", prefix="link_probe_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        env = dict(os.environ)
        env["NODE_PATH"] = node_path_env()
        proc = subprocess.run([node, SCRIPT, "--input", path, "--timeout", str(timeout_ms)],
                              capture_output=True, text=True, encoding="utf-8",
                              timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"available": False, "total": len(items), "openable": None,
                "unverified": None, "broken": None, "results": [],
                "note": "链接核验超时，本次未核验（不推断为打不开）"}
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass

    if proc.returncode != 0:
        detail = (proc.stdout or proc.stderr or "").strip()[:200]
        return {"available": False, "total": len(items), "openable": None,
                "unverified": None, "broken": None, "results": [],
                "note": f"链接核验未完成（exit={proc.returncode}）：{detail}"}

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"available": False, "total": len(items), "openable": None,
                "unverified": None, "broken": None, "results": [],
                "note": "链接核验输出无法解析"}

    data["available"] = True
    data["unverified"] = data.pop("unconfirmed", 0)
    return data


def main() -> int:
    """CLI：python -m v2.link_probe <items.json> 或 --from-selection <pilot_result.json>"""
    import argparse

    ap = argparse.ArgumentParser(description="商品链接可打开性核验（真实浏览器）")
    ap.add_argument("items", nargs="?", help="[{product_id,title,product_url}] JSON")
    ap.add_argument("--from-selection", default=None, help="从试点结果里取合格款的链接")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    if args.from_selection:
        with open(args.from_selection, encoding="utf-8") as f:
            res = json.load(f)
        items = [p for c in res.get("categories", []) for p in c.get("selected", [])]
    elif args.items:
        with open(args.items, encoding="utf-8") as f:
            items = json.load(f)
    else:
        print("需要 items 文件或 --from-selection", file=sys.stderr)
        return 2

    out = probe(items)
    text = json.dumps(out, ensure_ascii=False, indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    print(text)
    return 0 if out.get("available") else 1


if __name__ == "__main__":
    sys.exit(main())
