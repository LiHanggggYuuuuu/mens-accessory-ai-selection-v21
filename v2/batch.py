# -*- coding: utf-8 -*-
"""批次生命周期编排（PRD FR-07 §11.1、FR-02 §6.3）。

状态：PLANNED → COLLECTING → ENRICHING → ANALYZING → COMPLETED / PARTIAL / FAILED；
PAUSED 可从运行阶段进入并保留 resume_stage。

- 同批成功任务不重跑；恢复时租约过期的 RUNNING 退回 PENDING。
- 单来源故障不阻塞其他来源（熔断只针对该来源）。
- 停止条件：达到页上限 / 无下一页 / 目标满足 / 两页连续无新增 / 预算或时间耗尽，均记录 stop_reason。
- EMPTY 只在结构有效时成立；某页错误保留该页任务，不把后续页整体判空。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid

from . import config_v2
from .categories import Registry, STATUS_UNCLASSIFIED
from .collectors import adapter_for, items_to_observations
from .errors import (ACCESS_BLOCKED, AUTH_REQUIRED, BUDGET_EXHAUSTED, EMPTY,
                     INVALID_RESPONSE, NETWORK_ERROR, OK, RATE_LIMITED,
                     SKIPPED, TIME_EXHAUSTED, UNSUPPORTED)
from .identity import dedupe
from .normalize import now_iso
from .planner import (Budget, PURPOSE_SOURCING, ROUND_BASE, ROUND_EXPLORE, ROUND_GAP,
                      ROUND_SOURCING, build_plan, interleaved, sourcing_sources)
from .registry import load_sources
from .schemas import (API_OBSERVED, BATCH_COLLECTING, BATCH_COMPLETED, BATCH_FAILED,
                      BATCH_PARTIAL, BATCH_PAUSED, BATCH_PLANNED, SCHEMA_VERSION, TASK_EMPTY,
                      TASK_FAILED, TASK_SKIPPED, TASK_SUCCEEDED, batch_record, valid_batch_id)
from .store import BatchDir, Store, batch_lock

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def new_batch_id(prefix: str = "B") -> str:
    return f"{prefix}{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:4]}"


def _is_sourcing_task(t) -> bool:
    """货源轮任务判定。

    只依赖**已落库的 round_name**（`purpose` 不是列，从库里读回会丢）。
    货源轮产出的是品类参考报价，绝不能混进候选商品池。
    """
    return (t.get("round_name") or t.get("round")) == ROUND_SOURCING


def _bd(batch_id: str, root: str | None = None) -> BatchDir:
    """批次目录（root 可注入，便于测试隔离）。"""
    return BatchDir(batch_id, root) if root else BatchDir(batch_id)


# ---------------- 计划 ----------------

def plan_batch(batch_id: str, *, store: Store, cfg: dict | None = None,
               reg: Registry | None = None, categories: list | None = None,
               profile: str = "balanced", sources: list | None = None,
               batches_root: str | None = None) -> dict:
    """生成批次配置快照 + 分类快照 + 计划（plan 无网络副作用）。"""
    from .categories import load_registry, registry_hash
    if not valid_batch_id(batch_id):
        raise ValueError(f"非法 batch_id: {batch_id!r}")
    cfg = cfg or config_v2.v2_config()
    reg = reg or load_registry()
    srcs = sources or load_sources()
    bdir = _bd(batch_id, batches_root)
    bdir.create()

    with open(bdir.config_snapshot_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2, default=str)
    with open(bdir.category_snapshot_path, "w", encoding="utf-8") as f:
        json.dump({"enabled_subcategories": reg.enabled_subcategory_ids(),
                   "enabled_majors": reg.enabled_major_ids(),
                   "blocked": reg.blocked, "hash": registry_hash()},
                  f, ensure_ascii=False, indent=2)

    plan = build_plan(batch_id, reg, srcs, cfg, categories=categories)
    plan.meta["profile"] = profile
    with open(bdir.plan_path, "w", encoding="utf-8") as f:
        json.dump(plan.to_dict(), f, ensure_ascii=False, indent=2)

    store.upsert_batch({**batch_record(batch_id, config_hash=config_v2.config_hash(cfg),
                                       category_pool_hash=registry_hash(),
                                       scopes={"categories": categories, "profile": profile}),
                        "config_snapshot": cfg,
                        "category_snapshot": {"enabled_subcategories":
                                              reg.enabled_subcategory_ids()}})
    added = store.add_tasks(plan.tasks)
    existing = len(store.list_tasks(batch_id))
    # 落库自检：计划数必须等于「本批任务总数」。若不等，说明主键冲突被吞掉了
    # （历史上用 INSERT OR IGNORE 时表现为 planned=16 / added=0 / db=0 且不报错）。
    if existing != len(plan.tasks):
        raise RuntimeError(
            f"计划落库不一致：批次 {batch_id} 计划 {len(plan.tasks)} 条，"
            f"库内仅 {existing} 条（本次新增 {added}）。疑似任务主键跨批次冲突。")
    bdir.write_manifest({"planned_tasks": len(plan.tasks), "task_rows_added": added,
                         "task_rows_in_batch": existing})
    return {"batch_id": batch_id, "plan": plan.to_dict(), "tasks_added": added,
            "tasks_in_batch": existing, "plan_path": bdir.plan_path}


# ---------------- 采集 ----------------

def _load_groups_state(bdir: BatchDir) -> dict:
    p = os.path.join(bdir.checkpoints_dir, "groups.json")
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"groups": [], "depth": {}, "seen": {}}


def _save_groups_state(bdir: BatchDir, state: dict) -> None:
    os.makedirs(bdir.checkpoints_dir, exist_ok=True)
    p = os.path.join(bdir.checkpoints_dir, "groups.json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, default=str)
    os.replace(tmp, p)


def collect(batch_id: str, *, store: Store | None = None, cfg: dict | None = None,
            reg: Registry | None = None, resume: bool = False, categories: list | None = None,
            fixture_dir: str | None = None, sources: list | None = None,
            max_requests: int | None = None, time_limit_seconds: int | None = None,
            batches_root: str | None = None) -> dict:
    """执行采集（含缺口补抓）。`--resume` 时沿用同批配置快照，不偷偷换规则。"""
    from .categories import load_registry
    from .enrich import import_source_offers
    store = store or Store()
    bdir = _bd(batch_id, batches_root)
    if not os.path.isdir(bdir.path):
        raise FileNotFoundError(f"批次目录不存在，请先 plan: {bdir.path}")

    cfg = cfg or _load_config_snapshot(bdir) or config_v2.v2_config()
    reg = reg or load_registry()
    srcs = sources or load_sources()

    # 恢复：租约过期的 RUNNING 退回 PENDING
    reset = store.reset_expired_running(batch_id)
    if not resume:
        # 同批成功任务不重跑（由 claim_task 保证）；此处仅记录状态
        pass
    store.set_batch_status(batch_id, BATCH_COLLECTING, "collect")

    tasks = store.list_tasks(batch_id)
    if categories:
        from .categories import resolve_category
        wanted = set()
        for c in categories:
            r = resolve_category(c, reg)
            if r.subcategory_id is None:
                raise ValueError(f"非法或歧义品类: {c!r}")
            wanted.add(r.subcategory_id)
        tasks = [t for t in tasks if t.get("subcategory_id") in wanted]
    if not resume:
        tasks = [t for t in tasks if t.get("status") == "PENDING"]

    budget = Budget(total=int(cfg.get("total_request_budget", 300)),
                    enrich_reserve=int(cfg.get("enrich_reserve", 50)),
                    explore_ratio=float(cfg.get("explore_budget_ratio", 0.10)))
    budget.used = store.request_count(batch_id) if resume else 0
    if max_requests is not None:
        budget.total = min(budget.total, budget.used + max_requests)

    deadline = time.time() + (time_limit_seconds
                              if time_limit_seconds is not None
                              else int(cfg.get("soft_time_limit_minutes", 15)) * 60)
    target = int(cfg.get("target_per_subcategory", 3))
    max_retries = int(cfg.get("max_retries", 2))

    state = _load_groups_state(bdir)
    groups_by_key = {g["product_key"]: g for g in state.get("groups", [])}
    depth = state.get("depth", {})
    seen_digest = state.get("seen", {})       # task_id -> 页内商品键列表
    empty_streak = {}                          # (sub, source) -> 连续无新增页数

    ordered = interleaved(tasks)
    owner = f"pid-{os.getpid()}-{uuid.uuid4().hex[:6]}"

    counts = {"ok": 0, "empty": 0, "blocked": 0, "failed": 0, "skipped": 0,
              "budget_exhausted": 0, "time_exhausted": 0}
    circuit = set()          # 已熔断来源
    observations_new = []
    stopped_reason = ""

    adapters = {}
    for s in srcs:
        kw = {"fixture_dir": fixture_dir}
        if s.source_id not in ("shopme", "taobao_union", "jd_union", "pdd_union",
                               "alibaba_1688", "yiwugo", "content_search"):
            continue
        adapters[s.source_id] = adapter_for(s.source_id, **kw)

    for t in ordered:
        tid = t["task_id"]
        sid = t.get("source_id")
        sub = t.get("subcategory_id") or ""
        # 来源熔断
        if sid in circuit:
            store.update_task(tid, status=TASK_SKIPPED, error_code=AUTH_REQUIRED,
                              stop_reason="SOURCE_CIRCUIT_OPEN")
            counts["skipped"] += 1
            continue
        # 目标已满足（仅商品发现任务）：货源轮的任务不服务「候选数量」目标，
        # 深度达标不代表货源价已采到——漏掉它利润维就没品类参考价（LIVE_T34 实测踩过）
        if sub and not _is_sourcing_task(t) and depth.get(sub, 0) >= target:
            store.update_task(tid, status=TASK_SKIPPED, stop_reason="TARGET_MET")
            counts["skipped"] += 1
            continue
        # 两页连续无新增（仅商品发现任务）：货源轮一条报价就可能有用，不受此限
        if not _is_sourcing_task(t) and empty_streak.get((sub, sid), 0) >= 2:
            store.update_task(tid, status=TASK_SKIPPED, stop_reason="NO_NEW_IN_TWO_PAGES")
            counts["skipped"] += 1
            continue
        # 预算 / 时间
        if budget.remaining() <= 0:
            store.update_task(tid, status=TASK_SKIPPED, error_code=BUDGET_EXHAUSTED,
                              stop_reason=BUDGET_EXHAUSTED)
            stopped_reason = BUDGET_EXHAUSTED
            counts["budget_exhausted"] += 1
            continue
        if time.time() > deadline:
            store.update_task(tid, status=TASK_SKIPPED, error_code=TIME_EXHAUSTED,
                              stop_reason=TIME_EXHAUSTED)
            stopped_reason = TIME_EXHAUSTED
            counts["time_exhausted"] += 1
            continue
        if not store.claim_task(tid, owner, ttl=max(120, int(time_limit_seconds or 900))):
            continue

        adapter = adapters.get(sid)
        if adapter is None:
            store.update_task(tid, status=TASK_SKIPPED, error_code=UNSUPPORTED,
                              stop_reason="NO_ADAPTER")
            counts["skipped"] += 1
            continue

        page = int((t.get("pagination") or {}).get("page") or 1)
        page_size = int(t.get("page_size") or cfg.get("page_size", 20))
        attempt = 0
        res = None
        while True:
            attempt += 1
            if not budget.consume(1):
                res = None
                break
            store.log_request(batch_id, sid, "collect")
            res = adapter.search(t["query"], page=page, page_size=page_size)
            if res.code in (RATE_LIMITED, NETWORK_ERROR) and attempt <= max_retries:
                delay = _retry_delay(attempt, cfg, res.retry_after)
                time.sleep(min(delay, 5))     # 上限 5s，避免测试/联调长时间阻塞
                continue
            break
        if res is None:
            store.update_task(tid, status=TASK_SKIPPED, error_code=BUDGET_EXHAUSTED,
                              stop_reason=BUDGET_EXHAUSTED)
            counts["budget_exhausted"] += 1
            continue

        store.update_task(tid, attempts=attempt)
        if res.code == OK:
            raw_ref = ""
            try:
                # raw 写入后不原地修改：文件名含尝试序号，避免覆盖历史原始响应
                raw_ref = bdir.write_raw(sid, f"{tid}_p{page}_a{attempt}.json", res.items,
                                         overwrite=False)
            except FileExistsError:
                try:
                    raw_ref = bdir.write_raw(sid, f"{tid}_p{page}_a{attempt}.json", res.items,
                                             overwrite=True)
                except (OSError, ValueError):
                    raw_ref = ""
            except (OSError, ValueError):
                raw_ref = ""

            # —— 货源轮：产出的是「品类参考报价」，不进候选商品池 ——
            # 这类来源拿不到单品身份，只能作为利润维的弱证据（PRD FR-04 §8.3）。
            # 绝不能把它混进 obs：否则要么污染候选（用货源价当商品价），
            # 要么被当成 0 候选、把「查到了但没身份」误读成「该类目没货」。
            if _is_sourcing_task(t):
                imp = import_source_offers(batch_id, store=store, items=res.items,
                                           source_id=sid, platform=adapter.platform or "",
                                           reg=reg, category_hint=sub or "",
                                           raw_ref=raw_ref)
                stop = None
                if not res.items:
                    stop = "EMPTY_ITEMS_FIELD"
                elif not imp["offers"]:
                    stop = "NO_USABLE_QUOTE"        # 有条目但解析不出报价（不静默）
                store.update_task(tid, status=TASK_SUCCEEDED, records=len(res.items),
                                  new_items=imp["offers"], stop_reason=stop or "",
                                  error_code="")
                counts["ok"] += 1
                counts["sourcing_offers"] = counts.get("sourcing_offers", 0) + imp["offers"]
                counts["sourcing_rejected"] = counts.get("sourcing_rejected", 0) + imp["rejected"]
                continue

            obs = items_to_observations(res.items, source_id=sid, batch_id=batch_id,
                                        reg=reg, raw_ref=raw_ref,
                                        default_subcategory_id=sub or None)
            observations_new.extend(obs)
            # 用去重器累积（含历史观察，保证同商品多源只算一件）
            merged = _merge_observations(list(_iter_group_observations(groups_by_key.values())),
                                         obs)
            prev_keys = set(seen_digest.get("__all__", []))
            groups_by_key = {g.product_key: _group_to_dict(g) for g in merged.groups}
            now_keys = set(groups_by_key.keys())
            newly = len(now_keys - prev_keys)
            seen_digest["__all__"] = sorted(now_keys)
            depth = _recount_depth(groups_by_key, reg)
            empty_streak[(sub, sid)] = 0 if newly > 0 else empty_streak.get((sub, sid), 0) + 1
            stop = None
            if newly == 0 and empty_streak[(sub, sid)] >= 2:
                stop = "NO_NEW_IN_TWO_PAGES"
            if sub and depth.get(sub, 0) >= target:
                stop = "TARGET_MET"
            # 拿到响应≠拿到候选：条目缺平台身份/标题时不会产生候选。
            # 这种「静默 0 产出」必须显式说明，否则会被读成「查过了，没有」。
            if len(obs) == 0 and res.items:
                stop = "NO_IDENTITY_IN_RESPONSE"
                counts["no_candidate"] = counts.get("no_candidate", 0) + 1
            elif len(obs) == 0 and not res.items:
                stop = "EMPTY_ITEMS_FIELD"
            store.update_task(tid, status=TASK_SUCCEEDED, records=len(res.items),
                              new_items=newly, stop_reason=stop or "", error_code="")
            counts["ok"] += 1
        elif res.code == EMPTY:
            store.update_task(tid, status=TASK_EMPTY, records=0, stop_reason="EMPTY_PAGE",
                              error_code="")
            counts["empty"] += 1
            empty_streak[(sub, sid)] = empty_streak.get((sub, sid), 0) + 1
        elif res.code in (AUTH_REQUIRED, ACCESS_BLOCKED):
            circuit.add(sid)
            store.update_task(tid, status="BLOCKED", error_code=res.code,
                              stop_reason=res.message[:200])
            counts["blocked"] += 1
        elif res.code == UNSUPPORTED:
            store.update_task(tid, status=TASK_SKIPPED, error_code=UNSUPPORTED,
                              stop_reason=res.message[:200])
            counts["skipped"] += 1
        else:
            store.update_task(tid, status=TASK_FAILED, error_code=res.code,
                              stop_reason=res.message[:200])
            counts["failed"] += 1

    # 落盘
    groups = list(groups_by_key.values())
    state = {"groups": groups, "depth": depth, "seen": seen_digest}
    _save_groups_state(bdir, state)
    _persist_groups(store, batch_id, groups)
    bdir.save_budget_state({**budget.state(), "stopped_reason": stopped_reason})
    bdir.write_manifest({"collected": counts, "valid_groups": len(groups)})

    counts_all = store.task_counts(batch_id)
    incomplete = (counts["failed"] + counts["blocked"] + counts["budget_exhausted"]
                  + counts["time_exhausted"])
    if counts_all.get("total", 0) == 0:
        status = BATCH_COMPLETED
    elif incomplete == 0:
        status = BATCH_COMPLETED
    else:
        status = BATCH_PARTIAL
    store.set_batch_status(batch_id, status, "" if status == BATCH_COMPLETED else "collect")
    return {"batch_id": batch_id, "status": status, "counts": counts,
            "task_counts": counts_all, "groups": len(groups), "depth": depth,
            "budget": budget.state(), "stopped_reason": stopped_reason}


def _retry_delay(attempt: int, cfg: dict, retry_after: float | None) -> float:
    from .errors import retry_delay
    backoff = tuple(cfg.get("retry_backoff_seconds") or [2, 4])
    return retry_delay(attempt, backoff=backoff, jitter=0.1, retry_after=retry_after)


def _iter_group_observations(groups):
    for g in groups:
        for o in _dict_group_observations(g):
            yield o


def _dict_group_observations(g):
    from .identity import Observation
    for o in g.get("observations", []):
        yield Observation(source_id=o.get("source_id", ""), platform=o.get("platform", ""),
                          platform_product_id=o.get("platform_product_id"),
                          product_url=o.get("product_url"), title=o.get("title", ""),
                          price_raw=o.get("price_raw", ""), sales_raw=o.get("sales_raw", ""),
                          image_urls=list(o.get("image_urls") or []),
                          primary_subcategory_id=o.get("primary_subcategory_id"),
                          secondary_subcategory_ids=list(o.get("secondary_subcategory_ids") or []),
                          classification_status=o.get("classification_status", STATUS_UNCLASSIFIED),
                          observed_at=o.get("observed_at", ""), batch_id=o.get("batch_id", ""),
                          raw_ref=o.get("raw_ref", ""), extras=o.get("extras") or {})


def _merge_observations(existing_obs: list, new_obs: list):
    return dedupe(list(existing_obs) + list(new_obs))


def _group_to_dict(g) -> dict:
    return {
        "product_key": g.product_key, "identity_method": g.identity_method,
        "platform": g.platform, "platform_product_id": g.platform_product_id,
        "canonical_url": g.canonical_url, "title": g.title,
        "primary_subcategory_id": g.primary_subcategory_id,
        "secondary_subcategory_ids": list(g.secondary_subcategory_ids or []),
        "classification_status": g.classification_status, "style_group_id": g.style_group_id,
        "observations": [{"source_id": o.source_id, "platform": o.platform,
                          "platform_product_id": o.platform_product_id,
                          "product_url": o.product_url, "title": o.title,
                          "price_raw": o.price_raw, "sales_raw": o.sales_raw,
                          "image_urls": list(o.image_urls or []),
                          "primary_subcategory_id": o.primary_subcategory_id,
                          "secondary_subcategory_ids": list(o.secondary_subcategory_ids or []),
                          "classification_status": o.classification_status,
                          "observed_at": o.observed_at, "batch_id": o.batch_id,
                          "raw_ref": o.raw_ref, "extras": o.extras or {},
                          "source_count": 1} for o in g.observations],
    }


def _recount_depth(groups_by_key: dict, reg: Registry) -> dict:
    depth = {sid: 0 for sid in reg.enabled_subcategory_ids()}
    for g in groups_by_key.values():
        sid = g.get("primary_subcategory_id")
        if sid in depth:
            depth[sid] += 1
    return depth


def _persist_groups(store: Store, batch_id: str, groups: list) -> None:
    from .identity import ProductGroup
    objs = []
    for g in groups:
        pg = ProductGroup(product_key=g["product_key"], identity_method=g.get("identity_method", ""),
                          platform=g.get("platform", ""),
                          platform_product_id=g.get("platform_product_id"),
                          canonical_url=g.get("canonical_url"), title=g.get("title", ""),
                          primary_subcategory_id=g.get("primary_subcategory_id"),
                          secondary_subcategory_ids=list(g.get("secondary_subcategory_ids") or []),
                          classification_status=g.get("classification_status", STATUS_UNCLASSIFIED),
                          style_group_id=g.get("style_group_id"))
        pg.observations = list(_dict_group_observations(g))
        objs.append(pg)
    store.upsert_products(batch_id, objs)
    store.insert_observations(batch_id, objs)
    return objs


def load_groups(batch_id: str, batches_root: str | None = None) -> list:
    """读取批次已采集的商品组（dict 形式）。"""
    bdir = _bd(batch_id, batches_root)
    return _load_groups_state(bdir).get("groups", [])


def _load_config_snapshot(bdir: BatchDir) -> dict | None:
    if os.path.exists(bdir.config_snapshot_path):
        with open(bdir.config_snapshot_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


# ---------------- 导入 ----------------

def import_data(batch_id: str, files: list, *, source_id: str = "manual_import",
                store: Store | None = None, reg: Registry | None = None,
                default_platform: str | None = None, batches_root: str | None = None) -> dict:
    """导入授权文件到指定批次（不触发审核）。"""
    from .categories import load_registry
    from .importer import import_file
    store = store or Store()
    reg = reg or load_registry()
    bdir = _bd(batch_id, batches_root)
    bdir.create()
    all_obs = []
    summary = {"batch_id": batch_id, "source_id": source_id, "files": []}
    for path in files:
        raw_ref = ""
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                payload = f.read()
            import csv as _csv
            import io as _io
            parsed = (_csv.DictReader(_io.StringIO(payload)) if path.lower().endswith(".csv")
                      else None)
            raw_obj = [dict(r) for r in parsed] if parsed else json.loads(payload)
            raw_ref = bdir.write_raw(source_id, os.path.basename(path).replace(".", "_") + ".json",
                                     raw_obj, overwrite=True)
        except Exception:  # noqa: BLE001
            raw_ref = ""
        res = import_file(path, source_id=source_id, batch_id=batch_id, reg=reg,
                          default_platform=default_platform, raw_ref=raw_ref)
        all_obs.extend(res.observations)
        summary["files"].append(res.to_dict())
    state = _load_groups_state(bdir)
    existing = list(_iter_group_observations(state.get("groups", [])))
    merged = dedupe(existing + all_obs)
    groups = [_group_to_dict(g) for g in merged.groups]
    _save_groups_state(bdir, {"groups": groups, "depth": _recount_depth({g["product_key"]: g for g in groups}, reg),
                              "seen": state.get("seen", {})})
    _persist_groups(store, batch_id, groups)
    bdir.write_manifest({"imported_files": len(files), "groups": len(groups)})
    summary["groups"] = len(groups)
    summary["imported"] = sum(f["imported"] for f in summary["files"])
    summary["quarantined"] = sum(f["quarantined"] for f in summary["files"])
    return summary


def status(batch_id: str, store: Store | None = None,
           batches_root: str | None = None) -> dict:
    store = store or Store()
    rec = store.get_batch(batch_id)
    if not rec:
        return {"batch_id": batch_id, "exists": False}
    bdir = _bd(batch_id, batches_root)
    groups = load_groups(batch_id, batches_root)
    return {"batch_id": batch_id, "exists": True, "status": rec.get("status"),
            "created_at": rec.get("created_at"), "resume_stage": rec.get("resume_stage"),
            "tasks": store.task_counts(batch_id), "groups": len(groups),
            "budget": bdir.budget_state(),
            "manifest": bool(os.path.exists(bdir.manifest_path))}


# ---------------- 分析与报告 ----------------

def _host_of(url) -> str:
    """取 URL 主机名，用于比对搜索链接与详情链接是否同域。"""
    m = re.match(r"^https?://([^/]+)", str(url or ""))
    return m.group(1).lower() if m else ""


def _price_of(group: dict) -> tuple[str | None, str | None, str | None]:
    """从观察中取价格区间与币种。"""
    for o in group.get("observations", []):
        ex = o.get("extras") or {}
        return ex.get("price_low"), ex.get("price_high"), "CNY"
    return None, None, None


def _offer_get(offer: dict | None, key: str, default=None):
    """读 offer 字段：兼容「列字段」与「payload JSON（整条 offer 序列化）」两层。"""
    if not offer:
        return default
    v = offer.get(key)
    if v not in (None, ""):
        return v
    raw = offer.get("payload")
    if isinstance(raw, str):
        try:
            p = json.loads(raw)
        except json.JSONDecodeError:
            p = {}
    elif isinstance(raw, dict):
        p = raw
    else:
        p = {}
    if p.get(key) not in (None, ""):
        return p[key]
    inner = p.get("payload")
    if isinstance(inner, dict) and inner.get(key) not in (None, ""):
        return inner[key]
    return default


def analyze(batch_id: str, *, store: Store | None = None, reg: Registry | None = None,
            cfg: dict | None = None, link_map: dict | None = None,
            visual_map: dict | None = None, trend_index: dict | None = None,
            content_map: dict | None = None, quality_map: dict | None = None,
            batches_root: str | None = None, exemptions_path: str | None = None,
            source_health: dict | None = None, data_batch_id: str | None = None) -> dict:
    """把采集结果转成评估与三份报告（不触发人工审核）。

    `data_batch_id`：**离线派生批次**专用（V2.1 §13 / M4）。
    给定时从该批次读采集结果、证据、货源、任务，却把报告写进 `batch_id` 自己的目录——
    旧批次一行不改，也不会被新口径「追认」成新鲜在售（旧观测仍按 7 天规则判 STALE）。
    """
    from . import pricing, reports, scoring, selection as sel21, taxonomy
    from .categories import load_registry
    from .coverage import (compute_coverage, compute_v21_coverage, gap_reasons,
                           selection_status, sourcing_status, three_tier_coverage)
    from .enrich import load_maps_from_evidence, size_spec_of
    from .schemas import (CLASS_CONFIRMED, CLASS_ALIAS, Assessment)
    from .normalize import now_iso

    store = store or Store()
    bdir = _bd(batch_id, batches_root)
    # 派生批次：数据取自源批次，产物落在本批次目录（不覆盖源批次）
    src_id = data_batch_id or batch_id
    cfg = cfg or _load_config_snapshot(bdir) or config_v2.v2_config()
    reg = reg or load_registry()
    groups = load_groups(src_id, batches_root)
    tasks = store.list_tasks(src_id)
    # 证据库是唯一事实来源：调用方未显式传入时，从 v2_evidence 重建三个 map，
    # 避免「命令行重跑 analyze」把已补的证据悄悄丢掉。
    # link_map 一律经 link_trust 门禁（方法验收/有效期/撤销）裁决，INC-20261018。
    from . import link_trust
    from_ev = load_maps_from_evidence(store, src_id, cfg=cfg)
    link_trust_notes: list = []
    if link_map is not None:
        link_map, ext_notes = link_trust.verify_external_link_map(link_map,
                                                                  from_ev["link_map"])
        link_trust_notes.extend(ext_notes)
    else:
        link_map = from_ev["link_map"]
    visual_map = visual_map if visual_map is not None else from_ev["visual_map"]
    quality_map = quality_map if quality_map is not None else from_ev["quality_map"]
    # Shopme 免鉴权详情（seo-summary）：真实平台链接、价格、多图、变体/在库数。
    # 用于修正「搜索给 item.taobao.com、真实是 detail.tmall.com」的域名错配，
    # 以及补齐图片与价格区间（/mcp/goods/detail 仍需官方 key）。
    shopme_map = from_ev.get("shopme_map") or {}
    trend_index = trend_index or {}
    content_map = content_map or {}
    quality_map = quality_map or {}
    blocked = set(cfg.get("blocked_categories") or []) | set(reg.blocked)
    offers = store.list_offers(src_id)
    offers_by_key: dict = {}
    for o in offers:
        offers_by_key.setdefault(o.get("product_key"), []).append(o)

    # 覆盖度与缺口**先算**，避免用上一批次的 _gaps 给本批商品打 subcategory_gap 标记
    target = int(cfg.get("target_per_subcategory", 3))
    cvg = compute_coverage([], reg, tasks, target=target)
    cvg["depth"] = _recount_depth({g["product_key"]: g for g in groups}, reg)
    cvg["depth_shortfall"] = {s: target - cvg["depth"].get(s, 0)
                              for s in reg.enabled_subcategory_ids()
                              if cvg["depth"].get(s, 0) < target}
    gaps = cvg["depth_shortfall"]
    cvg["covered_majors"] = sorted({reg.major_of(g.get("primary_subcategory_id")) for g in groups
                                    if reg.major_of(g.get("primary_subcategory_id"))})
    cvg["uncovered_majors"] = [m for m in reg.enabled_major_ids() if m not in cvg["covered_majors"]]
    cvg["valid_candidates"] = len(groups)
    cvg["enabled_subcategories"] = len(reg.enabled_subcategory_ids())
    cvg["enabled_majors"] = len(reg.enabled_major_ids())
    # compute_coverage 收到的是空商品组列表，依赖 groups 的指标会算成 0；
    # 这里用本批真实 tasks / groups 重算，避免报告出现「400%」或
    # 「大类覆盖 0%」却同时写「未覆盖：（无）」这类自相矛盾。
    cvg["factual_plan_coverage"] = cvg.get("plan_coverage")
    enabled_subs_all = reg.enabled_subcategory_ids()
    enabled_majors_all = reg.enabled_major_ids()
    n_sub = max(1, len(enabled_subs_all))
    planned_subs = {t.get("subcategory_id") for t in tasks if t.get("subcategory_id")}
    cvg["plan_coverage"] = min(1.0, len(planned_subs) / n_sub)
    cvg["plan_coverage_detail"] = {
        "planned": len(planned_subs),
        "blocked_plan": len([t for t in tasks
                             if t.get("status") == "BLOCKED" and t.get("subcategory_id")]),
        "total": len(enabled_subs_all)}
    cvg["subcategory_meet_rate"] = round(
        sum(1 for s in enabled_subs_all if cvg["depth"].get(s, 0) >= target) / n_sub, 4)
    cvg["major_coverage"] = round(
        len(cvg["covered_majors"]) / len(enabled_majors_all), 4) if enabled_majors_all else 0.0

    records = []
    assessments = []
    # V2.1：选款判定要看**原始证据时点**（超期=STALE），不能用 link_map
    # 过滤后的结果——那样过期证据会变成「没有证据」，两者结论不同。
    from .identity import (DEDUP_CLUSTER_MERGED, DEDUP_SUSPECTED, DEDUP_UNIQUE,
                           style_cluster_key)
    evidence_by_key: dict = {}
    for e in store.list_evidence(src_id):
        evidence_by_key.setdefault(e.get("product_key"), []).append(e)
    cluster_subs: dict = {}
    cluster_n: dict = {}
    for g in groups:
        img = None
        for o in g.get("observations", []):
            if (o.get("image_urls") or []):
                img = o["image_urls"][0]
                break
        cid = style_cluster_key(g.get("title"), img)
        if not cid:
            continue
        cluster_n[cid] = cluster_n.get(cid, 0) + 1
        cluster_subs.setdefault(cid, set()).add(g.get("primary_subcategory_id"))
    analyze_now = now_iso()
    # 可评估率直接从本批 groups 统计（compute_coverage 收到的是空组列表，
    # 它内部的 with_image/with_price 恒 0，会误报「全部无图无价」）
    with_image = with_price = 0
    for g in groups:
        sub = g.get("primary_subcategory_id") or ""
        key = g["product_key"]
        title = g.get("title") or ""
        plat = g.get("platform") or ""
        url = None
        image = None
        for o in g.get("observations", []):
            if o.get("product_url") and not url:
                url = o["product_url"]
            imgs = o.get("image_urls") or []
            if imgs and not image:
                image = imgs[0]
        p_low, p_high, cur = _price_of(g)
        if image:
            with_image += 1
        if p_low is not None:
            with_price += 1
        trend = trend_index.get(sub) or {}
        # 质量证据：商品级优先，品类级兜底（品类级必须标记 reputation_scope）
        q = dict(quality_map.get(key) or {})
        cat_q = quality_map.get(f"sub::{sub}") or {}
        for qk, qv in cat_q.items():
            q.setdefault(qk, qv)
        cont = None
        product_offer = None
        for off in offers_by_key.get(key, []):
            usable, reason = pricing.is_usable_for_product_margin(
                off, valid_days=int(cfg.get("offer_valid_days", 7)))
            if usable:
                product_offer = off
                break
        if product_offer:
            cont = pricing.compute_contribution(
                price_low=p_low, price_high=p_high,
                cost_low=product_offer.get("price_low"), cost_high=product_offer.get("price_high"),
                match_level=product_offer.get("match_level"), currency=cur,
                cost_currency=product_offer.get("currency") or cur, cfg=cfg)
        base_rate = cont.conservative_base_rate if cont else None
        visual = visual_map.get(key)
        sd = shopme_map.get(key) or {}
        # 方案 B（店主 2026-10-18）：报告主链接 = 1688 货源，淘宝仅风格参考。
        # 门禁按 cfg.link_gate_target 选择：sourcing → 看货源链接证据；
        # taobao → 旧口径。货源证据的 product_key 为 `1688:<offer_id>`。
        sourcing_url = _offer_get(product_offer, "detail_url") or ""
        sourcing_offer_id = _offer_get(product_offer, "offer_id")
        sourcing_key = link_trust.sourcing_evidence_key(sourcing_offer_id)
        taobao_state = link_map.get(key)
        sourcing_state = link_map.get(sourcing_key) if sourcing_key else None
        link_state, reference_link_state = link_trust.resolve_gate_link(
            cfg.get("link_gate_target"), taobao_state, sourcing_state)
        has_size, size_src = size_spec_of(g)
        if not has_size and product_offer and product_offer.get("spec"):
            has_size, size_src = True, str(product_offer["spec"])[:120]
        if not has_size and q.get("sku_spec"):
            has_size, size_src = True, str(q["sku_spec"])[:120]

        gates = []
        if not sub:
            # 品类未识别 → 即使视觉/利润达标也不得放行 BUY（无小类 = 品类适配、
            # 风格规则、品类级市场数据全部无法校验）
            gates.append(scoring.GATE_CATEGORY)
        if link_state != "VALID":
            gates.append(scoring.GATE_LINK_VALID)
        if not image or not (visual and visual.get("status") == "ok"):
            gates.append(scoring.GATE_PRIMARY_IMAGE_VISUAL)
        req = (cfg.get("owner_preferences") or {}).get("material_requirements") or {}
        if sub in req and not has_size:
            gates.append(scoring.GATE_SIZE_SPEC)
        if not product_offer or base_rate is None:
            gates.append(scoring.GATE_OFFER_MATCHED)
        # 客群可判定（2026-10-11 店主确认口径）：来源品类已确认/别名，**或**
        # 视觉评估给出了 audience_fit 判定（yes/no 都算「可判定」，unsure 不算）
        visual_audience = ((visual or {}).get("audience_fit")
                           if visual and visual.get("status") == "ok" else None)
        audience_classified = (g.get("classification_status") in (CLASS_CONFIRMED, CLASS_ALIAS)
                               or visual_audience in ("yes", "no"))
        if not audience_classified:
            gates.append(scoring.GATE_AUDIENCE)

        # 标题客群硬信号（视觉模型不判性别，2026-10-18）
        aud_title = scoring.title_audience_flags(title)
        if aud_title["needs_review"]:
            gates.append(scoring.GATE_AUDIENCE_REVIEW)

        hard = scoring.hard_rejects_for(
            category_blocked=(sub in blocked),
            link_state=link_state,
            # 视觉判定「明显不符合 20-30 岁男性客群」→ 一票否决（店主 8/15 反馈口径）
            audience_mismatch=(bool(q.get("audience_mismatch")) or visual_audience == "no"),
            contribution_verdict=(cont.verdict if cont else None),
            category=sub)
        if aud_title["female_only"]:
            hard.append("客群不符：标题明确女款（定位 20-30 岁男性）")

        # ---- V2.1 选款判定（T02）：只消费已有证据，不发请求 ----
        # 视觉仍是强信号，但可售证据、去重、超期状态都单独判定，不再让
        # 「有货/没货」决定「这款好不好」。
        cid = style_cluster_key(title, image)
        dedup = DEDUP_UNIQUE
        if cid and len(cluster_subs.get(cid) or ()) > 1:
            dedup = DEDUP_SUSPECTED
        elif cid and cluster_n.get(cid, 1) > 1:
            dedup = DEDUP_CLUSTER_MERGED
        sel = sel21.evaluate_selection(
            {
                "product_key": key, "platform": plat, "title": title,
                "subcategory_id": sub,
                "classification_status": g.get("classification_status") or "",
                "image_url": image,
                "visual": visual,
                "observed_at": next((o.get("observed_at") for o in g.get("observations", [])
                                     if o.get("observed_at")), ""),
                "style_cluster_id": cid, "dedup_status": dedup,
                "price_low": p_low,
                "audience_female_only": bool(aud_title["female_only"]),
                "audience_needs_review": bool(aud_title["needs_review"]),
                "audience_unknown": not audience_classified,
                "is_apparel": taxonomy.is_apparel(title),
                "link_state": link_state,
            },
            evidence_by_key.get(key, []), cfg, now=analyze_now, reg=reg)

        ar = scoring.assess(title=title, visual=visual, positive_rate=q.get("positive_rate"),
                            negative_signals=q.get("negative_signals"),
                            competition_count=q.get("competition_count"),
                            video_count=content_map.get(sub) or q.get("video_count"),
                            trend_direction=trend.get("direction"),
                            trend_keyword=trend.get("keyword", ""),
                            base_contribution_rate=base_rate,
                            profit_note=(cont.unknown_reason if cont and base_rate is None else ""),
                            style_tag=(visual or {}).get("style_tag"),
                            gates_missing=gates, hard_rejects=hard, cfg=cfg)

        # 选款状态与货源状态分离（2026-10-19，恢复方案 §8 任务 4）：
        # SELECTED 只表示「款式可入选」，不等于可下单；采购就绪另由 sourcing_status 表达。
        visual_score = sel.get("visual_score")
        sel_status, sel_reason = sel["selection_status"], sel["selection_reason"]
        rec_observed_at = next((o.get("observed_at") for o in g.get("observations", [])
                                if o.get("observed_at")), "")
        manual_source_confirmed = str(sourcing_state or "").upper() == "VALID"
        src_status, src_reason = sourcing_status(
            offer=product_offer,
            match_level=(product_offer or {}).get("match_level"),
            sourcing_link_state=sourcing_state,
            spec=_offer_get(product_offer, "spec"),
            moq=_offer_get(product_offer, "moq"),
            manual_source_confirmed=manual_source_confirmed)
        rec = {
            "product_key": key, "legacy_product_id": None, "assessment_version": 1,
            "title": title, "platform": plat, "product_url": url,
            # 域名错配：搜索通道给 item.taobao.com，详情接口给 detail.tmall.com。
            # 并列保存两个链接，由报告同时展示（哪个能打开用哪个），不武断覆盖原值。
            "alt_url": sd.get("product_url") or "",
            "url_host_mismatch": bool(sd.get("product_url") and url
                                      and _host_of(sd.get("product_url")) != _host_of(url)),
            "shopme_detail": {
                "variant_count": sd.get("variant_count"),
                "in_stock_count": sd.get("in_stock_count"),
                "price_original": sd.get("price_original"),
                "deal_price": sd.get("deal_price"),
                "image_count": sd.get("image_count"),
                "sku_count": sd.get("sku_count"),
                "shop_name": sd.get("shop_name"),
                "method": sd.get("method"),
            } if sd else {},
            "image_url": image or ((sd.get("images") or [None])[0] if sd else None),
            "price_low": p_low, "price_high": p_high, "currency": cur,
            "sources": sorted({o.get("source_id") for o in g.get("observations", [])
                               if o.get("source_id")}),
            "subcategory_id": sub, "link_state": link_state or "UNVERIFIED",
            "link_gate_target": (cfg.get("link_gate_target") or "taobao"),
            "reference_link_state": reference_link_state or "UNVERIFIED",
            "sourcing_link_state": sourcing_state or "UNVERIFIED",
            "sourcing_url": sourcing_url, "sourcing_offer_id": sourcing_offer_id,
            "decision": ar.decision, "decision_reason": ar.decision_reason,
            "score_lower": ar.score_lower, "score_upper": ar.score_upper,
            "evidence_completeness": ar.evidence_completeness, "confidence": ar.confidence,
            "dimensions": {k: v.to_dict() for k, v in ar.dims.items()},
            "missing_gates": ar.missing_gates, "hard_rejects": ar.hard_rejects,
            "preference_notes": ar.preference_notes,
            "missing_fields": [d for d, v in ar.dims.items() if v.score is None],
            "cost_assumptions": (cont.assumptions if cont else {}),
            "contribution_verdict": (cont.verdict if cont else None),
            "base_contribution_rate": base_rate,
            "size_spec": (size_src if has_size else ""),
            "reputation_scope": q.get("reputation_scope"),
            "subcategory_gap": sub in gaps,
            # ---- 选款 / 货源 双状态（互不冒充）----
            "selection_status": sel_status,
            "selection_reason": sel_reason,
            # 视觉分必须落记录：报告/CSV/审核都要能复核「凭什么过的 12 分」
            "visual_score": visual_score,
            "visual_source": sel.get("visual_source"),
            "research_min_visual": sel.get("research_min_visual"),
            "selection_reasons": sel["selection_reasons"],
            "selection_rule_results": sel["rule_results"],
            "selection_rule_version": sel["rule_version"],
            "selection_min_visual": sel["selection_min_visual"],
            "availability_status": sel["availability_status"],
            "availability_reason": sel["availability_reason"],
            "availability_observed_at": sel["availability_observed_at"],
            "observation_fresh": sel["observation_fresh"],
            "qualified_pending_availability": sel["qualified_pending_availability"],
            "is_research_candidate": sel["is_research_candidate"],
            "style_cluster_id": cid,
            "dedup_status": dedup,
            "primary_subcategory_id": sub,
            "observed_at": rec_observed_at,
            "sourcing_status": src_status,
            "sourcing_reason": src_reason,
            # 同款性证据性质：AI 推断 ≠ 规格核实（恢复方案 §5.5）
            "match_evidence": (
                "" if not product_offer else
                ("SPEC_OBSERVED" if str(_offer_get(product_offer, "spec") or "").strip()
                 else "AI_INFERENCE")),
            "spec_known": bool(str(_offer_get(product_offer, "spec") or "").strip()
                               or _offer_get(product_offer, "moq") not in (None, "", "None")),
            "owner_link_verified": manual_source_confirmed,
            "next_task": ("补商品级货源匹配" if not product_offer else
                          ("人工核验货源链接在售" if link_state != "VALID"
                           else "补齐视觉/口碑证据")),
            "verification_notes": f"请在抖音搜索「{sub or title[:12]}」核对热度与反馈",
            # 标题含女性词但同时也含男性词：多为电商「男女通用」写法，
            # 不否决但必须提示店主确认（视觉模型不判性别，2026-10-18）
            "audience_note": ("标题含女性词（可能是男女通用写法），上架前请确认适合男性"
                              if (aud_title["female"] and aud_title["male"]) else ""),
        }
        records.append(rec)
        assessments.append(Assessment(batch_id=batch_id, product_key=key, assessment_version=1,
                                      dimensions=list(ar.dims.values()),
                                      score_lower=ar.score_lower, score_upper=ar.score_upper,
                                      evidence_completeness=ar.evidence_completeness,
                                      decision=ar.decision, decision_reason=ar.decision_reason,
                                      preference_delta=ar.preference_delta,
                                      missing_gates=list(ar.missing_gates), created_at=now_iso()))

    # 可评估率从本批 groups 实测统计（compute_coverage 收到空组列表，其内置
    # evaluable 恒 0，会误报「全部无图无价」——LIVE_T34 实测踩过）
    n_groups = len(groups) or 1
    cvg["evaluable"] = {"with_image": with_image, "with_price": with_price,
                        "image_ratio": round(with_image / n_groups, 4),
                        "price_ratio": round(with_price / n_groups, 4)}

    # 三套覆盖口径（2026-10-19）：raw / selected / purchase_ready 并列，禁止用一个数字代替全部
    tier = three_tier_coverage(records, reg, target)
    tier["raw"] = {
        "count": len(groups),
        "major_coverage": cvg.get("major_coverage"),
        "covered_majors": list(cvg.get("covered_majors") or []),
        "uncovered_majors": list(cvg.get("uncovered_majors") or []),
        "note": "采集通道返回值，未经客群/视觉/分类筛选；不能当作选款覆盖",
    }
    cvg["three_tier"] = tier
    cvg["selection"] = tier["selection"]          # 正式推荐门禁只看这一套
    cvg["purchase_ready"] = tier["purchase_ready"]
    cvg["selection_status_counts"] = tier["selection_status_counts"]
    cvg["sourcing_status_counts"] = tier["sourcing_status_counts"]

    # V2.1 三层覆盖（T03）：按**筛选后的合格款**、按款式簇去重重算。
    # 这是报告与门禁的权威口径；`three_tier` 保留作旧接口兼容。
    exemptions = reports.load_exemptions(exemptions_path) if exemptions_path else []
    scope = {
        "subcategories": reg.enabled_subcategory_ids(),
        "majors": {m: [s.subcategory_id for s in subs] for m, subs in reg.majors.items()},
        "category_version": cfg.get("category_version"),
        "overlap_advice": list(getattr(reg, "alias_candidates", []) or []),
    }
    v21 = compute_v21_coverage(records, scope, cfg, exemptions=exemptions)
    cvg["v21"] = v21
    cvg["selection_v21"] = v21["selected"]

    # 链接证据门禁审计：向下游披露本次评估的降级情况（INC-20261018）
    res = reports.build(batch_id, records=records, coverage=cvg, tasks=tasks, cfg=cfg,
                        exemptions=exemptions, source_health=source_health,
                        data_timepoints=[o.get("observed_at") for g in groups
                                         for o in g.get("observations", [])],
                        gap_reasons=gap_reasons(cvg, tasks),
                        batch_manifest=bdir.read_manifest(),
                        extra={"link_trust": {
                            "incident_id": link_trust.INCIDENT_ID,
                            "audit": from_ev.get("link_audit") or {},
                            "notes": link_trust_notes}})
    for a in assessments:
        store.save_assessment(batch_id, a.product_key, a.assessment_version, a.to_dict())
    store.save_report_snapshot(res["report_id"], batch_id, "all", res["snapshot"])
    paths = reports.write_reports(bdir, res, batch_id=batch_id)
    store.set_batch_status(batch_id, "ANALYZING", "analyze")
    return {"batch_id": batch_id, "report_id": res["report_id"],
            "gate_passed": res["gate_passed"], "gate_reasons": res["gate_reasons"],
            "counts": res["summary"]["counts"], "paths": paths,
            "coverage": {"plan_coverage": cvg["plan_coverage"],
                         "major_coverage": cvg["major_coverage"],
                         "subcategory_meet_rate": cvg["subcategory_meet_rate"]},
            # V2.1 报告引擎（report_v21）的输入：逐件记录 + 权威三层覆盖
            "records": records, "coverage_v21": v21, "scope": scope,
            "cfg": cfg, "data_batch_id": src_id}
