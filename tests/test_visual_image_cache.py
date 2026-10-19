# -*- coding: utf-8 -*-
"""视觉图片本地化（缓存 + 退避）的不变量。

背景（2026-10-19 实测）：义乌购图片在一轮批量评估的中后段成片返回 HTTP 403，
几分钟后同 URL 又 200 —— 是图片 CDN 对突发下载量限流，不是防盗链、更不是没图。
而 vision.py 下载失败即 sys.exit，上层会记成「视觉缺失」，把限流读成「模型觉得不行」。

因此必须：
1. 同一张图只下载一次，N 次重复评估复用本地文件（下载量 1/N）；
2. 403/429 退避重试，仍失败要带 HTTP 码与尝试次数；
3. 下载失败绝不能伪造本地路径或返回空串。

全部用 mock，不联网。
"""
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "skills", "product-scorecard", "scripts"))

import visual_assess  # noqa: E402

URL = "http://ywgimg.yiwugo.com/product/shop_1/normal/9/20240101/abc.png?x-oss-process=resize"


def _http_403():
    return urllib.error.HTTPError(URL, 403, "Forbidden", {}, None)


class TestLocalizeImage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = os.path.join(self.tmp.name, "img")

    def test_本地路径原样返回不下载(self):
        with mock.patch.object(visual_assess, "_download_bytes") as dl:
            out = visual_assess.localize_image("/tmp/a.jpg", cache_dir=self.cache)
        self.assertEqual(out, "/tmp/a.jpg")
        dl.assert_not_called()

    def test_同图只下载一次后续命中缓存(self):
        with mock.patch.object(visual_assess, "_download_bytes",
                               return_value=(b"x" * 100, "image/png")) as dl:
            first = visual_assess.localize_image(URL, cache_dir=self.cache)
            second = visual_assess.localize_image(URL, cache_dir=self.cache)
        self.assertEqual(first, second)
        self.assertEqual(dl.call_count, 1, "第二次必须命中缓存，不得重复下载")
        self.assertTrue(os.path.getsize(first) > 0)

    def test_保留正确扩展名避免MIME推断失败(self):
        with mock.patch.object(visual_assess, "_download_bytes",
                               return_value=(b"x" * 100, "image/jpeg")):
            out = visual_assess.localize_image(URL, cache_dir=self.cache)
        self.assertTrue(out.endswith(".jpg"), "vision.py 按扩展名推断 MIME，不能一律存 .bin")

    def test_403退避后成功(self):
        calls = {"n": 0}

        def flaky(url, *, timeout):
            calls["n"] += 1
            if calls["n"] < 3:
                raise _http_403()
            return b"x" * 50, "image/png"

        with mock.patch.object(visual_assess, "_download_bytes", flaky):
            out = visual_assess.localize_image(URL, cache_dir=self.cache, backoff=(0, 0, 0))
        self.assertTrue(os.path.exists(out))
        self.assertEqual(calls["n"], 3)

    def test_一直403报错且带HTTP码(self):
        with mock.patch.object(visual_assess, "_download_bytes",
                               side_effect=_http_403()):
            with self.assertRaises(visual_assess.ImageFetchError) as ctx:
                visual_assess.localize_image(URL, cache_dir=self.cache, backoff=(0, 0, 0))
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(ctx.exception.attempts, 4, "1 次 + 3 次退避重试")
        self.assertIn("403", ctx.exception.reason)

    def test_非图片响应不落缓存(self):
        with mock.patch.object(visual_assess, "_download_bytes",
                               return_value=(b"<html>", "text/html")):
            with self.assertRaises(visual_assess.ImageFetchError):
                visual_assess.localize_image(URL, cache_dir=self.cache, backoff=(0,))
        self.assertFalse(os.path.isdir(self.cache) and os.listdir(self.cache),
                         "非图片响应不得落盘，否则下次会当成缓存命中")

    def test_空响应不落缓存(self):
        with mock.patch.object(visual_assess, "_download_bytes",
                               return_value=(b"", "image/png")):
            with self.assertRaises(visual_assess.ImageFetchError):
                visual_assess.localize_image(URL, cache_dir=self.cache, backoff=(0,))
        self.assertFalse(os.path.isdir(self.cache) and os.listdir(self.cache))

    def test_半截文件不会被当成缓存命中(self):
        os.makedirs(self.cache, exist_ok=True)
        key = __import__("hashlib").sha1(URL.encode()).hexdigest()[:20]
        with open(os.path.join(self.cache, key + ".jpg"), "wb"):
            pass                                  # 0 字节残file
        with mock.patch.object(visual_assess, "_download_bytes",
                               return_value=(b"x" * 10, "image/jpeg")) as dl:
            out = visual_assess.localize_image(URL, cache_dir=self.cache)
        self.assertEqual(dl.call_count, 1, "0 字节文件不算缓存命中")
        self.assertTrue(os.path.getsize(out) > 0)

    def test_referer按来源站而非图片域名(self):
        self.assertEqual(visual_assess._referer_for(URL), "https://www.yiwugo.com/",
                         "防盗链认来源站；用图片 CDN 自己的域名当 Referer 无效")

    def test_默认缓存目录落在仓库根下(self):
        """坑：路径层级算错会落到 Worktrees/<项目>/ 这一层，缓存看起来在写却没命中。"""
        env = {k: v for k, v in os.environ.items() if k != "VISUAL_IMAGE_CACHE"}
        with mock.patch.dict(os.environ, env, clear=True):
            d = visual_assess.image_cache_dir()
        self.assertTrue(d.startswith(BASE), f"必须在仓库根 {BASE} 之下，实际 {d}")
        self.assertEqual(os.path.relpath(d, BASE),
                         os.path.join("data", "cache", "visual_images"))


class TestAssessOneLocalize(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = os.path.join(self.tmp.name, "img")

    def test_下载失败标限流而非静默缺失(self):
        with mock.patch.object(visual_assess, "_download_bytes", side_effect=_http_403()):
            r = visual_assess.assess_one(
                {"product_name": "t", "image_url": URL},
                cache_dir=self.cache)
        self.assertEqual(r["status"], "missing")
        self.assertEqual(r.get("reason_code"), "IMAGE_RATE_LIMITED")
        self.assertIn("403", r["reason"])

    def test_下载成功后把本地路径交给模型(self):
        with mock.patch.object(visual_assess, "_download_bytes",
                               return_value=(b"x" * 80, "image/png")), \
                mock.patch.object(visual_assess.subprocess, "run") as run:
            run.return_value = mock.Mock(
                returncode=0,
                stdout='{"design_score": 6, "texture_score": 5, '
                       '"has_size_param": true, "style_tag": "嘻哈"}',
                stderr="")
            r = visual_assess.assess_one({"product_name": "t", "image_url": URL},
                                         cache_dir=self.cache)
        cmd = run.call_args[0][0]
        self.assertFalse(cmd[2].startswith("http"),
                         "传给 vision.py 的图片参数应是本地路径，避免重复下载")
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["visual_score"], 15)


if __name__ == "__main__":
    unittest.main()
