"""企业级对话持久化 ORM 模型定义（严格使用跨方言标准类型，无缝兼容 MySQL / PostgreSQL / SQLite）。"""

from __future__ import annotations  # 启用延迟类型注解解析

from datetime import datetime, timezone  # 导入 UTC 时间工具，保证跨时区一致性
from typing import Any  # 导入通用类型注解

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text  # 导入跨库标准列类型
from sqlalchemy.dialects.mysql import MEDIUMTEXT  # 导入 MySQL 16MB 大文本类型（避免 5.7/8.0 默认 TEXT 64KB 溢出）
from sqlalchemy.orm import Mapped, mapped_column, relationship  # 导入 SQLAlchemy 2.0 强类型列映射工具

from backend.db.database import Base  # 导入 ORM 声明基类

# 跨库大文本类型：MySQL 8.0 下自动编译为 MEDIUMTEXT（16MB，防默认 TEXT 64KB 溢出），PostgreSQL/SQLite 下保持无限长 TEXT
LONG_TEXT = Text().with_variant(MEDIUMTEXT(), "mysql")

# MySQL 8.0 专用表级选项：强制 InnoDB + utf8mb4_0900_ai_ci（PG/SQLite 自动忽略）
MYSQL_TABLE_OPTS = {
    "mysql_engine": "InnoDB",  # 强制使用支持事务与外键的 InnoDB 存储引擎
    "mysql_charset": "utf8mb4",  # 支持四字节 UTF-8 与 Emoji
    "mysql_collate": "utf8mb4_0900_ai_ci",  # MySQL 8.0 原生默认 Unicode 9.0 排序规则
}


def utc_now() -> datetime:
    """生成无时区偏移的 UTC 当前时间，兼容 MySQL DATETIME 与 PostgreSQL TIMESTAMP。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)  # 统一以 UTC 朴素时间落库，避免驱动时区差异


class ChatSession(Base):
    """对话会话主表（chat_sessions）：存储侧边栏会话元数据、仓库绑定与软删除状态。"""

    __tablename__ = "chat_sessions"  # 数据库物理表名
    __table_args__ = (  # 复合索引 + MySQL 8.0 InnoDB/utf8mb4 表选项
        Index("idx_chat_sessions_status_updated", "status", "updated_at"),  # 侧边栏列表索引
        MYSQL_TABLE_OPTS,  # MySQL 专属引擎与字符集配置（PG/SQLite 自动忽略）
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # 会话唯一主键（UUID）
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="新对话")  # 会话标题（首条提问自动提炼，支持重命名）
    repo_path: Mapped[str] = mapped_column(String(500), nullable=False, default="")  # 绑定的目标代码仓库路径
    model_name: Mapped[str] = mapped_column(String(100), nullable=False, default="")  # 当前会话使用的模型名
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")  # 生命周期状态：active / deleted（软删除）
    message_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 会话内累计消息总条数
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 会话累计消耗 Token 数
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)  # 会话创建 UTC 时间
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)  # 最近活跃 UTC 时间

    # 建立与消息明细表的一对多关系，按 seq 升序加载
    messages: Mapped[list[ChatMessage]] = relationship(
        "ChatMessage",  # 目标子表模型类名
        back_populates="session",  # 反向关联属性名
        order_by="ChatMessage.seq",  # 保证消息始终严格按序号排序
        cascade="all, delete-orphan",  # 级联生命周期管理
    )


class ChatMessage(Base):
    """消息与工具调用轨迹表（chat_messages）：同时支撑大模型上下文恢复与前端三层折叠面板回放。"""

    __tablename__ = "chat_messages"  # 数据库物理表名
    __table_args__ = (  # 联合索引 + MySQL 8.0 InnoDB/utf8mb4 表选项
        Index("idx_chat_messages_session_seq", "session_id", "seq", unique=True),  # 保证同会话内 seq 唯一且有序
        Index("idx_chat_messages_session_turn", "session_id", "turn_id"),  # 按轮次查询索引（预留给 M3 审批与 M5 Trace）
        MYSQL_TABLE_OPTS,  # MySQL 专属引擎与字符集配置（PG/SQLite 自动忽略）
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 自增主键 ID
    session_id: Mapped[str] = mapped_column(  # 所属会话外键
        String(64),  # 与 chat_sessions.id 长度一致
        ForeignKey("chat_sessions.id", ondelete="CASCADE"),  # 级联外键约束
        nullable=False,  # 必填
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)  # 会话内严格递增消息序号（从 1 开始）
    turn_id: Mapped[str] = mapped_column(String(64), nullable=False)  # 所属对话轮次 ID（关联一次提问及其完整推理链）
    role: Mapped[str] = mapped_column(String(20), nullable=False)  # 消息角色：user / assistant / tool
    content: Mapped[str | None] = mapped_column(LONG_TEXT, nullable=True)  # 消息正文（MySQL 为 MEDIUMTEXT 防 64KB 溢出）
    reasoning_content: Mapped[str | None] = mapped_column(LONG_TEXT, nullable=True)  # 深度思考思维链（MySQL 为 MEDIUMTEXT）
    tool_calls_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)  # assistant 发起的 tool_calls 完整数组
    tool_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True)  # role=tool 时对应的 tool_call_id
    tool_name: Mapped[str | None] = mapped_column(String(100), nullable=True)  # role=tool 时的工具名称
    tool_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)  # 工具执行是否成功标记
    duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)  # 工具单次执行耗时（毫秒）
    step: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 所属 ReAct 推理步号
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 本步输入 Token 数
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 本步输出 Token 数
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 本步总 Token 数
    elapsed_s: Mapped[float | None] = mapped_column(Float, nullable=True)  # 最终回复步骤记录的整轮耗时（秒）
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)  # 消息落库 UTC 时间

    # 反向关联到所属会话主记录
    session: Mapped[ChatSession] = relationship("ChatSession", back_populates="messages")


class ToolApproval(Base):
    """HITL 人工审批记录表（tool_approvals）：持久化高危工具挂起状态、Diff/命令预览与人工决议。"""

    __tablename__ = "tool_approvals"  # 数据库物理表名
    __table_args__ = (  # 复合索引 + MySQL 8.0 表选项
        Index("idx_tool_approvals_session_status", "session_id", "status"),  # 按会话查待审批记录索引
        MYSQL_TABLE_OPTS,  # MySQL 专属引擎与字符集配置
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # 审批唯一 ID（UUID）
    session_id: Mapped[str] = mapped_column(  # 所属会话外键
        String(64),
        ForeignKey("chat_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    turn_id: Mapped[str] = mapped_column(String(64), nullable=False)  # 所属对话轮次 ID
    step: Mapped[int] = mapped_column(Integer, nullable=False, default=1)  # 触发审批的推理步号
    call_id: Mapped[str] = mapped_column(String(128), nullable=False)  # 对应 tool_call_id
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)  # 待审批工具名称（如 edit_file / run_shell）
    arguments_text: Mapped[str] = mapped_column(LONG_TEXT, nullable=False, default="{}")  # 原始 JSON 入参字符串
    preview_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)  # 结构化预览（Unified Diff 或命令信息）
    repo_path: Mapped[str] = mapped_column(String(500), nullable=False, default="")  # 挂起时绑定的仓库绝对路径
    planning_mode: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # 挂起时是否开启规划模式
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")  # 审批状态：pending / approved / rejected
    decision_reason: Mapped[str | None] = mapped_column(LONG_TEXT, nullable=True)  # 人工审批附言或拒绝理由
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)  # 发起审批 UTC 时间
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 人工做出决议 UTC 时间


class ProjectMemory(Base):
    """M4 跨会话项目长期记忆表（project_memories）：沉淀项目规范、测试命令与历史排坑经验。"""

    __tablename__ = "project_memories"  # 数据库物理表名
    __table_args__ = (  # 联合索引 + MySQL 8.0 表选项
        Index("idx_project_memories_repo_cat", "repo_id", "category"),  # 按仓库与类别检索索引
        MYSQL_TABLE_OPTS,  # MySQL 专属引擎与字符集配置
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # 记忆唯一 ID（UUID）
    repo_id: Mapped[str] = mapped_column(String(32), nullable=False)  # 所属代码仓库短哈希标识
    repo_path: Mapped[str] = mapped_column(String(500), nullable=False, default="")  # 仓库绝对路径
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="convention")  # 类别：test_command / convention / bugfix_lesson / architecture
    title: Mapped[str] = mapped_column(String(200), nullable=False)  # 记忆标题（同仓库同类下用于幂等去重）
    content: Mapped[str] = mapped_column(LONG_TEXT, nullable=False)  # 详细记忆内容
    source_session_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")  # 来源会话 ID
    hit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 被新会话召回命中次数
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)  # 创建 UTC 时间
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)  # 最近更新 UTC 时间


class AgentTrace(Base):
    """M5 可观测性主表（agent_traces）：记录单轮 Agent 执行的总耗时、步数、工具成功率、Token 与估算费用。"""

    __tablename__ = "agent_traces"  # 数据库物理表名
    __table_args__ = (  # 复合索引 + MySQL 8.0 表选项
        Index("idx_agent_traces_session_created", "session_id", "created_at"),  # 按会话倒序查 Trace
        MYSQL_TABLE_OPTS,  # MySQL 专属引擎与字符集配置
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # 全局唯一 trace_id
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)  # 所属对话会话 ID
    turn_id: Mapped[str] = mapped_column(String(64), nullable=False)  # 所属对话轮次 ID
    execution_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="single")  # 执行模式：single / multi_agent
    model_name: Mapped[str] = mapped_column(String(100), nullable=False, default="")  # 使用的模型名
    user_query: Mapped[str] = mapped_column(String(500), nullable=False, default="")  # 用户提问摘要
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running")  # running / completed / interrupted / error
    total_steps: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 推理总步数
    total_tool_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 工具调用总次数
    failed_tool_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 工具失败次数
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 总输入 Token
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 总输出 Token
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 总计 Token
    estimated_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # 估算费用（美元）
    duration_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # 总耗时（毫秒）
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)  # Trace 启动 UTC 时间
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # Trace 结束 UTC 时间

    # 关联下属有序子 Span 列表
    spans: Mapped[list["TraceSpan"]] = relationship(
        "TraceSpan",
        back_populates="trace",
        order_by="TraceSpan.seq",
        cascade="all, delete-orphan",
    )


class TraceSpan(Base):
    """M5 子步骤 Span 明细表（trace_spans）：记录每次 LLM 推理、工具调用、上下文压缩或审批挂起的耗时与快照。"""

    __tablename__ = "trace_spans"  # 数据库物理表名
    __table_args__ = (  # 联合索引 + MySQL 8.0 表选项
        Index("idx_trace_spans_trace_seq", "trace_id", "seq"),  # 按 trace_id 与顺序号查询
        MYSQL_TABLE_OPTS,  # MySQL 专属引擎与字符集配置
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # 自增主键
    trace_id: Mapped[str] = mapped_column(  # 所属 Trace 外键
        String(64),
        ForeignKey("agent_traces.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)  # Trace 内递增序号
    step: Mapped[int] = mapped_column(Integer, nullable=False, default=1)  # 所属推理步号
    span_type: Mapped[str] = mapped_column(String(32), nullable=False)  # 类型：llm / tool / compaction / approval
    name: Mapped[str] = mapped_column(String(120), nullable=False)  # 名称（模型名或工具名）
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ok")  # ok / error / interrupted
    start_offset_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # 相对 Trace 起点的偏移毫秒（供瀑布流绘制）
    duration_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # 当前 Span 耗时（毫秒）
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 本 Span 输入 Token
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 本 Span 输出 Token
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 本 Span 总 Token
    input_preview: Mapped[str | None] = mapped_column(LONG_TEXT, nullable=True)  # 入参摘要快照
    output_preview: Mapped[str | None] = mapped_column(LONG_TEXT, nullable=True)  # 输出摘要快照
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)  # 记录 UTC 时间

    # 反向关联主 Trace
    trace: Mapped[AgentTrace] = relationship("AgentTrace", back_populates="spans")
