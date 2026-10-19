# -*- coding: utf-8 -*-
"""标准错误语义与重试策略（PRD FR-01 §5.3）。

设计要点：
- 结果码是**来源级**语义，不把 AUTH_REQUIRED / BUDGET_EXHAUSTED 算作成功。
- 默认瞬时错误最多重试 2 次，退避 2/4 秒并可抖动；所有重试计入请求预算。
- 来源官方限速更严格时应采用更严格值（allow_override）。
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

# 结果码（PRD §5.3）
OK = "OK"
EMPTY = "EMPTY"
AUTH_REQUIRED = "AUTH_REQUIRED"
ACCESS_BLOCKED = "ACCESS_BLOCKED"
RATE_LIMITED = "RATE_LIMITED"
NETWORK_ERROR = "NETWORK_ERROR"
INVALID_RESPONSE = "INVALID_RESPONSE"
UNSUPPORTED = "UNSUPPORTED"
BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
TIME_EXHAUSTED = "TIME_EXHAUSTED"
SKIPPED = "SKIPPED"

# 视为“正常完成搜索”的结果码（用于有效搜索覆盖率分母，PRD §4）
SUCCESS_CODES = {OK, EMPTY}
# 终态码（任务不再重试）
TERMINAL_CODES = {OK, EMPTY, AUTH_REQUIRED, ACCESS_BLOCKED, UNSUPPORTED,
                  BUDGET_EXHAUSTED, TIME_EXHAUSTED, SKIPPED}
# 熔断该来源的码：不得重复重试，也不得换未经授权入口
CIRCUIT_CODES = {AUTH_REQUIRED, ACCESS_BLOCKED}
# 可有限重试的瞬时码
RETRYABLE_CODES = {NETWORK_ERROR, RATE_LIMITED, INVALID_RESPONSE}

DEFAULT_MAX_RETRIES = 2          # 瞬时错误最多重试 2 次
DEFAULT_BACKOFF_SECONDS = (2, 4)  # 退避序列


def classify_http_status(status: int) -> str:
    """HTTP 状态码 → 标准结果码。401/403/429/5xx 语义分离（T19）。"""
    if status in (401,):
        return AUTH_REQUIRED
    if status in (403,):
        return ACCESS_BLOCKED
    if status == 429:
        return RATE_LIMITED
    if status == 404:
        return EMPTY          # 明确不存在；由调用方结合页面类型决定是否 INVALID
    if 400 <= status < 500:
        return INVALID_RESPONSE
    if status >= 500:
        return NETWORK_ERROR
    return OK


def retry_delay(attempt: int, backoff=(2, 4), jitter: float = 0.0,
                retry_after: float | None = None) -> float:
    """第 attempt 次（1-based）失败后的退避秒数。

    - retry_after 为 429 的 Retry-After，优先尊重。
    - jitter 为比例抖动（0.1 表示 ±10%）。
    """
    if retry_after is not None and retry_after >= 0:
        return float(retry_after)
    idx = min(max(attempt - 1, 0), len(backoff) - 1)
    base = float(backoff[idx])
    if jitter:
        base *= 1.0 + random.uniform(-jitter, jitter)
    return round(base, 3)


@dataclass
class SourceResult:
    """来源调用的标准返回信封。"""
    code: str
    items: list = field(default_factory=list)
    message: str = ""
    http_status: int | None = None
    retry_after: float | None = None
    raw_ref: str = ""
    attempts: int = 1
    degraded: list = field(default_factory=list)  # 能力缺口披露

    @property
    def is_ok(self) -> bool:
        return self.code == OK

    @property
    def counts_as_success(self) -> bool:
        return self.code in SUCCESS_CODES

    @property
    def terminal(self) -> bool:
        return self.code in TERMINAL_CODES

    @property
    def circuit_break(self) -> bool:
        return self.code in CIRCUIT_CODES

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE_CODES
