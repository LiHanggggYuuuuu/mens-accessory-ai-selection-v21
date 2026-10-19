# -*- coding: utf-8 -*-
"""1688 货源适配器（唯一实现，可单测）。

为什么单独抽模块（恢复方案 §5.3）：
旧实现把四种完全不同的失败压成同一句话——
    AUTH_REQUIRED（AK 过期）、RATE_LIMITED（限流）、EMPTY（真的没搜到）、
    INVALID_RESPONSE（返回坏 JSON）
都变成「返回空列表」，下游据此得出「没有货源 → 利润维固定低分」，
把「没查到」误判成「查到了没有」。本模块要求这四类**互不混淆**，
并保留判定依据：返回码、业务 success、HTTP/业务码、响应类型、耗时。

设计约束：
- `parse_cli_output()` 是纯函数（只吃字符串），因此可离线单测，不需要真调 1688。
- 空集只在 `success=True 且 items 为空` 时才是 EMPTY；其它情况一律带具体错误码。
- 任何情况下都不抛异常给调用方（除显式 `strict=True`），由调用方按 code 决策。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field

from .errors import (OK, EMPTY, AUTH_REQUIRED, ACCESS_BLOCKED, RATE_LIMITED,
                     NETWORK_ERROR, INVALID_RESPONSE, UNSUPPORTED)

# 本适配器独有的两个码（errors.py 里没有，语义上仍属"没拿到可用数据"）
TIMEOUT = "TIMEOUT"
CLI_MISSING = "CLI_MISSING"

# 响应类型：帮助判断"空"是真空还是解析失败
RT_JSON = "JSON"                       # stdout 就是完整 JSON
RT_JSON_TRAILING = "JSON_WITH_PREFIX"  # stdout 前面混了日志，尾部是 JSON
RT_MARKDOWN = "MARKDOWN_ONLY"          # 只有 markdown 表格，没有结构化 items
RT_EMPTY = "EMPTY_STDOUT"
RT_NON_JSON = "NON_JSON"

# 业务语义关键词（1688-shopkeeper 把错误码只写进 markdown 文案）
_RE_AUTH = re.compile(r"AK\s*(无效|过期|未配置)|签名失败|未配置.{0,4}AK|"
                      r"unauthori[sz]ed|invalid.{0,6}(token|key)|401", re.I)
_RE_RATE = re.compile(r"限流|频繁|稍后重试|too many requests|rate.?limit|429", re.I)
_RE_BLOCK = re.compile(r"403|forbidden|访问受限|被拒绝", re.I)
_RE_PARAM = re.compile(r"参数(错误|不合法|缺失)|param(eter)?s?\s*(error|invalid)|400", re.I)
_RE_TIMEOUT = re.compile(r"timed?\s*out|超时", re.I)
# CLI 打印用法 = 该子命令**没有注册**（cli.py 用 `except Exception: pass` 吞掉导入错误，
# 最常见原因是依赖缺失，如 requests 未安装）。必须单独成码，不能算网络错误/空集。
_RE_UNSUPPORTED = re.compile(r"用法|usage:|usage\b|unknown command|未注册|no such command", re.I)

# markdown 表格兜底：| 1 | [标题](https://detail.1688.com/offer/xxx.html) | ¥12.5 |
_RE_MD_ROW = re.compile(
    r"\|\s*\d+\s*\|\s*\[([^\]]+)\]\((https://detail\.1688\.com/offer/[^)]+)\)"
    r"\s*\|\s*¥?([\d.]+)")

# 商品列表可能出现的三种容器（不同 capability 版本都用过）
_LIST_KEYS = ("products", "items", "list", "result", "data")


@dataclass
class Outcome:
    """一次 1688 调用的完整结果。所有字段都保留，便于事后归因。"""
    code: str
    query: str = ""
    items: list = field(default_factory=list)
    message: str = ""
    returncode: int | None = None
    business_success: bool | None = None
    business_code: int | None = None
    http_status: int | None = None
    response_type: str = RT_EMPTY
    stdout_len: int = 0
    stderr_len: int = 0
    duration_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.code == OK

    @property
    def counts_as_success(self) -> bool:
        """供覆盖率/利润维区分「查过但没有」与「没查成」。"""
        return self.code in (OK, EMPTY)

    def to_dict(self) -> dict:
        return {
            "code": self.code, "query": self.query, "count": len(self.items),
            "message": self.message[:300], "returncode": self.returncode,
            "business_success": self.business_success,
            "business_code": self.business_code, "http_status": self.http_status,
            "response_type": self.response_type,
            "stdout_len": self.stdout_len, "stderr_len": self.stderr_len,
            "duration_ms": self.duration_ms,
        }


def _extract_items(data) -> list:
    """从 data 里挖出商品列表（兼容 list / dict 两种容器）。"""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in _LIST_KEYS:
        v = data.get(key)
        if isinstance(v, list):
            return [x for x in v if isinstance(x, dict)]
        if isinstance(v, dict):
            inner = _extract_items(v)
            if inner:
                return inner
    return []


def _parse_markdown(md: str) -> list:
    out = []
    for line in (md or "").splitlines():
        m = _RE_MD_ROW.search(line)
        if m:
            out.append({"title": m.group(1), "detailUrl": m.group(2), "price": m.group(3)})
    return out


def parse_cli_output(stdout: str, stderr: str = "", returncode: int = 0,
                     query: str = "", *, timed_out: bool = False,
                     cli_missing: bool = False, duration_ms: int = 0) -> Outcome:
    """把一次 CLI 调用结果解析成 Outcome。纯函数，不碰网络/进程。"""
    stdout = stdout or ""
    stderr = stderr or ""
    base = dict(query=query, returncode=returncode, duration_ms=duration_ms,
                stdout_len=len(stdout), stderr_len=len(stderr))

    if cli_missing:
        return Outcome(code=CLI_MISSING, message="1688 CLI 不存在或无法执行",
                       response_type=RT_EMPTY, **base)
    if timed_out:
        return Outcome(code=TIMEOUT, message="调用 1688 CLI 超时",
                       response_type=RT_EMPTY, **base)

    text = (stdout or "").strip()
    if not text:
        if returncode != 0:
            msg = stderr.strip()[:300] or f"CLI 退出码 {returncode}，无输出"
            return Outcome(code=_classify_text(msg), message=msg,
                           response_type=RT_EMPTY, **base)
        return Outcome(code=EMPTY, message="CLI 无输出（按空集处理）",
                       response_type=RT_EMPTY, **base)

    parsed, rtype = None, RT_NON_JSON
    try:
        parsed = json.loads(text)
        rtype = RT_JSON
    except json.JSONDecodeError:
        # 前缀日志（[INFO]...）+ 尾部 JSON：从每个 "{" 起尝试，**取第一个能完整解析**的
        # （不能用 rfind，会命中内层对象的 "{"，把外层结构截断）
        for idx, ch in enumerate(text):
            if ch != "{":
                continue
            try:
                parsed = json.loads(text[idx:])
            except json.JSONDecodeError:
                continue
            else:
                rtype = RT_JSON_TRAILING
                break
        if parsed is None:
            md = _parse_markdown(text)
            if md:
                return Outcome(code=OK, items=md, response_type=RT_MARKDOWN,
                               message="仅 markdown 表格可解析（无结构化 items）", **base)
            msg = stderr.strip()[:300] or text[:300]
            return Outcome(code=INVALID_RESPONSE, message=f"输出不是合法 JSON：{msg}",
                           response_type=RT_NON_JSON, **base)

    if not isinstance(parsed, dict):
        return Outcome(code=INVALID_RESPONSE,
                       message=f"JSON 顶层不是对象（{type(parsed).__name__}）",
                       response_type=rtype, **base)

    success = parsed.get("success")
    if success is None and "data" in parsed:
        # 部分 capability 直接返回 data，没有 success 字段
        success = True
    success = bool(success) if success is not None else None
    markdown = str(parsed.get("markdown") or "")
    bcode = parsed.get("code")
    try:
        bcode = int(bcode) if bcode is not None else None
    except (TypeError, ValueError):
        bcode = None
    http_status = parsed.get("status") or parsed.get("http_status")
    try:
        http_status = int(http_status) if http_status is not None else None
    except (TypeError, ValueError):
        http_status = None

    base.update(business_success=success, business_code=bcode,
                http_status=http_status)

    if success is False:
        msg = markdown.strip() or str(parsed.get("message") or "").strip() or "CLI 返回 success=false"
        # 业务码优先，其次文案关键词，最后看返回码
        if bcode in (401,) or http_status == 401:
            code = AUTH_REQUIRED
        elif bcode in (429,) or http_status == 429:
            code = RATE_LIMITED
        elif bcode == 403 or http_status == 403:
            code = ACCESS_BLOCKED
        elif bcode == 400 or http_status == 400:
            code = INVALID_RESPONSE
        else:
            code = _classify_text(msg)
        return Outcome(code=code, message=msg, response_type=rtype, **base)

    if returncode != 0:
        # 退出码非 0 却给了 success=true：以数据为准，但保留退出码，不静默
        pass

    items = _extract_items(parsed.get("data"))
    if not items:
        items = _parse_markdown(markdown)
        if items:
            return Outcome(code=OK, items=items, response_type=RT_MARKDOWN,
                           message="结构化 items 为空，改用 markdown 表格", **base)
        return Outcome(code=EMPTY, response_type=rtype,
                       message="success=true 但结果集为空（真实无匹配）", **base)
    return Outcome(code=OK, items=items, response_type=rtype, **base)


def _classify_text(msg: str) -> str:
    """文案 → 结果码。顺序有讲究：先认证/限流，再参数，最后无语义归服务异常。"""
    m = msg or ""
    if _RE_AUTH.search(m):
        return AUTH_REQUIRED
    if _RE_RATE.search(m):
        return RATE_LIMITED
    if _RE_UNSUPPORTED.search(m):
        return UNSUPPORTED
    if _RE_BLOCK.search(m):
        return ACCESS_BLOCKED
    if _RE_TIMEOUT.search(m):
        return TIMEOUT
    if _RE_PARAM.search(m):
        return INVALID_RESPONSE
    return NETWORK_ERROR


def clean_price(value) -> float | None:
    """'¥12.5/件' → 12.5；取不到返回 None（不臆造成本）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    nums = re.findall(r"\d+(?:\.\d+)?", str(value).replace(",", ""))
    return float(nums[0]) if nums else None


def normalize_items(items: list, query: str, limit: int = 3) -> list:
    """1688 条目 → 货源行（与旧 linkfox 格式兼容）。无价条目跳过，不填 0。"""
    out = []
    for p in items:
        if not isinstance(p, dict):
            continue
        cost = clean_price(p.get("price") if p.get("price") is not None
                           else p.get("priceInfo") or p.get("priceRange"))
        if cost is None:
            continue
        title = str(p.get("title") or p.get("name") or "").strip()
        url = str(p.get("detailUrl") or p.get("url") or p.get("offer_url") or "")
        st = p.get("stats") if isinstance(p.get("stats"), dict) else {}
        out.append({
            "category": query,
            "sourcing_cost": cost,
            "source_shop": f"1688:{title[:40]}" if title else "1688",
            "offer_url": url,
            # 1688 自带类目（比标题关键词可靠，可用于剔除服装等不相关品类）
            "source_category": str(st.get("categoryName") or "").strip(),
            "offer_sales_text": st.get("totalSales"),
            "offer_good_rate": st.get("goodRates"),
        })
        if len(out) >= limit:
            break
    return out


# ---------------- 进程调用（薄封装，单测走 parse_cli_output） ----------------

def default_cli_path() -> str:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "external", "1688-shopkeeper", "cli.py")


def run_cli(args: list, *, cli_path: str | None = None, timeout: float = 60,
            python: str | None = None, query: str = "") -> Outcome:
    """执行 1688 CLI 并把结果交给 parse_cli_output。

    - 不覆盖代理设置：需要直连时由调用方设 NO_PROXY（2026-09-17 环境变更）
    - 不传 cwd：cli.py 用 __file__ 定位，Windows 中文路径下传 cwd 会 WinError 267
    """
    cli = cli_path or default_cli_path()
    if not os.path.isfile(cli):
        return Outcome(code=CLI_MISSING, query=query,
                       message=f"CLI 不存在：{cli}", response_type=RT_EMPTY)
    started = time.time()
    try:
        proc = subprocess.run(
            [python or sys.executable, cli] + list(args),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return parse_cli_output("", f"timeout {timeout}s", -1, query=query,
                                timed_out=True,
                                duration_ms=int((time.time() - started) * 1000))
    except (FileNotFoundError, PermissionError, OSError) as e:
        return parse_cli_output("", str(e), -1, query=query, cli_missing=True,
                                duration_ms=int((time.time() - started) * 1000))
    return parse_cli_output(proc.stdout, proc.stderr, proc.returncode, query=query,
                            duration_ms=int((time.time() - started) * 1000))


def search_category(query: str, *, limit: int = 3, timeout: float = 60,
                    cli_path: str | None = None) -> tuple[Outcome, list]:
    """搜一个品类，返回 (Outcome, 货源行)。货源行在非 OK 时恒为空。"""
    oc = run_cli(["search", "--query", query], timeout=timeout,
                 cli_path=cli_path, query=query)
    return oc, (normalize_items(oc.items, query, limit) if oc.ok else [])


RETRYABLE = {RATE_LIMITED, NETWORK_ERROR, TIMEOUT}
#: 这些码应立刻停止后续品类，避免把「凭证过期」当成「这些品类都没货」
CIRCUIT_BREAK = {AUTH_REQUIRED, CLI_MISSING, UNSUPPORTED}


def should_stop(code: str) -> bool:
    return code in CIRCUIT_BREAK
