# -*- coding: utf-8 -*-
"""V2 命令行处理器（PRD FR-07 §11.2）。

约定：
- JSON 模式 stdout 只放 schema 合法结果，日志写 stderr。
- 退出码：0=操作完成，2=部分完成/门禁未过/缺外部条件，1=不可恢复错误。
- 旧命令维持旧契约（由 main.py 分发处保证）。
"""
from __future__ import annotations

import json
import sys

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_PARTIAL = 2


def _emit(payload: dict, as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    else:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n")


def _log(msg: str) -> None:
    sys.stderr.write(str(msg) + "\n")


def cmd_check(args) -> int:
    """check：离线 / --live / --source。"""
    from .registry import run_check, load_health_cache
    as_json = bool(getattr(args, "json", False))
    live = bool(getattr(args, "live", False))
    source = getattr(args, "source", None)
    if not live:
        res = run_check(live=False)
        if as_json:
            _emit(res, True)
        else:
            _log("=== 数据源注册表（离线体检）===")
            for s in res["sources"]:
                flag = "OK" if s["ok"] else "PROBLEM"
                cred = "凭证齐全" if s["has_credentials"] else ("缺 " + ",".join(s["missing_credentials"]))
                _emit({"source_id": s["source_id"], "enabled": s["enabled"], "config": flag,
                       "credentials": cred, "live": "UNKNOWN",
                       "note": "离线模式不验证在线可用性；用 --live 体检"}, False)
        return EXIT_OK
    res = run_check(live=True, source_id=source)
    cache = load_health_cache()
    payload = {"mode": "live", "checked_at": res["checked_at"],
               "stale": cache.get("stale", True), "sources": res["sources"]}
    _emit(payload, as_json)
    if not as_json:
        for sid, r in res["sources"].items():
            _log(f"  {sid}: {r['code']} {r['message'][:120]}")
    bad = [c for c in res["sources"].values() if c["code"] != "OK"]
    return EXIT_OK if not bad else EXIT_PARTIAL


def cmd_plan(args) -> int:
    from .batch import plan_batch
    from .store import Store
    try:
        res = plan_batch(args.batch_id, store=Store(getattr(args, "db_path", None)),
                         categories=_split(getattr(args, "categories", None)),
                         profile=getattr(args, "profile", "balanced") or "balanced")
    except ValueError as exc:
        _log(f"参数错误: {exc}")
        return EXIT_ERROR
    payload = {"batch_id": args.batch_id,
               "planned_tasks": len(res["plan"]["tasks"]),
               "tasks_added": res["tasks_added"],
               "tasks_in_batch": res["tasks_in_batch"],
               "rounds": res["plan"]["rounds"], "budget": res["plan"]["budget"],
               "meta": res["plan"]["meta"], "plan_path": res["plan_path"]}
    _emit(payload, bool(getattr(args, "json", False)))
    return EXIT_OK


def cmd_collect(args) -> int:
    from .batch import collect
    from .store import Store
    try:
        res = collect(args.batch_id, store=Store(getattr(args, "db_path", None)),
                      resume=bool(getattr(args, "resume", False)),
                      categories=_split(getattr(args, "categories", None)),
                      fixture_dir=getattr(args, "fixture_dir", None),
                      max_requests=getattr(args, "max_requests", None),
                      time_limit_seconds=getattr(args, "time_limit", None))
    except FileNotFoundError as exc:
        _log(str(exc))
        return EXIT_ERROR
    except ValueError as exc:
        _log(f"参数错误: {exc}")
        return EXIT_ERROR
    except RuntimeError as exc:
        _log(str(exc))
        return EXIT_ERROR
    _emit({"batch_id": res["batch_id"], "status": res["status"], "counts": res["counts"],
           "task_counts": res["task_counts"], "groups": res["groups"],
           "budget": res["budget"], "stopped_reason": res["stopped_reason"],
           "status_meaning": {"COMPLETED": "必需任务执行且产物完整（不代表每小类达标）",
                              "PARTIAL": "存在授权/预算/限流等未完成任务"}},
          bool(getattr(args, "json", False)))
    return EXIT_OK if res["status"] == "COMPLETED" else EXIT_PARTIAL


def cmd_import_data(args) -> int:
    from .batch import import_data
    from .store import Store
    try:
        res = import_data(args.batch_id, list(args.file or []),
                          source_id=getattr(args, "source", "manual_import") or "manual_import",
                          store=Store(getattr(args, "db_path", None)),
                          default_platform=getattr(args, "platform", None))
    except Exception as exc:  # noqa: BLE001
        _log(f"导入失败: {type(exc).__name__}: {exc}")
        return EXIT_ERROR
    _emit(res, bool(getattr(args, "json", False)))
    return EXIT_OK if not res["quarantined"] else EXIT_PARTIAL


def cmd_batch_status(args) -> int:
    from .batch import status
    from .store import Store
    res = status(args.batch_id, store=Store(getattr(args, "db_path", None)))
    _emit(res, bool(getattr(args, "json", False)))
    return EXIT_OK if res.get("exists") else EXIT_ERROR


def cmd_enrich(args) -> int:
    """补证据：链接核验 / 视觉评估 / 货源报价 / 口碑。缺证据一律如实标记。"""
    from .batch import load_groups
    from .categories import load_registry
    from .enrich import enrich
    from .store import Store
    store = Store(getattr(args, "db_path", None))
    try:
        res = enrich(args.batch_id, store=store, groups=load_groups(args.batch_id),
                     reg=load_registry(),
                     live=bool(getattr(args, "live", False)),
                     offer_files=list(getattr(args, "offers", None) or []),
                     quality_files=list(getattr(args, "quality", None) or []),
                     link_max_checks=int(getattr(args, "link_max_checks", 0) or 0),
                     visual_budget=getattr(args, "visual_budget", None))
    except Exception as exc:  # noqa: BLE001
        _log(f"补证据失败: {type(exc).__name__}: {exc}")
        return EXIT_ERROR
    payload = {"batch_id": args.batch_id, "link_states": _counts(res.link_map),
               "visual_assessed": sum(1 for v in res.visual_map.values()
                                      if v.get("status") == "ok"),
               "visual_total": len(res.visual_map), "offers": res.offers, "notes": res.notes}
    _emit(payload, bool(getattr(args, "json", False)))
    if not getattr(args, "json", False):
        for n in res.notes:
            _log(f"  提示：{n}")
    return EXIT_OK


def cmd_analyze(args) -> int:
    """评估 + 生成三清单与快照。"""
    from .batch import analyze
    from .store import Store
    try:
        res = analyze(args.batch_id, store=Store(getattr(args, "db_path", None)),
                      exemptions_path=getattr(args, "exemptions", None),
                      batches_root=getattr(args, "batches_root", None))
    except Exception as exc:  # noqa: BLE001
        _log(f"评估失败: {type(exc).__name__}: {exc}")
        return EXIT_ERROR
    _emit({"batch_id": res["batch_id"], "report_id": res["report_id"],
           "gate_passed": res["gate_passed"], "gate_reasons": res["gate_reasons"],
           "counts": res["counts"], "paths": res["paths"], "coverage": res["coverage"]},
          bool(getattr(args, "json", False)))
    return EXIT_OK if res["gate_passed"] else EXIT_PARTIAL


def cmd_verify_sourcing(args) -> int:
    """人工核验 1688 货源链接（方案 B）：批量记录 24h 有效证据。

    店主点开 sourcing_links.md 里的链接确认在售/库存后，一条命令落证据：
      python main.py verify-sourcing --batch-id FULL_20261011 --all
      python main.py verify-sourcing --batch-id X --product-key taobao:1,taobao:2
      python main.py verify-sourcing --batch-id X --all --state INVALID
    证据 product_key = `1688:<offer_id>`（身份即该货源），method=manual_verification，
    24h 后自动失效，进货前需复验。
    """
    import hashlib

    from .link_trust import METHOD_MANUAL, METHOD_VERSION, sourcing_evidence_key
    from .normalize import now_iso
    from .store import Store
    store = Store(getattr(args, "db_path", None))
    state = str(getattr(args, "state", "VALID") or "VALID").upper()
    if state not in ("VALID", "INVALID"):
        _log(f"非法 state: {state}（仅 VALID/INVALID）")
        return EXIT_ERROR
    want = {s.strip() for s in str(getattr(args, "product_key", "") or "").split(",")
            if s.strip()}
    do_all = bool(getattr(args, "all", False))
    note = getattr(args, "note", None) or (
        "店主人工核验：已点开 1688 货源链接确认在售/有库存" if state == "VALID"
        else "店主人工核验：1688 货源链接不可用/已下架")
    ts = now_iso()
    rows, skipped = [], 0
    for o in store.list_offers(args.batch_id):
        pk = o.get("product_key")
        raw = o.get("payload")
        payload = json.loads(raw) if isinstance(raw, str) else (raw or {})
        inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
        url = payload.get("detail_url") or inner.get("detail_url")
        oid = payload.get("offer_id") or inner.get("offer_id")
        if not pk or str(pk).startswith("sub::") or not url or not oid:
            skipped += 1
            continue
        if not do_all and pk not in want and str(oid) not in want:
            continue
        key = sourcing_evidence_key(oid)
        eid = "EV-SRC-" + hashlib.sha1(f"{args.batch_id}|{key}|{state}|{ts[:10]}"
                                       .encode()).hexdigest()[:20]
        rows.append({
            "evidence_id": eid, "batch_id": args.batch_id, "product_key": key,
            "subcategory_id": o.get("subcategory_id"), "field": "link_state",
            "value": {"state": state, "reason": note, "http_status": None,
                      "method": METHOD_MANUAL, "method_version": METHOD_VERSION,
                      "sourcing_of": pk},
            "kind": "USER_PROVIDED", "source_id": "manual_verification",
            "captured_at": ts, "reference": url,
        })
    if not rows:
        _log("没有匹配的货源链接可记录（检查 --all / --product-key）")
        return EXIT_PARTIAL
    n = store.insert_evidence(args.batch_id, rows)
    _emit({"batch_id": args.batch_id, "state": state, "recorded": n,
           "skipped_no_link": skipped, "note": note, "expires_in": "24h"},
          bool(getattr(args, "json", False)))
    _log("  提示：证据 24h 有效；请重跑 analyze 重出报告。")
    return EXIT_OK


def cmd_verify_link(args) -> int:
    """人工核验**原链接**（淘宝/天猫）活性：批量记录 24h 有效证据。

    场景：店主点开链接看到「商品已下架」或确认在售，一条命令落证据。
      python main.py verify-link --batch-id FULL_20261011 --product-key taobao:966555171087 --state INVALID
      python main.py verify-link --batch-id X --report-numbers 1,3 --state VALID
      python main.py verify-link --batch-id X --product-key taobao:579821523887 --state VALID --revoke-previous

    `--revoke-previous` 用于纠错：把该商品此前所有结论性 link_state 证据（VALID/INVALID）
    版本化撤销（只增不改，保留原记录），再写入本次人工结论。
    注意：链接活性证据 24h 失效，过期后自动降级 REQUIRES_REVIEW，不可回退到更早证据。
    """
    import hashlib

    from .link_trust import (INCIDENT_ID, METHOD_MANUAL, METHOD_VERSION)
    from .normalize import now_iso
    from .store import Store

    store = Store(getattr(args, "db_path", None))
    batch_id = args.batch_id
    state = str(getattr(args, "state", "VALID") or "VALID").upper()
    if state not in ("VALID", "INVALID"):
        _log(f"非法 state: {state}（仅 VALID/INVALID）")
        return EXIT_ERROR

    # 1) 收集目标商品键：显式 product_key + 报告编号映射
    known_keys = {a.get("product_key") for a in store.list_assessments(batch_id)}
    wanted: list[str] = []
    for raw in str(getattr(args, "product_key", "") or "").split(","):
        raw = raw.strip()
        if not raw:
            continue
        if ":" in raw:
            wanted.append(raw)
        else:
            # 纯数字：按批次内已有商品键推断平台（taobao 优先，其次 tmall/xhs）
            guess = next((f"{plat}:{raw}" for plat in ("taobao", "tmall", "xhs")
                          if f"{plat}:{raw}" in known_keys), f"taobao:{raw}")
            wanted.append(guess)

    nums = str(getattr(args, "report_numbers", "") or "").strip()
    if nums:
        snap = store.latest_report_snapshot(batch_id)
        recs = ((snap or {}).get("payload") or {}).get("recommended") or []
        by_num = {int(r.get("report_number")): r.get("product_key") for r in recs
                  if r.get("report_number") is not None}
        for tok in nums.replace("，", ",").split(","):
            tok = tok.strip()
            if not tok:
                continue
            if tok.isdigit():
                pk = by_num.get(int(tok))
                if not pk:
                    _log(f"报告编号 {tok} 无对应商品（快照 {snap.get('report_id') if snap else '缺失'}）")
                    return EXIT_ERROR
                wanted.append(pk)
            else:
                wanted.append(tok)
    if not wanted:
        _log("必须指定 --product-key 或 --report-numbers")
        return EXIT_ERROR

    # 2) 校验商品确实在该批次（防拼错 id 造出幽灵证据）
    unknown = [k for k in wanted if k not in known_keys]
    if unknown:
        _log(f"以下商品键不在批次 {batch_id}：{unknown}")
        return EXIT_ERROR
    wanted = list(dict.fromkeys(wanted))

    ts = now_iso()
    note = getattr(args, "note", None) or (
        "店主人工核验：点开原链接确认商品在售" if state == "VALID"
        else "店主人工核验：点开原链接显示商品已下架/不存在")

    # 3) 可选：撤销该商品此前的结论性证据（版本化纠错）
    revoke_prev = bool(getattr(args, "revoke_previous", False))
    rev_rows, revoked_ids = [], []
    if revoke_prev:
        already = {r.get("evidence_id") for r in store.list_revocations(batch_id)}
        for pk in wanted:
            for ev in store.list_evidence(batch_id, pk):
                if (ev.get("field") or "") != "link_state":
                    continue
                val = ev.get("value") if isinstance(ev.get("value"), dict) else {}
                if str(val.get("state") or "").upper() not in ("VALID", "INVALID"):
                    continue
                if ev.get("evidence_id") in already:
                    continue
                rev_rows.append({
                    "revocation_id": "RV-" + hashlib.sha1(
                        f"{ev['evidence_id']}|{ts}".encode()).hexdigest()[:20],
                    "evidence_id": ev["evidence_id"], "batch_id": batch_id,
                    "product_key": pk, "field": "link_state",
                    "reason_code": "SUPERSEDED_BY_MANUAL",
                    "incident_id": INCIDENT_ID, "revoked_at": ts,
                    "revoked_by": "owner_manual",
                    "note": f"店主复核推翻此前结论（{val.get('state')}→{state}）：{note}",
                })
                revoked_ids.append(ev["evidence_id"])
        if rev_rows:
            store.insert_revocations(batch_id, rev_rows)

    # 4) 写本次人工证据（同小时重复运行幂等）
    rows, skipped = [], 0
    for pk in wanted:
        eid = "EV-LNK-" + hashlib.sha1(f"{batch_id}|{pk}|{state}|{ts[:13]}"
                                       .encode()).hexdigest()[:20]
        rows.append({
            "evidence_id": eid, "batch_id": batch_id, "product_key": pk,
            "subcategory_id": None, "field": "link_state",
            "value": {"state": state, "reason": note, "http_status": None,
                      "method": METHOD_MANUAL, "method_version": METHOD_VERSION,
                      "verified_by": "owner"},
            "kind": "USER_PROVIDED", "source_id": METHOD_MANUAL,
            "captured_at": ts, "reference": "",
        })
    n = store.insert_evidence(batch_id, rows)
    skipped = len(rows) - n
    _emit({"batch_id": batch_id, "state": state, "recorded": n,
           "skipped_duplicate": skipped, "revoked_previous": len(rev_rows),
           "products": wanted, "note": note, "expires_in": "24h"},
          bool(getattr(args, "json", False)))
    _log("  提示：证据 24h 有效；请重跑 analyze 重出报告。")
    return EXIT_OK if n or skipped else EXIT_PARTIAL


def cmd_report(args) -> int:
    """按需重出某一份清单（不重算评分）。"""
    from .link_trust import check_report_staleness
    from .reports import (KIND_COVERAGE, KIND_RECOMMENDED, KIND_VERIFICATION,
                          render_coverage, render_recommended, render_verification)
    from .store import BatchDir, Store
    store = Store(getattr(args, "db_path", None))
    snap = (store.get_report_snapshot(args.report_id) if getattr(args, "report_id", None)
            else store.latest_report_snapshot(args.batch_id))
    if not snap:
        _log(f"批次 {args.batch_id} 无报告快照，请先 analyze")
        return EXIT_ERROR
    stale, why = check_report_staleness(store, args.batch_id, snap)
    if stale:
        _log(f"⛔ {why}")
        return EXIT_ERROR
    kind = getattr(args, "kind", "all") or "all"
    bdir = BatchDir(args.batch_id, getattr(args, "batches_root", None))
    res = _rebuild_result(store, snap, args.batch_id)
    paths = {}
    jobs = {"recommended": ("recommended.md", lambda: render_recommended(res,
                                                                        batch_id=args.batch_id)),
            "verification": ("verification.md", lambda: render_verification(res,
                                                                           batch_id=args.batch_id)),
            "coverage": ("coverage.md", lambda: render_coverage(res, batch_id=args.batch_id))}
    import os
    os.makedirs(bdir.reports_dir, exist_ok=True)
    for name in ([kind] if kind in jobs else list(jobs)):
        fname, render = jobs[name]
        p = os.path.join(bdir.reports_dir, fname)
        with open(p, "w", encoding="utf-8") as f:
            f.write(render())
        paths[fname] = p
    _emit({"batch_id": args.batch_id, "report_id": snap["report_id"], "kind": kind,
           "paths": paths}, bool(getattr(args, "json", False)))
    return EXIT_OK


def _rebuild_result(store, snap, batch_id) -> dict:
    """从快照重建渲染所需的 res（含完整商品列表，不做 Top15 截断）。"""
    payload = snap.get("payload") or {}
    summary = payload.get("summary") or {}
    products = summary.get("products") or []
    return {"report_id": snap["report_id"], "gate_passed": payload.get("gate_passed", False),
            "gate_reasons": payload.get("gate_reasons") or [],
            "recommended": [p for p in products if p.get("decision") in ("BUY", "STRONG_BUY")],
            "verification": [p for p in products if p.get("decision") == "VERIFY"],
            "pass": [p for p in products if p.get("decision") == "PASS"],
            "summary": summary}


def cmd_publish(args) -> int:
    """把 V2 推荐发布到旧库待审，供原有两步审核定位商品。"""
    from .link_trust import check_report_staleness
    from .publish import publish, summary_of_publish
    from .store import Store
    store = Store(getattr(args, "db_path", None))
    snap = (store.get_report_snapshot(args.report_id) if getattr(args, "report_id", None)
            else store.latest_report_snapshot(args.batch_id))
    if not snap:
        _log(f"批次 {args.batch_id} 无报告快照，请先 analyze")
        return EXIT_ERROR
    stale, why = check_report_staleness(store, args.batch_id, snap)
    if stale:
        _log(f"⛔ {why}")
        return EXIT_ERROR
    records = ((snap.get("payload") or {}).get("summary") or {}).get("products") or []
    res = publish(args.batch_id, records=records, report_id=snap["report_id"],
                  db_path=getattr(args, "db_path", None),
                  dry_run=bool(getattr(args, "dry_run", False)))
    _emit(res, bool(getattr(args, "json", False)))
    if not getattr(args, "json", False):
        _log("  " + summary_of_publish(res))
    return EXIT_OK if not res.get("numbering_mismatch") else EXIT_PARTIAL


def cmd_review(args) -> int:
    """两步审核（报告编号 → 旧库编号翻译后交给既有引擎）。"""
    from .review import review
    from .store import Store
    res = review(args.batch_id, args.command, store=Store(getattr(args, "db_path", None)),
                 report_id=getattr(args, "report_id", None),
                 db_path=getattr(args, "db_path", None))
    _emit(res, bool(getattr(args, "json", False)))
    if res.get("action") in ("UNKNOWN", "NO_REPORT", "NOT_PUBLISHED", "UNRESOLVED_NUMBERS"):
        _log("  💡 两步审核指令：✅ 1,3 ／ ❌ 2 理由: xx ／ 抖音✅ 1,3 ／ 抖音❌ 5 理由: xx ／ "
             "撤回 1 理由: xx ／ 恢复 1 理由: xx ／ 修正 1 视觉 16 理由: xx ／ 审核全部通过")
        return EXIT_PARTIAL
    if res.get("action") == "FIX":  # 人工修正会改变评分，提示重出清单
        _log("  ℹ️ 已重算该商品评分；如需同步 V2 报告请重跑 analyze。")
    return EXIT_OK


def cmd_report_v21(args) -> int:
    """report-v21：按 V2.1 口径重出三层覆盖报告（不发网络请求）。

    写进 `--batch-id` 自己的 reports 目录；给定 `--data-batch-id` 时数据读该批次，
    产物仍落在 `--batch-id`（派生批次用法，旧批次一行不改）。
    """
    from . import config_v2, report_v21
    from .batch import _bd
    from .store import Store
    as_json = bool(getattr(args, "json", False))
    batch_id = args.batch_id
    try:
        bdir = _bd(batch_id, getattr(args, "batches_root", None))
        bdir.create()
        store = Store(getattr(args, "db_path", None))
        res = report_v21.generate_v21(
            batch_id, store=store,
            cfg=None if not getattr(args, "use_current_cfg", False)
            else config_v2.v2_config(),
            data_batch_id=getattr(args, "data_batch_id", None),
            discovery_path=getattr(args, "discovery", None),
            exemptions_path=getattr(args, "exemptions", None))
    except Exception as exc:  # noqa: BLE001
        _log(f"V2.1 报告失败: {type(exc).__name__}: {exc}")
        if as_json:
            # AC25：JSON 模式下 stdout 必须是合法 JSON，日志只走 stderr，
            # 且不得回显任何凭证/密钥内容
            _emit({"ok": False, "batch_id": batch_id,
                   "error": f"{type(exc).__name__}: {exc}"}, True)
        return EXIT_ERROR
    cov = res["coverage"]
    out = {
        "ok": True,
        "batch_id": batch_id, "data_batch_id": res["data_batch_id"],
        "records": res["records"],
        "tiers": {k: (cov.get(k) or {}).get("count") for k in
                  ("raw", "selected", "purchase_ready",
                   "qualified_pending_availability", "research_candidates")},
        "distribution": {"selected": (cov.get("selected") or {}).get("depth_distribution"),
                         "purchase_ready": (cov.get("purchase_ready") or {}).get("depth_distribution")},
        "goal": cov.get("goal"),
        "freshness": res["freshness"].get("product_observation"),
        "paths": res["paths"],
    }
    _emit(out, as_json)
    return EXIT_OK if (cov.get("goal") or {}).get("selection_goal_met") else EXIT_PARTIAL


def cmd_reassess_v21(args) -> int:
    """reassess-v21：离线派生批次——只重算口径，不发请求、不覆盖源批次。"""
    here = __file__.rsplit("v2", 1)[0]
    import os
    import subprocess
    script = os.path.join(here, "scripts", "offline_reassess_v21.py")
    cmd = ["python", script, "--parent", args.parent]
    if args.batch_id:
        cmd += ["--batch-id", args.batch_id]
    if getattr(args, "db_path", None):
        cmd += ["--db-path", args.db_path]
    if getattr(args, "discovery", None):
        cmd += ["--discovery", args.discovery]
    if getattr(args, "exemptions", None):
        cmd += ["--exemptions", args.exemptions]
    if getattr(args, "apply", False):
        cmd.append("--apply")
    sys.stdout.flush()
    return subprocess.call(cmd)


def cmd_migrate(args) -> int:
    """老库增量迁移：--dry-run / --apply / --verify / --rollback-info。"""
    from . import migrate
    db = getattr(args, "db_path", None) or migrate_db_default()
    if getattr(args, "rollback_info", False):
        _emit(migrate.rollback_instructions(), bool(getattr(args, "json", False)))
        return EXIT_OK
    if getattr(args, "verify", False):
        _emit(migrate.verify(db), bool(getattr(args, "json", False)))
        return EXIT_OK
    if getattr(args, "dry_run", False):
        res = migrate.dry_run(db)
        _emit(res, bool(getattr(args, "json", False)))
        if not getattr(args, "json", False):
            _log(f"  预演：新增表 {len(res.get('new_tables') or [])} 个、"
                 f"新增字段 {res.get('new_product_columns')}；"
                 f"不可解析身份 {res.get('legacy', {}).get('unresolvable')} 件（将保留旧 ID）")
        return EXIT_OK
    res = migrate.apply(db, backup_dir=getattr(args, "backup_dir", None),
                        do_backup=not getattr(args, "no_backup", False))
    _emit(res, bool(getattr(args, "json", False)))
    if not getattr(args, "json", False) and res.get("ok"):
        _log(f"  迁移完成：回填 product_key {res['product_key_filled']} 件、"
             f"legacy 标记 {res['legacy_marked']} 件；幂等自检 "
             f"{'通过' if res['idempotent_check']['stable'] else '未通过'}")
    return EXIT_OK if res.get("ok") else EXIT_ERROR


def migrate_db_default() -> str:
    import os
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.environ.get("SELECTION_DB") or os.path.join(base, "data", "selection.db")


def _counts(mapping: dict) -> dict:
    out: dict = {}
    for v in mapping.values():
        out[v] = out.get(v, 0) + 1
    return out


def _split(value):
    if not value:
        return None
    return [x.strip() for x in str(value).split(",") if x.strip()]
