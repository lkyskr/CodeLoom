"""文本截断与 JSON Schema 清理工具模块。"""

from __future__ import annotations  # 启用延迟类型注解解析

from typing import Any  # 导入通用类型注解


def clean_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """递归清理 Pydantic 生成的冗余 title 字段，减少提示词噪声与 Token 消耗。"""
    cleaned: dict[str, Any] = {}  # 初始化清理后的结果字典
    for key, value in schema.items():  # 遍历原 Schema 的每个键值对
        if key == "title":  # 跳过冗余的 title 字段
            continue  # 进入下一个键
        if isinstance(value, dict):  # 如果值是嵌套字典
            cleaned[key] = clean_json_schema(value)  # 递归清理子字典
        elif isinstance(value, list):  # 如果值是列表
            cleaned[key] = [  # 列表推导式逐项处理
                clean_json_schema(item) if isinstance(item, dict) else item  # 字典项递归清理，其他项原样保留
                for item in value  # 遍历列表中每个元素
            ]
        else:  # 普通标量值（字符串、数字、布尔等）
            cleaned[key] = value  # 直接保留原值
    return cleaned  # 返回清理完成的新字典


def truncate_output(text: str, max_chars: int) -> str:
    """对超过最大字符限制的工具输出进行首尾保留截断，并在中间标注省略字数。"""
    if len(text) <= max_chars:  # 未超限时直接原样返回
        return text  # 返回原始文本
    head_len = int(max_chars * 0.7)  # 头部保留 70% 字符（通常包含关键标题与前文）
    tail_len = max_chars - head_len  # 尾部保留剩余 30% 字符（通常包含报错堆栈尾部或总结）
    omitted = len(text) - max_chars  # 计算被省略掉的中间字符总数
    return (  # 拼接首部、省略提示与尾部
        f"{text[:head_len]}\n\n"  # 保留头部内容
        f"... [输出过长，已省略中间 {omitted} 个字符；请缩小查询范围或分页读取] ...\n\n"  # 明确提示模型如何继续分页
        f"{text[-tail_len:]}"  # 保留尾部内容
    )
