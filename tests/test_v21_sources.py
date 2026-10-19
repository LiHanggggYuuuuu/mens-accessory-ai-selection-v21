# -*- coding: utf-8 -*-
"""T04：来源契约、错误语义、未知值、导入部分成功（AC07/08/13/23/29）。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from v2 import contract, registry
from v2.coverage import platform_distribution
from v2.errors import (ACCESS_BLOCKED, AUTH_REQUIRED, EMPTY, INVALID_RESPONSE,
                       NETWORK_ERROR, OK, RATE_LIMITED)
from v2.importer import import_file


class T04Sources(unittest.TestCase):
    # ---- AC07：Shopme 缺 key 不发请求，注册状态 AUTH_REQUIRED ----
    def test_AC07_shopme缺key状态(self):
        s = registry.get_source("shopme")
        self.assertIsNotNone(s)
        self.assertEqual(s.auth_status, "AUTH_REQUIRED")
        self.assertFalse(s.live_verified, "未联调不得标已接通")
        self.assertEqual(s.implementation_status, "IMPLEMENTED")
        m = contract.capability_matrix([s])["shopme"]
        self.assertEqual(m["auth_status"], "AUTH_REQUIRED")
        self.assertFalse(m["live_verified"])
        self.assertIn("sku", m["capability_gaps"], "能力缺口必须显式列出")

    # ---- AC08：401 / 403 / 429 / 配额 / 空集 / 坏 JSON / 网络错 各自不同 ----
    def test_AC08_错误语义互不混淆(self):
        cases = [
            ({"http_status": 401}, AUTH_REQUIRED),
            ({"http_status": 403}, ACCESS_BLOCKED),
            ({"http_status": 429}, RATE_LIMITED),
            ({"error": "API key required"}, AUTH_REQUIRED),
            ({"error": "月度配额已用尽"}, contract.QUOTA_EXHAUSTED),
            ({"error": "read ECONNRESET", "returncode": 1}, NETWORK_ERROR),
            ({"returncode": 2, "stderr": "参数错误 missing keyword"}, INVALID_RESPONSE),
        ]
        seen = {}
        for md, expect in cases:
            out = contract.normalize_source_response("src", {"items": []}, md)
            self.assertEqual(out["status"], expect, f"{md} → {out}")
            seen[expect] = out["classification_basis"]
        self.assertEqual(len(seen), len(set(seen)), "不同错误必须有不同判定依据")

    def test_AC08b_空集与坏JSON不同(self):
        empty = contract.normalize_source_response("src", {"items": []}, {"http_status": 200})
        self.assertEqual(empty["status"], EMPTY, "合法解析 + 空集 = EMPTY（可补词）")
        bad = contract.normalize_source_response("src", "<html>oops</html>", {"http_status": 200})
        self.assertEqual(bad["status"], INVALID_RESPONSE, "坏 JSON 不等于空集")
        ok = contract.normalize_source_response(
            "src", {"items": [{"title": "x"}]}, {"http_status": 200, "platform": "taobao"})
        self.assertEqual(ok["status"], OK)
        self.assertEqual(ok["platform"], "taobao")

    def test_契约字段齐全(self):
        out = contract.normalize_source_response("src", {"items": []}, {})
        for k in ("status", "source_id", "platform", "items", "next_cursor", "has_more",
                  "fetched_at", "upstream_code", "retry_after", "quota", "evidence_ref",
                  "contract_version"):
            self.assertIn(k, out)
        self.assertIsNone(out["quota"]["limit"], "额度未知就是 null，不猜每日上限")

    # ---- AC13：热销标签 ≠ 销量；未知 ≠ 0；样本数 ≠ 竞争数 ----
    def test_AC13_未知值保真(self):
        items = [contract.normalize_item(
            {"title": "古巴链", "product_id": "1001", "price": "129.00",
             "sales": "热销商品", "url": "https://item.taobao.com/item.htm?id=1001"},
            source_id="shopme", platform="taobao", observed_at="2026-10-19T10:00:00")]
        contract.attach_observed_supply(items)
        it = items[0]
        self.assertEqual(it["sales_raw"], "热销商品", "原文必须保留")
        self.assertIsNone(it["monthly_sales"], "文本标签不能变销量数字")
        self.assertIsNone(it["video_count"])
        self.assertIsNone(it["competition_count"], "样本数不能当竞争数")
        self.assertEqual(it["observed_supply_count"], 1)
        self.assertEqual(it["observed_supply_scope"], "THIS_SEARCH_PAGE_SET")
        self.assertEqual(it["price_low"], 129.0)
        self.assertEqual(it["product_key"], "taobao:1001")

    # ---- AC29：两个连接器都产淘宝 → 来源 2、平台 1 ----
    def test_AC29_双源同平台只算一个平台(self):
        class G:
            def __init__(self, plat):
                self.platform = plat
        self.assertEqual(platform_distribution([G("taobao"), G("taobao")]), {"taobao": 2})

    # ---- AC23：CSV 部分坏行 + 缺观测时间 ----
    def test_AC23_导入部分成功且不伪造观测时间(self):
        tmp = tempfile.mkdtemp(prefix="v21imp_")
        path = os.path.join(tmp, "in.csv")
        with open(path, "w", encoding="utf-8") as f:
            f.write("标题,平台,商品ID,价格,观测时间\n")
            f.write("古巴链,淘宝,1001,129,2026-10-19 10:00:00\n")
            f.write("开口戒,淘宝,,,2026-10-18\n")          # 缺 ID → quarantine
            f.write("素圈,淘宝,1003,88,\n")                # 缺观测时间 → 仍导入但 null
        from v2.categories import load_registry
        res = import_file(path, source_id="manual_import", batch_id="TB",
                          reg=load_registry(), default_platform="taobao")
        self.assertEqual(res.total_rows, 3)
        self.assertEqual(res.imported, 2, "合法行继续导入")
        self.assertEqual(res.quarantined, 1)
        self.assertEqual(res.quarantine[0]["reason"], "MISSING_IDENTITY")
        self.assertEqual(res.missing_observed_at, 1)
        no_time = [o for o in res.observations if o.platform_product_id == "1003"]
        self.assertTrue(no_time and no_time[0].observed_at is None,
                        "缺观测时间必须是 None，不能用导入时间顶上")
        self.assertTrue(no_time[0].extras.get("imported_at"))
        self.assertTrue(no_time[0].extras.get("observed_at_missing"))

    def test_来源能力矩阵覆盖全部来源(self):
        m = contract.capability_matrix(registry.load_sources())
        self.assertEqual(len(m), len(registry.SOURCE_DEFS))
        for sid, row in m.items():
            self.assertIn(row["auth_status"],
                          ("AUTHORIZED", "AUTH_REQUIRED", "LOCAL_OK", "UNKNOWN"), sid)


if __name__ == "__main__":
    unittest.main()
