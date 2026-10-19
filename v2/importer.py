# -*- coding: utf-8 -*-
"""授权文件导入（FR-01 §5.1；T09）。

- JSON / CSV 映射、校验、批次绑定；记录来源及数据时点。
- 部分坏行不得导致整批静默忽略：合法行导入，坏行**含行号**进入 quarantine。
- 商品身份不可解析或结构无效的行进入 quarantine（PRD §7.3）。
"""
from __future__ import annotations

import csv
import io
import json
import os
from dataclasses import dataclass, field

from . import identity
from .categories import Registry, STATUS_UNCLASSIFIED, resolve_category
from .normalize import now_iso, parse_money, parse_sales

# 列名别名映射
COLUMN_ALIASES = {
    "title": ["title", "product_name", "name", "商品名", "商品名称", "标题", "宝贝名称"],
    "url": ["url", "product_url", "link", "链接", "商品链接", "详情链接"],
    "platform": ["platform", "平台", "来源平台", "站点"],
    "platform_product_id": ["platform_product_id", "product_id", "item_id", "goods_id",
                            "商品id", "商品ID", "宝贝id", "itemid", "num_iid", "offer_id"],
    "price": ["price", "价格", "售价", "到手价", "价格区间"],
    "sales": ["sales", "sales_volume", "销量", "月销", "已售", "销售量"],
    "image_url": ["image_url", "image", "img", "图片", "主图", "图片链接"],
    "category": ["category", "品类", "类目", "分类", "小类"],
    "source_id": ["source_id", "来源", "数据来源"],
    "observed_at": ["observed_at", "captured_at", "采集时间", "抓取时间", "数据时点",
                    "观测时间", "数据时间", "observed"],
    "shop_name": ["shop_name", "店铺", "店铺名", "商家"],
}

REASON_MISSING_IDENTITY = "MISSING_IDENTITY"
REASON_MISSING_TITLE = "MISSING_TITLE"
REASON_BAD_PRICE = "INVALID_PRICE"
REASON_BAD_SALES = "INVALID_SALES"
REASON_BAD_ROW = "MALFORMED_ROW"


@dataclass
class ImportResult:
    source_id: str
    batch_id: str
    total_rows: int = 0
    observations: list = field(default_factory=list)
    quarantine: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    data_timepoints: list = field(default_factory=list)
    # 缺观测时点的行数：这些记录不能算「新鲜」，也不阻止导入（AC23）
    missing_observed_at: int = 0

    @property
    def imported(self) -> int:
        return len(self.observations)

    @property
    def quarantined(self) -> int:
        return len(self.quarantine)

    def to_dict(self) -> dict:
        return {
            "source_id": self.source_id, "batch_id": self.batch_id,
            "total_rows": self.total_rows, "imported": self.imported,
            "quarantined": self.quarantined,
            "quarantine": self.quarantine, "errors": self.errors,
            "data_timepoints": self.data_timepoints,
            "missing_observed_at": self.missing_observed_at,
            "note": ("部分成功：合法行已导入，坏行在 quarantine 中逐行说明；"
                     "缺观测时点的记录 observed_at=null，不计为新鲜观测"),
        }


def _lookup(row: dict, field_name: str):
    """按别名从行中取字段（大小写与空白容忍）。"""
    norm = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
    for alias in COLUMN_ALIASES.get(field_name, []):
        v = norm.get(alias.lower())
        if v not in (None, ""):
            return v
    return None


def _rows_from_json(text: str) -> list:
    """返回 [(line_no, row_dict_or_None, error)]。"""
    # 先尝试整份解析（数组/对象包装）
    try:
        payload = json.loads(text)
        if isinstance(payload, dict):
            for key in ("data", "items", "products", "records", "results"):
                if isinstance(payload.get(key), list):
                    payload = payload[key]
                    break
            else:
                payload = [payload]
        if not isinstance(payload, list):
            return [(1, None, "JSON 顶层不是数组/对象")]
        return [(i + 1, r, "" if isinstance(r, dict) else "行不是对象")
                for i, r in enumerate(payload)]
    except json.JSONDecodeError:
        pass
    # 退化为 JSONL（逐行）：坏行定位到具体行号
    out = []
    for i, line in enumerate(text.splitlines(), start=1):
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError as exc:
            out.append((i, None, f"JSON 解析失败: {exc.msg}"))
            continue
        out.append((i, obj, "" if isinstance(obj, dict) else "行不是对象"))
    return out


def _rows_from_csv(text: str) -> list:
    reader = csv.DictReader(io.StringIO(text))
    out = []
    for i, row in enumerate(reader, start=2):  # 行号从 2 起（含表头）
        out.append((i, dict(row), ""))
    return out


def import_file(path: str, *, source_id: str, batch_id: str, reg: Registry,
                default_platform: str | None = None, raw_ref: str = "") -> ImportResult:
    """导入单个 JSON/CSV 文件。"""
    res = ImportResult(source_id=source_id, batch_id=batch_id)
    if not os.path.exists(path):
        res.errors.append(f"文件不存在: {path}")
        return res
    with open(path, "r", encoding="utf-8-sig") as f:
        text = f.read()
    if path.lower().endswith(".csv"):
        rows = _rows_from_csv(text)
    else:
        rows = _rows_from_json(text)
    if not rows:
        res.errors.append("文件为空或无可解析行")
        return res

    for line_no, row, err in rows:
        res.total_rows += 1
        if err:
            res.quarantine.append({"line": line_no, "reason": REASON_BAD_ROW, "detail": err})
            continue
        title = (_lookup(row, "title") or "").strip() if _lookup(row, "title") else ""
        url = _lookup(row, "url")
        pid = _lookup(row, "platform_product_id")
        platform = _lookup(row, "platform") or default_platform
        key, method = identity.product_key(platform, pid, url)
        if key is None:
            res.quarantine.append({"line": line_no, "reason": REASON_MISSING_IDENTITY,
                                   "detail": "无法解析平台商品 ID 或稳定商品 URL"})
            continue
        if not title:
            res.quarantine.append({"line": line_no, "reason": REASON_MISSING_TITLE,
                                   "detail": "缺少标题"})
            continue
        # 数值字段：解析失败仅记录，不使整批失败
        price_raw = _lookup(row, "price")
        sales_raw = _lookup(row, "sales")
        price = parse_money(price_raw) if price_raw is not None else None
        sales = parse_sales(sales_raw, zero_is_placeholder=True) if sales_raw is not None else None
        if price is not None and price.status == "INVALID":
            res.quarantine.append({"line": line_no, "reason": REASON_BAD_PRICE,
                                   "detail": f"价格无法解析: {price_raw!r}"})
            continue
        if sales is not None and sales.status == "INVALID":
            res.quarantine.append({"line": line_no, "reason": REASON_BAD_SALES,
                                   "detail": f"销量无法解析: {sales_raw!r}"})
            continue
        cat_text = _lookup(row, "category") or ""
        resolution = resolve_category(str(cat_text), reg)
        # PRD V2.1 §12 / AC23：文件里的「导入时间」不是「观测时间」。
        # 没有 observed_at 就留 None（后续按 STALE/未知处理），另记 imported_at，
        # 绝不用「现在」冒充新鲜观测。
        obs_at = _lookup(row, "observed_at")
        observed = str(obs_at) if obs_at else None
        imported_at = now_iso()
        img = _lookup(row, "image_url")
        images = []
        if img:
            images = [u.strip() for u in str(img).split(",") if u.strip()]
        obs = identity.Observation(
            source_id=source_id,
            platform=identity.normalize_platform(platform),
            platform_product_id=str(pid) if pid else None,
            product_url=str(url) if url else None,
            title=title,
            price_raw=str(price_raw) if price_raw is not None else "",
            sales_raw=str(sales_raw) if sales_raw is not None else "",
            image_urls=images,
            primary_subcategory_id=resolution.subcategory_id,
            classification_status=(STATUS_UNCLASSIFIED if resolution.subcategory_id is None
                                   else resolution.status),
            observed_at=observed,
            batch_id=batch_id,
            raw_ref=raw_ref,
            extras={"identity_method": method,
                    "imported_at": imported_at,
                    "observed_at_missing": not observed,
                    "shop_name": str(_lookup(row, "shop_name") or ""),
                    "price_parsed": price.to_dict() if hasattr(price, "to_dict") else None,
                    "sales_parsed_status": sales.status if sales else None},
        )
        # Parsed 无 to_dict，补最小化表示
        obs.extras["price_parsed"] = ({"status": price.status, "low": str(price.low) if price.low is not None else None,
                                       "high": str(price.high) if price.high is not None else None,
                                       "currency": price.currency} if price else None)
        res.observations.append(obs)
        if not observed:
            res.missing_observed_at += 1
        if observed:
            res.data_timepoints.append(observed)
    return res
