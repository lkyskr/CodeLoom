"""上下文工程模块（M4）：提供 Token 估算、窗口预算控制与历史多轮工具轨迹自动压缩（Compaction）。

核心设计原则：
1. 零重型依赖的精准启发式 Token 估算（区分中文字符、英文单词与 tool_calls JSON 开销）。
2. 当消息列表总 Token 超出 `context_max_tokens` 时自动触发压缩，避免 15+ 步长任务撑爆上下文窗口。
3. 严格保护 OpenAI 协议合法性：压缩切分点自动对齐，绝不把 `assistant(tool_calls)` 与其对应的 `role="tool"` 拆散。
4. 将早期多轮工具调用提炼为高密度结构化摘要，保留用户诉求、调用过的工具与关键发现。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import json  # 导入 JSON 模块用于序列化 tool_calls 估算 Token 与提取参数摘要
import re  # 导入正则模块区分中文字符与英文词元
from dataclasses import dataclass  # 导入数据类封装压缩统计报告
from typing import Any  # 导入通用类型注解

# 匹配连续中文汉字的正则（中文约 1~1.5 字符 / Token，英文约 4 字符 / Token）
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")  # 统计 CJK 字符个数


def estimate_text_tokens(text: str) -> int:
    """估算单段中英混合文本或源码的大致 Token 数（零外部词表依赖、速度极快）。"""
    if not text:  # 空字符串返回 0
        return 0  # 无 Token
    cjk_count = len(_CJK_RE.findall(text))  # 统计汉字数量
    other_count = len(text) - cjk_count  # 统计 ASCII / 代码 / 标点数量
    # 经验系数：汉字约 0.75 token/字，英文与源码约 0.28 token/字符，至少返回 1
    return max(1, int(cjk_count * 0.75 + other_count * 0.28))  # 返回保守估算值


def estimate_message_tokens(msg: dict[str, Any]) -> int:
    """估算单条 OpenAI 协议消息（含 role、content 与 tool_calls）的 Token 开销。"""
    tokens = 4  # 每条消息固定角色与框架分隔开销
    content = msg.get("content")  # 读取正文内容
    if isinstance(content, str) and content:  # 估算正文 Token
        tokens += estimate_text_tokens(content)  # 累加正文开销
    tool_calls = msg.get("tool_calls")  # 读取可能挂载的工具调用数组
    if tool_calls:  # 将 tool_calls 序列化后计入 Token
        tokens += estimate_text_tokens(json.dumps(tool_calls, ensure_ascii=False))  # 累加调用开销
    name = msg.get("name")  # 可选工具名称
    if isinstance(name, str) and name:  # 累加工具名开销
        tokens += estimate_text_tokens(name)  # 累加
    return tokens  # 返回单条消息总估算值


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """估算整条 OpenAI messages 对话上下文列表的累计 Token 总数。"""
    return sum(estimate_message_tokens(m) for m in messages) + 3  # 累加全部消息并加回复前缀开销


@dataclass
class CompactionResult:
    """单次上下文压缩操作的诊断报告。"""

    compacted: bool  # 本次是否实际触发了压缩
    before_tokens: int  # 压缩前估算 Token 总数
    after_tokens: int  # 压缩后估算 Token 总数
    removed_messages: int  # 被折叠进结构化摘要的早期消息条数
    messages: list[dict[str, Any]]  # 处理后可直接发给大模型的合法 messages 列表


class ContextCompactor:
    """上下文窗口预算控制器与历史轨迹结构化压缩器。"""

    def __init__(
        self,
        *,
        max_tokens: int = 32000,  # 触发压缩的 Token 预算上限
        keep_recent_messages: int = 8,  # 压缩时完整保留的最新消息条数
        tool_preview_chars: int = 500,  # 摘要中单条工具观察结果预览字符上限
    ) -> None:
        """初始化压缩阈值与保留窗口参数。"""
        self.max_tokens = max(512, max_tokens)  # 下限保护，防止配置过小导致无法保留系统提示词
        self.keep_recent_messages = max(2, keep_recent_messages)  # 至少保留最近 2 条消息
        self.tool_preview_chars = max(80, tool_preview_chars)  # 单条工具摘要至少保留 80 字符

    def _find_safe_split_index(self, non_system: list[dict[str, Any]], raw_split: int) -> int:
        """调整切分下标，确保保留区的首条消息绝不是悬空的 `role='tool'`（严格保持 OpenAI 协议合法）。"""
        split_idx = max(0, min(raw_split, len(non_system)))  # 先约束在合法区间内
        # 若保留区起点落在 tool 消息上，向左回退直至包含其配对的 assistant(tool_calls) 消息
        while split_idx > 0 and split_idx < len(non_system) and non_system[split_idx].get("role") == "tool":
            split_idx -= 1  # 回退一位
        # 若此时左侧恰好停在带 tool_calls 的 assistant 上，则该 assistant 也应归入保留区（不拆散配对）
        if split_idx > 0 and split_idx < len(non_system):
            prev_msg = non_system[split_idx - 1]  # 查看切分点前一条
            if prev_msg.get("role") == "assistant" and prev_msg.get("tool_calls"):  # 避免孤立 tool_calls
                split_idx -= 1  # 向前多保留一条以配对完整
        return split_idx  # 返回协议安全的切分下标

    def _summarize_older_messages(self, older: list[dict[str, Any]]) -> str:
        """将早期多轮对话与工具调用轨迹压缩为高信息密度的结构化 Markdown 摘要。"""
        user_goals: list[str] = []  # 提炼早期用户提问要点
        tool_traces: list[str] = []  # 提炼早期工具调用与关键观察片段
        assistant_notes: list[str] = []  # 提炼早期助手阶段性结论

        for msg in older:  # 顺序扫描待压缩的早期消息
            role = msg.get("role", "")  # 读取角色
            content = str(msg.get("content") or "").strip()  # 读取正文
            if role == "user" and content:  # 保留用户历史需求（超长时截断）
                if content.startswith("[历史上下文自动压缩摘要]"):  # 继承上一轮已压缩摘要的核心内容
                    assistant_notes.append(content[:800])  # 保留前 800 字防止级联丢记忆
                else:  # 普通用户提问
                    user_goals.append(content[:240] + ("..." if len(content) > 240 else ""))  # 记录诉求
            elif role == "assistant":  # 助手消息
                if content and not msg.get("tool_calls"):  # 阶段性纯文本结论
                    assistant_notes.append(content[:300] + ("..." if len(content) > 300 else ""))  # 记录结论
            elif role == "tool":  # 工具观察结果
                t_name = str(msg.get("name") or "tool")  # 工具名称
                first_line = content.splitlines()[0] if content else ""  # 提取首行摘要
                snippet = (  # 截取受控长度的关键观察文本
                    content[: self.tool_preview_chars].replace("\n", " ")
                    + ("..." if len(content) > self.tool_preview_chars else "")
                )
                tool_traces.append(f"- `{t_name}`: {first_line[:120] or snippet[:120]}")  # 生成紧凑轨迹行

        lines: list[str] = [  # 组装结构化压缩摘要块
            "[历史上下文自动压缩摘要]",
            f"（以下由上下文引擎自动压缩早期 {len(older)} 条历史消息生成，保留核心诉求与已调研证据）",
        ]
        if user_goals:  # 写入用户早期目标
            lines.append("### 早期用户诉求")
            for idx, goal in enumerate(user_goals[-5:], start=1):  # 最多保留最近 5 条早期提问
                lines.append(f"{idx}. {goal}")
        if tool_traces:  # 写入早期工具调研轨迹
            lines.append("### 早期已执行的工具与结果概览")
            lines.extend(tool_traces[-12:])  # 最多保留最近 12 条工具摘要
        if assistant_notes:  # 写入早期阶段性结论
            lines.append("### 早期助手阶段性结论")
            for note in assistant_notes[-3:]:  # 最多保留最近 3 条阶段结论
                lines.append(f"- {note}")
        return "\n".join(lines)  # 返回完整摘要文本

    def compact_if_needed(self, messages: list[dict[str, Any]]) -> CompactionResult:
        """检查消息列表 Token 预算；若超限则压缩早期轮次并原地返回合法的新消息列表。"""
        before_tokens = estimate_messages_tokens(messages)  # 统计压缩前总 Token
        if before_tokens <= self.max_tokens or len(messages) <= self.keep_recent_messages + 1:  # 未超限直接放行
            return CompactionResult(
                compacted=False,
                before_tokens=before_tokens,
                after_tokens=before_tokens,
                removed_messages=0,
                messages=list(messages),
            )

        # 分离首条 system 消息与其余对话轨迹
        has_system = bool(messages) and messages[0].get("role") == "system"  # 检查首位是否为 system
        system_msgs = [messages[0]] if has_system else []  # 单独保留 system 消息
        body_msgs = messages[1:] if has_system else list(messages)  # 取出可压缩主体消息

        raw_split = max(0, len(body_msgs) - self.keep_recent_messages)  # 初步计算切分位置
        split_idx = self._find_safe_split_index(body_msgs, raw_split)  # 对齐至协议安全边界
        if split_idx <= 0:  # 无法安全切分（例如全部属于当前单步超长 tool 调用）则不破坏结构
            return CompactionResult(
                compacted=False,
                before_tokens=before_tokens,
                after_tokens=before_tokens,
                removed_messages=0,
                messages=list(messages),
            )

        older_slice = body_msgs[:split_idx]  # 待压缩的早期历史片段
        recent_slice = body_msgs[split_idx:]  # 完整保留的最近上下文片段
        summary_text = self._summarize_older_messages(older_slice)  # 生成结构化摘要

        # 将摘要以 system/user 过渡消息注入在保留区之前，确保紧随其后的消息角色自然衔接
        summary_msg = {"role": "user", "content": summary_text}  # 构造摘要上下文消息
        compacted_messages = system_msgs + [summary_msg] + recent_slice  # 拼装压缩后的合法消息流
        after_tokens = estimate_messages_tokens(compacted_messages)  # 重新统计压缩后 Token 数

        return CompactionResult(  # 返回完整压缩报告
            compacted=True,
            before_tokens=before_tokens,
            after_tokens=after_tokens,
            removed_messages=len(older_slice),
            messages=compacted_messages,
        )
