"""对话持久化数据访问层（DAO）：封装 chat_sessions 与 chat_messages 的标准 CRUD 操作。"""

from __future__ import annotations  # 启用延迟类型注解解析

from typing import Any  # 导入通用类型注解

from sqlalchemy import desc, func, select  # 导入 SQLAlchemy 2.0 查询构造器与聚合函数
from sqlalchemy.orm import Session  # 导入数据库事务会话类型

from backend.db.models import ChatMessage, ChatSession, utc_now  # 导入 ORM 表模型与 UTC 时间辅助函数


class ChatRepository:
    """对话会话与消息表的无状态数据访问对象（所有方法接收外部事务 Session）。"""

    def get_active_session(self, db: Session, session_id: str) -> ChatSession | None:
        """按主键查询未删除（status='active'）的会话主记录。"""
        stmt = select(ChatSession).where(  # 构造带软删除过滤的主键查询语句
            ChatSession.id == session_id,  # 匹配会话 ID
            ChatSession.status == "active",  # 仅返回活跃会话
        )
        return db.scalar(stmt)  # 执行并返回单个实体或 None

    def create_session(
        self,
        db: Session,  # 当前事务会话
        *,
        session_id: str,  # 会话唯一主键
        title: str,  # 会话标题
        repo_path: str,  # 目标代码仓库路径
        model_name: str,  # 使用模型名
    ) -> ChatSession:
        """创建一条新的活跃会话记录并刷入当前事务。"""
        now = utc_now()  # 获取统一 UTC 时间戳
        record = ChatSession(  # 组装 ORM 实体
            id=session_id,  # 主键
            title=title,  # 标题
            repo_path=repo_path,  # 仓库路径
            model_name=model_name,  # 模型名称
            status="active",  # 初始状态为活跃
            message_count=0,  # 初始消息数为 0
            total_tokens=0,  # 初始 Token 消耗为 0
            created_at=now,  # 创建时间
            updated_at=now,  # 最近活跃时间
        )
        db.add(record)  # 加入事务暂存区
        db.flush()  # 立即刷新以确保外键引用可见
        return record  # 返回新创建的实体

    def list_active_sessions(self, db: Session, *, limit: int = 50, offset: int = 0) -> list[ChatSession]:
        """按最近活跃时间倒序分页查询所有未删除的会话列表。"""
        stmt = (  # 构造分页查询语句
            select(ChatSession)  # 查询会话主表
            .where(ChatSession.status == "active")  # 过滤已软删除会话
            .order_by(desc(ChatSession.updated_at), desc(ChatSession.created_at))  # 最近活跃的排最前
            .offset(offset)  # 跳过偏移量
            .limit(limit)  # 限制本页条数
        )
        return list(db.scalars(stmt).all())  # 返回实体列表

    def count_active_sessions(self, db: Session) -> int:
        """统计当前未删除的活跃会话总数（用于前端分页展示）。"""
        stmt = select(func.count(ChatSession.id)).where(ChatSession.status == "active")  # 构造聚合计数语句
        return int(db.scalar(stmt) or 0)  # 返回整数计数

    def rename_session(self, db: Session, session_id: str, title: str) -> ChatSession | None:
        """更新指定活跃会话的标题并刷新最近更新时间。"""
        record = self.get_active_session(db, session_id)  # 查询活跃会话
        if record is None:  # 不存在或已删除
            return None  # 返回 None 交由上层报 404
        record.title = title  # 更新标题
        record.updated_at = utc_now()  # 刷新更新时间
        db.flush()  # 刷入当前事务
        return record  # 返回更新后实体

    def soft_delete_session(self, db: Session, session_id: str) -> bool:
        """对指定会话执行企业级软删除（置 status='deleted' 保留审计记录）。"""
        record = self.get_active_session(db, session_id)  # 查询活跃会话
        if record is None:  # 不存在或已被删除
            return False  # 返回未命中标识
        record.status = "deleted"  # 标记为已软删除
        record.updated_at = utc_now()  # 记录删除时间
        db.flush()  # 刷入当前事务
        return True  # 返回删除成功

    def next_seq(self, db: Session, session_id: str) -> int:
        """计算指定会话内的下一条严格递增消息序号（从 1 开始）。"""
        stmt = select(func.max(ChatMessage.seq)).where(ChatMessage.session_id == session_id)  # 查询当前最大 seq
        current_max = db.scalar(stmt)  # 读取标量结果
        return int(current_max or 0) + 1  # 空会话返回 1，否则最大值加 1

    def append_message(
        self,
        db: Session,  # 当前事务会话
        *,
        session_id: str,  # 所属会话 ID
        turn_id: str,  # 所属轮次 ID
        role: str,  # 消息角色：user / assistant / tool
        content: str | None = None,  # 正文文本
        reasoning_content: str | None = None,  # 深度思考思维链
        tool_calls_json: list[dict[str, Any]] | None = None,  # assistant 发起的工具调用列表
        tool_call_id: str | None = None,  # tool 角色对应的调用 ID
        tool_name: str | None = None,  # 工具名称
        tool_ok: bool | None = None,  # 工具执行是否成功
        duration_ms: float | None = None,  # 工具耗时（毫秒）
        step: int | None = None,  # 所属推理步号
        prompt_tokens: int = 0,  # 输入 Token 数
        completion_tokens: int = 0,  # 输出 Token 数
        total_tokens: int = 0,  # 总 Token 数
        elapsed_s: float | None = None,  # 整轮总耗时（秒）
    ) -> ChatMessage:
        """向指定会话原子追加一条消息，并同步更新会话主表的消息数、Token 与活跃时间。"""
        seq = self.next_seq(db, session_id)  # 分配下一个严格有序序号
        now = utc_now()  # 获取当前 UTC 时间
        msg = ChatMessage(  # 组装消息实体
            session_id=session_id,  # 关联会话外键
            seq=seq,  # 序号
            turn_id=turn_id,  # 轮次 ID
            role=role,  # 角色
            content=content,  # 正文
            reasoning_content=reasoning_content,  # 思维链
            tool_calls_json=tool_calls_json,  # 工具调用数组
            tool_call_id=tool_call_id,  # 工具调用 ID
            tool_name=tool_name,  # 工具名
            tool_ok=tool_ok,  # 成功状态
            duration_ms=duration_ms,  # 耗时毫秒
            step=step,  # 步号
            prompt_tokens=prompt_tokens,  # 输入 Token
            completion_tokens=completion_tokens,  # 输出 Token
            total_tokens=total_tokens,  # 总 Token
            elapsed_s=elapsed_s,  # 整轮秒数
            created_at=now,  # 创建时间
        )
        db.add(msg)  # 加入事务

        # 同步维护会话主表统计摘要，避免侧边栏列表每次全表聚合
        session_record = db.get(ChatSession, session_id)  # 按主键读取会话主记录
        if session_record is not None:  # 存在时更新汇总字段
            session_record.message_count += 1  # 消息数加 1
            session_record.total_tokens += total_tokens  # 累加 Token 消耗
            session_record.updated_at = now  # 刷新活跃时间用于侧边栏置顶

        db.flush()  # 立即刷新生成自增主键
        return msg  # 返回落库后的消息实体

    def list_messages(self, db: Session, session_id: str) -> list[ChatMessage]:
        """按 seq 升序加载指定会话的完整消息与工具轨迹列表。"""
        stmt = (  # 构造有序查询语句
            select(ChatMessage)  # 查询消息表
            .where(ChatMessage.session_id == session_id)  # 限定目标会话
            .order_by(ChatMessage.seq.asc())  # 严格按写入顺序升序排列
        )
        return list(db.scalars(stmt).all())  # 返回有序消息列表
