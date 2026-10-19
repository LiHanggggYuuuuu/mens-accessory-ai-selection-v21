# -*- coding: utf-8 -*-
"""链接四态与内网访问防护（PRD FR-04 §8.2）。

修复 P09：原实现把「超时/403」一律记失败、把「200 登录页」当作成功。
V2 区分四态：

  VALID            可确认到目标商品（最终 URL/页面身份一致）
  INVALID          明确商品下架/不存在，或非法 URL
  REQUIRES_REVIEW  登录、403、验证码、风控、跳转丢失身份、身份无法确认
  UNREACHABLE      超时、DNS、临时网络错误（可重试）

安全：只访问允许的 HTTP(S) 商品域；拒绝 localhost/私网/元数据地址；
重定向每跳重检；不自动绕过验证码/登录。
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

VALID = "VALID"
INVALID = "INVALID"
REQUIRES_REVIEW = "REQUIRES_REVIEW"
UNREACHABLE = "UNREACHABLE"

# 可进入推荐候选的仅此一态
ADVANCING_STATES = {VALID}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# 已知商品域（作为可选白名单，配置后仅放行这些域及其子域）
ALLOWED_PRODUCT_DOMAINS = (
    "taobao.com", "tmall.com", "1688.com", "jd.com", "yangkeduo.com", "pinduoduo.com",
    "douyin.com", "yiwugo.com", "goofish.com", "alibaba.com", "tb.cn",
)

LOGIN_MARKERS = ("请先登录", "立即登录", "登录", "login", "passport", "signin",
                 "验证码", "captcha", "安全验证", "风险", "滑块", "人机验证",
                 "访问受限", "verify")
# 强登录特征：命中才判「登录/验证页」。只保留**结构级**信号——淘宝风控壳页特有
# （rgv587 注释/TMD 路径/x5secdata 清除脚本）；login/passport/punish 等词会出现在
# 真实商品页的 SDK/JS 配置里（实测 title=商品详情 的正常页含 'punish' 被误判），
# 一律不放进强特征，登录页识别靠 <title> 正则兜底。
STRONG_LOGIN_MARKERS = ("rgv587_flag", "_____tmd_____", "x5secdata")
_TITLE_LOGIN_RE = re.compile(r"登录|login|验证|滑块|punish|安全")
PRODUCT_MARKERS = ("加入购物车", "立即购买", "已售", "库存", "规格", "sku",
                   "商品详情", "产品参数", "item", "offer", "价格")
GONE_MARKERS = ("商品不存在", "宝贝不存在", "已下架", "该商品已删除", "item not found",
                "页面不存在", "商品已失效")

_METADATA_HOSTS = {"metadata.google.internal", "metadata", "instance-data"}


@dataclass
class LinkResult:
    state: str
    status: int | None = None
    final_url: str | None = None
    reason: str = ""
    hops: int = 0
    checks: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """兼容旧接口语义：仅 VALID 视为 ok（供 scorecard 复用）。"""
        return self.state == VALID

    def to_legacy(self, product_name: str = "") -> dict:
        return {"product_name": product_name, "ok": self.ok,
                "status": self.status, "state": self.state,
                "reason": self.reason}


def is_private_ip(ip: str) -> bool:
    """仅对 **IP 字面量** 判私网/保留地址；域名一律 False。

    域名的安全性由 `assert_public_url` 的 DNS 解析段逐 IP 检查（防 rebinding）。
    修复记录：此前对域名抛 ValueError 时返回 True（当不安全），导致
    `assert_public_url` 里「直接 IP」检查把**所有正常域名**全部拒掉，
    真实链接核验完全瘫掉（FULL_20261011 实测踩过）。
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False    # 不是 IP 字面量（是域名），不在此判私网
    return (addr.is_private or addr.is_loopback or addr.is_link_local
            or addr.is_reserved or addr.is_multicast or addr.is_unspecified)


def assert_public_url(url: str, *, allow_domains=None) -> tuple[bool, str]:
    """SSRF 防护：返回 (是否放行, 原因)。T08。"""
    if not url or not isinstance(url, str):
        return False, "无链接"
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https"):
        return False, "非法 URL scheme（仅 http/https）"
    host = (parts.hostname or "").lower()
    if not host:
        return False, "缺少主机名"
    if host in _METADATA_HOSTS or "metadata" in host:
        return False, "元数据地址拒绝"
    # 字面 IP 直接判（域名的等价检查由下方 DNS 解析段覆盖）
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if is_private_ip(host):
            return False, f"内网/保留地址拒绝: {host}"
    # 允许域名白名单（可选）
    if allow_domains:
        if not any(host == d or host.endswith("." + d) for d in allow_domains):
            return False, f"不在允许商品域内: {host}"
    # DNS 解析后每个地址都要是公网
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        return False, f"DNS 解析失败: {exc}"
    for info in infos:
        ip = info[4][0]
        if is_private_ip(ip):
            return False, f"解析到内网地址拒绝: {ip}"
    return True, "OK"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止自动跟随重定向——每跳由调用方重检。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _sniff_state(status: int, body: str, host: str | None = None) -> tuple[str, str]:
    """依据状态码与页面文本判定四态。

    事故 INC-20261018-LINKACTIVITY 修复：淘宝/天猫对**所有**商品页返回同一
    JS 壳页（内嵌缓存商品数据 + 全局样板文案「商品已经下架啦」），静态 HTML
    既证明不了在售、也证明不了下架 → 对这两个域，200/404 一律只作**诊断**，
    判 REQUIRES_REVIEW（待人工/接口核验），绝不产出 VALID/INVALID。
    其他域名维持原规则（host=None 兼容历史调用与测试）。
    """
    low = body[:20000].lower()
    h = (host or "").lower()
    taobao_static = (h == "taobao.com" or h.endswith(".taobao.com")
                     or h == "tmall.com" or h.endswith(".tmall.com"))
    if status == 404:
        if taobao_static:
            return REQUIRES_REVIEW, "HTTP 404（淘宝静态响应仅作诊断，无法确认下架，待核验）"
        if any(m.lower() in low for m in GONE_MARKERS):
            return INVALID, "HTTP 404 且页面声明商品不存在/下架"
        return REQUIRES_REVIEW, "HTTP 404 但未确认商品下架（可能是错误页）"
    if status in (401, 403):
        return REQUIRES_REVIEW, f"HTTP {status}（登录/风控受限，待人工核验）"
    if 300 <= status < 400:
        return REQUIRES_REVIEW, f"HTTP {status}（重定向未落到商品页）"
    if status == 200:
        if taobao_static:
            # 缓存壳页同时含「商品特征」与「已下架」样板文案，两者都不可信
            return REQUIRES_REVIEW, ("淘宝/天猫静态响应仅作诊断（缓存壳页含样板文案，"
                                     "无法确认在售或下架），待人工/接口核验")
        if any(m.lower() in low for m in GONE_MARKERS):
            return INVALID, "页面声明商品不存在/下架"
        title = ""
        m_title = re.search(r"<title[^>]*>(.*?)</title>", body[:65536], re.S | re.I)
        if m_title:
            title = m_title.group(1).strip().lower()
        strong_login = any(m in body[:65536].lower() for m in STRONG_LOGIN_MARKERS) \
            or bool(_TITLE_LOGIN_RE.search(title))
        if strong_login:
            return REQUIRES_REVIEW, "HTTP 200 但页面为登录/验证页（非目标商品）"
        if any(m in body for m in PRODUCT_MARKERS):
            return VALID, "页面含商品特征"
        return REQUIRES_REVIEW, "HTTP 200 但未能确认商品身份"
    if 400 <= status < 500:
        return REQUIRES_REVIEW, f"HTTP {status}（客户端错误，待核验）"
    if status >= 500:
        return UNREACHABLE, f"HTTP {status}（服务端/网关错误，可重试）"
    return REQUIRES_REVIEW, f"HTTP {status}（未识别状态）"


def load_link_cookie(path: str | None = None) -> str:
    """读取淘宝 cookie（用户显式提供，用于区分「风控验证页」与「真实商品页」）。

    来源优先级：显式 path > 项目 data/secrets/taobao_cookie.txt > 环境变量 TAOBAO_COOKIE。
    安全约定：cookie 属敏感凭证，**不写入**配置快照/报告/日志；文件若存在仅本地保存。
    """
    candidates = [path] if path else []
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates.append(os.path.join(base, "data", "secrets", "taobao_cookie.txt"))
    for p in candidates:
        if not p:
            continue
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                val = f.read().strip()
            if val:
                return val
        except OSError:
            continue
    return os.environ.get("TAOBAO_COOKIE", "").strip()


def check_product_url(url: str, *, timeout: int = 10, max_hops: int = 5,
                      allow_domains=None, read_body: bool = True,
                      guard=None, cookie: str | None = None) -> LinkResult:
    """探测商品链接，返回四态。重定向每跳重检 SSRF。

    guard：SSRF 校验函数（默认 assert_public_url）。可注入用于测试
    （例如仅放行本机回环地址以便本地起测试服务器，但仍拦截指向内网的重定向）。
    cookie：可选登录态凭证（仅随请求头发送，不记录到结果/日志）。
    """
    guard = guard or assert_public_url
    headers = {"User-Agent": UA, "Accept-Language": "zh-CN"}
    if cookie:
        headers["Cookie"] = cookie
    checks = []
    cur = url
    for hop in range(max_hops + 1):
        ok, why = guard(cur, allow_domains=allow_domains)
        checks.append({"hop": hop, "url": cur, "guard": why})
        if not ok:
            return LinkResult(INVALID if "scheme" in why or "主机名" in why else REQUIRES_REVIEW,
                              reason=f"URL 防护拒绝：{why}", hops=hop, checks=checks,
                              final_url=cur)
        req = urllib.request.Request(cur, method="GET", headers=headers)
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                status = resp.getcode()
                if 300 <= status < 400:
                    nxt = resp.headers.get("Location")
                    if not nxt:
                        return LinkResult(REQUIRES_REVIEW, status=status, final_url=cur,
                                          reason="重定向缺少 Location", hops=hop, checks=checks)
                    # 相对跳转补全
                    nxt = urljoin(cur, nxt)
                    checks[-1]["redirect_to"] = nxt
                    cur = nxt
                    continue
                body = ""
                if read_body:
                    try:
                        raw = resp.read(65536)
                        body = raw.decode("utf-8", errors="ignore")
                    except Exception:  # noqa: BLE001
                        body = ""
                state, reason = _sniff_state(status, body, host=(urlsplit(cur).hostname or ""))
                return LinkResult(state, status=status, final_url=cur, reason=reason,
                                  hops=hop, checks=checks)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read(65536).decode("utf-8", errors="ignore")
            except Exception:  # noqa: BLE001
                body = ""
            finally:
                try:
                    exc.close()
                except Exception:  # noqa: BLE001
                    pass
            if 300 <= exc.code < 400 and exc.headers.get("Location"):
                cur = urljoin(cur, exc.headers["Location"])
                checks[-1]["redirect_to"] = cur
                continue
            state, reason = _sniff_state(exc.code, body, host=(urlsplit(cur).hostname or ""))
            return LinkResult(state, status=exc.code, final_url=cur, reason=reason,
                              hops=hop, checks=checks)
        except (socket.timeout, TimeoutError):
            return LinkResult(UNREACHABLE, final_url=cur, reason=f"超时(>{timeout}s)",
                              hops=hop, checks=checks)
        except urllib.error.URLError as exc:
            msg = str(getattr(exc, "reason", exc))
            if "timed out" in msg.lower() or "timeout" in msg.lower():
                return LinkResult(UNREACHABLE, final_url=cur, reason=f"超时: {msg}",
                                  hops=hop, checks=checks)
            return LinkResult(UNREACHABLE, final_url=cur, reason=f"网络不可达: {msg}",
                              hops=hop, checks=checks)
        except Exception as exc:  # noqa: BLE001
            return LinkResult(UNREACHABLE, final_url=cur,
                              reason=f"异常: {type(exc).__name__}", hops=hop, checks=checks)
    return LinkResult(REQUIRES_REVIEW, final_url=cur, reason="重定向超过上限",
                      hops=max_hops, checks=checks)


def classify_cached(record: dict) -> str:
    """把旧 link_check 记录（{ok, status, reason}）映射到四态，兼容历史数据。

    事故 INC-20261018-LINKACTIVITY 修复：旧记录缺方法、缺核验时间、缺身份核对，
    **不得升级为有效证据**——state=VALID 或 ok=true 一律降级 REQUIRES_REVIEW
    （待人工/接口复检），不再直接放行。INVALID（一票否决下架）保留映射：
    误判 INVALID 只会漏掉商品，不会像误判 VALID 那样把死链推给店主。
    """
    if not isinstance(record, dict):
        return REQUIRES_REVIEW
    if record.get("state") in (REQUIRES_REVIEW, UNREACHABLE):
        return record["state"]
    status = record.get("status")
    reason = str(record.get("reason") or "")
    if record.get("ok") is True or record.get("state") == VALID:
        return REQUIRES_REVIEW
    if "超时" in reason or "无法访问" in reason:
        return UNREACHABLE
    if re.search(r"HTTP 40[13]", reason) or "登录" in reason:
        return REQUIRES_REVIEW
    if re.search(r"HTTP 404", reason) or record.get("state") == INVALID:
        return INVALID
    if status is None and reason == "无链接":
        return INVALID
    return REQUIRES_REVIEW
