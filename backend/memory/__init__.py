"""M4 分层记忆包入口：导出跨会话项目长期记忆管理器。"""

from backend.memory.long_term import LongTermMemoryManager  # 导入长期记忆管理器

# 声明本包对外暴露的公共符号列表
__all__ = ["LongTermMemoryManager"]
