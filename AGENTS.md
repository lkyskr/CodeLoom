# zhc_agent 项目全局开发规范（AGENTS.md）

## 1. 代码注释规范（强制执行）
- 无论是编写项目源码文件，还是在对话中生成示例代码块，都必须做到**每一个类、每一个函数/方法、每一个关键变量以及每一行有效代码都有清晰、简洁的中文注释**，说明其用途与逻辑意图，方便学习和后续维护。
- **注释位置要求**：行级代码注释统一使用**行尾（行后）注释**（类与函数/方法可配文档字符串或正上方说明），保持代码紧凑易读。

## 2. 项目目录与技术栈规范
- **后端**：Python 3.10 + FastAPI（`backend/`），M1~M3 原生手写 Agent Loop 与工具体系，不套黑盒框架。
  - `backend/` 根目录仅保留 `__init__.py` 与应用装配入口 `main.py`，禁止散落其他业务模块文件。
  - 按分层职责放置到对应子包：配置放 `backend/config/`、数据库引擎与 ORM 模型放 `backend/db/`、数据访问层放 `backend/repository/`、业务服务层放 `backend/service/`、API 路由放 `backend/controller/`、请求/响应数据模型放 `backend/schemas/`、通用工具函数放 `backend/utils/`、Agent 引擎放 `backend/agent/`、Agent 可调用工具放 `backend/tools/`（后续 M2~M5 新增模块分别放 `rag/`、`memory/`、`observability/`）。
- **前端**：Vue 3 + Vite（`frontend/`），模块化拆分 API 客户端与组件。
- **向量数据库**：独立运行于 `D:\programme\environments\qdrant`（`http://127.0.0.1:6333`），严禁将大型二进制与运行期数据提交到 Git。
- **路线图**：严格按照根目录 `ROADMAP.md` 中的 `M1 -> M5` 里程碑顺序推进，每个阶段完成自动化测试验收。
