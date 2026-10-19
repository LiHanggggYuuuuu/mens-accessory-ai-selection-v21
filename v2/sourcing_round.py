# -*- coding: utf-8 -*-
"""按小类轮询 1688 货源（恢复方案 §5.4 / §8 任务 6）。

要解决的两个问题：
1. **优先级**：以前按关键词表顺序搜，额度耗在已有货源的类上，0 件的小类反而没搜。
   现在先搜「0 件」小类，再搜「不足目标件数」，最后才扩量。
2. **可恢复**：额度耗尽时不能什么都不说。每次搜索都落状态（code/候选数/时间），
   重跑只补未完成的类；退出时列出具体未完成项与原因。

配额语义（与 §5.3 的适配器一致）：
- EMPTY 也算**已完成**（真无匹配），不重复消耗额度；
- 只有 AUTH_REQUIRED / CLI_MISSING / UNSUPPORTED 触发熔断，其余可下次重试；
- 额度耗尽时剩余类标 BUDGET_EXHAUSTED，不再请求。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field

# 非中文小类 → 1688 搜索词（1688 是中文站，直接搜英文命中率极低）
QUERY_MAP = {
    "choker": "男士choker项圈",
    "bandana": "男士方巾头巾",
}

# 不需要加「男士」前缀（本身就是男性向或已含性别词）
_NO_PREFIX = ("男士", "男款", "男")

# 1688 搜索的**相关度闸门**：1688 的排序对长尾词很弱，实测「男士头巾」会返回
# 发带/礼帽/防晒帽。若不拦，这些会被当成该小类货源，重演「假供给」。
# 这里只做「品类词是否出现在标题里」的硬闸门；同款性由 match_level 单独判定。
SYNONYMS = {
    "头巾": ("头巾", "发带", "包头", "bandana", "方巾", "头套"),
    "bandana": ("bandana", "方巾", "头巾", "印花巾"),
    "口罩链": ("口罩", "挂绳", "防丢", "挂链"),
    "屁帘": ("屁帘", "尾饰", "后摆", "裙摆"),
    "肩章": ("肩章", "肩饰", "肩带"),
    "袖章": ("袖章", "臂章", "袖标"),
    "袖扣": ("袖扣", "袖钉", "法式扣"),
    "领针": ("领针", "领花", "胸针"),
    "领带夹": ("领带夹", "领夹", "领扣"),
    "口袋巾": ("口袋巾", "方巾", "胸巾"),
    "古巴链": ("古巴链", "古巴", "链条"),
    "蛇骨链": ("蛇骨链", "蛇骨", "链条"),
    "锁骨链": ("锁骨链", "项链", "颈链"),
    "毛衣链": ("毛衣链", "长项链", "项链"),
    "choker": ("choker", "项圈", "颈圈", "颈链"),
    "素圈": ("素圈", "戒指", "指环"),
    "印章戒": ("印章", "戒指", "指环"),
    "开口戒": ("开口", "戒指", "指环"),
    "手串": ("手串", "佛珠", "念珠"),
    "手环": ("手环", "手镯", "腕环"),
    "腕带": ("腕带", "手带", "护腕"),
    "护腕": ("护腕", "腕带", "运动护具"),
    "裤链": ("裤链", "腰链", "挂链"),
    "腰链": ("腰链", "裤链", "腰饰"),
    "钥匙链": ("钥匙链", "钥匙扣", "挂链"),
    "铆钉腰带": ("铆钉", "腰带", "皮带"),
    "潮袜": ("袜", "潮袜"),
    "徽章": ("徽章", "胸章", "别针"),
    "胸针": ("胸针", "别针", "胸花"),
    "眼镜链": ("眼镜链", "眼镜", "挂绳"),
    "钥匙扣": ("钥匙扣", "钥匙圈", "挂件"),
    "包挂": ("包挂", "挂件", "包饰"),
    "镜框": ("镜框", "眼镜框", "框架"),
    "眼镜框": ("眼镜框", "镜框", "框架"),
    "墨镜": ("墨镜", "太阳镜", "sunglass"),
    "手表": ("手表", "腕表", "watch"),
    "方巾": ("方巾", "bandana", "头巾", "丝巾"),
}

RELEVANT = "RELEVANT"
OFF_TOPIC = "OFF_TOPIC"


def apparel_conflict(title: str) -> bool:
    """商品本身是服装（不是配饰）。规则统一在 v2.taxonomy，避免两处定义漂移。"""
    from .taxonomy import is_apparel
    return is_apparel(title)


def match_keyword(title: str, sid: str) -> str | None:
    """返回命中的品类词；None 表示标题里完全没有该品类语义。"""
    text = str(title or "").lower()
    for kw in (sid, *SYNONYMS.get(sid, ())):
        if kw and str(kw).lower() in text:
            return str(kw)
    return None


def filter_relevant(rows: list, sid: str) -> tuple[list, int]:
    """按标题品类词过滤，返回 (保留行, 被剔除数)。被剔除行不进入货源清单。

    两道闸门：① 标题必须含该品类词（或其同义词）；② 商品本身不能是服装
    （「肩章夹克」「屁帘针织头巾」这类堆词标题不算该小类货源）。
    """
    kept, dropped = [], 0
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        title = str(row.get("source_shop") or "")
        kw = match_keyword(title, sid)
        # 1688 自带类目优先：实测「男士袖扣」会返回男式衬衫/风衣（搜索排序差），
        # 标题里可能不含品类词，靠类目字段能直接判掉服装
        if apparel_conflict(title) or apparel_conflict(str(row.get("source_category") or "")):
            dropped += 1
            continue
        if kw is None:
            dropped += 1
            continue
        kept.append({**row, "relevance": RELEVANT, "matched_keyword": kw})
    return kept, dropped

CACHE_TTL_HOURS = 168  # 7 天：1688 报价变动慢，缓存可省额度


def query_for(sid: str) -> str:
    """小类 id → 1688 搜索词。"""
    if sid in QUERY_MAP:
        return QUERY_MAP[sid]
    if any(p in sid for p in _NO_PREFIX):
        return sid
    if re.search(r"[\u4e00-\u9fff]", sid):
        return "男士" + sid
    return sid


def need_bucket(count: int, target: int) -> int:
    """0=完全没有（最优先） 1=不足目标 2=已达标。"""
    if count <= 0:
        return 0
    if count < target:
        return 1
    return 2


def plan(needs: dict, done: set, *, budget: int, target: int = 3) -> list[str]:
    """排优先级并截断到预算内。needs: {sid: 已有件数}。"""
    pending = [(need_bucket(int(needs.get(sid, 0)), target), sid)
               for sid in needs if sid not in done]
    pending.sort(key=lambda x: (x[0], x[1]))
    return [sid for _, sid in pending[: max(0, int(budget))]]


def exhausted(needs: dict, done: set, *, budget: int, target: int = 3) -> list[dict]:
    """预算耗尽时仍没搜的类，带优先级，供回执逐条列出。"""
    rest = plan(needs, done, budget=10 ** 9, target=target)[max(0, int(budget)):]
    return [{"subcategory_id": sid,
             "bucket": "NO_OFFER" if need_bucket(int(needs.get(sid, 0)), target) == 0
                       else "BELOW_TARGET"}
            for sid in rest]


@dataclass
class SubResult:
    subcategory_id: str
    query: str
    code: str
    count: int = 0
    offers: list = field(default_factory=list)
    message: str = ""
    relevant_count: int = 0     # 过品类词闸门后的条数
    off_topic: int = 0          # 标题不含该品类词、被剔除的条数

    def to_dict(self) -> dict:
        return {"subcategory_id": self.subcategory_id, "query": self.query,
                "code": self.code, "count": self.count,
                "relevant": self.relevant_count, "off_topic": self.off_topic,
                "message": self.message[:200]}


def run_round(needs: dict, done: set, search_fn, *, budget: int, per_sub: int = 3,
              target: int = 3, interval: float = 0.0, sleep_fn=None,
              stop_codes: set | None = None) -> tuple[list[SubResult], dict]:
    """执行一轮。search_fn(query) -> (Outcome, rows)。

    返回 (结果列表, 汇总)。汇总含 stopped_by / skipped，便于回执如实披露。
    """
    sleep_fn = sleep_fn or time.sleep
    stop_codes = stop_codes if stop_codes is not None else {
        "AUTH_REQUIRED", "CLI_MISSING", "UNSUPPORTED"}
    picks = plan(needs, done, budget=budget, target=target)
    results: list[SubResult] = []
    stopped_by = None
    for i, sid in enumerate(picks):
        if i > 0 and interval:
            sleep_fn(interval)
        q = query_for(sid)
        oc, rows = search_fn(q)
        results.append(SubResult(subcategory_id=sid, query=q, code=oc.code,
                                 count=len(rows), offers=rows[:per_sub],
                                 message=getattr(oc, "message", "") or ""))
        if oc.code in stop_codes:
            stopped_by = oc.code
            break
    done_set = set(done) | {r.subcategory_id for r in results}
    skipped = [r for r in results if False]  # 占位：熔断后用 exhausted 计算
    summary = {
        "requested": len(picks),
        "executed": len(results),
        "stopped_by": stopped_by,
        "skipped_after_stop": max(0, len(picks) - len(results)),
        "not_planned": exhausted(needs, done_set, budget=0, target=target),
        "by_code": {},
    }
    for r in results:
        summary["by_code"][r.code] = summary["by_code"].get(r.code, 0) + 1
    return results, summary


# ---------------- 缓存（省额度，避免同一查询反复花钱） ----------------

def _cache_key(query: str) -> str:
    return hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]


def load_cache(cache_dir: str, query: str, ttl_hours: float = CACHE_TTL_HOURS,
               now: float | None = None) -> dict | None:
    path = os.path.join(cache_dir, _cache_key(query) + ".json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    ts = float(data.get("cached_at") or 0)
    now = time.time() if now is None else now
    if ttl_hours is not None and now - ts > ttl_hours * 3600:
        return None
    return data


def save_cache(cache_dir: str, query: str, code: str, items: list,
               now: float | None = None) -> str:
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, _cache_key(query) + ".json")
    payload = {"query": query, "code": code, "items": items,
               "cached_at": time.time() if now is None else now}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    return path


def load_state(path: str) -> dict:
    if not path or not os.path.exists(path):
        return {"subs": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"subs": {}}
    if not isinstance(data.get("subs"), dict):
        data["subs"] = {}
    return data


def save_state(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    state = dict(state or {})
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def merge_offers(existing: list, new_rows: list, sid: str, query: str,
                 per_sub: int = 3) -> list:
    """同小类去重（按 offer_url），保留最低价，最多 per_sub 条。"""
    seen = {}
    for row in list(existing) + list(new_rows):
        if not isinstance(row, dict):
            continue
        url = row.get("offer_url") or ""
        key = url or (row.get("source_shop") or "", row.get("sourcing_cost"))
        cost = row.get("sourcing_cost")
        if key in seen:
            old = seen[key]
            if cost is not None and (old.get("sourcing_cost") is None
                                     or cost < old.get("sourcing_cost")):
                seen[key] = {**old, **row}
            continue
        seen[key] = {**row, "subcategory_id": sid, "query": query}
    rows = sorted(seen.values(),
                  key=lambda r: (r.get("sourcing_cost") is None,
                                 r.get("sourcing_cost") or 0))
    out = []
    for r in rows[:per_sub]:
        # 搜索观察值：只有品类词证据，**不是**目标商品的同款采购价。
        # 显式定级，避免下游把「同小类最低价」当成商品级成本（恢复方案 §5.5）
        out.append({**r, "match_level": "CATEGORY_REFERENCE",
                    "evidence_type": "KEYWORD_CATEGORY",
                    "match_note": "1688 搜索观察值，未核实与本店商品同款"})
    return out
