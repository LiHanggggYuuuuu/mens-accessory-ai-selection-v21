# -*- coding: utf-8 -*-
"""来源适配器（PRD FR-01 §5.1、§15 M2）。

设计：统一 `Adapter.search/detail/probe` 契约；支持两种模式：
  - live：调用**已有且经验证有权使用**的脚本/接口（包一层，避免大改 external 上游）
  - fixture：从脱敏 fixture 目录读取响应——用于契约测试与离线端到端验收

缺凭证的来源返回 AUTH_REQUIRED（**不把缺凭证包装成已接通**）；未配置探针的来源返回
UNSUPPORTED（"适配器已实现，在线验收待完成"）。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass

from . import identity
from .categories import (Registry, STATUS_QUERY_TARGET, STATUS_UNCLASSIFIED,
                         resolve_category)
from .errors import (ACCESS_BLOCKED, AUTH_REQUIRED, EMPTY, INVALID_RESPONSE, NETWORK_ERROR, OK,
                     UNSUPPORTED, SourceResult)
from .normalize import now_iso, parse_money, parse_sales

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE_DIR = os.path.join(BASE_DIR, "tests", "fixtures", "sources")


def _slug(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:12]


@dataclass
class Adapter:
    source_id: str = ""
    platform: str = ""
    fixture_dir: str | None = None
    timeout: int = 30
    credential_env_names: tuple = ()

    # ---- fixture 模式 ----
    def fixture_search(self, query: str, page: int, page_size: int, sort: str | None = None):
        if not self.fixture_dir:
            return None
        key = _slug(f"{query}|{sort or ''}|{page_size}")
        path = os.path.join(self.fixture_dir, self.source_id, f"search__{key}__p{page}.json")
        if not os.path.exists(path):
            return SourceResult(EMPTY, message=f"fixture 无此页: {os.path.basename(path)}")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            code = data.get("code", OK)
            if code != OK:
                return SourceResult(code, message=data.get("message", ""),
                                    http_status=data.get("http_status"),
                                    retry_after=data.get("retry_after"))
            items = data.get("items") or []
            has_next = data.get("has_next_page")
        else:
            items, has_next = data, None
        return SourceResult(OK, items=items, message="fixture",
                            degraded=(["fixture"] if self.fixture_dir else []),
                            raw_ref=f"fixture://{self.source_id}/{os.path.basename(path)}",
                            attempts=1, retry_after=None)

    def missing_credentials(self) -> list:
        return [n for n in self.credential_env_names if not os.environ.get(n)]

    def search(self, query: str, *, page: int = 1, page_size: int = 20,
               sort: str | None = None) -> SourceResult:
        fx = self.fixture_search(query, page, page_size, sort)
        if fx is not None:
            return fx
        return self.live_search(query, page=page, page_size=page_size, sort=sort)

    def live_search(self, query: str, *, page: int = 1, page_size: int = 20,
                    sort: str | None = None) -> SourceResult:
        return SourceResult(UNSUPPORTED, message=f"{self.source_id} 未实现在线搜索")

    def detail(self, product_id: str) -> SourceResult:
        return SourceResult(UNSUPPORTED, message=f"{self.source_id} 不支持详情")

    def probe(self) -> SourceResult:
        return SourceResult(UNSUPPORTED, message="未配置在线探针")


def _run(cmd: list, timeout: int, cwd: str = BASE_DIR) -> SourceResult:
    """运行子进程并把结果转成标准信封（错误分类不混判）。

    **注意**：本函数按「stdout 是 JSON」解析。若脚本把结果写文件、stdout 只打人类可读
    摘要（如 `shopme_fetch.mjs`），必须改用 `_run_to_file`——否则会把
    「OK /path/out.json」当成非法 JSON，误报 INVALID_RESPONSE（实测踩过）。
    """
    if shutil.which(cmd[0]) is None and not os.path.isabs(cmd[0]):
        return SourceResult(UNSUPPORTED, message=f"缺少可执行文件: {cmd[0]}")
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired:
        return SourceResult(NETWORK_ERROR, message=f"超时(>{timeout}s)")
    except OSError as exc:
        return SourceResult(NETWORK_ERROR, message=f"启动失败: {exc}")
    out, err = (proc.stdout or "").strip(), (proc.stderr or "").strip()
    if proc.returncode != 0:
        blob = (err or out)
        low = blob.lower()
        if "401" in blob or "unauthor" in low or "凭证缺失" in blob or "缺 " in blob:
            return SourceResult(AUTH_REQUIRED, message=blob[:300])
        if "403" in blob or "forbidden" in low or "风控" in blob:
            return SourceResult(AUTH_REQUIRED, message=blob[:300])
        if "429" in blob or "rate" in low:
            return SourceResult(NETWORK_ERROR, message=blob[:300])
        return SourceResult(INVALID_RESPONSE, message=blob[:300] or "子进程失败")
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return SourceResult(INVALID_RESPONSE, message=f"输出非 JSON: {out[:200]}")
    items = payload if isinstance(payload, list) else (payload.get("items")
                                                       or payload.get("data") or [])
    return SourceResult(OK, items=items, message="")


def _unwrap_items(payload):
    """从脚本输出中取出**商品条目列表**（只按已核实的真实结构解包，不靠猜）。

    已核实的包装结构（2026-10-11 真实响应，原始文件见 data/batches/*/raw/）：
    - 裸列表 [item, ...]
    - {"items": [...]} / {"data": [...]} / {"products": [...]}
    - shopme_fetch.mjs：**两层包装** dict.data = [wrapper]，
      wrapper = {"keyword","total","count","products":[...]} —— 必须逐层剥，
      只剥一层会把包装 dict 当成 1 个商品 → rec=1 / NO_IDENTITY（实测踩过）。
    最多剥 3 层，防意外自嵌套死循环。
    """
    for _ in range(3):
        if isinstance(payload, list):
            if any(isinstance(el, dict) and isinstance(el.get("products"), list)
                   for el in payload):
                flat = []
                for el in payload:
                    if isinstance(el, dict) and isinstance(el.get("products"), list):
                        flat.extend(el["products"])
                    else:
                        flat.append(el)
                payload = flat
                continue
            return payload
        if isinstance(payload, dict):
            nxt = payload.get("items") or payload.get("data") or payload.get("products")
            if isinstance(nxt, (list, dict)) and nxt:
                payload = nxt
                continue
            return []
        return []
    return payload if isinstance(payload, list) else []


def _run_to_file(cmd: list, timeout: int, out_path: str,
                 cwd: str = BASE_DIR) -> SourceResult:
    """运行子进程并**从输出文件**读结果（stdout 只用于判断成败）。

    适用于把 JSON 落盘、stdout 打摘要的脚本。退出码非 0 时按错误分类，
    并带上 stdout/stderr 以便定位。
    """
    if shutil.which(cmd[0]) is None and not os.path.isabs(cmd[0]):
        return SourceResult(UNSUPPORTED, message=f"缺少可执行文件: {cmd[0]}")
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired:
        return SourceResult(NETWORK_ERROR, message=f"超时(>{timeout}s)")
    except OSError as exc:
        return SourceResult(NETWORK_ERROR, message=f"启动失败: {exc}")
    stdout, stderr = (proc.stdout or "").strip(), (proc.stderr or "").strip()
    blob = f"{stderr}\n{stdout}".strip()
    low = blob.lower()
    if proc.returncode != 0:
        if "401" in blob or "unauthor" in low or "凭证缺失" in blob:
            return SourceResult(AUTH_REQUIRED, message=blob[:300])
        if "403" in blob or "forbidden" in low or "风控" in blob:
            return SourceResult(AUTH_REQUIRED, message=blob[:300])
        if "429" in blob or "rate limit" in low:
            return SourceResult(NETWORK_ERROR, message=blob[:300])
        return SourceResult(INVALID_RESPONSE, message=blob[:300] or "子进程失败")
    if not os.path.exists(out_path):
        return SourceResult(INVALID_RESPONSE,
                            message=f"脚本未产出文件（stdout: {stdout[:150]}）")
    try:
        with open(out_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        return SourceResult(INVALID_RESPONSE, message=f"输出文件不可解析: {exc}")
    items = _unwrap_items(payload)
    # 脚本把请求级错误记在 _errors 里（如风控/网络），条目为空时必须带出来，
    # 否则「脚本自己抓失败」会被读成「平台没有货」（实测踩过）。
    note = stdout[:150]
    if isinstance(payload, dict) and payload.get("_errors"):
        note = (note + " | " + "; ".join(str(e) for e in payload["_errors"][:3]))[:300]
        if not items:
            return SourceResult(NETWORK_ERROR, message=f"脚本请求失败: {note}")
    if not items:
        return SourceResult(EMPTY, message=note or "脚本输出条目为空")
    return SourceResult(OK, items=items, message=note)


class ShopmeAdapter(Adapter):
    """Shopme（免鉴权降级通道）。能力缺口：无详情、无 SKU、销量恒 0、无平台过滤。"""

    def __init__(self, **kw):
        super().__init__(source_id="shopme", platform="taobao", **kw)
        self.credential_env_names = ("SHOPME_API_KEY",)
        # 实测降级通道单次请求 15s+（MCP 探测 + 降级重试），30s 会误报超时（LIVE_T34 实测）
        self.timeout = max(int(self.timeout or 0), 60)

    def live_search(self, query, *, page=1, page_size=20, sort=None):
        script = os.path.join(BASE_DIR, "scripts", "shopme_fetch.mjs")
        if not os.path.exists(script):
            return SourceResult(UNSUPPORTED, message="scripts/shopme_fetch.mjs 不存在")
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "out.json")
            # 降级通道一次可翻多页；为拿到第 N 页，请求 pages=N 再按页切片
            cmd = ["node", script, "search", "--keyword", query,
                   "--pages", str(max(1, page)), "--limit", str(page_size),
                   "--out", out, "--channel", "auto"]
            res = _run_to_file(cmd, self.timeout, out)
            if not res.is_ok:
                return res
            with open(out, "r", encoding="utf-8") as f:
                data = json.load(f)
        # 实测输出是两层包装 dict.data = [wrapper]，wrapper.products 才是商品；
        # 每个 wrapper 对应一页（--pages N 时有 N 个）：优先按页取，避免跨页错位
        wrappers = data.get("data") if isinstance(data, dict) else data
        if (isinstance(wrappers, list) and wrappers
                and isinstance(wrappers[0], dict)
                and isinstance(wrappers[0].get("products"), list)):
            idx = min(max(1, page), len(wrappers)) - 1
            wrapper = wrappers[idx]
            items = list(wrapper.get("products") or [])
            meta = f"shopme 降级通道 total={wrapper.get('total')} count={wrapper.get('count')}"
        else:
            items = _unwrap_items(data)
            meta = "shopme 降级通道"
        for it in items:
            if isinstance(it, dict):
                # 免鉴权降级通道实测销量恒为 0（占位值，见注册表 authorization_notes）。
                # 显式标记让下游按「无销量数据」处理，绝不冒充真实销量。
                it.setdefault("sales_placeholder", True)
        return SourceResult(OK, items=items, message=meta,
                            degraded=["无详情", "无 SKU", "销量恒为 0", "无 platform 过滤"])

    def probe(self):
        script = os.path.join(BASE_DIR, "scripts", "shopme_fetch.mjs")
        if not os.path.exists(script):
            return SourceResult(UNSUPPORTED, message="scripts/shopme_fetch.mjs 不存在")
        return _run(["node", script, "probe"], self.timeout)


class UnionAdapter(Adapter):
    """淘宝联盟/京东联盟/多多进宝（推广者身份）。"""

    def __init__(self, platform: str, **kw):
        sid = {"taobao": "taobao_union", "jd": "jd_union", "pdd": "pdd_union"}[platform]
        super().__init__(source_id=sid, platform=platform, **kw)
        self.credential_env_names = {
            "taobao": ("TAOBAO_APPKEY", "TAOBAO_SECRET", "TAOBAO_ADZONE_ID"),
            "jd": ("JD_APPKEY", "JD_SECRET"),
            "pdd": ("PDD_CLIENT_ID", "PDD_CLIENT_SECRET", "PDD_PID"),
        }[platform]

    def live_search(self, query, *, page=1, page_size=20, sort=None):
        miss = self.missing_credentials()
        if miss:
            return SourceResult(AUTH_REQUIRED,
                                message=f"凭证缺失: {', '.join(miss)}（未接通，适配器已实现）")
        script = os.path.join(BASE_DIR, "skills", "union-search", "scripts", "union_search.py")
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "out.json")
            cmd = [sys.executable, script, "search", "--platform", self.platform,
                   "--keyword", query, "--limit", str(page_size), "--page", str(page),
                   "--output", out]
            return _run_to_file(cmd, self.timeout, out)


class Alibaba1688Adapter(Adapter):
    """1688 官方开源项目（搜索/详情/货源/趋势）。"""

    def __init__(self, **kw):
        super().__init__(source_id="alibaba_1688", platform="1688", **kw)
        self.credential_env_names = ("ALI1688_AK",)

    def live_search(self, query, *, page=1, page_size=20, sort=None):
        miss = self.missing_credentials()
        if miss:
            return SourceResult(AUTH_REQUIRED, message=f"凭证缺失: {', '.join(miss)}（未接通）")
        script = os.path.join(BASE_DIR, "skills", "pricing-analyzer", "scripts", "source_1688.py")
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "out.json")
            cmd = [sys.executable, script, "--category", query, "--limit", str(page_size),
                   "--output", out]
            res = _run_to_file(cmd, self.timeout, out)
            return SourceResult(res.code, items=res.items, message=res.message or "1688 货源",
                                degraded=res.degraded) if res.is_ok else res


def _probe_yiwugo_search() -> SourceResult:
    """义乌购在线探针：发 1 次真实关键词搜索，验证结构而非只看首页 200。"""
    from . import yiwugo
    try:
        res = yiwugo.search(yiwugo.new_session(), "戒指", pages=1, page_size=1, interval=0)
    except yiwugo.YiwugoError as exc:
        code = {yiwugo.ERR_BLOCKED: ACCESS_BLOCKED,
                yiwugo.ERR_NETWORK: NETWORK_ERROR}.get(exc.code, INVALID_RESPONSE)
        return SourceResult(code, message=exc.message, http_status=exc.http_status)
    if not res["items"]:
        return SourceResult(EMPTY, message="搜索接口可用但未返回商品")
    it = res["items"][0]
    return SourceResult(OK, message=(f"商品级搜索 OK：{it.get('product_id')} "
                                     f"{str(it.get('title'))[:20]} 图片={bool(it.get('image_url'))}"))


class YiwugoAdapter(Adapter):
    """义乌购商品级来源（V2.1，2026-10-19 在线实测）。

    走站内关键词搜索：支持真实分页（cpage）、单品身份（商品 id）、主图、报价区间、
    起订量与店铺。**销量计数时间窗未知**，因此 sales_metric 仍为 False；
    可售状态由详情接口的 sellflag/canshow/stock 判定，本适配器只做搜索。
    """

    def __init__(self, **kw):
        super().__init__(source_id="yiwugo", platform="yiwugo", **kw)
        self.credential_env_names = ()

    def live_search(self, query, *, page=1, page_size=20, sort=None):
        script = os.path.join(BASE_DIR, "skills", "pricing-analyzer", "scripts", "source_yiwugo.py")
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "out.json")
            # page 必须传给脚本：旧实现外层分页无效，多次调用会重复抓第 1 页
            cmd = [sys.executable, script, "--mode", "products", "--keyword", query,
                   "--page", str(max(1, int(page or 1))), "--pages", "1",
                   "--page-size", str(max(1, int(page_size or 20))),
                   "--sort", str(sort or "0"), "--interval", "0", "--output", out]
            res = _run_to_file(cmd, self.timeout, out)
            if not res.is_ok:
                return res
            items = []
            for it in res.items:
                if not isinstance(it, dict):
                    continue
                it = dict(it)
                if it.get("price") is not None:
                    it["price"] = str(it["price"])
                # 统一字段别名，交给 items_to_observations 按真实字段解析
                it.setdefault("product_id", it.get("product_id"))
                it.setdefault("image_url", it.get("image_url"))
                items.append(it)
            return SourceResult(OK, items=items, message=res.message or "义乌购商品级搜索",
                                degraded=["销量时间窗未知"])

    def detail(self, product_id: str) -> SourceResult:
        """商品详情：SKU 价格/库存、规格属性、可售字段（不发子进程，直接复用 v2.yiwugo）。"""
        from . import yiwugo
        try:
            rec = yiwugo.detail(yiwugo.new_session(), product_id)
        except yiwugo.YiwugoError as exc:
            code = {yiwugo.ERR_BLOCKED: ACCESS_BLOCKED,
                    yiwugo.ERR_NETWORK: NETWORK_ERROR}.get(exc.code, INVALID_RESPONSE)
            return SourceResult(code, message=exc.message, http_status=exc.http_status)
        return SourceResult(OK, items=[rec], message="义乌购详情",
                            degraded=["销量时间窗未知"])

    def probe(self) -> SourceResult:
        return _probe_yiwugo_search()


class ContentSearchAdapter(Adapter):
    """内容搜索/授权导出：只输出证据条目，不伪造视频总量或总体好评率。"""

    def __init__(self, export_path: str | None = None, **kw):
        super().__init__(source_id="content_search", platform="", **kw)
        self.export_path = export_path

    def live_search(self, query, *, page=1, page_size=20, sort=None):
        if not self.export_path or not os.path.exists(self.export_path):
            return SourceResult(UNSUPPORTED,
                                message="无导入的内容导出文件；内容证据需授权导出或工具实际可调用")
        with open(self.export_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data if isinstance(data, list) else (data.get("items") or [])
        return SourceResult(OK, items=items, message="授权导出")


def adapter_for(source_id: str, **kw) -> Adapter:
    if source_id == "shopme":
        return ShopmeAdapter(**kw)
    if source_id == "taobao_union":
        return UnionAdapter("taobao", **kw)
    if source_id == "jd_union":
        return UnionAdapter("jd", **kw)
    if source_id == "pdd_union":
        return UnionAdapter("pdd", **kw)
    if source_id == "alibaba_1688":
        return Alibaba1688Adapter(**kw)
    if source_id == "yiwugo":
        return YiwugoAdapter(**kw)
    if source_id == "content_search":
        return ContentSearchAdapter(**kw)
    return Adapter(source_id=source_id, **kw)


def items_to_observations(items: list, *, source_id: str, batch_id: str, reg: Registry,
                          default_platform: str = "", raw_ref: str = "",
                          default_subcategory_id: str | None = None) -> list:
    """原始条目 → 标准商品观察（含分类解析与数值解析）。

    字段别名以**真实响应**为准（2026-10-11 shopme 实测：
    product_id/name/url/image/price/sales_count，原始文件见 data/batches/*/raw/shopme/）。

    default_subcategory_id：搜索任务的**目标小类**。来源没声明品类时按它暂归
    （STATUS_QUERY_TARGET）——否则搜「耳夹」回来 20 件真耳夹会因为来源给不出
    品类字段而全挂 UNCLASSIFIED，深度统计恒 0，造成覆盖误判（实测踩过）。
    """
    obs = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("product_name") or it.get("title") or it.get("name")
                    or it.get("original_name") or "").strip()
        platform = it.get("platform") or it.get("source_platform") or default_platform
        pid = (it.get("platform_product_id") or it.get("product_id")
               or it.get("num_iid") or it.get("goods_id"))
        url = it.get("product_url") or it.get("url")
        plat = identity.normalize_platform(platform)
        key, method = identity.product_key(plat, pid, url)
        if key is None and not title:
            continue
        cat = it.get("category")
        if isinstance(cat, dict):
            # shopme 实测 category 是对象 {key,name,name_zh,confidence,reasoning}；
            # 分类失败（confidence=0）时 name_zh 可能是兜底词，如实透传给解析器判级
            cat = cat.get("name_zh") or cat.get("name") or cat.get("key") or ""
        cat_text = cat or it.get("category_name") or ""
        res = resolve_category(str(cat_text), reg) if cat_text else None
        # 小类归属：优先来源声明；来源没给（或没解析出）→ 按任务目标暂归并显式标记
        if res and res.subcategory_id:
            primary_sub, cls_status, cls_src = res.subcategory_id, res.status, "source"
        elif default_subcategory_id:
            primary_sub, cls_status, cls_src = default_subcategory_id, STATUS_QUERY_TARGET, "query_target"
        else:
            primary_sub, cls_status, cls_src = None, STATUS_UNCLASSIFIED, "none"
        sales_raw = it.get("sales_raw") if it.get("sales_raw") is not None else it.get("sales_volume")
        price = parse_money(it.get("price"))
        sales = parse_sales(sales_raw, zero_is_placeholder=bool(it.get("sales_placeholder")))
        imgs = []
        if it.get("image_url") or it.get("image"):
            imgs = [str(it.get("image_url") or it.get("image"))]
        if isinstance(it.get("image_urls"), list):
            imgs = [str(u) for u in it["image_urls"]]
        obs.append(identity.Observation(
            source_id=source_id, platform=plat,
            platform_product_id=str(pid) if pid not in (None, "") else None,
            product_url=str(url) if url else None, title=title,
            price_raw=str(it.get("price") if it.get("price") is not None else ""),
            sales_raw=str(sales_raw) if sales_raw is not None else "",
            image_urls=imgs,
            primary_subcategory_id=primary_sub,
            classification_status=cls_status,
            observed_at=now_iso(), batch_id=batch_id, raw_ref=raw_ref,
            extras={"identity_method": method,
                    "classification_source": cls_src,
                    "shop_name": it.get("shop_name") or "",
                    # 商品级报价区间/起订量/规格：缺失保留 None，不补默认值
                    "price_high_reported": (str(it.get("price_high"))
                                            if it.get("price_high") is not None else None),
                    "moq": it.get("start_num"),
                    "spec": it.get("spec"),
                    "material": it.get("material"),
                    "sell_counts": it.get("sell_counts"),
                    "sell_counts_window": it.get("sell_counts_window") or "UNKNOWN",
                    "sales_status": sales.status, "sales_missing_reason": sales.reason,
                    "sales_metric_window": it.get("sales_metric_window") or "UNKNOWN",
                    "price_status": price.status,
                    "price_low": str(price.low) if price.low is not None else None,
                    "price_high": str(price.high) if price.high is not None else None,
                    "questionnaire_window": it.get("metric_window")}))
    return obs
