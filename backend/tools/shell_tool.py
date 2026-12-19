"""受控终端命令执行工具模块（M3）：强制限定仓库工作目录、超时强杀、高危命令黑名单与 HITL 审批。"""

from __future__ import annotations  # 启用延迟类型注解解析

import re  # 导入正则模块用于高危命令模式检测
import subprocess  # 导入子进程模块执行受控命令
from pydantic import BaseModel, Field  # 导入 Pydantic 入参模型

from backend.tools.registry import ToolContext, ToolRegistry  # 导入工具上下文与注册表

# 高危命令正则黑名单（在审批预览与执行前双重拦截，严防破坏系统或不可逆误删）
DANGEROUS_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\brm\s+-[rf]{1,2}\s+(/|\*|~|\.\.)", re.IGNORECASE), "禁止执行高危递归删除命令（rm -rf）"),  # 拦截 rm -rf
    (re.compile(r"\b(del|erase)\s+/[sqf]", re.IGNORECASE), "禁止执行批量静默删除命令（del /s /q）"),  # 拦截 Windows del
    (re.compile(r"\b(rmdir|rd)\s+/s\b", re.IGNORECASE), "禁止执行目录树强制删除（rd /s）"),  # 拦截 rd /s
    (re.compile(r"\bremove-item\b.*-recurse", re.IGNORECASE), "禁止执行 PowerShell 递归删除（Remove-Item -Recurse）"),  # 拦截 PS 删目录
    (re.compile(r"\b(format|mkfs|diskpart|fdisk)\b", re.IGNORECASE), "禁止执行磁盘格式化或分区命令"),  # 拦截磁盘命令
    (re.compile(r"\b(shutdown|reboot|poweroff|halt)\b", re.IGNORECASE), "禁止执行系统关机或重启命令"),  # 拦截关机重启
    (re.compile(r"\bdd\s+if=", re.IGNORECASE), "禁止执行底层块设备写入命令（dd）"),  # 拦截 dd
    (re.compile(r"\bgit\s+push\s+.*(--force|-f)\b", re.IGNORECASE), "禁止执行强推命令（git push --force）"),  # 拦截 git 强推
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE), "禁止执行不可逆重置命令（git reset --hard）"),  # 拦截硬重置
    (re.compile(r"\b(curl|wget)\b.*\|\s*(sh|bash|powershell|pwsh)\b", re.IGNORECASE), "禁止远程下载并直接管道执行脚本"),  # 拦截管道执行
]


class RunShellArgs(BaseModel):
    """run_shell 工具的入参定义模型。"""

    command: str = Field(..., min_length=1, max_length=1000, description="要在目标代码仓库根目录执行的终端命令（如 pytest -q）")  # 待执行命令
    timeout_sec: int = Field(default=30, ge=1, le=120, description="命令执行超时时间（秒，1~120，默认 30）")  # 超时上限


def check_command_safety(command: str) -> None:
    """校验命令是否命中高危黑名单，命中时抛出 ValueError 拦截。"""
    clean_cmd = command.strip()  # 去除首尾空白
    if not clean_cmd:  # 禁止空命令
        raise ValueError("命令不能为空。")  # 抛出错误
    for pattern, reason in DANGEROUS_COMMAND_PATTERNS:  # 逐条核对黑名单模式
        if pattern.search(clean_cmd):  # 命中高危规则
            raise ValueError(f"安全拦截：{reason}（命中命令：`{clean_cmd}`）")  # 立即拦截并给出原因


def _preview_run_shell(args: RunShellArgs, ctx: ToolContext) -> dict[str, object]:
    """为 HITL 人工审批面板生成 `run_shell` 命令预览（同时执行高危命令预检）。"""
    check_command_safety(args.command)  # 审批前即拦截黑名单命令
    return {  # 返回前端审批面板展示的结构化预览
        "kind": "shell",  # 预览类型：终端命令
        "command": args.command.strip(),  # 待执行命令文本
        "cwd": str(ctx.repo_root.resolve()),  # 强制锁定的工作目录
        "timeout_sec": args.timeout_sec,  # 超时秒数
    }


def register_shell_tools(registry: ToolRegistry) -> None:
    """将受控终端执行工具 `run_shell` 注册到指定的 ToolRegistry。"""

    @registry.register(
        name="run_shell",  # 工具名称
        description=(
            "在目标代码仓库根目录内受控执行终端命令（如运行 `pytest`、`npm test`、语法检查等），"
            "带有工作目录隔离、超时强杀与高危命令黑名单保护，执行前会挂起等待人工审批。"
        ),
        args_model=RunShellArgs,  # 入参校验模型
        requires_approval=True,  # 终端执行必须经过 HITL 人工审批
        preview_func=_preview_run_shell,  # 绑定审批预览函数
    )
    def run_shell(args: RunShellArgs, ctx: ToolContext) -> str:
        """经人工批准后在目标仓库目录内受控执行命令，将退出码与 stdout/stderr 作为 Observation 返回。"""
        check_command_safety(args.command)  # 执行前二次复核黑名单防绕过
        root = ctx.repo_root.resolve()  # 强制锁定工作目录为目标仓库根目录
        try:  # 启动子进程执行命令
            completed = subprocess.run(
                args.command,  # 命令字符串
                shell=True,  # 允许常用测试命令与管道（已受黑名单+HITL双重保护）
                cwd=str(root),  # 强制限定工作目录
                capture_output=True,  # 捕获标准输出与标准错误
                text=True,  # 解码为字符串
                encoding="utf-8",  # UTF-8 编码
                errors="replace",  # 容错处理 Windows 本地代码页字符
                timeout=args.timeout_sec,  # 超时强杀保护
                check=False,  # 非零退出码不抛异常，而是作为反思（Reflection）观测回传给模型
            )
        except subprocess.TimeoutExpired as exc:  # 命令超时处理
            out_tail = (exc.stdout or "")[-1000:] if isinstance(exc.stdout, str) else ""  # 提取超时前部分输出
            return (
                f"命令执行超时（>{args.timeout_sec}s 已强制终止）：`{args.command}`\n"
                f"超时前输出片段：\n{out_tail or '（无输出）'}"
            )

        stdout_text = (completed.stdout or "").strip()  # 清理标准输出
        stderr_text = (completed.stderr or "").strip()  # 清理标准错误
        status_label = "成功" if completed.returncode == 0 else "失败（请结合报错堆栈分析修复）"  # 退出码语义标签
        parts = [  # 组装清晰的结构化终端执行报告
            f"命令：`{args.command}`",
            f"工作目录：`{root}`",
            f"退出码：{completed.returncode}（{status_label}）",
        ]
        if stdout_text:  # 附带标准输出
            parts.append(f"--- STDOUT ---\n{stdout_text}")  # 拼接 stdout
        if stderr_text:  # 附带标准错误
            parts.append(f"--- STDERR ---\n{stderr_text}")  # 拼接 stderr
        if not stdout_text and not stderr_text:  # 无任何输出时明确告知
            parts.append("（命令执行完毕，无标准输出）")
        return "\n".join(parts)  # 返回完整 Observation（由 ToolRegistry 统一做长度截断）
