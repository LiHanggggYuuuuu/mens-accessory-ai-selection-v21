# -*- coding: utf-8 -*-
"""M3 补漏与补证据（PRD FR-04 §8）：链接核验、视觉评估、货源报价入库。

三条链路共用同一纪律：

1. **只写观测到的证据，缺失照实标记**——不补默认分、不把「未核验」写成 VALID、
   不把品类参考价当商品级利润。
2. **可离线契约测试**——linker / 视觉评估器 / 报价文件均可注入；
   未注入且未开 `live` 时，一切如实记为「未核验 / 未评估」，绝不静默省略。
3. **结果双写**——同时落 `v2_evidence`（可追溯、带时点与来源）与返回 map
   （直接喂给 `batch.analyze()`），避免报告与证据库不一致。

链接第五态 `UNVERIFIED`：PRD 的四态（VALID/INVALID/REQUIRES_REVIEW/UNREACHABLE）
描述「核验尝试的结果」；`UNVERIFIED` 描述「本批根本没尝试核验」。二者不是一回事，
必须分开，且 UNVERIFIED 永远不进入推荐候选。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass

from . import links as linkmod
from . import visual
from .categories import Registry, resolve_category
from .identity import normalize_platform, product_key
from .normalize import now_iso, parse_money
from .schemas import (API_OBSERVED, USER_PROVIDED, Evidence, MATCH_CATEGORY_REFERENCE,
                      MATCH_EXACT_SKU, MATCH_LEVELS_PRODUCT_GRADE, MATCH_POSSIBLE,
                      MATCH_VERIFIED_EQUIVALENT, SupplierOffer)

UNVERIFIED = "UNVERIFIED"

# 尺码参数的合法来源：SKU/详情规格。**视觉模型不能确认尺码真实性**（PRD §9.2）。
SIZE_SPEC_KEYS = ("sku_spec", "spec", "size_spec", "size", "specs")

VISION_SCRIPT = os.path.join(os.path.expanduser("~"), ".workbuddy", "skills",
                             "deepseek-vision", "scripts", "vision.py")
STYLE_WHITELIST = {"美式复古", "极简", "暗黑", "老钱风", "嘻哈", "工装", "日系",
                   "街头潮流", "其他"}

VISUAL_QUESTION = (
    "从「男士配饰选品」角度评估这张商品图，严格只输出一行 JSON，不要输出其他任何内容："
    '{"design_score":0到8的整数,"texture_score":0到8的整数,'
    '"style_tag":"风格词","has_size_param":true或false,'
    '"audience_fit":"yes或no或unsure","audience_reason":"不超过15字"}'
    "评分标准：design_score=设计感/辨识度（8=独特有设计感，0=通货老套款）；"
    "texture_score=材质观感与做工细节（8=高级有质感，0=廉价塑料感）；"
    "style_tag 从[美式复古,极简,暗黑,老钱风,嘻哈,工装,日系,街头潮流,其他]中选；"
    "has_size_param=图片是否展示了尺码/可调节/尺寸参数；"
    "audience_fit=是否适合 20-30 岁年轻男性日常佩戴（no=明显女性款/儿童款/非配饰类"
    "（智能眼镜、智能戒指、大家电等）/贵金属奢侈品级；unsure=单看图片无法判断；"
    "yes=符合），audience_reason 说明一句理由"
)


# ---------------- 小工具 ----------------

def _obs_of(group) -> list:
    return list(group.get("observations", []) if isinstance(group, dict)
                else getattr(group, "observations", []) or [])


def _key_of(group) -> str:
    return group["product_key"] if isinstance(group, dict) else group.product_key


def _url_of(group) -> str | None:
    for o in _obs_of(group):
        u = o.get("product_url") or o.get("canonical_url")
        if u:
            return u
    for o in _obs_of(group):
        if o.get("extras", {}).get("canonical_url"):
            return o["extras"]["canonical_url"]
    return None


def size_spec_of(group) -> tuple[bool, str]:
    """尺码/规格只认 SKU 或详情规格字段。"""
    for o in _obs_of(group):
        ex = o.get("extras") or {}
        for k in SIZE_SPEC_KEYS:
            v = ex.get(k)
            if isinstance(v, str) and v.strip():
                return True, v.strip()[:120]
            if isinstance(v, (list, tuple)) and v:
                return True, "、".join(str(x) for x in v)[:120]
    return False, ""


def _evidence(batch_id: str, product_key_: str, field: str, value, kind: str, source_id: str,
              *, subcategory_id: str = "", reference: str = "", note: str = "") -> Evidence:
    import hashlib
    raw = f"{batch_id}|{product_key_}|{field}|{json.dumps(value, ensure_ascii=False, default=str)}"
    eid = "EV-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]
    return Evidence(evidence_id=eid, field=field, value=value, kind=kind, source_id=source_id,
                    captured_at=now_iso(), reference=reference, product_key=product_key_,
                    subcategory_id=subcategory_id or None, note=note)


# ---------------- 链接核验 ----------------

def enrich_links(batch_id: str, groups: list, *, store, cfg: dict | None = None,
                 checker=None, live: bool = False, max_checks: int = 0,
                 allow_domains=None, cookie: str | None = None,
                 method: str = None) -> dict:
    """核验商品链接四态并落证据。

    checker(url) -> LinkResult，可注入；未注入且 live=False → 全部记 UNVERIFIED。
    max_checks>0 时限制真实探测条数，其余仍如实记 UNVERIFIED（不静默丢弃）。
    cookie：店主显式提供的登录态（data/secrets/taobao_cookie.txt 或 TAOBAO_COOKIE），
    用于区分淘宝风控验证页与真实商品页；只随请求头发送，不落日志/快照/证据。
    method：核验方法标识，写入证据 value.method（link_trust 门禁据此裁决可信度）。
    默认 static_sniff——静态嗅探只在消费端作诊断，不自动放行 VALID/INVALID。
    """
    from .link_trust import METHOD_STATIC_SNIFF, METHOD_VERSION
    cfg = cfg or {}
    method = method or METHOD_STATIC_SNIFF
    checker = checker or (linkmod.check_product_url if live else None)
    if checker is not None and cookie is None:
        cookie = linkmod.load_link_cookie()
    cookie_supported = True
    if checker is not None and cookie:
        import inspect
        base_checker = checker
        try:
            _params = inspect.signature(base_checker).parameters
            cookie_supported = ("cookie" in _params
                                or any(p.kind is inspect.Parameter.VAR_KEYWORD
                                       for p in _params.values()))
        except (TypeError, ValueError):
            cookie_supported = False
        if cookie_supported:
            def checker(url, allow_domains=None, _bc=base_checker, _ck=cookie):  # noqa: E306
                return _bc(url, allow_domains=allow_domains, cookie=_ck) \
                    if allow_domains else _bc(url, cookie=_ck)
        cookie_used = bool(cookie_supported)
    else:
        cookie_used = False
    link_map: dict = {}
    evidence: list = []
    states: dict = {}
    checked = 0
    notes = []
    for g in groups:
        key = _key_of(g)
        url = _url_of(g)
        if not url:
            state, reason, status = UNVERIFIED, "该商品无链接，未核验", None
        elif checker is None:
            state, reason, status = UNVERIFIED, "本批未启用链接核验（未注入 checker 且 live=False）", None
        elif max_checks and checked >= max_checks:
            state, reason, status = UNVERIFIED, f"超出本批链接核验上限 {max_checks}", None
        else:
            res = checker(url, allow_domains=allow_domains) if allow_domains else checker(url)
            state, reason, status = res.state, res.reason, res.status
            checked += 1
        link_map[key] = state
        states[state] = states.get(state, 0) + 1
        evidence.append(_evidence(
            batch_id, key, "link_state",
            {"state": state, "reason": reason, "http_status": status,
             "method": method, "method_version": METHOD_VERSION},
            API_OBSERVED if (checker is not None and state != UNVERIFIED) else USER_PROVIDED,
            "link_check", subcategory_id=(g.get("primary_subcategory_id") or ""),
            reference=url or "", note=reason))
    if store is not None and evidence:
        store.insert_evidence(batch_id, [e.to_dict() for e in evidence])
    if checker is None:
        notes.append("未做真实链接核验：所有商品链接态为 UNVERIFIED，"
                     "`LINK_VALID` 门槛因此全部未完成（如实标记，不伪装已核验）")
    elif not cookie_supported:
        notes.append("注入的链接核验器不支持 cookie 参数：本次核验未携带登录态，"
                     "淘宝等风控验证页会判为 REQUIRES_REVIEW（内置 check_product_url 支持 cookie）")
    elif not cookie_used:
        notes.append("本次核验未携带登录 cookie：淘宝等风控验证页会判为 REQUIRES_REVIEW"
                     "（可在 data/secrets/taobao_cookie.txt 放置 cookie 后复检）")
    return {"link_map": link_map, "states": states, "checked": checked,
            "unverified": states.get(UNVERIFIED, 0), "evidence": len(evidence),
            "cookie_used": cookie_used, "notes": notes}


# ---------------- 视觉评估 ----------------

def parse_vision_output(text: str) -> dict | None:
    import re
    if not text:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group())
    except json.JSONDecodeError:
        return None
    if "design_score" not in data or "texture_score" not in data:
        return None
    return data


def _clamp_int(v, lo=0, hi=8) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return 0


def _load_vision_env() -> None:
    """把 deepseek-vision 的 .env 读进 os.environ（setdefault，不覆盖已有）。

    vision.py 的 --model/--base-url 默认值**只看 os.environ**、不读 .env 文件
    （仅 QWEN_API_KEY 走 .env）。换专属实例端点后 404 "Model not exist" 的根因：
    .env 里配了新模型但子进程拿不到。在父进程加载进环境变量即可零侵入修复。
    """
    env_path = os.path.join(os.path.dirname(VISION_SCRIPT), "..", ".env")
    env_path = os.path.normpath(env_path)
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


def assess_with_qwen(image_url: str, *, timeout: int = 150) -> dict:
    """默认视觉评估器：调用已配置的 deepseek-vision(Qwen-VL)。"""
    import re
    if not os.path.exists(VISION_SCRIPT):
        return {"status": "missing", "reason": f"视觉脚本不存在: {VISION_SCRIPT}"}
    _load_vision_env()
    try:
        proc = subprocess.run([sys.executable, VISION_SCRIPT, image_url,
                               "--question", VISUAL_QUESTION, "--max-chars", "300"],
                              capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "missing", "reason": f"视觉调用超时(>{timeout}s)"}
    except OSError as exc:
        return {"status": "missing", "reason": f"视觉调用失败: {exc}"}
    if proc.returncode != 0:
        return {"status": "missing",
                "reason": (proc.stderr or proc.stdout or "未知错误").strip()[:120]}
    parsed = parse_vision_output(proc.stdout)
    if parsed is None:
        return {"status": "missing", "reason": f"视觉返回无法解析: {proc.stdout[:80]}"}
    design = _clamp_int(parsed.get("design_score"))
    texture = _clamp_int(parsed.get("texture_score"))
    has_size = bool(parsed.get("has_size_param"))
    style = parsed.get("style_tag", "其他")
    if style not in STYLE_WHITELIST:
        style = "其他"
    # 客群判定（2026-10-11 店主确认新增口径）：yes/no/unsure，非法值一律 unsure（不冒充判定）
    audience_fit = str(parsed.get("audience_fit") or "").strip().lower()
    if audience_fit not in ("yes", "no", "unsure"):
        audience_fit = "unsure"
    audience_reason = str(parsed.get("audience_reason") or "").strip()[:60]
    return {"status": "ok", "visual_score": _clamp_int(design + texture + (4 if has_size else 0),
                                                       0, 20),
            "design_score": design, "texture_score": texture,
            "size_score": 4 if has_size else 0, "has_size_param": has_size,
            "style_tag": style,
            "audience_fit": audience_fit, "audience_reason": audience_reason,
            "model_version": "qwen-vl-default",
            "prompt_version": "visual-prompt-v2"}


def enrich_visual(batch_id: str, groups: list, *, store, cfg: dict | None = None,
                  cache_path: str | None = None, assess_fn=None, live: bool = False,
                  budget: int | None = None, model_version: str = "qwen-vl-default",
                  prompt_version: str = "visual-prompt-v2",
                  evaluate_has_size: bool = True) -> dict:
    """按预算公平选取 + 缓存复用，评估商品主图。

    未入选（预算不足）与无图都**显式**记录，不静默截断（修复 P04）。
    """
    cfg = cfg or {}
    budget = int(budget if budget is not None else cfg.get("visual_budget", 60))
    cache_path = cache_path or cfg.get("visual_cache_path")
    cache = visual.load_cache(cache_path) if cache_path else {}
    assess_fn = assess_fn or (assess_with_qwen if live else None)

    plan = visual.plan_visual(groups, limit=budget, cache=cache,
                              model_version=model_version, prompt_version=prompt_version)
    visual_map: dict = {}
    evidence: list = []
    assessed = failed = 0

    for key, hit in plan.cached_hits.items():
        visual_map[key] = dict(hit.get("result") or {}, from_cache=True)

    by_key = {_key_of(g): g for g in groups}
    for key, img in plan.selected:
        g = by_key.get(key) or {}
        if assess_fn is None:
            res = {"status": "missing",
                   "reason": "本批未启用视觉评估（未注入评估器且 live=False）"}
        else:
            try:
                res = assess_fn(img)
            except Exception as exc:  # noqa: BLE001
                res = {"status": "missing", "reason": f"评估异常: {type(exc).__name__}: {exc}"}
        res = dict(res or {})
        res.setdefault("model_version", model_version)
        res.setdefault("prompt_version", prompt_version)
        res["image_url"] = img
        visual_map[key] = res
        if res.get("status") == "ok":
            assessed += 1
            if cache_path:
                visual.store_result(cache, img, model_version, prompt_version, res)
        else:
            failed += 1
        evidence.append(_evidence(
            batch_id, key, "visual_assessment", res,
            "AI_ASSESSED" if res.get("status") == "ok" else USER_PROVIDED,
            "visual_assess", subcategory_id=(g.get("primary_subcategory_id") or ""),
            reference=img, note=str(res.get("reason") or "ok")))
    if cache_path:
        visual.save_cache(cache_path, cache)
    if store is not None and evidence:
        store.insert_evidence(batch_id, [e.to_dict() for e in evidence])

    notes = []
    if assess_fn is None:
        notes.append("未做真实视觉评估：视觉维保持「未知」，不补默认分（如实标记）")
    if plan.deferred:
        notes.append(f"{len(plan.deferred)} 件未评估（含无图与预算不足），已显式列出，"
                     f"不得按截断静默处理")
    return {"visual_map": visual_map, "assessed": assessed, "failed": failed,
            "cached": len(plan.cached_hits),
            "selected": [k for k, _ in plan.selected],
            "deferred": [{"product_key": k, "reason": r} for k, r in plan.deferred],
            "budget": budget, "plan": plan.to_dict(), "evidence": len(evidence),
            "notes": notes}


# ---------------- 货源报价 ----------------

def _match_level_of(row: dict, *, key: str | None, sub: str | None) -> str:
    """匹配级别只按**已有证据**定，绝不向上取证（PRD FR-04 §8.3）。

    2026-10-19（恢复方案 §8 任务 9）：调用方声明的级别要过证据校验——
    没有 SKU/规格/店主确认，只靠标题相似或品类词，最高只能是 POSSIBLE_MATCH；
    越级声明会被降级（见 v2/match.verify_declared_level）。
    """
    from . import match as match_mod

    sku = str(row.get("sku") or "").strip()
    spec = str(row.get("spec") or row.get("sku_spec") or "").strip()
    evidence = str(row.get("evidence_type") or "").strip().upper()
    if not evidence:
        # 未显式给证据类型时，按已有字段推断（不凭空升级）
        if sku:
            evidence = match_mod.EV_SKU_OBSERVED
        elif spec:
            evidence = match_mod.EV_SPEC_OBSERVED
        elif key:
            evidence = match_mod.EV_TITLE_SIMILARITY
        else:
            evidence = match_mod.EV_KEYWORD_CATEGORY
    level, _reason, downgraded = match_mod.verify_declared_level(
        row.get("match_level"), evidence_type=evidence, has_product_identity=bool(key),
        sku=sku, spec=spec)
    if downgraded:
        row["_match_level_downgraded"] = _reason
    return level


def offers_from_rows(rows: list, *, source_id: str, default_platform: str = "",
                     reg: Registry | None = None, batch_id: str = "",
                     provisional_category: str = "") -> tuple[list, list]:
    """报价行 → SupplierOffer；无法解析的单独返回（不静默丢弃）。"""
    offers, rejected = [], []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            rejected.append({"row": i, "reason": "MALFORMED_ROW"})
            continue
        plat = normalize_platform(row.get("platform") or row.get("source_platform")
                                  or default_platform)
        pid = row.get("platform_product_id") or row.get("num_iid") or row.get("goods_id")
        url = row.get("product_url") or row.get("url")
        key, _method = product_key(plat, pid, url)
        cat_text = str(row.get("category") or row.get("category_name") or "").strip()
        res = resolve_category(cat_text, reg) if (cat_text and reg) else None
        sub = (res.subcategory_id if res and res.subcategory_id else None) or None
        if not key and not sub:
            sub = provisional_category or None
        if key is None and sub is None:
            rejected.append({"row": i, "reason": "NO_IDENTITY_AND_NO_CATEGORY"})
            continue
        p_low = parse_money(row.get("price_low", row.get("price")))
        p_high = parse_money(row.get("price_high", row.get("price")))
        price_low = str(p_low.low) if p_low.low is not None else None
        price_high = str(p_high.high if p_high.high is not None else p_high.low) \
            if (p_high.low is not None or p_high.high is not None) else price_low
        if price_low is None:
            rejected.append({"row": i, "reason": "INVALID_PRICE"})
            continue
        ml = _match_level_of(row, key=key, sub=sub)
        offer_key = "OFF-" + _stable_slug(source_id, key or "", sub or "", sku_of(row),
                                         price_low or "", price_high or "", ml)
        offers.append(SupplierOffer(
            offer_key=offer_key, source_id=str(row.get("source_id") or source_id),
            product_key=key, sku=sku_of(row), spec=str(row.get("spec") or ""),
            price_low=price_low, price_high=price_high,
            currency=str(row.get("currency") or "CNY"), moq=row.get("moq"),
            fees=str(row.get("fees") or ""),
            captured_at=str(row.get("captured_at") or now_iso()),
            match_level=ml, subcategory_id=sub,
            valid_until=str(row.get("valid_until") or ""),
            note=str(row.get("note") or "")))
    return offers, rejected


def sku_of(row: dict) -> str:
    return str(row.get("sku") or row.get("sku_id") or "").strip()


def _stable_slug(*parts) -> str:
    """确定性 offer_key（不用内置 hash——字符串哈希逐进程随机，破坏可复现性）。"""
    import hashlib
    return hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:16]


def import_offers(batch_id: str, *, store, rows: list | None = None, files: list | None = None,
                  source_id: str = "manual_import", default_platform: str = "",
                  reg: Registry | None = None, cfg: dict | None = None) -> dict:
    """把货源报价写入 `v2_offers` 并落证据（不触发审核）。"""
    cfg = cfg or {}
    all_rows = list(rows or [])
    loaded_files = []
    for path in files or []:
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                text = f.read()
            payload = json.loads(text)
            if isinstance(payload, dict):
                payload = payload.get("items") or payload.get("data") or []
            all_rows.extend(payload if isinstance(payload, list) else [])
            loaded_files.append({"path": os.path.basename(path), "rows": len(payload)
                                 if isinstance(payload, list) else 0})
        except Exception as exc:  # noqa: BLE001
            loaded_files.append({"path": os.path.basename(path), "error": str(exc)[:120]})
    offers, rejected = offers_from_rows(all_rows, source_id=source_id,
                                        default_platform=default_platform, reg=reg,
                                        batch_id=batch_id)
    if offers and store is not None:
        store.upsert_offers(batch_id, offers)
    evidence = []
    for o in offers:
        evidence.append(_evidence(
            batch_id, o.product_key or f"sub::{o.subcategory_id}", "supplier_offer",
            o.to_dict(), USER_PROVIDED, o.source_id, subcategory_id=o.subcategory_id or "",
            reference=o.sku or o.spec, note=f"匹配级别 {o.match_level}"))
    if evidence and store is not None:
        store.insert_evidence(batch_id, [e.to_dict() for e in evidence])
    by_level: dict = {}
    for o in offers:
        by_level[o.match_level] = by_level.get(o.match_level, 0) + 1
    product_grade = sum(by_level.get(lv, 0) for lv in MATCH_LEVELS_PRODUCT_GRADE)
    return {"source_id": source_id, "files": loaded_files, "rows": len(all_rows),
            "offers": len(offers), "rejected": rejected, "by_match_level": by_level,
            "product_grade": product_grade,
            "category_reference": by_level.get(MATCH_CATEGORY_REFERENCE, 0)}


def offers_from_source_items(items: list, *, source_id: str, platform: str,
                             reg: Registry | None = None, category_hint: str = "") -> list:
    """货源来源（1688/义乌购）条目 → 品类参考报价行。

    这些来源的搜索结果**给不出单品身份**，因此最高只能到 CATEGORY_REFERENCE，
    只能用于品类参考，不得用于商品级利润（PRD FR-04 §8.3）。

    字段名以**真实响应**为准（不靠猜）：义乌购 `source_yiwugo.py` 实测输出
    `{"category", "sourcing_cost", "source_shop", "offer_url"}`，
    其中 `offer_url` 是**货源详情页**而非商品链接 → 不构成商品身份。
    """
    rows = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        cost = it.get("sourcing_cost")
        if cost is None:
            cost = it.get("price_low", it.get("price"))
        rows.append({
            "source_id": source_id, "platform": platform,
            # 货源详情页不是商品页：显式放在 note/url 里，不当作 product_url 去求商品身份
            "product_url": it.get("product_url"),
            "platform_product_id": it.get("platform_product_id") or it.get("num_iid")
            or it.get("goods_id"),
            "category": it.get("category") or category_hint,
            "price_low": cost,
            "price_high": it.get("price_high", cost),
            "moq": it.get("moq"), "spec": it.get("spec") or "",
            "match_level": MATCH_CATEGORY_REFERENCE,
            "captured_at": it.get("captured_at") or now_iso(),
            "note": " ".join(x for x in [
                str(it.get("source_shop") or "").strip(),
                f"货源详情页 {it.get('offer_url')}" if it.get("offer_url") else "",
            ] if x),
        })
    return rows


def import_source_offers(batch_id: str, *, store, items: list, source_id: str, platform: str,
                         reg: Registry | None = None, category_hint: str = "",
                         raw_ref: str = "") -> dict:
    """货源源**实时搜索条目** → 品类参考报价并落库（映射 + upsert + 证据一次完成）。

    与 `import_offers()` 的区别：那个吃用户提供的文件，这个吃采集阶段的在线响应。
    共同点是**最高只到 CATEGORY_REFERENCE**——货源来源给不出单品身份，
    不得据此算商品级利润（PRD FR-04 §8.3）。
    """
    rows = offers_from_source_items(items, source_id=source_id, platform=platform,
                                    reg=reg, category_hint=category_hint)
    offers, rejected = offers_from_rows(rows, source_id=source_id, default_platform=platform,
                                        reg=reg, batch_id=batch_id)
    if offers and store is not None:
        store.upsert_offers(batch_id, offers)
        ev = [_evidence(batch_id, o.product_key or f"sub::{o.subcategory_id}",
                        "supplier_offer", o.to_dict(), API_OBSERVED, o.source_id,
                        subcategory_id=o.subcategory_id or "",
                        reference=o.sku or o.spec, note=f"匹配级别 {o.match_level}")
              for o in offers]
        store.insert_evidence(batch_id, [e.to_dict() for e in ev])
        for o in offers:
            if raw_ref:
                o.raw_ref = raw_ref    # 便于回溯原始响应，不写入 DB 主字段
    by_level: dict = {}
    for o in offers:
        by_level[o.match_level] = by_level.get(o.match_level, 0) + 1
    return {"source_id": source_id, "rows": len(rows), "offers": len(offers),
            "rejected": len(rejected), "rejected_rows": rejected[:20],
            "by_match_level": by_level,
            "category_reference": by_level.get(MATCH_CATEGORY_REFERENCE, 0),
            "product_grade": sum(by_level.get(lv, 0) for lv in MATCH_LEVELS_PRODUCT_GRADE)}


# ---------------- 质量/口碑证据（外部导入） ----------------

def import_quality(batch_id: str, *, store, rows: list | None = None, files: list | None = None,
                   source_id: str = "content_search", reg: Registry | None = None) -> dict:
    """导入口碑/内容/竞争度证据（按商品或按品类）。

    字段：product_key|subcategory_id, positive_rate, negative_signals,
         competition_count, video_count, audience_mismatch, sku_spec
    拿不到的字段一律不写（下游按「未知」处理，不补默认分）。
    """
    cfg_rows = list(rows or [])
    for path in files or []:
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                payload = json.load(f)
            if isinstance(payload, dict):
                payload = payload.get("items") or payload.get("data") or []
            cfg_rows.extend(payload if isinstance(payload, list) else [])
        except Exception:  # noqa: BLE001
            continue
    quality_map: dict = {}
    evidence = []
    accepted = rejected = 0
    for row in cfg_rows:
        if not isinstance(row, dict):
            rejected += 1
            continue
        key = row.get("product_key")
        sub = row.get("subcategory_id") or row.get("category")
        if not key and not sub:
            rejected += 1
            continue
        res = resolve_category(str(sub), reg) if (sub and reg) else None
        sub_id = (res.subcategory_id if res and res.subcategory_id else None) or sub
        mk = key or f"sub::{sub_id}"
        bucket = quality_map.setdefault(mk, {})
        for f in ("positive_rate", "negative_signals", "competition_count", "video_count",
                  "audience_mismatch", "sku_spec", "reputation_scope"):
            if row.get(f) is not None:
                bucket[f] = row[f]
        bucket.setdefault("reputation_scope", "product" if key else "category")
        accepted += 1
        evidence.append(_evidence(batch_id, mk, "quality_facts", dict(bucket), USER_PROVIDED,
                                  str(row.get("source_id") or source_id),
                                  subcategory_id=sub_id or "", reference=str(row.get("reference") or ""),
                                  note="口碑/内容证据（导入）"))
    if evidence and store is not None:
        store.insert_evidence(batch_id, [e.to_dict() for e in evidence])
    return {"quality_map": quality_map, "accepted": accepted, "rejected": rejected,
            "evidence": len(evidence)}


# ---------------- 从证据库重建 map（让 analyze 自给自足） ----------------

def load_maps_from_evidence(store, batch_id: str, cfg: dict | None = None) -> dict:
    """从 `v2_evidence` 重建 link/visual/quality 三个 map。

    设计理由：证据库是唯一事实来源。若 analyze 只能靠调用方在内存里传 map，
    那么「命令行跑 analyze」和「补证据后重跑」都会悄悄丢掉证据——
    报告与证据库不一致，正是这次升级要根治的问题。

    事故 INC-20261018-LINKACTIVITY 修复：link_state 不再「按 captured_at 取最新
    即采信」，统一经 link_trust 门禁裁决——核验方法是否已验收、证据是否过期、
    是否被撤销（撤销后禁止回退更早证据）、是否有方法溯源；无可信结论的商品
    一律按 REQUIRES_REVIEW（待核验）处理。
    """
    from . import link_trust
    cfg = cfg or {}
    accepted = tuple(cfg.get("link_accepted_methods") or link_trust.DEFAULT_ACCEPTED_METHODS)
    invalid_methods = tuple(cfg.get("link_invalid_methods")
                            or link_trust.DEFAULT_INVALID_METHODS)
    ttl = int(cfg.get("link_evidence_ttl_hours") or link_trust.LINK_EVIDENCE_TTL_HOURS)
    link_map: dict = {}
    visual_map: dict = {}
    quality_map: dict = {}
    shopme_map: dict = {}
    link_audit: dict = {}
    try:
        rows = store.list_evidence(batch_id)
    except Exception:  # noqa: BLE001
        return {"link_map": link_map, "visual_map": visual_map, "quality_map": quality_map,
                "shopme_map": shopme_map, "link_audit": link_audit}
    # 同一字段可能有多条证据（补跑/重评估）：链接态走可信度门禁，
    # 视觉/口碑仍按 captured_at 取最新
    ordered = sorted(rows, key=lambda r: str(r.get("captured_at") or ""))
    try:
        revoked_rows = store.list_revocations(batch_id)
    except Exception:  # noqa: BLE001
        revoked_rows = []
    link_rows = [r for r in ordered if (r.get("field") or "") == "link_state"]
    if link_rows:
        link_map, link_audit = link_trust.effective_link_map(
            link_rows, revoked_rows=revoked_rows, accepted_methods=accepted,
            invalid_methods=invalid_methods, ttl_hours=ttl)
    for ev in ordered:
        pk = ev.get("product_key")
        field = ev.get("field")
        value = ev.get("value")
        if not pk or not field:
            continue
        if field == "link_state":
            continue  # 已由 link_trust 门禁处理
        if field == "visual_assessment" and isinstance(value, dict):
            visual_map[pk] = value
        elif field == "quality_facts" and isinstance(value, dict):
            quality_map.setdefault(pk, {}).update(value)
        elif field == "shopme_detail" and isinstance(value, dict):
            # 免鉴权 SEO 详情：真实平台链接、价格、多图、变体/在库数
            shopme_map[pk] = value
    return {"link_map": link_map, "visual_map": visual_map, "quality_map": quality_map,
            "shopme_map": shopme_map, "link_audit": link_audit}


# ---------------- 编排 ----------------

@dataclass
class EnrichResult:
    link_map: dict
    visual_map: dict
    quality_map: dict
    offers: dict
    notes: list

    def to_dict(self) -> dict:
        return {"link_map": self.link_map, "visual_map": self.visual_map,
                "quality_map": self.quality_map, "offers": self.offers,
                "notes": self.notes}


def enrich(batch_id: str, *, store, groups: list | None = None, cfg: dict | None = None,
           reg: Registry | None = None, batches_root: str | None = None,
           checker=None, assess_fn=None, live: bool = False,
           offer_rows: list | None = None, offer_files: list | None = None,
           quality_rows: list | None = None, quality_files: list | None = None,
           link_max_checks: int = 0, visual_budget: int | None = None) -> EnrichResult:
    """按顺序补证据：链接 → 视觉 → 货源 → 口碑；返回可直接喂 analyze 的 map。"""
    from .batch import load_groups as _load
    cfg = cfg or {}
    groups = groups if groups is not None else _load(batch_id, batches_root)
    lk = enrich_links(batch_id, groups, store=store, cfg=cfg, checker=checker, live=live,
                      max_checks=link_max_checks)
    vs = enrich_visual(batch_id, groups, store=store, cfg=cfg, assess_fn=assess_fn, live=live,
                       budget=visual_budget)
    of = import_offers(batch_id, store=store, rows=offer_rows, files=offer_files,
                       reg=reg, cfg=cfg)
    ql = import_quality(batch_id, store=store, rows=quality_rows, files=quality_files, reg=reg)
    notes = lk["notes"] + vs["notes"]
    if of["offers"] and of["product_grade"] == 0:
        notes.append(f"本批 {of['offers']} 条报价全部为品类参考级（无单品身份）："
                     f"只可用于品类参考，商品级利润维保持未知")
    return EnrichResult(link_map=lk["link_map"], visual_map=vs["visual_map"],
                        quality_map=ql["quality_map"], offers=of, notes=notes)
