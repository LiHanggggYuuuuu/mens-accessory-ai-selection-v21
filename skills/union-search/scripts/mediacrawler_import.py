"""
mediacrawler_import: 把 MediaCrawler 采集输出 → 选品系统"内容热度/口碑"证据 JSON

定位：MediaCrawler（github.com/NanmiCoder/MediaCrawler）抓取小红书/抖音等平台的
品类讨论（笔记/视频+评论），产出的是**内容数据**（点赞/评论/收藏/评论文本）。
本脚本把采集 CSV 聚合为"某品类的内容热度 + 口碑信号"证据，供 Agent 在会话内
读取后写入 real_products 的 video_count（内容分）与 positive_rate/negative_signals
（口碑分）——不自动写入，避免伪造链路，只做"证据供给"。

用法（先按 MediaCrawler README 完成部署 + 扫码登录 + 采集）：
    uv run main.py --platform xhs --lt qrcode --type search   # 关键词在 config 配置
    python skills/union-search/scripts/mediacrawler_import.py \
        --source D:/WorkBuddy/mediacrawler/data/xhs_搜索_古巴链_20260831.csv \
        --platform xhs --keyword 古巴链 \
        --output data/input/union-search/mediacrawler_古巴链.json

输出字段：
    {
      "keyword": "古巴链", "platform": "小红书",
      "total_items": N,                    # 采到多少条内容
      "avg_likes": 123, "avg_comments": 45, "avg_collects": 80,  # 平均互动（内容热度）
      "top_titles": [ ...高赞前5标题... ],  # 选题参考（Agent 可据此判断品类热度）
      "comment_samples": [ ...评论抽样(最多30条)... ],  # 供 Agent 情感判断 → 口碑
      "hint": "已抽样 N 条评论，请用大模型情感判断生成 positive_rate/negative_signals"
    }
"""
import argparse
import csv
import json
import os
import sys

# MediaCrawler 各平台输出列名（store/*/__init__.py 字段）映射到统一语义
FIELD_MAPS = {
    "xhs":     {"likes": "like_count", "comments": "comment_count", "collects": "collect_count",
                "title": "title", "desc": "desc", "comment": "content"},
    "douyin":  {"likes": "liked_count", "comments": "comment_count", "collects": "collected_count",
                "title": "title", "desc": "desc", "comment": "content"},
    "kuaishou": {"likes": "liked_count", "comments": "comment_count", "collects": "collected_count",
                 "title": "title", "desc": "caption", "comment": "content"},
    "bilibili": {"likes": "like_count", "comments": "comment_count", "collects": "favorite_count",
                 "title": "title", "desc": "desc", "comment": "content"},
}
PLATFORM_NAMES = {"xhs": "小红书", "douyin": "抖音", "kuaishou": "快手", "bilibili": "B站"}


def _num(row: dict, *names) -> int:
    for n in names:
        v = row.get(n)
        if v is not None and str(v).strip() not in ("", "0"):
            try:
                return int(float(str(v).replace(",", "")))
            except (TypeError, ValueError):
                continue
    return 0


def load_items(source: str, platform: str) -> list:
    """读 MediaCrawler 输出（CSV 或 JSON），返回 dict 列表"""
    ext = os.path.splitext(source)[1].lower()
    if ext == ".csv":
        with open(source, "r", encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))
    with open(source, "r", encoding="utf-8") as f:
        data = json.load(f)
        return data if isinstance(data, list) else data.get("data", [])


def build_signal(items: list, platform: str, keyword: str) -> dict:
    fm = FIELD_MAPS.get(platform, FIELD_MAPS["xhs"])
    rows = []
    for it in items:
        r = {k: (it.get(v) or "") for k, v in fm.items()}
        r["likes"] = _num(it, fm["likes"])
        r["comments"] = _num(it, fm["comments"])
        r["collects"] = _num(it, fm["collects"])
        rows.append(r)
    if not rows:
        return {"keyword": keyword, "platform": PLATFORM_NAMES.get(platform, platform),
                "total_items": 0, "avg_likes": 0, "avg_comments": 0, "avg_collects": 0,
                "top_titles": [], "comment_samples": [], "hint": "无采集数据"}
    n = len(rows)
    avg = lambda k: sum(r[k] for r in rows) / n  # noqa: E731
    top = sorted(rows, key=lambda r: r["likes"], reverse=True)[:5]
    # 评论抽样：取高赞内容的评论（当前为内容列表本身的 title/desc 兜底；
    # 若采集了评论文件，可把 --source 换成评论 CSV 以获得真实评论文本）
    samples = [str(r["title"] or r["desc"]).strip() for r in top
               if str(r["title"] or r["desc"]).strip()][:30]
    return {
        "keyword": keyword,
        "platform": PLATFORM_NAMES.get(platform, platform),
        "total_items": n,
        "avg_likes": round(avg("likes"), 1),
        "avg_comments": round(avg("comments"), 1),
        "avg_collects": round(avg("collects"), 1),
        "top_titles": [str(r["title"]).strip() for r in top if str(r["title"]).strip()],
        "comment_samples": samples,
        "hint": (f"{PLATFORM_NAMES.get(platform, platform)}「{keyword}」共 {n} 条内容，"
                 f"平均赞 {avg('likes'):.0f}/评 {avg('comments'):.0f}。"
                 f"请用大模型对 comment_samples 做情感判断 → positive_rate/negative_signals；"
                 f"avg_comments 可作为 video_count 参考（内容分）。"),
    }


def main():
    ap = argparse.ArgumentParser(description="MediaCrawler 采集 → 内容/口碑证据 JSON")
    ap.add_argument("--source", required=True, help="MediaCrawler 输出 CSV/JSON 路径")
    ap.add_argument("--platform", required=True, choices=["xhs", "douyin", "kuaishou", "bilibili"])
    ap.add_argument("--keyword", required=True)
    ap.add_argument("--output", default=None)
    args = ap.parse_args()

    try:
        items = load_items(args.source, args.platform)
    except FileNotFoundError:
        print(f"❌ 找不到采集文件: {args.source}\n   请先按 MediaCrawler README 部署并采集（扫码登录）")
        return 1
    signal = build_signal(items, args.platform, args.keyword)
    if args.output:
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(signal, f, ensure_ascii=False, indent=2)
        print(f"✅ 证据已写入: {args.output}")
    print(json.dumps(signal, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
