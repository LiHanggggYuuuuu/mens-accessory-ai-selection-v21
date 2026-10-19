"""
Skill 2: 品类机会分析 - 蓝海品类筛选模型
机会指数 = (sales_growth + 0.5) / ln(supply_count + 1) × content_potential × 1000 (clamp 0-100)
过滤：supply_count < min_supply(默认5，搜索匹配数) 或 sales_growth < 0 的品类剔除
仅处理真实数据；无输入则 DATA_MISSING，绝不伪造。
"""
import argparse
import json
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
from db.dao import Dao  # noqa: E402
from data_source_adapter import read_skill_input  # noqa: E402
# 审查 C1（8/23 全量审计）：内容潜力系数统一走 config（原硬编码 0.8）
from config import CONTENT_POTENTIAL_DEFAULT as DEFAULT_CONTENT_POTENTIAL  # noqa: E402


def load_category_stats() -> (list, str):
    result = read_skill_input("category-opportunity")
    if not result.is_ok():
        return None, result.message
    stats = []
    for it in result.data:
        if isinstance(it, dict) and it.get("category"):
            stats.append(it)
    return stats, None


def opportunity_score(stats: dict, content_potential: float = DEFAULT_CONTENT_POTENTIAL,
                      min_supply: int = 5) -> float:
    """
    机会指数 = (sales_growth + 0.5) / ln(supply_count + 1) × content_potential × 1000
    忠实 PRD 公式（增长率/ln(供给)×潜力），×1000 标定到 0-100 并 clamp。
    - 0.5 为"基线需求"：免费数据源拿不到真实增长率时按 0 保守处理，
      基线 0.5 表示假设存在基础需求，体现"供给越少机会越大"的蓝海逻辑。
    - min_supply：supply_count 为数据源"搜索匹配数"（个位数~几十），
      低于下限视为几乎无货可卖；需求负增长直接剔除。
    """
    supply = stats.get("supply_count", 0) or 0
    # 2026-10-19：增长率为 null 表示**未观测**（降级通道拿不到），按 0 参与计算，
    # 但调用方必须能区分「未知」与「真实零增长」（见 main 里的 growth_known）
    growth_raw = stats.get("sales_growth")
    growth = float(growth_raw) if growth_raw is not None else 0.0
    if supply < min_supply or growth < 0:
        return None
    raw = (growth + 0.5) / math.log(supply + 1) * content_potential * 1000
    return round(min(raw, 100.0), 1)


def main():
    ap = argparse.ArgumentParser(description="品类机会分析 - 蓝海品类筛选")
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--db-path", default=None)
    ap.add_argument("--min-score", type=float, default=60.0)
    ap.add_argument("--min-supply", type=int, default=5,
                    help="供给数(搜索匹配数)下限，低于此值视为无货可卖")
    ap.add_argument("--max-categories", type=int, default=8)
    ap.add_argument("--content-potential", type=float, default=DEFAULT_CONTENT_POTENTIAL)
    ap.add_argument("--data-source", default="淘宝/天猫/1688/小红书",
                    help="数据来源平台（跨平台代理数据）")
    args = ap.parse_args()

    dao = Dao(args.db_path) if args.db_path else Dao()
    stats, err = load_category_stats()
    if stats is None:
        print(json.dumps({
            "status": "DATA_MISSING",
            "recommended_categories": [],
            "message": f"品类数据缺失，已跳过本 Skill。原因: {err}",
        }, ensure_ascii=False))
        return 0

    results = []
    for s in stats:
        score = opportunity_score(s, args.content_potential, min_supply=args.min_supply)
        if score is None:
            continue
        category = s["category"]
        g = s.get("sales_growth")
        growth_pct = ("未知" if g is None
                      else f"+{int(g * 100)}%" if g >= 0 else f"{int(g * 100)}%")
        dao.insert_category(
            category_name=category,
            opportunity_score=score,
            supply_count=s.get("supply_count", 0),
            demand_growth=growth_pct,
            content_potential=args.content_potential,
            batch_id=args.batch_id,
            data_source=args.data_source,
            douyin_competition="UNKNOWN",
        )
        results.append({
            "category": category,
            "opportunity_score": score,
            "supply_count": s.get("supply_count", 0),
            "demand_growth": growth_pct,
            "content_potential": args.content_potential,
            "data_source": args.data_source,
            "douyin_competition": "UNKNOWN",
        })

    results.sort(key=lambda x: -x["opportunity_score"])
    results = [r for r in results if r["opportunity_score"] >= args.min_score][: args.max_categories]

    print(json.dumps({
        "status": "OK" if results else "DATA_MISSING",
        "batch_id": args.batch_id,
        "recommended_categories": results,
        "message": "" if results else "所有候选品类均未达到机会指数阈值",
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
