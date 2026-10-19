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
    ("戒指", "戒指"), ("指环", "戒指"), ("ring", "戒指"),
    # —— 颈饰 ——
    ("古巴链", "古巴链"), ("蛇骨链", "蛇骨链"), ("锁骨链", "锁骨链"),
    ("毛衣链", "毛衣链"), ("吊坠", "吊坠"), ("pendant", "吊坠"),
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
    ("冷帽", "冷帽"), ("毛线帽", "毛线帽"), ("针织帽", "毛线帽"), ("beanie", "冷帽"),
    ("墨镜", "墨镜"), ("太阳镜", "墨镜"), ("sunglass", "墨镜"),
    ("眼镜框", "眼镜框"), ("镜框", "镜框"), ("eyeglass frame", "镜框"),
    ("帽子", "棒球帽"), ("cap", "棒球帽"), ("hat", "渔夫帽"),
    # —— 耳饰 ——
    ("耳钉", "耳钉"), ("耳环", "耳环"), ("耳夹", "耳夹"),
    ("earring", "耳钉"), ("ear stud", "耳钉"), ("ear cuff", "耳夹"),
    # —— 腰饰 ——
    ("铆钉腰带", "铆钉腰带"), ("皮带", "皮带"), ("腰带", "皮带"), ("belt", "皮带"),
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
    ("屁帘", "屁帘"),
    # —— 颈巾/方巾 ——
    ("bandana", "bandana"), ("方巾", "方巾"), ("头巾", "头巾"),
    ("scarf", "方巾"), ("handkerchief", "口袋巾"),
]

# 只在标题里出现、但不构成品类的词（避免「口罩」被判成口罩链）
_GUARD = re.compile(r"口罩(?!链|绳|挂)", re.I)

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

    def classify(self, text: str) -> tuple[str | None, str]:
        raw = str(text or "")
        if not raw.strip():
            return None, ""
        if is_apparel(raw):
            # 服装不是配饰：即使标题里堆了「方巾/肩章」等词也不归入配饰小类
            return None, "APPAREL"
        low = raw.lower()
        for kw, sid in self.rules:
            if kw in low:
                if kw == "口罩" and _GUARD.search(raw):
                    continue
                return sid, kw
        return None, ""


_DEFAULT = _Rules(RULES)


def classify_subcategory(text: str, rules: _Rules | None = None) -> tuple[str | None, str]:
    """返回 (小类 id, 命中的关键词)；命中不到返回 (None, "")。"""
    return (rules or _DEFAULT).classify(text)


def classify_or_unclassified(text: str, rules: _Rules | None = None) -> str:
    sid, _ = classify_subcategory(text, rules)
    return sid or "未分类"
