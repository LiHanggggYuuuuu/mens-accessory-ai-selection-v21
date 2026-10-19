# -*- coding: utf-8 -*-
"""类型化数值/金额/比例解析（PRD FR-03 §7.3）。

修复 P08：原 `to_float` 把 `1.2万` 读成 1、`1,299元` 读成 1.0、
通用数值函数把 `45%` 读成 45。本模块按**字段语义**解析，保留原文与单位，
失败不抛异常（字段级错误 + 原文留存），不参与评分。

金额使用 Decimal，禁用二进制浮点累加（PRD §7.1）。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

# ---- 解析结果状态 ----
EXACT = "EXACT"
LOWER_BOUND = "LOWER_BOUND"
UPPER_BOUND = "UPPER_BOUND"
RANGE = "RANGE"
MISSING = "MISSING"
INVALID = "INVALID"
NEEDS_VERIFICATION = "NEEDS_VERIFICATION"

CNY = "CNY"
USD = "USD"
UNKNOWN_CURRENCY = None

CST = timezone(timedelta(hours=8))  # Asia/Shanghai（展示用）

_FULLWIDTH = str.maketrans("０１２３４５６７８９．％～，＋－", "0123456789.%～,+-")
# 常见万/千/百/十 与 k/K/w 单位
_MULTIPLIERS = [
    ("亿", Decimal(10) ** 8),
    ("万", Decimal(10) ** 4),
    ("w", Decimal(10) ** 4),
    ("W", Decimal(10) ** 4),
    ("千", Decimal(10) ** 3),
    ("k", Decimal(10) ** 3),
    ("K", Decimal(10) ** 3),
    ("百", Decimal(10) ** 2),
    ("十", Decimal(10)),
]
_NULL_TOKENS = {"", "-", "--", "null", "none", "n/a", "na", "无", "未知"}
_NONFINITE_TOKENS = {"nan", "inf", "infinity", "-inf", "+inf", "-infinity"}
_DASHES = "-\u2010\u2011\u2012\u2013\u2014\u2015~～至到"  # 连字符/波浪线/至


@dataclass
class Parsed:
    """统一解析结果。status=MISSING/INVALID 时 value 为 None 且保留 raw。"""
    status: str
    value: Decimal | None = None
    low: Decimal | None = None
    high: Decimal | None = None
    unit: str = ""
    currency: str | None = None
    raw: str = ""
    reason: str = ""
    notes: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in (EXACT, LOWER_BOUND, UPPER_BOUND, RANGE)

    def as_float(self) -> float | None:
        """保守代表值：EXACT→value；LOWER_BOUND→low；区间→low（保守）。"""
        if self.status == EXACT:
            return float(self.value) if self.value is not None else None
        if self.status in (LOWER_BOUND, RANGE):
            return float(self.low) if self.low is not None else None
        if self.status == UPPER_BOUND:
            return float(self.high) if self.high is not None else None
        return None

    def as_int(self) -> int | None:
        f = self.as_float()
        return None if f is None else int(f)


def _to_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "BOOL:" + str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return "NONFINITE:" + repr(value)
        # 避免 1299.0 → "1299.0" 精度噪声：用 repr 保精度
        return repr(value)
    return str(value).strip()


def _is_bad_scalar(text: str) -> str:
    """返回非空字符串表示非法（NaN/Inf/布尔/空串）。"""
    if text.startswith("BOOL:"):
        return "BOOLEAN_VALUE"
    if text.startswith("NONFINITE:"):
        return "NON_FINITE"
    low = text.strip().lower()
    if low in _NONFINITE_TOKENS:
        return "NON_FINITE"
    if low in _NULL_TOKENS:
        return "EMPTY_OR_NULL_TOKEN"
    return ""


def _clean(text: str) -> str:
    return text.translate(_FULLWIDTH).replace(",", "").replace("，", "").replace(" ", "")


def _apply_unit(num: Decimal, tail: str) -> Decimal:
    for token, mult in _MULTIPLIERS:
        if token in tail:
            return num * mult
    return num


def parse_sales(value, *, zero_is_placeholder: bool = False,
                period: str = "UNKNOWN", source: str = "") -> Parsed:
    """销量解析（T04/T05/T06）。

    - `1.2万` → 12000 (EXACT)
    - `已拼10万+件` / `500+` / `10万以上` → LOWER_BOUND，不当精确值
    - `1.2k` → 1200 (EXACT)
    - 源声明销量 0 为占位（zero_is_placeholder=True）→ MISSING + SOURCE_UNSUPPORTED
    - NaN/Infinity/布尔/负销量 → INVALID（负销量拒绝）
    """
    text = _to_text(value)
    bad = _is_bad_scalar(text)
    if bad:
        return Parsed(INVALID if bad != "EMPTY_OR_NULL_TOKEN" else MISSING,
                      raw=text, reason=bad, unit="pcs")
    cleaned = _clean(text)
    # 负数？(允许 - 出现在数字前)
    neg = bool(re.search(r"-\s*\d", cleaned))
    is_lower = ("+" in cleaned) or ("以上" in cleaned) or ("起" in cleaned) or ("多" in cleaned)
    m = re.search(r"\d+(?:\.\d+)?", cleaned)
    if not m:
        return Parsed(MISSING, raw=text, reason="NO_NUMERIC_TOKEN", unit="pcs")
    num = Decimal(m.group())
    num = _apply_unit(num, cleaned[m.end():] or cleaned)
    if neg:
        return Parsed(INVALID, raw=text, reason="NEGATIVE_SALES", unit="pcs")
    if num == 0:
        if zero_is_placeholder:
            return Parsed(MISSING, raw=text, reason="SOURCE_UNSUPPORTED",
                          unit="pcs", notes=["源级占位零"])
        return Parsed(EXACT, value=Decimal(0), low=Decimal(0), high=Decimal(0),
                      unit="pcs", raw=text, notes=[f"来源确认真实零 period={period}"])
    if is_lower:
        return Parsed(LOWER_BOUND, low=num, high=None, unit="pcs", raw=text,
                      notes=[f"下界，非精确值 period={period}"] + ([f"source={source}"] if source else []))
    return Parsed(EXACT, value=num, low=num, high=num, unit="pcs", raw=text,
                  notes=[f"period={period}"])


_CURRENCY_TOKENS = [
    ("CNY", "\uffe5"), ("CNY", "￥"), ("CNY", "¥"), ("CNY", "元"), ("CNY", "RMB"),
    ("CNY", "人民币"), ("CNY", "cny"),
    ("USD", "$"), ("USD", "USD"), ("USD", "usd"), ("USD", "美元"), ("USD", "美金"),
]


def _detect_currency(text: str) -> str | None:
    for cur, token in _CURRENCY_TOKENS:
        if token in text:
            return cur
    return None


def parse_money(value, *, default_currency: str | None = UNKNOWN_CURRENCY) -> Parsed:
    """金额解析（T04）。

    - `1,299元` → 1299.00 CNY (EXACT)
    - `39.9–59.9` → RANGE 39.90–59.90（不取第一个数假装成交价）
    - 负金额拒绝；币种不明时为 None（不得默认转换，PRD §7.1）
    """
    text = _to_text(value)
    bad = _is_bad_scalar(text)
    if bad:
        return Parsed(INVALID if bad != "EMPTY_OR_NULL_TOKEN" else MISSING,
                      raw=text, reason=bad, unit="money")
    currency = _detect_currency(text) or default_currency
    cleaned = _clean(text)
    # 负号只有当其前面不是数字/小数点时才算符号（否则 "39.9-59.9" 的连字符会被当成负号）
    nums = re.findall(r"(?<![\d.])-?\d+(?:\.\d+)?", cleaned)
    if not nums:
        return Parsed(MISSING, raw=text, reason="NO_NUMERIC_TOKEN", unit="money",
                      currency=currency)
    vals = []
    for n in nums:
        try:
            vals.append(Decimal(n))
        except InvalidOperation:
            return Parsed(INVALID, raw=text, reason="DECIMAL_PARSE_FAIL", unit="money")
    if any(v < 0 for v in vals):
        return Parsed(INVALID, raw=text, reason="NEGATIVE_MONEY", unit="money",
                      currency=currency)
    # 区间判定：存在连接符且有 >=2 个数
    has_range = bool(re.search(r"\d\s*[" + re.escape(_DASHES) + r"]\s*\d", cleaned)) and len(vals) >= 2
    # 多规格逗号列表（如 "39,49,59"）在 _clean 里逗号已被去除 → 会变成一个大数，
    # 这是刻意的：多价格列表应由导入层提供 min/max，而非猜测。
    if has_range:
        low, high = min(vals[0], vals[1]), max(vals[0], vals[1])
        return Parsed(RANGE, low=low, high=high, unit="money", currency=currency,
                      raw=text, notes=["区间，非实际成交价"])
    v = vals[0]
    return Parsed(EXACT, value=v, low=v, high=v, unit="money", currency=currency, raw=text)


def parse_ratio(value, *, declared_unit: str | None = None) -> Parsed:
    """比例解析（T04/T05）。

    - `45%` → 0.45（自动识别百分号）
    - `0.92` 已声明 0–1 比例字段 → 0.92
    - `92` 未声明单位 → NEEDS_VERIFICATION（不得自行猜成 92%）
    - `92` 且 declared_unit='percent' → 0.92
    """
    text = _to_text(value)
    bad = _is_bad_scalar(text)
    if bad:
        return Parsed(INVALID if bad != "EMPTY_OR_NULL_TOKEN" else MISSING,
                      raw=text, reason=bad, unit="ratio")
    cleaned = _clean(text)
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not m:
        return Parsed(MISSING, raw=text, reason="NO_NUMERIC_TOKEN", unit="ratio")
    num = Decimal(m.group())
    if num < 0:
        return Parsed(INVALID, raw=text, reason="NEGATIVE_RATIO", unit="ratio")
    if "%" in cleaned:
        val = num / Decimal(100)
        return Parsed(EXACT, value=val, low=val, high=val, unit="ratio", raw=text,
                      notes=["百分号识别"])
    if num <= 1:
        return Parsed(EXACT, value=num, low=num, high=num, unit="ratio", raw=text,
                      notes=["0-1 比例"])
    if declared_unit == "percent":
        val = num / Decimal(100)
        return Parsed(EXACT, value=val, low=val, high=val, unit="ratio", raw=text,
                      notes=["按声明单位 percent 归一"])
    # 92 之类未声明单位 → 待核验，不猜
    return Parsed(NEEDS_VERIFICATION, raw=text, unit="ratio",
                  reason="AMBIGUOUS_UNIT_RATIO")


def to_decimal(value) -> Decimal | None:
    """宽松 Decimal 转换（内部用，失败返回 None）。"""
    p = parse_money(value)
    return p.value if p.status == EXACT else None


# ---------- 时间 ----------

def now_iso() -> str:
    """带时区的 ISO 8601（本机时区）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def to_iso8601(value, *, assume_tz=CST) -> str | None:
    """把常见时间文本/时间戳规范为带时区的 ISO 8601。失败返回 None。

    支持：ISO 字符串、"YYYY-MM-DD HH:MM:SS"、unix 秒/毫秒。
    注意 captured_at / published_at / metric_window 是不同字段（PRD §7.1），
    本函数只做规范化，不做语义解释。
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e11:      # 毫秒
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    # 纯数字串
    if re.fullmatch(r"\d{10,13}", text):
        return to_iso8601(int(text))
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            dt = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=assume_tz)
        return dt.isoformat(timespec="seconds")
    # 带尾随 Z
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone().isoformat(timespec="seconds")
    except ValueError:
        return None
