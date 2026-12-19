"""后端 HTTP 接口与 SSE 事件的数据模型定义模块。"""

from typing import Any, Literal  # 导入通用类型注解 Any 与字面量联合类型 Literal
from pydantic import BaseModel, Field  # 导入 Pydantic 数据校验基类与字段描述工具


class ChatRequest(BaseModel):
    """前端发起流式对话请求（POST /api/chat/stream）的入参模型。"""

    session_id: str = Field(..., min_length=1, description="会话唯一标识，用于关联多轮对话历史")  # 必填会话 ID
    message: str = Field(..., min_length=1, description="用户当前输入的问题文本")  # 必填用户消息
    repo_path: str | None = Field(  # 可选目标仓库路径，为空时回退到全局默认配置
        default=None,  # 默认值为 None
        description="目标代码仓库路径（为空时使用 .env 中的 DEFAULT_REPO_PATH）",  # 字段说明
    )


class ToolInfo(BaseModel):
    """向前端展示单个已注册工具元信息的响应模型。"""

    name: str  # 工具唯一名称（如 read_file）
    description: str  # 工具功能描述
    requires_approval: bool = False  # 是否需要人工审批（M3 HITL 预留）
    parameters: dict[str, Any]  # 工具的 JSON Schema 入参定义


class ConfigResponse(BaseModel):
    """前端查询后端运行状态与工具列表（GET /api/config）的响应模型。"""

    llm_configured: bool  # 是否已配置有效的 LLM API Key
    llm_model: str  # 当前使用的大模型名称
    llm_base_url: str  # 当前配置的模型 API 基础地址
    default_repo_path: str  # 默认目标代码仓库的绝对路径
    max_agent_steps: int  # 单轮对话最大推理步数上限
    tools: list[ToolInfo]  # 当前已挂载的全部工具元信息列表


# 定义统一 SSE 事件类型集合（新增 reasoning 支持深度思考模型的思维链流式推送）
SSEEventType = Literal["status", "reasoning", "delta", "tool_start", "tool_end", "error", "done"]
