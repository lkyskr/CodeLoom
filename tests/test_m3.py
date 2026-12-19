"""M3 写代码、跑测试、动态步骤规划与 HITL 人工审批自动化验收测试套件。

覆盖核心验收标准：
1. `edit_file` 的 Unified Diff 预览、精确块替换与路径穿越安全拦截。
2. `run_shell` 的工作目录隔离、高危命令黑名单拦截与非零退出码可读观测回传。
3. 端到端修 Bug 闭环：规划步骤（`update_plan`）→ `edit_file` 挂起等待审批（刷新页面 100% 还原 Diff 审批面板）
   → 人工批准写入 → `run_shell` 运行真实 `pytest` 挂起审批 → 批准跑测全绿 → 步骤清单自动全部闭合为 `done`。
4. 人工拒绝审批（附拒绝理由）不执行工具，并将理由回传给 Agent 调整方案。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import asyncio  # 导入异步运行工具
import json  # 导入 JSON 解析模块
import sys  # 导入 sys.executable 定位当前虚拟环境 Python 运行真实 pytest
from pathlib import Path  # 导入 Path 类操作临时测试仓库
from types import SimpleNamespace  # 导入轻量对象构造模拟流式 Chunk
from typing import Any  # 导入通用类型注解

from fastapi.testclient import TestClient  # 导入 FastAPI 测试客户端
from qdrant_client import QdrantClient  # 导入内存 Qdrant 客户端隔离依赖

from backend.main import create_app  # 导入应用工厂
from backend.rag import LocalHashEmbedder  # 导入本地向量器隔离外部网络
from backend.tools import ToolContext, build_default_registry  # 导入工具注册表与上下文


def _make_text_chunk(text: str) -> Any:
    """构造模拟大模型正文流式分片。"""
    delta = SimpleNamespace(content=text, tool_calls=None, reasoning_content=None)  # 正文增量
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)  # 封装分片


def _make_tool_chunk(index: int, call_id: str, name: str, arguments: str) -> Any:
    """构造模拟大模型工具调用流式分片。"""
    fn = SimpleNamespace(name=name, arguments=arguments)  # 函数名与参数
    tc = SimpleNamespace(index=index, id=call_id, function=fn)  # 工具调用增量
    delta = SimpleNamespace(content=None, tool_calls=[tc], reasoning_content=None)  # 增量载体
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)  # 封装分片


class _FakeAsyncStream:
    """可异步迭代的 Mock OpenAI 流对象。"""

    def __init__(self, chunks: list[Any]) -> None:
        """保存预设分片序列。"""
        self._chunks = chunks  # 分片列表

    def __aiter__(self) -> "_FakeAsyncStream":
        """返回异步迭代器自身。"""
        self._idx = 0  # 初始化下标
        return self  # 返回自身

    async def __anext__(self) -> Any:
        """逐帧产出模拟流分片。"""
        if self._idx >= len(self._chunks):  # 消费完毕
            raise StopAsyncIteration  # 结束迭代
        item = self._chunks[self._idx]  # 取出当前分片
        self._idx += 1  # 推进下标
        return item  # 返回分片


class _FakeOpenAIClient:
    """按预设剧本顺序返回流式响应的 Mock AsyncOpenAI 客户端。"""

    def __init__(self, scripted_turns: list[list[Any]]) -> None:
        """初始化多轮响应剧本并记录每次实际收到的请求。"""
        self._turns = list(scripted_turns)  # 剧本队列
        self.calls: list[dict[str, Any]] = []  # 请求审计列表
        self.chat = SimpleNamespace(completions=self)  # 兼容 client.chat.completions.create 调用

    async def create(self, **kwargs: Any) -> _FakeAsyncStream:
        """记录请求参数并返回下一轮模拟流。"""
        self.calls.append(kwargs)  # 保存入参快照
        if not self._turns:  # 兜底防止剧本耗尽
            return _FakeAsyncStream([_make_text_chunk("（默认结束回复）")])
        return _FakeAsyncStream(self._turns.pop(0))  # 弹出本轮剧本


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """解析完整 SSE 响应文本为 `(event_name, data_dict)` 列表。"""
    events: list[tuple[str, dict[str, Any]]] = []  # 结果列表
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):  # 按帧分隔
        if not block.strip():  # 跳过空白块
            continue
        ev_name = ""  # 事件名
        data_lines: list[str] = []  # 数据行列表
        for line in block.splitlines():  # 逐行解析
            if line.startswith("event:"):  # 提取事件名
                ev_name = line[6:].strip()
            elif line.startswith("data:"):  # 提取数据载荷
                data_lines.append(line[5:].strip())
        if ev_name and data_lines:  # 反序列化有效帧
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events  # 返回全部事件


def test_edit_file_diff_preview_apply_and_path_guard(tmp_path: Path) -> None:
    """验收测试 1：验证 edit_file 的 Unified Diff 预览、精确写入与路径穿越拦截。"""
    repo = tmp_path / "repo"  # 临时仓库
    repo.mkdir()  # 创建目录
    target = repo / "calc.py"  # 目标源码文件
    target.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")  # 写入含 Bug 代码

    registry = build_default_registry()  # 构建含 M3 工具的注册表
    ctx = ToolContext(repo_root=repo)  # 工具上下文

    # 1. 验证审批前预览：生成标准 Unified Diff 且不提前改写磁盘文件
    ok, preview = registry.prepare_approval_preview(
        "edit_file",
        {"path": "calc.py", "old_text": "return a - b", "new_text": "return a + b"},
        ctx,
    )
    assert ok is True and isinstance(preview, dict)  # 预检成功返回预览字典
    assert preview["kind"] == "diff"  # 预览类型为 diff
    assert preview["added_lines"] == 1 and preview["removed_lines"] == 1  # 统计 1 增 1 删
    assert "-    return a - b" in preview["diff"] and "+    return a + b" in preview["diff"]  # Diff 内容准确
    assert "return a - b" in target.read_text(encoding="utf-8")  # 预览阶段磁盘未被修改

    # 2. 验证真正执行后文件落盘更新
    exec_ok, exec_out = asyncio.run(
        registry.execute("edit_file", {"path": "calc.py", "old_text": "return a - b", "new_text": "return a + b"}, ctx)
    )
    assert exec_ok is True and "已成功修改文件 `calc.py`" in exec_out  # 执行成功
    assert "return a + b" in target.read_text(encoding="utf-8")  # 磁盘已生效

    # 3. 验证路径穿越与不匹配的 old_text 均在预检阶段被拦截
    ok_escape, msg_escape = registry.prepare_approval_preview(
        "edit_file",
        {"path": "../outside.py", "old_text": "", "new_text": "x=1", "create_if_missing": True},
        ctx,
    )
    assert ok_escape is False and "安全拦截" in str(msg_escape)  # 路径穿越被拦截

    ok_miss, msg_miss = registry.prepare_approval_preview(
        "edit_file",
        {"path": "calc.py", "old_text": "not_exist_line", "new_text": "pass"},
        ctx,
    )
    assert ok_miss is False and "未找到" in str(msg_miss)  # 找不到原文被拦截


def test_run_shell_safety_blacklist_and_cwd(tmp_path: Path) -> None:
    """验收测试 2：验证 run_shell 高危黑名单拦截、工作目录锁定与退出码回传。"""
    repo = tmp_path / "shell_repo"  # 临时仓库
    repo.mkdir()  # 创建目录
    registry = build_default_registry()  # 构建注册表
    ctx = ToolContext(repo_root=repo)  # 工具上下文

    # 1. 高危命令在审批预览阶段即被黑名单拦截
    for dangerous in ("rm -rf /", "git reset --hard", "del /s /q C:\\temp"):  # 遍历典型高危命令
        ok, err = registry.prepare_approval_preview("run_shell", {"command": dangerous}, ctx)  # 预检
        assert ok is False and "安全拦截" in str(err)  # 必须拦截

    # 2. 合法命令在目标仓库目录内执行并返回退出码与 stdout
    ok_run, out_run = asyncio.run(
        registry.execute("run_shell", {"command": f'"{sys.executable}" -c "import os; print(os.getcwd())"'}, ctx)
    )
    assert ok_run is True and "退出码：0" in out_run  # 退出码为 0
    assert str(repo.resolve()).lower() in out_run.lower()  # 确认工作目录锁定在 repo 内


def test_hitl_bugfix_plan_approve_pytest_and_reject_e2e(tmp_path: Path) -> None:
    """验收测试 3：完整修 Bug 闭环（动态规划 + Diff 审批挂起与刷新还原 + 批准写入 + 跑真实 pytest + 拒绝分支）。"""
    repo = tmp_path / "buggy_repo"  # 构造含真实单测的临时仓库
    repo.mkdir()  # 创建目录
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")  # 人为制造 Bug
    (repo / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    pytest_cmd = f'"{sys.executable}" -m pytest -q'  # 使用当前虚拟环境运行真实 pytest
    plan_args = json.dumps(  # 第 1 步动态规划清单
        {
            "steps": [
                {"title": "定位加法函数缺陷", "status": "done"},
                {"title": "修改 calc.py 修复加法逻辑", "status": "in_progress"},
                {"title": "运行 pytest 验证测试通过", "status": "pending"},
            ]
        },
        ensure_ascii=False,
    )
    edit_args = json.dumps({"path": "calc.py", "old_text": "return a - b", "new_text": "return a + b"})  # 修复 Diff 参数
    shell_args = json.dumps({"command": pytest_cmd, "timeout_sec": 30})  # 跑测命令参数

    # 预设多轮剧本：
    # Turn 1：先调 update_plan + 申请 edit_file（触发第 1 次 HITL 挂起）
    # Turn 2（批准 edit_file 恢复后）：申请 run_shell 跑 pytest（触发第 2 次 HITL 挂起）
    # Turn 3（批准 run_shell 恢复后）：读到 pytest 全绿后输出最终总结（触发后端自动闭合残留步骤为 done）
    fake_llm = _FakeOpenAIClient(
        scripted_turns=[
            [
                _make_tool_chunk(0, "call_plan_1", "update_plan", plan_args),
                _make_tool_chunk(1, "call_edit_1", "edit_file", edit_args),
            ],
            [
                _make_tool_chunk(0, "call_shell_1", "run_shell", shell_args),
            ],
            [
                _make_text_chunk("已修复 `[calc.py:1-2]` 的加法 Bug，且 `pytest` 测试全部通过！"),
            ],
        ]
    )

    db_path = tmp_path / "m3_hitl.db"  # 独立 SQLite 数据库
    app = create_app(
        database_url=f"sqlite:///{db_path.as_posix()}",
        qdrant_client=QdrantClient(":memory:"),
        embedder=LocalHashEmbedder(dim=64),
    )
    app.state.llm_client = fake_llm  # 注入剧本客户端

    with TestClient(app) as client:  # 启动应用上下文
        # 1. 发起修 Bug 对话（开启规划模式）-> 应在 edit_file 处触发 HITL 挂起
        r1 = client.post(
            "/api/chat/stream",
            json={
                "session_id": "sess-m3-bugfix",
                "message": "修复 calc.py 的 Bug 并跑通 pytest",
                "repo_path": str(repo),
                "planning_mode": True,
            },
        )
        assert r1.status_code == 200  # 流响应成功
        ev1 = _parse_sse_events(r1.text)  # 解析 SSE 帧
        ev1_names = [n for n, _ in ev1]  # 事件名序列
        assert "plan_update" in ev1_names  # 已推送动态步骤清单
        assert "approval_required" in ev1_names  # 已推送 HITL Diff 审批事件
        approval_1 = next(d for n, d in ev1 if n == "approval_required")  # 提取第 1 次审批载荷
        assert approval_1["tool_name"] == "edit_file"  # 挂起工具为 edit_file
        assert approval_1["preview"]["kind"] == "diff"  # 附带 Unified Diff 预览
        done_1 = next(d for n, d in ev1 if n == "done")  # 提取中断态 done 事件
        assert done_1["interrupted"] is True  # 明确标记中断挂起
        assert "return a - b" in (repo / "calc.py").read_text(encoding="utf-8")  # 审批前文件尚未被修改

        # 2. 模拟用户刷新页面：验证 GET /api/sessions/{id}/messages 完整还原 waiting_approval 步骤与待审批 Diff 卡片
        detail_mid = client.get("/api/sessions/sess-m3-bugfix/messages").json()  # 拉取持久化详情
        assistant_mid = detail_mid["messages"][-1]  # 取出助手气泡
        assert assistant_mid["pendingApproval"]["approval_id"] == approval_1["approval_id"]  # 待审批卡片 100% 还原
        assert any(s["status"] == "waiting_approval" for s in assistant_mid["planSteps"])  # 当前步显示等待审批

        # 3. 人工批准 edit_file -> 写入磁盘并继续推理，在 run_shell 处触发第 2 次 HITL 挂起
        r2 = client.post(
            f"/api/approvals/{approval_1['approval_id']}",
            json={"approved": True, "reason": "Diff 看起来没问题，批准修改"},
        )
        assert r2.status_code == 200  # 恢复流建立成功
        assert "return a + b" in (repo / "calc.py").read_text(encoding="utf-8")  # 文件已安全写入磁盘
        ev2 = _parse_sse_events(r2.text)  # 解析恢复流事件
        approval_2 = next(d for n, d in ev2 if n == "approval_required")  # 提取第 2 次审批载荷
        assert approval_2["tool_name"] == "run_shell"  # 挂起工具为 run_shell
        assert approval_2["preview"]["kind"] == "shell"  # 附带命令与工作目录预览

        # 4. 人工批准 run_shell -> 真实运行 pytest 全绿 -> Agent 输出最终总结且残留步骤自动闭合为 done
        r3 = client.post(
            f"/api/approvals/{approval_2['approval_id']}",
            json={"approved": True, "reason": ""},
        )
        assert r3.status_code == 200  # 恢复流建立成功
        ev3 = _parse_sse_events(r3.text)  # 解析最终恢复流
        tool_end_3 = next(d for n, d in ev3 if n == "tool_end" and d["name"] == "run_shell")  # 检查 pytest 执行结果
        assert tool_end_3["ok"] is True and "退出码：0" in tool_end_3["output"]  # 真实 pytest 跑通全绿
        final_text = "".join(d["content"] for n, d in ev3 if n == "delta")  # 拼合最终回答
        assert "全部通过" in final_text  # 包含最终总结

        # 验证最终持久化视图：待审批卡片已清空，且所有计划步骤均已闭合（无残留 in_progress/waiting_approval）
        detail_end = client.get("/api/sessions/sess-m3-bugfix/messages").json()  # 查询终态详情
        assistant_end = detail_end["messages"][-1]  # 取出助手气泡
        assert assistant_end["pendingApproval"] is None  # 无残留待审批
        assert all(s["status"] not in ("in_progress", "waiting_approval") for s in assistant_end["planSteps"])  # 全部闭合

        # 5. 额外验证人工拒绝分支：拒绝后不改文件，且把拒绝理由回传给 Agent
        reject_llm = _FakeOpenAIClient(
            scripted_turns=[
                [_make_tool_chunk(0, "call_edit_rej", "edit_file", json.dumps({"path": "calc.py", "old_text": "return a + b", "new_text": "return 0"}))],
                [_make_text_chunk("好的，已收到你的拒绝理由，我已放弃修改 `calc.py`。")],
            ]
        )
        app.state.llm_client = reject_llm  # 切换剧本
        r_rej1 = client.post(
            "/api/chat/stream",
            json={"session_id": "sess-m3-reject", "message": "把 calc.py 改成返回 0", "repo_path": str(repo)},
        )
        apr_rej = next(d for n, d in _parse_sse_events(r_rej1.text) if n == "approval_required")  # 提取待审批项
        r_rej2 = client.post(
            f"/api/approvals/{apr_rej['approval_id']}",
            json={"approved": False, "reason": "不能破坏加法实现"},
        )
        assert r_rej2.status_code == 200  # 拒绝恢复成功
        assert "return a + b" in (repo / "calc.py").read_text(encoding="utf-8")  # 文件未被破坏
        # 验证拒绝理由确实以 role="tool" 回传给了大模型
        sent_tool_msgs = [m["content"] for m in reject_llm.calls[1]["messages"] if m["role"] == "tool"]
        assert any("不能破坏加法实现" in c for c in sent_tool_msgs)  # 拒绝理由完整回传
