"""FastAPI 后端应用入口模块：负责应用装配、数据库初始化、优雅生命周期管理与路由挂载。"""

from __future__ import annotations  # 启用延迟类型注解解析

from collections.abc import AsyncIterator  # 导入异步生命周期上下文迭代器类型
from contextlib import asynccontextmanager  # 导入异步上下文管理器装饰器

from fastapi import FastAPI  # 导入 FastAPI 应用核心类
from fastapi.middleware.cors import CORSMiddleware  # 导入跨域中间件，支持 Vue Vite 开发服务访问

from backend.config import settings  # 导入全局配置单例
from backend.controller import approval_router, chat_router, m4_router, observability_router, rag_router, system_router  # 导入全部控制层路由
from backend.db import DatabaseManager  # 导入企业级数据库连接池管理器
from backend.memory import LongTermMemoryManager  # 导入 M4 跨会话长期记忆管理器
from backend.observability import TraceManager  # 导入 M5 可观测性 Trace 管理器
from backend.rag import BaseEmbedder, CodebaseIndexer, HybridRetriever, register_rag_tools  # 导入 M2 知识库组件
from backend.service import ApprovalService, ChatService  # 导入审批与对话持久化业务服务
from backend.tools import build_default_registry  # 导入默认代码工具注册表构造器
from backend.tools.mcp_client import MCPManager  # 导入 M4 MCP 客户端管理器


def create_app(
    *,
    database_url: str | None = None,  # 可选测试注入数据库连接串
    qdrant_client: object | None = None,  # 可选测试注入 Qdrant 客户端（如 :memory:）
    embedder: BaseEmbedder | None = None,  # 可选测试注入向量化器
) -> FastAPI:
    """应用工厂函数：创建并装配 FastAPI 实例（支持测试时注入独立 database_url）。"""
    effective_db_url = database_url or settings.database_url  # 优先使用测试注入库，否则使用 .env 配置
    db_manager = DatabaseManager(  # 初始化 SQLAlchemy 2.0 数据库管理器与连接池（惰性建连，不在 import 期连库）
        database_url=effective_db_url,  # 连接字符串（MySQL / PostgreSQL / SQLite）
        pool_size=settings.db_pool_size,  # 常驻连接数
        max_overflow=settings.db_max_overflow,  # 溢出上限
        pool_recycle=settings.db_pool_recycle,  # 连接防断连回收秒数
        echo=settings.db_echo,  # SQL 调试日志开关
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """应用生命周期钩子：启动时幂等建表，退出时优雅关闭 MCP 子进程并释放数据库连接池。"""
        db_manager.init_tables()  # 服务真正启动时再连接数据库并幂等初始化表结构
        yield  # 应用正常运行期
        _app.state.mcp_manager.close_all(_app.state.registry)  # 停服时安全关闭所有外部 MCP 子进程
        db_manager.dispose()  # 停服时安全归并并释放所有数据库连接

    app = FastAPI(  # 实例化 FastAPI 应用
        title="CodeLoom API",  # OpenAPI 文档标题
        description="代码库理解与自动修 Bug Web Agent（ReAct + RAG + HITL + Multi-Agent + MCP + Observability）",  # 接口简介
        version="1.0.0",  # M5 收官里程碑正式升级至 1.0.0
        lifespan=lifespan,  # 挂载生命周期钩子
    )

    # 注册 CORS 中间件，允许本地与局域网任意开发端口（如 5173 / 5555）跨域访问
    app.add_middleware(
        CORSMiddleware,  # 中间件类
        allow_origins=[  # 显式保留常用本地开发源白名单
            "http://localhost:5173",  # Vite 默认本地地址
            "http://127.0.0.1:5173",  # Vite IPv4 地址
            "http://localhost:5555",  # 自定义本地端口地址
            "http://127.0.0.1:5555",  # 自定义 IPv4 端口地址
            "http://localhost:4173",  # Vite preview 默认地址
            "http://127.0.0.1:4173",  # Vite preview IPv4 地址
        ],
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+)(:\d+)?$",  # 放行局域网调试源
        allow_credentials=True,  # 允许携带凭证
        allow_methods=["*"],  # 允许全部 HTTP 方法
        allow_headers=["*"],  # 允许全部请求头
    )

    # 初始化应用级共享依赖，供各 controller 通过 request.app.state 访问
    indexer = CodebaseIndexer(cfg=settings, client=qdrant_client, embedder=embedder)  # 初始化 M2 Qdrant 增量索引引擎
    retriever = HybridRetriever(indexer=indexer, cfg=settings)  # 初始化 M2 混合检索与精排引擎
    registry = build_default_registry()  # 构建 M1 只读工具注册表
    register_rag_tools(registry, retriever)  # 挂载 M2 Agentic RAG 检索工具 `search_codebase`

    app.state.db_manager = db_manager  # 挂载数据库管理器
    app.state.chat_service = ChatService(db_manager=db_manager)  # 挂载对话持久化业务服务
    app.state.approval_service = ApprovalService(db_manager=db_manager)  # 挂载 M3 HITL 人工审批服务
    app.state.memory_manager = LongTermMemoryManager(db_manager=db_manager)  # 挂载 M4 跨会话长期记忆管理器
    app.state.mcp_manager = MCPManager()  # 挂载 M4 MCP 动态工具管理器
    app.state.trace_manager = TraceManager(db_manager=db_manager)  # 挂载 M5 可观测性 Trace 管理器
    app.state.indexer = indexer  # 挂载知识库索引器
    app.state.retriever = retriever  # 挂载混合检索器
    app.state.registry = registry  # 挂载包含 RAG、写测与 MCP 扩展能力的全局工具注册表
    app.state.llm_client = None  # 测试注入点：生产运行为 None，测试可注入 Mock AsyncOpenAI

    # 挂载各业务控制层路由
    app.include_router(system_router)  # 挂载系统路由：/api/health、/api/config
    app.include_router(chat_router)  # 挂载对话与会话管理路由
    app.include_router(rag_router)  # 挂载 M2 知识库建库与混合检索路由
    app.include_router(approval_router)  # 挂载 M3 HITL 审批查询与恢复执行路由
    app.include_router(m4_router)  # 挂载 M4 长期记忆与 MCP 服务管理路由
    app.include_router(observability_router)  # 挂载 M5 Trace 链路观测路由

    return app  # 返回装配完成的 FastAPI 实例


app = create_app()  # 导出默认 ASGI 应用对象，供 uvicorn backend.main:app 直接启动
