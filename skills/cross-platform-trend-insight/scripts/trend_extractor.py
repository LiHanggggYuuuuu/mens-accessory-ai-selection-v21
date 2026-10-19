"""
Skill 1: 跨平台趋势洞察 (v1.1) - 关键词提取与热度评分算法
依据蒸馏方法论（见 SKILL.md）：
  热度 = 基础50 + 标题命中10 + 摘要命中5 + 多来源平台命中5 (上限100)
  环比 = 与数据库上一批次同关键词对比，>+10% 为 UP，<-10% 为 DOWN，其余 STABLE
  来源 = 按搜索记录的 platform 字段聚合 source_platforms
仅处理真实数据输入；无输入则报 DATA_MISSING，绝不伪造。
"""
import argparse
import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
from db.dao import Dao, connection  # noqa: E402

# 风格/材质词典（相对稳定，属"设计感/质感"判断维度，非品类范围）
STYLE_LEXICON = [
    "钛钢", "银饰", "黄金", "玉石", "国潮",
    "老钱风", "美式复古", "户外机能", "街头潮流", "亚文化", "克莱因蓝",
    "美拉德", "山系", "日系", "港风", "雅痞", "多巴胺", "极简",
    "男士穿搭", "男生改造", "男生配饰", "机车风", "朋克", "嘻哈", "商务",
]


def _build_lexicon() -> list:
    """品类范围从硬编码改为品类池驱动（2026-08-20 定稿）：
    品类词 = data/category_pool.json 的 confirmed 池（动态）
    风格/材质词 = STYLE_LEXICON（固定）
    品类池读取失败时退化到仅风格词，并向 stderr 告警（审查 2.3）。"""
    try:
        from category_pool import confirmed_flat
        return list(confirmed_flat()) + list(STYLE_LEXICON)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(
            f"[trend_extractor] 警告：品类池读取失败，词典退化为仅风格词"
            f"（品类覆盖骤减）。原因: {exc}\n")
        return list(STYLE_LEXICON)


KEYWORD_LEXICON = _build_lexicon()

# 多词短语（N-gram 识别）
# 审查 2.1：已删除"男士香水"——香水属黑名单品类，短语残留会绕过 blocked 排除
PHRASES = ["钛钢项链", "老钱风皮带", "男士钛钢", "极简男士", "美式复古风",
           "户外机能风", "山系穿搭", "日系穿搭", "银饰戒指",
           "潮流屁帘", "美式方巾", "复古镜框", "渔夫帽穿搭", "腰链裤链",
           "街头潮流配饰", "机能风胸针"]


def load_search_results():
    """加载 Agent 写入的多平台搜索真实结果"""
    from data_source_adapter import read_skill_input
    result = read_skill_input("cross-platform-trend-insight")
    if not result.is_ok():
        return None, result.message
    items = result.data
    # 兼容直接传目录场景
    records = []
    for it in items:
        if isinstance(it, dict) and ("title" in it or "snippet" in it):
            records.append(it)
    return records, None


def extract_keywords(records: list, seed_keywords: list = None) -> dict:
    """基于词典 + 短语识别提取关键词，统计命中与来源平台
    审查 D1（8/23 全量审计）：seed_keywords 参数真正参与提取——在词典基础上
    叠加 Agent 传入的种子词（默认 config.SEED_KEYWORDS），修复"定义了却没用"。"""
    hits = Counter()
    title_hits = Counter()      # 审查 3.3：标题命中计数（+10/次）
    snippet_hits = Counter()    # 摘要命中计数（+5/次）
    examples = {}
    sources = {}          # kw -> set(platform)
    # D1：扩展词表 = 词典 + 种子词（去重）
    lexicon = set(KEYWORD_LEXICON)
    if seed_keywords:
        lexicon |= {s.strip() for s in seed_keywords if s and s.strip()}
    for rec in records:
        title = rec.get("title", "")
        snippet = rec.get("snippet", "")
        url = rec.get("url", "")
        platform = rec.get("platform") or "未知"
        text = f"{title} {snippet}"
        matched = set()
        # 短语优先（更长更精准）
        for phrase in PHRASES:
            if phrase in text:
                matched.add(phrase)
                _count_keyword(hits, title_hits, snippet_hits, examples,
                               phrase, title, snippet, url)
        # 单词词典（含 D1 种子词）
        for kw in lexicon:
            if kw in text:
                matched.add(kw)
                _count_keyword(hits, title_hits, snippet_hits, examples,
                               kw, title, snippet, url)
        for kw in matched:
            sources.setdefault(kw, set()).add(platform)
    return hits, title_hits, snippet_hits, examples, sources


def _count_keyword(hits, title_hits, snippet_hits, examples, kw, title, snippet, url):
    hits[kw] += 1
    if kw in title:
        title_hits[kw] += 1
    if kw in snippet:
        snippet_hits[kw] += 1
    if kw not in examples:
        ex = title or snippet
        if ex:
            examples[kw] = {"title": ex[:80], "url": url}
    else:
        if len(examples[kw].get("urls", [])) < 3:
            examples[kw].setdefault("urls", []).append(url or "")


def compute_heat(hits: Counter, title_hits: Counter, snippet_hits: Counter,
                 sources: dict) -> dict:
    """审查 3.3：热度评分与 SKILL.md 一致——
    基础50 + 标题命中10/次 + 摘要命中5/次 + 多平台命中5（按关键词自身平台数），上限100"""
    scores = {}
    for kw in hits:
        score = 50 + min(title_hits.get(kw, 0), 5) * 10 \
                + min(snippet_hits.get(kw, 0), 5) * 5
        if len(sources.get(kw, set())) > 1:
            score += 5
        scores[kw] = min(score, 100)
    return scores


def compute_direction(dao: Dao, keyword: str, current_score: int) -> str:
    """环比判断：对比上一批次同关键词热度"""
    with connection(dao.db_path) as conn:
        row = conn.execute(
            "SELECT heat_score FROM trends WHERE keyword = ? "
            "ORDER BY captured_at DESC LIMIT 1 OFFSET 1",
            (keyword,),
        ).fetchone()
    if row is None or not row["heat_score"]:
        return "UP" if current_score >= 60 else "STABLE"
    prev = row["heat_score"]
    if prev == 0:
        return "STABLE"
    delta = (current_score - prev) / prev
    if delta > 0.10:
        return "UP"
    if delta < -0.10:
        return "DOWN"
    return "STABLE"


def main():
    ap = argparse.ArgumentParser(description="跨平台趋势洞察 - 关键词提取与热度评分")
    ap.add_argument("--batch-id", required=True, help="工作流批次号")
    # 审查 D1（8/23 全量审计）：--seed-keywords/--time-range 曾定义了但从未读取——
    # 修复为读取 config 默认值并真正使用（seed 扩展提取词表，见 extract_keywords 调用）
    from config import SEED_KEYWORDS, TIME_RANGE, TREND_MIN_HEAT, TREND_MAX_ITEMS  # noqa: E402
    ap.add_argument("--seed-keywords",
                    default=",".join(SEED_KEYWORDS),
                    help="种子关键词（逗号分隔，扩展提取词表；默认 config.SEED_KEYWORDS）")
    ap.add_argument("--time-range", default=TIME_RANGE,
                    help="时间范围标注（默认 config.TIME_RANGE）")
    ap.add_argument("--db-path", default=None)
    ap.add_argument("--min-heat", type=int, default=TREND_MIN_HEAT,
                    help="最低热度阈值（默认 config.TREND_MIN_HEAT）")
    ap.add_argument("--max-trends", type=int, default=TREND_MAX_ITEMS,
                    help="最多输出趋势词数（默认 config.TREND_MAX_ITEMS）")
    args = ap.parse_args()

    dao = Dao(args.db_path) if args.db_path else Dao()

    records, err = load_search_results()
    if records is None:
        print(json.dumps({
            "status": "DATA_MISSING",
            "trends": [],
            "message": f"趋势数据缺失，已跳过本 Skill。原因: {err}",
        }, ensure_ascii=False))
        return 0

    # 审查 D1（8/23 全量审计）：seed-keywords 真正传入提取（此前定义未用）
    hits, title_hits, snippet_hits, examples, sources = extract_keywords(
        records, seed_keywords=[s for s in args.seed_keywords.split(",") if s])
    if not hits:
        print(json.dumps({
            "status": "DATA_MISSING",
            "trends": [],
            "message": "搜索结果中未命中任何行业关键词，无有效趋势输出",
        }, ensure_ascii=False))
        return 0

    # 审查 3.3：按关键词自身的标题/摘要命中与平台数计分
    scores = compute_heat(hits, title_hits, snippet_hits, sources)
    # 过滤阈值并按热度降序
    top = sorted(
        [(kw, sc) for kw, sc in scores.items() if sc >= args.min_heat],
        key=lambda x: -x[1],
    )[: args.max_trends]

    trends_out = []
    for kw, sc in top:
        direction = compute_direction(dao, kw, sc)
        ex = examples.get(kw, {})
        content_examples = []
        if ex.get("title"):
            content_examples.append(ex["title"])
        content_examples.extend(ex.get("urls", []))
        source_platforms = sorted(sources.get(kw, set()))
        # 入库 (v1.1: 来源平台 + 抖音验证状态标注)
        dao.insert_trend(keyword=kw, heat_score=sc, trend_direction=direction,
                         content_examples=content_examples[:5], batch_id=args.batch_id,
                         source_platforms=source_platforms,
                         douyin_verified="UNVERIFIED")
        trends_out.append({
            "keyword": kw,
            "heat_score": sc,
            "trend_direction": direction,
            "source_platforms": source_platforms,
            "douyin_verified": "UNVERIFIED",
            "content_examples": content_examples[:5],
        })

    print(json.dumps({
        "status": "OK",
        "batch_id": args.batch_id,
        "trends": trends_out,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
