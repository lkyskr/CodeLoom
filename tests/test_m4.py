"""M4 上下文工程、长期记忆、Multi-Agent 编排与 MCP 动态工具发现自动化验收测试套件。

覆盖核心验收标准：
1. 上下文自动压缩（Compaction）：模拟 16 轮连续工具调用，验证超过 Token 阈值自动折叠早期消息、
   Token 显著下降且严格保持 OpenAI `assistant(tool_calls)` 与 `tool` 配对合法。
2. 跨会话长期记忆：自动提炼成功测试命令与用户规范，新开会话自动召回并注入 System Prompt，
   同时验证 `/api/memories` CRUD 接口。
3. Multi-Agent（`Planner → Coder → Reviewer`）：验证只读/写测权限隔离、三阶段上下文隔离与复用 M3 `plan_update` 协议。
4. 标准 stdio MCP 客户端：真实拉起 `demo_mcp_server.py` 完成 JSON-RPC 2.0 握手、`tools/list` 动态挂载
   到 `ToolRegistry`，并端到端调用 `mcp_demo__repo_metrics` 与 `mcp_demo__todo_scanner` 返回真实统计结果。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import asyncio  # 导入异步运行工具
import json  # 导入 JSON 解析模块
from pathlib import Path  # 导入 Path 类操作临时目录
from types import SimpleNamespace  # 导入轻量对象构造模拟流式响应
from typing import Any  # 导入通用类型注解

from fastapi.testclient import TestClient  # 导入 FastAPI 测试客户端
from qdrant_client import QdrantClient  # 导入内存 Qdrant 客户端

from backend.agent.context import ContextCompactor, estimate_messages_tokens  # 导入 M4 上下文压缩器
from backend.main import create_app  # 导入应用工厂
from backend.rag import LocalHashEmbedder  # 导入本地向量器
from backend.tools import ToolContext  # 导入工具上下文


def _make_text_chunk(text: str) -> Any:
    """构造模拟大模型正文流式分片。"""
    delta = SimpleNamespace(content=text, tool_calls=None, reasoning_content=None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)


class _FakeAsyncStream:
    """可异步迭代的 Mock OpenAI 流对象。"""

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
    """按预设剧本顺序返回流式响应并记录每次调用入参的 Mock 客户端。"""

    def __init__(self, scripted_turns: list[list[Any]]) -> None:
        self._turns = list(scripted_turns)
        self.calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs: Any) -> _FakeAsyncStream:
        self.calls.append(kwargs)
        if not self._turns:
            return _FakeAsyncStream([_make_text_chunk("默认完成")])
        return _FakeAsyncStream(self._turns.pop(0))


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """解析完整 SSE 响应文本为 `(event_name, data_dict)` 列表。"""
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


def test_context_compactor_preserves_tool_pairing_over_16_steps() -> None:
    """验收测试 1：模拟 16 步长对话超限触发自动压缩，Token 显著下降且工具调用配对 100% 合法。"""
    messages: list[dict[str, Any]] = [  # 构造超长多步对话上下文
        {"role": "system", "content": "你是 CodeLoom。"},
        {"role": "user", "content": "请全面排查整个项目的认证与持久化架构。"},
    ]
    for i in range(1, 17):  # 连续模拟 16 步工具调用与大段源码 Observation
        call_id = f"call_step_{i}"
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": call_id, "type": "function", "function": {"name": "read_file", "arguments": f'{{"path": "mod_{i}.py"}}'}}
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "name": "read_file",
                "content": f"文件 `mod_{i}.py` 内容：\n" + (f"def func_{i}(): return {i}\n" * 60),
            }
        )

    before = estimate_messages_tokens(messages)  # 计算压缩前 Token
    compactor = ContextCompactor(max_tokens=1500, keep_recent_messages=6, tool_preview_chars=120)  # 触发压缩阈值
    res = compactor.compact_if_needed(messages)  # 执行压缩

    assert res.compacted is True  # 确认已触发压缩
    assert res.after_tokens < res.before_tokens * 0.5  # 压缩后 Token 显著下降超 50%
    assert res.removed_messages >= 20  # 早期轮次已折叠进摘要
    assert res.messages[0]["role"] == "system"  # system 消息完整保留在首位
    assert "[历史上下文自动压缩摘要]" in res.messages[1]["content"]  # 注入了结构化摘要
    # 关键协议断言：保留区首条消息绝不是悬空 role="tool"，且每个 tool 前面都有配对的 assistant(tool_calls)
    assert res.messages[2]["role"] != "tool"
    seen_call_ids: set[str] = set()
    for msg in res.messages:
        if msg["role"] == "assistant" and msg.get("tool_calls"):
            for tc in msg["tool_calls"]:
                seen_call_ids.add(tc["id"])
        elif msg["role"] == "tool":
            assert msg["tool_call_id"] in seen_call_ids  # 严格配对合法


def test_long_term_memory_extract_recall_and_api(tmp_path: Path) -> None:
    """验收测试 2：验证跨会话长期记忆自动沉淀、新会话自动召回注入 System Prompt 与 CRUD 接口。"""
    repo = tmp_path / "mem_repo"  # 临时仓库
    repo.mkdir()
    (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")

    db_file = tmp_path / "m4_mem.db"
    app = create_app(
        database_url=f"sqlite:///{db_file.as_posix()}",
        qdrant_client=QdrantClient(":memory:"),
        embedder=LocalHashEmbedder(dim=64),
    )
    fake_llm = _FakeOpenAIClient(
        scripted_turns=[
            [_make_text_chunk("收到，已记下你们的测试命令约定！")],
            [_make_text_chunk("根据长期记忆，运行 `pytest -v tests/` 即可验证。")],
        ]
    )
    app.state.llm_client = fake_llm

    with TestClient(app) as client:
        # 1. 通过接口手动沉淀一条测试命令记忆，再发一条带“记住”的对话验证自动提炼
        m_resp = client.post(
            "/api/memories",
            json={
                "repo_path": str(repo),
                "category": "test_command",
                "title": "项目测试命令约定",
                "content": "运行 `pytest -v tests/` 执行全量单测",
            },
        )
        assert m_resp.status_code == 200
        mem_id = m_resp.json()["id"]

        # 会话 1：含“记住”关键词的用户约定，结束后应自动提炼沉淀
        r1 = client.post(
            "/api/chat/stream",
            json={"session_id": "sess-mem-1", "message": "记住：本项目所有接口必须使用中文注释。", "repo_path": str(repo)},
        )
        assert r1.status_code == 200

        # 确认当前仓库已沉淀至少 2 条记忆（手动 + 自动提炼）
        mem_list = client.get("/api/memories", params={"repo_path": str(repo)}).json()
        assert len(mem_list) >= 2

        # 2. 开启全新会话 sess-mem-2 提问，验证 System Prompt 自动注入了跨会话长期记忆
        r2 = client.post(
            "/api/chat/stream",
            json={"session_id": "sess-mem-2", "message": "这个项目的测试命令是什么？", "repo_path": str(repo)},
        )
        assert r2.status_code == 200
        sys_prompt = fake_llm.calls[1]["messages"][0]["content"]  # 检查新会话发给模型的 System Prompt
        assert "项目长期记忆" in sys_prompt and "pytest -v tests/" in sys_prompt  # 跨会话记忆成功召回注入

        # 3. 验证删除记忆接口
        del_resp = client.delete(f"/api/memories/{mem_id}")
        assert del_resp.status_code == 200 and del_resp.json()["deleted"] is True


def test_multi_agent_planner_coder_reviewer_orchestration(tmp_path: Path) -> None:
    """验收测试 3：验证 Planner -> Coder -> Reviewer 权限隔离、上下文隔离与复用 plan_update 协议。"""
    repo = tmp_path / "ma_repo"
    repo.mkdir()
    (repo / "app.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")

    db_file = tmp_path / "m4_ma.db"
    app = create_app(
        database_url=f"sqlite:///{db_file.as_posix()}",
        qdrant_client=QdrantClient(":memory:"),
        embedder=LocalHashEmbedder(dim=64),
    )
    # 3 个角色各执行 1 轮：Planner（只读） -> Coder（读写） -> Reviewer（只读）
    fake_llm = _FakeOpenAIClient(
        scripted_turns=[
            [_make_text_chunk("计划：检查 `app.py` 并确认 `hello()` 返回值。")],
            [_make_text_chunk("执行完毕：已核实 `[app.py:1-2]` 实现符合预期。")],
            [_make_text_chunk("PASS：代码简洁清晰，无回归风险。")],
        ]
    )
    app.state.llm_client = fake_llm

    with TestClient(app) as client:
        resp = client.post(
            "/api/chat/stream",
            json={
                "session_id": "sess-multi-1",
                "message": "分析并评审 app.py",
                "repo_path": str(repo),
                "execution_mode": "multi_agent",
            },
        )
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)

        # 验证共发生 3 次独立角色调用，且 Planner 与 Reviewer 均不具备 edit_file / run_shell 写权限
        assert len(fake_llm.calls) == 3
        planner_tools = {t["function"]["name"] for t in (fake_llm.calls[0]["tools"] or [])}
        coder_tools = {t["function"]["name"] for t in (fake_llm.calls[1]["tools"] or [])}
        reviewer_tools = {t["function"]["name"] for t in (fake_llm.calls[2]["tools"] or [])}
        assert "edit_file" not in planner_tools and "run_shell" not in planner_tools  # Planner 只读隔离
        assert "edit_file" in coder_tools and "run_shell" in coder_tools  # Coder 拥有完整写测权限
        assert "edit_file" not in reviewer_tools and "run_shell" not in reviewer_tools  # Reviewer 只读隔离

        # 验证全程复用 M3 `plan_update` 协议且最终 3 阶段全部完成为 done
        plan_events = [d["steps"] for n, d in events if n == "plan_update"]
        assert len(plan_events) >= 4  # 初始 -> 阶段2 -> 阶段3 -> 全部完成
        assert all(s["status"] == "done" for s in plan_events[-1])  # 全部 3 阶段打勾

        final_text = "".join(d["content"] for n, d in events if n == "delta")
        assert "Planner 规划方案" in final_text and "Coder 执行与验证" in final_text and "Reviewer 独立审查" in final_text


def test_mcp_stdio_dynamic_discovery_and_execution(tmp_path: Path) -> None:
    """验收测试 4：真实拉起 stdio MCP Server 完成握手、动态挂载工具到 ToolRegistry 并执行返回结果。"""
    repo = tmp_path / "mcp_repo"
    repo.mkdir()
    (repo / "demo.py").write_text("# TODO: 补充异常处理\ndef calc(x):\n    return x * 2\n", encoding="utf-8")

    db_file = tmp_path / "m4_mcp.db"
    app = create_app(
        database_url=f"sqlite:///{db_file.as_posix()}",
        qdrant_client=QdrantClient(":memory:"),
        embedder=LocalHashEmbedder(dim=64),
    )

    with TestClient(app) as client:
        # 1. 通过 API 一键连接内置标准 stdio MCP Server（demo_mcp_server.py）
        conn_resp = client.post("/api/mcp/connect", json={"name": "demo", "use_demo": True})
        assert conn_resp.status_code == 200
        body = conn_resp.json()
        assert body["name"] == "demo"
        assert "mcp_demo__repo_metrics" in body["tools"]  # 动态发现并挂载成功
        assert "mcp_demo__todo_scanner" in body["tools"]

        # 2. 验证 /api/config 已动态暴露外部 MCP 工具给大模型
        cfg_tools = {t["name"] for t in client.get("/api/config").json()["tools"]}
        assert "mcp_demo__repo_metrics" in cfg_tools

        # 3. 通过 ToolRegistry 真实代理调用远端 MCP 工具执行统计与 TODO 扫描
        ok1, out1 = asyncio.run(
            app.state.registry.execute("mcp_demo__repo_metrics", {"path": str(repo)}, ToolContext(repo_root=repo))
        )
        assert ok1 is True and ".py: 1 个文件" in out1  # 真实子进程返回统计结果

        ok2, out2 = asyncio.run(
            app.state.registry.execute("mcp_demo__todo_scanner", {"path": str(repo)}, ToolContext(repo_root=repo))
        )
        assert ok2 is True and "补充异常处理" in out2  # 真实子进程扫描到 TODO 注释

        # 4. 断开 MCP 服务并验证动态工具已从 ToolRegistry 干净卸载
        disc_resp = client.delete("/api/mcp/servers/demo")
        assert disc_resp.status_code == 200 and disc_resp.json()["disconnected"] is True
        assert app.state.registry.get("mcp_demo__repo_metrics") is None  # 工具已卸载
