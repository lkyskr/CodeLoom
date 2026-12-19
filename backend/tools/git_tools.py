"""Git 只读工具模块：提供 git_log 工具以查看仓库提交历史。"""

from __future__ import annotations  # 启用延迟类型注解解析

import subprocess  # 导入子进程模块，安全调用 git 命令（不使用 shell=True）
from pydantic import BaseModel, Field  # 导入 Pydantic 入参校验模型与字段声明

from backend.tools.fs_tools import resolve_safe_path  # 复用安全路径校验函数
from backend.tools.registry import ToolContext, ToolRegistry  # 导入工具上下文与注册表


class GitLogArgs(BaseModel):
    """git_log 工具的入参定义模型。"""

    limit: int = Field(default=10, ge=1, le=50, description="返回的最近提交数量（1~50，默认 10）")  # 提交条数上限
    path: str | None = Field(  # 可选的文件或子目录路径过滤
        default=None,  # 默认查询整个仓库
        description="可选：仅查看指定文件或子目录的提交历史（相对仓库根目录）",  # 字段说明
    )


def register_git_tools(registry: ToolRegistry) -> None:
    """将 Git 只读工具注册到指定的 ToolRegistry。"""

    @registry.register(
        name="git_log",  # 工具名称
        description="查看代码仓库的最近 Git 提交记录（含 commit hash、作者、日期与提交说明），用于理解代码演进与最近变更。",  # 功能描述
        args_model=GitLogArgs,  # 入参模型
    )
    def git_log(args: GitLogArgs, ctx: ToolContext) -> str:
        """执行 git log 命令并返回结构化单行提交摘要。"""
        root = ctx.repo_root.resolve()  # 解析目标仓库绝对路径
        cmd = [  # 使用参数列表而非字符串拼接，彻底避免 Shell 注入风险
            "git",  # Git 可执行程序
            "log",  # log 子命令
            f"-n{args.limit}",  # 限制最多返回条数
            "--date=short",  # 日期格式化为 YYYY-MM-DD
            "--pretty=format:%h | %ad | %an | %s",  # 精简输出：短哈希 | 日期 | 作者 | 提交标题
        ]
        if args.path:  # 如果指定了过滤路径
            target = resolve_safe_path(root, args.path)  # 校验路径不越权
            rel_path = target.relative_to(root).as_posix()  # 转为相对路径供 git 使用
            cmd.extend(["--", rel_path])  # 使用 `--` 分隔选项与路径参数

        try:  # 安全启动子进程执行 git log
            completed = subprocess.run(  # 同步运行外部命令并捕获输出
                cmd,  # 命令参数列表
                cwd=str(root),  # 将工作目录限定在目标仓库根目录
                capture_output=True,  # 捕获标准输出与标准错误
                text=True,  # 自动解码为文本字符串
                encoding="utf-8",  # 指定 UTF-8 解码
                errors="replace",  # 遇到异常字节时替换为占位符而不崩
                timeout=10,  # 10 秒超时保护
                check=False,  # 不直接抛 CalledProcessError，手动处理退出码
            )
        except FileNotFoundError:  # 系统未安装 git
            return "错误：当前系统未安装 git 或 git 不在 PATH 中。"  # 返回友好错误
        except subprocess.TimeoutExpired:  # 执行超时
            return "错误：执行 git log 超时（>10s）。"  # 返回超时错误

        if completed.returncode != 0:  # 处理非 Git 仓库或尚无任何提交等情况
            err = completed.stderr.strip() or completed.stdout.strip()  # 提取底层报错信息
            return f"git log 执行失败（可能当前目录不是 Git 仓库或尚无提交）：{err}"  # 回传给模型参考

        output = completed.stdout.strip()  # 清理首尾空白
        if not output:  # 正常退出但结果为空
            return "当前仓库暂无匹配的 Git 提交记录。"  # 返回空记录说明
        return f"最近 Git 提交记录（limit={args.limit}）：\n{output}"  # 返回格式化日志
