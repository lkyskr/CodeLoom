"""M4 MCP（Model Context Protocol）原生客户端与动态工具管理器（标准 JSON-RPC 2.0 over stdio）。

核心能力：
1. 实现标准 MCP 生命周期握手：`initialize` → `notifications/initialized` → `tools/list` → `tools/call`。
2. 零重型框架依赖，直接基于 Python `subprocess.Popen` 管道与任意外部 MCP Server（Node/Python/Go）通信。
3. 自动将远端 MCP 工具的 `inputSchema` 动态挂载到 `ToolRegistry`（命名空间 `mcp_<server>__<tool>`），
   Agent 即可像调用本地工具一样无缝调用外部 MCP 工具。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import json  # 导入 JSON 模块编解码 JSON-RPC 2.0 报文
import os  # 导入 os 模块合并子进程环境变量
import subprocess  # 导入子进程模块管理 stdio MCP Server 进程
import threading  # 导入线程锁保证同一 MCP 管道的并发请求串行有序
from dataclasses import dataclass, field  # 导入数据类描述已连接的 MCP Server
from typing import Any  # 导入通用类型注解

from pydantic import BaseModel, ConfigDict  # 导入允许透传任意参数的动态 Pydantic 模型

from backend.tools.registry import ToolContext, ToolRegistry, ToolSpec  # 导入工具注册表类型


class MCPDynamicArgs(BaseModel):
    """MCP 动态工具通用入参容器：允许透传远端 `inputSchema` 定义的任意字段。"""

    model_config = ConfigDict(extra="allow")  # 放行所有远端工具定义的动态参数字段


class StdioMCPClient:
    """基于标准 JSON-RPC 2.0 over stdio 的 MCP 客户端连接实现。"""

    def __init__(
        self,
        *,
        name: str,  # 服务逻辑名称（用于工具命名空间前缀）
        command: str,  # 启动命令（如 python / npx / node）
        args: list[str] | None = None,  # 命令参数列表
        env: dict[str, str] | None = None,  # 可选追加环境变量
        cwd: str | None = None,  # 可选工作目录
        timeout_sec: float = 15.0,  # 单次 JSON-RPC 请求超时秒数
    ) -> None:
        """初始化 MCP 客户端配置参数（尚未启动子进程）。"""
        self.name = name  # MCP 服务名称
        self.command = command  # 启动可执行文件
        self.args = list(args or [])  # 命令参数列表
        self.env = dict(env or {})  # 追加环境变量
        self.cwd = cwd  # 工作目录
        self.timeout_sec = timeout_sec  # 请求超时秒数
        self._proc: subprocess.Popen[str] | None = None  # 子进程句柄
        self._req_id = 0  # 单调递增 JSON-RPC 请求 ID
        self._lock = threading.Lock()  # 串行化管道读写锁
        self.server_info: dict[str, Any] = {}  # 握手后记录对端 serverInfo

    def connect(self) -> dict[str, Any]:
        """启动外部 MCP Server 子进程并完成标准 `initialize` 协议握手。"""
        merged_env = dict(os.environ)  # 继承当前进程环境
        merged_env.update(self.env)  # 叠加服务专属环境变量
        self._proc = subprocess.Popen(  # 启动 stdio 子进程
            [self.command, *self.args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=merged_env,
            cwd=self.cwd,
        )
        # 1. 发送标准 MCP initialize 请求
        init_res = self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",  # MCP 协议版本
                "capabilities": {},  # 客户端能力声明
                "clientInfo": {"name": "CodeLoom", "version": "0.5.0"},  # 客户端标识
            },
        )
        self.server_info = dict(init_res.get("serverInfo") or {})  # 保存服务端信息
        # 2. 发送 notifications/initialized 完成握手
        self._notify("notifications/initialized", {})  # 无返回通知
        return init_res  # 返回握手响应

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        """向 MCP Server 发送 JSON-RPC 2.0 单向通知（不带 id）。"""
        if self._proc is None or self._proc.stdin is None:  # 校验连接状态
            raise RuntimeError(f"MCP 服务 `{self.name}` 尚未连接。")
        payload = {"jsonrpc": "2.0", "method": method, "params": params}  # 组装通知报文
        with self._lock:  # 持锁写入一行 JSON
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")  # 写入换行分隔 JSON
            self._proc.stdin.flush()  # 立即刷新缓冲区

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """发送 JSON-RPC 2.0 请求并同步读取对应 id 的响应结果。"""
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:  # 校验句柄
            raise RuntimeError(f"MCP 服务 `{self.name}` 尚未连接。")
        with self._lock:  # 持锁保证请求与响应一一对应
            self._req_id += 1  # 分配新请求 ID
            req_id = self._req_id  # 当前请求 ID
            payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}  # 构造请求报文
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")  # 写入管道
            self._proc.stdin.flush()  # 立即发出

            while True:  # 读取直到匹配当前 req_id 的响应行（自动跳过服务端日志或异步通知）
                line = self._proc.stdout.readline()  # 阻塞读取一行响应
                if not line:  # 对端提前退出
                    err_detail = self._proc.stderr.read() if self._proc.stderr else ""  # 收集 stderr 诊断信息
                    raise RuntimeError(f"MCP 服务 `{self.name}` 连接意外中断：{err_detail.strip()}")
                clean_line = line.strip()  # 去除首尾空白
                if not clean_line or not clean_line.startswith("{"):  # 跳过非 JSON 噪声行
                    continue
                try:  # 反序列化响应 JSON
                    msg = json.loads(clean_line)  # 解析报文
                except json.JSONDecodeError:  # 忽略非法行
                    continue
                if msg.get("id") != req_id:  # 跳过非本请求的通知帧
                    continue
                if "error" in msg and msg["error"] is not None:  # 服务端返回 JSON-RPC 错误
                    err_obj = msg["error"]  # 错误对象
                    raise RuntimeError(f"MCP 调用 `{method}` 失败：{err_obj.get('message', err_obj)}")
                return dict(msg.get("result") or {})  # 返回成功 result 字典

    def list_tools(self) -> list[dict[str, Any]]:
        """调用 `tools/list` 动态发现该 MCP Server 暴露的全部工具定义。"""
        result = self._request("tools/list", {})  # 发起工具发现请求
        tools = result.get("tools")  # 读取工具列表
        return list(tools) if isinstance(tools, list) else []  # 规范化返回列表

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        """调用远端 MCP 工具 `tools/call` 并将返回的 content 块拼接为可读字符串。"""
        result = self._request("tools/call", {"name": tool_name, "arguments": arguments})  # 转发执行请求
        content_blocks = result.get("content") or []  # 读取标准 content 数组
        texts: list[str] = []  # 收集文本块
        for blk in content_blocks:  # 遍历返回内容块
            if isinstance(blk, dict):  # 标准 MCP content 对象
                if blk.get("type") == "text":  # 文本块
                    texts.append(str(blk.get("text") or ""))  # 提取文本
                else:  # 其他结构化块转 JSON
                    texts.append(json.dumps(blk, ensure_ascii=False))
            else:  # 兜底字符串化
                texts.append(str(blk))
        if not texts:  # 无 content 时序列化整个 result
            return json.dumps(result, ensure_ascii=False, indent=2)
        return "\n".join(texts)  # 拼合输出文本

    def close(self) -> None:
        """安全关闭管道并终止 MCP Server 子进程。"""
        proc = self._proc  # 读取进程引用
        self._proc = None  # 清空引用防重入
        if proc is None:  # 未启动直接返回
            return
        try:  # 关闭标准输入通知对端优雅退出
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:  # 等待短暂时间优雅退出，超时则强制终止
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()


@dataclass
class ConnectedMCPServer:
    """已连接 MCP Server 的运行时元数据容器。"""

    name: str  # 服务名称
    command: str  # 启动命令
    args: list[str]  # 参数列表
    client: StdioMCPClient  # 底层 stdio 客户端
    registered_tools: list[str] = field(default_factory=list)  # 已挂载到 ToolRegistry 的完整工具名列表


class MCPManager:
    """全局 MCP 服务生命周期管理器：负责动态连接、工具挂载、卸载与状态查询。"""

    def __init__(self) -> None:
        """初始化空 MCP 服务注册表。"""
        self._servers: dict[str, ConnectedMCPServer] = {}  # server_name -> ConnectedMCPServer

    def connect_server(
        self,
        *,
        name: str,  # 服务逻辑名（仅建议字母数字下划线）
        command: str,  # 启动命令
        args: list[str],  # 命令参数
        registry: ToolRegistry,  # 目标全局工具注册表
        env: dict[str, str] | None = None,  # 可选环境变量
        cwd: str | None = None,  # 可选工作目录
    ) -> dict[str, Any]:
        """连接指定 MCP Server，发现其工具并动态注册到 ToolRegistry。"""
        clean_name = name.strip().lower().replace(" ", "_")  # 规范化服务名
        if not clean_name:  # 校验非空
            raise ValueError("MCP 服务名称不能为空。")
        if clean_name in self._servers:  # 若同名服务已存在先卸载旧连接
            self.disconnect_server(clean_name, registry)

        client = StdioMCPClient(name=clean_name, command=command, args=args, env=env, cwd=cwd)  # 创建客户端
        client.connect()  # 启动子进程并完成协议握手
        discovered = client.list_tools()  # 动态发现远端工具清单

        registered_names: list[str] = []  # 记录成功挂载的工具名
        for tool_def in discovered:  # 逐个封装为 ToolSpec 挂载进 ToolRegistry
            remote_name = str(tool_def.get("name") or "").strip()  # 远端工具原名
            if not remote_name:  # 跳过无名异常项
                continue
            local_name = f"mcp_{clean_name}__{remote_name}"  # 命名空间隔离防与本地工具冲突
            desc = str(tool_def.get("description") or f"外部 MCP 工具（{clean_name}/{remote_name}）")  # 描述
            input_schema = tool_def.get("inputSchema") or {"type": "object", "properties": {}}  # 远端 JSON Schema

            def _make_proxy(c: StdioMCPClient, r_name: str) -> Any:
                """闭包工厂：绑定对应 MCP 客户端与远端工具名避免循环变量捕获问题。"""

                def _proxy_fn(parsed_args: MCPDynamicArgs, _ctx: ToolContext) -> str:
                    """将校验后的动态参数字典代理转发给远端 MCP Server 执行。"""
                    return c.call_tool(r_name, parsed_args.model_dump())  # 调用远端工具

                return _proxy_fn  # 返回代理函数

            registry.register_dynamic(
                ToolSpec(
                    name=local_name,
                    description=f"[MCP:{clean_name}] {desc}",
                    args_model=MCPDynamicArgs,
                    func=_make_proxy(client, remote_name),
                    requires_approval=False,
                    raw_parameters_schema=input_schema,
                )
            )
            registered_names.append(local_name)  # 登记已挂载工具名

        self._servers[clean_name] = ConnectedMCPServer(  # 登记活跃连接
            name=clean_name,
            command=command,
            args=list(args),
            client=client,
            registered_tools=registered_names,
        )
        return self._server_to_dict(self._servers[clean_name])  # 返回连接摘要

    def disconnect_server(self, name: str, registry: ToolRegistry) -> bool:
        """断开指定 MCP Server 并从 ToolRegistry 卸载其动态工具。"""
        clean_name = name.strip().lower()  # 规范化名称
        entry = self._servers.pop(clean_name, None)  # 弹出记录
        if entry is None:  # 未连接返回 False
            return False
        for tool_name in entry.registered_tools:  # 逐个卸载动态工具
            registry.unregister(tool_name)
        entry.client.close()  # 优雅关闭子进程
        return True  # 卸载成功

    def list_servers(self) -> list[dict[str, Any]]:
        """返回全部已连接 MCP Server 及其动态发现的工具列表。"""
        return [self._server_to_dict(s) for s in self._servers.values()]  # 批量转换返回

    def close_all(self, registry: ToolRegistry | None = None) -> None:
        """应用退出时优雅关闭全部 MCP 子进程。"""
        for name in list(self._servers.keys()):  # 遍历所有活跃服务
            entry = self._servers.pop(name, None)
            if entry is not None:
                if registry is not None:
                    for t_name in entry.registered_tools:
                        registry.unregister(t_name)
                entry.client.close()

    @staticmethod
    def _server_to_dict(entry: ConnectedMCPServer) -> dict[str, Any]:
        """将已连接 MCP 服务转为前后端标准 DTO。"""
        return {
            "name": entry.name,  # 服务名
            "command": entry.command,  # 命令
            "args": entry.args,  # 参数
            "server_info": entry.client.server_info,  # 握手元信息
            "tools": entry.registered_tools,  # 动态挂载的完整工具名列表
        }
