"""数据访问层（Repository / DAO）包入口。"""

from backend.repository.chat_repository import ChatRepository  # 导入对话持久化仓储类

# 声明本包对外暴露的公共符号列表
__all__ = ["ChatRepository"]
