# -*- coding: utf-8 -*-
"""浏览器能力体检（PRD 补充 §5 第 1 步）。

回答三个问题，且**不输出任何凭证内容**：
1. 本机是否有可用的 Playwright + Chromium；
2. 能否正常打开目标公开页面并渲染出搜索结果；
3. 当前页面是否要求登录/验证码（只报状态，不读 cookie、不落账号信息）。

结论分三档：
- ``BROWSER_OK``：浏览器可用且目标页面渲染出商品；
- ``BROWSER_PARTIAL``：浏览器可用但页面未渲染/需要人工登录，或启动失败；
- ``UNSUPPORTED``：没有 Playwright 或 Chromium。

注意：浏览器可用**不等于**淘宝/1688 已接通——那些站点的登录态与风控另算，
本模块不会把「能开义乌购」写成「能采淘宝」。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(BASE_DIR, "scripts", "browser_probe.mjs")

DEFAULT_URL = "https://www.yiwugo.com/search?q=%E8%80%B3%E5%A4%B9"


def run(url: str | None = None, *, timeout: int = 90, node: str | None = None) -> dict:
    """执行体检，返回结构化结果（失败也返回，不抛）。"""
    node = node or shutil.which("node")
    if not node:
        return {"verdict": "UNSUPPORTED", "error": "未找到 node 可执行文件",
                "playwright": {"available": False}, "chromium": {"available": False},
                "notes": ["没有 node 就无法运行 Playwright 体检"]}
    if not os.path.exists(SCRIPT):
        return {"verdict": "UNSUPPORTED", "error": f"探针脚本不存在: {SCRIPT}",
                "playwright": {"available": False}, "chromium": {"available": False},
                "notes": []}
    cmd = [node, SCRIPT, "--url", url or DEFAULT_URL]
    env = dict(os.environ)
    # 允许从受管 node workspace 解析 playwright-core（不污染全局）
    workspace = os.path.join(os.path.expanduser("~"), ".workbuddy", "binaries", "node",
                             "workspace", "node_modules")
    if os.path.isdir(workspace):
        env["NODE_PATH"] = os.pathsep.join(
            [p for p in [workspace, env.get("NODE_PATH", "")] if p])
    try:
        proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True,
                              encoding="utf-8", timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"verdict": "BROWSER_PARTIAL", "error": f"体检超时(>{timeout}s)",
                "playwright": {"available": True}, "chromium": {"available": None},
                "notes": ["超时不代表不可用，可放宽 --timeout 重试"]}
    out = (proc.stdout or "").strip()
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return {"verdict": "BROWSER_PARTIAL",
                "error": f"探针输出非 JSON（exit={proc.returncode}）: {out[:200]}",
                "stderr": (proc.stderr or "")[:300],
                "playwright": {"available": None}, "chromium": {"available": None},
                "notes": []}
    data["exit_code"] = proc.returncode
    return data


def summary_line(res: dict) -> str:
    pw = (res.get("playwright") or {}).get("available")
    cr = (res.get("chromium") or {}).get("available")
    page = res.get("page") or {}
    return (f"{res.get('verdict')} | playwright={pw} chromium={cr} "
            f"page={page.get('http_status')} results={page.get('results_rendered')} "
            f"login={((res.get('login') or {}).get('state'))}")
