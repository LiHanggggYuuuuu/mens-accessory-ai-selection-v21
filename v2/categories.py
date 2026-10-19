# -*- coding: utf-8 -*-
"""标准分类注册表（PRD FR-02 §6.1）。

保留原 `data/category_pool.json` 三态语义（confirmed/candidate/blocked），
在其上增加**独立的标准分类注册表**，提供稳定的 `major_id/subcategory_id`
与展示名、别名、适用来源。首次迁移由当前池生成，**不擅自删词、合并词或加「其他」兜底**。

ID 设计说明（与 PRD 示例 `finger_open_ring` 的差异，已在回执披露）：
本项目既有代码与数据库均以**品类中文词**作为 category 标识，为保持历史可追溯性
与零迁移风险，标准 `subcategory_id` 直接采用品类中文词（稳定、唯一、可读）。
`major_id` 采用大类中文名。别名关系（冷帽/毛线帽、镜框/眼镜框）记录为
**待确认别名**（PENDING），未确认前不合并统计分母。

分类优先级（PRD §6.1）：显式可信类目映射 → 经确认别名 → 结合标题和属性的模型提议。
模糊匹配不能用空字符串或单字泛化（P01）。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POOL_PATH = os.path.join(BASE_DIR, "data", "category_pool.json")
REGISTRY_PATH = os.path.join(BASE_DIR, "data", "category_registry.json")

STATUS_CONFIRMED = "CONFIRMED"
STATUS_ALIAS = "ALIAS"
STATUS_PROPOSED = "PROPOSED"
STATUS_CANDIDATE = "CANDIDATE"
STATUS_BLOCKED = "BLOCKED"
STATUS_UNCLASSIFIED = "UNCLASSIFIED"
# 来源没声明品类、但观测来自**以该小类为目标**的搜索任务 → 按任务目标暂归。
# 必须与 CONFIRMED 区分：这是检索意图推断，不是来源证据（覆盖统计要计入，
# 但报告需注明口径，否则又是另一种「覆盖误判」）。
STATUS_QUERY_TARGET = "QUERY_TARGET"

# 疑似近义小类（待确认别名，未确认前不合并分母）——PRD §6.1 明确点名
DEFAULT_ALIAS_CANDIDATES = [
    {"a": "冷帽", "b": "毛线帽", "status": "PENDING", "note": "疑似近义，未确认前不合并统计分母"},
    {"a": "镜框", "b": "眼镜框", "status": "PENDING", "note": "疑似近义，未确认前不合并统计分母"},
]


@dataclass
class Subcategory:
    subcategory_id: str
    display: str
    major_id: str
    aliases: list = field(default_factory=list)
    status: str = STATUS_CONFIRMED
    sources: list = field(default_factory=list)


@dataclass
class Registry:
    majors: dict = field(default_factory=dict)        # major_id -> [Subcategory]
    blocked: list = field(default_factory=list)
    alias_candidates: list = field(default_factory=list)
    candidate_words: list = field(default_factory=list)
    unclassified: list = field(default_factory=list)
    source: str = ""

    def subcategory(self, sid: str) -> Subcategory | None:
        for subs in self.majors.values():
            for s in subs:
                if s.subcategory_id == sid:
                    return s
        return None

    def major_of(self, sid: str) -> str | None:
        s = self.subcategory(sid)
        return s.major_id if s else None

    def enabled_subcategories(self) -> list:
        out = []
        for mid, subs in self.majors.items():
            for s in subs:
                if s.status == STATUS_CONFIRMED:
                    out.append(s)
        return out

    def enabled_subcategory_ids(self) -> list:
        return [s.subcategory_id for s in self.enabled_subcategories()]

    def enabled_major_ids(self) -> list:
        return list(self.majors.keys())

    def word_to_major(self) -> dict:
        m = {}
        for mid, subs in self.majors.items():
            m[mid] = mid
            for s in subs:
                m[s.subcategory_id] = mid
                for a in s.aliases:
                    m[a] = mid
        return m


def build_registry() -> dict:
    """由 category_pool.json 生成注册表结构（首次迁移用；不删词/不合并/不加兜底）。"""
    with open(POOL_PATH, "r", encoding="utf-8") as f:
        pool = json.load(f)
    majors = []
    for major, words in pool.get("confirmed", {}).items():
        subs = [{"subcategory_id": w, "display": w, "aliases": [], "status": STATUS_CONFIRMED,
                 "sources": []} for w in words]
        majors.append({"major_id": major, "display": major, "enabled": True,
                       "subcategories": subs})
    return {
        "schema_version": "2.0",
        "generated_from": "data/category_pool.json",
        "majors": majors,
        "blocked": list(pool.get("blocked", [])),
        "candidate_words": list(pool.get("candidate", [])),
        "unclassified": list(pool.get("unclassified", [])),
        "alias_candidates": list(DEFAULT_ALIAS_CANDIDATES),
    }


def write_registry(path: str = REGISTRY_PATH) -> dict:
    reg = build_registry()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return reg


def _from_dict(data: dict) -> Registry:
    majors = {}
    for m in data.get("majors", []):
        subs = [Subcategory(subcategory_id=s["subcategory_id"], display=s.get("display", s["subcategory_id"]),
                            major_id=m["major_id"], aliases=list(s.get("aliases") or []),
                            status=s.get("status", STATUS_CONFIRMED),
                            sources=list(s.get("sources") or []))
                for s in m.get("subcategories", [])]
        majors[m["major_id"]] = subs
    return Registry(majors=majors, blocked=list(data.get("blocked") or []),
                    alias_candidates=list(data.get("alias_candidates") or []),
                    candidate_words=list(data.get("candidate_words") or []),
                    unclassified=list(data.get("unclassified") or []),
                    source=data.get("generated_from", ""))


def load_registry(path: str = REGISTRY_PATH, *, auto_build: bool = True) -> Registry:
    """加载注册表；不存在时按需生成（不写文件，返回内存结构）。"""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return _from_dict(json.load(f))
    if auto_build:
        return _from_dict(build_registry())
    raise FileNotFoundError(path)


@dataclass
class Resolution:
    subcategory_id: str | None
    major_id: str | None
    status: str                 # CONFIRMED / ALIAS / PROPOSED / UNCLASSIFIED / BLOCKED
    method: str = ""            # EXACT / ALIAS / SUBSTRING / NONE
    ambiguous: list = field(default_factory=list)


def resolve_category(text: str, reg: Registry, *, allow_substring: bool = True) -> Resolution:
    """把品类文本解析为标准小类。

    优先级：显式可信类目映射（精确） → 经确认别名 → 子串提议。
    空串/单字不参与匹配（P01）。无法确定 → UNCLASSIFIED。
    """
    t = (text or "").strip()
    if not t:
        return Resolution(None, None, STATUS_UNCLASSIFIED, "NONE")
    if t in reg.blocked:
        return Resolution(None, None, STATUS_BLOCKED, "EXACT")
    # 1) 精确命中小类 / 大类
    s = reg.subcategory(t)
    if s:
        return Resolution(s.subcategory_id, s.major_id, STATUS_CONFIRMED, "EXACT")
    if t in reg.majors:
        return Resolution(None, t, STATUS_PROPOSED, "MAJOR_ONLY")
    # 2) 经确认别名（目前仅注册表内 aliases，PENDING 不算）
    for mids, subs in reg.majors.items():
        for sc in subs:
            for a in sc.aliases:
                if a == t:
                    return Resolution(sc.subcategory_id, sc.major_id, STATUS_ALIAS, "ALIAS")
    # 3) 子串提议：要求被匹配词 >= 2 字，且命中唯一（多命中则标 ambiguous）
    if allow_substring and len(t) >= 2:
        hits = []
        for mids, subs in reg.majors.items():
            for sc in subs:
                for kw in [sc.subcategory_id] + list(sc.aliases):
                    if len(kw) >= 2 and kw in t:
                        hits.append(sc)
                        break
        uniq = {h.subcategory_id: h for h in hits}
        if len(uniq) == 1:
            h = next(iter(uniq.values()))
            return Resolution(h.subcategory_id, h.major_id, STATUS_PROPOSED, "SUBSTRING")
        if len(uniq) > 1:
            return Resolution(None, None, STATUS_UNCLASSIFIED, "AMBIGUOUS",
                              ambiguous=sorted(uniq.keys()))
    return Resolution(None, None, STATUS_UNCLASSIFIED, "NONE")


def registry_hash(path: str = REGISTRY_PATH) -> str:
    import hashlib
    data = build_registry()
    blob = json.dumps(data, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
