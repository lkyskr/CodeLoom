"""文件系统只读工具模块：提供 list_dir、read_file、grep_search 三个代码探索工具。

安全与工程设计：
- 所有路径必须经过 resolve_safe_path 校验，严禁通过 `../` 越权访问仓库外文件。
- 自动跳过 .git / .venv / node_modules / __pycache__ 等噪声目录。
- 自动识别二进制文件，防止输出乱码污染模型上下文。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import fnmatch  # 导入通配符匹配工具（用于 file_glob 过滤，如 '*.py'）
import os  # 导入 os 模块用于遍历目录树
import re  # 导入正则表达式模块用于代码检索
from pathlib import Path  # 导入 Path 类处理跨平台路径
from typing import Iterable  # 导入可迭代对象类型注解

from pydantic import BaseModel, Field  # 导入 Pydantic 入参校验模型与字段声明

from backend.tools.registry import ToolContext, ToolRegistry  # 导入工具上下文与注册表

# 扫描代码仓库时默认忽略的噪声目录集合
IGNORED_DIRS = {
    ".git",  # Git 元数据目录
    ".venv",  # 本地 Python 虚拟环境
    "venv",  # 常见 Python 虚拟环境名
    "node_modules",  # Node.js 第三方依赖目录
    "__pycache__",  # Python 字节码缓存目录
    ".idea",  # JetBrains IDE 配置目录
    ".vscode",  # VS Code 配置目录
    ".pytest_cache",  # pytest 缓存目录
    "dist",  # 前端构建产物目录
    "build",  # 通用构建产物目录
    ".mypy_cache",  # mypy 类型检查缓存
}


def resolve_safe_path(repo_root: Path, rel_path: str) -> Path:
    """将传入路径解析为目标仓库内部的绝对路径，拦截路径穿越越权访问。"""
    root = repo_root.resolve()  # 规范化仓库根目录为绝对路径
    raw = (rel_path or ".").strip()  # 去除首尾空白，空字符串默认表示根目录 '.'
    candidate = (  # 根据是否为绝对路径拼接出待校验目标路径
        (root / raw).resolve()  # 相对路径：基于仓库根目录拼接并解析
        if not Path(raw).is_absolute()  # 判断传入路径是否为相对路径
        else Path(raw).resolve()  # 绝对路径：直接规范化解析
    )
    try:  # 检查解析后的目标路径是否仍处于仓库根目录之下
        candidate.relative_to(root)  # 若越出 root 会触发 ValueError
    except ValueError as exc:  # 捕获路径越权异常
        raise ValueError(f"安全拦截：路径 `{rel_path}` 超出了目标仓库根目录 `{root}`。") from exc  # 抛出安全拦截提示
    return candidate  # 校验通过，返回安全绝对路径


def _is_binary_file(file_path: Path) -> bool:
    """通过检查文件前 1024 字节是否含空字节（NUL）判断是否为二进制文件。"""
    try:  # 尝试以二进制只读方式打开文件
        with file_path.open("rb") as f:  # 打开文件句柄
            chunk = f.read(1024)  # 仅读取文件头部 1KB 样本
        return b"\x00" in chunk  # 包含空字节通常判定为二进制文件
    except OSError:  # 读取失败（权限或句柄异常）时保守视为不可读
        return True  # 返回 True 跳过该文件


class ListDirArgs(BaseModel):
    """list_dir 工具的入参定义模型。"""

    path: str = Field(default=".", description="相对于仓库根目录的子目录路径，默认 '.' 表示仓库根目录")  # 目标目录
    max_depth: int = Field(default=2, ge=1, le=5, description="递归展示的最大目录深度（1~5，默认 2）")  # 递归深度上限


class ReadFileArgs(BaseModel):
    """read_file 工具的入参定义模型。"""

    path: str = Field(..., description="相对于仓库根目录的文件路径，例如 'backend/main.py'")  # 目标文件路径
    start_line: int = Field(default=1, ge=1, description="起始行号（从 1 开始）")  # 分页起始行
    end_line: int = Field(default=200, ge=1, description="结束行号（含），单次建议不超过 200 行")  # 分页结束行


class GrepSearchArgs(BaseModel):
    """grep_search 工具的入参定义模型。"""

    pattern: str = Field(..., min_length=1, description="要搜索的正则表达式或普通关键词")  # 检索正则或关键词
    path: str = Field(default=".", description="搜索起始目录或单个文件（相对仓库根目录）")  # 搜索范围
    file_glob: str | None = Field(default=None, description="可选文件名通配过滤，如 '*.py' 或 '*.vue'")  # 文件名过滤
    case_sensitive: bool = Field(default=False, description="是否区分大小写，默认 False")  # 大小写敏感开关
    max_results: int = Field(default=50, ge=1, le=200, description="最多返回匹配行数（1~200，默认 50）")  # 最多返回条数


def _walk_tree(target: Path, max_depth: int, max_entries: int = 200) -> list[str]:
    """递归生成类 Unix `tree` 风格的目录树文本行列表。"""
    lines: list[str] = []  # 收集最终输出的每一行目录树文本

    def _recurse(current: Path, depth: int, prefix: str) -> None:
        """内层递归函数：遍历当前目录并按缩进前缀绘制树形连接符。"""
        if len(lines) >= max_entries or depth > max_depth:  # 达到条目上限或超出最大深度时停止递归
            return  # 提前结束本层遍历
        try:  # 读取当前目录子项并排序（文件夹在前、文件在后，按名称忽略大小写）
            entries = sorted(  # 排序目录项
                current.iterdir(),  # 枚举子路径
                key=lambda p: (not p.is_dir(), p.name.lower()),  # 目录优先排序键
            )
        except OSError as exc:  # 遇到无权限读取的子目录时不中断整体扫描
            lines.append(f"{prefix}[无法读取目录: {exc}]")  # 记录错误占位行
            return  # 结束本层

        visible = [e for e in entries if e.name not in IGNORED_DIRS]  # 过滤掉忽略列表中的噪声目录
        for idx, entry in enumerate(visible):  # 遍历每个可见目录项及其索引
            if len(lines) >= max_entries:  # 超出总条数上限时追加截断提示并退出
                lines.append(f"{prefix}... (条目过多，已截断至 {max_entries} 条)")  # 写入截断说明
                return  # 停止继续添加
            is_last = idx == len(visible) - 1  # 判断当前项是否为同级最后一项
            connector = "└── " if is_last else "├── "  # 选择对应的树形连接符号
            label = f"{entry.name}/" if entry.is_dir() else entry.name  # 目录名末尾追加斜杠以便区分
            lines.append(f"{prefix}{connector}{label}")  # 写入当前节点行
            if entry.is_dir() and depth < max_depth:  # 若为目录且未达最大深度则继续向下递归
                child_prefix = prefix + ("    " if is_last else "│   ")  # 计算子节点缩进前缀
                _recurse(entry, depth + 1, child_prefix)  # 递归展开子目录

    _recurse(target, 1, "")  # 从深度 1、空前缀开始遍历
    return lines  # 返回完整目录树行列表


def _iter_searchable_files(target: Path, file_glob: str | None) -> Iterable[Path]:
    """按路径与文件名通配符惰性产出所有待检索的文件 Path。"""
    if target.is_file():  # 如果搜索目标本身就是单个文件
        if not file_glob or fnmatch.fnmatch(target.name, file_glob):  # 匹配通配符或未指定过滤
            yield target  # 直接产出该文件
        return  # 单文件处理完毕

    for root_dir, dirs, files in os.walk(target):  # 递归遍历整个目录树
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)  # 原地裁剪忽略目录，阻止 os.walk 进入
        for fname in sorted(files):  # 按文件名排序遍历当前目录文件
            if file_glob and not fnmatch.fnmatch(fname, file_glob):  # 不符合通配符则跳过
                continue  # 跳过该文件
            yield Path(root_dir) / fname  # 产出匹配文件的完整路径


def register_fs_tools(registry: ToolRegistry) -> None:
    """将 list_dir、read_file、grep_search 三个文件系统只读工具注册到注册表。"""

    @registry.register(
        name="list_dir",  # 工具名称
        description="列出目标代码仓库指定目录下的文件与子目录树结构（自动跳过 .git/.venv/node_modules 等目录）。",  # 功能说明
        args_model=ListDirArgs,  # 入参模型
    )
    def list_dir(args: ListDirArgs, ctx: ToolContext) -> str:
        """执行目录树列出逻辑并返回格式化文本。"""
        target = resolve_safe_path(ctx.repo_root, args.path)  # 安全解析目标目录路径
        if not target.exists():  # 检查路径是否存在
            return f"错误：目录 `{args.path}` 不存在。"  # 返回清晰错误给模型
        if not target.is_dir():  # 检查路径是否为目录
            return f"错误：`{args.path}` 不是目录，请改用 read_file 读取文件。"  # 引导模型改用正确工具
        rel_display = (  # 计算面向模型展示的相对路径文本
            "."  # 根目录直接显示 '.'
            if target == ctx.repo_root.resolve()  # 判断是否等于根目录
            else target.relative_to(ctx.repo_root.resolve()).as_posix()  # 子目录转 POSIX 斜杠路径
        )
        tree_lines = _walk_tree(target, max_depth=args.max_depth)  # 递归生成目录树行
        if not tree_lines:  # 处理空目录情况
            return f"目录 `{rel_display}` 为空（或全部内容已被忽略规则过滤）。"  # 返回空目录提示
        return f"目录 `{rel_display}` 结构（max_depth={args.max_depth}）：\n" + "\n".join(tree_lines)  # 拼接返回

    @registry.register(
        name="read_file",  # 工具名称
        description="按行号分页读取仓库中某个文本文件的内容，输出带有行号，便于精准引用和定位代码。",  # 功能说明
        args_model=ReadFileArgs,  # 入参模型
    )
    def read_file(args: ReadFileArgs, ctx: ToolContext) -> str:
        """按行号范围读取文本文件并附带行号与分页提示。"""
        target = resolve_safe_path(ctx.repo_root, args.path)  # 安全解析目标文件路径
        if not target.exists():  # 检查文件是否存在
            return f"错误：文件 `{args.path}` 不存在。"  # 返回不存在错误
        if not target.is_file():  # 检查是否为普通文件
            return f"错误：`{args.path}` 是目录，请改用 list_dir 查看。"  # 引导模型切换工具
        if _is_binary_file(target):  # 拦截二进制文件
            return f"错误：文件 `{args.path}` 似乎是二进制文件，不支持文本读取。"  # 返回二进制拦截提示

        start = args.start_line  # 获取请求的起始行号
        end = min(args.end_line, start + 299)  # 硬性限制单次最多读取 300 行，防止上下文爆炸
        if end < start:  # 校验结束行号不小于起始行号
            return f"错误：end_line ({args.end_line}) 不能小于 start_line ({args.start_line})。"  # 返回范围错误

        all_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()  # 以容错 UTF-8 读取并按行拆分
        total_lines = len(all_lines)  # 统计文件总行数
        if total_lines == 0:  # 处理空文件
            return f"文件 `{args.path}` 为空（0 行）。"  # 返回空文件说明
        if start > total_lines:  # 校验起始行未越界
            return f"错误：start_line ({start}) 超过了文件总行数 ({total_lines})。"  # 返回越界错误

        actual_end = min(end, total_lines)  # 计算实际截断到的结束行号
        width = len(str(actual_end))  # 计算行号对齐宽度，让输出整齐易读
        formatted = [  # 逐行格式化为 `行号 | 代码内容`
            f"{line_no:>{width}} | {all_lines[line_no - 1]}"  # 右对齐行号并拼接源码行
            for line_no in range(start, actual_end + 1)  # 遍历目标行区间
        ]
        rel_display = target.relative_to(ctx.repo_root.resolve()).as_posix()  # 计算相对路径用于标题展示
        header = f"文件 `{rel_display}` 第 {start}-{actual_end} 行（共 {total_lines} 行）："  # 组装头部摘要
        footer = (  # 如果后方还有未读完的行，生成明确的分页续读提示
            f"\n（提示：文件后方仍有 {total_lines - actual_end} 行，如需继续查看请传入 start_line={actual_end + 1}）"
            if actual_end < total_lines  # 判断是否尚未读到文件末尾
            else ""  # 已读完则无额外提示
        )
        return header + "\n" + "\n".join(formatted) + footer  # 拼装最终结果返回

    @registry.register(
        name="grep_search",  # 工具名称
        description="在代码仓库中按关键词或正则表达式精确检索代码行，返回 `文件路径:行号: 匹配内容`。",  # 功能说明
        args_model=GrepSearchArgs,  # 入参模型
    )
    def grep_search(args: GrepSearchArgs, ctx: ToolContext) -> str:
        """在指定范围内逐文件执行正则检索并返回格式化命中清单。"""
        target = resolve_safe_path(ctx.repo_root, args.path)  # 安全解析搜索起始路径
        if not target.exists():  # 检查搜索路径是否存在
            return f"错误：搜索路径 `{args.path}` 不存在。"  # 返回路径不存在提示

        flags = 0 if args.case_sensitive else re.IGNORECASE  # 根据参数决定是否忽略大小写
        try:  # 编译用户/模型传入的正则表达式
            regex = re.compile(args.pattern, flags)  # 编译正则对象
        except re.error as exc:  # 捕获非法正则语法
            return f"错误：正则表达式 `{args.pattern}` 语法无效：{exc}"  # 返回错误供模型修正

        root = ctx.repo_root.resolve()  # 仓库根目录绝对路径
        matches: list[str] = []  # 收集所有命中记录字符串
        truncated = False  # 标记是否因命中过多而触发截断

        for file_path in _iter_searchable_files(target, args.file_glob):  # 遍历候选文本文件
            if _is_binary_file(file_path):  # 跳过二进制文件
                continue  # 处理下一个文件
            try:  # 尝试读取文本内容
                content = file_path.read_text(encoding="utf-8", errors="replace")  # 容错解码读取
            except OSError:  # 跳过无法读取的文件
                continue  # 处理下一个文件

            rel_path = file_path.relative_to(root).as_posix()  # 统一转为相对 POSIX 路径
            for idx, line in enumerate(content.splitlines(), start=1):  # 逐行扫描并记录 1-based 行号
                if regex.search(line):  # 命中正则匹配
                    snippet = line.strip()  # 去除首尾空白缩进以节省 Token
                    if len(snippet) > 200:  # 单行过长（如压缩 JS）时截断
                        snippet = snippet[:200] + "..."  # 保留前 200 字符
                    matches.append(f"{rel_path}:{idx}: {snippet}")  # 记录标准定位格式
                    if len(matches) >= args.max_results:  # 达到最大返回条数
                        truncated = True  # 标记已截断
                        break  # 跳出当前文件扫描
            if truncated:  # 若已截断则结束全部文件扫描
                break  # 跳出外层循环

        if not matches:  # 未命中任何结果时返回明确说明
            return f"未找到匹配 `{args.pattern}` 的内容（范围：`{args.path}`，过滤：`{args.file_glob or '全部文件'}`）。"

        suffix = "（已达上限，可能还有更多）" if truncated else ""  # 截断状态补充文案
        header = f"共找到 {len(matches)} 条匹配{suffix}："  # 汇总命中条数标题
        return header + "\n" + "\n".join(matches)  # 拼装结果返回
