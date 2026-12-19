"""M5 可观测性控制层：提供 Trace 汇总列表与单条 Trace 瀑布流 Span 详情查询接口。"""

from __future__ import annotations  # 启用延迟类型注解解析

from typing import Any  # 导入通用类型注解

from fastapi import APIRouter, HTTPException, Query, Request  # 导入路由、异常与查询参数工具

from backend.observability import TraceManager  # 导入可观测性管理器

router = APIRouter(prefix="/api/traces", tags=["observability"])  # 创建可观测性 API 路由分组


@router.get("")
async def list_traces(
    request: Request,  # FastAPI 请求对象
    session_id: str | None = Query(default=None, description="可选按会话 ID 过滤 Trace"),  # 可选会话过滤
    limit: int = Query(default=30, ge=1, le=100, description="最多返回的 Trace 条数"),  # 条数上限
) -> dict[str, Any]:
    """查询 Trace 列表与全局聚合指标（平均步数、耗时、工具成功率、总 Token 与估算费用）。"""
    trace_manager: TraceManager = request.app.state.trace_manager  # 获取观测服务
    return trace_manager.list_traces(session_id=session_id or None, limit=limit)  # 返回概览与列表


@router.get("/{trace_id}")
async def get_trace_detail(trace_id: str, request: Request) -> dict[str, Any]:
    """查询单条 Trace 的完整元信息及有序子 Span 瀑布流详情。"""
    trace_manager: TraceManager = request.app.state.trace_manager  # 获取观测服务
    detail = trace_manager.get_trace_detail(trace_id)  # 查询详情
    if detail is None:  # 不存在报 404
        raise HTTPException(status_code=404, detail=f"Trace `{trace_id}` 不存在。")
    return detail  # 返回完整瀑布流详情
