"""M4 长期记忆管理与 MCP 动态服务挂载控制层。"""

from __future__ import annotations  # 启用延迟类型注解解析

import asyncio  # 导入异步线程调度工具
import sys  # 导入当前 Python 解释器路径供内置示例 MCP Server 启动
from pathlib import Path  # 导入 Path 类解析内置示例脚本路径
from typing import Any  # 导入通用类型注解

from fastapi import APIRouter, HTTPException, Query, Request  # 导入路由、HTTP 异常与查询参数工具

from backend.config import settings  # 导入全局配置单例
from backend.memory import LongTermMemoryManager  # 导入长期记忆管理器
from backend.schemas import (  # 导入请求与响应校验模型
    ConnectMCPRequest,
    CreateMemoryRequest,
    MCPServerResponse,
    MemoryItemResponse,
)
from backend.tools.mcp_client import MCPManager  # 导入 MCP 管理器

router = APIRouter(prefix="/api", tags=["m4"])  # 创建 M4 记忆与 MCP 路由分组

# 内置零依赖标准 MCP 示例脚本绝对路径
_DEMO_MCP_SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "demo_mcp_server.py"  # 示例 MCP 服务端路径


@router.get("/memories", response_model=list[MemoryItemResponse])
async def list_memories(
    request: Request,  # FastAPI 请求对象
    repo_path: str | None = Query(default=None, description="目标仓库路径（留空使用默认仓库）"),  # 仓库路径
    category: str | None = Query(default=None, description="可选按类别过滤"),  # 类别过滤
) -> list[MemoryItemResponse]:
    """查询指定仓库沉淀的全部跨会话长期记忆。"""
    memory_manager: LongTermMemoryManager = request.app.state.memory_manager  # 获取记忆管理器
    target_root = settings.resolve_repo_path(repo_path)  # 解析仓库绝对路径
    rows = memory_manager.list_memories(target_root, category=category)  # 查询数据库
    return [MemoryItemResponse(**r) for r in rows]  # 校验返回


@router.post("/memories", response_model=MemoryItemResponse)
async def create_memory(req: CreateMemoryRequest, request: Request) -> MemoryItemResponse:
    """手动沉淀或更新一条项目级长期记忆（规范、测试命令或排坑经验）。"""
    memory_manager: LongTermMemoryManager = request.app.state.memory_manager  # 获取记忆管理器
    target_root = settings.resolve_repo_path(req.repo_path)  # 解析仓库路径
    saved = memory_manager.save_memory(
        target_root,
        category=req.category,
        title=req.title,
        content=req.content,
    )
    return MemoryItemResponse(**saved)  # 返回保存后的 DTO


@router.delete("/memories/{memory_id}")
async def delete_memory(memory_id: str, request: Request) -> dict[str, Any]:
    """按主键删除单条长期记忆。"""
    memory_manager: LongTermMemoryManager = request.app.state.memory_manager  # 获取记忆管理器
    deleted = memory_manager.delete_memory(memory_id)  # 执行删除
    if not deleted:  # 未命中报 404
        raise HTTPException(status_code=404, detail=f"记忆 `{memory_id}` 不存在。")
    return {"id": memory_id, "deleted": True}  # 返回删除结果


@router.get("/mcp/servers", response_model=list[MCPServerResponse])
async def list_mcp_servers(request: Request) -> list[MCPServerResponse]:
    """列出当前全部已连接的外部 MCP Server 及其动态发现并挂载到 ToolRegistry 的工具。"""
    mcp_manager: MCPManager = request.app.state.mcp_manager  # 获取 MCP 管理器
    return [MCPServerResponse(**item) for item in mcp_manager.list_servers()]  # 返回服务列表


@router.post("/mcp/connect", response_model=MCPServerResponse)
async def connect_mcp_server(req: ConnectMCPRequest, request: Request) -> MCPServerResponse:
    """动态连接一个外部 stdio MCP Server（或一键连接内置示例服务），并将其工具自动挂载到 ToolRegistry。"""
    mcp_manager: MCPManager = request.app.state.mcp_manager  # 获取 MCP 管理器
    registry = request.app.state.registry  # 获取全局工具注册表
    command = sys.executable if req.use_demo else req.command.strip()  # 演示模式使用当前 Python 解释器
    args = [str(_DEMO_MCP_SCRIPT)] if req.use_demo else list(req.args)  # 演示模式指向内置示例脚本
    if not command:  # 非演示模式必须提供启动命令
        raise HTTPException(status_code=400, detail="请提供 MCP Server 启动命令 `command`，或开启 `use_demo=true`。")
    try:  # 在后台线程中完成子进程握手与 tools/list 发现
        info = await asyncio.to_thread(
            mcp_manager.connect_server,
            name=req.name,
            command=command,
            args=args,
            registry=registry,
            env=req.env,
            cwd=req.cwd,
        )
        return MCPServerResponse(**info)  # 返回连接详情与挂载的工具名列表
    except Exception as exc:  # 握手或启动失败返回 502
        raise HTTPException(status_code=502, detail=f"连接 MCP Server `{req.name}` 失败：{exc}") from exc


@router.delete("/mcp/servers/{server_name}")
async def disconnect_mcp_server(server_name: str, request: Request) -> dict[str, Any]:
    """断开指定 MCP Server 并从 ToolRegistry 卸载其全部动态工具。"""
    mcp_manager: MCPManager = request.app.state.mcp_manager  # 获取 MCP 管理器
    removed = mcp_manager.disconnect_server(server_name, request.app.state.registry)  # 断开并卸载工具
    if not removed:  # 未找到报 404
        raise HTTPException(status_code=404, detail=f"未找到已连接的 MCP 服务 `{server_name}`。")
    return {"name": server_name, "disconnected": True}  # 返回断开结果
