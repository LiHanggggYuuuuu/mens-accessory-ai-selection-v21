"""
Skill 3: 价格带分析 - 价格带穿透力模型
- 价格分桶 → 样本加权 → 找样本最集中的价格带
- 建议售价 = 桶内加权中位数
- 基础贡献率 = (售价 - 采购价 - 售价×平台费率 - 履约成本) / 售价
- 基础贡献率 < 10% 一票否决；< 30% 显著标注

⚠️ 口径声明（V2，必须向下游披露）：
- 这里用的是**品类参考成本**（同品类最低批发价，`match_level=CATEGORY_REFERENCE`），
  只能作类目参考，**不得**当作某个具体商品的已验证成本去算商品级利润
  （不同规格/起订量/品质混用会把利润抬高）。商品级利润由 v2.pricing 在拿到
  `EXACT_SKU` / `VERIFIED_EQUIVALENT` 报价后另行计算。
- 数据源销量若拿不到真实数值（Shopme 降级通道销量恒为 0 且为文本标签），
  加权会退化为「样本数最多的桶」——此时必须在输出里标注退化，
  不能把「样本多」说成「最好卖」。
仅处理真实数据；缺失则 DATA_MISSING，绝不伪造。
"""
import argparse
import json
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
from db.dao import Dao  # noqa: E402
from data_source_adapter import read_skill_input, to_float, to_int  # noqa: E402
# 审查 C1（8/23 全量审计）：费率/毛利线统一走 config，消除双轨硬编码漂移
from config import (PLATFORM_FEE_RATE, SHIPPING_COST,  # noqa: E402
                    MARGIN_DEADLINE, MARGIN_TARGET)

# 价格分桶（区间边界；不预设「哪个桶更好」，由样本自身决定）
PRICE_BUCKETS = [
    (0.0, 9.9), (9.9, 19.9), (19.9, 29.9), (29.9, 49.9),
    (49.9, 79.9), (79.9, 149.9), (149.9, float("inf")),
]

COST_MATCH_LEVEL = "CATEGORY_REFERENCE"


def load_inputs() -> (list, list, str):
    """加载商品价格与 1688 货源数据"""
    price_result = read_skill_input("pricing-analyzer", pattern="*_prices.json")
    sourcing_result = read_skill_input("pricing-analyzer", pattern="*_sourcing.json")
    prices = price_result.data if price_result.is_ok() else []
    sourcing = sourcing_result.data if sourcing_result.is_ok() else []
    missing = []
    if not price_result.is_ok():
        missing.append(f"价格数据缺失: {price_result.message}")
    if not sourcing_result.is_ok():
        missing.append(f"货源数据缺失: {sourcing_result.message}")
    return prices, sourcing, "; ".join(missing)


def bucket_of(price: float) -> int:
    for i, (lo, hi) in enumerate(PRICE_BUCKETS):
        if lo <= price < hi:
            return i
    return len(PRICE_BUCKETS) - 1


def weighted_median(pairs) -> float:
    """按销量加权的中位数价格"""
    if not pairs:
        return None
    total = sum(v for _, v in pairs)
    if total <= 0:
        return sorted(p for p, _ in pairs)[len(pairs) // 2]
    s = 0
    for p, v in sorted(pairs):
        s += v
        if s >= total / 2:
            return p
    return pairs[-1][0]


def analyze_category(prices: list, sourcing_list: list, category: str, dao: Dao,
                     batch_id: str) -> dict:
    # 该品类价格数据
    cat_prices = [p for p in prices if p.get("category") == category]
    if not cat_prices:
        return {"category": category, "status": "DATA_MISSING",
                "message": "该品类无价格数据"}

    # 分桶 + 销量加权（审查 3.6：数值转换防御，脏数据不崩脚本）
    buckets = {i: 0 for i in range(len(PRICE_BUCKETS))}
    bucket_sales = {i: 0 for i in range(len(PRICE_BUCKETS))}
    pairs = []
    bucket_pairs = {i: [] for i in range(len(PRICE_BUCKETS))}
    for p in cat_prices:
        price = to_float(p.get("price"))
        if price is None or price <= 0:
            continue
        vol = to_int(p.get("sales_volume")) or 0
        b = bucket_of(price)
        buckets[b] += 1
        bucket_sales[b] += vol
        pair = (price, max(vol, 1))
        pairs.append(pair)
        bucket_pairs[b].append(pair)
    if not pairs:
        return {"category": category, "status": "DATA_MISSING",
                "message": "该品类无有效价格数据"}
    # 样本最集中的桶（注：销量若为二值代理/全 0，这里等价于「样本数最多的桶」，
    # 属于数据源限制导致的退化，必须在输出里标注，不得解读为「最好卖」）
    sales_usable = any(v > 0 for v in bucket_sales.values())
    best_bucket = (max(bucket_sales, key=lambda b: (bucket_sales[b], -b)) if sales_usable
                   else max(buckets, key=lambda b: (buckets[b], -b)))
    lo, hi = PRICE_BUCKETS[best_bucket]
    band_max = 149.9 if hi == float("inf") else hi

    # 审查 3.5：建议售价取"最佳桶内"销量加权中位数（与文档口径一致，
    # 避免整体分布偏离桶中心）
    suggested = weighted_median(bucket_pairs[best_bucket])

    # 品类参考成本：同品类最低批发价。**只作类目参考**，不得当商品级成本。
    cat_sourcing = [s for s in sourcing_list if s.get("category") == category]
    cost = None
    if cat_sourcing:
        costs = [to_float(s.get("sourcing_cost")) for s in cat_sourcing]
        costs = [c for c in costs if c is not None]
        if costs:
            cost = min(costs)

    margin = None
    if cost is not None and suggested:
        fee = suggested * PLATFORM_FEE_RATE
        margin = (suggested - cost - fee - SHIPPING_COST) / suggested
        margin = round(margin, 3)

    degradations = []
    if not sales_usable:
        degradations.append("数据源未提供可用销量：最佳价格带退化为「样本数最多的桶」，"
                            "不代表最好卖（data_source_limitation）")
    if cost is not None:
        degradations.append("成本为品类最低批发价（CATEGORY_REFERENCE），"
                            "不得作为单品的已验证成本用于利润率结论")
    result = {
        "category": category,
        "best_pricing_band": {"min": round(lo, 1), "max": round(band_max, 1)},
        "suggested_price": round(suggested, 1) if suggested else None,
        "estimated_cost": cost,
        "cost_match_level": COST_MATCH_LEVEL,
        "expected_margin": f"{int(margin * 100)}%" if margin is not None else None,
        "degradations": degradations,
        "data_source": "淘宝/天猫/小红书",
        "douyin_pricing_verified": False,
        "status": "OK",
    }
    # 毛利否决标注
    if margin is not None and margin < MARGIN_DEADLINE:
        result["status"] = "PASS"
        result["message"] = f"毛利率仅 {margin:.0%}，低于 10%，一票否决"
    elif margin is not None and margin < MARGIN_TARGET:
        result["message"] = f"毛利率 {margin:.0%}，低于 30% 目标，谨慎推荐"

    # 入库（审查 3.2：仅更新非 None 字段 + 按当前批次定位，避免覆盖已有毛利/跨批次错位）
    dao.update_category_pricing(
        category_name=category,
        band_min=round(lo, 1),
        band_max=round(band_max, 1),
        estimated_cost=cost,
        expected_margin=margin,
        batch_id=batch_id,
    )
    return result


def main():
    ap = argparse.ArgumentParser(description="价格带分析 - 价格带穿透力模型")
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--db-path", default=None)
    ap.add_argument("--categories", default=None, help="逗号分隔的品类列表，缺省读取批次品类")
    args = ap.parse_args()

    dao = Dao(args.db_path) if args.db_path else Dao()
    prices, sourcing, missing_msg = load_inputs()

    # 确定要分析的品类
    if args.categories:
        categories = [c.strip() for c in args.categories.split(",") if c.strip()]
    else:
        categories = [c["category_name"] for c in dao.get_categories_by_batch(args.batch_id)]

    if not categories:
        print(json.dumps({"status": "DATA_MISSING", "results": [],
                          "message": "无待分析品类"}, ensure_ascii=False))
        return 0

    results = []
    for cat in categories:
        r = analyze_category(prices, sourcing, cat, dao, args.batch_id)
        results.append(r)

    print(json.dumps({
        "status": "OK",
        "batch_id": args.batch_id,
        "missing_data": missing_msg,
        "results": results,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
