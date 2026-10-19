# -*- coding: utf-8 -*-
"""DEMO 离线样例批次（PRD §17 交付物）。

**用途**：在没有网络、没有凭证的机器上，完整走一遍
plan → collect（fixture）→ enrich（桩）→ analyze → publish → review，
产出三份清单，供人核对每一处的口径与「缺失如实标注」。

**纪律**：
- 全部数据为 **DEMO 样例**，每条商品标题都带 `[DEMO]` 前缀，批次号以 `DEMO_` 开头；
- 写入**独立的演示库** `data/demo/demo.db` 与 `data/batches/`，**不碰生产库**；
- 这是「已实现」的验证，**不是「已在线验证」**——真实来源状态见
  `main.py check --live` 与交付文档里的来源矩阵。

用法：
  python scripts/v2_demo.py
"""
import json
import os
import shutil
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

BATCH_ID = "DEMO_OFFLINE"
SUBS = ("耳夹", "戒指", "袖扣")
DEMO_DB = os.path.join(BASE_DIR, "data", "demo", "demo.db")
BATCHES_ROOT = os.path.join(BASE_DIR, "data", "batches")


def _pid(sub: str, i: int) -> str:
    """确定性商品 ID：不用内置 hash（字符串哈希逐进程随机，会让 DEMO 不可复现）。"""
    import hashlib
    return str(int(hashlib.sha1(f"{sub}-{i}".encode("utf-8")).hexdigest()[:12], 16) % 10 ** 9)


def _items(sub: str, n: int) -> list:
    out = []
    for i in range(n):
        pid = _pid(sub, i)
        out.append({
            "source_platform": "taobao", "platform": "taobao",
            "platform_product_id": pid,
            "product_name": f"[DEMO] {sub}样例商品{i + 1}（合成数据，非真实候选）",
            "price": str(59 + i * 20),
            "sales_raw": "已拼10万+件" if i % 2 == 0 else "占位0",
            "sales_placeholder": i % 2 == 1,
            "category": sub,
            "product_url": f"https://item.taobao.com/item.htm?id={pid}",
            "image_url": f"https://img.example.com/demo/{sub}-{i}.jpg",
        })
    return out


def _fixture(workdir: str) -> str:
    """造脱敏 fixture：每小类 3 条，含占位销量用于演示「不显示成卖不动」。"""
    from v2.collectors import _slug
    d = os.path.join(workdir, "fixtures", "shopme")
    os.makedirs(d, exist_ok=True)
    for sub in SUBS:
        items = _items(sub, 3)
        for it in items:
            _URL_SUB[it["product_url"]] = sub
        with open(os.path.join(d, f"search__{_slug(f'{sub}||10')}__p1.json"), "w",
                  encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
    return os.path.join(workdir, "fixtures")


def main() -> int:
    from v2 import batch as vb
    from v2 import categories as cats
    from v2 import config_v2, enrich, links, publish, review
    from v2.registry import load_sources
    from v2.store import Store

    os.makedirs(os.path.dirname(DEMO_DB), exist_ok=True)
    if os.path.exists(DEMO_DB):
        os.remove(DEMO_DB)
    # 清掉上轮批次目录：否则会读到上轮的 groups 状态，DEMO 就不再可复现
    demo_batch_dir = os.path.join(BATCHES_ROOT, BATCH_ID)
    shutil.rmtree(demo_batch_dir, ignore_errors=True)
    _URL_SUB.clear()
    _prepare_demo_db(DEMO_DB)
    store = Store(DEMO_DB)
    reg = cats.load_registry()
    cfg = config_v2.v2_config()
    cfg.update({"target_per_subcategory": 3, "max_pages_per_query_source": 1, "page_size": 10,
                "total_request_budget": 60, "explore_budget_ratio": 0.0, "explore_directions": [],
                "max_retries": 0, "visual_budget": 12})

    workdir = tempfile.mkdtemp(prefix="v2demo_")
    steps = {}
    try:
        fixture_dir = _fixture(workdir)
        plan = vb.plan_batch(BATCH_ID, store=store, cfg=cfg, reg=reg, categories=list(SUBS),
                             sources=load_sources(), batches_root=BATCHES_ROOT)
        steps["plan"] = {"tasks": len(plan["plan"]["tasks"]),
                         "rounds": plan["plan"]["rounds"]}

        col = vb.collect(BATCH_ID, store=store, cfg=cfg, reg=reg, fixture_dir=fixture_dir,
                         sources=load_sources(), time_limit_seconds=120,
                         batches_root=BATCHES_ROOT)
        steps["collect"] = {"status": col["status"], "groups": col["groups"],
                            "task_counts": col["task_counts"]}

        # 补证据：链接核验用桩（按小类演示不同状态），视觉用桩，货源/口碑用 DEMO 样例
        def demo_linker(url, allow_domains=None):
            state = {"耳夹": links.VALID, "戒指": links.REQUIRES_REVIEW}.get(
                _sub_of_url(url), links.UNREACHABLE)
            return links.LinkResult(state, status=200, reason=f"[DEMO] 桩：{state}")

        def demo_visual(image_url):
            return {"status": "ok", "visual_score": 16, "design_score": 7, "texture_score": 5,
                    "size_score": 4, "style_tag": "嘻哈", "demo": True}

        groups = vb.load_groups(BATCH_ID, BATCHES_ROOT)
        # 挑一个「链接核验为 VALID」的小类里的商品挂商品级报价，演示
        # 「门槛齐了 → BUY」与「只有品类参考价 → 利润维保持未知」的差别
        demo_pick = next((g for g in groups
                          if g.get("primary_subcategory_id") == "耳夹"), groups[0])
        first_pid = demo_pick["platform_product_id"]
        enr = enrich.enrich(
            BATCH_ID, store=store, groups=groups, cfg=cfg, reg=reg,
            checker=demo_linker, assess_fn=demo_visual,
            offer_rows=[
                # 商品级报价（有 SKU）→ 可算商品级利润
                {"platform": "taobao", "platform_product_id": first_pid, "sku": "ONE-SIZE",
                 "spec": "可调节 17-19mm", "category": "耳夹", "price": "40", "currency": "CNY"},
                # 品类参考报价（无单品身份）→ 只能作类目参考
                {"platform": "yiwugo", "category": "戒指", "price": "6.5"},
            ],
            quality_rows=[
                {"subcategory_id": "耳夹", "positive_rate": 0.88, "negative_signals": ["偶有掉色"],
                 "competition_count": 80, "video_count": 150},
                {"subcategory_id": "戒指", "positive_rate": 0.75, "competition_count": 420},
                {"subcategory_id": "袖扣"},          # 无口碑 → 保持未知
            ])
        steps["enrich"] = {"link_states": {k: v for k, v in
                                          _counts(enr.link_map).items()},
                           "visual_ok": sum(1 for v in enr.visual_map.values()
                                            if v.get("status") == "ok"),
                           "offers": enr.offers["by_match_level"], "notes": enr.notes}

        ana = vb.analyze(BATCH_ID, store=store, reg=reg, cfg=cfg, batches_root=BATCHES_ROOT)
        steps["analyze"] = {"report_id": ana["report_id"], "gate_passed": ana["gate_passed"],
                            "counts": ana["counts"], "paths": ana["paths"]}

        snap = store.get_report_snapshot(ana["report_id"])
        pub = publish.publish(BATCH_ID, records=(snap["payload"]["summary"] or {}).get("products", []),
                              report_id=ana["report_id"], db_path=DEMO_DB)
        steps["publish"] = {"action": pub.get("action", "OK"), "inserted": pub["inserted"],
                            "numbering_mismatch": pub["numbering_mismatch"]}

        # 两步审核演示（走既有引擎；这里只演示第一步，不写生产库）
        rev = review.review(BATCH_ID, "审核全部通过", store=store, db_path=DEMO_DB,
                            report_id=ana["report_id"])
        steps["review"] = {"action": rev.get("action"), "updated": len(rev.get("updated") or []),
                           "message": rev.get("message")}

        out = {"batch_id": BATCH_ID, "demo": True,
               "notice": "本批次全部为 DEMO 合成样例，不是真实候选商品；"
                         "用于验证流程与口径，不用于采购决策。",
               "db": DEMO_DB, "batches_root": BATCHES_ROOT, "steps": steps}
        path = os.path.join(BATCHES_ROOT, BATCH_ID, "demo_summary.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _counts(mapping: dict) -> dict:
    out = {}
    for v in mapping.values():
        out[v] = out.get(v, 0) + 1
    return out


def _sub_of_url(url: str) -> str:
    """DEMO 桩用：从 URL 里的 id 反查不到小类，改用全局映射表。"""
    return _URL_SUB.get(url, "")


_URL_SUB: dict = {}


def _prepare_demo_db(path: str) -> None:
    """演示库：建旧库 schema + 增量迁移（publish 需要 V2 关联字段）。"""
    import sqlite3
    from v2 import migrate
    with open(os.path.join(BASE_DIR, "db", "schema.sql"), "r", encoding="utf-8") as f:
        schema = f.read()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(schema)
    finally:
        conn.close()
    migrate.apply(path, do_backup=False)


if __name__ == "__main__":
    sys.exit(main())
