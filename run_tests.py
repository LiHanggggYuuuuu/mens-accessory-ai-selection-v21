"""
选品系统测试入口（审查师建议：ResourceWarning 严格模式已固化进 tests/__init__.py，
本入口仅为方便一键运行；直接跑 unittest 同样严格）

用法：
    python run_tests.py          # 运行全部单元测试（ResourceWarning 严格模式）
    python run_tests.py -v       # 详细输出
"""
import os
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def main():
    verbose = "-v" in sys.argv[1:]
    cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests"]
    if verbose:
        cmd.append("-v")
    proc = subprocess.run(cmd, cwd=BASE_DIR)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
