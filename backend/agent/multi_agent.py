"""M4 Multi-Agent 多智能体编排模块：实现 `Planner → Coder → Reviewer` 上下文隔离与权限分级协作。

核心架构优势（对比单 Agent ReAct）：
1. 角色权限隔离：Planner 与 Reviewer 仅授予只读工具子集，彻底杜绝规划/审查阶段误改文件；Coder 拥有写测工具且受 HITL 审批保护。
2. 上下文隔离：每个角色启动独立的干净消息窗口，只接收上一阶段提炼出的结构化产物，不背负前一阶段冗长的工具试错轨迹。
3. 无缝复用 M3 进度 UI：编排器自动推送标准 `plan_update` SSE 事件，直接驱动前端 `PlanChecklist.vue` 展示三阶段逐步 Loading 动效。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import time  # 导入计时器统计多智能体整轮耗时
from collections.abc import AsyncGenerator  # 导入异步生成器类型注解
from typing import Any, Callable  # 导入通用类型与回调注解

from openai import AsyncOpenAI  # 导入异步 OpenAI 客户端类型

from backend.agent.loop import run_agent_loop  # 复用原生 ReAct 单角色流式执行器
from backend.config import Settings  # 导入配置类
from backend.tools.registry import ToolContext, ToolRegistry  # 导入工具上下文与注册表

# 仅允许 Planner 与 Reviewer 使用的只读工具白名单（禁止 edit_file / run_shell）
READONLY_TOOL_NAMES = {"list_dir", "read_file", "grep_search", "git_log", "git_diff", "search_codebase"}  # 只读工具集合


def _build_filtered_registry(full_registry: ToolRegistry, *, readonly_only: bool) -> ToolRegistry:
    """基于全局注册表按角色权限派生只读子注册表或全量写测注册表。"""
    if not readonly_only:  # Coder 角色拥有全部业务工具（仍保留 requires_approval 安全边界）
        return full_registry  # 直接复用完整注册表
    sub = ToolRegistry()  # 新建只读隔离注册表
    for spec in full_registry.list_specs():  # 遍历全部已注册工具
        if spec.name in READONLY_TOOL_NAMES or (spec.name.startswith("mcp_") and not spec.requires_approval):
            sub._tools[spec.name] = spec  # 仅挂载安全只读工具
    return sub  # 返回只读子注册表


def _merge_usage(acc: dict[str, int], delta_usage: dict[str, Any] | None) -> None:
    """将单个子智能体消耗的 Token 统计累加到整轮汇总字典中。"""
    if not delta_usage:  # 空统计直接跳过
        return
    acc["prompt_tokens"] += int(delta_usage.get("prompt_tokens", 0) or 0)  # 累加输入 Token
    acc["completion_tokens"] += int(delta_usage.get("completion_tokens", 0) or 0)  # 累加输出 Token
    acc["total_tokens"] += int(delta_usage.get("total_tokens", 0) or 0)  # 累加总 Token


async def run_multi_agent_pipeline(
    *,
    user_message: str,  # 用户当前原始任务需求
    registry: ToolRegistry,  # 全局工具注册表
    tool_ctx: ToolContext,  # 仓库上下文
    cfg: Settings,  # 全局配置
    client: AsyncOpenAI | None = None,  # 可选注入 Mock 客户端
    memory_context: str = "",  # 召回的项目长期记忆
    on_assistant_step: Callable[..., None] | None = None,  # 持久化回调：助手步骤
    on_tool_result: Callable[..., None] | None = None,  # 持久化回调：工具结果
    on_approval_required: Callable[..., dict[str, Any]] | None = None,  # HITL 人工审批回调
) -> AsyncGenerator[dict[str, Any], None]:
    """执行 `Planner → Coder → Reviewer` 三阶段多智能体协作流水线，产出统一 SSE 事件流。"""
    started_at = time.perf_counter()  # 记录整轮编排开始时间
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}  # 累计三角色 Token
    total_steps = 0  # 累计三角色步数
    total_tool_calls = 0  # 累计三角色工具调用数

    readonly_registry = _build_filtered_registry(registry, readonly_only=True)  # 派生只读注册表供 Planner/Reviewer 使用
    coder_registry = _build_filtered_registry(registry, readonly_only=False)  # Coder 使用全量注册表

    # 初始化并推送三阶段标准步骤清单（直接复用 M3 前端 PlanChecklist Loading 卡片）
    stages = [
        {"title": "[Planner] 只读调研代码并制定执行方案", "status": "in_progress"},  # 阶段 1
        {"title": "[Coder] 按方案实施分析、修改与验证", "status": "pending"},  # 阶段 2
        {"title": "[Reviewer] 独立审查变更与回归风险", "status": "pending"},  # 阶段 3
    ]
    yield {"event": "plan_update", "data": {"steps": [dict(s) for s in stages], "step": 1}}  # 推送初始三阶段清单

    # ==================== 阶段 1：Planner（只读分析与规划） ====================
    yield {  # 推送阶段切换提示
        "event": "status",
        "data": {"step": 1, "max_steps": cfg.max_agent_steps, "message": "[Planner] 正在只读调研代码库并制定执行计划..."},
    }
    planner_cfg = cfg.model_copy(update={"max_agent_steps": min(6, cfg.max_agent_steps)})  # 限制 Planner 步数避免过度探索
    planner_messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                f"【角色：Planner（架构规划师，仅只读权限）】\n"
                f"用户需求：{user_message}\n\n"
                "请你先利用只读工具快速调研相关文件，输出一份简洁、可执行的修改/分析计划（包含涉及文件、关键行号、改动思路与验证方式），"
                "供下一阶段的 Coder 精准执行。请直接输出结构化计划，不要尝试修改文件。"
            ),
        }
    ]
    planner_parts: list[str] = []  # 收集 Planner 计划正文
    async for evt in run_agent_loop(
        messages=planner_messages,
        registry=readonly_registry,
        tool_ctx=tool_ctx,
        cfg=planner_cfg,
        client=client,
        planning_mode=False,  # 由编排器统一管理总步骤清单
        memory_context=memory_context,
        on_tool_result=on_tool_result,
    ):
        ev_name = evt["event"]  # 事件类型
        ev_data = evt["data"]  # 事件载荷
        if ev_name == "delta":  # 暂存计划正文，同时以思维过程形式向前端展示或汇总
            planner_parts.append(str(ev_data.get("content") or ""))  # 收集计划文本
        elif ev_name in ("tool_start", "tool_end", "reasoning"):  # 实时透传 Planner 的调研轨迹
            yield evt
        elif ev_name == "done":  # 汇总阶段统计
            total_steps += int(ev_data.get("steps", 0) or 0)
            total_tool_calls += int(ev_data.get("tool_calls", 0) or 0)
            _merge_usage(total_usage, ev_data.get("usage"))
        elif ev_name == "error":  # 阶段异常直接向上透传终止
            yield evt
            return

    plan_text = "".join(planner_parts).strip() or "（Planner 未输出额外计划，请直接根据用户需求执行）"  # 整理计划产物
    stages[0]["status"] = "done"  # 阶段 1 完成打勾
    stages[1]["status"] = "in_progress"  # 阶段 2 开始 Loading
    yield {"event": "plan_update", "data": {"steps": [dict(s) for s in stages], "step": total_steps + 1}}  # 刷新前端卡片

    # ==================== 阶段 2：Coder（按计划实施与验证） ====================
    yield {  # 推送阶段切换提示
        "event": "status",
        "data": {"step": total_steps + 1, "max_steps": cfg.max_agent_steps, "message": "[Coder] 正在按 Planner 方案执行实现与验证..."},
    }
    coder_budget = max(4, cfg.max_agent_steps - total_steps)  # 计算剩余步数预算
    coder_cfg = cfg.model_copy(update={"max_agent_steps": coder_budget})  # 分配给 Coder
    # 上下文隔离：Coder 仅拿到用户目标 + Planner 提炼方案，不背负 Planner 冗长的原始调研日志
    coder_messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                f"【角色：Coder（研发工程师）】\n"
                f"用户需求：{user_message}\n\n"
                f"Planner 制定的执行计划：\n{plan_text}\n\n"
                "请严格按照上述计划执行所需的代码修改、检索或验证，并在完成后清晰总结你执行的改动与验证结果（带 `[文件路径:起止行号]` 引用）。"
            ),
        }
    ]
    coder_parts: list[str] = []  # 收集 Coder 执行报告
    interrupted_by_hitl = False  # 标记 Coder 是否在 edit_file/run_shell 触发了 HITL 挂起
    async for evt in run_agent_loop(
        messages=coder_messages,
        registry=coder_registry,
        tool_ctx=tool_ctx,
        cfg=coder_cfg,
        client=client,
        planning_mode=False,
        initial_plan_steps=[dict(s) for s in stages],
        memory_context=memory_context,
        on_assistant_step=on_assistant_step,
        on_tool_result=on_tool_result,
        on_approval_required=on_approval_required,
    ):
        ev_name = evt["event"]  # 事件类型
        ev_data = evt["data"]  # 事件载荷
        if ev_name == "delta":  # 收集 Coder 总结正文
            coder_parts.append(str(ev_data.get("content") or ""))
        elif ev_name in ("tool_start", "tool_end", "reasoning", "approval_required", "plan_update"):  # 透传实时动作与审批
            yield evt
        elif ev_name == "done":  # 检查是否因 HITL 挂起中断
            total_steps += int(ev_data.get("steps", 0) or 0)
            total_tool_calls += int(ev_data.get("tool_calls", 0) or 0)
            _merge_usage(total_usage, ev_data.get("usage"))
            if ev_data.get("interrupted"):  # 触发 HITL 审批挂起，透传中断态 done 立即返回
                interrupted_by_hitl = True
                yield evt
                return
        elif ev_name == "error":  # 透传错误
            yield evt
            return

    if interrupted_by_hitl:  # 防御性返回
        return
    coder_summary = "".join(coder_parts).strip() or "（Coder 已完成执行）"  # 整理 Coder 报告
    stages[1]["status"] = "done"  # 阶段 2 完成打勾
    stages[2]["status"] = "in_progress"  # 阶段 3 开始 Loading
    yield {"event": "plan_update", "data": {"steps": [dict(s) for s in stages], "step": total_steps + 1}}  # 刷新前端卡片

    # ==================== 阶段 3：Reviewer（独立代码审查与风险把关） ====================
    yield {  # 推送阶段切换提示
        "event": "status",
        "data": {"step": total_steps + 1, "max_steps": cfg.max_agent_steps, "message": "[Reviewer] 正在独立审查改动 Diff 与边界风险..."},
    }
    # 自动抓取当前工作区 git_diff 摘要提供给 Reviewer，无需 Reviewer 盲猜改了什么
    _, diff_snapshot = await readonly_registry.execute("git_diff", {}, tool_ctx)  # 安全执行只读 git_diff
    reviewer_cfg = cfg.model_copy(update={"max_agent_steps": 4})  # Reviewer 专注快速精准审查
    reviewer_messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                f"【角色：Reviewer（独立代码审查官，仅只读权限）】\n"
                f"用户需求：{user_message}\n\n"
                f"Planner 方案：\n{plan_text[:1500]}\n\n"
                f"Coder 执行结果：\n{coder_summary[:1800]}\n\n"
                f"当前仓库 Git Diff：\n{diff_snapshot[:2500]}\n\n"
                "请从正确性、边界条件、潜在回归风险与代码规范 4 个维度给出精简审查结论（标注 PASS 或 NEEDS_CHANGES 及具体建议）。"
            ),
        }
    ]
    reviewer_parts: list[str] = []  # 收集 Reviewer 审查报告
    async for evt in run_agent_loop(
        messages=reviewer_messages,
        registry=readonly_registry,
        tool_ctx=tool_ctx,
        cfg=reviewer_cfg,
        client=client,
        planning_mode=False,
        memory_context=memory_context,
        on_tool_result=on_tool_result,
    ):
        ev_name = evt["event"]  # 事件类型
        ev_data = evt["data"]  # 事件载荷
        if ev_name == "delta":  # 收集审查正文
            reviewer_parts.append(str(ev_data.get("content") or ""))
        elif ev_name in ("tool_start", "tool_end", "reasoning"):  # 透传审查调研轨迹
            yield evt
        elif ev_name == "done":  # 汇总统计
            total_steps += int(ev_data.get("steps", 0) or 0)
            total_tool_calls += int(ev_data.get("tool_calls", 0) or 0)
            _merge_usage(total_usage, ev_data.get("usage"))
        elif ev_name == "error":  # 透传异常
            yield evt
            return

    review_text = "".join(reviewer_parts).strip() or "PASS：未发现明显风险。"  # 整理审查结论
    stages[2]["status"] = "done"  # 阶段 3 完成打勾
    yield {"event": "plan_update", "data": {"steps": [dict(s) for s in stages], "step": total_steps}}  # 全部阶段完成

    # 拼合三阶段结构化最终交付报告并流式推给前端与落库
    combined_report = (
        f"### 1. Planner 规划方案\n{plan_text}\n\n"
        f"### 2. Coder 执行与验证\n{coder_summary}\n\n"
        f"### 3. Reviewer 独立审查\n{review_text}"
    )
    yield {"event": "delta", "data": {"content": combined_report, "step": total_steps}}  # 推送最终合并报告
    elapsed_s = round(time.perf_counter() - started_at, 1)  # 计算总耗时
    if on_assistant_step is not None:  # 持久化最终合并报告
        on_assistant_step(
            step=max(1, total_steps),
            content=combined_report,
            reasoning_content=None,
            tool_calls=None,
            usage=total_usage,
            elapsed_s=elapsed_s,
        )
    yield {  # 推送整轮多智能体完成事件
        "event": "done",
        "data": {
            "steps": max(1, total_steps),
            "tool_calls": total_tool_calls,
            "duration_s": elapsed_s,
            "usage": total_usage,
            "interrupted": False,
            "execution_mode": "multi_agent",
        },
    }
