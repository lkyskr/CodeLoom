"""M3 HITL 人工审批接口的数据模型定义模块。"""

from typing import Any  # 导入通用类型注解
from pydantic import BaseModel, Field  # 导入 Pydantic 数据模型基类与字段描述


class ApprovalDecisionRequest(BaseModel):
    """提交人工审批决议（POST /api/approvals/{approval_id}）的入参模型。"""

    approved: bool = Field(..., description="是否批准执行该高危工具（True 批准执行 / False 拒绝）")  # 审批决议
    reason: str = Field(default="", max_length=1000, description="可选审批附言或拒绝理由（拒绝时会回传给 Agent 调整方案）")  # 附言或理由


class ApprovalItemResponse(BaseModel):
    """单条审批记录详情响应模型。"""

    approval_id: str  # 审批唯一 ID
    session_id: str  # 所属对话会话 ID
    turn_id: str  # 所属对话轮次 ID
    step: int  # 触发审批的步号
    call_id: str  # 工具调用 ID
    tool_name: str  # 工具名称（edit_file / run_shell）
    arguments: str  # 原始 JSON 参数文本
    preview: dict[str, Any]  # 结构化预览（Unified Diff 或待执行命令信息）
    repo_path: str  # 仓库绝对路径
    planning_mode: bool = False  # 挂起时规划模式状态
    status: str  # pending / approved / rejected
    decision_reason: str = ""  # 人工审批附言或拒绝理由
    created_at: str = ""  # 创建时间 ISO
    decided_at: str = ""  # 决策时间 ISO
