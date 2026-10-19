"""
Skill 5: 竞品店铺监控 - 上新/降价/销量增长识别
对比数据库上一期快照：
  上新 = 本期出现、上期未出现的商品
  降价 = 同商品价格下降 >= 5%
  增长 = 同商品销量增长 >= 50%（**仅当两期 sales_metric_window 声明且一致**）
  未覆盖 = 上期有、本期未见，但**不满足下架三条件**（覆盖完整 + 明确确认不存在）
           → 列入 unavailable，**不得**据此判下架（T32）
仅处理真实数据；无输入则 DATA_MISSING，绝不伪造。
"""
import argparse
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
from db.dao import Dao  # noqa: E402
from data_source_adapter import read_skill_input, to_float, to_int  # noqa: E402
from v2.competitors import (COVERAGE_COMPLETE, COVERAGE_PARTIAL,  # noqa: E402
                            diff_shop)

DROP_THRESHOLD = 0.05      # 降价 >= 5%
SURGE_THRESHOLD = 0.50     # 销量增长 >= 50%
SURGE_MIN_SALES = 3000     # 且当前销量 >= 3000


def load_snapshots() -> (list, str):
    result = read_skill_input("competitor-monitor")
    if not result.is_ok():
        return None, result.message
    return result.data, None


def main():
    ap = argparse.ArgumentParser(description="竞品店铺监控 - 动态识别")
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--db-path", default=None)
    ap.add_argument("--coverage", default=None,
                    choices=["COMPLETE", "PARTIAL"],
                    help="整体抓取完整度；不声明按 PARTIAL 处理（宁可记为不完整，也不凭空断言下架）")
    args = ap.parse_args()

    dao = Dao(args.db_path) if args.db_path else Dao()
    snapshots, err = load_snapshots()
    if snapshots is None:
        print(json.dumps({"status": "DATA_MISSING", "message": f"竞品数据缺失，已跳过本 Skill。原因: {err}",
                          "new_arrivals": [], "price_drops": [], "surge_alerts": [],
                          "unavailable": [], "notes": []},
                         ensure_ascii=False))
        return 0

    # 应用层生成毫秒级批次时间戳（秒级 CURRENT_TIMESTAMP 同秒多批次会撞车）
    batch_ts = datetime.now().isoformat(timespec="milliseconds")

    new_arrivals, price_drops, surge_alerts, unavailable, notes = [], [], [], [], []

    # Nit 5：竞品列表循环外缓存，避免每商品全表查询
    competitor_cache = {c["shop_name"]: c for c in dao.get_active_competitors()}

    for shop_data in snapshots:
        shop_name = shop_data.get("shop_name") or "未知店铺"
        products = shop_data.get("products") or []
        # 覆盖度：店铺级优先，其次全局；未声明 = PARTIAL
        coverage = (shop_data.get("coverage") or args.coverage or COVERAGE_PARTIAL).upper()
        if coverage not in (COVERAGE_COMPLETE, COVERAGE_PARTIAL):
            coverage = COVERAGE_PARTIAL
        cur_window = shop_data.get("sales_metric_window")

        # 找/建竞品（缓存命中；新店铺才入库）
        comp = competitor_cache.get(shop_name)
        if comp is None:
            cid = dao.insert_competitor(shop_name=shop_name, platform="抖音")
            competitor_cache[shop_name] = {"id": cid}
        else:
            cid = comp["id"]

        prev = dao.get_previous_snapshots(cid, before_ts=batch_ts)
        # 上一期的销量口径：旧库快照表未必记录该字段，因此优先取输入文件里显式声明，
        # 其次取库里的（若有）。两处都拿不到 → 口径未知 → 不做增长比较（不猜）。
        prev_window = shop_data.get("prev_sales_metric_window")
        if prev_window is None and prev:
            prev_window = (prev[0] or {}).get("sales_metric_window")

        # 本期快照入库（下期基线）：显式毫秒时间戳 + batch_id
        for p in products:
            name = p.get("product_name")
            if not name:
                continue
            dao.insert_snapshot(cid, name, to_float(p.get("price")) or 0.0,
                                to_int(p.get("sales_volume")) or 0,
                                p.get("product_url"), captured_at=batch_ts,
                                batch_id=args.batch_id)

        # 对比口径统一走 v2.competitors（纯函数，已有契约测试）
        prev_rows = [{"product_name": r.get("product_name"),
                      "price": r.get("price"),
                      "sales_volume": r.get("sales_volume"),
                      "confirmed_absent": r.get("confirmed_absent")} for r in prev]
        cur_rows = [{"product_name": p.get("product_name"),
                     "price": to_float(p.get("price")) or 0.0,
                     "sales_volume": to_int(p.get("sales_volume")) or 0,
                     "confirmed_absent": p.get("confirmed_absent")} for p in products
                    if p.get("product_name")]
        d = diff_shop(prev_rows, cur_rows, coverage=coverage,
                      prev_window=prev_window, cur_window=cur_window)

        for item in d["new_arrivals"]:
            new_arrivals.append({"shop_name": shop_name, "product_name": item["product_name"],
                                 "price": item.get("price")})
        for item in d["price_drops"]:
            price_drops.append(dict(item, shop_name=shop_name))
        for item in d["surge_alerts"]:
            # 保留旧口径的触发门槛：当前销量 >= 3000 才告警
            if (to_int(item.get("sales_volume")) or 0) >= SURGE_MIN_SALES:
                surge_alerts.append({
                    "shop_name": shop_name, "product_name": item["product_name"],
                    "sales_volume": item["sales_volume"],
                    "prev_sales_volume": item["prev_sales_volume"],
                    "metric_window": item.get("metric_window"),
                    "action": "建议触发下一轮评分（竞品同口径销量显著增长，可能为选品盲区）",
                })
        for item in d["unavailable"]:
            unavailable.append(dict(item, shop_name=shop_name))
        notes += [f"{shop_name}: {n}" for n in d["notes"]]

    report = {
        "status": "OK",
        "batch_id": args.batch_id,
        "coverage": args.coverage or COVERAGE_PARTIAL,
        "new_arrivals": new_arrivals,
        "price_drops": price_drops,
        "surge_alerts": surge_alerts,
        "unavailable": unavailable,
        "notes": notes,
        "douyin_competitor_suggestion": (
            "本监控覆盖淘宝/天猫/小红书等跨平台店铺；抖音竞品存在盲区，"
            "建议业务方手动关注 3-5 个抖音同赛道账号（男装配饰类），作为补充"
        ),
    }
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
