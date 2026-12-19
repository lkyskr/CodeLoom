"""工具注册中心（ToolRegistry）模块。

核心职责：
1. 通过装饰器 + Pydantic 模型自动注册工具，并导出 OpenAI Function Calling JSON Schema。
2. 执行工具时先做 JSON 解析与 Pydantic 参数校验；失败时返回可读报错文本给模型自我修复，不中断主循环。
3. 统一对超长工具输出做首尾截断，防止单次 Observation 撑爆上下文窗口。
4. 预留 requires_approval 标记，便于 M3 阶段平滑接入 HITL 人工审批。
"""

from __future__ import annotations  # 开启延迟类型注解求值，兼容前向引用

import inspect  # 导入 inspect 模块，用于判断工具函数是否为协程（awaitable）
import json  # 导入 json 模块，用于解析模型传入的工具参数与序列化结果
from dataclasses import dataclass  # 导入 dataclass 装饰器，简化数据结构类定义
from pathlib import Path  # 导入 Path 类表示仓库根目录
from typing import Any, Callable, Type  # 导入类型注解工具

from pydantic import BaseModel, ValidationError  # 导入 Pydantic 基类与参数校验异常类


@dataclass
class ToolContext:
    """单次工具调用的运行时上下文环境。"""

    repo_root: Path  # 当前分析的目标代码仓库根目录
    max_output_chars: int = 8000  # 允许返回给模型的最大输出字符数


@dataclass
class ToolSpec:
    """单个已注册工具的完整元数据与执行句柄。"""

    name: str  # 工具唯一名称
    description: str  # 面向大模型的工具功能描述
    args_model: Type[BaseModel]  # 描述并校验入参的 Pydantic 模型类
    func: Callable[..., Any]  # 实际执行业务逻辑的函数对象
    requires_approval: bool = False  # 高危工具审批开关（M1 只读工具默认 False）

    def to_openai_schema(self) -> dict[str, Any]:
        """将当前工具定义转换为 OpenAI 标准的 tools function schema 字典。"""
        raw_schema = self.args_model.model_json_schema()  # 调用 Pydantic 生成原始 JSON Schema
        parameters = _clean_json_schema(raw_schema)  # 清理冗余的 title 字段以节省 Token
        return {  # 按 OpenAI Function Calling 协议组装返回字典
            "type": "function",  # 工具类型固定为 function
            "function": {  # 函数定义体
                "name": self.name,  # 函数名称
                "description": self.description,  # 函数描述
                "parameters": parameters,  # 清理后的参数 Schema
            },
        }


def _clean_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """递归清理 Pydantic 生成的冗余 title 字段，减少提示词噪声与 Token 消耗。"""
    cleaned: dict[str, Any] = {}  # 初始化清理后的结果字典
    for key, value in schema.items():  # 遍历原 Schema 的每个键值对
        if key == "title":  # 跳过冗余的 title 字段
            continue  # 进入下一个键
        if isinstance(value, dict):  # 如果值是嵌套字典
            cleaned[key] = _clean_json_schema(value)  # 递归清理子字典
        elif isinstance(value, list):  # 如果值是列表
            cleaned[key] = [  # 列表推导式逐项处理
                _clean_json_schema(item) if isinstance(item, dict) else item  # 字典项递归清理，其他项原样保留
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


class ToolRegistry:
    """工具注册表类，负责工具注册、Schema 导出及统一安全执行。"""

    def __init__(self) -> None:
        """初始化空的工具名称到 ToolSpec 的映射字典。"""
        self._tools: dict[str, ToolSpec] = {}  # 内部字典：key 为工具名，value 为 ToolSpec 实例

    def register(
        self,
        name: str,  # 工具唯一名称
        description: str,  # 工具功能说明
        args_model: Type[BaseModel],  # 入参校验 Pydantic 模型
        *,
        requires_approval: bool = False,  # 是否需要人工审批
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """返回工具注册装饰器；被装饰函数签名为 `fn(args: ArgsModel, ctx: ToolContext) -> str`。"""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            """实际执行注册动作的内层装饰器函数。"""
            if name in self._tools:  # 防止同名工具被静默覆盖
                raise ValueError(f"工具名重复注册: {name}")  # 立即抛出明确异常提醒开发者
            self._tools[name] = ToolSpec(  # 创建 ToolSpec 并写入注册表
                name=name,  # 工具名称
                description=description,  # 工具描述
                args_model=args_model,  # 入参模型
                func=func,  # 处理函数
                requires_approval=requires_approval,  # 审批标记
            )
            return func  # 原样返回被装饰函数，不影响外部直接调用

        return decorator  # 返回装饰器

    def get(self, name: str) -> ToolSpec | None:
        """按名称查询单个工具规格，不存在时返回 None。"""
        return self._tools.get(name)  # 字典安全取值

    def list_specs(self) -> list[ToolSpec]:
        """按注册顺序返回所有工具规格列表。"""
        return list(self._tools.values())  # 转为列表返回

    def to_openai_tools(self) -> list[dict[str, Any]]:
        """导出所有已注册工具的 OpenAI Function Calling Schema 列表。"""
        return [spec.to_openai_schema() for spec in self._tools.values()]  # 逐一转换并收集

    async def execute(
        self,
        name: str,  # 模型请求调用的工具名
        raw_arguments: str | dict[str, Any],  # 模型传入的原始参数（JSON 字符串或字典）
        ctx: ToolContext,  # 当前运行时上下文
    ) -> tuple[bool, str]:
        """校验参数并执行指定工具，返回 `(是否成功, 输出文本)`。"""
        spec = self._tools.get(name)  # 从注册表中查找目标工具
        if spec is None:  # 处理模型幻觉出不存在工具名的情况
            available = ", ".join(self._tools.keys())  # 拼接当前真实可用工具清单
            return False, f"错误：未找到名为 `{name}` 的工具。可用工具：{available}"  # 回传错误提示让模型自纠

        # 第 1 步：将 JSON 字符串解析为 Python 字典
        if isinstance(raw_arguments, str):  # 大模型流式返回的参数通常是 JSON 字符串
            raw_text = raw_arguments.strip() or "{}"  # 空字符串视为空对象 {}
            try:  # 尝试解析 JSON
                parsed_dict = json.loads(raw_text)  # 反序列化为字典
            except json.JSONDecodeError as exc:  # 捕获 JSON 语法错误（如模型截断输出）
                return False, f"错误：工具 `{name}` 参数不是合法 JSON：{exc}"  # 返回错误文本供模型修正
        elif isinstance(raw_arguments, dict):  # 兼容直接传入字典的调用场景（如单元测试）
            parsed_dict = raw_arguments  # 直接使用该字典
        else:  # 兜底处理不支持的参数类型
            return False, f"错误：工具 `{name}` 参数类型不支持：{type(raw_arguments).__name__}"  # 返回类型错误

        # 第 2 步：使用 Pydantic 对参数进行强类型与范围校验
        try:  # 执行模型校验
            validated_args = spec.args_model.model_validate(parsed_dict)  # 生成强类型入参实例
        except ValidationError as exc:  # 捕获缺参、类型错、越界等校验错误
            return False, f"错误：工具 `{name}` 参数校验失败，请修正后重试：\n{exc}"  # 把详细字段错误回传给模型

        # 第 3 步：调用具体工具函数（统一兼容同步与异步工具）
        try:  # 保护执行过程，避免单次异常导致整个对话崩溃
            result = spec.func(validated_args, ctx)  # 调用工具函数
            if inspect.isawaitable(result):  # 如果是异步函数（返回协程）
                result = await result  # 等待异步结果完成
            output = (  # 将返回值规范化为字符串
                result  # 如果本身就是字符串则直接使用
                if isinstance(result, str)  # 判断是否为 str
                else json.dumps(result, ensure_ascii=False, indent=2)  # 否则序列化为格式化 JSON
            )
            return True, truncate_output(output, ctx.max_output_chars)  # 执行成功并做长度截断后返回
        except Exception as exc:  # 捕获文件权限、子进程异常等所有运行时错误
            return False, f"工具 `{name}` 执行失败：{type(exc).__name__}: {exc}"  # 包装为可读 Observation 返回
