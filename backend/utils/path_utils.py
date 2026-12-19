"""路径安全校验与文件属性检测工具模块。"""

from __future__ import annotations  # 启用延迟类型注解解析

from pathlib import Path  # 导入 Path 类处理跨平台文件路径

# 扫描代码仓库时默认忽略的噪声目录集合（供文件系统工具与 M2 知识库索引复用）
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
    """将传入路径解析为目标仓库内部的绝对路径，拦截 `../` 路径穿越越权访问。"""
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


def is_binary_file(file_path: Path) -> bool:
    """通过检查文件前 1024 字节是否含空字节（NUL）判断是否为二进制文件。"""
    try:  # 尝试以二进制只读方式打开文件
        with file_path.open("rb") as f:  # 打开文件句柄
            chunk = f.read(1024)  # 仅读取文件头部 1KB 样本
        return b"\x00" in chunk  # 包含空字节通常判定为二进制文件
    except OSError:  # 读取失败（权限或句柄异常）时保守视为不可读
        return True  # 返回 True 跳过该文件
