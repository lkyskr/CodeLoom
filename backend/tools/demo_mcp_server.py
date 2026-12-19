"""内置零依赖标准 MCP Server 示例脚本（JSON-RPC 2.0 over stdio）。

可作为外部子进程被 `MCPManager` 直接连接（`python backend/tools/demo_mcp_server.py`），
对外暴露 `repo_metrics`（按扩展名统计代码文件数与行数）与 `todo_scanner`（扫描 TODO/FIXME 标记）两个工具。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import json  # 导入 JSON 模块读写 JSON-RPC 2.0 报文
import sys  # 导入标准输入输出流实现 stdio 传输
from collections import Counter  # 导入计数器统计文件语言与行数
from pathlib import Path  # 导入 Path 类扫描目标目录
from typing import Any  # 导入通用类型注解

# 扫描时跳过的常见噪声目录
_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build"}  # 忽略目录集合

# 声明本 MCP Server 对外暴露的标准工具 Schema 列表
_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "repo_metrics",  # 工具名：仓库指标统计
        "description": "统计指定代码目录中各扩展名的文件数量与总代码行数。",  # 功能描述
        "inputSchema": {  # 标准 JSON Schema
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "要统计的目标目录绝对路径"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "todo_scanner",  # 工具名：待办注释扫描
        "description": "扫描指定目录中源码里的 TODO 与 FIXME 注释行。",  # 功能描述
        "inputSchema": {  # 标准 JSON Schema
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "要扫描的目标目录绝对路径"},
                "limit": {"type": "integer", "description": "最多返回条数（默认 20）", "default": 20},
            },
            "required": ["path"],
        },
    },
]


def _run_repo_metrics(path_str: str) -> str:
    """按文件扩展名统计目录内的文件数与代码总行数。"""
    root = Path(path_str).resolve()  # 解析目标目录
    if not root.exists() or not root.is_dir():  # 校验目录合法性
        return f"目录不存在：{root}"
    file_counts: Counter[str] = Counter()  # 扩展名 -> 文件数
    line_counts: Counter[str] = Counter()  # 扩展名 -> 行数
    for p in root.rglob("*"):  # 递归扫描文件
        if not p.is_file() or any(part in _SKIP_DIRS for part in p.parts):  # 过滤目录与噪声路径
            continue
        ext = p.suffix.lower() or "(no_ext)"  # 规范化扩展名
        try:  # 容错统计文本行数
            lines = len(p.read_text(encoding="utf-8", errors="ignore").splitlines())
        except OSError:
            continue
        file_counts[ext] += 1  # 文件数加 1
        line_counts[ext] += lines  # 累加行数
    rows = [f"{ext}: {cnt} 个文件, {line_counts[ext]} 行" for ext, cnt in file_counts.most_common(12)]  # 格式化前 12 类
    return f"目录 `{root.name}` 代码统计（共 {sum(file_counts.values())} 文件 / {sum(line_counts.values())} 行）：\n" + "\n".join(rows)


def _run_todo_scanner(path_str: str, limit: int = 20) -> str:
    """扫描目标目录中的 TODO / FIXME 标记并返回位置清单。"""
    root = Path(path_str).resolve()  # 解析目录
    if not root.exists() or not root.is_dir():  # 校验存在性
        return f"目录不存在：{root}"
    hits: list[str] = []  # 收集命中行
    for p in root.rglob("*"):  # 递归扫描
        if not p.is_file() or any(part in _SKIP_DIRS for part in p.parts):  # 跳过忽略目录
            continue
        try:  # 读取文本
            lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        rel = p.relative_to(root).as_posix()  # 相对路径
        for idx, line in enumerate(lines, start=1):  # 逐行匹配 TODO/FIXME
            if "TODO" in line or "FIXME" in line:  # 命中标记
                hits.append(f"{rel}:{idx}: {line.strip()[:120]}")  # 记录命中
                if len(hits) >= limit:  # 达到上限提前返回
                    return f"共找到 {len(hits)} 条 TODO/FIXME（已达上限）：\n" + "\n".join(hits)
    if not hits:  # 无命中
        return f"目录 `{root.name}` 中未发现 TODO / FIXME 标记。"
    return f"共找到 {len(hits)} 条 TODO/FIXME：\n" + "\n".join(hits)


def _handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    """处理单条 JSON-RPC 2.0 请求并返回响应报文（通知类消息返回 None）。"""
    method = req.get("method", "")  # 提取方法名
    req_id = req.get("id")  # 提取请求 ID
    params = req.get("params") or {}  # 提取参数字典

    if req_id is None:  # 通知类消息（如 notifications/initialized）无需响应
        return None
    if method == "initialize":  # 标准握手响应
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "codeloom-demo-mcp", "version": "1.0.0"},
            },
        }
    if method == "tools/list":  # 返回工具定义列表
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _TOOLS_SCHEMA}}
    if method == "tools/call":  # 执行指定工具
        t_name = str(params.get("name") or "")  # 目标工具名
        t_args = params.get("arguments") or {}  # 入参字典
        if t_name == "repo_metrics":  # 执行指标统计
            text = _run_repo_metrics(str(t_args.get("path") or "."))
        elif t_name == "todo_scanner":  # 执行 TODO 扫描
            text = _run_todo_scanner(str(t_args.get("path") or "."), int(t_args.get("limit") or 20))
        else:  # 未知工具报 JSON-RPC 方法错误
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"未知工具：{t_name}"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}]}}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"不支持的方法：{method}"}}


def main() -> None:
    """主循环：逐行读取 stdin JSON-RPC 请求并将响应写入 stdout。"""
    for raw_line in sys.stdin:  # 持续监听标准输入
        line = raw_line.strip()  # 清理空白
        if not line:  # 跳过空行
            continue
        try:  # 解析 JSON
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = _handle_request(req)  # 分发处理
        if resp is not None:  # 需要回包时立即写入 stdout 并刷新
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":  # 作为独立 MCP 子进程运行入口
    main()  # 启动 stdio 服务循环
