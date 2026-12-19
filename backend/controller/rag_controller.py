"""代码知识库控制层（M2）：提供索引状态查询、一键全量/增量建库（同步 & SSE 进度流）与混合检索接口。"""

from __future__ import annotations  # 启用延迟类型注解解析

import asyncio  # 导入异步事件循环工具用于在后台线程执行建库并实时推送 SSE 进度
from collections.abc import AsyncGenerator  # 导入异步生成器类型注解
from typing import Any  # 导入通用类型注解

from fastapi import APIRouter, HTTPException, Query, Request  # 导入路由、HTTP 异常与查询参数工具
from fastapi.responses import StreamingResponse  # 导入流式响应类实现建库进度 SSE 推送

from backend.config import settings  # 导入全局配置单例
from backend.rag import CodebaseIndexer, HybridRetriever  # 导入索引器与混合检索器类型
from backend.schemas import (  # 导入知识库接口请求与响应校验模型
    RagIndexRequest,
    RagIndexSummaryResponse,
    RagSearchRequest,
    RagSearchResponse,
    RagStatusResponse,
)
from backend.utils import format_sse  # 导入标准 SSE 帧格式化工具

router = APIRouter(prefix="/api/rag", tags=["rag"])  # 创建知识库 API 路由分组


@router.get("/status", response_model=RagStatusResponse)
async def get_rag_status(
    request: Request,  # FastAPI 请求对象
    repo_path: str | None = Query(default=None, description="目标代码仓库路径（留空使用默认仓库）"),  # 可选仓库路径
) -> RagStatusResponse:
    """查询指定仓库的 Qdrant 连通状态、已索引文件数、代码块数及语言分布。"""
    indexer: CodebaseIndexer = request.app.state.indexer  # 读取应用级索引器实例
    target_root = settings.resolve_repo_path(repo_path)  # 解析规范化绝对路径
    status_dict = await asyncio.to_thread(indexer.get_index_status, target_root)  # 在线程池中查询避免阻塞事件循环
    return RagStatusResponse(**status_dict)  # 校验并返回状态响应


@router.post("/index", response_model=RagIndexSummaryResponse)
async def index_codebase(req: RagIndexRequest, request: Request) -> RagIndexSummaryResponse:
    """同步触发指定仓库的全量重建或基于文件 Hash 的增量索引更新。"""
    indexer: CodebaseIndexer = request.app.state.indexer  # 读取应用级索引器
    target_root = settings.resolve_repo_path(req.repo_path)  # 解析目标仓库路径
    if not target_root.exists() or not target_root.is_dir():  # 校验仓库目录合法性
        raise HTTPException(status_code=400, detail=f"目标代码仓库路径不存在或不是目录：{target_root}")  # 路径无效报 400
    try:  # 在后台线程执行切分、向量化与 Qdrant 写入
        summary = await asyncio.to_thread(
            indexer.index_repository,
            target_root,
            full_rebuild=req.full_rebuild,
        )
        return RagIndexSummaryResponse(**summary)  # 返回详细建库统计
    except ValueError as exc:  # 维度不匹配或路径错误返回 400
        raise HTTPException(status_code=400, detail=str(exc)) from exc  # 透传友好提示
    except Exception as exc:  # Qdrant 未启动等外部服务错误返回 503
        raise HTTPException(
            status_code=503,
            detail=f"知识库建库失败，请确认 Qdrant 服务（{settings.qdrant_url}）已启动：{type(exc).__name__}: {exc}",
        ) from exc  # 返回服务不可用提示


@router.post("/index/stream")
async def index_codebase_stream(req: RagIndexRequest, request: Request) -> StreamingResponse:
    """通过 SSE 实时推送代码库建库进度（scanning / diffing / indexing / done / error）。"""
    indexer: CodebaseIndexer = request.app.state.indexer  # 读取索引器实例
    target_root = settings.resolve_repo_path(req.repo_path)  # 解析目标仓库路径

    async def event_generator() -> AsyncGenerator[str, None]:
        """内部异步生成器：将同步线程中的进度回调通过 asyncio.Queue 实时转发为 SSE 帧。"""
        if not target_root.exists() or not target_root.is_dir():  # 校验路径存在性
            yield format_sse("error", {"message": f"目标代码仓库路径不存在或不是目录：{target_root}"})  # 推送错误
            return  # 提前终止流

        loop = asyncio.get_running_loop()  # 获取当前异步事件循环
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()  # 线程安全进度事件队列

        def _on_progress(payload: dict[str, Any]) -> None:
            """工作线程进度回调：线程安全地将进度帧投递到异步队列。"""
            event_name = "done" if payload.get("stage") == "done" else "progress"  # 区分进度事件与完成事件
            loop.call_soon_threadsafe(queue.put_nowait, (event_name, payload))  # 跨线程入队

        def _worker() -> None:
            """在工作线程中执行建库，结束后向队列投递哨兵 None。"""
            try:  # 执行建库并捕获异常转为 error 事件
                indexer.index_repository(
                    target_root,
                    full_rebuild=req.full_rebuild,
                    on_progress=_on_progress,
                )
            except Exception as exc:  # 捕获建库或 Qdrant 断连异常
                loop.call_soon_threadsafe(
                    queue.put_nowait,
                    ("error", {"message": f"建库失败：{type(exc).__name__}: {exc}"}),
                )
            finally:  # 无论成功失败都投递结束哨兵
                loop.call_soon_threadsafe(queue.put_nowait, None)  # 通知消费者结束

        worker_task = asyncio.create_task(asyncio.to_thread(_worker))  # 启动后台建库线程任务
        try:  # 持续消费进度队列并推送 SSE 帧
            while True:  # 循环读取事件
                item = await queue.get()  # 等待下一条进度帧
                if item is None:  # 收到哨兵表示工作线程已退出
                    break  # 结束流
                ev_name, ev_data = item  # 解包事件名与载荷
                yield format_sse(ev_name, ev_data)  # 格式化并推送 SSE 帧
        finally:  # 确保后台任务完全回收
            await worker_task  # 等待线程任务退出

    return StreamingResponse(  # 返回标准 SSE 流式响应
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",  # 禁止缓存
            "Connection": "keep-alive",  # 保持长连接
            "X-Accel-Buffering": "no",  # 禁用反向代理缓冲
        },
    )


@router.post("/search", response_model=RagSearchResponse)
async def search_codebase_api(req: RagSearchRequest, request: Request) -> RagSearchResponse:
    """直接调试混合检索（Vector + BM25 + RRF + Rerank），返回带精确行号引用的代码片段。"""
    retriever: HybridRetriever = request.app.state.retriever  # 读取应用级混合检索器
    target_root = settings.resolve_repo_path(req.repo_path)  # 解析目标仓库路径
    try:  # 在工作线程执行混合检索
        hits = await asyncio.to_thread(
            retriever.search,
            repo_root=target_root,
            query=req.query,
            path_prefix=req.path_prefix,
            language=req.language,
            top_k=req.top_k,
            enable_rerank=req.enable_rerank,
        )
        hit_dicts = [h.to_dict() for h in hits]  # 转为标准字典列表
        return RagSearchResponse(  # 组装响应体
            query=req.query,
            repo_path=str(target_root),
            total=len(hit_dicts),
            hits=hit_dicts,
        )
    except Exception as exc:  # Qdrant 异常返回 503
        raise HTTPException(
            status_code=503,
            detail=f"知识库检索失败，请确认 Qdrant 服务（{settings.qdrant_url}）已启动：{type(exc).__name__}: {exc}",
        ) from exc
