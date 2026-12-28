"""优先识别词库（极简版）：
用户只需填写希望优先听写出来的【正确特有词】列表（如 ["主播昵称", "醒目留言"]），
4060 运行 FunASR (SeacoParaformer) 时自动通过 hotword 参数强偏好识别这些词！
同时向下兼容旧版 dict 格式的 glossary.json。
"""

from __future__ import annotations

import json
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
GLOSSARY_PATH = BASE_DIR / "glossary.json"


def load_hotwords(path: Path = GLOSSARY_PATH) -> list[str]:
    """读取优先识别词列表（去重保序）。"""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        words: list[str] = []
        if isinstance(data, list):
            words = [str(w).strip() for w in data if str(w).strip()]
        elif isinstance(data, dict):
            # 向下兼容旧版 {错词: 正确词}，自动提取所有右侧正确词
            words = [str(v).strip() for v in data.values() if str(v).strip()]
        return list(dict.fromkeys(words))
    except Exception:
        return []


def save_hotwords(words: list[str], path: Path = GLOSSARY_PATH) -> list[str]:
    """保存优先识别词列表（去重、去空）。"""
    clean = list(dict.fromkeys(str(w).strip() for w in words if str(w).strip()))
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return clean


def get_hotwords_string(words: list[str] | None = None) -> str:
    """拼接为空格分隔的热词串，直接传给 FunASR hotword 参数。"""
    w_list = words if words is not None else load_hotwords()
    return " ".join(w_list)
