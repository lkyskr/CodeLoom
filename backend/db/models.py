"""企业级对话持久化 ORM 模型定义（严格使用跨方言标准类型，无缝兼容 MySQL / PostgreSQL / SQLite）。"""

from __future__ import annotations  # 启用延迟类型注解解析

from datetime import datetime, timezone  # 导入 UTC 时间工具，保证跨时区一致性
from typing import Any  # 导入通用类型注解

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text  # 导入跨库标准列类型
from sqlalchemy.orm import Mapped, mapped_column, relationship  # 导入 SQLAlchemy 2.0 强类型列映射工具

from backend.db.database import Base  # 导入 ORM 声明基类


def utc_now() -> datetime:
    """生成无时区偏移的 UTC 当前时间，兼容 MySQL DATETIME 与 PostgreSQL TIMESTAMP。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)  # 统一以 UTC 朴素时间落库，避免驱动时区差异


class ChatSession(Base):
    """对话会话主表（chat_sessions）：存储侧边栏会话元数据、仓库绑定与软删除状态。"""

    __tablename__ = "chat_sessions"  # 数据库物理表名
    __table_args__ = (  # 复合索引：高频加速按活跃状态 + 最近更新时间倒序分页查询
        Index("idx_chat_sessions_status_updated", "status", "updated_at"),  # 侧边栏列表索引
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
    __table_args__ = (  # 联合索引：加速单会话有序加载与按轮次聚合
        Index("idx_chat_messages_session_seq", "session_id", "seq", unique=True),  # 保证同会话内 seq 唯一且有序
        Index("idx_chat_messages_session_turn", "session_id", "turn_id"),  # 按轮次查询索引（预留给 M3 审批与 M5 Trace）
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
    content: Mapped[str | None] = mapped_column(Text, nullable=True)  # 消息正文文本（提问、回复或工具输出）
    reasoning_content: Mapped[str | None] = mapped_column(Text, nullable=True)  # 深度思考模型（如 DeepSeek-R1）思维链内容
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
