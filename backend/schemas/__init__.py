"""接口数据模型包入口：统一对外导出请求、响应、会话管理与 SSE 事件模型。"""

from backend.schemas.chat import (  # 导入对话、会话列表与系统配置模型
    ChatRequest,
    ConfigResponse,
    CreateSessionRequest,
    RenameSessionRequest,
    SSEEventType,
    SessionDetailResponse,
    SessionListResponse,
    SessionSummary,
    ToolInfo,
)

from backend.schemas.approval import (  # 导入 M3 HITL 人工审批数据模型
    ApprovalDecisionRequest,
    ApprovalItemResponse,
)
from backend.schemas.m4 import (  # 导入 M4 长期记忆与 MCP 数据模型
    ConnectMCPRequest,
    CreateMemoryRequest,
    MCPServerResponse,
    MemoryItemResponse,
)
from backend.schemas.rag import (  # 导入 M2 知识库索引与混合检索数据模型
    RagIndexRequest,
    RagIndexSummaryResponse,
    RagSearchRequest,
    RagSearchResponse,
    RagStatusResponse,
)

# 声明本包对外暴露的公共符号列表
__all__ = [
    "ApprovalDecisionRequest",
    "ApprovalItemResponse",
    "ChatRequest",
    "ConfigResponse",
    "ConnectMCPRequest",
    "CreateMemoryRequest",
    "CreateSessionRequest",
    "MCPServerResponse",
    "MemoryItemResponse",
    "RagIndexRequest",
    "RagIndexSummaryResponse",
    "RagSearchRequest",
    "RagSearchResponse",
    "RagStatusResponse",
    "RenameSessionRequest",
    "SSEEventType",
    "SessionDetailResponse",
    "SessionListResponse",
    "SessionSummary",
    "ToolInfo",
]
