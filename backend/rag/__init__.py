"""代码级知识库与 Agentic RAG 包入口（M2）：导出切分、向量化、索引、混合检索与工具注册接口。"""

from backend.rag.chunker import (  # 导出切分器与文件哈希工具
    CodeChunk,
    chunk_file,
    compute_file_hash,
    compute_repo_id,
    scan_repo_files,
)
from backend.rag.embeddings import (  # 导出向量化抽象与工厂函数
    BaseEmbedder,
    LocalHashEmbedder,
    OpenAIEmbedder,
    create_embedder,
    tokenize_code_text,
)
from backend.rag.indexer import CodebaseIndexer  # 导出 Qdrant 增量索引引擎
from backend.rag.rag_tool import register_rag_tools  # 导出 Agentic RAG 工具注册函数
from backend.rag.retriever import HybridRetriever, SearchHit  # 导出混合检索器与命中模型

# 声明本包对外暴露的公共符号列表
__all__ = [
    "BaseEmbedder",
    "CodeChunk",
    "CodebaseIndexer",
    "HybridRetriever",
    "LocalHashEmbedder",
    "OpenAIEmbedder",
    "SearchHit",
    "chunk_file",
    "compute_file_hash",
    "compute_repo_id",
    "create_embedder",
    "register_rag_tools",
    "scan_repo_files",
    "tokenize_code_text",
]
