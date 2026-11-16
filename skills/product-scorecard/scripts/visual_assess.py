# -*- coding: utf-8 -*-
"""
视觉质感评估 (visual_assess) — 评分卡「视觉质感」维度数据源

对候选商品的 image_url 批量调用 deepseek-vision（千问 Qwen-VL 视觉模型），
评估「设计感 / 质感 / 风格 / 尺码可见性」，输出结构化视觉分。

设计原则（对齐系统哲学）：
- 视觉评估属"数据获取"环节，本脚本是便捷批量封装（底层复用 deepseek-vision）。
- 数据缺失（无图/无 Key/调用失败）→ 如实标注，不伪造评分，由评分卡按保守档处理。

用法：
  python visual_assess.py --products <候选商品json> [--limit N] [--out <输出json>]
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))

VISION_SCRIPT = os.path.join(
    os.path.expanduser("~"), ".workbuddy", "skills",
    "deepseek-vision", "scripts", "vision.py")


def _read_vision_env() -> dict:
    """读 deepseek-vision 的 .env。

    坑（2026-10-19 实测）：vision.py 的 `--model` 默认值只认**环境变量**
    `QWEN_VISION_MODEL`，不读 .env；只把 .env 用于 API Key。专属端点上的模型名
    是 `qwen3.8-omni-flash`，不显式传参就会退回 `qwen-vl-max` → HTTP 404
    "Model not exist"。此处显式读 .env 并透传 --model / --base-url。
    """
    env_path = os.path.join(os.path.dirname(os.path.dirname(VISION_SCRIPT)), ".env")
    out: dict = {}
    try:
        with open(env_path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


_VISION_ENV = _read_vision_env()
VISION_MODEL = os.environ.get("QWEN_VISION_MODEL") or _VISION_ENV.get("QWEN_VISION_MODEL") or ""
VISION_BASE_URL = os.environ.get("QWEN_BASE_URL") or _VISION_ENV.get("QWEN_BASE_URL") or ""

# 视觉评分 Prompt：要求严格输出单行 JSON（design/texture 各 0-8，size 独立）
QUESTION = (
    "从「男士配饰选品」角度评估这张商品图，严格只输出一行 JSON，不要输出其他任何内容："
    '{"design_score":0到8的整数,"texture_score":0到8的整数,'
    '"style_tag":"风格词","has_size_param":true或false}'
    "评分标准：design_score=设计感/辨识度（8=独特有设计感，0=通货老套款）；"
    "texture_score=材质观感与做工细节（8=高级有质感，0=廉价塑料感）；"
    "style_tag 从[美式复古,极简,暗黑,老钱风,嘻哈,工装,日系,街头潮流,其他]中选；"
    "has_size_param=图片是否展示了尺码/可调节/尺寸参数"
)

# Nit3：风格标签白名单（模型偏离 prompt 时归"其他"，避免入库白名单外词）
STYLE_WHITELIST = {"美式复古", "极简", "暗黑", "老钱风", "嘻哈", "工装", "日系", "街头潮流", "其他"}

# ---- 图片本地缓存（2026-10-19 实测后加）----
# 现象：义乌购图片在一轮批量评估的中后段开始成片返回 HTTP 403，几分钟后同 URL 又 200。
# 定位：不是防盗链（换 Referer 无效也不是必须），是图片 CDN 对突发下载量做限流，
#      而 vision.py 失败即 sys.exit，被上层记成「视觉缺失」——看起来像模型没评。
# 对策：① 每张图只下一次，重复评估复用本地文件（下载量降到 1/3）；
#      ② 403/429/5xx 指数退避重试，别把「一时被限流」写成「拿不到图」。
BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
SITE_REFERERS = {"yiwugo.com": "https://www.yiwugo.com/"}
MAX_IMAGE_BYTES = 12 * 1024 * 1024
DEFAULT_IMAGE_BACKOFF = (2, 6, 15)


class ImageFetchError(RuntimeError):
    """图片下载失败（带 HTTP 码与尝试次数，便于区分「限流」与「没图」）。"""

    def __init__(self, url: str, reason: str, *, code: int | None = None,
                 attempts: int = 0):
        super().__init__(f"{reason}（{attempts} 次尝试）")
        self.url = url
        self.reason = reason
        self.code = code
        self.attempts = attempts


def image_cache_dir() -> str:
    """默认缓存目录：仓库内 data/cache/visual_images（可用 VISUAL_IMAGE_CACHE 覆盖）。"""
    env = os.environ.get("VISUAL_IMAGE_CACHE")
    if env:
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    # here = <repo>/skills/product-scorecard/scripts → 上三级才是仓库根
    # （坑：写成四级会落到 Worktrees/<项目名>/ 这一层，缓存"看起来在写、其实没命中"）
    root = os.path.abspath(os.path.join(here, "..", "..", ".."))
    return os.path.join(root, "data", "cache", "visual_images")


def _is_remote(url: str) -> bool:
    return url.lower().startswith(("http://", "https://"))


def _referer_for(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.netloc or "").lower()
    for suffix, ref in SITE_REFERERS.items():
        if host == suffix or host.endswith("." + suffix):
            return ref
    return f"{parsed.scheme}://{parsed.netloc}/"


def _ext_for(content_type: str, url: str) -> str:
    mapping = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
               "image/webp": ".webp", "image/gif": ".gif", "image/bmp": ".bmp"}
    if content_type in mapping:
        return mapping[content_type]
    guess = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
    return guess if guess in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"} else ".jpg"


def _download_bytes(url: str, *, timeout: float) -> tuple[bytes, str]:
    req = urllib.request.Request(url, headers={**BROWSER_HEADERS,
                                              "Referer": _referer_for(url)})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        data = resp.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"图片超过 {MAX_IMAGE_BYTES} 字节上限")
    if not data:
        raise ValueError("空响应")
    return data, ctype


def localize_image(url: str, *, cache_dir: str | None = None, timeout: float = 30,
                   backoff: tuple = DEFAULT_IMAGE_BACKOFF) -> str:
    """远程图 → 本地缓存路径；本地路径原样返回。

    缓存键是 URL 的 sha1，同一张图跨轮次/跨批次只下载一次。
    失败抛 ImageFetchError，**不返回空路径**（上层必须显式处理缺失）。
    """
    if not _is_remote(url):
        return url
    cdir = cache_dir or image_cache_dir()
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
        cached = os.path.join(cdir, key + ext)
        if os.path.exists(cached) and os.path.getsize(cached) > 0:
            return cached

    os.makedirs(cdir, exist_ok=True)
    last: ImageFetchError | None = None
    for attempt in range(len(backoff) + 1):
        if attempt:
            time.sleep(backoff[attempt - 1])
        try:
            data, ctype = _download_bytes(url, timeout=timeout)
        except urllib.error.HTTPError as exc:
            last = ImageFetchError(url, f"图片 HTTP {exc.code}", code=exc.code,
                                   attempts=attempt + 1)
            continue
        except Exception as exc:  # noqa: BLE001
            last = ImageFetchError(url, f"图片下载异常 {type(exc).__name__}: {exc}",
                                   attempts=attempt + 1)
            continue
        if not data:
            last = ImageFetchError(url, "图片响应为空", attempts=attempt + 1)
            continue
        if ctype and not ctype.startswith("image/") and ctype != "application/octet-stream":
            last = ImageFetchError(url, f"非图片响应 Content-Type={ctype}",
                                   attempts=attempt + 1)
            continue
        target = os.path.join(cdir, key + _ext_for(ctype, url))
        tmp = target + ".part"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, target)          # 原子落盘：半截文件不会被当成缓存命中
        return target
    raise last or ImageFetchError(url, "图片下载失败", attempts=len(backoff) + 1)


def parse_vision_output(text: str) -> dict:
    """解析视觉模型返回，容错 markdown 代码块包裹"""
    if not text:
        return None
    text = text.strip()
    # 去 markdown 代码块围栏
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group())
    except json.JSONDecodeError:
        return None
    if "design_score" not in data or "texture_score" not in data:
        return None
    return data


def clamp_int(v, lo=0, hi=8):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return 0


def assess_one(product: dict, *, cache_dir: str | None = None, question: str | None = None) -> dict:
    """评估单个商品，返回视觉评估结果（失败返回 missing 标注）"""
    name = product.get("product_name", "未知商品")
    url = product.get("image_url")
    base = {"product_name": name, "model_invoked": False}

    if not url:
        base["status"] = "missing"
        base["reason"] = "无商品图片"
        return base

    # 先本地化：远程图只下一次（同图重复评估命中缓存），下载失败如实标原因
    if _is_remote(url):
        try:
            url = localize_image(url, cache_dir=cache_dir)
        except ImageFetchError as exc:
            base["status"] = "missing"
            base["reason"] = f"{exc.reason}（{exc.attempts} 次尝试）"
            base["reason_code"] = ("IMAGE_RATE_LIMITED" if exc.code in (403, 429)
                                   else "IMAGE_FETCH_FAILED")
            return base

    # Nit1：网络抖动类失败重试 1 次（保守档兜底，重试只改善韧性）
    proc = None
    last_err = ""
    for attempt in range(2):
        try:
            cmd = [sys.executable, VISION_SCRIPT, url, "--question", question or QUESTION,
                   "--max-chars", "600" if question else "300"]
            if VISION_MODEL:
                cmd += ["--model", VISION_MODEL]
            if VISION_BASE_URL:
                cmd += ["--base-url", VISION_BASE_URL]
            proc = subprocess.run(
                cmd,
                capture_output=True, text=True, encoding="utf-8", timeout=150,
            )
            base["model_invoked"] = True
            break
        except subprocess.TimeoutExpired:
            base["model_invoked"] = True
            last_err = "视觉调用超时"
        except Exception as exc:  # noqa: BLE001
            last_err = f"视觉调用异常: {exc}"
    if proc is None:
        base["status"] = "missing"
        base["reason"] = last_err
        return base

    if proc.returncode != 0:
        base["status"] = "missing"
        base["reason"] = (proc.stderr or proc.stdout or "未知错误").strip()[:120]
        return base

    parsed = parse_vision_output(proc.stdout)
    if parsed is None:
        base["status"] = "missing"
        base["reason"] = f"视觉返回无法解析: {proc.stdout[:80]}"
        return base

    design = clamp_int(parsed.get("design_score"))
    texture = clamp_int(parsed.get("texture_score"))
    has_size = bool(parsed.get("has_size_param"))
    size_score = 4 if has_size else 0
    visual_score = clamp_int(design + texture + size_score, 0, 20)
    if question is not None:
        from backend.quality import quality_score
        try:
            visual_score = quality_score(parsed)
        except ValueError:
            return {**base,"status":"missing","reason":"视觉返回无法解析：新评分字段缺失或越界"}
        size_score = 0
    style_tag = parsed.get("style_tag", "其他")
    if style_tag not in STYLE_WHITELIST:
        style_tag = "其他"   # Nit3：白名单外归"其他"

    return {
        **base,
        "status": "ok",
        "visual_score": visual_score,
        "design_score": design,
        "texture_score": texture,
        "size_score": size_score,
        "has_size_param": has_size,
        "style_tag": style_tag,
        "style_match": parsed.get("style_match"),
        "reason": str(parsed.get("reason") or "")[:300],
        "accessory_scope": parsed.get("accessory_scope") if parsed.get("accessory_scope") in ("yes","no","uncertain") else "uncertain",
        "suggested_category": str(parsed.get("suggested_category") or "")[:50],
    }


def assess_stable(product: dict, *, repeats: int = 3, interval: float = 3.0,
                  threshold: int = 12, cache_dir: str | None = None) -> dict:
    """N 次重复评估取中位数（稳定性优先）。

    为什么需要（2026-10-19 实测）：同一张图连续两次评估，49 件共同商品里 42 件分数不同，
    标准差 2.26，**20% 在 12 分门槛两侧翻转**；对边界件各评 3 次，内部极差均值 3.1 分。
    单次分数不足以判定「合格」，必须用重复评估压噪声。

    口径：
    - `visual_score` = N 次**有效**分数的中位数（失败样本不计入，不补 0）；
    - `design_score` / `texture_score` = 各字段中位数，便于解释差异来源；
    - `style_tag` = 多数票（并列时取最接近中位数分数的那次）；
    - `pass_ratio` = 过线票数 / 有效次数，供上层标注「边界件需复核」；
      `agreement` 是同值旧名（保留兼容），**语义是过线比例，不是分数一致性**
      —— [11,11,11] 的 pass_ratio 是 0.0，三次分数完全一致但都不过线；
    - 全部失败 → missing，并保留每份失败原因（不伪造分数）。
    """
    reps = max(1, int(repeats or 1))
    base = {"product_name": product.get("product_name", "未知商品")}
    if not product.get("image_url"):
        return {**base, "status": "missing", "reason": "无商品图片", "samples": [],
                "repeats": reps}

    import statistics as _st

    samples = []
    for i in range(reps):
        if i and interval:
            time.sleep(interval)
        samples.append(assess_one(product, cache_dir=cache_dir))

    ok = [s for s in samples if s.get("status") == "ok" and s.get("visual_score") is not None]
    if not ok:
        reasons = [s.get("reason") or "未知" for s in samples]
        codes = {s.get("reason_code") for s in samples if s.get("reason_code")}
        out = {**base, "status": "missing", "reason": "；".join(dict.fromkeys(reasons))[:200],
               "samples": [s.get("status") for s in samples], "repeats": reps,
               "attempts": len(samples)}
        if len(codes) == 1:
            out["reason_code"] = codes.pop()      # 三份失败原因一致才归因，否则不猜
        return out

    scores = [int(s["visual_score"]) for s in ok]
    median_score = _st.median(scores)
    design = _st.median([int(s.get("design_score") or 0) for s in ok])
    texture = _st.median([int(s.get("texture_score") or 0) for s in ok])
    has_size = sum(1 for s in ok if s.get("has_size_param")) * 2 > len(ok)

    tags = [s.get("style_tag") or "其他" for s in ok]
    counts = {t: tags.count(t) for t in set(tags)}
    top = max(counts.values())
    winners = [t for t, c in counts.items() if c == top]
    if len(winners) > 1:
        nearest = min(ok, key=lambda s: abs(int(s["visual_score"]) - median_score))
        style_tag = nearest.get("style_tag") or "其他"
    else:
        style_tag = winners[0]

    passed = sum(1 for s in scores if s >= threshold)
    return {
        **base,
        "status": "ok",
        "visual_score": median_score,
        "design_score": design,
        "texture_score": texture,
        "size_score": 4 if has_size else 0,
        "has_size_param": has_size,
        "style_tag": style_tag,
        "samples": scores,
        "valid_samples": len(ok),
        "attempts": len(samples),
        "repeats": reps,
        "pass_ratio": round(passed / len(ok), 2),
        "agreement": round(passed / len(ok), 2),   # 旧名，语义同上
        "unstable": bool(len(set([s >= threshold for s in scores])) > 1),
    }


def main():
    ap = argparse.ArgumentParser(description="视觉质感评估 - 评分卡视觉维度")
    ap.add_argument("--products", required=True, help="候选商品 JSON 路径")
    ap.add_argument("--out", default=None, help="输出路径（默认与 products 同目录 _visual.json）")
    ap.add_argument("--limit", type=int, default=0, help="最多评估商品数（0=全部）")
    ap.add_argument("--workers", type=int, default=6, help="并发数（视觉 API 为 IO 等待，默认 6）")
    ap.add_argument("--repeats", type=int, default=1,
                    help="每件重复评估次数，>1 时取中位数（稳定性模式；成本按倍数增加，串行执行）")
    args = ap.parse_args()

    with open(args.products, "r", encoding="utf-8") as f:
        raw = json.load(f)
    # 审查 2.3：兼容 dict 包装（{"data":[...]}/{"items":[...]}），与 read_skill_input 一致
    if isinstance(raw, dict):
        raw = raw.get("data") or raw.get("items") or []
    products = [p for p in raw if isinstance(p, dict) and p.get("product_name")]
    if args.limit and args.limit > 0:
        products = products[:args.limit]

    results = []
    ok = 0
    workers = max(1, int(args.workers or 1))
    if args.repeats and args.repeats > 1:
        # 稳定性模式：串行，避免「并发 × 重复」把视觉服务打爆（实测会触发瞬时失败）
        for p in products:
            results.append(assess_stable(p, repeats=args.repeats))
    elif workers == 1:
        for p in products:
            results.append(assess_one(p))
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(assess_one, products))
    for r in results:
        if r.get("status") == "ok":
            ok += 1
        extra = ""
        if r.get("status") == "ok":
            extra = f" 视觉分{r['visual_score']} 风格:{r['style_tag']}"
            if r.get("samples"):
                extra += f" 样本{r['samples']}"
            if r.get("unstable"):
                extra += " [边界不稳]"
        else:
            extra = f" - {r.get('reason')}"
        print(f"  [{'OK ' if r['status'] == 'ok' else 'MISS'}] {r['product_name'][:24]}{extra}",
              file=sys.stderr)

    out = args.out
    if not out:
        out = re.sub(r"_products\.json$", "_visual.json", args.products)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)

    print(json.dumps({
        "status": "OK",
        "total": len(results),
        "assessed": ok,
        "missing": len(results) - ok,
        "output": out,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
