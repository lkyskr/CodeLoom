"""Agent 工具体系包入口：统一导出工具注册表、上下文及默认工具组装函数。"""

from backend.tools.fs_tools import register_fs_tools  # 导入文件系统读写工具注册函数
from backend.tools.git_tools import register_git_tools  # 导入 Git 只读工具注册函数
from backend.tools.plan_tool import register_plan_tools  # 导入 M3 动态步骤规划工具注册函数
from backend.tools.registry import ToolContext, ToolRegistry, ToolSpec  # 导入核心注册表类型
from backend.tools.shell_tool import register_shell_tools  # 导入 M3 受控终端执行工具注册函数


def build_default_registry() -> ToolRegistry:
    """构建并返回一个已注册 M1~M3 全部核心工具的 ToolRegistry 实例。"""
    registry = ToolRegistry()  # 创建空工具注册表
    register_fs_tools(registry)  # 注册 list_dir、read_file、grep_search、edit_file（需审批）
    register_git_tools(registry)  # 注册 git_log、git_diff
    register_shell_tools(registry)  # 注册 run_shell（需审批）
    register_plan_tools(registry)  # 注册 update_plan（动态步骤规划）
    return registry  # 返回组装完成的注册表


# 声明本包对外暴露的公共符号列表
__all__ = ["ToolContext", "ToolRegistry", "ToolSpec", "build_default_registry"]
