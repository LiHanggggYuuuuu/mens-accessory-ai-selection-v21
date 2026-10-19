# -*- coding: utf-8 -*-
"""三轮搜索计划（PRD FR-02 §6.2/§6.3/§6.4）。

1. 基础搜索：按启用小类生成核心词任务；每类选最多 `base_sources` 个能力适配且可用的
   独立来源；**轮询**——先让每类获得一次尝试，再增加单类深度。
2. 缺口补抓：不足目标的小类，依次继续分页、换来源、用**已确认别名**补搜；
   搜索词映射回原目标小类（避免胸针搜成徽章后虚报原类已覆盖）。
3. 探索搜索：大类方向、风格/材质/场景及已有标题中的新线索；新小类不自动纳入常规池。

预算超限时**仍生成全部计划**，按轮询执行，剩余标 BUDGET_EXHAUSTED（不得缩小分母）。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .categories import Registry
from .registry import ROLE_SEARCH, ROLE_SOURCING

ROUND_BASE = "BASE"
ROUND_GAP = "GAP"
ROUND_EXPLORE = "EXPLORE"
# 货源报价轮：只服务利润维的品类参考价（PRD FR-04 §8.3），不产出候选商品。
ROUND_SOURCING = "SOURCING"
PURPOSE_DISCOVERY = "discovery"
PURPOSE_SOURCING = "sourcing"


@dataclass
class Budget:
    total: int = 300
    enrich_reserve: int = 50
    explore_ratio: float = 0.10
    used: int = 0

    @property
    def explorable(self) -> int:
        return int(self.total * self.explore_ratio)

    @property
    def collectable(self) -> int:
        """可用于采集+补漏的额度（扣除补证据预留与探索额度）。"""
        return max(0, self.total - self.enrich_reserve)

    def remaining(self) -> int:
        return max(0, self.total - self.used)

    def consume(self, n: int = 1) -> bool:
        """消耗请求额度；额度不足返回 False（调用方标记 BUDGET_EXHAUSTED）。"""
        if self.used + n > self.total:
            return False
        self.used += n
        return True

    def state(self) -> dict:
        return {"total": self.total, "used": self.used, "remaining": self.remaining(),
                "enrich_reserve": self.enrich_reserve,
                "explore_quota": self.explorable, "collectable": self.collectable}


def eligible_sources(sources: list, platform: str | None = None) -> list:
    """能力适配且启用的**商品发现**来源。

    要求真实支持关键词搜索（keyword_search）**且**搜索结果能产出候选商品
    （product_discovery）。只做货源报价/内容条目的来源（义乌购、内容搜索）
    不在此列——把它们排进商品发现任务会稳定产出 0 候选并白耗请求预算。
    """
    out = []
    for s in sources:
        if not s.enabled or ROLE_SEARCH not in s.roles:
            continue
        if not s.capabilities.get("keyword_search"):
            continue
        if not s.capabilities.get("product_discovery"):
            continue
        if platform and platform not in s.supported_platforms and "*" not in s.supported_platforms:
            continue
        out.append(s)
    return out


def sourcing_sources(sources: list) -> list:
    """提供货源报价的来源（用于利润维品类参考，不参与商品发现）。

    V2.1（2026-10-19）：义乌购商品级改造后具备 product_discovery，因此不再排
    SOURCING 任务——同一 (来源, 小类, 查询, 页码) 会与 BASE 任务撞主键被去重，
    硬排只会得到 0 条货源任务。其商品记录本身携带报价/起订量，利润维应改读
    商品级 offer（P1 待办：`offers_from_source_items` 对带单品身份的条目升级为
    PRODUCT_GRADE）。纯货源源（无 product_discovery）行为不变。
    """
    out = []
    for s in sources:
        if not s.enabled or ROLE_SOURCING not in s.roles:
            continue
        if not s.capabilities.get("sourcing_quote"):
            continue
        if s.capabilities.get("product_discovery"):
            continue
        out.append(s)
    return out


@dataclass
class Plan:
    batch_id: str
    tasks: list = field(default_factory=list)
    rounds: dict = field(default_factory=dict)
    budget: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"batch_id": self.batch_id, "schema_version": "2.0",
                "tasks": self.tasks, "rounds": self.rounds,
                "budget": self.budget, "meta": self.meta}


def _pagination(page: int, page_size: int, *, cursor: str | None = None,
                style: str = "page") -> dict:
    return {"style": style, "page": page, "page_size": page_size, "cursor": cursor}


def build_plan(batch_id: str, reg: Registry, sources: list, cfg: dict,
               *, categories: list | None = None, plateau: dict | None = None) -> Plan:
    """生成三轮计划。

    categories：限制到指定小类（标准 ID 或无障碍别名）；None = 全部启用小类。
    plateau：可选 {"subcategory_id": 需补数量}，用于缺口轮的深度分配。
    """
    from .schemas import task_key, task_record, TASK_PENDING

    enabled = reg.enabled_subcategories()
    enabled_ids = [s.subcategory_id for s in enabled]
    if categories:
        resolved = []
        for c in categories:
            from .categories import resolve_category
            r = resolve_category(c, reg)
            if r.subcategory_id is None:
                raise ValueError(f"非法或歧义品类: {c!r}"
                                 + (f"（候选: {', '.join(r.ambiguous)}）" if r.ambiguous else ""))
            resolved.append(r.subcategory_id)
        enabled_ids = [i for i in enabled_ids if i in set(resolved)]
    target = int(cfg.get("target_per_subcategory", 3))
    base_sources = int(cfg.get("base_sources", 2))
    max_pages = int(cfg.get("max_pages_per_query_source", 3))
    page_size = int(cfg.get("page_size", 20))
    max_alias = int(cfg.get("max_alias_queries_per_gap", 3))

    srcs = eligible_sources(sources)
    meta = {"eligible_sources": [s.source_id for s in srcs],
            "degraded": len(srcs) < base_sources,
            "degraded_reason": (f"可用来源 {len(srcs)} < 基础来源 {base_sources}"
                                if len(srcs) < base_sources else ""),
            "enabled_subcategories": len(enabled_ids),
            "target_per_subcategory": target}

    tasks = []
    seen = set()

    def add(sub_id, source, query, rnd, page=1, platform=None, style="page"):
        sid = source.source_id
        pg = _pagination(page, page_size, style=style)
        pag_key = f"{style}:{page}"
        tid = task_key(batch_id, sid, platform, sub_id, query, pag_key)
        if tid in seen:
            return None
        seen.add(tid)
        t = task_record(tid, batch_id, sid, sub_id, query, pg, platform=platform,
                        round_name=rnd, status=TASK_PENDING)
        t["page_size"] = page_size
        tasks.append(t)
        return t

    # ---- 第 1 轮：基础搜索（轮询：先每类一次，再增加单类深度）----
    per_sub_sources = {sid: srcs[:base_sources] for sid in enabled_ids}
    # 第一遍：每小类 × 每候选来源 第 1 页
    for sid in enabled_ids:
        for src in per_sub_sources[sid]:
            add(sid, src, sid, ROUND_BASE, page=1,
                platform=(src.supported_platforms[0]
                          if src.supported_platforms and src.supported_platforms[0] != "*" else None))

    # ---- 第 2 轮：缺口补抓（继续分页 → 换来源 → 已确认别名）----
    depth = dict(plateau or {})
    aliases = _confirmed_aliases(reg)
    for sid in enabled_ids:
        remain = max(0, target - depth.get(sid, 0))
        if remain <= 0:
            continue
        # 2a 继续分页（同一来源翻页）
        for src in per_sub_sources[sid]:
            for page in range(2, max_pages + 1):
                add(sid, src, sid, ROUND_GAP, page=page,
                    platform=(src.supported_platforms[0]
                              if src.supported_platforms and src.supported_platforms[0] != "*"
                              else None))
        # 2b 换来源（前两个之外的其他来源，各第 1 页）
        for src in srcs[base_sources:]:
            add(sid, src, sid, ROUND_GAP, page=1,
                platform=(src.supported_platforms[0]
                          if src.supported_platforms and src.supported_platforms[0] != "*" else None))
        # 2c 已确认别名/相关词补搜（映射回原目标小类）
        for alias in aliases.get(sid, [])[:max_alias]:
            for src in per_sub_sources[sid]:
                t = add(sid, src, alias, ROUND_GAP, page=1,
                        platform=(src.supported_platforms[0]
                                  if src.supported_platforms and src.supported_platforms[0] != "*"
                                  else None))
                if t:
                    t["query_maps_to"] = sid   # 别名搜索必须映射回原目标小类

    # ---- 第 3 轮：探索搜索（大类方向 + 风格/场景）----
    directions = cfg.get("explore_directions")
    if directions is None:          # 未配置 → 用默认方向；显式传 [] 表示禁用探索
        directions = ["男士配饰", "男生配饰"] + list(cfg.get("style_axes") or [])
    explore_sources = srcs[:max(1, min(2, len(srcs)))]
    for d in directions[:8]:
        for src in explore_sources:
            t = add(src.source_id, src, d, ROUND_EXPLORE, page=1,
                    platform=(src.supported_platforms[0]
                              if src.supported_platforms and src.supported_platforms[0] != "*"
                              else None))
            if t:
                t["explore"] = True
                t["subcategory_id"] = ""      # 探索任务不绑定既定小类

    # ---- 第 4 轮：货源报价（只喂利润维的品类参考价，不产出候选商品）----
    # 不具备商品发现能力的来源（如未改造的货源源）只在此轮出现；
    # 义乌购商品级改造后同时进入发现轮，货源任务保留 1 次/小类作为参考价输入。
    src_sourcing = sourcing_sources(sources)
    for s in src_sourcing:
        for sub_id in enabled_ids:
            platform = (s.supported_platforms[0]
                        if s.supported_platforms and s.supported_platforms[0] != "*" else None)
            t = add(sub_id, s, sub_id, ROUND_SOURCING, page=1, platform=platform)
            if t:
                t["purpose"] = PURPOSE_SOURCING
    meta["sourcing_sources"] = [s.source_id for s in src_sourcing]
    meta["sourcing_tasks"] = sum(1 for t in tasks
                                 if t.get("purpose") == PURPOSE_SOURCING)

    budget = Budget(total=int(cfg.get("total_request_budget", 300)),
                    enrich_reserve=int(cfg.get("enrich_reserve", 50)),
                    explore_ratio=float(cfg.get("explore_budget_ratio", 0.10)))
    rounds = {
        ROUND_BASE: sum(1 for t in tasks if t["round"] == ROUND_BASE),
        ROUND_GAP: sum(1 for t in tasks if t["round"] == ROUND_GAP),
        ROUND_EXPLORE: sum(1 for t in tasks if t["round"] == ROUND_EXPLORE),
        ROUND_SOURCING: sum(1 for t in tasks if t["round"] == ROUND_SOURCING),
    }
    plan = Plan(batch_id=batch_id, tasks=tasks, rounds=rounds, budget=budget.state(), meta=meta)
    plan.meta["planned_tasks"] = len(tasks)
    plan.meta["over_budget"] = len(tasks) > budget.total
    if plan.meta["over_budget"]:
        plan.meta["over_budget_note"] = (
            f"计划任务 {len(tasks)} 超过全批请求预算 {budget.total}；"
            f"仍生成全部计划，超出部分执行时标记 BUDGET_EXHAUSTED（不缩小分母）")
    return plan


def _confirmed_aliases(reg: Registry) -> dict:
    """小类 → 已确认别名列表（PENDING 别名不参与补搜，避免未确认同义合并分母）。"""
    out = {}
    for subs in reg.majors.values():
        for s in subs:
            if s.aliases:
                out[s.subcategory_id] = list(s.aliases)
    return out


ROUND_ORDER = {ROUND_BASE: 0, ROUND_SOURCING: 1, ROUND_GAP: 2, ROUND_EXPLORE: 3}
# 货源轮排探索轮之前：每小类仅 1 次请求且是利润维必需输入，
# 不能被探索轮耗光时间预算后饿死（LIVE_T34 实测 SOURCING 被 TIME_EXHAUSTED 挤掉）


def interleaved(tasks: list) -> list:
    """执行顺序：**先基础轮（每类一次尝试）→ 缺口轮 → 探索轮**；
    每轮内按小类轮询交错、并按页码升序，避免"后页先跑"导致连续无新增误判/误停。
    """
    by_round = {}
    for t in tasks:
        by_round.setdefault(t.get("round") or ROUND_BASE, []).append(t)
    out = []
    for rnd in sorted(by_round, key=lambda r: ROUND_ORDER.get(r, 9)):
        bucket = by_round[rnd]
        bucket.sort(key=lambda t: (
            int((t.get("pagination") or {}).get("page") or 1),
            t.get("subcategory_id") or "zzz",
            t.get("source_id") or "",
            t["task_id"],
        ))
        out.extend(_interleave_by_sub(bucket))
    return out


def _interleave_by_sub(tasks: list) -> list:
    """按小类轮询交错（保持每小类内部相对顺序）。"""
    buckets = {}
    order = []
    for t in tasks:
        key = t.get("subcategory_id") or f"__explore__{t.get('source_id')}"
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(t)
    out = []
    idx = 0
    while True:
        added = False
        for key in order:
            if idx < len(buckets[key]):
                out.append(buckets[key][idx])
                added = True
        if not added:
            break
        idx += 1
    return out


# ============================================================================
# V2.1 缺口驱动调度（PRD V2.1 §6.2，T06 / AC11 / AC26）
# ============================================================================

GAP_REASON_ZERO = "ZERO_SELECTED"
GAP_REASON_ONE = "ONE_SELECTED"
GAP_REASON_TWO = "TWO_SELECTED"
GAP_REASON_EXPAND = "EXPAND_AFTER_TARGET"
GAP_BLOCKED_AUTH = "BLOCKED_AUTH"
GAP_BLOCKED_BUDGET = "BLOCKED_BUDGET"


def build_gap_tasks(coverage: dict, source_health: dict | None, cfg: dict,
                    history: list | None = None, *, sources: list | None = None) -> list:
    """按缺口生成下一轮任务（0 件 → 1 件 → 2 件 → 扩款）。

    - 只用**已通过体检且可用**的来源；不可用的源直接不排（不是「没货」）。
    - 同缺口按「最久未处理优先」，再按固定小类 ID 排序，保证可复现。
    - 补词变体有上限，已试过的词不重复；不足时写 `variants_incomplete`，
      不伪造「已试三个词」。
    - 达到目标后的扩款排最后：有缺口任务可做时只出缺口任务。
    """
    target = int(cfg.get("target_per_subcategory", 3))
    max_alias = int(cfg.get("max_alias_queries_per_gap", 3))
    depth = (coverage.get("selected") or {}).get("depth") or {}
    health = source_health or {}

    def usable(source_id: str) -> bool:
        h = health.get(source_id) or {}
        st = str(h.get("status") or h.get("auth_status") or "").upper()
        if h.get("live_verified") is False and h.get("implementation_status") == "AUTH_REQUIRED":
            return False
        return st not in ("AUTH_REQUIRED", "ACCESS_BLOCKED", "DISABLED", "UNSUPPORTED")

    healthy = [s for s in (sources or []) if usable(getattr(s, "source_id", s))]

    hist = {}
    for h in (history or []):
        sid = h.get("subcategory_id")
        if not sid:
            continue
        cur = hist.get(sid)
        if cur is None or str(h.get("last_handled_at") or "") > str(cur.get("last_handled_at") or ""):
            hist[sid] = h

    variants_of = _gap_variants(cfg)
    rows = []
    for sid, n in depth.items():
        short = max(0, target - n)
        if short <= 0:
            rows.append((3, sid, 0, GAP_REASON_EXPAND))
        elif n == 0:
            rows.append((0, sid, short, GAP_REASON_ZERO))
        elif n == 1:
            rows.append((1, sid, short, GAP_REASON_ONE))
        else:
            rows.append((2, sid, short, GAP_REASON_TWO))

    # 有缺口时不做扩款（避免热门类抢预算）
    has_gap = any(r[0] < 3 for r in rows)
    rows = [r for r in rows if not (has_gap and r[0] == 3)]
    rows.sort(key=lambda r: (r[0], str((hist.get(r[1]) or {}).get("last_handled_at") or "0000"),
                             r[1]))

    tasks = []
    for prio, sid, short, reason in rows:
        h = hist.get(sid) or {}
        tried = {str(q).strip() for q in (h.get("tried_queries") or [])}
        cand = [v for v in variants_of(sid, cfg) if v.strip() and v.strip() not in tried]
        if not cand:
            cand = [sid]
            incomplete = True
        else:
            incomplete = len(cand) < max_alias
        for i, q in enumerate(cand[:max_alias]):
            tasks.append({
                "subcategory_id": sid,
                "query": q,
                "round": ROUND_GAP,
                "priority": prio,
                "shortfall": short,
                "reason": reason,
                "variant_index": i,
                "variant_total_available": len(cand),
                "variants_incomplete": bool(incomplete and i == 0),
                "needs": short,
                "source_candidates": [getattr(s, "source_id", str(s)) for s in healthy],
                "note": ("该小类 0 件合格款，优先补搜" if prio == 0 else
                         "不足目标，继续补词/补页" if prio < 3 else
                         "已达目标，预算有余时才扩款"),
            })
    if not healthy:
        for t in tasks:
            t["blocked_reason"] = GAP_BLOCKED_AUTH
            t["source_candidates"] = []
    return tasks


def _gap_variants(cfg: dict):
    """补词变体：已确认别名 + 配置的检索变体；不凭空造词。"""
    alias_map = dict(cfg.get("query_variants") or {})

    def _f(sid: str, _cfg: dict) -> list:
        out = [sid]
        for v in (alias_map.get(sid) or []):
            if v not in out:
                out.append(v)
        return out
    return _f
