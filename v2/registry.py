# -*- coding: utf-8 -*-
"""数据源注册表与能力体检（PRD FR-01 §5.1/§5.2）。

- 每个来源记录：source_id、provider、enabled、roles、supported_platforms、
  credential_env_names（仅变量名）、capabilities、rate_limit、timeout_seconds、
  authorization_notes、adapter_version。
- 能力项**不得**把「不知道是否支持」写成 true。
- `check`（离线）只检验配置存在与格式；`check --live` 才发少量请求验证权限/结构/能力。
- 体检结果附时间、适配器版本与脱敏错误；默认有效期 24 小时，过期显示 STALE。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field

from .errors import (ACCESS_BLOCKED, AUTH_REQUIRED, EMPTY, INVALID_RESPONSE,
                     NETWORK_ERROR, OK, RATE_LIMITED, UNSUPPORTED, SourceResult,
                     classify_http_status)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REGISTRY_PATH = os.path.join(BASE_DIR, "data", "source_registry.json")
PROBE_CACHE_PATH = os.path.join(BASE_DIR, "data", "source_health.json")
PROBE_VALID_SECONDS = 24 * 3600

# 能力项键名
# product_discovery：该来源的搜索结果能否**直接产出候选商品**（有平台商品 ID/商品链接），
#   从而进入「分组 → 评分」链路。与 keyword_search 分开是因为实测存在
#   「有关键词搜索能力、但结果只是货源报价/内容条目」的来源（如义乌购），
#   把它们排进商品发现任务会稳定产出 0 候选并白耗请求预算（2026-10-11 实测）。
CAP_KEYS = ("keyword_search", "pagination", "sort_options", "platform_filter", "detail",
            "images", "sku", "sales_metric", "reviews", "sourcing_quote", "product_discovery")

ROLE_SEARCH = "search"
ROLE_DETAIL = "detail"
ROLE_SOURCING = "sourcing"
ROLE_TREND = "trend"
ROLE_CONTENT = "content"
ROLE_IMPORT = "import"


def _caps(**kw) -> dict:
    """未显式声明的能力一律 False（不得把「不知道」写成 true）。"""
    out = {k: False for k in CAP_KEYS}
    out.update({k: v for k, v in kw.items() if k in CAP_KEYS})
    return out


# ---- 来源定义（PRD §5.1）----
SOURCE_DEFS = [
    {
        "source_id": "manual_import",
        "provider": "授权文件导入（JSON/CSV）",
        "enabled": True,
        "roles": [ROLE_IMPORT, ROLE_SEARCH],
        "supported_platforms": ["*"],
        "credential_env_names": [],
        "capabilities": _caps(keyword_search=False, images=True, sales_metric=False,
                              product_discovery=True),
        "rate_limit": "unlimited(local)",
        "timeout_seconds": 5,
        "authorization_notes": "用户有权使用的数据及来源说明；首要实现，可独立完成离线闭环",
        "adapter_version": "v2.0",
        "live_probe": None,
        "implementation_status": "IMPLEMENTED",
        "auth_status": "LOCAL_OK",
        "live_verified": True,
        "auth_note": "本地文件导入，无需外部授权；由测试与真实批次验证",
    },
    {
        "source_id": "shopme",
        "provider": "Shopme（cn-ecommerce-search 后端 api.shopmeagent.com）",
        "enabled": True,
        "roles": [ROLE_SEARCH],
        "supported_platforms": ["taobao"],
        "credential_env_names": ["SHOPME_API_KEY"],
        "capabilities": _caps(keyword_search=True, pagination=True, sort_options=True,
                              platform_filter=False, detail=False, images=True,
                              sku=False, sales_metric=False, reviews=False,
                              product_discovery=True),
        "rate_limit": "未声明（建议 <=30 req/min）",
        "timeout_seconds": 30,
        "authorization_notes": ("官方 /mcp/goods/* 需 API key（401）；免鉴权降级通道 "
                                "/api/search/hybrid 与 /api/search/simple 可用但能力受限："
                                "无详情、无 SKU、销量恒为 0、无 platform 过滤"),
        "adapter_version": "v2.0",
        "live_probe": {"kind": "node_script", "script": "scripts/shopme_fetch.mjs",
                       "args": ["probe"], "timeout": 60},
        "credentials_required": False,
        "implementation_status": "IMPLEMENTED",
        "auth_status": "AUTH_REQUIRED",
        "live_verified": False,
        "auth_note": ("API 申请邮件已于 2026-10-19 发出（navi@shopmeagent.com），等待官方回复；"
                      "官方 /mcp/goods/* 需 API key，未取得前标 AUTH_REQUIRED，不重试、不探测替代入口"),
    },
    {
        "source_id": "alibaba_1688",
        "provider": "1688 官方开源项目（1688-shopkeeper）",
        "enabled": False,
        "roles": [ROLE_SEARCH, ROLE_DETAIL, ROLE_SOURCING, ROLE_TREND],
        "supported_platforms": ["1688"],
        "credential_env_names": ["ALI1688_AK"],
        "capabilities": _caps(keyword_search=True, pagination=True, detail=True, images=True,
                              sku=True, sourcing_quote=True, sales_metric=True,
                              product_discovery=True),
        "rate_limit": "未声明",
        "timeout_seconds": 30,
        "authorization_notes": "需 AK 与所需能力的小样本测试通过后方可激活；本次未配置凭证",
        "adapter_version": "v2.0",
        "live_probe": {"kind": "http", "url": "https://openapi.1688.com/", "method": "GET"},
        "implementation_status": "IMPLEMENTED",
        "auth_status": "LOCAL_OK",
        "live_verified": True,
        "auth_note": ("货源搜索 CLI 已实测可用（2026-10-19 共 26 次查询，返回价格/销量/好评率/类目）；"
                      "能力缺口：无图片、无分页参数；商品发现角色保持关闭"),
    },
    {
        "source_id": "taobao_union",
        "implementation_status": "DECLARED",
        "auth_status": "AUTH_REQUIRED",
        "live_verified": False,
        "auth_note": "需联盟凭证与真实响应验证；未接通前不计入跨平台覆盖",
        "provider": "淘宝联盟（推广者物料搜索）",
        "enabled": False,
        "roles": [ROLE_SEARCH],
        "supported_platforms": ["taobao"],
        "credential_env_names": ["TAOBAO_APPKEY", "TAOBAO_SECRET", "TAOBAO_ADZONE_ID"],
        "capabilities": _caps(keyword_search=True, pagination=True, sort_options=True,
                              images=True, sales_metric=True, product_discovery=True),
        "rate_limit": "按联盟配额",
        "timeout_seconds": 30,
        "authorization_notes": "推广商品范围，非全站商品/销量查询；凭证与接口权限实测通过后方可激活",
        "adapter_version": "v2.0",
        "live_probe": None,
    },
    {
        "source_id": "jd_union",
        "implementation_status": "DECLARED",
        "auth_status": "AUTH_REQUIRED",
        "live_verified": False,
        "auth_note": "需联盟凭证与真实响应验证；未接通前不计入跨平台覆盖",
        "provider": "京东联盟（JD Union）",
        "enabled": False,
        "roles": [ROLE_SEARCH],
        "supported_platforms": ["jd"],
        "credential_env_names": ["JD_APPKEY", "JD_SECRET", "JD_SITE_ID"],
        "capabilities": _caps(keyword_search=True, pagination=True, sort_options=True,
                              images=True, sales_metric=True, product_discovery=True),
        "rate_limit": "按联盟配额",
        "timeout_seconds": 30,
        "authorization_notes": "基于真实响应验证结构；不能只靠字段猜测解析",
        "adapter_version": "v2.0",
        "live_probe": None,
    },
    {
        "source_id": "pdd_union",
        "implementation_status": "DECLARED",
        "auth_status": "AUTH_REQUIRED",
        "live_verified": False,
        "auth_note": "需联盟凭证与真实响应验证；未接通前不计入跨平台覆盖",
        "provider": "多多进宝（拼多多联盟）",
        "enabled": False,
        "roles": [ROLE_SEARCH],
        "supported_platforms": ["pdd"],
        "credential_env_names": ["PDD_CLIENT_ID", "PDD_CLIENT_SECRET"],
        "capabilities": _caps(keyword_search=True, pagination=True, sort_options=True,
                              images=True, sales_metric=True, product_discovery=True),
        "rate_limit": "按联盟配额",
        "timeout_seconds": 30,
        "authorization_notes": "需分转元、模糊销量、ID 与 URL 分离、分页",
        "adapter_version": "v2.0",
        "live_probe": None,
    },
    {
        "source_id": "yiwugo",
        "provider": "义乌购",
        "enabled": True,
        "roles": [ROLE_SOURCING, ROLE_SEARCH],
        "supported_platforms": ["yiwugo"],
        "credential_env_names": [],
        # product_discovery=False：实测（2026-10-11 真实响应，见
        # docs/v2/evidence/LIVE_T34_attempt1_raw/yiwugo/）义乌购返回的是
        # {category, sourcing_cost, source_shop, offer_url} —— 只有货源报价，没有单品身份。
        # 它仍保留 keyword_search=True（确实能按关键词搜货源），但**不参与商品发现**，
        # 只作为 ROLE_SOURCING 供利润维的品类参考报价（PRD FR-04 §8.3）。
        "capabilities": _caps(keyword_search=True, pagination=True, images=True,
                              sourcing_quote=True, product_discovery=False),
        "rate_limit": "未声明（建议尊重 robots）",
        "timeout_seconds": 30,
        "authorization_notes": ("需校验访问方式、响应、货币单位、图片与链接；体检通过后启用。"
                               "实测：仅返回货源报价（CATEGORY_REFERENCE 级），不产出候选商品"),
        "implementation_status": "PARTIAL",
        "auth_status": "LOCAL_OK",
        "live_verified": False,
        "auth_note": "免鉴权可访问，但只返回品类参考报价；不具备商品发现能力",
        "adapter_version": "v2.0",
        "live_probe": {"kind": "http", "url": "https://www.yiwugo.com/", "method": "GET"},
    },
    {
        "source_id": "content_search",
        "provider": "内容搜索 / 授权导出（WebSearch、MediaCrawler 导出）",
        "enabled": False,
        "roles": [ROLE_TREND, ROLE_CONTENT],
        "supported_platforms": ["*"],
        "credential_env_names": [],
        # product_discovery=False：只产出趋势/内容/口碑**证据条目**，不是候选商品来源。
        "capabilities": _caps(keyword_search=True, reviews=True, product_discovery=False),
        "rate_limit": "未声明",
        "timeout_seconds": 30,
        "authorization_notes": ("输出证据条目，不伪造商品视频总量或总体好评率；"
                                "工具在当前环境实际可调用或提供导出文件"),
        "adapter_version": "v2.0",
        "live_probe": None,
    },
]


@dataclass
class Source:
    source_id: str
    provider: str
    enabled: bool
    roles: list
    supported_platforms: list
    credential_env_names: list
    capabilities: dict
    rate_limit: str = ""
    timeout_seconds: int = 30
    authorization_notes: str = ""
    adapter_version: str = "v2.0"
    live_probe: dict | None = None
    # 是否**必须**有凭证才能在线体检。免鉴权来源（如 Shopme 的降级通道、义乌购）
    # 缺 Key 也应照常探针；只有真正需要授权的来源才在体检阶段直接判 AUTH_REQUIRED。
    credentials_required: bool = True
    # V2.1：把「已实现」「已授权」「已实测接通」拆成三个独立字段（PRD §8.1/§8.3）。
    # 代码写完 != 有授权 != 在线验证过；只用一个 COMPLETED 会把三件事混成一件。
    implementation_status: str = "DECLARED"   # DECLARED / IMPLEMENTED / PARTIAL
    auth_status: str = "UNKNOWN"              # AUTHORIZED / AUTH_REQUIRED / LOCAL_OK / UNKNOWN
    live_verified: bool = False
    checked_at: str | None = None
    auth_note: str = ""

    def has_credentials(self) -> bool:
        if not self.credential_env_names:
            return True
        return all(os.environ.get(n) for n in self.credential_env_names)

    def missing_credentials(self) -> list:
        return [n for n in self.credential_env_names if not os.environ.get(n)]

    def supports(self, capability: str) -> bool:
        return bool(self.capabilities.get(capability))

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("live_probe", None)
        return d


def load_sources(path: str = REGISTRY_PATH) -> list:
    """加载注册表；文件不存在时由内置定义生成。

    若磁盘上的注册表与代码里的 `SOURCE_DEFS` 不同步（少能力项/少来源），
    **直接报错而不是静默降级**：能力项缺失会让 `capabilities.get(k)` 变 None，
    来源就会被悄悄排除出计划——这正是本项目踩过的「静默丢来源 / 静默丢任务」同类 bug。
    修法：调用 `write_registry()` 重新生成。
    """
    if not os.path.exists(path):
        return [Source(**d) for d in SOURCE_DEFS]
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    rows = data["sources"]
    builtin = {d["source_id"]: d for d in SOURCE_DEFS}
    problems = []
    for r in rows:
        sid = r.get("source_id")
        d = builtin.get(sid)
        if d is None:
            problems.append(f"磁盘有未知来源 {sid!r}（代码 SOURCE_DEFS 里没有）")
            continue
        miss = [k for k in CAP_KEYS if k not in (r.get("capabilities") or {})]
        if miss:
            problems.append(f"{sid} 缺能力项 {miss}")
        if list(r.get("roles") or []) != list(d.get("roles") or []):
            problems.append(f"{sid} roles 与代码定义不一致"
                            f"（磁盘 {r.get('roles')} / 代码 {d.get('roles')}）")
    missing_src = [sid for sid in builtin if sid not in {r.get("source_id") for r in rows}]
    if missing_src:
        problems.append(f"磁盘注册表缺少来源 {missing_src}")
    if problems:
        raise RuntimeError(
            "数据源注册表与代码定义不同步（继续跑会静默丢来源）："
            + "；".join(problems[:5])
            + f"。请执行 write_registry() 重新生成 {path}")
    return [Source(**{**s, "live_probe": s.get("live_probe")}) for s in rows]


def write_registry(path: str = REGISTRY_PATH) -> list:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"schema_version": "2.0", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                   "sources": SOURCE_DEFS}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return load_sources(path)


def get_source(source_id: str, sources: list | None = None) -> Source | None:
    for s in (sources or load_sources()):
        if s.source_id == source_id:
            return s
    return None


def enabled_search_sources(platform: str | None = None, sources: list | None = None) -> list:
    """可参与搜索的启用来源（按注册表顺序）。"""
    out = []
    for s in (sources or load_sources()):
        if not s.enabled:
            continue
        if ROLE_SEARCH not in s.roles:
            continue
        if platform and platform not in s.supported_platforms and "*" not in s.supported_platforms:
            continue
        out.append(s)
    return out


# ---------------- 体检 ----------------

def check_offline(sources: list | None = None) -> dict:
    """离线体检：只检验配置存在与格式，不发请求。"""
    rows = []
    for s in (sources or load_sources()):
        problems = []
        if not s.source_id or not s.provider:
            problems.append("缺少 source_id/provider")
        for k in CAP_KEYS:
            if k not in s.capabilities:
                problems.append(f"能力项缺失: {k}")
            elif not isinstance(s.capabilities[k], bool):
                problems.append(f"能力项非布尔: {k}")
        if s.timeout_seconds is None or s.timeout_seconds <= 0 or s.timeout_seconds > 600:
            problems.append("timeout_seconds 非法")
        for n in s.credential_env_names:
            if not isinstance(n, str) or not n.isupper():
                problems.append(f"凭证变量名格式异常: {n}")
        rows.append({
            "source_id": s.source_id, "enabled": s.enabled, "ok": not problems,
            "problems": problems,
            "has_credentials": s.has_credentials(),
            "missing_credentials": s.missing_credentials(),
            "capabilities": dict(s.capabilities),
            "roles": list(s.roles),
            "supported_platforms": list(s.supported_platforms),
            "adapter_version": s.adapter_version,
            "authorization_notes": s.authorization_notes,
        })
    return {"mode": "offline", "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "sources": rows}


def _probe_http(url: str, timeout: int) -> SourceResult:
    req = urllib.request.Request(url, method="GET",
                                 headers={"User-Agent": "Mozilla/5.0 (compatible; selection-v2)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.getcode()
            return SourceResult(OK if code < 400 else classify_http_status(code),
                                http_status=code, message=f"HTTP {code}")
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:  # noqa: BLE001
            pass
        return SourceResult(classify_http_status(exc.code), http_status=exc.code,
                            message=f"HTTP {exc.code} {exc.reason}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return SourceResult(NETWORK_ERROR, message=f"{type(exc).__name__}: {exc}"[:200])


def _probe_node(script: str, args: list, timeout: int) -> SourceResult:
    node = shutil.which("node")
    if not node:
        return SourceResult(UNSUPPORTED, message="未找到 node，无法执行该来源探针")
    path = os.path.join(BASE_DIR, script)
    if not os.path.exists(path):
        return SourceResult(UNSUPPORTED, message=f"探针脚本不存在: {script}")
    try:
        proc = subprocess.run([node, path] + list(args), cwd=BASE_DIR, capture_output=True,
                              text=True, encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired:
        return SourceResult(NETWORK_ERROR, message=f"探针超时(>{timeout}s)")
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return SourceResult(NETWORK_ERROR, message=(err or out)[:200] or "node 探针失败")
    # 脱敏：只保留状态字段
    digest = out[:400]
    code = OK
    if '"status": "ERROR"' in out or '"status":"ERROR"' in out:
        code = INVALID_RESPONSE
    return SourceResult(code, message=digest)


def check_live(source_id: str, *, timeout: int | None = None) -> SourceResult:
    """在线体检：发少量请求验证权限/结构/能力。

    只有**必须**凭证的来源才在缺凭证时直接判 AUTH_REQUIRED；
    免鉴权来源（Shopme 降级通道 / 义乌购）缺 Key 也照常探针——否则会把
    「实际可用」误报成「未接通」。
    """
    src = get_source(source_id)
    if src is None:
        return SourceResult(UNSUPPORTED, message=f"未知来源: {source_id}")
    if getattr(src, "credentials_required", True) and not src.has_credentials():
        return SourceResult(AUTH_REQUIRED,
                            message=f"缺少凭证变量: {', '.join(src.missing_credentials())}（未接通）")
    probe = src.live_probe
    if not probe:
        return SourceResult(UNSUPPORTED,
                            message="该来源未配置在线探针；适配器已实现，在线验收待完成")
    t = timeout or probe.get("timeout") or src.timeout_seconds
    if probe.get("kind") == "http":
        return _probe_http(probe["url"], t)
    if probe.get("kind") == "node_script":
        return _probe_node(probe["script"], probe.get("args", []), t)
    return SourceResult(UNSUPPORTED, message=f"未知探针类型: {probe.get('kind')}")


def load_health_cache(path: str = PROBE_CACHE_PATH, *, now: float | None = None) -> dict:
    """读取体检缓存；超过 24 小时标记 STALE（不继续显示永久可用）。"""
    if not os.path.exists(path):
        return {"sources": {}, "stale": True, "reason": "NO_CACHE"}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    now = now or time.time()
    stale = (now - float(data.get("checked_epoch", 0))) > PROBE_VALID_SECONDS
    data["stale"] = stale
    if stale:
        data["reason"] = "STALE"
    return data


def save_health_cache(results: dict, path: str = PROBE_CACHE_PATH) -> dict:
    payload = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "checked_epoch": time.time(), "sources": results}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return payload


def run_check(live: bool = False, source_id: str | None = None, *, save: bool = True) -> dict:
    """执行体检：offline 或 live（可指定单一来源）。"""
    if not live:
        return check_offline()
    sources = [get_source(source_id)] if source_id else load_sources()
    results = {}
    for s in sources:
        if s is None:
            continue
        res = check_live(s.source_id)
        results[s.source_id] = {"code": res.code, "message": res.message,
                                "http_status": res.http_status,
                                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                "adapter_version": s.adapter_version}
    out = {"mode": "live", "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "sources": results}
    if save:
        save_health_cache(results)
    return out
