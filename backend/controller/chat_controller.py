"""对话控制层：提供企业级会话 CRUD（分页列表/详情回放/创建/改名/软删除）与持久化 SSE 流式对话接口。"""

from __future__ import annotations  # 启用延迟类型注解解析

import uuid  # 导入 UUID 工具，用于生成每轮对话的唯一 turn_id 与默认会话 ID
from collections.abc import AsyncGenerator  # 导入异步生成器类型注解
from pathlib import Path  # 导入 Path 类处理仓库路径
from typing import Any  # 导入通用类型注解

from fastapi import APIRouter, HTTPException, Query, Request  # 导入路由、HTTP 异常与查询参数校验工具
from fastapi.responses import StreamingResponse  # 导入流式响应类实现 SSE 推送

from backend.agent.loop import run_agent_loop  # 导入原生 ReAct 流式执行器
from backend.agent.multi_agent import run_multi_agent_pipeline  # 导入 M4 Planner->Coder->Reviewer 多智能体编排器
from backend.config import settings  # 导入全局配置单例
from backend.memory import LongTermMemoryManager  # 导入 M4 跨会话长期记忆管理器
from backend.observability import TraceManager  # 导入 M5 可观测性 Trace 管理器
from backend.schemas import (  # 导入请求与响应校验模型
    ChatRequest,
    CreateSessionRequest,
    RenameSessionRequest,
    SessionDetailResponse,
    SessionListResponse,
    SessionSummary,
)
from backend.service import ApprovalService, ChatService  # 导入审批与对话持久化业务服务
from backend.tools import ToolContext  # 导入工具运行时上下文
from backend.utils import format_sse  # 导入 SSE 事件帧格式化工具

router = APIRouter(prefix="/api", tags=["chat"])  # 创建对话与会话 API 路由分组


@router.get("/sessions", response_model=SessionListResponse)
async def list_sessions(
    request: Request,  # FastAPI 请求对象
    limit: int = Query(default=50, ge=1, le=200, description="每页最多返回的会话数"),  # 分页大小
    offset: int = Query(default=0, ge=0, description="分页偏移量"),  # 偏移量
) -> SessionListResponse:
    """分页查询活跃历史会话列表（按最近活跃时间倒序）。"""
    chat_service: ChatService = request.app.state.chat_service  # 读取业务服务实例
    data = chat_service.list_sessions(limit=limit, offset=offset)  # 查询数据库
    return SessionListResponse(**data)  # 校验并返回分页结果


@router.post("/sessions", response_model=SessionSummary)
async def create_session(req: CreateSessionRequest, request: Request) -> SessionSummary:
    """显式创建一个新会话主记录（支持前端预先生成或后端分配 UUID）。"""
    chat_service: ChatService = request.app.state.chat_service  # 读取业务服务实例
    session_id = (req.session_id or "").strip() or str(uuid.uuid4())  # 确定会话 ID
    repo_str = str(settings.resolve_repo_path(req.repo_path))  # 解析仓库路径
    summary = chat_service.create_empty_session(  # 落库新建会话
        session_id=session_id,
        title=req.title,
        repo_path=repo_str,
        model_name=settings.llm_model,
    )
    return SessionSummary(**summary)  # 返回新会话摘要


@router.get("/sessions/{session_id}/messages", response_model=SessionDetailResponse)
async def get_session_messages(session_id: str, request: Request) -> SessionDetailResponse:
    """加载指定会话的完整持久化历史记录，供前端刷新或切换会话时 100% 还原界面。"""
    chat_service: ChatService = request.app.state.chat_service  # 读取业务服务实例
    detail = chat_service.get_session_detail(session_id)  # 查询并聚合还原 UI 视图
    if detail is None:  # 会话不存在或已被软删除
        raise HTTPException(status_code=404, detail=f"会话 `{session_id}` 不存在或已删除。")  # 返回 404
    return SessionDetailResponse(**detail)  # 返回完整会话与消息列表


@router.patch("/sessions/{session_id}", response_model=SessionSummary)
async def rename_session(
    session_id: str,  # 目标会话 ID
    req: RenameSessionRequest,  # 新标题入参
    request: Request,  # 请求对象
) -> SessionSummary:
    """重命名指定活跃会话的标题。"""
    chat_service: ChatService = request.app.state.chat_service  # 读取业务服务实例
    updated = chat_service.rename_session(session_id, req.title)  # 执行改名
    if updated is None:  # 会话不存在
        raise HTTPException(status_code=404, detail=f"会话 `{session_id}` 不存在或已删除。")  # 返回 404
    return SessionSummary(**updated)  # 返回更新后的会话摘要


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, request: Request) -> dict[str, Any]:
    """企业级软删除指定会话（status 置为 deleted，保留审计追溯能力）。"""
    chat_service: ChatService = request.app.state.chat_service  # 读取业务服务实例
    deleted = chat_service.delete_session(session_id)  # 执行软删除
    return {"session_id": session_id, "cleared": deleted}  # 返回删除结果（兼容旧字段名 cleared）


@router.post("/chat/stream")
async def chat_stream(req: ChatRequest, request: Request) -> StreamingResponse:
    """核心 SSE 流式对话接口：从数据库还原历史上下文，并在执行每步时实时持久化。"""
    app_state = request.app.state  # 获取应用状态引用
    chat_service: ChatService = app_state.chat_service  # 获取对话持久化服务
    approval_service: ApprovalService = app_state.approval_service  # 获取 HITL 人工审批服务
    memory_manager: LongTermMemoryManager = app_state.memory_manager  # 获取 M4 长期记忆管理器
    trace_manager: TraceManager = app_state.trace_manager  # 获取 M5 可观测性 Trace 管理器

    async def event_generator() -> AsyncGenerator[str, None]:
        """内部异步生成器：负责前置校验、加载数据库上下文、实时落库并推送 SSE 帧。"""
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

        turn_id = uuid.uuid4().hex[:16]  # 为本轮“提问 -> 工具链 -> 回答”分配唯一轮次 ID

        # 1. 确保会话主记录存在（首次提问自动建档并提取标题），并立即持久化用户提问
        chat_service.ensure_session(
            session_id=req.session_id,  # 会话 ID
            first_message=req.message,  # 首条消息用于自动标题
            repo_path=str(repo_root),  # 绑定目标仓库路径
            model_name=settings.llm_model,  # 记录模型名
        )
        chat_service.record_user_message(  # 立即落库用户提问，防止中途断连丢记录
            session_id=req.session_id,
            turn_id=turn_id,
            content=req.message,
        )

        # 2. 从数据库完整还原该会话历史上下文（作为唯一事实源，重启后端也不丢记忆）
        history = chat_service.load_llm_messages(req.session_id)

        tool_ctx = ToolContext(  # 构建本次任务的工具运行上下文
            repo_root=repo_root,  # 锁定目标仓库根目录
            max_output_chars=settings.max_tool_output_chars,  # 设置单次输出截断阈值
        )

        # 2.5 M4 长期记忆自动召回：按当前仓库与提问检索最相关的项目规范与历史排坑经验
        memory_context = ""  # 默认空记忆段落
        if settings.long_term_memory_enabled:  # 开启长期记忆时自动召回
            recalled = memory_manager.recall_memories(repo_root, req.message, top_k=5)  # 召回 Top-5 记忆
            memory_context = memory_manager.format_memories_for_prompt(recalled)  # 格式化为 Prompt 段落

        # 2.8 M5 可观测性：启动本轮 Trace 记录器，自动采集 LLM、工具、压缩与审批 Span
        trace = trace_manager.start_trace(
            session_id=req.session_id,
            turn_id=turn_id,
            execution_mode=req.execution_mode,
            model_name=settings.llm_model,
            user_query=req.message,
        )
        tool_args_cache: dict[str, str] = {}  # 缓存 tool_start 入参，供 tool_end 落库 Span 预览
        last_llm_offset_ms = 0.0  # 记录上一步结束后偏移，用于估算单步 LLM 推理耗时

        # 3. 定义每步助手决策、每次工具结果与 HITL 审批挂起的实时落库回调
        def _persist_assistant_step(**kwargs: Any) -> None:
            """实时保存单步助手决策或最终回答到数据库，并同步记录一条 LLM Span。"""
            nonlocal last_llm_offset_ms  # 更新偏移指针
            chat_service.record_assistant_step(session_id=req.session_id, turn_id=turn_id, **kwargs)
            usage = kwargs.get("usage") or {}  # 提取本步 Token
            now_off = trace.elapsed_ms()  # 当前偏移
            llm_dur = max(1.0, round(now_off - last_llm_offset_ms, 1))  # 估算本步 LLM 耗时
            trace.add_span(
                step=int(kwargs.get("step") or 1),
                span_type="llm",
                name=settings.llm_model,
                status="ok",
                duration_ms=llm_dur,
                start_offset_ms=last_llm_offset_ms,
                prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
                completion_tokens=int(usage.get("completion_tokens", 0) or 0),
                total_tokens=int(usage.get("total_tokens", 0) or 0),
                input_preview=f"step={kwargs.get('step')}",
                output_preview=str(kwargs.get("content") or f"tool_calls={len(kwargs.get('tool_calls') or [])}"),
            )
            last_llm_offset_ms = now_off  # 推进指针

        def _persist_tool_result(**kwargs: Any) -> None:
            """实时保存单次工具 Observation 与耗时到数据库。"""
            chat_service.record_tool_result(session_id=req.session_id, turn_id=turn_id, **kwargs)

        def _persist_pending_approval(**kwargs: Any) -> dict[str, Any]:
            """持久化待人工审批的高危工具请求并返回标准审批 DTO。"""
            dto = approval_service.create_pending_approval(
                session_id=req.session_id,
                turn_id=turn_id,
                repo_path=str(repo_root),
                planning_mode=req.planning_mode,
                **kwargs,
            )
            trace.add_span(
                step=int(kwargs.get("step") or 1),
                span_type="approval",
                name=str(kwargs.get("tool_name") or "approval"),
                status="interrupted",
                duration_ms=0.0,
                input_preview=str(kwargs.get("arguments_text") or ""),
                output_preview=f"挂起等待人工审批：{dto.get('approval_id')}",
            )
            return dto

        # 4. 按 execution_mode 选择单 Agent ReAct 或 M4 Multi-Agent（Planner -> Coder -> Reviewer）
        interrupted = False  # 标记本轮是否因 HITL 审批挂起中断
        had_error = False  # 标记本轮是否出现错误
        final_steps = 1  # 记录最终步数
        final_usage: dict[str, Any] | None = None  # 记录最终汇总 Token
        if req.execution_mode == "multi_agent":  # 多智能体协作编排模式
            event_stream = run_multi_agent_pipeline(
                user_message=req.message,
                registry=app_state.registry,
                tool_ctx=tool_ctx,
                cfg=settings,
                client=app_state.llm_client,
                memory_context=memory_context,
                on_assistant_step=_persist_assistant_step,
                on_tool_result=_persist_tool_result,
                on_approval_required=_persist_pending_approval,
            )
        else:  # 默认单 Agent 原生 ReAct 模式
            event_stream = run_agent_loop(
                messages=history,  # 传入从数据库还原的多轮上下文
                registry=app_state.registry,  # 传入工具注册表
                tool_ctx=tool_ctx,  # 传入仓库上下文
                cfg=settings,  # 传入全局配置
                client=app_state.llm_client,  # 传入测试客户端或 None
                planning_mode=req.planning_mode,  # 传入前端规划模式开关
                memory_context=memory_context,  # 注入 M4 长期记忆
                on_assistant_step=_persist_assistant_step,  # 绑定助手落库回调
                on_tool_result=_persist_tool_result,  # 绑定工具结果落库回调
                on_approval_required=_persist_pending_approval,  # 绑定 M3 HITL 审批挂起落库回调
            )

        async for evt in event_stream:  # 逐帧封装、自动记录 Span 并推向浏览器
            ev_name = evt["event"]  # 事件类型
            ev_data = evt["data"]  # 事件载荷
            if ev_name == "tool_start":  # 缓存工具入参
                tool_args_cache[str(ev_data.get("call_id") or "")] = str(ev_data.get("arguments") or "")
            elif ev_name == "tool_end":  # 工具结束时落库一条 Tool Span
                cid = str(ev_data.get("call_id") or "")
                trace.add_span(
                    step=int(ev_data.get("step") or 1),
                    span_type="tool",
                    name=str(ev_data.get("name") or "tool"),
                    status="ok" if ev_data.get("ok") else "error",
                    duration_ms=float(ev_data.get("duration_ms") or 0.0),
                    input_preview=tool_args_cache.get(cid, ""),
                    output_preview=str(ev_data.get("output") or ""),
                )
                last_llm_offset_ms = trace.elapsed_ms()  # 更新后续 LLM 起点偏移
            elif ev_name == "status" and "上下文已自动压缩" in str(ev_data.get("message") or ""):  # 记录压缩 Span
                trace.add_span(
                    step=int(ev_data.get("step") or 1),
                    span_type="compaction",
                    name="context_compactor",
                    status="ok",
                    duration_ms=1.0,
                    output_preview=str(ev_data.get("message") or ""),
                )
            elif ev_name == "error":  # 标记异常
                had_error = True
            elif ev_name == "done":  # 汇总终态指标并附带 trace_id 给前端
                interrupted = bool(ev_data.get("interrupted"))
                final_steps = int(ev_data.get("steps") or 1)
                final_usage = ev_data.get("usage")
                ev_data = {**ev_data, "trace_id": trace.trace_id}  # 附加 trace_id 供前端跳转观测
            yield format_sse(ev_name, ev_data)  # 序列化并立即发送给浏览器

        # 结束 Trace 并落库总耗时、总 Token 与估算费用
        trace_status = "interrupted" if interrupted else ("error" if had_error else "completed")  # 判定终态
        trace.finish(status=trace_status, total_steps=final_steps, usage=final_usage)  # 落库终态汇总

        # 5. 本轮完整结束后自动提炼长期记忆（测试命令、代码修改经验与用户约定），沉淀供后续新会话召回
        if settings.long_term_memory_enabled and not interrupted:  # 非挂起态执行自动提炼
            latest_messages = chat_service.load_llm_messages(req.session_id)  # 读取最新落库轨迹
            memory_manager.extract_from_turn(
                repo_root,
                session_id=req.session_id,
                user_message=req.message,
                turn_messages=latest_messages,
            )

    return StreamingResponse(  # 返回标准 SSE 流式响应对象
        event_generator(),  # 绑定异步事件流生成器
        media_type="text/event-stream",  # 声明 SSE 媒体类型
        headers={  # 设置防缓存响应头，确保代理与浏览器实时渲染每一帧
            "Cache-Control": "no-cache",  # 禁止缓存流式响应
            "Connection": "keep-alive",  # 保持长连接
            "X-Accel-Buffering": "no",  # 禁用 Nginx 等反向代理缓冲
        },
    )
