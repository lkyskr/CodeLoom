"""原生流式 ReAct Agent Loop 核心引擎模块。

本模块不依赖任何重型框架，手写完整 Agent 执行循环，支持通过可选 recorder 钩子实现每步实时落库：
1. 维护 System Prompt + 多轮会话历史 messages。
2. 在最大步数 max_steps 内循环调用 OpenAI 兼容流式接口（stream=True）。
3. 实时产出思维链（reasoning）与文本增量（delta），同时按 index 拼接分片到达的 tool_calls。
4. 每步助手决策与每次工具执行完成后，立即回调持久化记录器落库，防止中途断连丢失轨迹。
5. 若本轮无工具调用，则写入最终回复并产出 done 事件结束。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import json  # 导入 JSON 解析模块用于提取 update_plan 步骤数据
import time  # 导入高精度计时器，用于统计单次工具执行耗时与整轮耗时
from collections.abc import AsyncGenerator  # 导入异步生成器类型注解
from typing import Any, Callable  # 导入通用类型与回调函数类型注解

from openai import AsyncOpenAI  # 导入 OpenAI 官方异步客户端（兼容各类 OpenAI 协议模型）

from backend.agent.context import ContextCompactor  # 导入 M4 上下文窗口预算控制与历史压缩器
from backend.agent.prompts import build_system_prompt  # 导入系统提示词构造函数
from backend.config import Settings  # 导入全局配置类型
from backend.tools.registry import ToolContext, ToolRegistry  # 导入工具上下文与注册表


def create_llm_client(cfg: Settings) -> AsyncOpenAI:
    """根据全局配置创建异步 OpenAI 兼容客户端实例。"""
    return AsyncOpenAI(  # 初始化异步 SDK 客户端
        api_key=cfg.llm_api_key,  # 传入 API 密钥
        base_url=cfg.llm_base_url,  # 传入自定义或官方 Base URL
    )


async def run_agent_loop(
    *,
    messages: list[dict[str, Any]],  # 当前会话的完整消息列表（函数内原地追加更新）
    registry: ToolRegistry,  # 已注册工具的注册表实例
    tool_ctx: ToolContext,  # 本次运行的仓库上下文环境
    cfg: Settings,  # 全局模型与步数配置
    client: AsyncOpenAI | None = None,  # 可选注入客户端（单元测试时传入 Mock）
    planning_mode: bool = False,  # M3 规划模式开关（True 时强约束先调用 update_plan）
    memory_context: str = "",  # M4 跨会话召回的项目长期记忆段落
    start_step: int = 1,  # 起始推理步号（HITL 审批恢复执行时从挂起后继续递增）
    initial_plan_steps: list[dict[str, Any]] | None = None,  # 恢复执行时继承的当前步骤清单
    on_assistant_step: Callable[..., None] | None = None,  # 可选持久化钩子：每步助手输出完成时触发
    on_tool_result: Callable[..., None] | None = None,  # 可选持久化钩子：每次工具执行完成时触发
    on_approval_required: Callable[..., dict[str, Any]] | None = None,  # M3 可选 HITL 审批挂起落库钩子
) -> AsyncGenerator[dict[str, Any], None]:
    """原生 ReAct 流式执行器，支持动态规划清单、HITL 审批挂起与优雅收敛总结。"""
    llm = client or create_llm_client(cfg)  # 优先使用外部注入客户端，否则按配置新建
    openai_tools = registry.to_openai_tools()  # 导出全部工具的 JSON Schema 供模型选择

    # 确保消息列表首位始终是针对当前仓库、规划模式与长期记忆的最新 System Prompt
    system_prompt = build_system_prompt(
        tool_ctx.repo_root,
        planning_mode=planning_mode,
        memory_context=memory_context,
    )  # 构造系统提示词
    if not messages or messages[0].get("role") != "system":  # 如果首位还不是 system 消息
        messages.insert(0, {"role": "system", "content": system_prompt})  # 插入到列表开头
    else:  # 首位已是 system 消息
        messages[0]["content"] = system_prompt  # 刷新仓库路径与规划模式上下文

    # 初始化本次对话的起始时间、Token 消耗累计字典、工具调用计数、步骤清单与重复调用记录集合
    loop_started_at = time.perf_counter()  # 记录整轮对话开始时间，用于计算总思考执行时长
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}  # 整轮累计 Token 统计
    total_tool_calls = 0  # 工具调用总次数
    executed_call_sigs: set[tuple[str, str]] = set()  # 记录本轮已执行过的 `(工具名, 规范化参数)` 防止重复空转
    current_plan_steps: list[dict[str, Any]] = [dict(s) for s in (initial_plan_steps or [])]  # 跟踪当前动态步骤清单
    compactor = ContextCompactor(  # 实例化 M4 上下文压缩器，防止长任务撑爆上下文窗口
        max_tokens=cfg.context_max_tokens,  # Token 预算阈值
        keep_recent_messages=cfg.context_keep_recent_messages,  # 保留最新消息数
        tool_preview_chars=cfg.context_tool_preview_chars,  # 工具摘要字符数
    )

    def _finalize_plan_steps(step_no: int) -> dict[str, Any] | None:
        """后端防卡死兜底：本轮结束时自动将所有残留 in_progress/waiting_approval 步骤闭合为 done。"""
        if not current_plan_steps:  # 本轮未使用规划清单则无须补发
            return None  # 返回 None
        changed = False  # 标记是否存在未闭合步骤
        for item in current_plan_steps:  # 遍历步骤清单
            if item.get("status") in ("in_progress", "waiting_approval"):  # 捕获未收尾步骤
                item["status"] = "done"  # 自动闭合为已完成
                changed = True  # 记录发生变更
        if not changed:  # 所有步骤均已显式闭合则无需重复发帧
            return None  # 返回 None
        return {  # 返回兜底补发的 plan_update SSE 事件
            "event": "plan_update",
            "data": {"steps": [dict(s) for s in current_plan_steps], "step": step_no},
        }

    # 进入核心 ReAct 推理循环，受 max_agent_steps 上限保护防止死循环
    safe_start = max(1, start_step)  # 保障起始步号至少为 1
    for step in range(safe_start, cfg.max_agent_steps + 1):  # 步数从 start_step 递增至上限
        # M4 上下文工程：每步调用模型前自动检查 Token 预算，超限时折叠早期工具轨迹防止上下文溢出
        compact_res = compactor.compact_if_needed(messages)  # 执行窗口检查与按需压缩
        if compact_res.compacted:  # 若触发压缩则原地替换工作上下文并通知前端
            messages[:] = compact_res.messages  # 更新当前推理上下文
            yield {  # 推送上下文压缩提示
                "event": "status",
                "data": {
                    "step": step,
                    "max_steps": cfg.max_agent_steps,
                    "message": f"上下文已自动压缩（{compact_res.before_tokens} → {compact_res.after_tokens} Tokens，折叠 {compact_res.removed_messages} 条早期消息）",
                },
            }

        yield {  # 推送当前步状态事件，供前端展示“第 N 步：模型思考中”
            "event": "status",  # 事件类型：状态更新
            "data": {  # 事件载荷
                "step": step,  # 当前步号
                "max_steps": cfg.max_agent_steps,  # 最大步数上限
                "message": f"第 {step} 步：模型思考中...",  # 面向用户的状态提示
            },
        }

        try:  # 发起异步流式对话补全请求
            stream = await llm.chat.completions.create(  # 调用 Chat Completions 接口
                model=cfg.llm_model,  # 指定模型名称
                messages=messages,  # 传入完整上下文消息列表
                tools=openai_tools if openai_tools else None,  # 传入可用工具定义列表
                tool_choice="auto" if openai_tools else None,  # 由模型自主决定是否调用工具
                temperature=cfg.llm_temperature,  # 设置采样温度
                stream=True,  # 开启 SSE 流式输出
            )
        except Exception as exc:  # 捕获鉴权失败、网络超时、模型不存在等调用异常
            yield {  # 推送错误事件通知前端
                "event": "error",  # 事件类型：错误
                "data": {"message": f"调用大模型接口失败：{type(exc).__name__}: {exc}"},  # 错误详情
            }
            return  # 终止本次推理循环

        assistant_text_parts: list[str] = []  # 收集本轮流式吐出的全部正文片段
        reasoning_parts: list[str] = []  # 收集本轮深度思考思维链片段（供持久化还原）
        step_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}  # 本步独立 Token 统计
        # 流式模式下，tool_calls 会按 index 分多次到达（如先来函数名，再逐字吐出 JSON 参数）
        tool_calls_acc: dict[int, dict[str, Any]] = {}  # 按 index 归并还原完整 tool_calls

        try:  # 逐块消费大模型流式响应
            async for chunk in stream:  # 异步迭代每个流式分片 chunk
                usage = getattr(chunk, "usage", None)  # 读取厂商可能附带的 Token 统计信息
                if usage is not None:  # 若存在统计对象则同时累加到单步与整轮统计
                    prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0  # 本帧输入 Token
                    completion_tokens = getattr(usage, "completion_tokens", 0) or 0  # 本帧输出 Token
                    total_tokens = getattr(usage, "total_tokens", 0) or 0  # 本帧总 Token
                    step_usage["prompt_tokens"] += prompt_tokens  # 累加本步输入
                    step_usage["completion_tokens"] += completion_tokens  # 累加本步输出
                    step_usage["total_tokens"] += total_tokens  # 累加本步总数
                    total_usage["prompt_tokens"] += prompt_tokens  # 累加整轮输入
                    total_usage["completion_tokens"] += completion_tokens  # 累加整轮输出
                    total_usage["total_tokens"] += total_tokens  # 累加整轮总数

                choices = getattr(chunk, "choices", None)  # 读取候选结果列表
                if not choices:  # 某些纯 usage 尾帧 choices 为空，安全跳过
                    continue  # 处理下一帧
                delta = choices[0].delta  # 取出首条候选的增量对象 delta

                # 0. 处理深度思考模型（如 DeepSeek-R1 / QwQ）的思维链增量 reasoning_content
                reasoning_piece = getattr(delta, "reasoning_content", None)  # 读取思维链增量字段
                if reasoning_piece:  # 存在思维链片段时缓存并实时推送
                    reasoning_parts.append(reasoning_piece)  # 缓存思维链供落库
                    yield {  # 产出思维链增量事件
                        "event": "reasoning",  # 事件类型：深度思考增量
                        "data": {"content": reasoning_piece, "step": step},  # 思考内容与步号
                    }

                # 1. 处理增量正文文本，立即推送给前端实现打字机效果
                content_piece = getattr(delta, "content", None)  # 读取文本增量
                if content_piece:  # 非空时记录并推送
                    assistant_text_parts.append(content_piece)  # 缓存文本碎片
                    yield {  # 产出文本增量事件
                        "event": "delta",  # 事件类型：正文增量
                        "data": {"content": content_piece, "step": step},  # 增量内容与步号
                    }

                # 2. 处理增量工具调用请求，按 index 拼接 id、name 与 arguments 字符串
                delta_tool_calls = getattr(delta, "tool_calls", None)  # 读取工具调用增量列表
                if delta_tool_calls:  # 若模型本帧输出了工具调用片段
                    for tc in delta_tool_calls:  # 遍历当前帧的每个工具调用分片
                        idx = tc.index if tc.index is not None else 0  # 获取并发工具调用槽位索引
                        entry = tool_calls_acc.setdefault(  # 若该索引首次出现则初始化骨架
                            idx,  # 槽位索引
                            {  # 标准 OpenAI tool_call 结构
                                "id": "",  # 工具调用唯一 ID
                                "type": "function",  # 调用类型
                                "function": {"name": "", "arguments": ""},  # 函数名与参数字符串
                            },
                        )
                        if tc.id:  # 拼接或写入 call_id
                            entry["id"] = tc.id  # 记录唯一调用 ID
                        if tc.function:  # 若包含 function 增量对象
                            if tc.function.name:  # 拼接函数名片段
                                entry["function"]["name"] += tc.function.name  # 追加函数名
                            if tc.function.arguments:  # 拼接 JSON 参数字符串片段
                                entry["function"]["arguments"] += tc.function.arguments  # 追加参数碎片
        except Exception as exc:  # 捕获流式传输中途断开等异常
            yield {  # 向前端推送错误事件
                "event": "error",  # 事件类型：错误
                "data": {"message": f"读取大模型流式响应失败：{type(exc).__name__}: {exc}"},  # 报错详情
            }
            return  # 结束推理循环

        assistant_text = "".join(assistant_text_parts)  # 拼合本轮模型输出的完整正文
        reasoning_text = "".join(reasoning_parts) or None  # 拼合本轮完整思维链（为空时存 None）
        ordered_tool_calls = [  # 按槽位索引升序整理本轮全部工具调用请求
            tool_calls_acc[i] for i in sorted(tool_calls_acc.keys())
        ]

        # 分支 A：本轮模型没有调用任何工具 -> 说明模型已给出最终答案，兜底闭合步骤清单、持久化并结束 ReAct 循环
        if not ordered_tool_calls:  # 工具调用列表为空
            closing_plan_evt = _finalize_plan_steps(step)  # 检查并自动闭合残留进行中步骤
            if closing_plan_evt is not None:  # 补发最终步骤清单状态，避免前端残留 Loading 转圈
                yield closing_plan_evt
            messages.append({"role": "assistant", "content": assistant_text})  # 将最终回复写入上下文
            elapsed_s = round(time.perf_counter() - loop_started_at, 1)  # 计算整轮思考与执行总耗时（秒）
            if on_assistant_step is not None:  # 触发持久化钩子保存最终助手回复
                on_assistant_step(
                    step=step,  # 当前步号
                    content=assistant_text,  # 最终回复正文
                    reasoning_content=reasoning_text,  # 思维链内容
                    tool_calls=None,  # 无工具调用
                    usage=step_usage,  # 本步 Token 统计
                    elapsed_s=elapsed_s,  # 整轮耗时秒数
                )
            yield {  # 推送完成事件及统计指标
                "event": "done",  # 事件类型：任务结束
                "data": {  # 汇总元数据
                    "steps": step,  # 本次共消耗步数
                    "tool_calls": total_tool_calls,  # 本次累计调用工具次数
                    "duration_s": elapsed_s,  # 总耗时（秒）
                    "usage": total_usage,  # Token 使用统计
                    "interrupted": False,  # 正常结束，非审批中断
                },
            }
            return  # 正常结束生成器

        # 分支 B：本轮模型请求调用工具 -> 先补齐缺失 ID，记录并落库 assistant 消息，再逐个执行工具
        for idx, tc in enumerate(ordered_tool_calls):  # 遍历每条待执行工具调用
            if not tc["id"]:  # 兼容个别国产模型流式未返回 id 的边界情况
                tc["id"] = f"call_step{step}_{idx}"  # 生成确定性的兜底 call_id

        messages.append(  # 按 OpenAI 协议先记录本轮助手的 tool_calls 意图消息
            {
                "role": "assistant",  # 角色为助手
                "content": assistant_text or None,  # 若无前置思考文本则置为 None
                "tool_calls": ordered_tool_calls,  # 附上完整的工具调用列表
            }
        )
        if on_assistant_step is not None:  # 立即落库本步带 tool_calls 的助手决策
            on_assistant_step(
                step=step,  # 步号
                content=assistant_text or None,  # 过渡思考文本
                reasoning_content=reasoning_text,  # 思维链
                tool_calls=ordered_tool_calls,  # 工具调用列表
                usage=step_usage,  # 本步 Token 统计
                elapsed_s=None,  # 非最终回复，耗时置空
            )

        # 依次执行每个工具，并将观察结果（Observation）回填到 messages 且实时落库
        remaining_steps = cfg.max_agent_steps - step  # 计算本步完成后剩余的可用推理步数
        for tc_idx, tc in enumerate(ordered_tool_calls):  # 遍历本轮所有工具调用
            total_tool_calls += 1  # 工具总调用计数加 1
            call_id = tc["id"]  # 当前调用 ID
            tool_name = tc["function"]["name"]  # 目标工具名称
            raw_args = tc["function"]["arguments"]  # 原始 JSON 参数字符串
            call_sig = (tool_name, raw_args.strip())  # 构造调用签名用于检测重复调用

            yield {  # 推送工具开始事件，前端立即渲染“执行中”条目
                "event": "tool_start",  # 事件类型：工具开始执行
                "data": {  # 工具调用元信息
                    "step": step,  # 所属推理步号
                    "call_id": call_id,  # 调用 ID（用于与 tool_end 匹配）
                    "name": tool_name,  # 工具名称
                    "arguments": raw_args,  # 原始参数字符串
                },
            }

            t0 = time.perf_counter()  # 记录工具开始执行时间戳
            spec = registry.get(tool_name)  # 查询工具规格判断是否需要 HITL 人工审批

            # M3 HITL 拦截点：若工具标记 requires_approval 且注册了审批挂起钩子，先做预检并挂起等待人工批准
            if spec is not None and spec.requires_approval and on_approval_required is not None:
                preview_ok, preview_or_err = registry.prepare_approval_preview(tool_name, raw_args, tool_ctx)  # 预检并生成 Diff/命令预览
                if not preview_ok:  # 参数或安全预检未通过：直接将报错作为 Observation 回传模型自纠，不弹出无效审批
                    ok = False  # 标记失败
                    output = str(preview_or_err)  # 透传预检错误详情
                else:  # 预检通过：落库待审批记录、切换步骤状态为 waiting_approval 并安全挂起本轮流
                    approval_dto = on_approval_required(
                        step=step,  # 当前步号
                        call_id=call_id,  # 工具调用 ID
                        tool_name=tool_name,  # 工具名
                        arguments_text=raw_args,  # 原始 JSON 参数
                        preview=preview_or_err,  # 结构化 Diff 或命令预览
                    )
                    if current_plan_steps:  # 若存在步骤清单，将当前进行中步骤同步切换为 waiting_approval
                        for p_item in current_plan_steps:  # 遍历步骤
                            if p_item.get("status") == "in_progress":  # 命中当前步
                                p_item["status"] = "waiting_approval"  # 标为等待审批
                        yield {  # 推送步骤状态变更事件
                            "event": "plan_update",
                            "data": {"steps": [dict(s) for s in current_plan_steps], "step": step},
                        }
                    yield {  # 推送 HITL 审批请求事件供前端渲染 Diff/命令审批卡片
                        "event": "approval_required",
                        "data": approval_dto,
                    }
                    yield {  # 推送中断态 done 事件，前端释放发送锁并等待用户点击“批准/拒绝”
                        "event": "done",
                        "data": {
                            "steps": step,
                            "tool_calls": total_tool_calls,
                            "duration_s": round(time.perf_counter() - loop_started_at, 1),
                            "usage": total_usage,
                            "interrupted": True,
                            "pending_approval_id": approval_dto.get("approval_id", ""),
                        },
                    }
                    return  # 安全挂起退出当前流，等待人工决议后从数据库恢复
            elif tool_name != "update_plan" and call_sig in executed_call_sigs:  # 拦截本轮重复的只读工具调用
                ok = True  # 返回友好提示而非异常
                output = (  # 引导模型直接复用前文已有结果并收敛作答
                    f"提示：本轮对话已使用完全相同的参数调用过 `{tool_name}`，"
                    "为节省上下文不再重复返回相同内容，请直接复用前文结果并尽快总结回答。"
                )
            else:  # 首次调用该参数组合，正常执行并登记签名
                ok, output = await registry.execute(tool_name, raw_args, tool_ctx)  # 经由注册表校验并安全执行工具
                if ok and tool_name != "update_plan":  # 仅对非规划类工具登记去重签名（规划允许重复刷新）
                    executed_call_sigs.add(call_sig)  # 写入去重集合
                if ok and tool_name == "update_plan":  # 规划工具执行成功后立即推送 plan_update 刷新前端 Loading 卡片
                    try:  # 解析最新 steps 数组
                        parsed_plan = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        if isinstance(parsed_plan, dict) and isinstance(parsed_plan.get("steps"), list):
                            current_plan_steps = [
                                {"title": str(s.get("title", "")), "status": str(s.get("status", "pending"))}
                                for s in parsed_plan["steps"]
                                if isinstance(s, dict) and s.get("title")
                            ]
                            yield {  # 推送动态步骤清单 SSE 事件
                                "event": "plan_update",
                                "data": {"steps": [dict(s) for s in current_plan_steps], "step": step},
                            }
                    except Exception:  # 解析异常静默跳过，不影响工具主链路
                        pass
            duration_ms = round((time.perf_counter() - t0) * 1000, 1)  # 计算执行耗时（毫秒，保留 1 位小数）

            # 步数预算软提醒：当剩余步数 <= 2 且为本步最后一条工具结果时，提醒模型尽快收敛作答
            is_last_tool_in_step = tc_idx == len(ordered_tool_calls) - 1  # 是否为本步最后一条工具调用
            if 1 <= remaining_steps <= 2 and is_last_tool_in_step:  # 临近上限时注入轻量提示
                output = (
                    f"{output}\n\n"
                    f"[系统提示：当前已完成第 {step}/{cfg.max_agent_steps} 步推理，剩余 {remaining_steps} 步。"
                    "请停止无必要的全量文件遍历，基于已获取的证据尽快整理并输出最终回答。]"
                )

            yield {  # 推送工具结束事件，前端更新状态、耗时与返回结果
                "event": "tool_end",  # 事件类型：工具执行结束
                "data": {  # 工具执行结果载荷
                    "step": step,  # 所属步号
                    "call_id": call_id,  # 调用 ID
                    "name": tool_name,  # 工具名称
                    "ok": ok,  # 执行是否成功布尔值
                    "output": output,  # 工具输出文本（已截断保护）
                    "duration_ms": duration_ms,  # 耗时（毫秒）
                },
            }

            # 核心闭环：无论工具成功还是报错，都将结果以 role="tool" 追加回对话上下文并持久化
            messages.append(
                {
                    "role": "tool",  # 角色固定为 tool
                    "tool_call_id": call_id,  # 严格对应上面的 assistant.tool_calls[].id
                    "name": tool_name,  # 工具名称
                    "content": output,  # 观察结果文本
                }
            )
            if on_tool_result is not None:  # 触发工具执行落库钩子
                on_tool_result(
                    step=step,  # 步号
                    call_id=call_id,  # 调用 ID
                    tool_name=tool_name,  # 工具名
                    ok=ok,  # 成功标志
                    output=output,  # Observation 内容
                    duration_ms=duration_ms,  # 耗时毫秒
                )

    # 若循环完整跑完 max_agent_steps 仍未收敛：执行一次禁用工具的「优雅收敛总结」，保留全部调研成果
    yield {  # 通知前端进入最终总结阶段
        "event": "status",  # 事件类型：状态更新
        "data": {  # 状态载荷
            "step": cfg.max_agent_steps,  # 步号保持上限值
            "max_steps": cfg.max_agent_steps,  # 最大步数
            "message": "已达最大工具探索步数，正在基于已收集证据生成最终总结...",  # 友好状态提示
        },
    }

    # 构造仅用于最终总结的临时消息副本（注入收敛指令，不污染历史主消息结构）
    wrap_up_messages = list(messages) + [  # 在末尾追加强制总结引导
        {
            "role": "user",  # 以指令形式要求立即收敛
            "content": (
                f"你已达到最大工具调用步数上限（{cfg.max_agent_steps} 步），当前已禁用工具调用。"
                "请立即基于前文已经获取到的全部代码与提交证据，用清晰结构化的中文给出最终回答，"
                "保留准确的 `[文件路径:起止行号]` 引用；若有尚未完全核实的部分请在末尾简要说明。"
            ),
        }
    ]
    wrap_text_parts: list[str] = []  # 收集最终总结正文分片
    wrap_reasoning_parts: list[str] = []  # 收集最终总结思维链分片
    wrap_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}  # 总结步 Token 统计

    try:  # 发起禁用工具（tools=None）的流式总结请求
        wrap_stream = await llm.chat.completions.create(  # 调用最终总结补全
            model=cfg.llm_model,  # 模型名称
            messages=wrap_up_messages,  # 含全部前文 Observation 的上下文
            tools=None,  # 强制禁用工具调用，确保本轮必出最终文本回答
            temperature=cfg.llm_temperature,  # 采样温度
            stream=True,  # 开启流式推送
        )
        async for chunk in wrap_stream:  # 逐块消费总结流
            usage = getattr(chunk, "usage", None)  # 读取 Token 统计
            if usage is not None:  # 累加统计到单步与整轮
                p_tok = getattr(usage, "prompt_tokens", 0) or 0  # 输入 Token
                c_tok = getattr(usage, "completion_tokens", 0) or 0  # 输出 Token
                t_tok = getattr(usage, "total_tokens", 0) or 0  # 总 Token
                wrap_usage["prompt_tokens"] += p_tok  # 累加单步输入
                wrap_usage["completion_tokens"] += c_tok  # 累加单步输出
                wrap_usage["total_tokens"] += t_tok  # 累加单步总计
                total_usage["prompt_tokens"] += p_tok  # 累加整轮输入
                total_usage["completion_tokens"] += c_tok  # 累加整轮输出
                total_usage["total_tokens"] += t_tok  # 累加整轮总计

            choices = getattr(chunk, "choices", None)  # 读取候选列表
            if not choices:  # 跳过纯 usage 尾帧
                continue  # 继续
            delta = choices[0].delta  # 取出增量对象

            r_piece = getattr(delta, "reasoning_content", None)  # 读取思维链增量
            if r_piece:  # 推送思维链
                wrap_reasoning_parts.append(r_piece)  # 缓存
                yield {"event": "reasoning", "data": {"content": r_piece, "step": cfg.max_agent_steps}}  # 推送

            c_piece = getattr(delta, "content", None)  # 读取正文增量
            if c_piece:  # 推送正文实现打字机输出
                wrap_text_parts.append(c_piece)  # 缓存
                yield {"event": "delta", "data": {"content": c_piece, "step": cfg.max_agent_steps}}  # 推送
    except Exception as exc:  # 若最终总结调用也异常，再降级输出错误提示
        yield {  # 推送兜底错误事件
            "event": "error",  # 事件类型：错误
            "data": {"message": f"已达最大步数上限（{cfg.max_agent_steps} 步），且最终总结失败：{type(exc).__name__}: {exc}"},
        }
        yield {  # 推送结束事件恢复前端交互
            "event": "done",
            "data": {
                "steps": cfg.max_agent_steps,
                "tool_calls": total_tool_calls,
                "duration_s": round(time.perf_counter() - loop_started_at, 1),
                "usage": total_usage,
            },
        }
        return  # 结束生成器

    final_wrap_text = "".join(wrap_text_parts).strip()  # 拼合最终总结正文
    final_wrap_reasoning = "".join(wrap_reasoning_parts) or None  # 拼合思维链
    elapsed_s = round(time.perf_counter() - loop_started_at, 1)  # 计算总耗时（秒）
    if final_wrap_text:  # 成功产出总结时追加温和的步数收敛脚注、闭合步骤清单并持久化
        closing_plan_evt = _finalize_plan_steps(cfg.max_agent_steps)  # 兜底闭合残留进行中步骤
        if closing_plan_evt is not None:  # 补发最终步骤清单状态
            yield closing_plan_evt
        note = f"\n\n> 提示：本次调研已达单轮最大步数上限（{cfg.max_agent_steps} 步），以上结论已基于已读取的代码自动收敛总结。"  # 温和提示
        yield {"event": "delta", "data": {"content": note, "step": cfg.max_agent_steps}}  # 流式追加脚注
        full_final = final_wrap_text + note  # 合并完整正文用于落库
        messages.append({"role": "assistant", "content": full_final})  # 写入上下文
        if on_assistant_step is not None:  # 落库最终总结回复
            on_assistant_step(
                step=cfg.max_agent_steps,
                content=full_final,
                reasoning_content=final_wrap_reasoning,
                tool_calls=None,
                usage=wrap_usage,
                elapsed_s=elapsed_s,
            )
    else:  # 极端情况未吐出任何正文时给出温和提示
        yield {
            "event": "error",
            "data": {"message": f"已达到最大推理步数上限（{cfg.max_agent_steps} 步），未能生成有效总结，请缩小问题范围后重试。"},
        }

    yield {  # 推送完成事件及统计指标
        "event": "done",  # 事件类型：完成
        "data": {  # 最终统计信息
            "steps": cfg.max_agent_steps,  # 已执行步数
            "tool_calls": total_tool_calls,  # 工具调用总次数
            "duration_s": elapsed_s,  # 总耗时（秒）
            "usage": total_usage,  # Token 统计
        },
    }
