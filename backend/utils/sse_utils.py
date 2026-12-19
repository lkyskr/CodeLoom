"""Server-Sent Events（SSE）协议格式化工具模块。"""

from __future__ import annotations  # 启用延迟类型注解解析

import json  # 导入 json 模块序列化事件数据字典
from typing import Any  # 导入通用类型注解


def format_sse(event: str, data: dict[str, Any]) -> str:
    """按照标准 SSE 协议将事件名与载荷字典序列化为以双换行结束的事件帧。"""
    payload = json.dumps(data, ensure_ascii=False)  # 序列化事件数据为保留中文的 JSON 字符串
    return f"event: {event}\ndata: {payload}\n\n"  # 标准 SSE 帧必须以 `\n\n` 结尾
