"""HITL 人工审批数据访问层（Repository / DAO）：负责 tool_approvals 表的纯 CRUD 查询。"""

from __future__ import annotations  # 启用延迟类型注解解析

from typing import Any  # 导入通用类型注解

from sqlalchemy import select  # 导入 SQLAlchemy 2.0 查询构造器
from sqlalchemy.orm import Session  # 导入会话类型

from backend.db.models import ToolApproval, utc_now  # 导入审批 ORM 实体与 UTC 时间函数


class ApprovalRepository:
    """tool_approvals 表仓储实现。"""

    def create_approval(
        self,
        db: Session,  # 数据库事务会话
        *,
        approval_id: str,  # 审批唯一 ID
        session_id: str,  # 所属对话会话 ID
        turn_id: str,  # 所属轮次 ID
        step: int,  # 推理步号
        call_id: str,  # 关联的 tool_call_id
        tool_name: str,  # 工具名
        arguments_text: str,  # 原始 JSON 参数文本
        preview_json: dict[str, Any] | None,  # 预览内容（Diff / 命令）
        repo_path: str,  # 仓库绝对路径
        planning_mode: bool = False,  # 是否开启规划模式
    ) -> ToolApproval:
        """写入一条待人工审批（pending）记录。"""
        record = ToolApproval(  # 构造 ORM 实体
            id=approval_id,
            session_id=session_id,
            turn_id=turn_id,
            step=step,
            call_id=call_id,
            tool_name=tool_name,
            arguments_text=arguments_text,
            preview_json=preview_json,
            repo_path=repo_path,
            planning_mode=planning_mode,
            status="pending",
            created_at=utc_now(),
        )
        db.add(record)  # 加入事务
        db.flush()  # 刷新落库
        return record  # 返回新建记录

    def get_by_id(self, db: Session, approval_id: str) -> ToolApproval | None:
        """按审批 ID 查询单条记录。"""
        return db.get(ToolApproval, approval_id)  # 主键查询

    def list_by_session(
        self,
        db: Session,  # 数据库会话
        session_id: str,  # 会话 ID
        *,
        status: str | None = None,  # 可选按状态过滤（如 pending）
    ) -> list[ToolApproval]:
        """按创建时间升序查询指定会话下的审批记录。"""
        stmt = select(ToolApproval).where(ToolApproval.session_id == session_id)  # 限定会话
        if status:  # 可选状态过滤
            stmt = stmt.where(ToolApproval.status == status)  # 追加状态条件
        stmt = stmt.order_by(ToolApproval.created_at.asc())  # 按时间升序排列
        return list(db.scalars(stmt).all())  # 返回记录列表

    def decide(
        self,
        db: Session,  # 数据库会话
        approval_id: str,  # 目标审批 ID
        *,
        approved: bool,  # True 批准，False 拒绝
        reason: str = "",  # 可选审批附言或拒绝理由
    ) -> ToolApproval | None:
        """更新待审批记录的最终决议与审批时间。"""
        record = db.get(ToolApproval, approval_id)  # 查询目标记录
        if record is None:  # 不存在返回 None
            return None
        record.status = "approved" if approved else "rejected"  # 写入终态
        record.decision_reason = reason.strip() or None  # 写入附言/拒绝理由
        record.decided_at = utc_now()  # 记录审批时间
        db.flush()  # 刷新写入
        return record  # 返回更新后记录
