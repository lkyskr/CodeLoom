"""M4 长期记忆与 MCP 管理接口的数据模型定义模块。"""

from typing import Any  # 导入通用类型注解
from pydantic import BaseModel, Field  # 导入 Pydantic 数据模型基类与字段描述


class CreateMemoryRequest(BaseModel):
    """手动新增或更新项目长期记忆（POST /api/memories）的入参模型。"""

    repo_path: str | None = Field(default=None, description="目标仓库路径（留空使用默认仓库）")  # 仓库路径
    category: str = Field(default="convention", description="记忆类别：test_command / convention / bugfix_lesson / architecture")  # 类别
    title: str = Field(..., min_length=1, max_length=180, description="记忆标题")  # 标题
    content: str = Field(..., min_length=1, description="详细记忆正文")  # 正文


class MemoryItemResponse(BaseModel):
    """单条项目长期记忆响应模型。"""

    id: str  # 主键 ID
    repo_id: str  # 仓库短 ID
    repo_path: str  # 仓库路径
    category: str  # 类别
    title: str  # 标题
    content: str  # 正文
    source_session_id: str = ""  # 来源会话
    hit_count: int = 0  # 召回命中次数
    created_at: str = ""  # 创建时间 ISO
    updated_at: str = ""  # 更新时间 ISO


class ConnectMCPRequest(BaseModel):
    """动态挂载外部 stdio MCP Server（POST /api/mcp/connect）的入参模型。"""

    name: str = Field(..., min_length=1, max_length=64, description="MCP 服务逻辑名称（如 demo / github / sqlite）")  # 服务名
    command: str = Field(default="", description="启动命令（use_demo=true 时可留空）")  # 启动命令
    args: list[str] = Field(default_factory=list, description="命令行参数列表")  # 参数列表
    env: dict[str, str] = Field(default_factory=dict, description="可选附加环境变量")  # 环境变量
    cwd: str | None = Field(default=None, description="可选工作目录")  # 工作目录
    use_demo: bool = Field(default=False, description="是否一键连接内置标准示例 MCP Server（demo_mcp_server.py）")  # 演示模式开关


class MCPServerResponse(BaseModel):
    """已连接 MCP Server 状态与动态挂载工具清单响应模型。"""

    name: str  # 服务名称
    command: str  # 启动命令
    args: list[str]  # 命令参数
    server_info: dict[str, Any] = Field(default_factory=dict)  # 握手元信息
    tools: list[str] = Field(default_factory=list)  # 已挂载到 ToolRegistry 的工具名列表
