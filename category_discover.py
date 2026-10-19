"""
品类发现（category_discover）— 2026-08-21 自上而下搜索方案
===========================================================
替代旧"拿品类池小类词逐个搜"的验证式搜索。新流程（店主确认）：
  1. 搜索大类方向词（config.CATEGORY_DIRECTIONS，多词+翻页）拿真实商品标题样本
     —— 本脚本输出方向词清单 + 标题样本落盘位置，供 Agent 搜索
  2. Agent 用 cn-ecommerce-search 搜方向词 → 真实标题写入
     data/input/category-discovery/raw_titles.json
  3. LLM（大模型）从标题中提取品类词：命中常规池 → 保留；未命中 → 新品类候选
     —— 提取结果写入 pending_categories.json（带供给数，待店主过目）
     —— 2026-08-23 升级：真·LLM 提取（调用 DeepSeek API，正式 system prompt，
        不再依赖 Agent 临场提取；见 _LLM_SYSTEM_PROMPT）
  4. 店主过目后回复「纳入 A,B」→ 本脚本直接纳入常规池（cp.confirm）
     —— 店主过目是硬性环节：未过目不写入（2026-08-21 店主决策：不做双层确认）

用法：
  python category_discover.py directions              # 输出方向词清单（供 Agent 搜索）
  python category_discover.py assemble --titles <json>  # 从标题样本生成候选品类草稿文件
  python category_discover.py extract                 # 【2026-08-23】真·LLM 提取新品类词
  python category_discover.py stage <words.json>      # 展示待确认候选品类（店主过目）
  python category_discover.py commit --items "A,B"    # 店主确认 → 直接纳入常规池
  python category_discover.py discard --items "A,B"   # 店主否决 → 丢弃（不拉黑，仅不采纳）

数据流：
  data/input/category-discovery/
    raw_titles.json          搜索标题样本（Agent 写入）
    pending_categories.json  待店主过目的候选品类（LLM 提取 + 供给数）
"""
import argparse
import json
import os
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import category_pool as cp  # noqa: E402
from config import CATEGORY_DIRECTIONS, CATEGORY_DISCOVER_MIN_SUPPLY  # noqa: E402

DISCOVERY_DIR = os.path.join(BASE_DIR, "data", "input", "category-discovery")
RAW_TITLES = os.path.join(DISCOVERY_DIR, "raw_titles.json")
PENDING_FILE = os.path.join(DISCOVERY_DIR, "pending_categories.json")


def _ensure_dir():
    os.makedirs(DISCOVERY_DIR, exist_ok=True)


# =====================================================================
# 真·LLM 品类提取（2026-08-23 升级：调用 DeepSeek API，正式提示词工程）
# 按 GitHub 提示词工程规范四层结构设计（harnalashok/LLMs system-message 框架 +
# NeoLabHQ instruction hierarchy + 确定性参数）：身份角色 / 行为规则 / 输出格式 /
# 上下文约束，附 few-shot 示例；temperature=0 保证提取确定性。
# =====================================================================

_LLM_SYSTEM_PROMPT = """你是一位资深的男士配饰电商选品分析师（Buying Analyst），
专门服务 20-30 岁年轻男性客群的配饰供应链选品。你的任务是从真实的电商商品标题中，
归纳出"可作为独立品类词"的细分品类，供后续货源搜索与比价使用。

【行业背景】
- 目标客群：20-30 岁年轻男性，重视设计感与质感
- 风格主线：嘻哈街头、银饰质感、小众设计
- 品类覆盖：按身体部位分 10 大类（头饰/耳饰/颈饰/腕饰/指饰/腰饰/脚部/
  服饰小物/挂饰/颈巾方巾），每大类下有多个具体单品词
- 禁止品类（黑名单）：香水

【你的任务】
给定一批真实商品标题（来自电商搜索），从标题中提取"常规池之外"的新品类词。
这些词必须是：
1. 标题中真实出现、能独立成为搜索关键词的具体单品（不是风格描述词、
   不是材质词、不是修饰语）
2. 适合 20-30 岁男性、有市场供给潜力的细分品类
3. 与常规池已有品类不重复（常规池会提供给你）

【判断规则】
- 命中常规池的词 → 不提取（已有，无需重复）
- 未命中的具体单品词 → 提取为新品类候选
- 排除：风格词（嘻哈/街头/朋克）、材质词（钛钢/纯银/合金）、
  修饰语（小众/高级感/新款）、泛词（配饰/饰品）
- 每个候选必须给出：word（品类词）、reason（从哪些标题归纳、为什么值得做）
- supply_count 由调用方另行实测，本阶段填 0

【输出格式】
只输出 JSON，格式如下（不要输出任何其他文字）：
{"new_candidates": [{"word": "品类词", "reason": "归纳依据"}]}
若没有新品类候选，输出 {"new_candidates": []}

【示例】
输入标题：
- 嘻哈痞帅毛衣链 高街男款小众高级设计感男士项链
- 新款四肢可动小熊项链 男潮流配饰 嘻哈朋克风毛衣链
常规池：项链、吊坠、毛衣链、choker
正确输出：
{"new_candidates": [{"word": "小熊项链", "reason": "四肢可动小熊项链为独立潮品，标题多次出现"}]}
错误示范（不要这样）：
- 提取"嘻哈"（风格词，排除）
- 提取"钛钢"（材质词，排除）
- 提取"项链"（常规池已有，排除）"""


def _load_deepseek_config() -> tuple:
    """加载 DeepSeek API 配置（key 优先从项目 .env 读取，兼容并行项目位置）"""
    api_key = os.environ.get("DEEPSEEK_API_KEY", "")
    base_url = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
    if not api_key:
        # 尝试从项目 .env 读取（兼容工作区根目录与并行项目路径）
        candidates = [
            os.path.join(BASE_DIR, ".env"),
            os.path.join(os.path.dirname(BASE_DIR), "抖音视频内容产出", "backend", ".env"),
        ]
        for env_path in candidates:
            if env_path and os.path.exists(env_path):
                try:
                    with open(env_path, "r", encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if line.startswith("DEEPSEEK_API_KEY="):
                                api_key = line.split("=", 1)[1].strip()
                            elif line.startswith("DEEPSEEK_BASE_URL="):
                                base_url = line.split("=", 1)[1].strip()
                            elif line.startswith("DEEPSEEK_MODEL="):
                                model = line.split("=", 1)[1].strip()
                except OSError:
                    continue
                if api_key:
                    break
    return api_key, base_url, model


def _call_deepseek(system_prompt: str, user_content: str,
                   temperature: float = 0.0, timeout: int = 90) -> str:
    """调用 DeepSeek Chat Completions（OpenAI 兼容接口），返回回复文本"""
    import requests
    api_key, base_url, model = _load_deepseek_config()
    if not api_key:
        raise RuntimeError(
            "DEEPSEEK_API_KEY 未配置——请设置环境变量或在项目 .env 中提供")
    resp = requests.post(
        f"{base_url}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}",
                 "Content-Type": "application/json"},
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        },
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"DeepSeek API 调用失败 HTTP {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError):
        raise RuntimeError(f"DeepSeek 返回结构异常: {str(data)[:300]}")


def cmd_extract(args):
    """【2026-08-23 真·LLM 提取】读 raw_titles → DeepSeek 提取新品类词 →
    合并 assemble 的常规池命中 → 写入 pending_categories.json"""
    _ensure_dir()
    if not os.path.exists(RAW_TITLES):
        print(json.dumps({"status": "ERROR",
                          "message": f"未找到标题样本: {RAW_TITLES}（先让 Agent 搜索方向词写入）"},
                         ensure_ascii=False))
        return 1
    with open(RAW_TITLES, "r", encoding="utf-8") as f:
        payload = json.load(f)
    titles = payload.get("data", []) if isinstance(payload, dict) else payload
    title_texts = [t.get("title", "") for t in titles if isinstance(t, dict)]
    if not title_texts:
        print(json.dumps({"status": "ERROR", "message": "raw_titles.json 无有效标题"},
                         ensure_ascii=False))
        return 1
    # 常规池命中（assemble 已做，此处直接读 pending 中已有的 matched_confirmed）
    confirmed = cp.confirmed_set()
    hit = sorted({w for w in confirmed
                  if any(w and w.lower() in (t or "").lower() for t in title_texts)})
    # 构造 user 消息：标题样本 + 常规池清单
    user_content = json.dumps({
        "titles": title_texts,
        "confirmed_categories": sorted(confirmed),
        "task": "从标题中提取常规池之外的新品类词，输出 JSON",
    }, ensure_ascii=False)
    try:
        raw_out = _call_deepseek(_LLM_SYSTEM_PROMPT, user_content)
        # 解析 JSON（兼容带前后缀输出）
        text = raw_out.strip()
        start, end = text.find("{"), text.rfind("}")
        parsed = json.loads(text[start:end + 1]) if start >= 0 else json.loads(text)
        cands = parsed.get("new_candidates") or []
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"status": "ERROR", "message": f"LLM 提取失败: {e}"},
                         ensure_ascii=False))
        return 1
    # 过滤：排除常规池已有词 + 黑名单 + 空词
    blocked = set(cp.load_pool().get("blocked") or [])
    filtered = []
    for c in cands:
        if not isinstance(c, dict):
            continue
        w = (c.get("word") or "").strip()
        if not w or w in confirmed or w in blocked:
            continue
        filtered.append({"word": w,
                         "supply_count": 0,  # 由调用方实测供给后回填
                         "reason": c.get("reason", "")[:200]})
    pending = {
        "_generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "_status": "PENDING_REVIEW",
        "_min_supply": CATEGORY_DISCOVER_MIN_SUPPLY,
        "_extracted_by": "deepseek-llm",
        "raw_title_count": len(title_texts),
        "matched_confirmed": hit,
        "new_candidates": filtered,
        "note": f"LLM 提取完成（{len(filtered)} 个新候选）。"
                f"Agent 需用 search_products 实测每个候选的供给数（≥{CATEGORY_DISCOVER_MIN_SUPPLY} 才保留），"
                f"回填 supply_count 后运行 stage 展示给店主过目",
    }
    with open(PENDING_FILE, "w", encoding="utf-8") as f:
        json.dump(pending, f, ensure_ascii=False, indent=2)
    print(json.dumps({"status": "OK", "matched_confirmed": hit,
                      "new_candidates": filtered,
                      "pending_file": PENDING_FILE,
                      "next": "Agent 实测供给数回填 supply_count 后运行 stage"},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_directions(args):
    """输出方向词清单（Agent 据此搜索大类）"""
    print(json.dumps({
        "directions": CATEGORY_DIRECTIONS,
        "pages_per_direction": 3,
        "note": "对每个方向词用 search_products 搜 taobao/xhs，翻 3 页，"
                "把真实商品标题汇总写入 raw_titles.json",
        "raw_titles_path": RAW_TITLES,
    }, ensure_ascii=False, indent=2))


def cmd_assemble(args):
    """从标题样本生成候选品类草稿：先匹配常规池，未命中的列出来待 LLM 分类。
    实际品类词提取由大模型完成（Agent 读取 raw_titles 后 LLM 提取），
    本脚本只做常规池匹配标注与落盘框架。"""
    _ensure_dir()
    titles_path = args.titles or RAW_TITLES
    if not os.path.exists(titles_path):
        print(json.dumps({"status": "ERROR", "message":
                          f"未找到标题样本: {titles_path}（先让 Agent 搜索方向词写入）"},
                         ensure_ascii=False))
        return 1
    with open(titles_path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    titles = payload.get("data", []) if isinstance(payload, dict) else payload
    # 匹配常规池：标题中命中的品类词
    confirmed = cp.confirmed_set()
    hit = sorted({w for w in confirmed
                  if any(w and w.lower() in (t.get("title") or "").lower()
                         for t in titles if isinstance(t, dict))})
    pending = {
        "_generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "_status": "PENDING_REVIEW",  # 待店主过目
        "_min_supply": CATEGORY_DISCOVER_MIN_SUPPLY,
        "raw_title_count": len(titles),
        "matched_confirmed": hit,
        # LLM 从标题中提取的新品类词（Agent 填写，带供给数）
        "new_candidates": [],
        "note": "请 Agent 读取 raw_titles 用大模型提取常规池之外的新品类词，"
                "填充 new_candidates（[{word, supply_count, reason}]），"
                "供给≥5 才保留，然后展示给店主过目（stage）",
    }
    with open(PENDING_FILE, "w", encoding="utf-8") as f:
        json.dump(pending, f, ensure_ascii=False, indent=2)
    print(json.dumps({"status": "OK", "matched_confirmed": hit,
                      "pending_file": PENDING_FILE,
                      "next": "Agent 用 LLM 提取 new_candidates 后运行 stage"},
                     ensure_ascii=False))
    return 0


def cmd_stage(args):
    """展示待确认候选品类（店主过目环节，2026-08-23：附代表商品链接供判断）"""
    if not os.path.exists(PENDING_FILE):
        print(json.dumps({"status": "ERROR", "message": "无待确认文件，先运行 assemble"},
                         ensure_ascii=False))
        return 1
    with open(PENDING_FILE, "r", encoding="utf-8") as f:
        pending = json.load(f)
    cands = [c for c in pending.get("new_candidates", [])
             if isinstance(c, dict) and c.get("word")]
    # 2026-08-23：候选带 evidence 时附代表商品链接，店主可点开实物判断
    for c in cands:
        ev = c.get("evidence") or {}
        if ev.get("url"):
            c["_link"] = ev["url"]
            c["_link_label"] = f"{ev.get('title', '')[:30]}" if ev.get("title") else "代表商品"
    print(json.dumps({
        "status": "OK",
        "status_note": pending.get("_status"),
        "matched_confirmed": pending.get("matched_confirmed", []),
        "new_candidates": cands,
        "action": "店主过目后回复「纳入 A,B」直接进常规池（一次确认到位），或「丢弃 C」不采纳",
        "commit_command": "python category_discover.py commit --items \"A,B\"",
    }, ensure_ascii=False, indent=2))
    return 0


def _load_pending() -> dict:
    """读取待确认文件；不存在返回空结构"""
    if not os.path.exists(PENDING_FILE):
        return {"_status": None, "new_candidates": []}
    try:
        with open(PENDING_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"_status": None, "new_candidates": []}


def _pending_words(pending: dict) -> dict:
    """待确认列表 → {word: candidate_dict}"""
    return {c.get("word"): c for c in pending.get("new_candidates", [])
            if isinstance(c, dict) and c.get("word")}


def cmd_commit(args):
    """店主确认 → 直接纳入常规池（cp.confirm）。
    2026-08-21 简化（店主决策：不做双层确认）：店主「纳入 A,B」= 一次确认到位，
    供给验证通过的词直接进常规池（confirmed），成为下轮搜索种子词；
    候选池（candidate）只留给「数据发现了但店主还没表态」的词。
    审查 P1（8/21）：commit 前强制校验 items ⊆ 待确认列表（new_candidates），
    未过目的词拒绝写入——「店主过目」从流程约定升级为代码强制。
    审查 P3（8/21）：同时校验 supply_count ≥ CATEGORY_DISCOVER_MIN_SUPPLY。"""
    items = [x.strip() for x in args.items.split(",") if x.strip()]
    if not items:
        print(json.dumps({"status": "ERROR", "message": "请提供 --items \"A,B\""},
                         ensure_ascii=False))
        return 1
    pending = _load_pending()
    pending_map = _pending_words(pending)
    if not pending_map:
        print(json.dumps({"status": "ERROR",
                          "message": "待确认列表为空——请先运行 assemble 生成候选草稿、"
                                     "由 LLM 提取 new_candidates，再 stage 过目后 commit。",
                          "hint": "python category_discover.py assemble && stage"},
                         ensure_ascii=False))
        return 1
    # P1：逐词校验是否在待确认列表
    not_pending = [it for it in items if it not in pending_map]
    if not_pending:
        print(json.dumps({"status": "ERROR",
                          "message": f"以下品类不在待确认列表，拒绝写入（须先 stage 过目）: "
                                     f"{', '.join(not_pending)}",
                          "pending_words": list(pending_map.keys())},
                         ensure_ascii=False))
        return 1
    # P3：供给数校验（LLM 填的 supply_count 必须 ≥ 硬门槛，防编造）
    low_supply = [it for it in items
                  if (pending_map[it].get("supply_count") or 0) < CATEGORY_DISCOVER_MIN_SUPPLY]
    if low_supply:
        print(json.dumps({"status": "ERROR",
                          "message": f"以下品类供给数 < {CATEGORY_DISCOVER_MIN_SUPPLY}，"
                                     f"拒绝写入（硬门槛）: {', '.join(low_supply)}",
                          "min_supply": CATEGORY_DISCOVER_MIN_SUPPLY},
                         ensure_ascii=False))
        return 1
    result = cp.confirm(items)  # 2026-08-21 简化：直接进常规池（一次确认到位）
    # 同步移除 pending 中已采纳的词
    if os.path.exists(PENDING_FILE):
        try:
            with open(PENDING_FILE, "r", encoding="utf-8") as f:
                pending = json.load(f)
            pending["new_candidates"] = [
                c for c in pending.get("new_candidates", [])
                if not (isinstance(c, dict) and c.get("word") in result)]
            with open(PENDING_FILE, "w", encoding="utf-8") as f:
                json.dump(pending, f, ensure_ascii=False, indent=2)
        except (OSError, json.JSONDecodeError):
            pass
    print(json.dumps({**result, "status": "OK",
                      "note": "已直接纳入常规池，下轮选品即作为搜索种子词"},
                     ensure_ascii=False))
    return 0


def cmd_discard(args):
    """店主否决 → 从 pending 移除（不写入候选池，也不拉黑）。
    审查 P5（8/21）：移除时写 _discarded 留痕，防止下轮 LLM 重复提取、店主重复否决。"""
    items = [x.strip() for x in args.items.split(",") if x.strip()]
    if not items:
        print(json.dumps({"status": "ERROR", "message": "请提供 --items \"A,B\""},
                         ensure_ascii=False))
        return 1
    if os.path.exists(PENDING_FILE):
        with open(PENDING_FILE, "r", encoding="utf-8") as f:
            pending = json.load(f)
        before = len(pending.get("new_candidates", []))
        discarded_cands = [c for c in pending.get("new_candidates", [])
                           if isinstance(c, dict) and c.get("word") in items]
        pending["new_candidates"] = [
            c for c in pending.get("new_candidates", [])
            if not (isinstance(c, dict) and c.get("word") in items)]
        # P5：留痕否决历史（word + reason + 时间），下轮提取时避开
        pending.setdefault("_discarded", [])
        for c in discarded_cands:
            pending["_discarded"].append({
                "word": c.get("word"),
                "reason": c.get("reason", ""),
                "discarded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
        with open(PENDING_FILE, "w", encoding="utf-8") as f:
            json.dump(pending, f, ensure_ascii=False, indent=2)
        print(json.dumps({"status": "OK", "discarded": items,
                          "remaining": len(pending.get("new_candidates", [])),
                          "removed": before - len(pending.get("new_candidates", []))},
                         ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser(description="品类发现（自上而下搜索，店主过目方案）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("directions", help="输出方向词清单")
    p_as = sub.add_parser("assemble", help="从标题样本生成候选草稿")
    p_as.add_argument("--titles", default=None, help="标题样本 JSON 路径")
    sub.add_parser("extract", help="【2026-08-23】真·LLM 提取新品类词（DeepSeek API）")
    sub.add_parser("stage", help="展示待确认候选品类（店主过目）")
    p_cm = sub.add_parser("commit", help="店主确认 → 写入候选池")
    p_cm.add_argument("--items", required=True, help="逗号分隔，如 A,B")
    p_ds = sub.add_parser("discard", help="店主否决 → 丢弃")
    p_ds.add_argument("--items", required=True, help="逗号分隔，如 C")
    args = ap.parse_args()
    handler = {
        "directions": cmd_directions,
        "assemble": cmd_assemble,
        "extract": cmd_extract,
        "stage": cmd_stage,
        "commit": cmd_commit,
        "discard": cmd_discard,
    }[args.cmd]
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
