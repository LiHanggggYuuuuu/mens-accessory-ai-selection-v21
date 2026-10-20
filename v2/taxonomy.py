# -*- coding: utf-8 -*-
"""标题 → 52 小类标准分类（V1 桥接与 V2 共用同一套品类口径）。

背景（恢复方案 §8 任务 7）：V1 桥接脚本此前把商品归到「男士项链/男士戒指」这类
自造品类，与 V2 的 10 大类 52 小类注册表不是一套词，导致两边覆盖率无法比较，
也让 `dao.get_category_by_name()` 取不到成本。

本模块只做**关键词 → 小类 id** 的确定性映射：
- 规则按「具体 → 泛化」排序，先命中先返回（`古巴链` 优先于 `项链`）；
- 命中不到返回 (None, "")，由调用方标「未分类」，绝不硬塞进某个大类。
"""
from __future__ import annotations

import re

# (关键词, 小类 id)；顺序即优先级。关键词用小写比较。
RULES: list[tuple[str, str]] = [
    # —— 指饰 ——
    ("印章戒", "印章戒"), ("开口戒", "开口戒"), ("素圈", "素圈"),
    # 别名（2026-10-20 补）：站内真实标题常用「方戒」「光面戒指」，不补会永远归到「戒指」
    ("方戒", "印章戒"), ("光面戒指", "素圈"),
    ("戒指", "戒指"), ("指环", "戒指"), ("ring", "戒指"),
    # —— 颈饰 ——
    ("古巴链", "古巴链"), ("蛇骨链", "蛇骨链"), ("锁骨链", "锁骨链"),
    ("毛衣链", "毛衣链"), ("吊坠", "吊坠"), ("pendant", "吊坠"),
    # 别名：链型 + 项链 的组合写法（「古巴项链」不含连续的「古巴链」）
    ("古巴项链", "古巴链"), ("蛇骨项链", "蛇骨链"), ("长项链", "毛衣链"),
    ("choker", "choker"), ("项圈", "choker"), ("颈链", "锁骨链"),
    ("项链", "项链"), ("necklace", "项链"), ("chain", "项链"),
    # —— 腕饰 ——
    ("手表", "手表"), ("腕表", "手表"), ("watch", "手表"),
    ("手串", "手串"), ("佛珠", "手串"), ("念珠", "手串"),
    ("手环", "手环"), ("手镯", "手环"), ("bangle", "手环"),
    ("护腕", "护腕"), ("腕带", "腕带"), ("wristband", "腕带"),
    ("手链", "手链"), ("bracelet", "手链"),
    # —— 头饰 ——
    ("棒球帽", "棒球帽"), ("鸭舌帽", "棒球帽"), ("baseball cap", "棒球帽"),
    ("渔夫帽", "渔夫帽"), ("bucket hat", "渔夫帽"),
    ("报童帽", "报童帽"), ("贝雷帽", "贝雷帽"), ("beret", "贝雷帽"),
    # 别名：八角帽／前进帽＝报童帽（flat cap）的站内常用叫法。
    # 不加「前进帽」时，标题「…前进帽贝雷帽…」只命中贝雷帽，会被当成贝雷帽的
    # 确定证据（2026-10-20 实测：一度把贝雷帽误升为 A 级）。
    ("八角帽", "报童帽"), ("前进帽", "报童帽"),
    ("冷帽", "冷帽"), ("毛线帽", "毛线帽"), ("针织帽", "毛线帽"), ("beanie", "冷帽"),
    ("墨镜", "墨镜"), ("太阳镜", "墨镜"), ("sunglass", "墨镜"),
    ("眼镜框", "眼镜框"), ("镜框", "镜框"), ("eyeglass frame", "镜框"),
    # 别名：镜架＝镜框，不加则「镜架 男」整批落到未分类
    ("镜架", "镜框"),
    ("帽子", "棒球帽"), ("cap", "棒球帽"), ("hat", "渔夫帽"),
    # —— 耳饰 ——
    ("耳钉", "耳钉"), ("耳环", "耳环"), ("耳夹", "耳夹"),
    # 别名：耳骨夹＝耳夹的一个款式
    ("耳骨夹", "耳夹"),
    ("earring", "耳钉"), ("ear stud", "耳钉"), ("ear cuff", "耳夹"),
    # —— 腰饰 ——
    ("铆钉腰带", "铆钉腰带"), ("铆钉皮带", "铆钉腰带"),
    ("皮带", "皮带"), ("腰带", "皮带"), ("belt", "皮带"),
    ("裤链", "裤链"), ("pants chain", "裤链"), ("wallet chain", "裤链"),
    ("腰链", "腰链"), ("钥匙链", "钥匙链"),
    # —— 脚部 ——
    ("潮袜", "潮袜"), ("袜", "袜子"), ("sock", "袜子"),
    # —— 服饰小物 ——
    ("胸针", "胸针"), ("brooch", "胸针"), ("lapel pin", "胸针"),
    ("徽章", "徽章"), ("badge", "徽章"), ("袖章", "袖章"), ("臂章", "袖章"),
    ("袖扣", "袖扣"), ("cufflink", "袖扣"),
    ("领针", "领针"), ("领带夹", "领带夹"), ("tie clip", "领带夹"),
    ("口袋巾", "口袋巾"), ("胸巾", "口袋巾"), ("pocket square", "口袋巾"),
    ("肩章", "肩章"), ("epaulette", "肩章"),
    # —— 挂饰 ——
    ("钥匙扣", "钥匙扣"), ("keychain", "钥匙扣"), ("key ring", "钥匙扣"),
    ("口罩链", "口罩链"), ("口罩绳", "口罩链"), ("mask chain", "口罩链"),
    ("包挂", "包挂"), ("bag charm", "包挂"),
    ("眼镜链", "眼镜链"), ("glasses chain", "眼镜链"),
    # 别名：墨镜链/墨镜挂链 常被「墨镜」抢走，长词优先才能归对
    ("墨镜挂链", "眼镜链"), ("墨镜链", "眼镜链"),
    ("屁帘", "屁帘"),
    # —— 颈巾/方巾 ——
    ("bandana", "bandana"), ("方巾", "方巾"), ("头巾", "头巾"),
    ("scarf", "方巾"), ("handkerchief", "口袋巾"),
]

# 只在标题里出现、但不构成品类的词（避免「口罩」被判成口罩链）
_GUARD = re.compile(r"口罩(?!链|绳|挂)", re.I)

# 通用词：只说明「是帽子」，不说明是哪一款。判定时让位于具体款式词，
# 否则「贝雷帽…鸭舌帽」会被前面的「帽子/鸭舌帽」规则抢走（2026-10-20 实测）。
_GENERIC = ("帽子", "帽", "hat", "cap", "headwear")


def _is_generic(kw: str) -> bool:
    return str(kw).lower() in _GENERIC

# 服装类：不是配饰。降级通道会夹带（实测「男士帽子」返回毛衣/针织衫一批），
# 必须在选品入口就剔除，而不是归到「未分类」再混进候选池。
# 注意排除 裤链/西装口袋巾/袖扣等含服装词的配饰。
APPAREL_PAT = re.compile(
    r"毛衣(?!链)|针织衫|开衫|卫衣|夹克|外套|T恤|衬衫(?!夹)|打底衫|连衣裙|半身裙|"
    r"羽绒|风衣|马甲|背心|睡衣|内衣|泳衣|裤(?!链)|鞋子?", re.I)


def is_apparel(text: str) -> bool:
    """标题描述的是服装而非配饰。"""
    return bool(APPAREL_PAT.search(str(text or "")))


class _Rules:
    def __init__(self, rules):
        # 长关键词优先，避免「手链」抢走「手链条」这类更具体表述
        self.rules = sorted(rules, key=lambda kv: -len(kv[0]))
        self._order = {kw: i for i, (kw, _sid) in enumerate(self.rules)}

    def pairs(self, text: str) -> list[tuple[str, str]]:
        """标题命中的 (关键词, 小类)，按匹配优先级排序。"""
        raw = str(text or "")
        if not raw.strip() or is_apparel(raw):
            return []
        low = raw.lower()
        hits = []
        for kw, sid in self.rules:
            if kw not in low:
                continue
            if kw == "口罩" and _GUARD.search(raw):
                continue
            hits.append((kw, sid))
        hits.sort(key=lambda kv: (_is_generic(kv[0]), -len(kv[0]), low.find(kv[0]),
                                  self._order.get(kv[0], 999)))
        return hits

    def matches(self, text: str) -> list[str]:
        """标题命中的全部小类（按匹配优先级排序，去重保序）。

        用途是**暴露歧义**而不改判定：义乌购标题常把多种款式堆在一起
        （「贝雷帽…鸭舌帽」），只报一个类会让覆盖统计出现假达标。
        """
        out = []
        for _kw, sid in self.pairs(text):
            if sid not in out:
                out.append(sid)
        return out

    def classify(self, text: str) -> tuple[str | None, str]:
        raw = str(text or "")
        if not raw.strip():
            return None, ""
        if is_apparel(raw):
            # 服装不是配饰：即使标题里堆了「方巾/肩章」等词也不归入配饰小类
            return None, "APPAREL"
        low = raw.lower()
        best = None
        for kw, sid in self.rules:
            if kw not in low:
                continue
            if kw == "口罩" and _GUARD.search(raw):
                continue
            key = (_is_generic(kw), -len(kw), low.find(kw), self._order.get(kw, 999))
            if best is None or key < best[0]:
                best = (key, sid, kw)
        if best is None:
            return None, ""
        return best[1], best[2]


_DEFAULT = _Rules(RULES)


def classify_subcategory(text: str, rules: _Rules | None = None) -> tuple[str | None, str]:
    """返回 (小类 id, 命中的关键词)；命中不到返回 (None, "")。"""
    return (rules or _DEFAULT).classify(text)


def classify_or_unclassified(text: str, rules: _Rules | None = None) -> str:
    sid, _ = classify_subcategory(text, rules)
    return sid or "未分类"


def matched_subcategories(text: str, rules: _Rules | None = None) -> list[str]:
    """标题命中的全部小类（优先级从高到低）。

    只用于**标注歧义**，不改变 `classify_subcategory` 的结果：
    一个标题命中 ≥2 个小类时，把它当某个类的「达标证据」是不稳的。
    """
    return (rules or _DEFAULT).matches(text)


def matched_specific_subcategories(text: str, rules: _Rules | None = None) -> list[str]:
    """只算**具体款式词**命中的小类（通用词「帽子/hat/cap」不计）。

    判定歧义必须用它：否则「渔夫帽 大檐 帽子」会因为「帽子→棒球帽」被算成
    同时属于两个小类，把整个帽类都误标成归属存疑。
    """
    out: list[str] = []
    for kw, sid in (rules or _DEFAULT).pairs(text):
        if _is_generic(kw):
            continue
        if sid not in out:
            out.append(sid)
    return out


# 证据强度：只有「具体款式词且没有第二个具体款式词」才算硬证据
EV_SOLID = "SOLID"                # 具体词命中，且没有别的小类具体词
EV_AMBIGUOUS = "AMBIGUOUS"        # 同时命中 ≥2 个小类的具体词（如「贝雷帽 鸭舌帽」）
EV_GENERIC_ONLY = "GENERIC_ONLY"  # 只靠通用词命中（如「帽子」→ 棒球帽），不足以定性
EV_NO_MATCH = "NO_MATCH"


def evidence_quality(title: str, sub: str, rules: _Rules | None = None) -> str:
    """判断某标题能否作为某个小类的**硬证据**。

    实测动机（2026-10-20）：
    - 棒球帽唯一「合格」款标题是「画家帽…鸭舌帽…贝雷帽」→ 其实是贝雷帽（AMBIGUOUS）；
    - 一串「帽子男帽子学生军训帽」只靠通用词「帽子」归进棒球帽（GENERIC_ONLY）；
    - 反过来「渔夫帽…帽子」里的「帽子」不该让它变成歧义（通用词不算竞争类）。
    """
    pairs = (rules or _DEFAULT).pairs(title)
    if not pairs:
        return EV_NO_MATCH
    specific = [(kw, sid) for kw, sid in pairs if not _is_generic(kw)]
    sids: list[str] = []
    for _kw, sid in specific:
        if sid not in sids:
            sids.append(sid)
    if sub not in sids:
        return EV_GENERIC_ONLY if any(sid == sub for _kw, sid in pairs) else EV_NO_MATCH
    return EV_SOLID if len(sids) == 1 else EV_AMBIGUOUS
