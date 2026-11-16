# -*- coding: utf-8 -*-
"""淘宝商品 mtop 活性探测（LINK_VALID 候选通道，2026-10-18 收紧版）。

事故背景（INC-20261018-LINKACTIVITY）：
- item.taobao.com 对**所有**商品返回同一 JS 壳页，内嵌**缓存**商品数据
  （标题/价格/SKU 样样都有）+ 全局样板文案（含「商品已经下架啦」）——
  静态 HTML 无法区分在售/下架，此前 12 件 BUY 死链误判即由此而来。
- mtop.taobao.detail.getdetail v6.0（h5 签名通道）是浏览器渲染用的同一数据源：
  实测死链返回**退化结构**（apiStack 只有 price 缓存文本，无 skuBase/skuCore/
  库存/买卖动作栈）。

收紧规则（2026-10-18 修复方案）：
1. 仅 ret == "SUCCESS" 才解析业务结果；任何 FAIL_* / token 握手耗尽 → ERROR，
   绝不落入结构分类。
2. 必须核对返回商品身份（item.itemId/numIid == 请求 iid）；不一致 → MISMATCH。
3. 退化响应（apiStack 仅 price）→ UNKNOWN：**不能推断下架**，也不能放行在售。
4. FULL_STACK 仅代表结构完整，仍需人工确认购买状态后才能作为证据；
   本探测的 gate_state 恒为 REQUIRES_REVIEW/UNKNOWN，**不改判门禁**。

⚖️ 定标结论（2026-10-18 实测，已写入 docs/mtop定标结论_20261018.md）：
   3 件店主确认在售 + 12 件确认下架，**15/15 全部返回同样的退化结构**
   （apiStack 仅 price、无 skuBase/skuCore），在售与下架无任何判别差异——
   「退化=下架」的原假设被正对照推翻。本通道**不得**加入
   link_accepted_methods；仅保留为人工排查工具。
"""
import hashlib
import json
import re
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, __import__("os").path.dirname(
    __import__("os").path.dirname(__import__("os").path.abspath(__file__))))

from v2.links import load_link_cookie, UA  # noqa: E402

APPKEY = "12574478"
COOKIES = {}

# 结构完整性的最低字段要求（缺任一 → 不算 FULL_STACK）
FULL_STACK_REQUIRED_KEYS = ("skuBase", "skuCore")


def _base_cookie() -> str:
    ck = load_link_cookie()
    return re.sub(r"_m_h5_tk(_enc)?=[^;]*;?", "", ck)


def _mtop(iid: str, token: str, base_ck: str) -> dict:
    t = str(int(time.time() * 1000))
    data = json.dumps({"itemNumId": iid}, separators=(",", ":"))
    sign = hashlib.md5(f"{token}&{t}&{APPKEY}&{data}".encode()).hexdigest()
    qs = urllib.parse.urlencode({
        "jsv": "2.7.2", "appKey": APPKEY, "t": t, "sign": sign,
        "api": "mtop.taobao.detail.getdetail", "v": "6.0",
        "type": "json", "dataType": "json", "data": data})
    url = "https://h5api.m.taobao.com/h5/mtop.taobao.detail.getdetail/6.0/?" + qs
    ck = base_ck + "".join(f"; {k}={v}" for k, v in COOKIES.items())
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Referer": "https://item.taobao.com/", "Cookie": ck})
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = resp.read().decode("utf-8", errors="ignore")
        for h in resp.headers.get_all("Set-Cookie") or []:
            m = re.match(r"(_m_h5_tk(?:_enc)?)=([^;]+)", h)
            if m:
                COOKIES[m.group(1)] = m.group(2)
    return json.loads(body)


def _parse_api(dd: dict) -> dict:
    api = (dd.get("apiStack") or [{}])[0].get("value")
    if isinstance(api, str):
        try:
            api = json.loads(api)
        except Exception:  # noqa: BLE001
            api = {}
    return api if isinstance(api, dict) else {}


def _observed_item_id(dd: dict) -> str | None:
    """从返回中提取商品身份（字段路径逐一尝试，类型校验后比较）。"""
    item = dd.get("item") or {}
    for path in (("itemId",), ("numIid",), ("id",)):
        v = item.get(path[0])
        if isinstance(v, (str, int)) and str(v).strip():
            return str(v).strip()
    for holder in (dd.get("itemInfoModel") or {}, _parse_api(dd).get("item") or {}):
        v = holder.get("itemId") if isinstance(holder, dict) else None
        if isinstance(v, (str, int)) and str(v).strip():
            return str(v).strip()
    return None


def classify_response(r: dict, iid: str) -> dict:
    """把一次成功 HTTP 响应分类。verdict: FULL_STACK|PARTIAL|UNKNOWN|ERROR|MISMATCH。

    只有 ret == SUCCESS 才做结构判断；身份不符优先报 MISMATCH；
    退化结构归 UNKNOWN（不推断下架）。
    """
    ret = str((r.get("ret") or [""])[0])
    if not ret or not ret.startswith("SUCCESS"):
        return {"verdict": "ERROR", "ret": ret or "EMPTY_RET"}
    dd = r.get("data") or {}
    # 身份核对：返回主体与请求商品不一致 → 证据作废
    obs_id = _observed_item_id(dd)
    if obs_id and str(obs_id) != str(iid):
        return {"verdict": "MISMATCH", "ret": ret,
                "observed_item_id": obs_id, "requested_item_id": str(iid)}
    api = _parse_api(dd)
    body_keys = set(dd.keys()) | set(api.keys())
    has_full = all(k in body_keys for k in FULL_STACK_REQUIRED_KEYS) or \
               ("quantity" in body_keys and "bottomBarVO" in body_keys)
    # 退化结构：apiStack 只含 price 缓存文本（空 apiStack 视同退化）
    degraded = (not has_full) and set(api.keys()) <= {"price"}
    if degraded:
        # 退化结构：仅 price 缓存文本，既不能确认在售也不能确认下架
        verdict = "UNKNOWN"
    elif has_full:
        verdict = "FULL_STACK"
    else:
        verdict = "PARTIAL"
    item = dd.get("item") or {}
    return {"verdict": verdict, "ret": ret,
            "observed_item_id": obs_id,
            "title": str(item.get("title"))[:40] if isinstance(item, dict) else "",
            "api_keys": sorted(api.keys())[:10]}


def probe(iid: str, *, max_token_retries: int = 5) -> dict:
    """返回 {verdict, ret, gate_state, ...}。

    gate_state 恒不为 VALID：本探测只是诊断通道，人工/定标确认后才可能
    由 link_trust 已验收集合放行。

    2026-10-18 修复：token 必须从 COOKIES 现值取（首请求曾硬编码 "x"，
    而 Cookie 里已有上一轮 Set-Cookie 下发的新 token → 签名与 token 不匹配，
    第二个商品起全部 FAIL_SYS_ILLEGAL_ACCESS）。
    """
    base_ck = _base_cookie()
    token = COOKIES.get("_m_h5_tk", "x").split("_")[0]
    r = {}
    token_ok = False
    for _ in range(max_token_retries):
        try:
            r = _mtop(iid, token, base_ck)
        except Exception as exc:  # noqa: BLE001
            return {"verdict": "ERROR", "ret": str(exc)[:80], "gate_state": "UNKNOWN"}
        ret = str((r.get("ret") or [""])[0])
        if ret.startswith("SUCCESS"):
            token_ok = True
            break
        if not ret.startswith("FAIL_SYS_TOKEN"):
            break  # 非 token 类错误：如实 ERROR，不重试
        token = COOKIES.get("_m_h5_tk", "x").split("_")[0]
        time.sleep(1)
    if not token_ok:
        # token 重试耗尽/非 token 错误：明确 ERROR，绝不落入结构分类
        return {"verdict": "ERROR", "gate_state": "UNKNOWN",
                "ret": str((r.get("ret") or [""])[0]) or "TOKEN_HANDSHAKE_FAILED"}
    out = classify_response(r, iid)
    out["gate_state"] = ("REQUIRES_REVIEW" if out["verdict"] in ("FULL_STACK", "PARTIAL")
                         else "UNKNOWN")
    return out


def main():
    out = {}
    for iid in sys.argv[1:]:
        out[iid] = probe(iid)
        print(iid, json.dumps(out[iid], ensure_ascii=False)[:220], flush=True)
        time.sleep(4)
    json.dump(out, open(__import__("os").path.join(
        __import__("os").path.dirname(__import__("os").path.abspath(__file__)),
        "mtop_probe_result.json"), "w", encoding="utf-8"),
        ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
