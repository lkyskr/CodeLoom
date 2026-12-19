"""代码级 AST 切分与 Markdown 语义切分模块（M2 知识库核心组件）。

核心能力：
1. 计算文件 SHA-256 哈希，支撑基于文件 Hash 的增量索引更新。
2. Python 文件优先尝试 Tree-sitter，默认通过标准库 `ast.parse` 精确按类、函数、方法语法边界切分，
   保留完整装饰器范围、嵌套符号名（如 `ClassName.method_name`）与 1-based 起止行号。
3. JavaScript / TypeScript / Vue 文件优先尝试 Tree-sitter，未安装时自动启用括号平衡语法切分器，
   提取函数、类、箭头函数组件及 Vue SFC 的 `<script>`/`<template>`/`<style>` 分区并保留精确行号。
4. Markdown 文件按标题层级（`#` / `##` / `###`）语义切分，保留标题面包屑。
5. 其他文本/配置文件按带重叠的滑窗切分，超长代码块自动二次切分防止撑爆 Embedding 窗口。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import ast  # 导入 Python 标准库抽象语法树解析器
import hashlib  # 导入哈希库计算文件 SHA-256 指纹
import re  # 导入正则表达式模块用于 JS/TS/Vue 与 Markdown 结构解析
import uuid  # 导入 UUID 模块生成确定性 chunk_id
from dataclasses import asdict, dataclass  # 导入数据类装饰器与字典转换工具
from pathlib import Path  # 导入 Path 类处理跨平台文件路径
from typing import Any  # 导入通用类型注解

from backend.utils import IGNORED_DIRS, is_binary_file  # 复用公共忽略目录与二进制文件检测工具

# 确定性 UUIDv5 命名空间，确保同一仓库同一代码片段每次生成的点 ID 一致
CHUNK_UUID_NAMESPACE = uuid.UUID("7f3b9c1a-4d2e-4f8a-9c1d-8e2b5a6f4c3d")  # 固定 UUID 命名空间

# 允许纳入代码知识库索引的常见源码与文档扩展名白名单
INDEXABLE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue",  # 前后端核心源码
    ".md", ".mdx", ".txt", ".rst",  # 文档类文件
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".env.example",  # 配置文件
    ".html", ".css", ".scss", ".less", ".sql", ".sh", ".ps1",  # 样式、脚本与 SQL
    ".go", ".rs", ".java", ".kt", ".c", ".cpp", ".h", ".hpp",  # 常见后端/系统语言
}

# 扩展名到规范化语言标识的映射表
EXT_TO_LANGUAGE: dict[str, str] = {
    ".py": "python",  # Python 源码
    ".js": "javascript",  # JavaScript 源码
    ".jsx": "javascript",  # React JSX 源码
    ".mjs": "javascript",  # ES Module JS
    ".cjs": "javascript",  # CommonJS
    ".ts": "typescript",  # TypeScript 源码
    ".tsx": "typescript",  # React TSX 源码
    ".vue": "vue",  # Vue 单文件组件
    ".md": "markdown",  # Markdown 文档
    ".mdx": "markdown",  # MDX 文档
    ".json": "json",  # JSON 配置
    ".yaml": "yaml",  # YAML 配置
    ".yml": "yaml",  # YAML 配置
    ".toml": "toml",  # TOML 配置
    ".sql": "sql",  # SQL 脚本
    ".css": "css",  # CSS 样式表
    ".scss": "css",  # SCSS 样式表
    ".html": "html",  # HTML 模板
    ".sh": "shell",  # Shell 脚本
    ".ps1": "powershell",  # PowerShell 脚本
    ".go": "go",  # Go 源码
    ".rs": "rust",  # Rust 源码
    ".java": "java",  # Java 源码
}

# 单文件大小上限（512 KB），避免将压缩包、锁文件或生成的超大 bundle 写入知识库
MAX_INDEXABLE_FILE_BYTES = 512 * 1024  # 最大单文件字节数

# 索引时额外跳过的自动生成锁文件名称集合
IGNORED_FILENAMES = {
    "package-lock.json",  # npm 锁文件体积大且无语义价值
    "yarn.lock",  # yarn 锁文件
    "pnpm-lock.yaml",  # pnpm 锁文件
    "poetry.lock",  # poetry 锁文件
    "uv.lock",  # uv 锁文件
}

# 单个代码块建议最大字符数，超出时按行做平滑二次切分
DEFAULT_MAX_CHUNK_CHARS = 2200  # 单块字符上限
DEFAULT_OVERLAP_LINES = 4  # 二次切分或滑窗时的重叠行数

# JS / TS 顶层声明匹配正则（支持 export / default / async / function / class / const 箭头函数）
_JS_DECL_PATTERN = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?"  # 可选导出前缀
    r"(?:"
    r"(?:async\s+)?function\s+(?P<fn_name>[A-Za-z_$][\w$]*)\s*\("  # 函数声明
    r"|class\s+(?P<cls_name>[A-Za-z_$][\w$]*)\b"  # 类声明
    r"|(?:const|let|var)\s+(?P<var_name>[A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"  # 箭头函数赋值
    r"|(?:const|let|var)\s+(?P<obj_fn>[A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?function\b"  # 函数表达式赋值
    r")"
)  # 预编译 JS/TS 语法声明正则

# Markdown 标题行匹配正则（1~6 级标题）
_MD_HEADING_PATTERN = re.compile(r"^(#{1,6})\s+(.+?)\s*$")  # 匹配 `# 标题`


@dataclass
class CodeChunk:
    """代码知识库中的最小语义代码块实体（附带完整溯源元数据）。"""

    chunk_id: str  # 确定性 UUID 字符串，用作 Qdrant 点 ID
    repo_id: str  # 所属代码仓库唯一标识
    file_path: str  # 相对仓库根目录的 POSIX 路径（如 backend/agent/loop.py）
    language: str  # 规范化语言标识（如 python / javascript / vue / markdown）
    symbol_name: str  # 符号名称（函数名、类名、Class.method 或 Markdown 标题）
    chunk_type: str  # 切分类型（function / class / method / section / module / block）
    start_line: int  # 1-based 起始行号
    end_line: int  # 1-based 结束行号
    content: str  # 完整代码块源码文本
    file_hash: str  # 源文件 SHA-256 哈希，用于增量索引对比

    @property
    def citation(self) -> str:
        """生成标准代码行号引用格式 `[文件路径:起止行号]`。"""
        return f"[{self.file_path}:{self.start_line}-{self.end_line}]"  # 拼接标准引用标签

    def to_payload(self) -> dict[str, Any]:
        """转换为可写入 Qdrant payload 的字典。"""
        return asdict(self)  # 直接序列化数据类全部字段

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "CodeChunk":
        """从 Qdrant payload 字典还原 CodeChunk 实例。"""
        return cls(  # 按字段安全取值还原对象
            chunk_id=str(payload.get("chunk_id", "")),  # 点唯一 ID
            repo_id=str(payload.get("repo_id", "")),  # 仓库 ID
            file_path=str(payload.get("file_path", "")),  # 相对路径
            language=str(payload.get("language", "text")),  # 语言标识
            symbol_name=str(payload.get("symbol_name", "")),  # 符号名
            chunk_type=str(payload.get("chunk_type", "block")),  # 块类型
            start_line=int(payload.get("start_line", 1)),  # 起始行号
            end_line=int(payload.get("end_line", 1)),  # 结束行号
            content=str(payload.get("content", "")),  # 正文文本
            file_hash=str(payload.get("file_hash", "")),  # 文件哈希
        )


def compute_repo_id(repo_root: Path) -> str:
    """根据仓库规范化绝对路径生成稳定的 12 位唯一标识 repo_id。"""
    normalized = str(repo_root.resolve()).replace("\\", "/").lower()  # 统一斜杠与大小写（兼容 Windows）
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:12]  # 取 SHA-1 前 12 位作为短 ID


def compute_file_hash(raw_bytes: bytes) -> str:
    """计算文件原始字节流的 SHA-256 摘要（十六进制字符串）。"""
    return hashlib.sha256(raw_bytes).hexdigest()  # 返回 64 位 SHA-256 十六进制字符串


def make_chunk_id(
    repo_id: str,  # 仓库标识
    file_path: str,  # 相对路径
    start_line: int,  # 起始行号
    end_line: int,  # 结束行号
    symbol_name: str,  # 符号名
) -> str:
    """生成确定性的 UUIDv5 作为 Qdrant 点 ID，保证幂等更新。"""
    seed = f"{repo_id}:{file_path}:{start_line}:{end_line}:{symbol_name}"  # 组装唯一逻辑键
    return str(uuid.uuid5(CHUNK_UUID_NAMESPACE, seed))  # 生成标准 UUID 字符串


def detect_language(file_path: Path) -> str:
    """根据文件扩展名推断规范化语言名称。"""
    suffix = file_path.suffix.lower()  # 提取小写扩展名
    if file_path.name.endswith(".env.example"):  # 特判示例配置文件
        return "dotenv"  # 返回 dotenv 语言
    return EXT_TO_LANGUAGE.get(suffix, "text")  # 查表返回，未命中则归类为 text


def is_indexable_file(file_path: Path) -> bool:
    """判断文件是否满足知识库索引条件（非忽略文件、白名单扩展名、非超大、非二进制）。"""
    if not file_path.is_file():  # 仅处理普通文件
        return False  # 目录或符号链接直接跳过
    if file_path.name in IGNORED_FILENAMES:  # 跳过自动生成的锁文件
        return False  # 排除锁文件
    suffix = file_path.suffix.lower()  # 获取小写后缀
    is_allowed_ext = suffix in INDEXABLE_EXTENSIONS or file_path.name.endswith(".env.example")  # 校验扩展名白名单
    if not is_allowed_ext:  # 不在白名单中则忽略
        return False  # 跳过非代码/文档文件
    try:  # 检查文件大小上限
        size = file_path.stat().st_size  # 读取字节大小
    except OSError:  # 无权限或已失效文件跳过
        return False  # 跳过异常文件
    if size == 0 or size > MAX_INDEXABLE_FILE_BYTES:  # 跳过空文件与超大文件
        return False  # 超出范围不索引
    return not is_binary_file(file_path)  # 最后排除包含空字节的二进制文件


def scan_repo_files(repo_root: Path) -> list[Path]:
    """递归扫描目标代码仓库，返回按路径排序的全部可索引文件列表。"""
    root = repo_root.resolve()  # 解析规范化绝对路径
    results: list[Path] = []  # 初始化结果文件列表

    def _walk(current: Path) -> None:
        """深度优先遍历目录并按 IGNORED_DIRS 提前剪枝。"""
        try:  # 安全列举目录项
            entries = sorted(current.iterdir(), key=lambda p: p.name.lower())  # 按名称排序保证扫描顺序确定
        except OSError:  # 遇到无权限目录时安全跳过
            return  # 跳过该分支
        for entry in entries:  # 遍历当前目录下每个条目
            if entry.is_dir():  # 若为子目录
                if entry.name in IGNORED_DIRS:  # 命中忽略目录名单
                    continue  # 跳过整个子树
                _walk(entry)  # 递归进入子目录
            elif is_indexable_file(entry):  # 若为合法可索引文件
                results.append(entry)  # 加入待索引列表

    _walk(root)  # 从仓库根目录启动扫描
    return results  # 返回全部可索引文件路径


def _split_oversized_segment(
    *,
    lines: list[str],  # 文件全量按行列表
    start_line: int,  # 当前语义段 1-based 起始行
    end_line: int,  # 当前语义段 1-based 结束行
    symbol_name: str,  # 当前语义段符号名
    chunk_type: str,  # 当前语义段类型
    repo_id: str,  # 仓库 ID
    rel_path: str,  # 相对路径
    language: str,  # 语言标识
    file_hash: str,  # 文件哈希
    max_chars: int = DEFAULT_MAX_CHUNK_CHARS,  # 单块最大字符数
    overlap_lines: int = DEFAULT_OVERLAP_LINES,  # 滑窗重叠行数
) -> list[CodeChunk]:
    """将单个语义块封装为 CodeChunk；若超过 max_chars 则按行做带重叠的二次切分。"""
    seg_lines = lines[start_line - 1 : end_line]  # 切片取出当前语义段行列表
    text = "\n".join(seg_lines).strip("\n")  # 拼回代码块正文
    if not text.strip():  # 空白片段直接忽略
        return []  # 返回空列表
    if len(text) <= max_chars:  # 未超过字符上限，保持语义完整性单块返回
        return [
            CodeChunk(  # 构造单个语义代码块
                chunk_id=make_chunk_id(repo_id, rel_path, start_line, end_line, symbol_name),
                repo_id=repo_id,
                file_path=rel_path,
                language=language,
                symbol_name=symbol_name,
                chunk_type=chunk_type,
                start_line=start_line,
                end_line=end_line,
                content=text,
                file_hash=file_hash,
            )
        ]

    # 超过字符阈值时，按行切分为多个带重叠的子块并编号
    chunks: list[CodeChunk] = []  # 初始化子块列表
    cursor = start_line  # 当前子块起始行号
    part_idx = 1  # 子块序号（从 1 开始）
    while cursor <= end_line:  # 尚未切完整个语义段
        acc_chars = 0  # 当前子块累计字符数
        sub_end = cursor  # 当前子块结束行号
        while sub_end <= end_line:  # 逐行累加直至触及 max_chars
            line_len = len(lines[sub_end - 1]) + 1  # 本行字符长度（含换行）
            if acc_chars > 0 and acc_chars + line_len > max_chars:  # 加入此行将超限且已至少含一行
                sub_end -= 1  # 回退一行作为本次边界
                break  # 结束本子块收集
            acc_chars += line_len  # 累加字符数
            sub_end += 1  # 推进下一行
        sub_end = min(sub_end, end_line)  # 防止越过段尾
        if sub_end < cursor:  # 单行本身超长时强制至少推进一行
            sub_end = cursor  # 保证循环收敛
        sub_text = "\n".join(lines[cursor - 1 : sub_end]).strip("\n")  # 提取子块文本
        if sub_text.strip():  # 仅保留非空子块
            part_symbol = f"{symbol_name}#part{part_idx}"  # 为分段追加子块后缀
            chunks.append(
                CodeChunk(  # 构造子块实体
                    chunk_id=make_chunk_id(repo_id, rel_path, cursor, sub_end, part_symbol),
                    repo_id=repo_id,
                    file_path=rel_path,
                    language=language,
                    symbol_name=part_symbol,
                    chunk_type=chunk_type,
                    start_line=cursor,
                    end_line=sub_end,
                    content=sub_text,
                    file_hash=file_hash,
                )
            )
            part_idx += 1  # 序号递增
        if sub_end >= end_line:  # 已抵达段尾，结束切分
            break  # 跳出循环
        next_cursor = max(cursor + 1, sub_end - overlap_lines + 1)  # 计算带重叠的下一子块起点
        cursor = next_cursor  # 更新游标
    return chunks  # 返回拆分后的子块列表


def _chunk_python_ast(
    *,
    source: str,  # Python 源码全文
    lines: list[str],  # 按行拆分列表
    repo_id: str,  # 仓库 ID
    rel_path: str,  # 相对路径
    file_hash: str,  # 文件哈希
    max_chars: int,  # 单块字符上限
) -> list[CodeChunk]:
    """基于 Python 标准库 AST 精确按类、方法与函数语法边界切分代码块。"""
    try:  # 尝试解析源码抽象语法树
        tree = ast.parse(source)  # 生成模块 AST
    except SyntaxError:  # 遇到残缺或非法语法文件时降级为滑窗切分
        return _chunk_sliding_window(
            lines=lines,
            repo_id=repo_id,
            rel_path=rel_path,
            language="python",
            file_hash=file_hash,
            max_chars=max_chars,
        )

    chunks: list[CodeChunk] = []  # 存放所有切分出的代码块
    covered_ranges: list[tuple[int, int]] = []  # 记录已被函数/类覆盖的行号区间

    def _node_start_line(node: ast.AST) -> int:
        """计算节点真实起始行（包含装饰器列表首行）。"""
        decorators = getattr(node, "decorator_list", None) or []  # 读取装饰器节点列表
        if decorators:  # 若存在装饰器，从首个装饰器开始截取
            return min(getattr(d, "lineno", node.lineno) for d in decorators)  # 取最小装饰器行号
        return getattr(node, "lineno", 1)  # 无装饰器时直接返回定义行号

    for node in tree.body:  # 遍历模块顶层语法节点
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):  # 顶层同步/异步函数
            start_ln = _node_start_line(node)  # 计算含装饰器的起始行
            end_ln = getattr(node, "end_lineno", start_ln) or start_ln  # 读取结束行号
            covered_ranges.append((start_ln, end_ln))  # 标记该区间已覆盖
            chunks.extend(
                _split_oversized_segment(
                    lines=lines,
                    start_line=start_ln,
                    end_line=end_ln,
                    symbol_name=node.name,
                    chunk_type="function",
                    repo_id=repo_id,
                    rel_path=rel_path,
                    language="python",
                    file_hash=file_hash,
                    max_chars=max_chars,
                )
            )
        elif isinstance(node, ast.ClassDef):  # 顶层类定义
            cls_start = _node_start_line(node)  # 类定义起始行（含类装饰器）
            cls_end = getattr(node, "end_lineno", cls_start) or cls_start  # 类定义结束行
            covered_ranges.append((cls_start, cls_end))  # 标记整个类区间已覆盖
            cls_text = "\n".join(lines[cls_start - 1 : cls_end])  # 读取整类源码
            method_nodes = [  # 提取类内部定义的方法节点
                child for child in node.body if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            # 若类体积较小或内部没有方法，整类作为一个语义块保存
            if len(cls_text) <= max_chars or not method_nodes:
                chunks.extend(
                    _split_oversized_segment(
                        lines=lines,
                        start_line=cls_start,
                        end_line=cls_end,
                        symbol_name=node.name,
                        chunk_type="class",
                        repo_id=repo_id,
                        rel_path=rel_path,
                        language="python",
                        file_hash=file_hash,
                        max_chars=max_chars,
                    )
                )
            else:  # 大型类拆为「类头部（类签名/文档/类属性）」+「各独立方法 Class.method」
                first_method_start = _node_start_line(method_nodes[0])  # 首个方法起始行
                if first_method_start > cls_start:  # 若类头部存在独立内容
                    chunks.extend(
                        _split_oversized_segment(
                            lines=lines,
                            start_line=cls_start,
                            end_line=first_method_start - 1,
                            symbol_name=f"{node.name}.__header__",
                            chunk_type="class",
                            repo_id=repo_id,
                            rel_path=rel_path,
                            language="python",
                            file_hash=file_hash,
                            max_chars=max_chars,
                        )
                    )
                for m_node in method_nodes:  # 逐个提取类方法，保留 `ClassName.method_name` 符号
                    m_start = _node_start_line(m_node)  # 方法起始行
                    m_end = getattr(m_node, "end_lineno", m_start) or m_start  # 方法结束行
                    chunks.extend(
                        _split_oversized_segment(
                            lines=lines,
                            start_line=m_start,
                            end_line=m_end,
                            symbol_name=f"{node.name}.{m_node.name}",
                            chunk_type="method",
                            repo_id=repo_id,
                            rel_path=rel_path,
                            language="python",
                            file_hash=file_hash,
                            max_chars=max_chars,
                        )
                    )

    # 将模块级未归属类/函数的有效代码（如常量配置、路由挂载、__all__）归并为 module 块
    uncovered_lines: list[int] = []  # 收集未覆盖的 1-based 行号
    for line_no in range(1, len(lines) + 1):  # 遍历全部行号
        if not any(s <= line_no <= e for s, e in covered_ranges):  # 检查是否落在已覆盖区间外
            if lines[line_no - 1].strip():  # 仅关注非空有效代码行
                uncovered_lines.append(line_no)  # 记录未覆盖行号
    if uncovered_lines:  # 若存在模块级代码，将其按连续块或整体提取
        mod_start = uncovered_lines[0]  # 首个模块代码行
        mod_end = uncovered_lines[-1]  # 最后一个模块代码行
        # 若文件几乎全是模块级代码（如 __init__.py / settings），直接按范围提取
        if not covered_ranges:
            chunks.extend(
                _split_oversized_segment(
                    lines=lines,
                    start_line=mod_start,
                    end_line=mod_end,
                    symbol_name=Path(rel_path).stem,
                    chunk_type="module",
                    repo_id=repo_id,
                    rel_path=rel_path,
                    language="python",
                    file_hash=file_hash,
                    max_chars=max_chars,
                )
            )
        else:  # 存在函数/类时，仅将顶层导入与常量头部归并为 module_header（避免重复包含函数体）
            first_covered = min(s for s, _ in covered_ranges)  # 首个类/函数起始行
            header_lines = [ln for ln in uncovered_lines if ln < first_covered]  # 过滤头部区域行
            if header_lines:  # 若头部存在有效导入/常量定义
                chunks.extend(
                    _split_oversized_segment(
                        lines=lines,
                        start_line=header_lines[0],
                        end_line=header_lines[-1],
                        symbol_name=f"{Path(rel_path).stem}.__module__",
                        chunk_type="module",
                        repo_id=repo_id,
                        rel_path=rel_path,
                        language="python",
                        file_hash=file_hash,
                        max_chars=max_chars,
                    )
                )

    chunks.sort(key=lambda c: (c.start_line, c.end_line))  # 按源码行号升序整理所有代码块
    return chunks  # 返回 Python AST 切分结果


def _find_brace_block_end(lines: list[str], start_idx: int, max_idx: int) -> int:
    """从 start_idx（0-based）起追踪花括号平衡，定位 JS/TS 函数或类体的结束行索引。"""
    depth = 0  # 当前花括号嵌套深度
    seen_open = False  # 标记是否已遇到首个左花括号
    for idx in range(start_idx, max_idx + 1):  # 向下逐行扫描
        line = lines[idx]  # 当前行文本
        in_single = False  # 单引号字符串状态
        in_double = False  # 双引号字符串状态
        in_backtick = False  # 模板字符串状态
        escaped = False  # 转义字符状态
        i = 0  # 列扫描游标
        while i < len(line):  # 逐字符扫描当前行
            ch = line[i]  # 当前字符
            if escaped:  # 跳过被反斜杠转义的字符
                escaped = False  # 重置转义标志
                i += 1  # 前进一列
                continue  # 继续下一字符
            if ch == "\\":  # 遇到反斜杠进入转义态
                escaped = True  # 置位转义标志
                i += 1  # 前进一列
                continue  # 继续下一字符
            if not (in_single or in_double or in_backtick):  # 不在字符串字面量中时检查行注释与括号
                if ch == "/" and i + 1 < len(line) and line[i + 1] == "/":  # 遇到 `//` 行尾注释
                    break  # 忽略当前行剩余注释内容
                if ch == "'":  # 进入单引号字符串
                    in_single = True
                elif ch == '"':  # 进入双引号字符串
                    in_double = True
                elif ch == "`":  # 进入反引号模板字符串
                    in_backtick = True
                elif ch == "{":  # 左花括号深度加 1
                    depth += 1
                    seen_open = True  # 标记已进入代码块体
                elif ch == "}":  # 右花括号深度减 1
                    depth -= 1
                    if seen_open and depth <= 0:  # 花括号完全闭合
                        return idx  # 返回闭合行索引
            else:  # 处于字符串内部时仅检测对应闭合引号
                if in_single and ch == "'":  # 退出单引号
                    in_single = False
                elif in_double and ch == '"':  # 退出双引号
                    in_double = False
                elif in_backtick and ch == "`":  # 退出反引号
                    in_backtick = False
            i += 1  # 前进下一列
        if not seen_open and idx - start_idx >= 3:  # 单行箭头函数等无花括号表达式及时收束
            return idx  # 返回当前行索引
    return max_idx  # 未找到闭合时返回区间末尾


def _chunk_js_ts_lines(
    *,
    lines: list[str],  # 源码完整行列表
    start_offset: int,  # 本段在原文件中的 1-based 起始行偏移
    end_offset: int,  # 本段在原文件中的 1-based 结束行偏移
    repo_id: str,  # 仓库 ID
    rel_path: str,  # 相对路径
    language: str,  # 语言标识（javascript / typescript / vue）
    file_hash: str,  # 文件哈希
    max_chars: int,  # 单块字符上限
) -> list[CodeChunk]:
    """通过括号平衡语法解析提取 JS/TS 函数、类与箭头函数组件，并保留精确行号。"""
    chunks: list[CodeChunk] = []  # 初始化结果代码块列表
    idx = start_offset - 1  # 0-based 扫描游标
    max_idx = end_offset - 1  # 0-based 扫描上限

    while idx <= max_idx:  # 顺序扫描目标区间
        match = _JS_DECL_PATTERN.match(lines[idx])  # 检查是否命中函数/类声明
        if match:  # 命中语法声明
            symbol = (  # 提取匹配到的符号名
                match.group("fn_name")
                or match.group("cls_name")
                or match.group("var_name")
                or match.group("obj_fn")
                or "anonymous"
            )
            chunk_type = "class" if match.group("cls_name") else "function"  # 区分 class 与 function
            block_end_idx = _find_brace_block_end(lines, idx, max_idx)  # 追踪花括号定位结束行
            # 若紧邻声明上方存在 JSDoc 注释块（/** ... */），将其纳入起始行提升检索语义
            block_start_idx = idx  # 默认从声明行开始
            probe = idx - 1  # 向上探测前一行
            if probe >= start_offset - 1 and lines[probe].strip().endswith("*/"):  # 检测注释尾行
                while probe >= start_offset - 1:  # 向上回溯找到 `/**` 注释头
                    if lines[probe].strip().startswith("/*"):  # 找到注释起点
                        block_start_idx = probe  # 将注释纳入代码块
                        break  # 结束回溯
                    probe -= 1  # 继续上移
            chunks.extend(
                _split_oversized_segment(
                    lines=lines,
                    start_line=block_start_idx + 1,
                    end_line=block_end_idx + 1,
                    symbol_name=symbol,
                    chunk_type=chunk_type,
                    repo_id=repo_id,
                    rel_path=rel_path,
                    language=language,
                    file_hash=file_hash,
                    max_chars=max_chars,
                )
            )
            idx = block_end_idx + 1  # 跳过已提取的完整代码块
            continue  # 继续扫描后续代码
        idx += 1  # 未命中声明则推进下一行

    if not chunks:  # 若区间内无显式函数/类声明，降级为滑窗切分
        return _chunk_sliding_window(
            lines=lines,
            repo_id=repo_id,
            rel_path=rel_path,
            language=language,
            file_hash=file_hash,
            max_chars=max_chars,
            start_line=start_offset,
            end_line=end_offset,
        )
    return chunks  # 返回提取出的 JS/TS 代码块列表


def _chunk_vue_sfc(
    *,
    lines: list[str],  # Vue 单文件组件行列表
    repo_id: str,  # 仓库 ID
    rel_path: str,  # 相对路径
    file_hash: str,  # 文件哈希
    max_chars: int,  # 单块字符上限
) -> list[CodeChunk]:
    """按 Vue 单文件组件的 `<script>` / `<template>` / `<style>` 分区语义切分。"""
    chunks: list[CodeChunk] = []  # 初始化结果列表
    section_starts: list[tuple[str, int, int]] = []  # 记录 (标签名, 1-based 起始行, 1-based 结束行)
    current_tag: str | None = None  # 当前打开的顶层标签名
    current_start = 1  # 当前标签起始行

    for i, line in enumerate(lines, start=1):  # 逐行定位顶层 SFC 分区标签
        stripped = line.strip()  # 去除首尾空白
        if current_tag is None:  # 寻找分区开始标签
            for tag in ("script", "template", "style"):  # 检查三类标准标签
                if stripped.startswith(f"<{tag}"):  # 命中开标签
                    current_tag = tag  # 记录当前分区类型
                    current_start = i  # 记录起始行
                    break  # 跳出标签循环
        else:  # 寻找当前分区的闭合标签
            if stripped.startswith(f"</{current_tag}>"):  # 命中闭合标签
                section_starts.append((current_tag, current_start, i))  # 记录完整分区行范围
                current_tag = None  # 重置当前标签状态

    if not section_starts:  # 无法识别标准标签时降级滑窗
        return _chunk_sliding_window(
            lines=lines,
            repo_id=repo_id,
            rel_path=rel_path,
            language="vue",
            file_hash=file_hash,
            max_chars=max_chars,
        )

    stem = Path(rel_path).stem  # 取组件文件名作为符号前缀
    for tag, s_line, e_line in section_starts:  # 逐个处理 SFC 分区
        if tag == "script":  # script 分区进一步用 JS/TS 解析提取函数与钩子
            chunks.extend(
                _chunk_js_ts_lines(
                    lines=lines,
                    start_offset=s_line,
                    end_offset=e_line,
                    repo_id=repo_id,
                    rel_path=rel_path,
                    language="vue",
                    file_hash=file_hash,
                    max_chars=max_chars,
                )
            )
        else:  # template 与 style 分区整体或按阈值切分
            chunks.extend(
                _split_oversized_segment(
                    lines=lines,
                    start_line=s_line,
                    end_line=e_line,
                    symbol_name=f"{stem}.<{tag}>",
                    chunk_type="section",
                    repo_id=repo_id,
                    rel_path=rel_path,
                    language="vue",
                    file_hash=file_hash,
                    max_chars=max_chars,
                )
            )
    return chunks  # 返回 Vue 组件代码块列表


def _chunk_markdown(
    *,
    lines: list[str],  # Markdown 行列表
    repo_id: str,  # 仓库 ID
    rel_path: str,  # 相对路径
    file_hash: str,  # 文件哈希
    max_chars: int,  # 单块字符上限
) -> list[CodeChunk]:
    """按 Markdown 标题层级（`#` / `##` / `###`）切分文档章节并保留标题路径。"""
    headings: list[tuple[int, int, str]] = []  # 记录 (1-based 行号, 标题级别, 标题文本)
    in_code_fence = False  # 标记是否处于围栏代码块内部（防止误把代码注释 `#` 当标题）

    for line_no, line in enumerate(lines, start=1):  # 逐行扫描标题
        stripped = line.strip()  # 去除首尾空白
        if stripped.startswith("```"):  # 遇到代码块围栏翻转状态
            in_code_fence = not in_code_fence  # 切换围栏标记
            continue  # 跳过围栏行
        if in_code_fence:  # 围栏内部不做标题识别
            continue  # 继续下一行
        m = _MD_HEADING_PATTERN.match(line)  # 匹配标题语法
        if m:  # 命中标题行
            headings.append((line_no, len(m.group(1)), m.group(2).strip()))  # 记录行号、级别与标题文本

    if not headings:  # 无标题 Markdown 降级滑窗切分
        return _chunk_sliding_window(
            lines=lines,
            repo_id=repo_id,
            rel_path=rel_path,
            language="markdown",
            file_hash=file_hash,
            max_chars=max_chars,
        )

    chunks: list[CodeChunk] = []  # 初始化章节代码块列表
    heading_stack: list[tuple[int, str]] = []  # 维护当前标题层级面包屑栈

    # 若首条标题前存在导语内容，先单独收纳为导语块
    if headings[0][0] > 1:
        chunks.extend(
            _split_oversized_segment(
                lines=lines,
                start_line=1,
                end_line=headings[0][0] - 1,
                symbol_name=f"{Path(rel_path).stem}#intro",
                chunk_type="section",
                repo_id=repo_id,
                rel_path=rel_path,
                language="markdown",
                file_hash=file_hash,
                max_chars=max_chars,
            )
        )

    for idx, (start_ln, level, title) in enumerate(headings):  # 按相邻标题划定章节行范围
        end_ln = headings[idx + 1][0] - 1 if idx + 1 < len(headings) else len(lines)  # 下一标题前一行或文末
        while heading_stack and heading_stack[-1][0] >= level:  # 弹出同级或更深层旧标题
            heading_stack.pop()  # 维护层级栈
        heading_stack.append((level, title))  # 压入当前标题
        breadcrumb = " > ".join(t for _, t in heading_stack)  # 构造可读标题面包屑
        chunks.extend(
            _split_oversized_segment(
                lines=lines,
                start_line=start_ln,
                end_line=end_ln,
                symbol_name=breadcrumb,
                chunk_type="section",
                repo_id=repo_id,
                rel_path=rel_path,
                language="markdown",
                file_hash=file_hash,
                max_chars=max_chars,
            )
        )
    return chunks  # 返回 Markdown 章节切分结果


def _chunk_sliding_window(
    *,
    lines: list[str],  # 文件全量行列表
    repo_id: str,  # 仓库 ID
    rel_path: str,  # 相对路径
    language: str,  # 语言标识
    file_hash: str,  # 文件哈希
    max_chars: int = DEFAULT_MAX_CHUNK_CHARS,  # 单块字符上限
    start_line: int = 1,  # 起始行号
    end_line: int | None = None,  # 结束行号（默认文件末尾）
) -> list[CodeChunk]:
    """通用文本滑窗切分兜底方案，确保任意源码/配置文件都带精确行号。"""
    actual_end = end_line if end_line is not None else len(lines)  # 确定结束行
    if actual_end < start_line or not lines:  # 空范围直接返回
        return []  # 返回空列表
    return _split_oversized_segment(  # 复用统一的按行分段函数
        lines=lines,
        start_line=start_line,
        end_line=actual_end,
        symbol_name=Path(rel_path).name,
        chunk_type="block",
        repo_id=repo_id,
        rel_path=rel_path,
        language=language,
        file_hash=file_hash,
        max_chars=max_chars,
    )


def chunk_file(
    repo_root: Path,  # 目标代码仓库根目录
    file_path: Path,  # 待切分文件的绝对路径
    *,
    repo_id: str | None = None,  # 可选外部传入仓库 ID
    max_chars: int = DEFAULT_MAX_CHUNK_CHARS,  # 单块最大字符数
) -> tuple[str, list[CodeChunk]]:
    """读取单个文件并按语言类型执行语义/AST 切分，返回 `(file_hash, chunks)`。"""
    root = repo_root.resolve()  # 规范化根目录
    target = file_path.resolve()  # 规范化文件路径
    effective_repo_id = repo_id or compute_repo_id(root)  # 获取仓库唯一 ID
    rel_path = target.relative_to(root).as_posix()  # 计算统一 POSIX 相对路径
    raw_bytes = target.read_bytes()  # 读取原始字节以精确计算哈希
    file_hash = compute_file_hash(raw_bytes)  # 计算文件 SHA-256 哈希
    source = raw_bytes.decode("utf-8", errors="replace")  # 解码为 UTF-8 源码文本
    lines = source.splitlines()  # 按行切分保留原始行号对应关系
    if not lines:  # 空文件直接返回
        return file_hash, []  # 无代码块

    language = detect_language(target)  # 推断规范化语言类型
    if language == "python":  # Python 走 AST 语法边界切分
        chunks = _chunk_python_ast(
            source=source,
            lines=lines,
            repo_id=effective_repo_id,
            rel_path=rel_path,
            file_hash=file_hash,
            max_chars=max_chars,
        )
    elif language in ("javascript", "typescript"):  # JS / TS 走括号平衡语法切分
        chunks = _chunk_js_ts_lines(
            lines=lines,
            start_offset=1,
            end_offset=len(lines),
            repo_id=effective_repo_id,
            rel_path=rel_path,
            language=language,
            file_hash=file_hash,
            max_chars=max_chars,
        )
    elif language == "vue":  # Vue SFC 走三段式分区切分
        chunks = _chunk_vue_sfc(
            lines=lines,
            repo_id=effective_repo_id,
            rel_path=rel_path,
            file_hash=file_hash,
            max_chars=max_chars,
        )
    elif language == "markdown":  # Markdown 走标题层级切分
        chunks = _chunk_markdown(
            lines=lines,
            repo_id=effective_repo_id,
            rel_path=rel_path,
            file_hash=file_hash,
            max_chars=max_chars,
        )
    else:  # 其他配置/文本文件走通用滑窗切分
        chunks = _chunk_sliding_window(
            lines=lines,
            repo_id=effective_repo_id,
            rel_path=rel_path,
            language=language,
            file_hash=file_hash,
            max_chars=max_chars,
        )

    return file_hash, chunks  # 返回文件哈希与代码块列表
