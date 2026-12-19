"""M5 可观测性（Trace / Span）与自动化评测（Eval）验收测试套件。

覆盖核心验收标准：
1. 全链路 Trace / Span 自动采集：验证对话流式接口自动创建 Trace、记录 LLM 与 Tool 子 Span、
   计算费用与工具成功率，并通过 `GET /api/traces` 与 `GET /api/traces/{trace_id}` 准确返回瀑布流。
2. 标准化评测集与跑分引擎：验证 `eval/dataset.json` 含 10 条 QA + 10 条 Bugfix 用例，
   验证 `evaluate_rag`（Hit Rate / MRR）、`evaluate_bugfix`（真实 pytest Pass@1）与 `compare_reports` 对比报告。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import json  # 导入 JSON 解析模块
from pathlib import Path  # 导入 Path 类
from types import SimpleNamespace  # 导入轻量对象构造模拟流式响应
from typing import Any  # 导入通用类型注解

from fastapi.testclient import TestClient  # 导入 FastAPI 测试客户端
from qdrant_client import QdrantClient  # 导入内存 Qdrant 客户端

from backend.main import create_app  # 导入应用工厂
from backend.observability import estimate_cost_usd  # 导入费用估算函数
from backend.rag import LocalHashEmbedder  # 导入本地向量器
from eval.run_eval import compare_reports, evaluate_bugfix, evaluate_rag, load_dataset  # 导入评测引擎函数


def _make_text_chunk(text: str, *, usage: dict[str, int] | None = None) -> Any:
    """构造模拟大模型正文流式分片（支持附带 usage 统计）。"""
    delta = SimpleNamespace(content=text, tool_calls=None, reasoning_content=None)
    usage_obj = SimpleNamespace(**usage) if usage else None
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=usage_obj)


def _make_tool_chunk(index: int, call_id: str, name: str, arguments: str) -> Any:
    """构造模拟大模型工具调用流式分片。"""
    fn = SimpleNamespace(name=name, arguments=arguments)
    tc = SimpleNamespace(index=index, id=call_id, function=fn)
    delta = SimpleNamespace(content=None, tool_calls=[tc], reasoning_content=None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)


class _FakeAsyncStream:
    """可异步迭代的 Mock 流对象。"""

    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks

    def __aiter__(self) -> "_FakeAsyncStream":
        self._idx = 0
        return self

    async def __anext__(self) -> Any:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        item = self._chunks[self._idx]
        self._idx += 1
        return item


class _FakeOpenAIClient:
    """按剧本返回流式分片的 Mock AsyncOpenAI 客户端。"""

    def __init__(self, scripted_turns: list[list[Any]]) -> None:
        self._turns = list(scripted_turns)
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **_kwargs: Any) -> _FakeAsyncStream:
        if not self._turns:
            return _FakeAsyncStream([_make_text_chunk("完成")])
        return _FakeAsyncStream(self._turns.pop(0))


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """解析 SSE 响应文本为 `(event_name, data)` 列表。"""
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        ev_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if ev_name and data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


def test_trace_observability_end_to_end(tmp_path: Path) -> None:
    """验收测试 1：验证对话自动采集 Trace 与 LLM/Tool Spans、费用估算及 /api/traces 查询接口。"""
    repo = tmp_path / "obs_repo"
    repo.mkdir()
    (repo / "hello.py").write_text("print('hello')\n", encoding="utf-8")

    # 校验费用估算函数精度
    cost = estimate_cost_usd("deepseek-chat", 100_000, 50_000)
    assert cost > 0.0

    db_file = tmp_path / "m5_obs.db"
    app = create_app(
        database_url=f"sqlite:///{db_file.as_posix()}",
        qdrant_client=QdrantClient(":memory:"),
        embedder=LocalHashEmbedder(dim=64),
    )
    app.state.llm_client = _FakeOpenAIClient(
        scripted_turns=[
            [_make_tool_chunk(0, "call_obs_1", "list_dir", '{"path": "."}')],
            [
                _make_text_chunk(
                    "已查看目录，包含 `hello.py`。",
                    usage={"prompt_tokens": 500, "completion_tokens": 120, "total_tokens": 620},
                )
            ],
        ]
    )

    with TestClient(app) as client:
        # 1. 发起一次带工具调用的对话，验证 done 事件附带 trace_id
        resp = client.post(
            "/api/chat/stream",
            json={"session_id": "sess-obs-1", "message": "看看目录结构", "repo_path": str(repo)},
        )
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        done_evt = next(d for n, d in events if n == "done")
        trace_id = done_evt.get("trace_id", "")
        assert trace_id.startswith("trc_")  # 成功返回 trace_id

        # 2. 验证 GET /api/traces 概览统计与列表
        list_res = client.get("/api/traces", params={"session_id": "sess-obs-1"}).json()
        assert list_res["overview"]["total_traces"] == 1
        assert list_res["overview"]["total_tool_calls"] == 1
        assert list_res["overview"]["tool_success_rate"] == 100.0
        assert list_res["overview"]["total_tokens"] == 620
        assert list_res["overview"]["total_cost_usd"] > 0.0

        # 3. 验证 GET /api/traces/{trace_id} 返回完整 LLM 与 Tool 瀑布流 Spans
        detail = client.get(f"/api/traces/{trace_id}").json()
        assert detail["trace"]["status"] == "completed"
        span_types = [s["span_type"] for s in detail["spans"]]
        assert "llm" in span_types and "tool" in span_types  # 同时记录了 LLM 推理与工具调用 Span
        tool_span = next(s for s in detail["spans"] if s["span_type"] == "tool")
        assert tool_span["name"] == "list_dir" and tool_span["status"] == "ok"


def test_eval_dataset_and_runner_metrics() -> None:
    """验收测试 2：验证 20 条评测集结构、RAG Hit Rate/MRR、Bugfix Pass@1 与基线对比逻辑。"""
    dataset = load_dataset()  # 加载标准评测集
    assert len(dataset["qa_cases"]) == 10  # 严格包含 10 条代码库问答用例
    assert len(dataset["bugfix_cases"]) == 10  # 严格包含 10 条带单测 Bug 修复用例

    # 1. 对 2 条 Bugfix 子集执行隔离沙箱跑分（修前必败、修后必绿 -> Pass@1 = 100%）
    mini_bug_ds = {"bugfix_cases": dataset["bugfix_cases"][:2]}
    bug_res = evaluate_bugfix(mini_bug_ds, live=False)
    assert bug_res["total_cases"] == 2
    assert bug_res["passed_count"] == 2 and bug_res["pass_at_1_pct"] == 100.0

    # 2. 对 2 条 QA 子集分别运行开/关 Rerank 评测并验证基线对比函数
    mini_qa_ds = {"qa_cases": dataset["qa_cases"][:2]}
    rag_on = evaluate_rag(mini_qa_ds, enable_rerank=True, top_k=5)
    rag_off = evaluate_rag(mini_qa_ds, enable_rerank=False, top_k=5)
    assert rag_on["hit_rate_pct"] >= 50.0 and rag_on["mrr"] > 0.0
    diff = compare_reports({"rag": rag_on, "bugfix": bug_res}, {"rag": rag_off, "bugfix": bug_res})
    assert "rag_hit_rate_delta" in diff and "rag_mrr_delta" in diff and "bugfix_pass_at_1_delta" in diff
