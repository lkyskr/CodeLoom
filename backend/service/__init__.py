"""业务逻辑层（Service）包入口。"""

from backend.service.chat_service import ChatService  # 导入对话持久化业务服务类

# 声明本包对外暴露的公共服务类
__all__ = ["ChatService"]
