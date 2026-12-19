"""FastAPI 后端应用入口模块：仅负责应用装配、CORS 中间件、全局状态初始化与路由挂载。"""

from __future__ import annotations  # 启用延迟类型注解解析

from typing import Any  # 导入通用类型注解

from fastapi import FastAPI  # 导入 FastAPI 应用核心类
from fastapi.middleware.cors import CORSMiddleware  # 导入跨域中间件，支持 Vue Vite 开发服务访问

from backend.controller import chat_router, system_router  # 导入拆分后的控制层路由
from backend.tools import build_default_registry  # 导入默认只读代码工具注册表构造器


def create_app() -> FastAPI:
    """应用工厂函数：创建并装配 FastAPI 实例（便于单元测试与服务模式启动）。"""
    app = FastAPI(  # 实例化 FastAPI 应用
        title="zhc_agent API",  # OpenAPI 文档标题
        description="代码库理解与自动修 Bug Web Agent（M1：原生 ReAct + Function Calling + SSE）",  # 接口简介
        version="0.1.0",  # 当前版本号
    )

    # 注册 CORS 中间件，允许本地 Vue 3 + Vite 开发与预览端口跨域访问
    app.add_middleware(
        CORSMiddleware,  # 中间件类
        allow_origins=[  # 允许的前端源地址白名单
            "http://localhost:5173",  # Vite 默认本地地址
            "http://127.0.0.1:5173",  # Vite IPv4 地址
            "http://localhost:4173",  # Vite preview 默认地址
            "http://127.0.0.1:4173",  # Vite preview IPv4 地址
        ],
        allow_credentials=True,  # 允许携带凭证
        allow_methods=["*"],  # 允许全部 HTTP 方法
        allow_headers=["*"],  # 允许全部请求头
    )

    # 初始化应用级共享状态，供各 controller 通过 request.app.state 访问
    app.state.registry = build_default_registry()  # 挂载默认代码工具注册表
    app.state.sessions: dict[str, list[dict[str, Any]]] = {}  # M1 内存会话字典（M3 将迁移至 SQLite）
    app.state.llm_client = None  # 测试注入点：生产运行为 None，测试可注入 Mock AsyncOpenAI

    # 挂载各业务控制层路由
    app.include_router(system_router)  # 挂载系统路由：/api/health、/api/config
    app.include_router(chat_router)  # 挂载对话路由：/api/chat/stream、/api/sessions/{session_id}

    return app  # 返回装配完成的 FastAPI 实例


app = create_app()  # 导出默认 ASGI 应用对象，供 uvicorn backend.main:app 直接启动
