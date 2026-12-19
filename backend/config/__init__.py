"""配置包入口：统一对外导出全局配置类、配置单例与项目根目录常量。"""

from backend.config.settings import PROJECT_ROOT, Settings, settings  # 导入核心配置对象

# 声明本包对外暴露的公共符号列表
__all__ = ["PROJECT_ROOT", "Settings", "settings"]
