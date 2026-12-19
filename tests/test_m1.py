"""M1 里程碑完整自动化测试套件。

覆盖范围：
1. ToolRegistry：JSON Schema 生成、参数校验失败自恢复、超长输出截断保护。
2. 4 个只读工具：list_dir、read_file（分页与路径穿越安全拦截）、grep_search、git_log。
3. 原生流式 Agent Loop：模拟多轮流式 tool_calls 碎片拼接 -> 真实工具执行 -> 流式最终回复。
4. FastAPI 接口集成测试：/api/health、/api/config、/api/chat/stream（SSE 帧解析）与 /api/sessions 清理。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import asyncio  # 导入 asyncio 运行异步工具和 Agent Loop 测试
import json  # 导入 json 解析 SSE 事件载荷
from pathlib import Path  # 导入 Path 创建临时测试仓库文件
from types import SimpleNamespace  # 导入 SimpleNamespace 轻量构造 Mock 流式 Chunk 对象

from fastapi.testclient import TestClient  # 导入 FastAPI 官方同步测试客户端

from backend.agent.loop import run_agent_loop  # 导入待测原生 ReAct 执行器
from backend.config import Settings  # 从配置包导入配置类构造测试隔离配置
from backend.db import ChatSession  # 导入会话表模型，用于断言软删除审计字段
from backend.main import create_app  # 导入应用工厂
from backend.tools import ToolContext, build_default_registry  # 从工具包导入上下文与默认注册表
from backend.utils import truncate_output  # 从公共工具包导入文本截断辅助函数


class _FakeAsyncStream:
    """模拟 OpenAI 异步流式响应迭代器，按顺序逐块产出预设的 Chunk。"""

    def __init__(self, chunks: list[SimpleNamespace]) -> None:
        """保存待产出的流式分片列表。"""
        self._chunks = chunks  # 预设分片序列

    def __aiter__(self) -> _FakeAsyncStream:
        """返回异步迭代器自身并重置游标。"""
        self._iter = iter(self._chunks)  # 创建内部同步迭代器
        return self  # 返回自身

    async def __anext__(self) -> SimpleNamespace:
        """异步返回下一个分片，耗尽时抛出 StopAsyncIteration。"""
        try:  # 尝试获取下一项
            return next(self._iter)  # 返回下一个模拟分片
        except StopIteration as exc:  # 序列结束
            raise StopAsyncIteration from exc  # 转换为异步迭代终止异常


class _FakeCompletions:
    """模拟 client.chat.completions.create 接口，按轮次返回不同流式脚本。"""

    def __init__(self, scripted_turns: list[list[SimpleNamespace]]) -> None:
        """保存每一轮 LLM 调用对应的流式分片列表。"""
        self._turns = scripted_turns  # 多轮脚本队列
        self.calls: list[dict] = []  # 记录每次调用的入参，便于断言验证

    async def create(self, **kwargs) -> _FakeAsyncStream:
        """记录入参快照并弹出当前轮次对应的模拟流对象。"""
        snapshot = dict(kwargs)  # 复制调用参数字典
        if "messages" in snapshot and isinstance(snapshot["messages"], list):  # 对消息列表做浅拷贝快照
            snapshot["messages"] = list(snapshot["messages"])  # 防止后续原地 append 影响调用时刻断言
        self.calls.append(snapshot)  # 保存本轮发给模型的 messages 与 tools 快照
        turn_index = len(self.calls) - 1  # 计算当前轮次索引
        return _FakeAsyncStream(self._turns[turn_index])  # 返回对应模拟流


class _FakeOpenAIClient:
    """轻量级 Mock AsyncOpenAI 客户端，仅暴露 chat.completions 结构。"""

    def __init__(self, scripted_turns: list[list[SimpleNamespace]]) -> None:
        """按 OpenAI SDK 层级组装 chat.completions 模拟对象。"""
        self.completions = _FakeCompletions(scripted_turns)  # 创建模拟 completions
        self.chat = SimpleNamespace(completions=self.completions)  # 挂载到 chat 属性


def _make_text_chunk(text: str, total_tokens: int = 0, reasoning: str | None = None) -> SimpleNamespace:
    """构造一个包含正文增量或思维链增量的模拟流式 Chunk。"""
    delta = SimpleNamespace(content=text, reasoning_content=reasoning, tool_calls=None)  # 增量对象
    usage = (  # 可选附带 Token 统计信息
        SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=total_tokens)
        if total_tokens > 0
        else None
    )
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=usage)  # 返回模拟 Chunk


def _make_tool_chunk(
    *,
    index: int = 0,  # 工具槽位索引
    call_id: str | None = None,  # 调用 ID（通常只在首片出现）
    name: str | None = None,  # 函数名片段
    arguments: str | None = None,  # JSON 参数碎片
) -> SimpleNamespace:
    """构造一个包含流式 tool_calls 碎片的模拟 Chunk，用于验证跨片拼接逻辑。"""
    fn = SimpleNamespace(name=name, arguments=arguments)  # 函数名与参数增量
    tc = SimpleNamespace(index=index, id=call_id, function=fn)  # 单个工具调用增量
    delta = SimpleNamespace(content=None, tool_calls=[tc])  # 包装为 delta
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)  # 返回模拟 Chunk


def _build_sample_repo(tmp_path: Path) -> Path:
    """在临时目录构建一个包含源码和忽略目录的小型样例仓库。"""
    (tmp_path / "src").mkdir()  # 创建 src 源码目录
    (tmp_path / "__pycache__").mkdir()  # 创建应被忽略的缓存目录
    (tmp_path / "__pycache__" / "ignored.pyc").write_bytes(b"\x00binary")  # 写入二进制忽略文件
    (tmp_path / "src" / "app.py").write_text(  # 写入多行示例 Python 文件
        "\n".join(
            [
                "def greet(name: str) -> str:",  # 第 1 行
                "    '''返回问候语'''",  # 第 2 行
                "    return f'Hello, {name}!'",  # 第 3 行
                "",  # 第 4 行
                "if __name__ == '__main__':",  # 第 5 行
                "    print(greet('CodeLoom'))",  # 第 6 行
            ]
        ),
        encoding="utf-8",
    )
    return tmp_path  # 返回样例仓库根目录


def test_registry_schema_validation_and_truncation(tmp_path: Path) -> None:
    """测试 ToolRegistry 的 Schema 导出、参数报错自恢复与超长文本截断。"""
    registry = build_default_registry()  # 创建默认 M1 注册表
    schemas = registry.to_openai_tools()  # 导出 OpenAI tools Schema 列表
    names = {item["function"]["name"] for item in schemas}  # 提取所有已注册工具名集合
    assert {"list_dir", "read_file", "grep_search", "git_log"}.issubset(names)  # 校验 M1 4 个只读工具齐全

    ctx = ToolContext(repo_root=tmp_path, max_output_chars=500)  # 构造工具上下文

    # 场景 1：非法 JSON 参数应返回 ok=False 及可读错误，不能抛异常崩溃
    ok_json, msg_json = asyncio.run(registry.execute("read_file", "{bad json", ctx))
    assert not ok_json  # 确认返回失败状态
    assert "不是合法 JSON" in msg_json  # 确认给出明确提示

    # 场景 2：缺少必填字段 path 应触发 Pydantic 校验错误并回传模型
    ok_val, msg_val = asyncio.run(registry.execute("read_file", "{}", ctx))
    assert not ok_val  # 确认校验拦截
    assert "参数校验失败" in msg_val  # 确认包含错误原因

    # 场景 3：未知工具名应提示真实可用工具列表
    ok_missing, msg_missing = asyncio.run(registry.execute("unknown_tool", "{}", ctx))
    assert not ok_missing  # 确认失败
    assert "read_file" in msg_missing  # 确认提示了可用工具名

    # 场景 4：超长文本截断逻辑保留首尾并标注省略字数
    long_text = "A" * 1000  # 构造 1000 字符测试文本
    clipped = truncate_output(long_text, max_chars=200)  # 按 200 上限截断
    assert "已省略中间 800 个字符" in clipped  # 确认准确统计省略字数


def test_four_readonly_tools_and_path_guard(tmp_path: Path) -> None:
    """测试 list_dir、read_file（含路径穿越拦截）、grep_search 与 git_log。"""
    repo = _build_sample_repo(tmp_path)  # 构建临时测试仓库
    registry = build_default_registry()  # 创建默认注册表
    ctx = ToolContext(repo_root=repo)  # 绑定测试仓库上下文

    # 1. 测试 list_dir：包含 src/ 且自动跳过 __pycache__
    ok, list_out = asyncio.run(registry.execute("list_dir", {"path": ".", "max_depth": 2}, ctx))
    assert ok  # 执行成功
    assert "src/" in list_out  # 包含源码目录
    assert "app.py" in list_out  # 包含子文件
    assert "__pycache__" not in list_out  # 忽略目录不出现

    # 2. 测试 read_file 分页读取与续读提示
    ok, read_out = asyncio.run(
        registry.execute("read_file", {"path": "src/app.py", "start_line": 1, "end_line": 3}, ctx)
    )
    assert ok  # 执行成功
    assert "1 | def greet" in read_out  # 包含带行号源码
    assert "start_line=4" in read_out  # 包含分页续读提示

    # 3. 测试路径穿越安全拦截（严禁读取仓库外文件）
    ok_escape, escape_msg = asyncio.run(registry.execute("read_file", {"path": "../secret.txt"}, ctx))
    assert not ok_escape  # 确认被拦截
    assert "安全拦截" in escape_msg  # 确认输出安全提示

    # 4. 测试 grep_search 精确检索与文件名过滤
    ok, grep_out = asyncio.run(
        registry.execute("grep_search", {"pattern": "CodeLoom", "file_glob": "*.py"}, ctx)
    )
    assert ok  # 执行成功
    assert "src/app.py:6:" in grep_out  # 精确命中第 6 行

    # 5. 测试 git_log 在当前真实 CodeLoom 仓库中可正常运行（无论有无提交都不会崩溃）
    real_ctx = ToolContext(repo_root=Path(__file__).resolve().parent.parent)  # 指向当前项目根目录
    ok_git, git_out = asyncio.run(registry.execute("git_log", {"limit": 5}, real_ctx))
    assert ok_git  # 工具本身平稳执行完毕
    assert isinstance(git_out, str) and len(git_out) > 0  # 返回可读说明或提交日志


def test_native_agent_loop_streaming_tool_calls(tmp_path: Path) -> None:
    """端到端测试原生 ReAct Loop：流式拼接分片 tool_calls -> 执行真实工具 -> 二轮流式回复。"""
    repo = _build_sample_repo(tmp_path)  # 创建测试仓库
    registry = build_default_registry()  # 加载默认工具
    ctx = ToolContext(repo_root=repo)  # 构造上下文
    cfg = Settings(llm_api_key="test-key", llm_model="mock-model", max_agent_steps=5)  # 测试配置

    # 编排两轮模拟流：第 1 轮先吐出思维链再分片下发 tool_call，第 2 轮流式输出最终答案
    fake_client = _FakeOpenAIClient(
        scripted_turns=[
            [  # 第 1 轮：先输出思维链，再分片返回 tool_call
                _make_text_chunk("", reasoning="先读取入口文件确认核心函数。"),  # 深度思考片段
                _make_tool_chunk(index=0, call_id="call_001", name="read_"),  # 函数名前半段
                _make_tool_chunk(index=0, name="file", arguments='{"path": "src/'),  # 函数名后半段 + 参数前半段
                _make_tool_chunk(index=0, arguments='app.py", "start_line": 1, "end_line": 6}'),  # 参数后半段
            ],
            [  # 第 2 轮：读取工具结果后流式吐出最终回答
                _make_text_chunk("入口文件是 `src/app.py`，"),  # 正文第 1 片
                _make_text_chunk("核心函数为 `greet`。", total_tokens=42),  # 正文第 2 片附带 usage
            ],
        ]
    )

    messages: list[dict] = [{"role": "user", "content": "这个项目核心函数是什么？"}]  # 初始用户提问

    async def _collect() -> list[dict]:
        """收集异步生成器产出的全部事件字典。"""
        collected = []  # 事件收集列表
        async for evt in run_agent_loop(
            messages=messages,
            registry=registry,
            tool_ctx=ctx,
            cfg=cfg,
            client=fake_client,
        ):
            collected.append(evt)  # 追加事件
        return collected  # 返回完整事件流

    events = asyncio.run(_collect())  # 运行异步循环
    event_types = [e["event"] for e in events]  # 提取事件类型序列

    assert event_types == ["status", "reasoning", "tool_start", "tool_end", "status", "delta", "delta", "done"]  # 验证完整闭环顺序
    tool_end_evt = next(e for e in events if e["event"] == "tool_end")  # 取出工具结束事件
    assert tool_end_evt["data"]["ok"] is True  # 确认工具执行成功
    assert "def greet" in tool_end_evt["data"]["output"]  # 确认真实读到了临时文件源码

    done_evt = events[-1]  # 取出最终完成事件
    assert done_evt["data"]["steps"] == 2  # 共执行 2 步
    assert done_evt["data"]["tool_calls"] == 1  # 调用工具 1 次
    assert isinstance(done_evt["data"]["duration_s"], float)  # 确认包含精确耗时字段
    assert done_evt["data"]["usage"]["total_tokens"] == 42  # 正确累加 Token

    # 校验会话历史已完整沉淀 system -> user -> assistant(tool_calls) -> tool -> assistant
    roles = [m["role"] for m in messages]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]


def test_fastapi_sse_endpoint_integration(tmp_path: Path) -> None:
    """测试 FastAPI 的健康检查、配置查询、SSE 流式对话接口及会话软删除接口。"""
    repo = _build_sample_repo(tmp_path)  # 构建临时仓库
    app = create_app(database_url="sqlite:///:memory:")  # 注入内存库实现完全隔离测试

    # 注入轻量 Mock LLM（第 1 轮调用 list_dir，第 2 轮返回最终中文总结）
    app.state.llm_client = _FakeOpenAIClient(
        scripted_turns=[
            [_make_tool_chunk(index=0, call_id="call_sse_1", name="list_dir", arguments='{"path": "."}')],
            [_make_text_chunk("已扫描仓库根目录，包含 `src/`。")],
        ]
    )

    with TestClient(app) as client:  # 使用上下文管理器触发 FastAPI lifespan 自动建表与释放
        # 1. 验证健康检查与配置查询接口（含当前数据库方言）
        health_data = client.get("/api/health").json()  # 请求健康检查
        assert health_data["status"] == "ok"  # 健康检查通过
        assert health_data["db_dialect"] == "sqlite"  # 确认当前内存测试方言
        cfg_data = client.get("/api/config").json()  # 请求配置接口
        registered_names = {t["name"] for t in cfg_data["tools"]}  # 提取全部已注册工具名称集合
        assert {"list_dir", "read_file", "grep_search", "git_log"}.issubset(registered_names)  # 确认 4 个核心只读工具已注册
        assert cfg_data["db_dialect"] == "sqlite"  # 确认配置接口返回方言

        # 2. 验证 SSE 流式接口输出标准 event/data 帧
        resp = client.post(
            "/api/chat/stream",
            json={
                "session_id": "test-session-1",
                "message": "列出目录结构",
                "repo_path": str(repo),
            },
        )
        assert resp.status_code == 200  # HTTP 200 响应
        assert "text/event-stream" in resp.headers["content-type"]  # 确认 SSE 响应头

        # 解析原始 SSE 响应文本为 (event, data) 列表
        parsed_events: list[tuple[str, dict]] = []  # 收集解析结果
        for block in resp.text.strip().split("\n\n"):  # 按双换行切分每个 SSE 帧
            lines = block.splitlines()  # 拆分单帧内各行
            ev_name = lines[0].replace("event:", "").strip()  # 提取事件名
            ev_data = json.loads(lines[1].replace("data:", "").strip())  # 反序列化载荷
            parsed_events.append((ev_name, ev_data))  # 记录事件对

        names = [name for name, _ in parsed_events]  # 提取事件名序列
        assert "tool_start" in names and "tool_end" in names and "delta" in names and names[-1] == "done"

        # 3. 验证会话软删除接口
        clear_resp = client.delete("/api/sessions/test-session-1").json()  # 删除刚才的会话
        assert clear_resp == {"session_id": "test-session-1", "cleared": True}  # 确认软删除成功


def test_enterprise_session_persistence_and_dual_view_restore(tmp_path: Path) -> None:
    """测试企业级持久化全链路：落库、跨重启恢复上下文、UI 三层折叠还原、改名与软删除审计。"""
    repo = _build_sample_repo(tmp_path)  # 构建临时样例仓库
    db_file = tmp_path / "enterprise_test.db"  # 模拟持久化数据库文件（验证跨应用实例重启不丢数据）
    db_url = f"sqlite:///{db_file.as_posix()}"  # 组装 SQLAlchemy 连接串

    # === 阶段 1：首次运行应用，完成一轮含思维链与工具调用的对话 ===
    app_v1 = create_app(database_url=db_url)  # 启动第 1 个应用实例
    app_v1.state.llm_client = _FakeOpenAIClient(
        scripted_turns=[
            [  # 第 1 轮调用 read_file 并输出思维链
                _make_text_chunk("", reasoning="先读 src/app.py 看看 greet 函数。"),
                _make_tool_chunk(
                    index=0,
                    call_id="call_persist_1",
                    name="read_file",
                    arguments='{"path": "src/app.py", "start_line": 1, "end_line": 6}',
                ),
            ],
            [  # 第 2 轮输出最终回答并上报 Token
                _make_text_chunk("核心函数是 `greet`。", total_tokens=88),
            ],
        ]
    )
    with TestClient(app_v1) as client_v1:  # 启动实例 1 生命周期并自动建表
        r1 = client_v1.post(
            "/api/chat/stream",
            json={"session_id": "sess-persist-1", "message": "帮我看看核心函数是什么？", "repo_path": str(repo)},
        )
        assert r1.status_code == 200  # 首次对话成功

    # === 阶段 2：模拟服务重启，用全新 FastAPI 实例验证历史列表、UI 还原与续聊上下文 ===
    app_v2 = create_app(database_url=db_url)  # 启动第 2 个全新实例（内存中无任何缓存）
    fake_v2 = _FakeOpenAIClient(scripted_turns=[[_make_text_chunk("上一轮查到的函数名是 `greet`。")]])
    app_v2.state.llm_client = fake_v2  # 注入续聊 Mock

    with TestClient(app_v2) as client_v2:  # 启动实例 2 生命周期
        # 2.1 验证历史会话列表与自动标题
        list_res = client_v2.get("/api/sessions").json()  # 查询会话列表
        assert list_res["total"] == 1  # 共 1 条活跃会话
        assert list_res["items"][0]["id"] == "sess-persist-1"  # 会话 ID 匹配
        assert list_res["items"][0]["title"] == "帮我看看核心函数是什么？"  # 自动提炼标题正确
        assert list_res["items"][0]["total_tokens"] == 88  # 累计 Token 落库正确

        # 2.2 验证 UI 视图还原（包含思维链、工具参数/Observation/耗时与最终正文）
        detail = client_v2.get("/api/sessions/sess-persist-1/messages").json()  # 拉取详情
        assert len(detail["messages"]) == 2  # 聚合为 1 条 user + 1 条 assistant 气泡
        assistant_ui = detail["messages"][1]  # 取出助手气泡
        assert assistant_ui["finalText"] == "核心函数是 `greet`。"  # 还原最终回答
        types_in_process = [item["type"] for item in assistant_ui["processItems"]]  # 提取折叠项类型序列
        assert types_in_process == ["reasoning", "tool"]  # 完整还原思维链与工具卡片
        tool_ui = assistant_ui["processItems"][1]  # 取出工具明细
        assert tool_ui["name"] == "read_file" and tool_ui["ok"] is True  # 工具名与状态正确
        assert "def greet" in tool_ui["output"]  # 工具 Observation 完整还原

        # 2.3 验证续聊时后端自动从数据库重建完整多轮 LLM 上下文
        r2 = client_v2.post(
            "/api/chat/stream",
            json={"session_id": "sess-persist-1", "message": "刚才查的函数叫什么？", "repo_path": str(repo)},
        )
        assert r2.status_code == 200  # 续聊成功
        sent_roles = [m["role"] for m in fake_v2.completions.calls[0]["messages"]]  # 检查发给大模型的历史角色
        assert sent_roles == ["system", "user", "assistant", "tool", "assistant", "user"]  # 跨重启上下文 100% 连续

        # 2.4 验证重命名与企业级软删除（列表隐藏、详情 404、但底层表记录仍保留 deleted 状态供审计）
        renamed = client_v2.patch("/api/sessions/sess-persist-1", json={"title": "源码函数调研"}).json()
        assert renamed["title"] == "源码函数调研"  # 重命名生效
        del_res = client_v2.delete("/api/sessions/sess-persist-1").json()  # 软删除
        assert del_res["cleared"] is True  # 软删除返回成功
        assert client_v2.get("/api/sessions").json()["total"] == 0  # 列表不再展示已删会话
        assert client_v2.get("/api/sessions/sess-persist-1/messages").status_code == 404  # 详情返回 404

        with app_v2.state.db_manager.session_scope() as db:  # 直查底层数据库确认软删除审计记录尚在
            raw_row = db.get(ChatSession, "sess-persist-1")  # 按主键读取原始行
            assert raw_row is not None and raw_row.status == "deleted"  # 审计数据完整保留


def test_graceful_wrapup_on_max_steps_and_duplicate_guard(tmp_path: Path) -> None:
    """测试达到最大步数上限时自动禁用工具优雅收敛总结，并验证重复工具调用拦截。"""
    repo = _build_sample_repo(tmp_path)  # 构建临时仓库
    registry = build_default_registry()  # 注册默认工具
    ctx = ToolContext(repo_root=repo)  # 工具上下文
    cfg = Settings(llm_api_key="test-key", llm_model="mock-model", max_agent_steps=2)  # 限制最大步数为 2

    # 剧本：第 1 步调 list_dir，第 2 步故意用完全相同参数再调一次 list_dir（触发去重），第 3 次为优雅收敛禁用工具总结
    fake_client = _FakeOpenAIClient(
        scripted_turns=[
            [_make_tool_chunk(index=0, call_id="c1", name="list_dir", arguments='{"path": "."}')],
            [_make_tool_chunk(index=0, call_id="c2", name="list_dir", arguments='{"path": "."}')],
            [_make_text_chunk("基于已扫描目录，仓库包含 `src/demo.py` 与 `README.md`。")],
        ]
    )

    persisted_finals: list[str] = []  # 记录持久化回调收到的最终总结

    def _on_assistant_step(**kwargs: Any) -> None:
        """收集无 tool_calls 的最终总结落库记录。"""
        if not kwargs.get("tool_calls") and kwargs.get("content"):  # 仅捕获最终回复
            persisted_finals.append(kwargs["content"])  # 记录正文

    async def _run() -> list[dict[str, Any]]:
        """执行受限步数的 Agent Loop 并收集全部事件。"""
        events: list[dict[str, Any]] = []  # 事件缓存
        async for evt in run_agent_loop(
            messages=[{"role": "user", "content": "仓库里有什么？"}],
            registry=registry,
            tool_ctx=ctx,
            cfg=cfg,
            client=fake_client,
            on_assistant_step=_on_assistant_step,
        ):
            events.append(evt)  # 收集事件
        return events  # 返回全部事件

    events = asyncio.run(_run())  # 运行测试协程
    event_types = [e["event"] for e in events]  # 提取事件类型序列
    assert "error" not in event_types  # 不应抛红框 error 吞掉调研结果
    assert "done" in event_types  # 正常触发完成事件

    # 验证第 2 次重复 list_dir 被去重拦截
    tool_ends = [e["data"] for e in events if e["event"] == "tool_end"]  # 提取全部工具结束事件
    assert len(tool_ends) == 2  # 共执行 2 次工具调用
    assert "已使用完全相同的参数调用过" in tool_ends[1]["output"]  # 第 2 次命中去重保护

    # 验证第 3 次收敛总结调用强制传了 tools=None，且产出了完整中文总结与温和脚注
    assert len(fake_client.completions.calls) == 3  # 2 步工具探索 + 1 步禁用工具收敛总结
    assert fake_client.completions.calls[2]["tools"] is None  # 总结步强制禁用工具
    final_delta = "".join(e["data"]["content"] for e in events if e["event"] == "delta")  # 拼合最终文本
    assert "src/demo.py" in final_delta  # 包含核心结论
    assert "自动收敛总结" in final_delta  # 包含温和提示脚注
    assert len(persisted_finals) == 1 and "src/demo.py" in persisted_finals[0]  # 最终总结已正常落库
