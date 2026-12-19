"""对话、会话管理与系统配置接口的数据模型定义模块。"""

from typing import Any, Literal  # 导入通用类型注解 Any 与字面量联合类型 Literal
from pydantic import BaseModel, Field  # 导入 Pydantic 数据校验基类与字段描述工具


class ChatRequest(BaseModel):
    """前端发起流式对话请求（POST /api/chat/stream）的入参模型。"""

    session_id: str = Field(..., min_length=1, max_length=64, description="会话唯一标识，用于关联多轮对话历史")  # 必填会话 ID
    message: str = Field(..., min_length=1, description="用户当前输入的问题文本")  # 必填用户消息
    repo_path: str | None = Field(  # 可选目标仓库路径，为空时回退到全局默认配置
        default=None,  # 默认值为 None
        description="目标代码仓库路径（为空时使用 .env 中的 DEFAULT_REPO_PATH）",  # 字段说明
    )
    planning_mode: bool = Field(  # M3 规划模式开关：开启后强约束 Agent 第 1 步先输出步骤清单
        default=False,  # 默认关闭（由模型按复杂度自主决定）
        description="是否开启规划模式（强制先调用 update_plan 拆解步骤再逐步执行）",  # 字段说明
    )
    execution_mode: Literal["single", "multi_agent"] = Field(  # M4 执行模式：单 Agent ReAct 或 Planner->Coder->Reviewer 多智能体
        default="single",  # 默认单 Agent 模式
        description="执行编排模式：single（单 Agent）或 multi_agent（Planner → Coder → Reviewer）",  # 字段说明
    )


class CreateSessionRequest(BaseModel):
    """显式创建新会话（POST /api/sessions）的入参模型。"""

    session_id: str | None = Field(default=None, max_length=64, description="可选自定义会话 UUID")  # 可选会话 ID
    title: str = Field(default="新对话", min_length=1, max_length=200, description="初始会话标题")  # 初始标题
    repo_path: str | None = Field(default=None, description="绑定的目标仓库路径")  # 绑定仓库


class RenameSessionRequest(BaseModel):
    """重命名会话标题（PATCH /api/sessions/{session_id}）的入参模型。"""

    title: str = Field(..., min_length=1, max_length=200, description="新的会话标题")  # 必填新标题


class SessionSummary(BaseModel):
    """会话列表单项摘要模型（供左侧历史会话栏渲染）。"""

    id: str  # 会话唯一主键
    title: str  # 会话标题
    repo_path: str  # 绑定的目标代码仓库路径
    model_name: str  # 使用模型名称
    status: str  # 会话状态（active / deleted）
    message_count: int  # 累计消息数
    total_tokens: int  # 累计消耗 Token 数
    created_at: str  # 创建时间 ISO 字符串
    updated_at: str  # 最近活跃时间 ISO 字符串


class SessionListResponse(BaseModel):
    """分页查询历史会话列表（GET /api/sessions）的响应模型。"""

    items: list[SessionSummary]  # 当前页会话摘要列表
    total: int  # 活跃会话总数


class SessionDetailResponse(BaseModel):
    """查询单会话完整历史记录（GET /api/sessions/{session_id}/messages）的响应模型。"""

    session: SessionSummary  # 会话主记录元数据
    messages: list[dict[str, Any]]  # 聚合还原后的前端展示消息列表（含三层折叠思考过程）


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
    db_dialect: str  # 当前连接的数据库方言（mysql / postgresql / sqlite）
    tools: list[ToolInfo]  # 当前已挂载的全部工具元信息列表


# 定义统一 SSE 事件类型集合（含 M1 思维链/正文/工具与 M3 动态规划/人工审批事件）
SSEEventType = Literal[
    "status", "reasoning", "delta", "tool_start", "tool_end",
    "plan_update", "approval_required", "error", "done",
]
