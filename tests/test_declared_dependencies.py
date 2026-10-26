# -*- coding: utf-8 -*-
"""依赖声明守卫：源码里用到的第三方包，必须和 ``requirements.txt`` 完全对应。

背景（2026-10-26）
------------------
义乌购通道依赖 ``requests``，但项目里**没有任何依赖声明文件**，
而文档写的是「Python 3.13，零第三方依赖」。实测换一个没装 requests 的解释器，
``v2.yiwugo.search`` 直接抛 ``[NETWORK_ERROR] 需要 requests 库`` —— 整条采集
通道不可用，而这件事在仓库里查不到任何交代。

这三条断言钉的是「声明 ⇄ 实现」双向一致：

* 声明文件存在；
* **源码 import 了的第三方 → 必须声明**（防「又加了一个依赖没写下来」）；
* **声明的包 → 源码里真的有用到**（防「声明了没用的东西」或拼错包名）。

两个方向都成立，才叫对得上。只钉一边的话，多写的和少写的都会漏过去。
"""
from __future__ import annotations

import ast
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQ = os.path.join(BASE, "requirements.txt")

#: 不参与扫描的目录：外部依赖、发布快照、被 gitignore 的临时产物
SKIP_DIRS = {
    ".git", "__pycache__", "external", "github_release",
    ".v2_work", ".run_tmp", "node_modules", ".venv", "venv",
}


def declared() -> set[str]:
    """requirements.txt 里声明的包名（小写，去掉版本约束）。"""
    names: set[str] = set()
    with open(REQ, encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            for sep in ("==", ">=", "<=", "~=", "!=", ">", "<", "["):
                line = line.split(sep, 1)[0]
            line = line.strip()
            if line:
                names.add(line.lower())
    return names


def _py_files() -> list[str]:
    files: list[str] = []
    for root, dirs, names in os.walk(BASE):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        files.extend(os.path.join(root, n) for n in names if n.endswith(".py"))
    return files


def _local_names() -> set[str]:
    """项目自己的模块名。

    两类都要算进来，否则会被误判成第三方：
    * 顶层 ``.py`` 文件（``main.py`` → ``main``）；
    * **含 .py 的目录**（``db/``、``orchestrator/``、``scripts/`` 都没有
      ``__init__.py``，是隐式命名空间包，只靠 ``__init__.py`` 判会漏）。
    """
    names = {os.path.basename(p)[:-3] for p in _py_files()}
    for root, dirs, files in os.walk(BASE):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        if any(f.endswith(".py") for f in files):
            names.add(os.path.basename(root))
    return names


def imported() -> dict[str, str]:
    """源码里 import 的非标准库模块 → 首次出现位置（相对路径）。"""
    std = set(sys.stdlib_module_names)
    local = _local_names()
    found: dict[str, str] = {}
    for path in _py_files():
        try:
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue                      # 解析不了的文件不属于本守卫的管辖
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif (isinstance(node, ast.ImportFrom) and node.level == 0
                  and node.module):
                mods = [node.module.split(".")[0]]
            else:
                continue
            for mod in mods:
                if mod in std or mod in local:
                    continue
                found.setdefault(mod, os.path.relpath(path, BASE))
    return found


class DeclaredDependencies(unittest.TestCase):
    def test_声明文件存在(self):
        self.assertTrue(os.path.isfile(REQ),
                        "缺少 requirements.txt：外部依赖无处可查")

    def test_源码用到的第三方都声明了(self):
        used = imported()
        self.assertTrue(used, "一个第三方 import 都没扫到，守卫本身可能失效")
        missing = {m: p for m, p in used.items() if m.lower() not in declared()}
        self.assertEqual(
            missing, {},
            f"这些第三方包被 import 但没在 requirements.txt 声明：{missing}")

    def test_声明的包确实被用到(self):
        unused = {n for n in declared() if n not in {m.lower() for m in imported()}}
        self.assertEqual(
            unused, set(),
            f"requirements.txt 声明了但源码里没 import：{unused}"
            "（开发期依赖请另建 requirements-dev.txt，别混进运行时依赖）")


if __name__ == "__main__":
    unittest.main()
