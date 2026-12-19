"""FastAPI 后端主入口模块：提供健康检查、配置查询、会话重置与 SSE 流式 Agent 接口。"""

from __future__ import annotations  # 启用延迟类型注解解析

import json  # 导入 json 模块序列化 SSE 事件数据
from collections.abc import AsyncGenerator  # 导入异步生成器类型注解
from pathlib import Path  # 导入 Path 类处理仓库路径
from typing import Any  # 导入通用类型注解

from fastapi import FastAPI  # 导入 FastAPI 应用核心类
from fastapi.middleware.cors import CORSMiddleware  # 导入跨域中间件，支持 Vue Vite 开发服务访问
from fastapi.responses import StreamingResponse  # 导入流式响应类实现 SSE 推送

from backend.agent.loop import run_agent_loop  # 导入原生 ReAct 流式执行器
from backend.config import settings  # 导入全局配置单例
from backend.schemas import ChatRequest, ConfigResponse, ToolInfo  # 导入接口数据模型
from backend.tools.fs_tools import register_fs_tools  # 导入文件系统只读工具注册函数
from backend.tools.git_tools import register_git_tools  # 导入 Git 只读工具注册函数
from backend.tools.registry import ToolContext, ToolRegistry  # 导入工具上下文与注册表


def build_default_registry() -> ToolRegistry:
    """构建并返回一个已注册 M1 全部只读代码工具的 ToolRegistry 实例。"""
    registry = ToolRegistry()  # 创建空工具注册表
    register_fs_tools(registry)  # 注册 list_dir、read_file、grep_search
    register_git_tools(registry)  # 注册 git_log
    return registry  # 返回组装完成的注册表


def format_sse(event: str, data: dict[str, Any]) -> str:
    """按照标准 Server-Sent Events（SSE）协议格式化单条事件帧。"""
    payload = json.dumps(data, ensure_ascii=False)  # 序列化事件数据为保留中文的 JSON 字符串
    return f"event: {event}\ndata: {payload}\n\n"  # 标准 SSE 帧必须以双换行符结束


def create_app() -> FastAPI:
    """工厂函数：创建并初始化 FastAPI 应用实例（便于单元测试隔离状态）。"""
    app = FastAPI(  # 实例化 FastAPI 应用
        title="zhc_agent API",  # OpenAPI 文档标题
        description="代码库理解与自动修 Bug Web Agent（M1：原生 ReAct + Function Calling + SSE）",  # 接口简介
        version="0.1.0",  # 当前版本号
    )

    # 注册 CORS 中间件，允许本地 Vue 3 + Vite 开发与预览端口跨域访问
    app.add_middleware(
        CORSMiddleware,  # 中间件类
        allow_origins=[  # 允许的前端源地址白名单
            "http://localhost:5173",  # Vite 默认本地地址
            "http://127.0.0.1:5173",  # Vite IPv4 地址
            "http://localhost:4173",  # Vite preview 默认地址
            "http://127.0.0.1:4173",  # Vite preview IPv4 地址
        ],
        allow_credentials=True,  # 允许携带凭证
        allow_methods=["*"],  # 允许全部 HTTP 方法
        allow_headers=["*"],  # 允许全部请求头
    )

    app.state.registry = build_default_registry()  # 在应用状态中挂载默认工具注册表
    app.state.sessions: dict[str, list[dict[str, Any]]] = {}  # M1 内存会话历史字典（M3 将持久化至 SQLite）
    app.state.llm_client = None  # 预留测试注入点：生产为 None，测试可注入 Mock AsyncOpenAI

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        """健康检查接口，用于快速确认后端服务存活。"""
        return {"status": "ok"}  # 返回固定存活标识

    @app.get("/api/config", response_model=ConfigResponse)
    async def get_config() -> ConfigResponse:
        """返回后端模型配置状态、默认仓库路径及全部已挂载工具元信息（不泄露 API Key）。"""
        registry: ToolRegistry = app.state.registry  # 读取当前工具注册表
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

    @app.delete("/api/sessions/{session_id}")
    async def clear_session(session_id: str) -> dict[str, Any]:
        """清空指定会话的内存对话历史，用于前端点击“新建会话”。"""
        existed = app.state.sessions.pop(session_id, None) is not None  # 移除并记录原会话是否存在
        return {"session_id": session_id, "cleared": existed}  # 返回清理结果

    @app.post("/api/chat/stream")
    async def chat_stream(req: ChatRequest) -> StreamingResponse:
        """核心 SSE 流式对话接口：触发原生 Agent Loop 并持续推送结构化事件。"""

        async def event_generator() -> AsyncGenerator[str, None]:
            """内部异步生成器：负责前置校验并转发 Agent Loop 产出的每一条事件。"""
            # 校验是否已配置有效模型密钥（测试注入 Mock client 时放行）
            if app.state.llm_client is None and not settings.is_llm_configured:
                yield format_sse(  # 返回清晰的配置指引错误
                    "error",
                    {
                        "message": "尚未配置大模型 API Key。请复制 `.env.example` 为 `.env`，填入 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL 后重启后端。",
                    },
                )
                return  # 提前结束流

            repo_root: Path = settings.resolve_repo_path(req.repo_path)  # 解析本次对话的目标代码仓库目录
            if not repo_root.exists() or not repo_root.is_dir():  # 校验目标仓库路径合法性
                yield format_sse(  # 推送路径错误事件
                    "error",
                    {"message": f"目标代码仓库路径不存在或不是目录：{repo_root}"},
                )
                return  # 提前结束流

            history = app.state.sessions.setdefault(req.session_id, [])  # 获取或初始化该会话的消息历史列表
            history.append({"role": "user", "content": req.message})  # 追加本轮用户提问

            tool_ctx = ToolContext(  # 构建本次任务的工具运行上下文
                repo_root=repo_root,  # 锁定目标仓库根目录
                max_output_chars=settings.max_tool_output_chars,  # 设置单次输出截断阈值
            )

            # 启动原生 ReAct 执行循环，将每条内部事件封装为标准 SSE 帧推向客户端
            async for evt in run_agent_loop(
                messages=history,  # 传入多轮会话历史（会在内部原地更新）
                registry=app.state.registry,  # 传入工具注册表
                tool_ctx=tool_ctx,  # 传入仓库上下文
                cfg=settings,  # 传入全局配置
                client=app.state.llm_client,  # 传入测试客户端或 None
            ):
                yield format_sse(evt["event"], evt["data"])  # 序列化并立即发送给浏览器

        return StreamingResponse(  # 返回标准 SSE 流式响应对象
            event_generator(),  # 绑定异步事件流生成器
            media_type="text/event-stream",  # 声明 SSE 媒体类型
            headers={  # 设置防缓存响应头，确保代理与浏览器实时渲染每一帧
                "Cache-Control": "no-cache",  # 禁止缓存流式响应
                "Connection": "keep-alive",  # 保持长连接
                "X-Accel-Buffering": "no",  # 禁用 Nginx 等反向代理缓冲
            },
        )

    return app  # 返回初始化完成的 FastAPI 应用实例


app = create_app()  # 导出默认 ASGI 应用对象，供 uvicorn backend.main:app 直接启动
