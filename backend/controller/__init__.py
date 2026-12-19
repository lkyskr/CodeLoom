"""API 控制器包入口：汇总并导出所有 FastAPI 子路由。"""

from backend.controller.approval_controller import router as approval_router  # 导入 M3 HITL 审批与恢复路由
from backend.controller.chat_controller import router as chat_router  # 导入对话与会话路由
from backend.controller.m4_controller import router as m4_router  # 导入 M4 长期记忆与 MCP 管理路由
from backend.controller.observability_controller import router as observability_router  # 导入 M5 Trace 观测路由
from backend.controller.rag_controller import router as rag_router  # 导入 M2 知识库与混合检索路由
from backend.controller.system_controller import router as system_router  # 导入系统状态与配置路由

# 声明本包对外暴露的全部路由对象
__all__ = ["approval_router", "chat_router", "m4_router", "observability_router", "rag_router", "system_router"]
