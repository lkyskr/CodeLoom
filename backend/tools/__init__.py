"""Agent 工具体系包入口：统一导出工具注册表、上下文及默认工具组装函数。"""

from backend.tools.fs_tools import register_fs_tools  # 导入文件系统只读工具注册函数
from backend.tools.git_tools import register_git_tools  # 导入 Git 只读工具注册函数
from backend.tools.registry import ToolContext, ToolRegistry, ToolSpec  # 导入核心注册表类型


def build_default_registry() -> ToolRegistry:
    """构建并返回一个已注册 M1 全部只读代码工具的 ToolRegistry 实例。"""
    registry = ToolRegistry()  # 创建空工具注册表
    register_fs_tools(registry)  # 注册 list_dir、read_file、grep_search
    register_git_tools(registry)  # 注册 git_log
    return registry  # 返回组装完成的注册表


# 声明本包对外暴露的公共符号列表
__all__ = ["ToolContext", "ToolRegistry", "ToolSpec", "build_default_registry"]
