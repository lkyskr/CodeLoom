"""SQLAlchemy 2.0 数据库引擎与连接池管理模块（兼容 MySQL / PostgreSQL / SQLite）。"""

from __future__ import annotations  # 启用延迟类型注解解析

from collections.abc import Iterator  # 导入上下文管理器迭代器类型注解
from contextlib import contextmanager  # 导入 contextmanager 装饰器封装事务作用域
from pathlib import Path  # 导入 Path 类自动创建本地 SQLite 存放目录
from typing import Any  # 导入通用类型注解

from sqlalchemy import create_engine  # 导入 SQLAlchemy 引擎工厂函数
from sqlalchemy.engine import Engine  # 导入引擎类型注解
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker  # 导入声明基类与会话工厂
from sqlalchemy.pool import StaticPool  # 导入内存 SQLite 专用单连接静态池


class Base(DeclarativeBase):
    """所有 ORM 实体模型的统一声明基类。"""

    pass  # 继承 SQLAlchemy 2.0 默认元数据映射能力


class DatabaseManager:
    """企业级数据库管理器：统一封装引擎创建、连接池保活、建表与事务上下文。"""

    def __init__(
        self,
        database_url: str,  # SQLAlchemy 标准数据库连接字符串
        *,
        pool_size: int = 10,  # 常规连接池大小（MySQL / PostgreSQL）
        max_overflow: int = 20,  # 最大溢出连接数
        pool_recycle: int = 3600,  # 连接最大存活秒数（防 MySQL wait_timeout 断连）
        echo: bool = False,  # 是否输出调试 SQL 语句
    ) -> None:
        """按数据库方言自动选择最优连接池策略并初始化 Engine 与 SessionFactory。"""
        self.database_url = database_url  # 保存原始连接串（不对外暴露明文密码）
        self.engine: Engine = self._build_engine(  # 构建底层 SQLAlchemy Engine
            database_url=database_url,  # 传入连接串
            pool_size=pool_size,  # 传入池大小
            max_overflow=max_overflow,  # 传入溢出上限
            pool_recycle=pool_recycle,  # 传入回收秒数
            echo=echo,  # 传入日志开关
        )
        self.session_factory = sessionmaker(  # 构建会话工厂，关闭提交后自动过期便于读取字段
            bind=self.engine,  # 绑定引擎
            autoflush=False,  # 手动或提交时统一刷新，避免隐式查询触发意外写库
            expire_on_commit=False,  # commit 后对象字段仍可读，适配服务层返回 DTO
            class_=Session,  # 显式指定同步 Session 类
        )

    @staticmethod
    def _build_engine(
        *,
        database_url: str,  # 数据库连接 URL
        pool_size: int,  # 连接池大小
        max_overflow: int,  # 溢出连接数
        pool_recycle: int,  # 回收周期
        echo: bool,  # SQL 日志开关
    ) -> Engine:
        """根据方言差异构造适配的 Engine 参数。"""
        engine_kwargs: dict[str, Any] = {  # 组装通用引擎配置参数
            "echo": echo,  # 是否打印 SQL
            "future": True,  # 启用 SQLAlchemy 2.0 语义
        }

        if database_url.startswith("sqlite"):  # SQLite 场景特殊处理（本地兜底与 pytest 内存测试）
            engine_kwargs["connect_args"] = {"check_same_thread": False}  # 允许 FastAPI 线程池跨线程复用连接
            if ":memory:" in database_url:  # 内存模式必须用 StaticPool 共享同一份内存表
                engine_kwargs["poolclass"] = StaticPool  # 绑定静态单连接池
            else:  # 本地文件模式自动创建父目录（如 data/）
                file_part = database_url.replace("sqlite:///", "", 1)  # 提取文件路径部分
                db_file = Path(file_part)  # 转为 Path 对象
                db_file.parent.mkdir(parents=True, exist_ok=True)  # 幂等创建父目录
        else:  # MySQL / PostgreSQL 企业级服务端数据库配置
            engine_kwargs["pool_pre_ping"] = True  # 每次借出连接前探活，自动剔除失效连接
            engine_kwargs["pool_size"] = pool_size  # 设置常驻连接数
            engine_kwargs["max_overflow"] = max_overflow  # 设置突发溢出连接数
            engine_kwargs["pool_recycle"] = pool_recycle  # 定期回收重建连接防超时

        return create_engine(database_url, **engine_kwargs)  # 创建并返回 SQLAlchemy 引擎实例

    @property
    def dialect_name(self) -> str:
        """返回当前连接的数据库方言名称（如 mysql / postgresql / sqlite）。"""
        return self.engine.dialect.name  # 读取方言标识

    def init_tables(self) -> None:
        """幂等创建所有尚未存在的业务数据表与索引（不破坏已有数据）。"""
        import backend.db.models  # noqa: F401  # 确保所有 ORM 模型均已注册到 Base.metadata

        Base.metadata.create_all(bind=self.engine)  # 自动执行 CREATE TABLE IF NOT EXISTS

    @contextmanager
    def session_scope(self) -> Iterator[Session]:
        """提供带自动提交、异常回滚与连接归还的标准事务上下文管理器。"""
        session = self.session_factory()  # 从连接池获取新的数据库会话
        try:  # 执行业务逻辑
            yield session  # 将会话交由调用方操作
            session.commit()  # 正常结束时统一提交事务
        except Exception:  # 发生任何异常时立即回滚防止脏数据
            session.rollback()  # 回滚未提交改动
            raise  # 继续向上抛出异常供上层感知
        finally:  # 无论成功失败都必须归还连接
            session.close()  # 关闭会话并归还底层连接到连接池

    def dispose(self) -> None:
        """应用优雅关闭时释放连接池中所有活跃数据库连接。"""
        self.engine.dispose()  # 销毁连接池
