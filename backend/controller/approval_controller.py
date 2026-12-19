"""M3 HITL 人工审批控制层：提供待审批查询与审批决议后的 SSE 断点恢复执行接口。"""

from __future__ import annotations  # 启用延迟类型注解解析

import time  # 导入计时器统计获批工具执行耗时
from collections.abc import AsyncGenerator  # 导入异步生成器类型注解
from pathlib import Path  # 导入 Path 类解析仓库路径
from typing import Any  # 导入通用类型注解

from fastapi import APIRouter, HTTPException, Query, Request  # 导入路由、HTTP 异常与查询参数工具
from fastapi.responses import StreamingResponse  # 导入流式响应类实现审批后 SSE 恢复推送

from backend.agent.loop import run_agent_loop  # 导入原生 ReAct 流式执行器
from backend.config import settings  # 导入全局配置单例
from backend.schemas import ApprovalDecisionRequest, ApprovalItemResponse  # 导入审批请求/响应模型
from backend.service import ApprovalService, ChatService  # 导入审批与对话服务
from backend.tools import ToolContext  # 导入工具运行时上下文
from backend.utils import format_sse  # 导入 SSE 帧格式化工具

router = APIRouter(prefix="/api/approvals", tags=["approvals"])  # 创建 HITL 审批路由分组


@router.get("", response_model=list[ApprovalItemResponse])
async def list_approvals(
    request: Request,  # FastAPI 请求对象
    session_id: str = Query(..., min_length=1, description="目标会话 ID"),  # 必填会话 ID
    status: str | None = Query(default="pending", description="可选按状态过滤：pending / approved / rejected"),  # 状态过滤
) -> list[ApprovalItemResponse]:
    """查询指定会话下的审批记录列表（默认返回 pending 待审批项）。"""
    approval_service: ApprovalService = request.app.state.approval_service  # 读取审批服务
    items = approval_service.list_approvals(session_id, status=status or None)  # 查询数据库
    return [ApprovalItemResponse(**item) for item in items]  # 校验并返回列表


@router.post("/{approval_id}")
async def decide_and_resume(
    approval_id: str,  # 待审批记录 ID
    req: ApprovalDecisionRequest,  # 人工审批决议（批准/拒绝 + 可选理由）
    request: Request,  # FastAPI 请求对象
) -> StreamingResponse:
    """提交人工审批决议（批准或拒绝），以 SSE 流无缝恢复 Agent 后续推理与测试自愈循环。"""
    app_state = request.app.state  # 读取应用状态
    approval_service: ApprovalService = app_state.approval_service  # 审批服务
    chat_service: ChatService = app_state.chat_service  # 对话持久化服务

    # 1. 先同步校验并落库审批决议（不存在报 404，重复操作报 409）
    try:  # 落库人工决议
        decided = approval_service.decide_approval(
            approval_id,
            approved=req.approved,
            reason=req.reason,
        )
    except ValueError as exc:  # 已处理过的审批拦截重复提交
        raise HTTPException(status_code=409, detail=str(exc)) from exc  # 返回 409 冲突
    if decided is None:  # 审批记录不存在
        raise HTTPException(status_code=404, detail=f"审批记录 `{approval_id}` 不存在。")  # 返回 404

    session_id = decided["session_id"]  # 所属会话 ID
    turn_id = decided["turn_id"]  # 所属轮次 ID
    step = int(decided["step"])  # 挂起时的推理步号
    call_id = decided["call_id"]  # 关联的 tool_call_id
    tool_name = decided["tool_name"]  # 目标工具名
    raw_args = decided["arguments"]  # 原始 JSON 参数文本
    repo_root = Path(decided["repo_path"]).resolve() if decided["repo_path"] else settings.resolve_repo_path()  # 仓库目录
    planning_mode = bool(decided.get("planning_mode", False))  # 继承挂起前的规划模式

    async def resume_generator() -> AsyncGenerator[str, None]:
        """内部异步生成器：先执行获批工具或写入拒绝观测，再从数据库还原上下文恢复 Agent Loop。"""
        tool_ctx = ToolContext(  # 构建工具运行上下文
            repo_root=repo_root,
            max_output_chars=settings.max_tool_output_chars,
        )

        # 2. 尝试还原挂起前的步骤清单，并将 waiting_approval 恢复为 in_progress 继续转圈 Loading
        restored_plan_steps: list[dict[str, Any]] = []  # 待继承的步骤清单
        detail = chat_service.get_session_detail(session_id)  # 查询当前会话聚合视图
        if detail and detail.get("messages"):  # 从最新一条助手气泡提取已保存的步骤清单
            for msg in reversed(detail["messages"]):  # 倒序查找本轮助手气泡
                if msg.get("role") == "assistant" and msg.get("planSteps"):  # 找到非空步骤清单
                    restored_plan_steps = [dict(s) for s in msg["planSteps"]]  # 复制列表
                    break  # 跳出查找
        if restored_plan_steps:  # 将等待审批态恢复为执行中
            for s_item in restored_plan_steps:  # 遍历步骤
                if s_item.get("status") == "waiting_approval":  # 命中挂起步
                    s_item["status"] = "in_progress"  # 恢复蓝色 Loading 转圈
            yield format_sse("plan_update", {"steps": restored_plan_steps, "step": step})  # 推送恢复状态

        # 3. 执行获批工具，或将人工拒绝理由构造为 Observation 回传给 Agent
        t0 = time.perf_counter()  # 记录工具执行起始时间
        if req.approved:  # 人工批准：立即执行高危工具（写入 Diff 或运行受控终端命令）
            yield format_sse(
                "status",
                {"step": step, "max_steps": settings.max_agent_steps, "message": f"人工已批准，正在执行 {tool_name}..."},
            )
            ok, output = await app_state.registry.execute(tool_name, raw_args, tool_ctx)  # 真正执行工具
        else:  # 人工拒绝：不执行工具，将拒绝理由清晰回传给 Agent 供其调整方案
            ok = False  # 标记本次工具未执行
            reason_text = req.reason.strip() or "用户未提供具体说明"  # 提取拒绝理由
            output = (
                f"人工审批已拒绝执行 `{tool_name}`。用户给出的理由：{reason_text}。"
                "请尊重用户的决定，不要重复发起完全相同的操作；请根据理由调整修改方案或向用户说明下一步建议。"
            )
        duration_ms = round((time.perf_counter() - t0) * 1000, 1)  # 计算执行耗时

        # 推送 tool_end 刷新前端工具卡片并实时落库 role="tool" Observation
        yield format_sse(
            "tool_end",
            {
                "step": step,
                "call_id": call_id,
                "name": tool_name,
                "ok": ok,
                "output": output,
                "duration_ms": duration_ms,
            },
        )
        chat_service.record_tool_result(
            session_id=session_id,
            turn_id=turn_id,
            step=step,
            call_id=call_id,
            tool_name=tool_name,
            ok=ok,
            output=output,
            duration_ms=duration_ms,
        )

        # 4. 从数据库重新加载完整多轮上下文（已包含刚才写入的 tool Observation），无缝恢复 Agent Loop
        history = chat_service.load_llm_messages(session_id)  # 加载权威上下文

        def _persist_assistant_step(**kwargs: Any) -> None:
            """实时落库恢复后的每步助手输出。"""
            chat_service.record_assistant_step(session_id=session_id, turn_id=turn_id, **kwargs)

        def _persist_tool_result(**kwargs: Any) -> None:
            """实时落库恢复后的每次工具 Observation。"""
            chat_service.record_tool_result(session_id=session_id, turn_id=turn_id, **kwargs)

        def _persist_pending_approval(**kwargs: Any) -> dict[str, Any]:
            """若恢复后再次触发需要审批的高危工具（例如改完代码后申请 run_shell 跑 pytest），继续挂起落库。"""
            return approval_service.create_pending_approval(
                session_id=session_id,
                turn_id=turn_id,
                repo_path=str(repo_root),
                planning_mode=planning_mode,
                **kwargs,
            )

        async for evt in run_agent_loop(
            messages=history,
            registry=app_state.registry,
            tool_ctx=tool_ctx,
            cfg=settings,
            client=app_state.llm_client,
            planning_mode=planning_mode,
            start_step=step + 1,  # 从挂起步的下一步继续推进
            initial_plan_steps=restored_plan_steps,  # 继承最新步骤清单
            on_assistant_step=_persist_assistant_step,
            on_tool_result=_persist_tool_result,
            on_approval_required=_persist_pending_approval,
        ):
            yield format_sse(evt["event"], evt["data"])  # 逐帧推向浏览器

    return StreamingResponse(  # 返回标准 SSE 流式响应
        resume_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
