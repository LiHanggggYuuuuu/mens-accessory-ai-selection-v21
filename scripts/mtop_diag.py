# -*- coding: utf-8 -*-
"""mtop 原始响应结构诊断（只读，不写库）。

目的：对比「确定在售」与「已确认下架」商品在 mtop H5 接口的原始返回差异，
判断是否存在可用于自动放行的字段。输出仅保留结构/键名，不落 cookie。
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "mp", os.path.join(os.path.dirname(os.path.abspath(__file__)), "mtop_probe.py"))
mp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mp)

LIVE = "1091701242610"
DEAD = "1049799993365"

VARIANTS = [
    ("A_baseline", {"itemNumId": None}),
    ("B_exparams", {"itemNumId": None, "detail_v": "3.3.2",
                    "exParams": json.dumps({"abbucket": "8"}, separators=(",", ":"))}),
    ("C_exparams2", {"itemNumId": None, "detail_v": "3.3.2",
                     "exParams": json.dumps({"abbucket": "8", "idlemix": "1",
                                             "hoisted": "true"}, separators=(",", ":"))}),
]


def one(iid: str, payload: dict) -> dict:
    base_ck = mp._base_cookie()
    token = mp.COOKIES.get("_m_h5_tk", "x").split("_")[0]
    # 复用 probe 的 _mtop，只改 data：直接调用底层实现
    import hashlib
    import urllib.parse
    import urllib.request
    t = str(int(time.time() * 1000))
    data = json.dumps(payload, separators=(",", ":"))
    sign = hashlib.md5(f"{token}&{t}&{mp.APPKEY}&{data}".encode()).hexdigest()
    qs = urllib.parse.urlencode({
        "jsv": "2.7.2", "appKey": mp.APPKEY, "t": t, "sign": sign,
        "api": "mtop.taobao.detail.getdetail", "v": "6.0",
        "type": "json", "dataType": "json", "data": data})
    url = "https://h5api.m.taobao.com/h5/mtop.taobao.detail.getdetail/6.0/?" + qs
    ck = base_ck + "".join(f"; {k}={v}" for k, v in mp.COOKIES.items())
    req = urllib.request.Request(url, headers={
        "User-Agent": mp.UA, "Referer": "https://item.taobao.com/", "Cookie": ck})
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = resp.read().decode("utf-8", errors="ignore")
        for h in resp.headers.get_all("Set-Cookie") or []:
            import re
            m = re.match(r"(_m_h5_tk(?:_enc)?)=([^;]+)", h)
            if m:
                mp.COOKIES[m.group(1)] = m.group(2)
    r = json.loads(body)
    ret = str((r.get("ret") or [""])[0])
    dd = r.get("data") or {}
    api_raw = (dd.get("apiStack") or [{}])[0].get("value")
    api = {}
    if isinstance(api_raw, str):
        try:
            api = json.loads(api_raw)
        except Exception:  # noqa: BLE001
            api = {"_unparsed": True}
    item = dd.get("item") or {}
    sku_base = api.get("skuBase") or dd.get("skuBase")
    sku_core = api.get("skuCore") or dd.get("skuCore")
    return {
        "ret": ret,
        "data_keys": sorted(dd.keys())[:20],
        "api_keys": sorted(api.keys())[:20],
        "has_skuBase": bool(sku_base),
        "skus": len((sku_base or {}).get("skus") or []) if isinstance(sku_base, dict) else 0,
        "has_skuCore": bool(sku_core),
        "sku2info": len(((sku_core or {}).get("sku2info") or {}))
        if isinstance(sku_core, dict) else 0,
        "title": str(item.get("title") or "")[:30],
        "seller": str((dd.get("seller") or {}).get("shopName") or "")[:20],
        "price": str(((api.get("price") or {}).get("price") or {}).get("priceText") or "")[:20]
        if isinstance(api.get("price"), dict) else "",
    }


def main():
    out = {}
    for name, tpl in VARIANTS:
        for label, iid in (("LIVE", LIVE), ("DEAD", DEAD)):
            payload = {k: (iid if k == "itemNumId" else v) for k, v in tpl.items()}
            try:
                out[f"{name}|{label}"] = one(iid, payload)
            except Exception as exc:  # noqa: BLE001
                out[f"{name}|{label}"] = {"error": f"{type(exc).__name__}: {exc}"[:120]}
            print(name, label, json.dumps(out[f"{name}|{label}"], ensure_ascii=False),
                  flush=True)
            time.sleep(3)
    # 结果落 data/（已 gitignore）。原先写脚本同目录 —— 那是在 .run_tmp/ 里时的
    # 习惯；2026-10-26 脚本搬进 scripts/ 后，再写同目录就会把探测结果混进源码目录。
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "data", "reports", "mtop_diag_result.json")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    json.dump(out, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
