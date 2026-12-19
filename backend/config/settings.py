"""全局配置管理模块：基于 pydantic-settings 自动加载项目根目录的 .env 配置。"""

from pathlib import Path  # 导入 Path 类，用于跨平台拼接和解析文件路径
from pydantic_settings import BaseSettings, SettingsConfigDict  # 导入配置基类与配置字典

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent  # 计算项目根目录绝对路径（backend/config 的上两级目录）


class Settings(BaseSettings):
    """应用全局配置类，所有配置项均可通过 .env 或系统环境变量覆盖。"""

    # 配置 pydantic-settings：指定 .env 文件位置、编码并忽略未声明的多余环境变量
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",  # 指定环境变量文件路径
        env_file_encoding="utf-8",  # 指定文件编码为 UTF-8
        extra="ignore",  # 忽略 .env 中未在类里定义的额外键
    )

    # ===== 大模型接口配置（兼容 OpenAI / DeepSeek / 通义千问 / Ollama 等） =====
    llm_api_key: str = ""  # 大模型 API 密钥，默认为空
    llm_base_url: str = "https://api.deepseek.com/v1"  # OpenAI 兼容接口的基础地址
    llm_model: str = "deepseek-chat"  # 默认使用的对话模型名称
    llm_temperature: float = 0.2  # 采样温度，越低回答越稳定、适合代码分析

    # ===== Agent 核心运行参数 =====
    default_repo_path: str = "."  # 默认分析的目标代码仓库路径（相对项目根目录或绝对路径）
    max_agent_steps: int = 25  # 单次对话允许的最大 ReAct 推理步数上限（配合优雅收敛与重复拦截防死循环）
    max_tool_output_chars: int = 8000  # 单次工具输出允许的最大字符数，超出将做首尾截断

    # ===== 企业级关系型数据库配置（SQLAlchemy 2.0，无缝兼容 MySQL / PostgreSQL / SQLite） =====
    database_url: str = f"sqlite:///{(PROJECT_ROOT / 'data' / 'app.db').as_posix()}"  # 默认连接串，可在 .env 配 MySQL 或 PG
    db_pool_size: int = 10  # 连接池常驻连接数（MySQL/PostgreSQL 生效）
    db_max_overflow: int = 20  # 高峰期允许额外创建的溢出连接数
    db_pool_recycle: int = 3600  # 连接回收周期（秒），防止 MySQL 8 小时空闲断连
    db_echo: bool = False  # 是否在控制台打印底层 SQL 日志（调试排查时可开启）

    # ===== 向量数据库与知识库检索配置（M2 Agentic RAG 使用） =====
    qdrant_url: str = "http://127.0.0.1:6333"  # 本地独立 Qdrant 服务端 HTTP 地址
    qdrant_collection: str = "codeloom_codebase"  # Qdrant 默认代码知识库集合名称
    embedding_provider: str = "auto"  # 向量化模式：auto（有独立 Key 走远程否则本地）/ local / openai
    embedding_api_key: str = ""  # Embedding 接口密钥（留空且 provider=openai 时回退使用 llm_api_key）
    embedding_base_url: str = ""  # Embedding 接口地址（留空时回退使用 llm_base_url）
    embedding_model: str = "text-embedding-3-small"  # 远程 Embedding 模型名称
    embedding_batch_size: int = 32  # 单次批量向量化文本条数上限
    rerank_enabled: bool = True  # 是否启用精排阶段（Rerank）
    rerank_api_url: str = ""  # 可选外部 Rerank HTTP 接口（如 SiliconFlow / Jina / Cohere）
    rerank_api_key: str = ""  # 可选外部 Rerank 接口密钥
    rerank_model: str = ""  # 可选外部 Rerank 模型名称

    # ===== 上下文工程与 M4 长期记忆 / MCP 配置 =====
    context_max_tokens: int = 32000  # 单次请求消息列表估算 Token 上限，超出自动触发历史压缩（Compaction）
    context_keep_recent_messages: int = 8  # 触发压缩时完整保留的最新消息条数（自动对齐至非 tool 边界）
    context_tool_preview_chars: int = 500  # 历史摘要中保留单条工具观察片段的最大字符数
    long_term_memory_enabled: bool = True  # 是否启用跨会话项目长期记忆自动召回与提炼
    mcp_servers_json: str = "[]"  # 可选启动时预配置的 MCP Server JSON 数组（支持运行时通过 API 动态挂载）

    @property
    def is_llm_configured(self) -> bool:
        """判断用户是否已经填入了真实有效的 LLM API Key。"""
        key = self.llm_api_key.strip()  # 去除首尾空白字符后的密钥文本
        return bool(key) and key != "your_api_key_here"  # 非空且不是示例占位符即视为已配置

    def resolve_repo_path(self, repo_path: str | None = None) -> Path:
        """将传入的仓库路径解析为规范化的绝对路径。"""
        raw = (repo_path or self.default_repo_path or ".").strip()  # 优先使用请求路径，其次使用默认配置
        target_path = Path(raw)  # 将字符串转换为 Path 对象
        if not target_path.is_absolute():  # 如果是相对路径
            target_path = (PROJECT_ROOT / target_path).resolve()  # 基于项目根目录拼接并解析为绝对路径
        else:  # 如果是绝对路径
            target_path = target_path.resolve()  # 直接规范化解析（消除 .. 和符号链接）
        return target_path  # 返回最终的绝对 Path 对象


settings = Settings()  # 实例化全局唯一配置单例，供后端各模块直接导入使用
