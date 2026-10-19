# -*- coding: utf-8 -*-
"""商品身份、URL 规范化、去重与新颖性（PRD FR-03 §7.1/§7.4）。

修复 P10：原系统部分记录以**商品名称**关联商品/视觉/链接，
导致同名不同商品互相覆盖、同款多标题重复计数。

V2 规则：
- 身份优先 `platform + platform_product_id`；无 ID 时用规范 URL 的稳定哈希；
  两者都没有 → 未解析线索（**不用标题哈希冒充已确认商品**）。
- 同平台同 ID 来自多个服务商 = 同一商品，多条观察，覆盖数不重复增加。
- 同标题不同平台/不同 ID = 不同商品，不互相覆盖。
- 每件商品只为一个**主小类**贡献深度（T17）。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# 已知跟踪参数（前缀匹配）
TRACKING_PREFIXES = ("utm_", "spm", "scm", "share_", "tt_", "wx_", "h5_", "ss_")
# 已知跟踪参数（精确匹配）
TRACKING_EXACT = {
    "from", "fromid", "fromsource", "ref", "referer", "referrer", "source", "channel",
    "scene", "biz", "traceid", "trace_id", "t", "tk", "ts", "timestamp", "_u", "_t",
    "campaign_id", "clickid", "gclid", "fbclid", "yclid", "msclkid", "nl_fp", "cmpid",
    "shareid", "xcxid", "ptp", "idfa", "spider_token", "log_id", "userid", "user_id",
    "ali_trackid", "union_lens", "abbucket", "smtid", "tstart", "tend",
}
# 保留为身份意义的参数（杜绝误删）
IDENTITY_EXACT = {
    "id", "item_id", "itemid", "sku_id", "skuid", "goods_id", "goodsid",
    "offer_id", "offerid", "num_iid", "numiid", "product_id", "productid",
    "itemids", "ware_id", "wareid", "pid", "nid", "tid", "oid", "aid", "cid",
}
_IDENTITY_RE = re.compile(r"(^|_)(id|ids|sku|skus|sn|nid|iid|itemno)$", re.IGNORECASE)

PLATFORM_TAOBAO = "taobao"
PLATFORM_JD = "jd"
PLATFORM_PDD = "pdd"
PLATFORM_1688 = "1688"
PLATFORM_YIWUGO = "yiwugo"
PLATFORM_DOUYIN = "douyin"
PLATFORM_UNKNOWN = "unknown"

_PLATFORM_ALIASES = {
    "淘宝": PLATFORM_TAOBAO, "天猫": PLATFORM_TAOBAO, "taobao": PLATFORM_TAOBAO,
    "tmall": PLATFORM_TAOBAO, "alibaba": PLATFORM_TAOBAO,
    "京东": PLATFORM_JD, "jd": PLATFORM_JD, "jingdong": PLATFORM_JD,
    "拼多多": PLATFORM_PDD, "pdd": PLATFORM_PDD, "多多": PLATFORM_PDD,
    "1688": PLATFORM_1688, "alibaba1688": PLATFORM_1688, "阿里巴巴": PLATFORM_1688,
    "义乌购": PLATFORM_YIWUGO, "yiwugo": PLATFORM_YIWUGO,
    "抖音": PLATFORM_DOUYIN, "douyin": PLATFORM_DOUYIN, "抖音小店": PLATFORM_DOUYIN,
}

IDENTITY_PLATFORM_ID = "PLATFORM_ID"
IDENTITY_CANONICAL_URL = "CANONICAL_URL"
IDENTITY_UNRESOLVED = "UNRESOLVED"


def normalize_platform(raw: str | None) -> str:
    """平台名归一（中文/别名 → 规范 id）。未知返回 unknown（不臆测）。"""
    if not raw:
        return PLATFORM_UNKNOWN
    key = str(raw).strip().lower()
    return _PLATFORM_ALIASES.get(key) or _PLATFORM_ALIASES.get(str(raw).strip()) or PLATFORM_UNKNOWN


def _is_tracking(name: str) -> bool:
    low = name.lower()
    if low in IDENTITY_EXACT:
        return False
    if _IDENTITY_RE.search(low):
        return False
    if low in TRACKING_EXACT:
        return True
    return any(low.startswith(p) for p in TRACKING_PREFIXES)


def canonical_url(url: str) -> str | None:
    """规范 URL：小写 scheme/host、去 fragment、去已知跟踪参数、参数排序。

    保留商品/SKU 身份参数；不做任何猜测性改写。非法 URL 返回 None。
    """
    if not url or not isinstance(url, str):
        return None
    url = url.strip()
    if not re.match(r"^https?://", url, re.IGNORECASE):
        return None
    parts = urlsplit(url)
    if not parts.netloc:
        return None
    host = parts.hostname or ""
    netloc = host.lower()
    if parts.port and parts.port not in (80, 443):
        netloc = f"{netloc}:{parts.port}"
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not _is_tracking(k)]
    kept.sort()
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), netloc, path, urlencode(kept), ""))


def stable_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:16]


def product_key(platform: str | None, platform_product_id: str | None = None,
                url: str | None = None) -> tuple[str | None, str]:
    """返回 (product_key, identity_method)。

    - 有平台 + 商品 ID → `platform:id`
    - 有平台 + 可规范 URL → `platform:url:<hash>`
    - 否则 → (None, UNRESOLVED)
    """
    plat = normalize_platform(platform)
    pid = str(platform_product_id).strip() if platform_product_id not in (None, "") else ""
    if pid:
        return f"{plat}:{pid}", IDENTITY_PLATFORM_ID
    canon = canonical_url(url) if url else None
    if canon:
        return f"{plat}:url:{stable_hash(canon)}", IDENTITY_CANONICAL_URL
    return None, IDENTITY_UNRESOLVED


def normalize_title(title: str | None) -> str:
    """标题归一（用于同款分组提议，不作为商品身份）。"""
    if not title:
        return ""
    t = re.sub(r"[\s\u3000]+", "", str(title))
    t = re.sub(r"[\[\]【】()（）{}<>《》\"'!！,，.。:：;；|/\\~～\-—_+*&^%$#@=]", "", t)
    return t.lower()


def propose_style_group(title: str | None, image_url: str | None = None) -> str | None:
    """启发式同款分组提议（PRD §7.4：相似图/标题可提议 style_group_id）。

    第一阶段允许启发式，不新建图像向量服务；证据不足时不删除候选。
    """
    if image_url:
        return "sg:img:" + stable_hash(canonical_url(image_url) or image_url)
    nt = normalize_title(title)
    if len(nt) < 4:
        return None
    return "sg:ttl:" + stable_hash(nt)


# ---------- 款式簇与去重（PRD V2.1 §6.3 / AC04 / AC05） ----------

DEDUP_UNIQUE = "UNIQUE"
DEDUP_CLUSTER_MERGED = "CLUSTER_MERGED"
DEDUP_SUSPECTED = "SUSPECTED_DUPLICATE"
DEDUP_UNRESOLVED = "UNRESOLVED"

# 颜色/尺码是同一款式的变体，不构成新款式（AC04：3 个颜色不能凑 3 款）
_COLOR_RE = re.compile(
    r"(玫瑰金|古银|做旧银|枪黑|彩金|钛钢|钛合金|"
    r"黑|白|银|金|蓝|红|绿|紫|粉|棕|咖啡|灰|橙|黄)\s*色?")
_SIZE_RE = re.compile(r"\d+(\.\d+)?\s*(mm|cm|号|码|寸|inch|in)\b", re.I)


def style_cluster_key(title: str | None, image_url: str | None = None) -> str | None:
    """款式簇键：同一设计的不同颜色/尺码/链接应落进同一簇。

    优先用「去掉颜色/尺码后的归一标题」；标题过短时退回图片哈希。
    标题文本完全相同 ≠ 商品身份相同（身份仍由 product_key 决定），
    这里只服务于**计数去重**，不替代身份。
    """
    nt = normalize_title(title)
    nt = _SIZE_RE.sub("", nt)
    nt = _COLOR_RE.sub("", nt)
    nt = re.sub(r"[\s\-_]+", "", nt)
    if len(nt) >= 4:
        return "sg:ttl:" + stable_hash(nt)
    if image_url:
        return "sg:img:" + stable_hash(canonical_url(image_url) or image_url)
    return None


def dedupe_clusters(records: list) -> dict:
    """按款式簇聚合计数，返回 {cluster_id: [product_key...]} 与代表款。

    未解析（cluster 为 None）的记录按 product_key 各自独立，不合并。
    """
    clusters: dict = {}
    for r in records:
        cid = r.get("style_cluster_id") or ("pk:" + str(r.get("product_key")))
        clusters.setdefault(cid, []).append(r.get("product_key"))
    return clusters


@dataclass
class Observation:
    """商品观察（可多源、多时间共存）。"""
    source_id: str
    platform: str = PLATFORM_UNKNOWN
    platform_product_id: str | None = None
    product_url: str | None = None
    title: str = ""
    price_raw: str = ""
    sales_raw: str = ""
    image_urls: list = field(default_factory=list)
    primary_subcategory_id: str | None = None
    secondary_subcategory_ids: list = field(default_factory=list)
    classification_status: str = "UNCLASSIFIED"
    observed_at: str = ""
    batch_id: str = ""
    raw_ref: str = ""
    extras: dict = field(default_factory=dict)

    def key(self) -> tuple[str | None, str]:
        return product_key(self.platform, self.platform_product_id, self.product_url)


@dataclass
class ProductGroup:
    """同一商品的聚合（多条观察）。"""
    product_key: str
    identity_method: str
    platform: str
    platform_product_id: str | None = None
    canonical_url: str | None = None
    title: str = ""
    observations: list = field(default_factory=list)
    primary_subcategory_id: str | None = None
    secondary_subcategory_ids: list = field(default_factory=list)
    classification_status: str = "UNCLASSIFIED"
    style_group_id: str | None = None

    @property
    def source_count(self) -> int:
        return len({o.source_id for o in self.observations})


@dataclass
class DedupResult:
    groups: list = field(default_factory=list)          # ProductGroup 列表
    unresolved: list = field(default_factory=list)       # 未解析线索（无 ID/URL）
    duplicate_observations: int = 0


def dedupe(observations: list) -> DedupResult:
    """按 product_key 聚合；未解析线索单列。

    T02：同商品不同来源重复 10 次 → 唯一候选 1 件，保留全部来源观察。
    T03：同标题不同平台/ID → 分别保存。
    """
    by_key: dict = {}
    unresolved = []
    dup = 0
    for obs in observations:
        key, method = obs.key()
        if key is None:
            unresolved.append(obs)
            continue
        g = by_key.get(key)
        if g is None:
            canon = canonical_url(obs.product_url) if obs.product_url else None
            g = ProductGroup(
                product_key=key, identity_method=method, platform=obs.platform,
                platform_product_id=obs.platform_product_id, canonical_url=canon,
                title=obs.title or "",
                primary_subcategory_id=obs.primary_subcategory_id,
                secondary_subcategory_ids=list(obs.secondary_subcategory_ids or []),
                classification_status=obs.classification_status,
                style_group_id=propose_style_group(obs.title,
                                                   (obs.image_urls or [None])[0]),
            )
            by_key[key] = g
        else:
            dup += 1
            # 补全主小类/标题（首见优先，但不覆盖已确认分类）
            if not g.primary_subcategory_id and obs.primary_subcategory_id:
                g.primary_subcategory_id = obs.primary_subcategory_id
            if not g.title and obs.title:
                g.title = obs.title
        g.observations.append(obs)
    return DedupResult(groups=list(by_key.values()), unresolved=unresolved,
                       duplicate_observations=dup)
