"""系统控制层：提供健康检查与后端配置/工具元信息查询接口。"""

from __future__ import annotations  # 启用延迟类型注解解析

from fastapi import APIRouter, Request  # 导入路由分组类与请求上下文对象

from backend.config import settings  # 导入全局配置单例
from backend.schemas import ConfigResponse, ToolInfo  # 导入配置响应模型与工具元信息模型
from backend.tools import ToolRegistry  # 导入工具注册表类型

router = APIRouter(prefix="/api", tags=["system"])  # 创建系统类 API 路由分组


@router.get("/health")
async def health() -> dict[str, str]:
    """健康检查接口，用于快速确认后端服务存活。"""
    return {"status": "ok"}  # 返回固定存活标识


@router.get("/config", response_model=ConfigResponse)
async def get_config(request: Request) -> ConfigResponse:
    """返回后端模型配置状态、默认仓库路径及全部已挂载工具元信息（不泄露 API Key）。"""
    registry: ToolRegistry = request.app.state.registry  # 从应用全局状态读取工具注册表
    tools = [  # 将每个 ToolSpec 映射为前端可展示的 ToolInfo
        ToolInfo(
            name=spec.name,  # 工具名
            description=spec.description,  # 功能描述
            requires_approval=spec.requires_approval,  # 审批标记
            parameters=spec.to_openai_schema()["function"]["parameters"],  # 参数 JSON Schema
        )
        for spec in registry.list_specs()  # 遍历所有已注册工具
    ]
    return ConfigResponse(  # 组装配置响应对象
        llm_configured=settings.is_llm_configured,  # 是否已配置有效 API Key
        llm_model=settings.llm_model,  # 当前模型名
        llm_base_url=settings.llm_base_url,  # 当前接口 Base URL
        default_repo_path=str(settings.resolve_repo_path()),  # 默认仓库绝对路径
        max_agent_steps=settings.max_agent_steps,  # 最大推理步数
        tools=tools,  # 工具清单
    )
