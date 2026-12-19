"""M2 代码知识库与混合检索接口的数据模型定义模块。"""

from typing import Any  # 导入通用类型注解
from pydantic import BaseModel, Field  # 导入 Pydantic 数据校验基类与字段描述工具


class RagIndexRequest(BaseModel):
    """触发知识库全量或增量建库（POST /api/rag/index 与 /api/rag/index/stream）的入参模型。"""

    repo_path: str | None = Field(  # 目标代码仓库路径，为空时使用后端默认路径
        default=None,
        description="待建立索引的代码仓库路径（留空使用 DEFAULT_REPO_PATH）",
    )
    full_rebuild: bool = Field(  # 是否清空该仓库旧向量后全量重建
        default=False,
        description="是否强制全量重建索引（False 为基于文件 SHA-256 Hash 的增量更新）",
    )


class RagStatusResponse(BaseModel):
    """查询指定代码仓库知识库索引状态（GET /api/rag/status）的响应模型。"""

    repo_path: str  # 规范化仓库绝对路径
    repo_id: str  # 仓库唯一短标识
    collection: str  # Qdrant 集合名
    qdrant_url: str  # Qdrant 服务地址
    qdrant_connected: bool  # 是否成功连通 Qdrant
    qdrant_error: str = ""  # 未连通时的错误说明
    embedding_provider: str  # 向量化提供方（local / openai）
    embedding_model: str  # 当前使用的 Embedding 模型名
    rerank_enabled: bool  # 是否开启 Rerank 精排
    indexed_files: int  # 已索引文件总数
    total_chunks: int  # 已索引代码块总数
    languages: dict[str, int]  # 各编程语言代码块计数分布
    last_indexed_at: str = ""  # 最近一次索引完成时间（UTC ISO）


class RagIndexSummaryResponse(BaseModel):
    """单次建库完成后的统计摘要响应模型。"""

    repo_path: str  # 目标仓库路径
    repo_id: str  # 仓库唯一标识
    collection: str  # Qdrant 集合名称
    full_rebuild: bool  # 是否为全量重建
    total_files: int  # 仓库可索引文件总数
    indexed_files: int  # 索引完成后库内已索引文件数
    added_files: int  # 本次新增索引文件数
    updated_files: int  # 本次内容变化重算文件数
    deleted_files: int  # 本次从向量库清理的已删文件数
    skipped_files: int  # 本次哈希未变跳过的文件数
    written_chunks: int  # 本次新写入向量库的代码块数
    total_chunks: int  # 索引完成后库内总代码块数
    duration_ms: float  # 本次建库耗时（毫秒）
    last_indexed_at: str  # 本次完成时间（UTC ISO）


class RagSearchRequest(BaseModel):
    """直接调用知识库混合检索（POST /api/rag/search）的入参模型。"""

    query: str = Field(..., min_length=1, description="自然语言业务问题或代码关键词")  # 必填查询词
    repo_path: str | None = Field(default=None, description="目标仓库路径（留空使用默认仓库）")  # 可选仓库路径
    path_prefix: str = Field(default="", description="可选相对路径前缀过滤（如 backend/agent）")  # 路径前缀
    language: str = Field(default="", description="可选编程语言过滤（如 python / vue）")  # 语言过滤
    top_k: int = Field(default=5, ge=1, le=20, description="返回最相关代码块条数")  # 返回条数
    enable_rerank: bool | None = Field(default=None, description="是否开启 Rerank 精排（为空跟随全局配置）")  # 精排开关


class RagSearchResponse(BaseModel):
    """知识库混合检索响应模型，返回命中列表与引用元信息。"""

    query: str  # 原始查询词
    repo_path: str  # 目标仓库路径
    total: int  # 命中条数
    hits: list[dict[str, Any]]  # 命中代码块详情列表（含 citation、symbol_name、scores 与 content）
