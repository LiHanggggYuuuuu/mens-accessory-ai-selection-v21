# -*- coding: utf-8 -*-
"""建立可回滚副本（修复方案 §8 任务 1）。

产出：data/backups/<TAG>/
  code/            源码与配置（v2/ scripts/ tests/ docs/ orchestrator/ skills/ main.py config.py run_tests.py）
  selection.db     SQLite 一致性备份（用 backup API，不是文件拷贝，避免写入中撕裂）
  MANIFEST.json    文件哈希、行数、数据库表计数、时间点、说明

用法：
  python scripts/backup_before_fix.py --tag PRE_FIX_20261019
  python scripts/backup_before_fix.py --tag X --db-only
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CODE_PATHS = ["v2", "scripts", "tests", "docs", "orchestrator", "skills"]
CODE_FILES = ["main.py", "config.py", "config_snapshot.json", "run_tests.py", "requirements.txt"]
DB = os.path.join(BASE, "data", "selection.db")


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_db(dst: str) -> dict:
    """SQLite 在线一致备份（WAL 下也能拿到一致快照）。"""
    src = sqlite3.connect(DB)
    try:
        out = sqlite3.connect(dst)
        try:
            src.backup(out)
            out.commit()
            tables = [r[0] for r in out.execute(
                "select name from sqlite_master where type='table' order by name")]
            counts = {}
            for t in tables:
                try:
                    counts[t] = out.execute(f'select count(*) from "{t}"').fetchone()[0]
                except sqlite3.Error:
                    counts[t] = None
        finally:
            out.close()
    finally:
        src.close()
    return {"tables": len(counts), "rows": counts,
            "size_bytes": os.path.getsize(dst), "sha256": sha256(dst)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--db-only", action="store_true")
    a = ap.parse_args()

    root = os.path.join(BASE, "data", "backups", a.tag)
    os.makedirs(root, exist_ok=True)
    t0 = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    files: dict = {}
    if not a.db_only:
        code_root = os.path.join(root, "code")
        if os.path.isdir(code_root):
            shutil.rmtree(code_root)
        os.makedirs(code_root)
        for name in CODE_PATHS:
            src = os.path.join(BASE, name)
            if os.path.isdir(src):
                shutil.copytree(src, os.path.join(code_root, name),
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for name in CODE_FILES:
            src = os.path.join(BASE, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(code_root, name))
        for dirpath, _dirnames, filenames in os.walk(code_root):
            for fn in filenames:
                p = os.path.join(dirpath, fn)
                rel = os.path.relpath(p, code_root).replace("\\", "/")
                files[rel] = {"sha256": sha256(p), "size": os.path.getsize(p)}

    db_name = "selection.db"
    db_dst = os.path.join(root, db_name)
    if os.path.exists(db_dst):
        os.remove(db_dst)
    db_info = copy_db(db_dst) if os.path.isfile(DB) else {"error": "selection.db 不存在"}

    manifest = {
        "tag": a.tag, "created_at": t0, "db_only": a.db_only,
        "modes": "code+db" if not a.db_only else "db",
        "base_dir": BASE, "code_files": len(files), "code_bytes": sum(
            v["size"] for v in files.values()),
        "files": files,
        "database": db_info,
        "restore_howto": [
            "代码回滚：把 code/ 下的目录与文件覆盖回项目根目录（同名覆盖）",
            "数据库回滚：先停止任何写入进程，再把 selection.db 覆盖回 data/selection.db",
            "回滚前建议再跑一次本脚本做一次 PRE_RESTORE 备份",
        ],
    }
    with open(os.path.join(root, "MANIFEST.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    print(json.dumps({
        "backup_dir": root, "created_at": t0,
        "code_files": len(files), "code_mb": round(manifest["code_bytes"] / 1048576, 2),
        "db_mb": round(db_info.get("size_bytes", 0) / 1048576, 2),
        "db_tables": db_info.get("tables"),
        "db_sha256": db_info.get("sha256"),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
