# -*- coding: utf-8 -*-
"""核心记录 schema 与证据模型（PRD FR-03 §7.1）。

实体：Batch / SearchTask / ProductIdentity / ProductObservation / Evidence /
SupplierOffer / Assessment。本模块提供构造器与校验（不依赖第三方 jsonschema），
供 store / reports / scoring 复用。

Evidence.kind 严格区分：
  API_OBSERVED   接口/页面真实观测
  USER_PROVIDED  用户提供（含导入文件）
  AI_ASSESSED    AI 判断（视觉模型、情感判断）
  DERIVED        根据其他证据推导
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import SCHEMA_VERSION
from .normalize import now_iso

API_OBSERVED = "API_OBSERVED"
USER_PROVIDED = "USER_PROVIDED"
AI_ASSESSED = "AI_ASSESSED"
DERIVED = "DERIVED"
EVIDENCE_KINDS = (API_OBSERVED, USER_PROVIDED, AI_ASSESSED, DERIVED)

# 批次状态机（FR-07 §11.1）
BATCH_PLANNED = "PLANNED"
BATCH_COLLECTING = "COLLECTING"
BATCH_ENRICHING = "ENRICHING"
BATCH_ANALYZING = "ANALYZING"
BATCH_COMPLETED = "COMPLETED"
BATCH_PARTIAL = "PARTIAL"
BATCH_FAILED = "FAILED"
BATCH_PAUSED = "PAUSED"
BATCH_STAGES = (BATCH_PLANNED, BATCH_COLLECTING, BATCH_ENRICHING, BATCH_ANALYZING,
                BATCH_COMPLETED, BATCH_PARTIAL, BATCH_FAILED, BATCH_PAUSED)

# 任务状态（FR-07 §11.1）
TASK_PENDING = "PENDING"
TASK_RUNNING = "RUNNING"
TASK_SUCCEEDED = "SUCCEEDED"
TASK_EMPTY = "EMPTY"
TASK_BLOCKED = "BLOCKED"
TASK_FAILED = "FAILED"
TASK_SKIPPED = "SKIPPED"
TASK_STATES = (TASK_PENDING, TASK_RUNNING, TASK_SUCCEEDED, TASK_EMPTY,
               TASK_BLOCKED, TASK_FAILED, TASK_SKIPPED)
TASK_TERMINAL = (TASK_SUCCEEDED, TASK_EMPTY, TASK_BLOCKED, TASK_FAILED, TASK_SKIPPED)

# 决策（与人工审核 status 分离，FR-05 §9.3）
DECISION_STRONG_BUY = "STRONG_BUY"
DECISION_BUY = "BUY"
DECISION_VERIFY = "VERIFY"
DECISION_PASS = "PASS"
DECISIONS = (DECISION_STRONG_BUY, DECISION_BUY, DECISION_VERIFY, DECISION_PASS)

# 分类状态
CLASS_CONFIRMED = "CONFIRMED"
CLASS_ALIAS = "ALIAS"
CLASS_PROPOSED = "PROPOSED"
CLASS_UNCLASSIFIED = "UNCLASSIFIED"

_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def valid_batch_id(batch_id: str) -> bool:
    """批次 ID 仅字母数字下划线连字符（防路径穿越）。"""
    return bool(batch_id) and bool(_BATCH_ID_RE.match(batch_id))


def batch_record(batch_id: str, *, config_hash: str, category_pool_hash: str,
                 scopes: dict | None = None) -> dict:
    if not valid_batch_id(batch_id):
        raise ValueError(f"非法 batch_id: {batch_id!r}（仅允许字母/数字/_/-）")
    return {
        "batch_id": batch_id,
        "schema_version": SCHEMA_VERSION,
        "config_hash": config_hash,
        "category_pool_hash": category_pool_hash,
        "created_at": now_iso(),
        "status": BATCH_PLANNED,
        "scopes": scopes or {},
    }


def query_dedup_key(source_id: str, platform: str | None, subcategory_id: str, query: str,
                    pagination: str, sort: str = "", filters: str = "",
                    version: str = "plan-v2") -> str:
    """查询去重键（PRD §6.3）：来源|平台约束|标准小类|规范化查询词|排序|页/游标|过滤器|版本。

    注意：该键**只在同一批次内有去重意义**——两个批次搜同一关键词会得到同一去重键，
    这正是 PRD 想要的（用于批内查重/合并），但它**不是**全局唯一主键。
    落库用的主键见 `task_key()`。
    """
    import hashlib
    q = re.sub(r"\s+", "", (query or "").strip().lower())
    raw = "|".join([source_id or "", platform or "", subcategory_id or "", q,
                    sort or "", pagination or "", filters or "", version])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def task_key(batch_id: str, source_id: str, platform: str | None, subcategory_id: str,
             query: str, pagination: str, sort: str = "", filters: str = "",
             version: str = "plan-v2") -> str:
    """任务主键 = 批次前缀 + 批内查询去重键（PRD §6.3 + §12 批次隔离）。

    `v2_search_tasks.task_id` 是 PRIMARY KEY，而批内查询去重键在跨批次会重复
    （同名小类 + 同关键词 + 同页码 → 同键）。若直接用去重键当主键，
    后一批次的 `INSERT OR IGNORE` 会**静默丢弃全部任务**（实测 tasks_added=0），
    造成「计划了但一条也没落库、采集空跑」。故主键必须自带批次前缀，
    去重键保留在 `query_dedup_key()` 里单独表达。
    """
    dk = query_dedup_key(source_id, platform, subcategory_id, query, pagination,
                         sort, filters, version)
    return f"TASK-{batch_id}-{dk}"


def task_record(task_id: str, batch_id: str, source_id: str, subcategory_id: str,
                query: str, pagination: dict, *, platform: str | None = None,
                round_name: str = "BASE", status: str = TASK_PENDING,
                attempts: int = 0) -> dict:
    return {
        "task_id": task_id,
        "batch_id": batch_id,
        "source_id": source_id,
        "platform": platform,
        "subcategory_id": subcategory_id,
        "query": query,
        "pagination": pagination,
        "round": round_name,
        "status": status,
        "attempts": attempts,
        "error_code": "",
        "stop_reason": "",
        "records": 0,
        "new_items": 0,
    }


@dataclass
class Evidence:
    evidence_id: str
    field: str
    value: object
    kind: str
    source_id: str
    captured_at: str
    reference: str = ""
    product_key: str | None = None
    subcategory_id: str | None = None
    confidence: str = ""
    note: str = ""

    def __post_init__(self):
        if self.kind not in EVIDENCE_KINDS:
            raise ValueError(f"非法 evidence kind: {self.kind}")

    def to_dict(self) -> dict:
        return {
            "evidence_id": self.evidence_id, "product_key": self.product_key,
            "subcategory_id": self.subcategory_id, "field": self.field,
            "value": self.value, "kind": self.kind, "source_id": self.source_id,
            "captured_at": self.captured_at, "reference": self.reference,
            "confidence": self.confidence, "note": self.note,
        }


def make_evidence(evidence_id: str, field_name: str, value, kind: str, source_id: str,
                  *, product_key: str | None = None, subcategory_id: str | None = None,
                  captured_at: str | None = None, reference: str = "",
                  confidence: str = "", note: str = "") -> Evidence:
    return Evidence(evidence_id=evidence_id, field=field_name, value=value, kind=kind,
                    source_id=source_id, captured_at=captured_at or now_iso(),
                    product_key=product_key, subcategory_id=subcategory_id,
                    reference=reference, confidence=confidence, note=note)


@dataclass
class DimensionScore:
    """单维评分：score=null 表示未知（不伪装成 0）。"""
    name: str
    score: float | None
    max_score: float
    availability: str = "UNKNOWN"   # AVAILABLE / UNKNOWN / CONFLICTED / STALE
    evidence_ids: list = field(default_factory=list)
    method_version: str = "scorecard-v2"
    note: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "score": self.score, "max_score": self.max_score,
                "availability": self.availability,
                "evidence_ids": list(self.evidence_ids),
                "method_version": self.method_version, "note": self.note,
                "weight": self.max_score}


@dataclass
class Assessment:
    batch_id: str
    product_key: str
    assessment_version: int
    dimensions: list = field(default_factory=list)
    score_lower: float = 0.0
    score_upper: float = 0.0
    evidence_completeness: float = 0.0
    decision: str = DECISION_VERIFY
    decision_reason: str = ""
    preference_delta: float = 0.0
    missing_gates: list = field(default_factory=list)
    legacy_product_id: str | None = None
    created_at: str = ""

    def to_dict(self) -> dict:
        return {
            "batch_id": self.batch_id, "product_key": self.product_key,
            "assessment_version": self.assessment_version,
            "dimensions": [d.to_dict() for d in self.dimensions],
            "score_lower": self.score_lower, "score_upper": self.score_upper,
            "evidence_completeness": self.evidence_completeness,
            "decision": self.decision, "decision_reason": self.decision_reason,
            "preference_delta": self.preference_delta,
            "missing_gates": list(self.missing_gates),
            "legacy_product_id": self.legacy_product_id,
            "created_at": self.created_at or now_iso(),
        }


@dataclass
class SupplierOffer:
    """货源报价。匹配级别决定能否用于商品级利润（FR-04 §8.3）。"""
    offer_key: str
    source_id: str
    product_key: str | None = None
    sku: str = ""
    spec: str = ""
    price_low: str | None = None
    price_high: str | None = None
    currency: str | None = None
    moq: int | None = None
    fees: str = ""
    captured_at: str = ""
    match_level: str = "CATEGORY_REFERENCE"   # EXACT_SKU/VERIFIED_EQUIVALENT/POSSIBLE_MATCH/CATEGORY_REFERENCE
    subcategory_id: str | None = None
    valid_until: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in (
            "offer_key", "source_id", "product_key", "sku", "spec", "price_low",
            "price_high", "currency", "moq", "fees", "captured_at", "match_level",
            "subcategory_id", "valid_until", "note")}


MATCH_EXACT_SKU = "EXACT_SKU"
MATCH_VERIFIED_EQUIVALENT = "VERIFIED_EQUIVALENT"
MATCH_POSSIBLE = "POSSIBLE_MATCH"
MATCH_CATEGORY_REFERENCE = "CATEGORY_REFERENCE"
MATCH_LEVELS_PRODUCT_GRADE = (MATCH_EXACT_SKU, MATCH_VERIFIED_EQUIVALENT)
