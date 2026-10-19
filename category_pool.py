# -*- coding: utf-8 -*-
"""
三态品类池管理模块 — 取代硬编码品类词典

confirmed = 已人工确认的常规品类（搜索种子词）
candidate = 大模型发散 + 数据验证后待确认的候选品类
blocked   = 店主否掉的品类黑名单

品类范围确定机制（2026-08-20 定稿）：
  稳定骨架（confirmed 定稿 10 大类） + 动态单品（大模型发散进 candidate）
  每次选品跑完推候选清单 → 店主「纳入 A,B」/「拉黑 C」→ 本模块更新三态池
"""
import json
import os

import config

# 新品类词 → 大类 的显式归类映射（品类发现 confirm 时使用）。
# 数据驱动：随品类发现补充（如「古巴链/蛇骨链」语义属颈饰项链类，但字符串不含"项链"）。
# 仅作归类辅助，不是搜索词硬编码；优先于字符串匹配，避免新词被归「其他」导致覆盖度失真。
CLASSIFY_ALIASES = {
    "颈饰": ["古巴链", "蛇骨链", "项链", "锁骨链", "choker", "吊坠", "毛衣链", "小熊项链"],
    "腰饰": ["铆钉腰带", "腰带", "腰封", "腰链", "裤链", "钥匙链", "身体链"],
    "头饰": ["棒球帽", "渔夫帽", "冷帽", "毛线帽", "贝雷帽", "报童帽", "头巾", "墨镜", "镜框", "眼镜框", "发带"],
    "挂饰": ["口罩链", "包挂", "屁帘", "眼镜链", "钥匙扣", "挂链"],
    "腕饰": ["手表", "手链", "手环", "手串", "腕带", "护腕"],
    "耳饰": ["耳环", "耳钉", "耳夹"],
    "指饰": ["戒指", "素圈", "印章戒", "开口戒"],
    "服饰小物": ["胸针", "徽章", "袖章", "袖扣", "领针", "领带夹", "口袋巾", "肩章"],
    "颈巾方巾": ["方巾", "bandana"],
    "脚部": ["潮袜", "袜子"],
}


def load_pool() -> dict:
    """读取三态品类池"""
    with open(config.CATEGORY_POOL_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_pool(pool: dict) -> None:
    """写回三态品类池（审查 2.4：先写 .tmp 再替换，replace 受限则回退直接写，
    任一步失败抛错、原文件不被破坏）"""
    tmp = config.CATEGORY_POOL_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(pool, f, ensure_ascii=False, indent=2)
        try:
            os.replace(tmp, config.CATEGORY_POOL_PATH)
        except OSError:
            # os.replace 在受限环境可能失败，回退直接写（原文件此刻尚未被破坏）
            with open(config.CATEGORY_POOL_PATH, "w", encoding="utf-8") as f:
                json.dump(pool, f, ensure_ascii=False, indent=2)
    except OSError as exc:
        raise RuntimeError(f"品类池写入失败: {exc}") from exc


def confirmed_flat() -> list:
    """展平 confirmed 池 → 扁平关键词列表（大类名 + 单品词），用作搜索种子词"""
    pool = load_pool()
    words = []
    for cat, items in pool["confirmed"].items():
        words.append(cat)
        words.extend(items)
    return words


def confirmed_set() -> set:
    return set(confirmed_flat())


def confirmed_categories() -> list:
    """展平 confirmed 池 → 大类名列表（不含单品词）。
    审查 P2（8/21）：覆盖度门禁基准改为大类（11 个），避免 61 单品词
    导致门禁数学上不可达（单批 8-15 商品永远 <50%）。"""
    pool = load_pool()
    return list(pool["confirmed"].keys())


def add_candidates(items: list) -> dict:
    """候选品类词写入 candidate 池（去重，排除已 confirmed / blocked）。
    审查 O1（8/23 全量审计）：当前零调用——V1.6.6 后 cmd_commit 直接调 cp.confirm
    进常规池；本函数保留供"候选池只留店主未表态词"场景复用。"""
    pool = load_pool()
    existing = set(pool["candidate"]) | confirmed_set() | set(pool["blocked"])
    added = []
    for it in items:
        it = (it or "").strip()
        if it and it not in existing:
            pool["candidate"].append(it)
            existing.add(it)
            added.append(it)
    save_pool(pool)
    return {"added": added, "candidate_count": len(pool["candidate"])}


def _classify(word: str, pool: dict) -> str:
    """按关键词把新词归类到大类；匹配不到返回 None。
    归类顺序：① 显式映射（CLASSIFY_ALIASES，数据驱动随品类发现补充）
    ② 大类名/单品词字符串匹配（包含关系）

    P01 修复（2026-10-11）：空串/空白词直接返回 None。原实现 `word in cat`
    在 word="" 时恒真，会把空品类误归到第一个大类（并让覆盖统计虚高）。
    """
    word = (word or "").strip()
    if not word:
        return None
    # ① 显式映射优先（新品类词 → 大类，避免"古巴链"因不含"项链"二字被归「其他」）。
    # 精确匹配 + 包含匹配（别名 ≥2 字）："机能腰带" 含 "腰带" → 腰饰；"古巴项链" 含 "项链" → 颈饰
    for cat, aliases in CLASSIFY_ALIASES.items():
        if word in aliases:
            return cat
        for a in aliases:
            if len(a) >= 2 and a in word:
                return cat
    # ② 字符串匹配兜底（要求至少 1 个字符且非空白——P01：空串不得泛化匹配）
    for cat, items in pool["confirmed"].items():
        if cat and (word in cat or cat in word):
            return cat
        for it in items:
            if it and (word in it or it in word):
                return cat
    return None


def confirm(items: list) -> dict:
    """candidate → confirmed（自动归类到 10 大类）。

    P01/PRD §6.1 修复（2026-10-11）：**不再使用「其他」兜底大类**——
    PRD 明确"不擅自加『其他』兜底"。无法归类的词写入 `unclassified`
    等待人工指定大类，不污染 10 大类覆盖统计。
    """
    pool = load_pool()
    result = {}
    for it in items:
        it = (it or "").strip()
        if not it:
            continue
        if it in pool["blocked"]:
            result[it] = "已在黑名单，跳过"
            continue
        cat = _classify(it, pool)
        if not cat:
            pool.setdefault("unclassified", [])
            if it not in pool["unclassified"]:
                pool["unclassified"].append(it)
            if it in pool["candidate"]:
                pool["candidate"].remove(it)
            result[it] = "无法归类，已记入 unclassified（需人工指定大类，未纳入常规池）"
            continue
        pool["confirmed"].setdefault(cat, [])
        if it not in pool["confirmed"][cat]:
            pool["confirmed"][cat].append(it)
        if it in pool["candidate"]:
            pool["candidate"].remove(it)
        result[it] = f"纳入「{cat}」"
    save_pool(pool)
    return result


def block(items: list) -> dict:
    """品类词拉黑：加入 blocked，并从 confirmed/candidate 移除。
    注意：block 针对「单品词」，传入大类名（如"头饰"）只拉黑该词本身，
    不自动拉黑其子词——需逐个列明子词。"""
    pool = load_pool()
    result = {}
    for it in items:
        it = (it or "").strip()
        if not it:
            continue
        if it not in pool["blocked"]:
            pool["blocked"].append(it)
        for cat, its in list(pool["confirmed"].items()):
            if it in its:
                its.remove(it)
                if not its:
                    del pool["confirmed"][cat]
        if it in pool["candidate"]:
            pool["candidate"].remove(it)
        result[it] = "已拉黑"
    save_pool(pool)
    return result


def summary() -> dict:
    """品类池摘要（供清单推送）"""
    pool = load_pool()
    confirmed_words = confirmed_set()
    return {
        "confirmed_count": len(confirmed_words),
        "candidate": pool["candidate"],
        "blocked": pool["blocked"],
        "unclassified": pool.get("unclassified", []),
    }
