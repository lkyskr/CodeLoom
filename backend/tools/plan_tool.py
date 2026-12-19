"""动态步骤规划工具模块（M3）：提供 `update_plan` 工具驱动前端常驻步骤 Loading 清单。"""

from __future__ import annotations  # 启用延迟类型注解解析

from typing import Literal  # 导入字面量类型约束步骤状态枚举
from pydantic import BaseModel, Field  # 导入 Pydantic 数据模型与字段校验

from backend.tools.registry import ToolContext, ToolRegistry  # 导入工具上下文与注册表

# 规范化步骤状态枚举（与前端 PlanChecklist.vue 视觉状态一一对应）
PlanStepStatus = Literal["pending", "in_progress", "waiting_approval", "done", "failed", "skipped"]  # 允许的步骤状态


class PlanStepItem(BaseModel):
    """单个规划步骤条目模型。"""

    title: str = Field(..., min_length=1, max_length=120, description="简短明确的步骤标题（2~16 字）")  # 步骤标题
    status: PlanStepStatus = Field(  # 步骤当前执行状态
        default="pending",
        description="步骤状态：pending（待执行）/ in_progress（执行中 Loading）/ waiting_approval（等待审批）/ done（已完成）/ failed（失败）/ skipped（跳过）",
    )


class UpdatePlanArgs(BaseModel):
    """`update_plan` 工具入参模型：每次提交完整有序步骤列表覆盖刷新前端进度卡片。"""

    steps: list[PlanStepItem] = Field(  # 完整有序步骤数组
        ...,
        min_length=1,
        max_length=12,
        description="完整有序的执行步骤列表（1~12 步），当前正在执行的步骤标记为 in_progress",
    )


def register_plan_tools(registry: ToolRegistry) -> None:
    """将动态步骤规划工具 `update_plan` 注册到指定的 ToolRegistry。"""

    @registry.register(
        name="update_plan",  # 工具名称
        description=(
            "创建或实时更新当前任务的执行步骤清单（Checklist）。遇到需要 3 步以上调研、修改代码或运行测试的复杂任务时，"
            "先调用本工具列出清晰步骤并将第 1 步标为 `in_progress`，每推进到下一步时与业务工具并行调用以刷新进度。"
        ),
        args_model=UpdatePlanArgs,  # 绑定参数模型
        requires_approval=False,  # 规划进度更新无需人工审批
    )
    def update_plan(args: UpdatePlanArgs, _ctx: ToolContext) -> str:
        """确认计划清单已更新并返回精简摘要，实际 SSE 推送由 Agent Loop 拦截联动完成。"""
        done_count = sum(1 for s in args.steps if s.status == "done")  # 统计已完成步骤数
        in_prog = [s.title for s in args.steps if s.status == "in_progress"]  # 查找当前进行中步骤
        active_desc = f"，当前进行中：{in_prog[0]}" if in_prog else ""  # 组装当前步骤说明
        return f"已更新执行计划（共 {len(args.steps)} 步，已完成 {done_count} 步{active_desc}）。"  # 返回精简确认
