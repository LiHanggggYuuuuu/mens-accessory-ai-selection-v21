# -*- coding: utf-8 -*-
"""视觉评估的预算、公平选取与缓存（PRD §6.4、§8.1；T24/T25）。

修复 P04：原实现默认只处理前 15 件，排列靠后的商品没有评估机会。
V2：按小类**轮询公平选取**到预算上限；未入选的显式标记「未评估」，不静默截断。

缓存：相同图片 + 评估模型版本 + 提示词版本可复用；版本变化则失效，
旧版本证据仍可追溯（保留在缓存中，不删除）。
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field

CACHE_VERSION = "visual-cache-v1"


def cache_key(image_url: str, model_version: str, prompt_version: str) -> str:
    raw = "|".join([image_url or "", model_version or "", prompt_version or ""])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


@dataclass
class VisualPlan:
    selected: list = field(default_factory=list)      # [(product_key, image_url)]
    cached_hits: dict = field(default_factory=dict)   # product_key -> 缓存记录
    deferred: list = field(default_factory=list)      # 因预算未评估（显式）
    total_candidates: int = 0
    limit: int = 60

    def to_dict(self) -> dict:
        return {"total_candidates": self.total_candidates, "limit": self.limit,
                "selected": len(self.selected), "cached": len(self.cached_hits),
                "deferred": len(self.deferred),
                "deferred_keys": [k for k, _ in self.deferred]}


def _image_of(group) -> str | None:
    if isinstance(group, dict):
        for o in group.get("observations", []):
            imgs = o.get("image_urls") or []
            if imgs:
                return imgs[0]
        return None
    for o in getattr(group, "observations", []) or []:
        if o.image_urls:
            return o.image_urls[0]
    return None


def _key_of(group) -> str:
    return group["product_key"] if isinstance(group, dict) else group.product_key


def _sub_of(group) -> str:
    if isinstance(group, dict):
        return group.get("primary_subcategory_id") or ""
    return getattr(group, "primary_subcategory_id", "") or ""


def plan_visual(groups: list, *, limit: int, cache: dict | None = None,
                model_version: str = "qwen-vl-default",
                prompt_version: str = "prompt-v1") -> VisualPlan:
    """公平选取待评估商品；缓存命中不计入预算。

    选取策略：按小类轮询（每类先各取一件），直到达到上限——
    保证排列靠后的小类也有机会，而非只取前 N 件。
    """
    cache = cache or {}
    plan = VisualPlan(limit=limit)
    # 分组（保持输入顺序）
    buckets = {}
    order = []
    for g in groups:
        key = _key_of(g)
        img = _image_of(g)
        if not img:
            plan.deferred.append((key, "NO_IMAGE"))
            continue
        ck = cache_key(img, model_version, prompt_version)
        hit = cache.get(ck)
        if hit:
            plan.cached_hits[key] = hit
            continue
        sub = _sub_of(g)
        if sub not in buckets:
            buckets[sub] = []
            order.append(sub)
        buckets[sub].append((key, img))
    plan.total_candidates = sum(len(v) for v in buckets.values()) + len(plan.cached_hits)

    idx = 0
    while len(plan.selected) < limit:
        progressed = False
        for sub in order:
            if idx < len(buckets[sub]):
                plan.selected.append(buckets[sub][idx])
                progressed = True
                if len(plan.selected) >= limit:
                    break
        if not progressed:
            break
        idx += 1
    chosen = {k for k, _ in plan.selected} | set(plan.cached_hits.keys())
    for sub in order:
        for key, img in buckets[sub]:
            if key not in chosen:
                plan.deferred.append((key, "BUDGET_EXCEEDED"))
    return plan


# ---------- 缓存持久化 ----------

def load_cache(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            return {}
    return data.get("entries", {}) if isinstance(data, dict) else {}


def save_cache(path: str, entries: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    payload = {"cache_version": CACHE_VERSION, "entries": entries}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def store_result(cache: dict, image_url: str, model_version: str, prompt_version: str,
                 result: dict) -> str:
    """写入缓存并返回键。旧版本条目保留（可追溯）。"""
    ck = cache_key(image_url, model_version, prompt_version)
    cache[ck] = {
        "image_url": image_url, "model_version": model_version,
        "prompt_version": prompt_version, "result": result,
        "cache_version": CACHE_VERSION,
    }
    return ck


def lookup(cache: dict, image_url: str, model_version: str, prompt_version: str) -> dict | None:
    return cache.get(cache_key(image_url, model_version, prompt_version))


def version_changed(cache: dict, image_url: str, old_model: str, old_prompt: str,
                    new_model: str, new_prompt: str) -> bool:
    """模型/提示词版本变化 → 缓存失效（旧证据仍在 cache 中可追溯）。"""
    old = lookup(cache, image_url, old_model, old_prompt)
    new = lookup(cache, image_url, new_model, new_prompt)
    if old and not new:
        return True
    return False
