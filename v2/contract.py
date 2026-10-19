# -*- coding: utf-8 -*-
"""数据源统一契约（PRD V2.1 §8.1，T04）。

一条规则：**网站有搜索框 ≠ 已具备可用 API**。只有通过真实验收的能力才标 `live_verified`；
其余状态（已实现 / 待授权 / 待文档 / 待联调）分别展示，不用一个 COMPLETED 混过去。

`normalize_source_response()` 是唯一的响应翻译层：
- 输入原始 payload + metadata（HTTP 状态、业务码、returncode、stderr 摘要）；
- 输出 PRD §8 的标准信封；
- 401 / 403 / 429 / 配额 / 空集 / 坏 JSON / 网络错 **互不混淆**（AC08）。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from .errors import (ACCESS_BLOCKED, AUTH_REQUIRED, EMPTY, INVALID_RESPONSE,
                     NETWORK_ERROR, OK, RATE_LIMITED, UNSUPPORTED)
from .identity import PLATFORM_UNKNOWN, normalize_platform

CONTRACT_VERSION = "source-contract-v21"
QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"

# 能力项：缺失 ≠ 支持。未声明一律 False（与 registry.CAP_KEYS 对齐）。
CAPABILITY_KEYS = ("keyword_search", "pagination", "sort_options", "platform_filter",
                   "detail", "images", "sku", "sales_metric", "reviews",
                   "sourcing_quote", "product_discovery")

_RE_AUTH = re.compile(r"(401|unauthori[sz]ed|invalid\s*(api\s*)?key|api\s*key\s*(required|missing)|"
                      r"authentication|未授权|鉴权失败|缺少.*key)", re.I)
_RE_BLOCK = re.compile(r"(403|forbidden|access\s*denied|captcha|风控|禁止访问|拒绝访问)", re.I)
_RE_RATE = re.compile(r"(429|too\s*many\s*requests|rate\s*limit|限流|频率限制|请稍后重试)", re.I)
_RE_QUOTA = re.compile(r"(quota|额度|配额|次数已用尽|超出套餐|insufficient\s*balance)", re.I)
_RE_NET = re.compile(r"(timeout|timed\s*out|超时|ECONNRESET|ENOTFOUND|socket\s*hang\s*up|"
                     r"connection\s*(refused|reset)|网络错误|网关)", re.I)
_RE_PARAM = re.compile(r"(400|参数(错误|不合法|缺失)|invalid\s*param|missing\s*param)", re.I)


def _classify_text(text: str) -> str:
    t = text or ""
    if _RE_AUTH.search(t):
        return AUTH_REQUIRED
    if _RE_BLOCK.search(t):
        return ACCESS_BLOCKED
    if _RE_QUOTA.search(t):
        return QUOTA_EXHAUSTED
    if _RE_RATE.search(t):
        return RATE_LIMITED
    if _RE_NET.search(t):
        return NETWORK_ERROR
    if _RE_PARAM.search(t):
        return INVALID_RESPONSE
    return NETWORK_ERROR


def _classify_http(status) -> str | None:
    if status in (None, "", 0):
        return None
    try:
        s = int(status)
    except (TypeError, ValueError):
        return None
    if s == 401:
        return AUTH_REQUIRED
    if s == 403:
        return ACCESS_BLOCKED
    if s == 429:
        return RATE_LIMITED
    if 400 <= s < 500:
        return INVALID_RESPONSE
    if s >= 500:
        return NETWORK_ERROR
    return None


def _extract_items(payload) -> list:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("items", "data", "results", "products", "records", "list"):
        v = payload.get(key)
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            for k2 in ("items", "list", "records", "data"):
                if isinstance(v.get(k2), list):
                    return v[k2]
    return []


def normalize_source_response(source_id: str, payload, metadata: dict | None = None) -> dict:
    """把任意来源的原始响应翻译成 PRD §8.1 标准信封。

    `metadata`：
        http_status / upstream_code / returncode / stderr / error / fetched_at /
        next_cursor / has_more / quota / evidence_ref / platform / cached
    返回键：status / source_id / platform / items / next_cursor / has_more /
        fetched_at / upstream_code / retry_after / quota / evidence_ref / cached /
        contract_version / classification_basis（依据哪个字段判的）
    """
    md = metadata or {}
    status = None
    basis = ""
    http = _classify_http(md.get("http_status"))
    if http:
        status, basis = http, "http_status"
    retcode = md.get("returncode")
    if status is None and retcode not in (None, 0, "0"):
        status = _classify_text(f"{md.get('stderr') or ''} {md.get('error') or ''}")
        basis = "returncode+stderr"
    if status is None and md.get("upstream_code"):
        code_txt = str(md.get("upstream_code"))
        if not code_txt.isdigit() or int(code_txt) >= 400:
            status, basis = _classify_text(code_txt), "upstream_code"
    if status is None and md.get("error"):
        status, basis = _classify_text(str(md.get("error"))), "error_message"

    items = _extract_items(payload)
    bad_shape = isinstance(payload, (str, bytes)) or (
        payload is not None and not isinstance(payload, (dict, list)))
    if status is None:
        if bad_shape:
            status, basis = INVALID_RESPONSE, "payload_not_json"
        elif items:
            status, basis = OK, "items"
        else:
            # 合法解析且确实空集 → EMPTY（可触发补词），不是错误
            status, basis = EMPTY, "empty_after_valid_parse"
    if status == OK and not items:
        status, basis = EMPTY, "ok_but_empty"

    platform = normalize_platform(md.get("platform")) if md.get("platform") else PLATFORM_UNKNOWN
    quota = md.get("quota") if isinstance(md.get("quota"), dict) else {
        "limit": None, "used": None, "remaining": None, "reset_at": None,
        "note": "上游未声明额度，未知即为 null，不猜每日上限"}
    return {
        "contract_version": CONTRACT_VERSION,
        "status": status,
        "classification_basis": basis,
        "source_id": source_id,
        "platform": platform,
        "items": items,
        "next_cursor": md.get("next_cursor"),
        "has_more": bool(md.get("has_more")) if md.get("has_more") is not None else None,
        "fetched_at": md.get("fetched_at") or datetime.now(timezone.utc).astimezone()
        .isoformat(timespec="seconds"),
        "upstream_code": md.get("upstream_code"),
        "retry_after": md.get("retry_after"),
        "quota": quota,
        "evidence_ref": md.get("evidence_ref") or "",
        "cached": bool(md.get("cached")),
        "degraded": list(md.get("degraded") or []),
    }


def capability_matrix(sources: list) -> dict:
    """来源能力矩阵：已实现 / 已授权 / 已实测接通分开列（PRD §8.1/§8.3）。

    `sources` 为 registry 里 Source 对象或等价 dict。
    """
    out = {}
    for s in sources or []:
        g = (lambda k, d=None: (s.get(k, d) if isinstance(s, dict) else getattr(s, k, d)))
        caps = g("capabilities", {}) or {}
        out[g("source_id")] = {
            "provider": g("provider", ""),
            "enabled": g("enabled", False),
            "implementation_status": g("implementation_status", "DECLARED"),
            "auth_status": g("auth_status", "UNKNOWN"),
            "live_verified": bool(g("live_verified", False)),
            "checked_at": g("checked_at"),
            "capabilities": {k: bool(caps.get(k)) for k in CAPABILITY_KEYS},
            "capability_gaps": [k for k in CAPABILITY_KEYS if not caps.get(k)],
            "notes": g("authorization_notes", ""),
        }
    return out


def unsupported(reason: str, source_id: str = "") -> dict:
    """能力不支持时返回标准信封（不是失败，也不是空集）。"""
    return {"contract_version": CONTRACT_VERSION, "status": UNSUPPORTED,
            "classification_basis": "capability_not_declared", "source_id": source_id,
            "platform": PLATFORM_UNKNOWN, "items": [], "next_cursor": None,
            "has_more": False, "fetched_at": "", "upstream_code": None,
            "retry_after": None, "quota": None, "evidence_ref": "", "cached": False,
            "degraded": [reason]}


# ---------- 单条商品字段契约（PRD §8.1 第二段 / AC13） ----------

ITEM_FIELDS = ("product_key", "platform", "platform_product_id", "title", "product_url",
               "image_urls", "price_raw", "price_low", "price_high", "currency",
               "sales_raw", "monthly_sales", "sales_growth", "video_count",
               "competition_count", "observed_supply_count", "observed_at", "source_id")


def normalize_item(raw: dict, *, source_id: str, platform: str | None = None,
                   observed_at: str | None = None, query: str = "") -> dict:
    """单条商品 → 标准字段。**未知一律 null，不用 0 冒充**。

    红线（历史上踩过）：
    - 「热销商品」这类文本标签不是销量数字 → 保留 `sales_raw`，`monthly_sales=None`；
    - 没拿到视频数/竞品数 → null，不是 0；
    - 搜索返回条数只能叫 `observed_supply_count`（本批观测样本数），
      **不能**当竞争数（AC13）。
    """
    from .identity import canonical_url, normalize_platform, product_key

    title = str(raw.get("title") or raw.get("name") or "").strip()
    url = raw.get("product_url") or raw.get("url") or raw.get("detail_url") or ""
    pid = raw.get("platform_product_id") or raw.get("product_id") or raw.get("item_id") \
        or raw.get("offer_id")
    plat = normalize_platform(platform or raw.get("platform"))
    key, _method = product_key(plat, pid, url)
    imgs = raw.get("image_urls") or raw.get("images") or []
    if isinstance(raw.get("image_url"), str):
        imgs = list(imgs) + [raw["image_url"]]
    imgs = [str(u) for u in imgs if u]

    def _num(v):
        if v in (None, "", "None"):
            return None
        try:
            return float(str(v).replace("¥", "").replace(",", "").strip())
        except (TypeError, ValueError):
            return None

    return {
        "product_key": key,
        "platform": plat,
        "platform_product_id": str(pid) if pid else None,
        "title": title,
        "product_url": canonical_url(url) or (url or None),
        "image_urls": imgs,
        "price_raw": raw.get("price_raw") if raw.get("price_raw") is not None else raw.get("price"),
        "price_low": _num(raw.get("price_low") if raw.get("price_low") is not None
                          else raw.get("price")),
        "price_high": _num(raw.get("price_high")),
        "currency": raw.get("currency"),
        "sales_raw": raw.get("sales_raw") if raw.get("sales_raw") is not None
        else raw.get("sales"),
        # 明确未知：月销量/增长/视频/竞品都不猜
        "monthly_sales": None,
        "sales_growth": None,
        "video_count": None,
        "competition_count": None,
        "observed_supply_count": None,      # 由归一化整页后回填（见 attach_observed_supply）
        "observed_at": observed_at or raw.get("observed_at"),
        "source_id": source_id,
        "query": query,
    }


def attach_observed_supply(items: list) -> list:
    """回填 `observed_supply_count` = 本次搜索观察到的条数（不是全市场供给）。"""
    n = len(items or [])
    for it in (items or []):
        it["observed_supply_count"] = n
        it["observed_supply_scope"] = "THIS_SEARCH_PAGE_SET"
    return items or []
