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
import json
import os
import re
import subprocess
import sys
import time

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


def assess_one(product: dict) -> dict:
    """评估单个商品，返回视觉评估结果（失败返回 missing 标注）"""
    name = product.get("product_name", "未知商品")
    url = product.get("image_url")
    base = {"product_name": name}

    if not url:
        base["status"] = "missing"
        base["reason"] = "无商品图片"
        return base

    # Nit1：网络抖动类失败重试 1 次（保守档兜底，重试只改善韧性）
    proc = None
    last_err = ""
    for attempt in range(2):
        try:
            cmd = [sys.executable, VISION_SCRIPT, url, "--question", QUESTION,
                   "--max-chars", "300"]
            if VISION_MODEL:
                cmd += ["--model", VISION_MODEL]
            if VISION_BASE_URL:
                cmd += ["--base-url", VISION_BASE_URL]
            proc = subprocess.run(
                cmd,
                capture_output=True, text=True, encoding="utf-8", timeout=150,
            )
            break
        except subprocess.TimeoutExpired:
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
    style_tag = parsed.get("style_tag", "其他")
    if style_tag not in STYLE_WHITELIST:
        style_tag = "其他"   # Nit3：白名单外归"其他"

    return {
        "product_name": name,
        "status": "ok",
        "visual_score": visual_score,
        "design_score": design,
        "texture_score": texture,
        "size_score": size_score,
        "has_size_param": has_size,
        "style_tag": style_tag,
    }


def assess_stable(product: dict, *, repeats: int = 3, interval: float = 3.0,
                  threshold: int = 12) -> dict:
    """N 次重复评估取中位数（稳定性优先）。

    为什么需要（2026-10-19 实测）：同一张图连续两次评估，49 件共同商品里 42 件分数不同，
    标准差 2.26，**20% 在 12 分门槛两侧翻转**；对边界件各评 3 次，内部极差均值 3.1 分。
    单次分数不足以判定「合格」，必须用重复评估压噪声。

    口径：
    - `visual_score` = N 次**有效**分数的中位数（失败样本不计入，不补 0）；
    - `design_score` / `texture_score` = 各字段中位数，便于解释差异来源；
    - `style_tag` = 多数票（并列时取最接近中位数分数的那次）；
    - `agreement` = 过线票数 / 有效次数，供上层标注「边界件需复核」；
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
        samples.append(assess_one(product))

    ok = [s for s in samples if s.get("status") == "ok" and s.get("visual_score") is not None]
    if not ok:
        reasons = [s.get("reason") or "未知" for s in samples]
        return {**base, "status": "missing", "reason": "；".join(dict.fromkeys(reasons))[:200],
                "samples": [s.get("status") for s in samples], "repeats": reps,
                "attempts": len(samples)}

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
        "agreement": round(passed / len(ok), 2),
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
