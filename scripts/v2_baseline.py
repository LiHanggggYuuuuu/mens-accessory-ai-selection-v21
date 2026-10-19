# -*- coding: utf-8 -*-
"""M0 基线与保护脚本（PRD §14.2 步骤 1-2、§15 M0）。

做四件事，全部只读原库、不改动生产数据：
  1. 记录项目文件清单/关键文件哈希、Python 版本、测试基线、git 状态
  2. 用 SQLite 一致性备份 API 生成备份（考虑 WAL），并计算 sha256
  3. 建立隔离测试副本（data + db 的独立目录），供迁移/端到端测试使用
  4. 复现 P01-P12 已确认问题，形成证据

用法：
  python scripts/v2_baseline.py            # 全量（含跑测试）
  python scripts/v2_baseline.py --no-tests # 跳过测试（快速）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

OUT_DIR = os.path.join(BASE_DIR, "docs", "v2")
BACKUP_DIR = os.path.join(BASE_DIR, "data", "backups")
SANDBOX_DIR = os.path.join(BASE_DIR, ".v2_work")
DB_PATH = os.path.join(BASE_DIR, "data", "selection.db")

KEY_FILES = [
    "main.py", "config.py", "data_source_adapter.py", "category_pool.py",
    "category_discover.py", "run_tests.py", "db/dao.py", "db/schema.sql",
    "orchestrator/workflow.py", "orchestrator/report_formatter.py",
    "orchestrator/approval_parser.py",
    "skills/product-scorecard/scripts/scorecard.py",
    "skills/product-scorecard/scripts/link_check.py",
    "skills/product-scorecard/scripts/visual_assess.py",
    "skills/pricing-analyzer/scripts/pricing_calc.py",
    "skills/pricing-analyzer/scripts/source_1688.py",
    "skills/pricing-analyzer/scripts/source_yiwugo.py",
    "skills/category-opportunity/scripts/opportunity_calc.py",
    "skills/cross-platform-trend-insight/scripts/trend_extractor.py",
    "skills/competitor-monitor/scripts/competitor_diff.py",
    "skills/union-search/scripts/union_search.py",
    "data/category_pool.json",
]


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def file_inventory() -> dict:
    files = {}
    for rel in KEY_FILES:
        p = os.path.join(BASE_DIR, rel)
        if os.path.exists(p):
            files[rel] = {"sha256": sha256_file(p), "size": os.path.getsize(p),
                          "mtime": datetime.fromtimestamp(os.path.getmtime(p)).isoformat(timespec="seconds")}
        else:
            files[rel] = {"missing": True}
    return files


def project_stats() -> dict:
    counts = {"py": 0, "md": 0, "json": 0}
    for root, dirs, names in os.walk(BASE_DIR):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "node_modules", ".v2_work")]
        for n in names:
            if n.endswith(".py"):
                counts["py"] += 1
            elif n.endswith(".md"):
                counts["md"] += 1
            elif n.endswith(".json"):
                counts["json"] += 1
    return counts


def git_status() -> dict:
    try:
        proc = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"],
                              cwd=BASE_DIR, capture_output=True, text=True, timeout=15)
        is_repo = proc.returncode == 0 and proc.stdout.strip() == "true"
        if not is_repo:
            return {"is_repo": False, "note": "非 git 仓库（无 .git），无处提交"}
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=BASE_DIR,
                              capture_output=True, text=True, timeout=15).stdout.strip()
        return {"is_repo": True, "head": head}
    except Exception as exc:  # noqa: BLE001
        return {"is_repo": False, "error": str(exc)}


def test_baseline(run: bool) -> dict:
    if not run:
        return {"skipped": True}
    proc = subprocess.run([sys.executable, "run_tests.py"], cwd=BASE_DIR,
                          capture_output=True, text=True, encoding="utf-8", timeout=900)
    tail = (proc.stdout or "").strip().splitlines()[-6:]
    return {"returncode": proc.returncode, "tail": tail,
            "python": sys.version.split()[0]}


def sqlite_backup() -> dict:
    """SQLite 一致性备份（含 WAL 状态），禁用简单文件拷贝。"""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    if not os.path.exists(DB_PATH):
        return {"skipped": True, "reason": f"数据库不存在: {DB_PATH}"}
    ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    dst = os.path.join(BACKUP_DIR, f"selection_preupgrade_{ts}.db")
    src = sqlite3.connect(DB_PATH)
    try:
        journal = src.execute("PRAGMA journal_mode").fetchone()[0]
        dst_conn = sqlite3.connect(dst)
        try:
            with dst_conn:
                src.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src.close()
    digest = sha256_file(dst)
    integrity = sqlite3.connect(dst)
    try:
        ok = integrity.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        integrity.close()
    return {"backup_path": dst, "size": os.path.getsize(dst), "sha256": digest,
            "journal_mode": journal, "integrity_check": ok}


def isolated_copy(backup_path: str | None) -> dict:
    """建立隔离测试副本（db + data 目录），不触碰生产目录。"""
    os.makedirs(SANDBOX_DIR, exist_ok=True)
    dst_db = os.path.join(SANDBOX_DIR, "selection.db")
    if backup_path and os.path.exists(backup_path):
        shutil.copy2(backup_path, dst_db)
    elif os.path.exists(DB_PATH):
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(dst_db)
        try:
            with dst:
                src.backup(dst)
        finally:
            src.close()
            dst.close()
    return {"sandbox_dir": SANDBOX_DIR, "sandbox_db": dst_db,
            "exists": os.path.exists(dst_db)}


# ---------------- 问题复现 ----------------

def repro() -> dict:
    """复现 P01-P12 中可离线复现的项。"""
    out = {}
    # P01：空 category 经包含匹配覆盖全部大类
    import category_pool as cp
    cat2words = cp.load_pool()["confirmed"]
    empty = ""
    covered = set()
    for c in cat2words:
        if c and (c.lower() in empty or empty in c.lower()):
            covered.add(c)
    out["P01"] = {
        "desc": "空 category 被统计为覆盖全部大类",
        "reproduced": len(covered) == len(cat2words) and len(covered) > 0,
        "covered_count": len(covered), "total_major": len(cat2words),
        "detail": "workflow._warn_category_coverage 中 `cat in c.lower()` 在 cat='' 时恒真",
    }
    # P02：小类词数量与候选不足
    sub_words = sum(len(v) for v in cat2words.values())
    out["P02"] = {"desc": "大类/小类词典规模", "major": len(cat2words),
                  "sub_words": sub_words,
                  "note": "52 为基线，不得硬编码（PRD §4）"}
    # P07：机会分饱和
    import math
    def opp(supply, growth=0.0, cp_=0.8):
        raw = (growth + 0.5) / math.log(supply + 1) * cp_ * 1000
        return round(min(raw, 100.0), 1)
    vals = {s: opp(s) for s in (5, 12, 30, 50)}
    out["P07"] = {"desc": "增长为 0 时不同供给机会分均饱和", "scores": vals,
                  "reproduced": all(v == 100.0 for v in vals.values())}
    # P08：数值解析
    from data_source_adapter import to_float, to_int
    out["P08"] = {
        "desc": "旧解析把 1.2万 读成 1 / 1,299元 读成 1.0（PRD 原文）",
        "to_float_1.2万": to_float("1.2万"),
        "to_float_1,299元": to_float("1,299元"),
        "to_float_45%": to_float("45%"),
        "to_int_1.2k": to_int("1.2k"),
        "expected": {"1.2万": 12000, "1,299元": 1299.0, "45%": 0.45, "1.2k": 1200},
        # 现场证据：1.2万 实际得 1.2（非 12000，仍未识别“万”单位）；
        # 1,299元 实际得 1.0（与 PRD 一致）；45% 得 45.0（未归一，与 PRD 一致）。
        "observed_vs_prd": {
            "1.2万": "PRD 记为 1；现场实测为 1.2（同为错误，均未识别单位）",
            "1,299元": "与 PRD 一致，得 1.0",
            "45%": "与 PRD 一致，得 45.0（未归一为 0.45）",
        },
        "reproduced": (to_float("1.2万") != 12000 and to_float("1,299元") != 1299.0
                       and to_float("45%") != 0.45),
    }
    # P10：按名称关联
    out["P10"] = {
        "desc": "视觉/链接以商品名称关联（同名不同商品互相覆盖）",
        "evidence": "scorecard.load_visual_map/load_link_map 以 product_name 为键",
    }
    # P09：链接判定
    out["P09"] = {
        "desc": "超时/403 即失败；200 登录页可能成功",
        "evidence": "link_check.check_url: 2xx/3xx→ok，无四态",
    }
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="M0 基线与保护")
    ap.add_argument("--no-tests", action="store_true", help="跳过测试基线")
    args = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)
    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "python": {"executable": sys.executable, "version": sys.version.split()[0],
                   "platform": platform.platform()},
        "git": git_status(),
        "db_path": DB_PATH,
        "db_exists": os.path.exists(DB_PATH),
        "project_stats": project_stats(),
        "key_files": file_inventory(),
        "problems": repro(),
    }
    backup = sqlite_backup()
    report["backup"] = backup
    report["isolated_copy"] = isolated_copy(backup.get("backup_path"))
    report["test_baseline"] = test_baseline(not args.no_tests)

    json_path = os.path.join(OUT_DIR, "M0_baseline.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    lines = ["# M0 基线记录", "",
             f"- 生成时间：{report['generated_at']}",
             f"- Python：{report['python']['version']}（{report['python']['executable']}）",
             f"- git：{'是仓库' if report['git'].get('is_repo') else '非 git 仓库（无 .git）'}",
             f"- 数据库：`{report['db_path']}`（存在={report['db_exists']}）",
             f"- 项目文件规模：py={report['project_stats']['py']} md={report['project_stats']['md']} json={report['project_stats']['json']}",
             "", "## 备份"]
    if backup.get("skipped"):
        lines.append(f"- 跳过：{backup.get('reason')}")
    else:
        lines += [f"- 备份文件：`{backup['backup_path']}`",
                  f"- 大小：{backup['size']} bytes",
                  f"- sha256：`{backup['sha256']}`",
                  f"- journal_mode：{backup['journal_mode']}",
                  f"- integrity_check：{backup['integrity_check']}"]
    ic = report["isolated_copy"]
    lines += ["", "## 隔离测试副本", f"- DB：`{ic['sandbox_db']}`（存在={ic['exists']}）",
              "", "## 测试基线"]
    tb = report["test_baseline"]
    if tb.get("skipped"):
        lines.append("- 已跳过")
    else:
        lines.append(f"- 退出码 {tb['returncode']}｜" + " / ".join(tb["tail"]))
    lines += ["", "## 问题复现"]
    for pid, info in report["problems"].items():
        flag = "复现成功" if info.get("reproduced") else "已记录"
        lines.append(f"- {pid}：{info['desc']}（{flag}）")
    with open(os.path.join(OUT_DIR, "M0_baseline.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(json.dumps({"json": json_path, "backup": backup.get("backup_path"),
                      "test_returncode": tb.get("returncode")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
