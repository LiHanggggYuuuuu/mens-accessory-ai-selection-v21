# -*- coding: utf-8 -*-
"""V2 单一配置源（PRD FR-07 §11.3）。

所有预算、有效期、分数阈值、来源开关、费用、客群与偏好均来自**单一配置**，
并写进批次快照；Skill 只引用配置项，不复制可能漂移的数值。
凭证只引用**环境变量名**，日志与快照不保存密钥。

默认业务范围保持 20–30 岁男性配饰；排除香水；不恢复已停用的价格上限（price_band=None）。
"""
from __future__ import annotations

import hashlib
import json
import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

try:
    import config as legacy_config
except Exception:  # noqa: BLE001
    legacy_config = None

# ---- 产品默认值（PRD §6.4；非平台限制）----
DEFAULTS = {
    "target_per_subcategory": 3,      # 每小类候选目标（按商品身份去重）
    "base_sources": 2,                # 每类基础来源数（不足则记录降级）
    "max_pages_per_query_source": 3,  # 每词每源最大页数
    "page_size": 20,                  # 每页请求数量
    "max_alias_queries_per_gap": 3,   # 每缺口小类最多别名补搜
    "total_request_budget": 300,      # 全批请求预算（含重试/分页/详情/补证据）
    "enrich_reserve": 50,             # 补证据预留（总预算子配额）
    "explore_budget_ratio": 0.10,     # 探索预算占总请求预算比例
    "concurrency_per_source": 1,
    "concurrency_total": 3,
    "soft_time_limit_minutes": 15,
    "request_timeout_seconds": 30,
    # 视觉评估上限（**件/批**，同一件重试或重复评估不额外占件额度）
    # 2026-10-19 店主拍板 60 → 100：稳定模式（assess_stable, repeats=3）成本 ×3，
    # 60 件实际只够 20 件做三次中位，覆盖不了 10 类 × 10 件深采样。
    # 100 件 = 最多 300 次模型调用；覆盖 10 类 × 10 件、每件 3 次刚好用满。
    "visual_call_limit": 100,
    "new_paid_budget": 0,             # 新增付费服务预算
    "max_retries": 2,
    "retry_backoff_seconds": [2, 4],

    # 费用（PRD §8.3：现有 5% 费率与 3 元运费迁为「待店主核实的默认估计」）
    "platform_fee_rate": 0.05,
    "shipping_cost": 3.0,
    "packaging_cost": 0.0,
    "inbound_freight_share": 0.0,
    "return_loss_estimate": 0.0,
    "marketing_cost": 0.0,
    "other_per_unit_cost": 0.0,
    "margin_deadline": 0.10,          # 基础贡献率 <10% 硬性不推荐
    "margin_target": 0.30,
    "offer_valid_days": 7,

    # 评分
    "score_threshold": 65,            # BUY
    "score_strong": 80,               # STRONG_BUY
    # 方案A（2026-10-18 店主拍板）：市场维（趋势/竞争/内容）批次性缺数据时，
    # 门禁全过 + 贡献率≥10%（<10% 仍硬拒）+ 视觉分 ≥ 此值 → BUY。
    # None = 关闭（恢复纯下限阈值口径）。市场缺口以置信区间披露。
    "buy_min_visual": 12,
    # 选款门槛（2026-10-19，恢复方案 §8 任务 4）：选款清单不依赖货源，
    # 但仍要求「有设计感」——视觉分低于此值进 NEEDS_REVIEW，不进 SELECTED。
    # None = 沿用 buy_min_visual（保留旧键给已有批次快照，不删）。
    "select_min_visual": None,

    # ---- V2.1（PRD V2.1 §5.2/§7.1，2026-10-19）----
    # 正式选款视觉门槛：12/20（与现行 BUY 视觉下限一致，作为**产品默认值**固定）。
    # 研究候选沿用 8 分筛查，但单列 research_candidates，不计入正式选款覆盖。
    "selection_min_visual": 12,
    "research_min_visual": 8,
    # 观测/可售证据有效期（天）：超期 → STALE，不得用导入时间刷新。
    "selection_observation_valid_days": 7,
    # 搜索缓存 TTL（小时）：只缓存成功或正常空集，错误状态不缓存成空结果。
    "search_cache_ttl_hours": 24,
    # 预算桶（属于同一本总账，不是额外额度）：
    #   BASE_GAP = total - enrich_reserve - explore_quota
    #   ENRICH   = enrich_reserve
    #   EXPLORE  = floor(total * explore_budget_ratio)
    "budget_ledger_version": "v21",
    # 选款规则版本（写入批次快照与评估，便于回溯「当时按什么规则判的」）
    "selection_policy_version": "selection-v21",
    "category_version": "v1-10x52",
    # 52 个槽位存在同义/上下位重叠，首版**维持 52 个已确认槽位**不合并，
    # 仅输出「分类整理建议」；重叠时一款只计入其主槽位。
    "disclose_category_overlap": True,

    # 链接
    "link_timeout_seconds": 10,
    "link_max_hops": 5,
    # 方案B（2026-10-18 店主拍板）：报告主链接=1688 货源，淘宝仅风格参考。
    # "sourcing" → LINK_VALID 门禁看货源链接证据（product_key=1688:<offer_id>）；
    # "taobao"   → 旧口径（门禁看淘宝链接）。
    "link_gate_target": "sourcing",
}

# 六维权重（PRD §9.2）
WEIGHTS = {"trend": 15, "competition": 15, "profit": 20, "content": 10,
           "visual": 20, "reputation": 20}


def _owner_prefs() -> dict:
    if legacy_config is not None:
        return dict(getattr(legacy_config, "OWNER_PREFERENCES", {}) or {})
    return {}


def v2_config() -> dict:
    """组装 V2 配置（含店主偏好）。"""
    cfg = dict(DEFAULTS)
    prefs = _owner_prefs()
    cfg["owner_preferences"] = prefs
    # 保持店主既有偏好：受众 / 价格带（None=停用）/ 黑名单 / 风格
    cfg["target_audience"] = prefs.get("target_audience", "20-30岁年轻男性")
    cfg["price_band"] = prefs.get("price_band", None)
    cfg["blocked_categories"] = list(prefs.get("blocked_categories", []) or [])
    cfg["reject_style"] = list(prefs.get("reject_style", []) or [])
    cfg["style_axes"] = list(prefs.get("style_axes", []) or [])
    cfg["weights"] = dict(WEIGHTS)
    return cfg


def config_hash(cfg: dict | None = None) -> str:
    """配置快照哈希（批次快照不可变）。"""
    c = cfg or v2_config()
    stable = {k: v for k, v in c.items() if k != "request_timeout_seconds"}
    blob = json.dumps(stable, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def is_category_blocked(category: str, cfg: dict | None = None) -> bool:
    c = cfg or v2_config()
    return (category or "").strip() in (c.get("blocked_categories") or [])


# ---- 预算桶（PRD V2.1 §7.1）----
BUCKET_BASE_GAP = "BASE_GAP"
BUCKET_ENRICH = "ENRICH"
BUCKET_EXPLORE = "EXPLORE"
BUCKETS = (BUCKET_BASE_GAP, BUCKET_ENRICH, BUCKET_EXPLORE)


def budget_buckets(cfg: dict | None = None) -> dict:
    """三桶额度。三者之和 = total_request_budget，**不是**额外额度。

    BASE_GAP = total − enrich_reserve − floor(total × explore_budget_ratio)
    这就是 PRD 的「300 = 220 + 50 + 30」，但由配置算出来，不硬编码。
    """
    c = cfg or v2_config()
    total = int(c.get("total_request_budget", 300))
    enrich = int(c.get("enrich_reserve", 50))
    explore = int(total * float(c.get("explore_budget_ratio", 0.10)))
    base_gap = max(0, total - enrich - explore)
    return {BUCKET_BASE_GAP: base_gap, BUCKET_ENRICH: enrich, BUCKET_EXPLORE: explore,
            "_total": total}


def selection_min_visual(cfg: dict | None = None) -> float:
    """正式选款视觉门槛（回退链：selection_min_visual → select_min_visual → buy_min_visual）。"""
    c = cfg or v2_config()
    for key in ("selection_min_visual", "select_min_visual", "buy_min_visual"):
        v = c.get(key)
        if v is not None:
            return float(v)
    return 12.0
