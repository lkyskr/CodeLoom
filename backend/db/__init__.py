"""数据库基础设施包入口：统一导出 Base、DatabaseManager 与 ORM 模型。"""

from backend.db.database import Base, DatabaseManager  # 导入声明基类与连接管理器
from backend.db.models import AgentTrace, ChatMessage, ChatSession, ProjectMemory, ToolApproval, TraceSpan  # 导入全部 ORM 模型

# 声明本包对外暴露的公共数据库对象
__all__ = [
    "AgentTrace",
    "Base",
    "ChatMessage",
    "ChatSession",
    "DatabaseManager",
    "ProjectMemory",
    "ToolApproval",
    "TraceSpan",
]
