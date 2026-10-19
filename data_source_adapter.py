"""
数据源适配器 - 男士配饰 AI 选品系统

设计原则（PRD 8.2 容错性）：
- 数据获取与算法分析严格分离：Agent 层调用真实 MCP 连接器
  (cn-ecommerce-search / 1688 官方 / 义乌购 / WebSearch)，
  将真实结果写入 data/input/{skill_name}/ 目录下的 JSON 文件；
  各 Skill 的算法脚本只负责读取并分析这些数据。
- 连接器不可用或数据缺失时：返回 DATA_MISSING（绝不造假数据），
  由编排层跳过该 Skill 并在推送清单中标注"数据缺失"。

数据信封格式：
    DataResult {
        "status": "OK" | "DATA_MISSING" | "ERROR",
        "data":   真实数据 (list/dict)，仅 status=OK 时有值,
        "source": 数据来源描述,
        "message": 说明信息（缺失原因等）
    }
"""
import glob
import json
import os
import re
from dataclasses import dataclass, field

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_DIR = os.environ.get("SELECTION_INPUT_DIR", os.path.join(BASE_DIR, "data", "input"))


@dataclass
class DataResult:
    status: str                       # OK / DATA_MISSING / ERROR
    data: object = None
    source: str = ""
    message: str = ""

    def is_ok(self) -> bool:
        return self.status == "OK"


def to_float(value) -> float:
    """审查 3.6：数值防御转换。支持 '39.9'/'¥39.9'/'39.90元' 等脏格式，
    无法解析返回 None（不抛异常中断脚本）。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(m.group()) if m else None


def to_int(value) -> int:
    """审查 3.6：整数防御转换。支持 '1.2k'/'500+' 等脏格式。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower()
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    if not m:
        return None
    num = float(m.group())
    if "k" in text:
        num *= 1000
    return int(num)


def _read_json_files(paths: list) -> (list, list):
    """读取并合并多个 JSON 文件（每个文件为 list 或 dict）。
    审查 3.12：不再静默吞坏文件——返回 (合并数据, 失败文件名列表)，随 message 上报。"""
    merged = []
    failed = []
    for p in sorted(paths):
        try:
            with open(p, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if isinstance(payload, list):
                merged.extend(payload)
            elif isinstance(payload, dict):
                # 兼容 {"data": [...], "items": [...]} 等包装
                if "data" in payload and isinstance(payload["data"], list):
                    merged.extend(payload["data"])
                elif "items" in payload and isinstance(payload["items"], list):
                    merged.extend(payload["items"])
                else:
                    merged.append(payload)
        except (json.JSONDecodeError, OSError) as e:
            failed.append(f"{os.path.basename(p)} ({type(e).__name__})")
    return merged, failed


def read_skill_input(skill_name: str, pattern: str = "*.json") -> DataResult:
    """
    读取某 Skill 的数据输入（Agent 层通过真实 MCP 连接器写入）。
    - 找到数据文件 → OK
    - 未找到（连接器未接入/本次未采到）→ DATA_MISSING
    """
    skill_dir = os.path.join(INPUT_DIR, skill_name)
    if not os.path.isdir(skill_dir):
        return DataResult(
            status="DATA_MISSING",
            source=f"{skill_name}",
            message=f"未发现 {skill_name} 的数据输入（连接器 cn-ecommerce-search / "
                    f"source-1688-official / source-yiwugo / WebSearch 尚未接入或本次未采到数据）",
        )
    paths = glob.glob(os.path.join(skill_dir, pattern))
    if not paths:
        return DataResult(
            status="DATA_MISSING",
            source=skill_name,
            message=f"{skill_name} 输入目录为空，无可用数据",
        )
    data, failed = _read_json_files(paths)
    if failed:
        # 审查 3.12：坏文件不再静默丢弃，随 message 上报
        return DataResult(
            status="OK" if data else "DATA_MISSING",
            data=data,
            source=skill_name,
            message=f"已加载 {len(paths)} 个文件，共 {len(data)} 条记录；"
                    f"{len(failed)} 个文件解析失败: {', '.join(failed)}",
        )
    if not data:
        return DataResult(
            status="DATA_MISSING",
            source=skill_name,
            message=f"{skill_name} 数据文件为空",
        )
    return DataResult(status="OK", data=data, source=skill_name,
                      message=f"已加载 {len(paths)} 个数据文件，共 {len(data)} 条记录")


def probe_connectors() -> dict:
    """
    探测各数据源连接器当前是否可用。
    返回: {"cn-ecommerce-search": bool|None, ...}（True 可用 / False 不可用 / None 未检测）
    流程缺口修复：_probe.json 缺失时返回 None（未知），而非 False（不可用）——
    避免"工具实际可用但显示未接入"的误导；真实状态由 Agent 抓取数据后写 _probe.json。
    """
    probe_file = os.path.join(INPUT_DIR, "_probe.json")
    defaults = {
        "cn-ecommerce-search": None,
        "source-1688-official": None,   # 1688 官方开源 Skill 货源通道
        "source-yiwugo": None,          # 义乌购货源通道
        "web_search": None,
    }
    if os.path.exists(probe_file):
        try:
            with open(probe_file, "r", encoding="utf-8") as f:
                probe = json.load(f)
            for k in defaults:
                v = probe.get(k)
                # Nit1：非 bool（含字符串 "false"）一律视为未知，避免 bool("false")=True 误判
                defaults[k] = v if isinstance(v, bool) else None
        except (json.JSONDecodeError, OSError):
            pass
    return defaults
