"""HITL 人工审批业务逻辑层（Service）：负责挂起审批建档、状态查询与决议落库。"""

from __future__ import annotations  # 启用延迟类型注解解析

import uuid  # 导入 UUID 工具生成唯一 approval_id
from typing import Any  # 导入通用类型注解

from backend.db import DatabaseManager, ToolApproval  # 导入数据库管理器与审批 ORM 实体
from backend.repository import ApprovalRepository  # 导入审批仓储


def _format_iso(dt: Any) -> str:
    """将数据库 UTC datetime 格式化为带 Z 后缀的标准 ISO 字符串。"""
    return dt.isoformat() + "Z" if dt is not None else ""  # 统一 UTC ISO 格式


class ApprovalService:
    """企业级 HITL 人工审批服务。"""

    def __init__(self, db_manager: DatabaseManager, repo: ApprovalRepository | None = None) -> None:
        """注入数据库管理器与审批仓储实例。"""
        self.db_manager = db_manager  # 事务管理器
        self.repo = repo or ApprovalRepository()  # 仓储实例

    def create_pending_approval(
        self,
        *,
        session_id: str,  # 会话 ID
        turn_id: str,  # 轮次 ID
        step: int,  # 当前步号
        call_id: str,  # 工具调用 ID
        tool_name: str,  # 工具名
        arguments_text: str,  # 原始 JSON 参数
        preview: dict[str, Any] | None,  # 预览内容（Diff 或命令）
        repo_path: str,  # 仓库绝对路径
        planning_mode: bool = False,  # 是否开启规划模式
    ) -> dict[str, Any]:
        """创建并持久化一条待人工审批记录，返回标准化 DTO 字典。"""
        approval_id = f"apr_{uuid.uuid4().hex[:16]}"  # 生成简洁唯一审批 ID
        with self.db_manager.session_scope() as db:  # 开启事务落库
            record = self.repo.create_approval(
                db,
                approval_id=approval_id,
                session_id=session_id,
                turn_id=turn_id,
                step=step,
                call_id=call_id,
                tool_name=tool_name,
                arguments_text=arguments_text,
                preview_json=preview,
                repo_path=repo_path,
                planning_mode=planning_mode,
            )
            return self._to_dict(record)  # 转为 DTO 返回

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        """按 ID 查询单条审批详情，不存在返回 None。"""
        with self.db_manager.session_scope() as db:  # 开启只读事务
            record = self.repo.get_by_id(db, approval_id)  # 查询记录
            return self._to_dict(record) if record is not None else None  # 转换返回

    def list_approvals(self, session_id: str, *, status: str | None = None) -> list[dict[str, Any]]:
        """查询指定会话下的审批列表（可按 pending 过滤）。"""
        with self.db_manager.session_scope() as db:  # 开启只读事务
            records = self.repo.list_by_session(db, session_id, status=status)  # 拉取列表
            return [self._to_dict(r) for r in records]  # 批量转为 DTO

    def decide_approval(
        self,
        approval_id: str,  # 目标审批 ID
        *,
        approved: bool,  # 批准或拒绝
        reason: str = "",  # 可选理由
    ) -> dict[str, Any] | None:
        """提交人工审批决议；仅允许对 pending 记录做决定，防止重复提交。"""
        with self.db_manager.session_scope() as db:  # 开启事务
            existing = self.repo.get_by_id(db, approval_id)  # 先查原记录
            if existing is None:  # 记录不存在
                return None  # 返回 None 供控制层报 404
            if existing.status != "pending":  # 拦截已审批过的重复提交
                raise ValueError(f"审批记录 `{approval_id}` 已处理完毕（当前状态：{existing.status}），不可重复操作。")
            updated = self.repo.decide(db, approval_id, approved=approved, reason=reason)  # 更新决议
            return self._to_dict(updated) if updated is not None else None  # 返回最新 DTO

    @staticmethod
    def _to_dict(record: ToolApproval) -> dict[str, Any]:
        """将 ToolApproval ORM 实体转换为前后端统一 DTO 字典。"""
        return {  # 组装标准化审批结构
            "approval_id": record.id,  # 审批唯一 ID
            "session_id": record.session_id,  # 所属会话 ID
            "turn_id": record.turn_id,  # 所属轮次 ID
            "step": record.step,  # 推理步号
            "call_id": record.call_id,  # 工具调用 ID
            "tool_name": record.tool_name,  # 工具名称
            "arguments": record.arguments_text,  # 原始 JSON 参数
            "preview": record.preview_json or {},  # Diff 或命令预览
            "repo_path": record.repo_path,  # 仓库绝对路径
            "planning_mode": bool(record.planning_mode),  # 规划模式开关
            "status": record.status,  # pending / approved / rejected
            "decision_reason": record.decision_reason or "",  # 审批附言/拒绝理由
            "created_at": _format_iso(record.created_at),  # 创建时间 ISO
            "decided_at": _format_iso(record.decided_at),  # 审批时间 ISO
        }
