"""M5 可观测性（Observability）引擎：提供全链路 Trace / Span 持久化记录、模型费用估算与聚合指标查询。"""

from __future__ import annotations  # 启用延迟类型注解解析

import time  # 导入高精度单调时钟计算耗时与相对偏移
import uuid  # 导入 UUID 工具生成全局唯一 trace_id
from typing import Any  # 导入通用类型注解

from sqlalchemy import select  # 导入 SQLAlchemy 2.0 查询构造器

from backend.db import AgentTrace, DatabaseManager, TraceSpan  # 导入数据库管理器与 Trace ORM 模型
from backend.db.models import utc_now  # 导入 UTC 时间函数

# 常见主流大模型参考单价表（美元 / 百万 Token：(输入单价, 输出单价)）
_MODEL_PRICE_PER_MILLION: list[tuple[str, tuple[float, float]]] = [
    ("deepseek-reasoner", (0.55, 2.19)),  # DeepSeek-R1 推理模型
    ("deepseek", (0.27, 1.10)),  # DeepSeek-V3 / Chat
    ("gpt-4o-mini", (0.15, 0.60)),  # OpenAI GPT-4o-mini
    ("gpt-4o", (2.50, 10.00)),  # OpenAI GPT-4o
    ("qwen", (0.30, 0.90)),  # 通义千问主流系列
    ("glm", (0.35, 1.05)),  # 智谱 GLM 系列
    ("claude", (3.00, 15.00)),  # Claude Sonnet 系列
    ("gemini", (0.35, 1.05)),  # Gemini Flash / Pro 参考均值
]


def estimate_cost_usd(model_name: str, prompt_tokens: int, completion_tokens: int) -> float:
    """根据模型名称与输入/输出 Token 数量估算单次调用费用（美元，保留 6 位小数）。"""
    lower_name = (model_name or "").lower()  # 转小写做前缀/子串匹配
    in_price, out_price = 0.30, 1.20  # 未命中特定厂商时的通用参考单价
    for keyword, prices in _MODEL_PRICE_PER_MILLION:  # 匹配已知模型单价
        if keyword in lower_name:  # 命中关键词
            in_price, out_price = prices  # 采用对应单价
            break  # 结束匹配
    cost = (max(0, prompt_tokens) * in_price + max(0, completion_tokens) * out_price) / 1_000_000.0  # 计算美元费用
    return round(cost, 6)  # 保留 6 位小数避免浮点尾噪


def _format_iso(dt: Any) -> str:
    """将数据库 UTC datetime 格式化为带 Z 后缀的标准 ISO-8601 字符串。"""
    return dt.isoformat() + "Z" if dt is not None else ""  # 统一输出 UTC ISO 格式


def _clip_preview(text: str | None, max_len: int = 1200) -> str | None:
    """对存入 Span 的入参/输出预览做安全长度截断，防止巨型日志拖慢观测面板。"""
    if not text:  # 空值返回 None
        return None
    clean = str(text)  # 转为字符串
    return clean if len(clean) <= max_len else clean[:max_len] + "...(truncated)"  # 超长截断


class TraceRecorder:
    """单轮对话的实时 Trace / Span 链路记录器。"""

    def __init__(
        self,
        *,
        db_manager: DatabaseManager,  # 数据库事务管理器
        trace_id: str,  # 当前 Trace 唯一 ID
        model_name: str,  # 当前大模型名称
    ) -> None:
        """初始化单轮记录器时钟与累计指标。"""
        self.db_manager = db_manager  # 绑定数据库管理器
        self.trace_id = trace_id  # 绑定 trace_id
        self.model_name = model_name  # 记录模型名
        self._started_at = time.perf_counter()  # 记录 Trace 启动单调时钟
        self._seq = 0  # Span 递增序号
        self._total_tool_calls = 0  # 累计工具调用次数
        self._failed_tool_calls = 0  # 累计工具失败次数
        self._prompt_tokens = 0  # 累计输入 Token
        self._completion_tokens = 0  # 累计输出 Token
        self._total_tokens = 0  # 累计总 Token

    def elapsed_ms(self) -> float:
        """返回自 Trace 启动至今已经过的毫秒数。"""
        return round((time.perf_counter() - self._started_at) * 1000.0, 1)  # 保留 1 位小数

    def add_span(
        self,
        *,
        step: int,  # 所属步号
        span_type: str,  # 类型：llm / tool / compaction / approval
        name: str,  # 名称（模型名或工具名）
        status: str = "ok",  # 状态：ok / error / interrupted
        duration_ms: float = 0.0,  # 耗时（毫秒）
        start_offset_ms: float | None = None,  # 可选起点偏移毫秒（默认按当前偏移反推）
        prompt_tokens: int = 0,  # 输入 Token
        completion_tokens: int = 0,  # 输出 Token
        total_tokens: int = 0,  # 总 Token
        input_preview: str | None = None,  # 入参摘要
        output_preview: str | None = None,  # 输出摘要
    ) -> None:
        """写入一条结构化子 Span 到数据库并同步更新内存累计计数。"""
        self._seq += 1  # 序号递增
        now_offset = self.elapsed_ms()  # 当前偏移
        offset = max(0.0, round(now_offset - duration_ms, 1)) if start_offset_ms is None else max(0.0, round(start_offset_ms, 1))

        if span_type == "tool":  # 维护工具调用成功/失败统计
            self._total_tool_calls += 1  # 工具总数加 1
            if status != "ok":  # 失败计数加 1
                self._failed_tool_calls += 1
        if total_tokens > 0 or prompt_tokens > 0 or completion_tokens > 0:  # 累加 Token 统计
            self._prompt_tokens += int(prompt_tokens)
            self._completion_tokens += int(completion_tokens)
            self._total_tokens += int(total_tokens or (prompt_tokens + completion_tokens))

        with self.db_manager.session_scope() as db:  # 开启事务落库 Span
            span = TraceSpan(
                trace_id=self.trace_id,
                seq=self._seq,
                step=step,
                span_type=span_type,
                name=name[:120],
                status=status,
                start_offset_ms=offset,
                duration_ms=round(max(0.0, duration_ms), 1),
                prompt_tokens=int(prompt_tokens),
                completion_tokens=int(completion_tokens),
                total_tokens=int(total_tokens or (prompt_tokens + completion_tokens)),
                input_preview=_clip_preview(input_preview),
                output_preview=_clip_preview(output_preview),
                created_at=utc_now(),
            )
            db.add(span)  # 写入 Span 表
            db.flush()

    def finish(
        self,
        *,
        status: str = "completed",  # 终态：completed / interrupted / error
        total_steps: int = 1,  # 总步数
        usage: dict[str, Any] | None = None,  # 可选外部汇总 usage（若大于累计值则同步）
    ) -> dict[str, Any]:
        """结束当前 Trace，计算总耗时与估算费用并回写主表。"""
        if usage:  # 兼容流式汇总的最终 Token 统计
            p_tok = int(usage.get("prompt_tokens", 0) or 0)
            c_tok = int(usage.get("completion_tokens", 0) or 0)
            t_tok = int(usage.get("total_tokens", 0) or 0)
            self._prompt_tokens = max(self._prompt_tokens, p_tok)
            self._completion_tokens = max(self._completion_tokens, c_tok)
            self._total_tokens = max(self._total_tokens, t_tok or (p_tok + c_tok))

        total_dur_ms = self.elapsed_ms()  # 计算整轮总耗时
        cost_usd = estimate_cost_usd(self.model_name, self._prompt_tokens, self._completion_tokens)  # 估算美元费用

        with self.db_manager.session_scope() as db:  # 回写主表终态指标
            record = db.get(AgentTrace, self.trace_id)
            if record is not None:
                record.status = status
                record.total_steps = max(0, int(total_steps))
                record.total_tool_calls = self._total_tool_calls
                record.failed_tool_calls = self._failed_tool_calls
                record.prompt_tokens = self._prompt_tokens
                record.completion_tokens = self._completion_tokens
                record.total_tokens = self._total_tokens
                record.estimated_cost_usd = cost_usd
                record.duration_ms = total_dur_ms
                record.finished_at = utc_now()
                db.flush()
                return TraceManager._trace_to_dict(record)  # 返回最新汇总 DTO
        return {"trace_id": self.trace_id, "status": status}  # 兜底返回


class TraceManager:
    """应用级可观测性服务：创建 Trace、查询历史 Trace 列表、Span 瀑布流与全局聚合统计。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        """注入数据库管理器实例。"""
        self.db_manager = db_manager  # 绑定事务管理器

    def start_trace(
        self,
        *,
        session_id: str,  # 所属会话 ID
        turn_id: str,  # 所属轮次 ID
        execution_mode: str,  # single / multi_agent
        model_name: str,  # 模型名称
        user_query: str,  # 用户提问
    ) -> TraceRecorder:
        """创建一条运行态 AgentTrace 记录并返回对应的 TraceRecorder。"""
        trace_id = f"trc_{uuid.uuid4().hex[:16]}"  # 生成唯一 trace_id
        with self.db_manager.session_scope() as db:  # 落库主表初始记录
            record = AgentTrace(
                id=trace_id,
                session_id=session_id,
                turn_id=turn_id,
                execution_mode=execution_mode,
                model_name=model_name,
                user_query=user_query.strip()[:480],
                status="running",
                created_at=utc_now(),
            )
            db.add(record)
            db.flush()
        return TraceRecorder(db_manager=self.db_manager, trace_id=trace_id, model_name=model_name)  # 返回记录器

    def list_traces(self, *, session_id: str | None = None, limit: int = 30) -> dict[str, Any]:
        """按创建时间倒序查询 Trace 列表，并同步计算聚合统计概览（工具成功率、平均耗时、总费用等）。"""
        with self.db_manager.session_scope() as db:  # 开启只读查询事务
            stmt = select(AgentTrace)  # 构造基础查询
            if session_id:  # 可选按会话过滤
                stmt = stmt.where(AgentTrace.session_id == session_id)
            stmt = stmt.order_by(AgentTrace.created_at.desc()).limit(max(1, min(limit, 100)))  # 倒序限条
            rows = list(db.scalars(stmt).all())  # 拉取记录
            items = [self._trace_to_dict(r) for r in rows]  # 转为 DTO

        total_traces = len(items)  # Trace 总数
        total_tools = sum(i["total_tool_calls"] for i in items)  # 工具调用总次数
        failed_tools = sum(i["failed_tool_calls"] for i in items)  # 工具失败总次数
        tool_success_rate = round(((total_tools - failed_tools) / total_tools) * 100.0, 1) if total_tools > 0 else 100.0  # 成功率
        avg_duration_ms = round(sum(i["duration_ms"] for i in items) / total_traces, 1) if total_traces > 0 else 0.0  # 平均耗时
        avg_steps = round(sum(i["total_steps"] for i in items) / total_traces, 2) if total_traces > 0 else 0.0  # 平均步数
        total_tokens = sum(i["total_tokens"] for i in items)  # 总 Token
        total_cost_usd = round(sum(i["estimated_cost_usd"] for i in items), 6)  # 总估算费用

        return {  # 返回概览指标与 Trace 列表
            "overview": {
                "total_traces": total_traces,
                "avg_steps": avg_steps,
                "avg_duration_ms": avg_duration_ms,
                "total_tool_calls": total_tools,
                "tool_success_rate": tool_success_rate,
                "total_tokens": total_tokens,
                "total_cost_usd": total_cost_usd,
            },
            "items": items,
        }

    def get_trace_detail(self, trace_id: str) -> dict[str, Any] | None:
        """查询单条 Trace 的完整元信息及按 seq 排序的子 Span 瀑布流详情。"""
        with self.db_manager.session_scope() as db:  # 开启只读事务
            record = db.get(AgentTrace, trace_id)  # 查询主记录
            if record is None:  # 不存在返回 None
                return None
            trace_dto = self._trace_to_dict(record)  # 转换主记录
            span_stmt = select(TraceSpan).where(TraceSpan.trace_id == trace_id).order_by(TraceSpan.seq.asc())  # 按序查子 Span
            span_rows = list(db.scalars(span_stmt).all())  # 拉取全部 Span
            spans = [self._span_to_dict(s) for s in span_rows]  # 转为 DTO 列表
            return {"trace": trace_dto, "spans": spans}  # 返回完整详情

    @staticmethod
    def _trace_to_dict(record: AgentTrace) -> dict[str, Any]:
        """将 AgentTrace ORM 实体转为标准字典 DTO。"""
        return {
            "trace_id": record.id,
            "session_id": record.session_id,
            "turn_id": record.turn_id,
            "execution_mode": record.execution_mode,
            "model_name": record.model_name,
            "user_query": record.user_query,
            "status": record.status,
            "total_steps": record.total_steps,
            "total_tool_calls": record.total_tool_calls,
            "failed_tool_calls": record.failed_tool_calls,
            "prompt_tokens": record.prompt_tokens,
            "completion_tokens": record.completion_tokens,
            "total_tokens": record.total_tokens,
            "estimated_cost_usd": record.estimated_cost_usd,
            "duration_ms": record.duration_ms,
            "created_at": _format_iso(record.created_at),
            "finished_at": _format_iso(record.finished_at),
        }

    @staticmethod
    def _span_to_dict(span: TraceSpan) -> dict[str, Any]:
        """将 TraceSpan ORM 实体转为标准字典 DTO。"""
        return {
            "id": span.id,
            "trace_id": span.trace_id,
            "seq": span.seq,
            "step": span.step,
            "span_type": span.span_type,
            "name": span.name,
            "status": span.status,
            "start_offset_ms": span.start_offset_ms,
            "duration_ms": span.duration_ms,
            "prompt_tokens": span.prompt_tokens,
            "completion_tokens": span.completion_tokens,
            "total_tokens": span.total_tokens,
            "input_preview": span.input_preview or "",
            "output_preview": span.output_preview or "",
            "created_at": _format_iso(span.created_at),
        }
