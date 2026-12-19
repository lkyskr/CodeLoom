"""对话控制层：提供 SSE 流式 Agent 对话与会话清理接口。"""

from __future__ import annotations  # 启用延迟类型注解解析

from collections.abc import AsyncGenerator  # 导入异步生成器类型注解
from pathlib import Path  # 导入 Path 类处理仓库路径
from typing import Any  # 导入通用类型注解

from fastapi import APIRouter, Request  # 导入路由分组类与请求上下文对象
from fastapi.responses import StreamingResponse  # 导入流式响应类实现 SSE 推送

from backend.agent.loop import run_agent_loop  # 导入原生 ReAct 流式执行器
from backend.config import settings  # 导入全局配置单例
from backend.schemas import ChatRequest  # 导入流式对话入参模型
from backend.tools import ToolContext  # 导入工具运行时上下文
from backend.utils import format_sse  # 导入 SSE 事件帧格式化工具

router = APIRouter(prefix="/api", tags=["chat"])  # 创建对话与会话 API 路由分组


@router.delete("/sessions/{session_id}")
async def clear_session(session_id: str, request: Request) -> dict[str, Any]:
    """清空指定会话的内存对话历史，用于前端点击“新建会话”。"""
    existed = request.app.state.sessions.pop(session_id, None) is not None  # 移除并记录原会话是否存在
    return {"session_id": session_id, "cleared": existed}  # 返回清理结果


@router.post("/chat/stream")
async def chat_stream(req: ChatRequest, request: Request) -> StreamingResponse:
    """核心 SSE 流式对话接口：触发原生 Agent Loop 并持续推送结构化事件。"""
    app_state = request.app.state  # 获取应用状态引用，方便生成器内部访问会话与注册表

    async def event_generator() -> AsyncGenerator[str, None]:
        """内部异步生成器：负责前置校验并转发 Agent Loop 产出的每一条事件。"""
        # 校验是否已配置有效模型密钥（测试注入 Mock client 时放行）
        if app_state.llm_client is None and not settings.is_llm_configured:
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

        history = app_state.sessions.setdefault(req.session_id, [])  # 获取或初始化该会话的消息历史列表
        history.append({"role": "user", "content": req.message})  # 追加本轮用户提问

        tool_ctx = ToolContext(  # 构建本次任务的工具运行上下文
            repo_root=repo_root,  # 锁定目标仓库根目录
            max_output_chars=settings.max_tool_output_chars,  # 设置单次输出截断阈值
        )

        # 启动原生 ReAct 执行循环，将每条内部事件封装为标准 SSE 帧推向客户端
        async for evt in run_agent_loop(
            messages=history,  # 传入多轮会话历史（会在内部原地更新）
            registry=app_state.registry,  # 传入工具注册表
            tool_ctx=tool_ctx,  # 传入仓库上下文
            cfg=settings,  # 传入全局配置
            client=app_state.llm_client,  # 传入测试客户端或 None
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
