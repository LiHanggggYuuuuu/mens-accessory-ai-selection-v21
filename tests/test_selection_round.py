# -*- coding: utf-8 -*-
"""选品轮汇总脚本的口径测试。"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.selection_round as sr  # noqa: E402


def _row(pid, sub, title, samples, price=(2.0, 2.0), url="http://x/y.jpg"):
    return {"product_id": pid, "product_key": f"yiwugo:{pid}", "sub": sub,
            "orig_sub": sub, "tag": "covT", "via": "测试", "adj_note": "",
            "median": sorted(samples)[len(samples) // 2], "title": title,
            "visual_samples": samples, "price_low": price[0], "price_high": price[1],
            "image_url": url, "product_url": f"http://d/{pid}.html"}


class TestSelectionRound(unittest.TestCase):
    def test_入库条件_标题solid或图证裁定(self):
        adj = {"1": {"sub": "报童帽", "verdict": "CONFIRMED"},
               "2": {"sub": "裤链", "verdict": "REASSIGNED"},
               "3": {"sub": "耳钉", "verdict": "UNCERTAIN"}}
        rows = [
            # 标题对「报童帽」是 SOLID → 入选
            _row("1", "报童帽", "复古毛呢报童帽", [12, 12, 12]),
            # 标题堆词（歧义）但有 REASSIGNED 裁定 → 入选并归到裤链
            _row("2", "吊坠", "个性吊坠金属裤链百搭骷髅头", [13, 13, 12]),
            # UNCERTAIN → 不入选
            _row("3", "耳钉", "锆石耳环钛钢耳夹四款混拍", [12, 12, 12]),
            # 标题歧义且无裁定 → 不入选
            _row("4", "戒指", "复古戒指开口指环印章戒", [12, 12, 12]),
        ]
        import tempfile
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(sr, "ROOT", td), \
             mock.patch.object(sr, "taxonomy") as mt:
            for sub in ("报童帽", "吊坠", "耳钉", "戒指"):
                d = os.path.join(td, "work", "covT")
                os.makedirs(d, exist_ok=True)
                with open(os.path.join(d, f"{sub}.json"), "w", encoding="utf-8") as f:
                    json.dump({"selected": [r for r in rows if r["orig_sub"] == sub]},
                              f, ensure_ascii=False)
            mt.EV_SOLID = "SOLID"
            mt.EV_AMBIGUOUS = "AMBIGUOUS"
            mt.EV_GENERIC_ONLY = "GENERIC_ONLY"
            mt.evidence_quality.side_effect = (
                lambda t, s: "SOLID" if "报童帽" in t else "AMBIGUOUS")
            got = sr.collect(["covT"], adj)
        subs = sorted(r["sub"] for r in got)
        self.assertEqual(subs, ["报童帽", "裤链"])

    def test_报告渲染_价格与运费列存在(self):
        rows = [_row("9", "开口戒", "复古开口戒指男", [12, 13, 12],
                     price=(1.5, 1.5))]
        md, s = sr.build_report(rows)
        self.assertEqual(s["items"], 1)
        self.assertIn("¥5.25–5.25", md)          # 1.5 × 3.5
        self.assertIn("店主审核", md)
        self.assertIn("索样", md)

    def test_缺价件不崩(self):
        rows = [_row("10", "耳夹", "磁吸耳夹无耳洞", [12, 12, 12],
                     price=(None, None))]
        md, s = sr.build_report(rows)
        self.assertEqual(s["items"], 1)
        self.assertIn("—", md)


if __name__ == "__main__":
    unittest.main()
