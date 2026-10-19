"""
tests 包初始化 —— 审查师建议落实：将 ResourceWarning 严格模式固化进测试本身。

无论用任何方式运行测试（python -m unittest discover、run_tests.py、
IDE 测试运行器等），import 本包时都会强制把 ResourceWarning 提升为错误，
防止"连接泄漏/资源未关闭"类问题回归而不自知。

注意：warnings.filterwarnings 在解释器级 -W 参数之后执行，会覆盖同类别设置，
因此此处设置与命令行 `-W error::ResourceWarning` 效果一致且更彻底。
"""
import warnings

warnings.filterwarnings("error", category=ResourceWarning)
