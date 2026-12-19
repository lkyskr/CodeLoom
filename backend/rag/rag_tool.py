"""Agentic RAG 工具封装模块：将混合检索能力注册为 Agent 可自主调用的 `search_codebase` 工具。"""

from __future__ import annotations  # 启用延迟类型注解解析

from pydantic import BaseModel, Field  # 导入 Pydantic 入参校验模型

from backend.rag.retriever import HybridRetriever  # 导入混合检索引擎
from backend.tools.registry import ToolContext, ToolRegistry  # 导入工具上下文与注册表


class SearchCodebaseArgs(BaseModel):
    """`search_codebase` 工具入参校验模型。"""

    query: str = Field(  # 自然语言业务概念、架构问题或代码符号关键词
        ...,
        min_length=1,
        description="检索查询词，可以是业务概念（如“SSE 流式对话与数据库持久化”）或具体函数/类关键词",
    )
    path_prefix: str = Field(  # 可选路径前缀过滤
        default="",
        description="可选相对路径前缀过滤（例如 `backend/agent` 或 `frontend/src`），留空表示搜索全仓库",
    )
    language: str = Field(  # 可选编程语言过滤
        default="",
        description="可选编程语言过滤（如 `python`、`javascript`、`vue`、`markdown`），留空表示不限",
    )
    top_k: int = Field(  # 返回结果条数
        default=5,
        ge=1,
        le=12,
        description="返回最相关的代码块数量（1~12，默认 5）",
    )


def format_search_hits_for_agent(query: str, hits: list[dict], *, not_indexed_hint: bool = False) -> str:
    """将混合检索命中结果格式化为结构清晰的文本 Observation，便于大模型精准引用行号。"""
    if not_indexed_hint:  # 仓库尚未建库时主动引导模型降级使用 grep_search / list_dir
        return (
            f"知识库中尚未找到当前仓库的索引记录（查询：`{query}`）。\n"
            "建议提示用户先在右上角「知识库管理」面板点击“一键建库”，"
            "同时你现在可以直接改用 `list_dir`、`grep_search` 和 `read_file` 继续调研代码。"
        )
    if not hits:  # 已建库但当前条件无命中时提示改写 Query 或放宽过滤
        return (
            f"在知识库中未检索到与 `{query}` 匹配的代码片段。"
            "你可以尝试改写查询词、去掉 path_prefix/language 过滤条件，或改用 `grep_search` 精确搜索。"
        )

    lines: list[str] = [  # 组装带精确引用的结构化代码片段报告
        f"共检索到 {len(hits)} 个高相关代码片段（混合检索 Vector + BM25 + RRF + Rerank）：",
    ]
    for idx, hit in enumerate(hits, start=1):  # 逐条渲染引用元数据与带行号代码片段
        scores = hit.get("scores", {})  # 提取各阶段得分
        header = (  # 构造单条命中标题行
            f"\n--- [{idx}] {hit['citation']} | 符号: {hit['symbol_name']} | "
            f"语言: {hit['language']} | 得分: {scores.get('final', 0):.4f} "
            f"(vec={scores.get('vector', 0):.3f}, bm25={scores.get('bm25', 0):.2f}) ---"
        )
        lines.append(header)  # 追加标题
        code_lines = str(hit.get("content", "")).splitlines()  # 按行拆分正文以附加真实行号
        start_ln = int(hit.get("start_line", 1))  # 起始行号
        for offset, text_line in enumerate(code_lines):  # 逐行拼接 `行号 | 源码`
            lines.append(f"{start_ln + offset:>4d} | {text_line}")  # 输出带精确行号的源码行
    return "\n".join(lines)  # 合并为完整 Observation 字符串


def register_rag_tools(registry: ToolRegistry, retriever: HybridRetriever) -> None:
    """将 Agentic RAG 工具 `search_codebase` 注册到全局 ToolRegistry。"""

    @registry.register(
        name="search_codebase",  # 工具名称
        description=(
            "基于 Qdrant 向量语义检索 + BM25 关键词检索 + RRF 融合 + Rerank 精排的混合代码知识库检索工具。"
            "适合回答模糊业务概念、架构流程、跨文件职责定位等问题，返回带 `[文件路径:起止行号]` 的代码片段。"
            "可与 `grep_search`（精确符号）和 `read_file`（精读上下文）组合使用。"
        ),
        args_model=SearchCodebaseArgs,  # 绑定参数模型
    )
    def search_codebase(args: SearchCodebaseArgs, ctx: ToolContext) -> str:
        """执行混合代码知识库检索并返回带精确行号引用的代码片段。"""
        try:  # 保护 Qdrant 未启动等外部服务异常，转化为可读提示让 Agent 自动降级
            status = retriever.indexer.get_index_status(ctx.repo_root)  # 检查连接状态与索引量
            if not status["qdrant_connected"]:  # Qdrant 服务未启动时给出优雅降级指引
                return (
                    f"知识库向量服务（{status['qdrant_url']}）当前未连通：{status['qdrant_error']}。\n"
                    "请先改用 `list_dir`、`grep_search` 和 `read_file` 工具直接调研本地代码仓库。"
                )
            if status["total_chunks"] == 0:  # Qdrant 已连通但该仓库尚未建库
                return format_search_hits_for_agent(args.query, [], not_indexed_hint=True)  # 返回未建库引导

            hits = retriever.search(  # 执行完整混合检索与精排
                repo_root=ctx.repo_root,
                query=args.query,
                path_prefix=args.path_prefix,
                language=args.language,
                top_k=args.top_k,
            )
            hit_dicts = [h.to_dict() for h in hits]  # 转为标准字典列表
            return format_search_hits_for_agent(args.query, hit_dicts)  # 格式化返回给大模型
        except Exception as exc:  # 兜底捕获意外异常，不崩溃主循环
            return (
                f"知识库检索执行异常：{type(exc).__name__}: {exc}。"
                "请改用 `grep_search` 与 `read_file` 继续完成代码分析。"
            )
