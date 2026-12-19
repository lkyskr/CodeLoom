# CodeLoom 项目路线图：代码库理解与自动修 Bug Web Agent

> 本文档既是开发者的学习与实施清单，也是后续大模型协作时的项目上下文规范。

## 1. 项目目标

构建一个面向本地 Git 仓库的 **Web 版研发智能体（Mini Cursor / Mini Devin Web）**，支持**源码深度问答、精准代码检索、自动定位并修复 Bug、运行测试自愈闭环**。

通过从零手写与渐进式演进，系统性掌握现代 AI Agent 开发全栈核心能力：
- Native Agent Loop（ReAct / Plan-and-Execute / Reflection）
- Function / Tool Calling、参数校验与错误自恢复
- 代码级知识库构建（AST 切分）、混合检索（Vector + BM25 + RRF）、Rerank 与 Agentic RAG
- 上下文工程（Token 预算、历史摘要压缩）与短/长期记忆分层
- Human-in-the-Loop（HITL）审批中断与断点恢复、安全边界
- Multi-Agent 协作编排与 MCP（Model Context Protocol）扩展
- Observability（Trace 链路观测）与自动化评测（Eval）

---

## 2. 技术栈与核心选型

| 模块 | 选型 | 选型理由 |
| :--- | :--- | :--- |
| **后端服务** | Python 3.10 + FastAPI + Uvicorn | 异步高并发，原生支持 SSE 流式输出 |
| **LLM 接入** | `openai` Python SDK（兼容多模型 API） | M1~M3 手写原生 Agent Loop 吃透底层，不黑盒；M4 再对比 LangGraph |
| **向量数据库** | **Qdrant (`qdrant-client`)** | 本地独立服务运行于 `D:\programme\environments\qdrant`（`http://127.0.0.1:6333`，自带 Web Dashboard）；原生支持 Metadata 过滤与混合检索（Dense + Sparse） |
| **关键词检索** | `rank-bm25`（或 Qdrant Sparse） | 补足代码符号、报错关键字的精确召回短板 |
| **代码切分** | `tree-sitter` | 按函数/类语法边界切分代码，保留文件路径与起止行号元数据 |
| **持久化与记忆** | **SQLAlchemy 2.0（兼容 MySQL / PostgreSQL / SQLite）** | 企业级分层持久化（`chat_sessions` + `chat_messages`），改 `.env` 一行 `DATABASE_URL` 即可在 MySQL 与 `D:\programme\environments\postgresql` 间无缝切换 |
| **前端界面** | **Vue 3 + Vite**（`frontend/`） | 规范前后端分离工程：流式 Markdown 渲染、可折叠工具卡片、Diff 与审批面板 |
| **流式通信** | SSE（Server-Sent Events） | 统一推送文本增量、工具调用、RAG 引用、审批事件 |

---

## 3. 推荐目录结构

```text
CodeLoom/
├── ROADMAP.md                   # 本路线图（项目上下文与进度追踪）
├── data/                        # 运行期本地数据（加入 .gitignore）
│   └── app.db                   # SQLite（会话、审批、记忆、Trace）
├── backend/                     # 根目录仅保留 __init__.py 与 main.py
│   ├── __init__.py
│   ├── main.py                  # FastAPI 应用装配、CORS 与路由挂载入口
│   ├── config/                  # 全局配置包
│   │   └── settings.py          # pydantic-settings（模型、Embedding、Qdrant 等）
│   ├── controller/              # API 路由控制层
│   │   ├── system_controller.py # /api/health、/api/config
│   │   └── chat_controller.py   # /api/chat/stream SSE、/api/sessions/{id}
│   ├── schemas/                 # 请求/响应与 SSE 事件数据模型包
│   │   └── chat.py
│   ├── utils/                   # 通用辅助工具包
│   │   ├── path_utils.py        # 安全路径解析、忽略目录与二进制文件检测
│   │   ├── sse_utils.py         # SSE 事件帧格式化
│   │   └── text_utils.py        # 工具输出截断、JSON Schema 清理
│   ├── agent/
│   │   ├── loop.py              # 核心 Agent Loop（ReAct / Plan-Execute / Reflection）
│   │   ├── prompts.py           # System Prompt、规划与反思 Prompt 模板
│   │   ├── context.py           # Token 统计、上下文窗口控制与历史压缩
│   │   └── multi_agent.py       # M4：Planner / Coder / Reviewer 多智能体编排
│   ├── tools/
│   │   ├── registry.py          # 工具注册中心（Pydantic -> JSON Schema 自动转换）
│   │   ├── fs_tools.py          # list_dir / read_file / edit_file / grep_search
│   │   ├── git_tools.py         # git_status / git_diff / git_log
│   │   ├── shell_tool.py        # 受控终端执行（超时、工作目录限制、HITL 标记）
│   │   └── mcp_client.py        # M4：MCP Server 客户端接入
│   ├── rag/
│   │   ├── chunker.py           # Tree-sitter AST 代码切分 + Markdown 切分
│   │   ├── indexer.py           # Embedding 写入 Qdrant + 基于文件 Hash 的增量更新
│   │   ├── retriever.py         # 向量 + BM25 混合检索 + RRF 融合 + Rerank
│   │   └── rag_tool.py          # 将检索封装成 Tool（Agentic RAG）
│   ├── memory/
│   │   ├── store.py             # SQLite 会话与审批状态持久化
│   │   └── long_term.py         # 项目规范与历史修 Bug 经验的提炼与召回
│   └── observability/
│       └── tracer.py            # M5：每步 LLM/Tool 耗时、Token 与链路追踪
├── eval/
│   ├── dataset.json             # 评测数据集（代码问答 + 带单测的小 Bug）
│   └── run_eval.py              # 自动化跑分脚本（Hit Rate / Pass@1 / LLM-as-a-Judge）
└── frontend/                    # Web 前端界面
```

---

## 4. 五阶段实施里程碑（M1 ~ M5）

### 里程碑 M1：最小可用 Web Agent（原生 Agent Loop + Tool Calling + SSE）

**目标**：不依赖重型 Agent 框架，手写完整 Agent 执行循环并跑通前后端流式交互。

**核心知识点**：
- OpenAI 兼容 Function / Tool Calling 协议与 JSON Schema 生成
- ReAct 执行循环（Thought → Tool Call → Observation → Loop）
- 工具容错机制与参数校验（Pydantic）
- SSE 结构化事件流设计与前端折叠卡片渲染

**任务清单**：
- [x] 初始化后端基础工程（`FastAPI`、`config.py`、`.env.example` 配置管理）
- [x] 实现 `ToolRegistry`：通过装饰器 + Pydantic 模型自动注册工具并导出 `tools` Schema
- [x] 实现 4 个只读工具：`list_dir`、`read_file`（带行号分页与长度截断）、`grep_search`、`git_log`
- [x] 手写 `agent/loop.py`：支持多轮 `tool_calls`、最大步数保护（`max_steps`）、工具报错回传模型自修正
- [x] 定义统一 SSE 事件协议：`status`、`delta`、`tool_start`、`tool_end`、`error`、`done`
- [x] 搭建规范 Vue 3 + Vite Web 界面：展示流式 Markdown 回答 + 可折叠的工具调用入参/出参卡片

**验收标准**：
- 在 Web 页面提问任意仓库的结构或调用流程，Agent 能自主连续调用 3~5 次工具定位源码，并给出带文件路径依据的准确回答。

---

### 里程碑 M2：代码级知识库与 Agentic RAG（Qdrant + 混合检索 + Rerank）

**目标**：构建面向代码仓库的高质量知识库管道，并升级为 Agent 自主调用的 Agentic RAG。

**核心知识点**：
- AST 语法树切分（按函数/类而非硬按字符数）与 Metadata 设计
- Qdrant 本地嵌入式存储、Collection 管理与元数据过滤（按路径/语言）
- Hybrid Search（向量语义检索 + BM25 关键词检索 + RRF 融合）
- Rerank 精排与 Citation（代码行号引用溯源）
- 基于文件 Hash 的增量索引更新
- Agentic RAG（模型自主改写 Query、组合语义检索与精确 grep）

**任务清单**：
- [x] 实现 `rag/chunker.py`：集成 `tree-sitter` 对 Python/JS/TS 等代码按函数/类切分，Markdown 按标题切分，附带 `file_path`、`symbol_name`、`start_line`、`end_line`、`file_hash`
- [x] 实现 `rag/indexer.py`：接入 Embedding 模型，基于文件 Hash 实现增量写入/删除/更新至 Qdrant 服务（`http://127.0.0.1:6333`）
- [x] 实现 `rag/retriever.py`：实现 Qdrant 向量检索 + BM25 检索 → RRF 融合 → Rerank 精排
- [x] 实现 `rag/rag_tool.py`：封装 `search_codebase(query, path_prefix, top_k)` 工具注册给 Agent
- [x] Web 端新增知识库管理面板：支持指定仓库路径、一键全量/增量建库、展示索引进度与已索引文件数，回答中渲染引用片段卡片

**验收标准**：
- 修改仓库中单个文件后触发增量索引，仅重算该文件向量；提问模糊业务概念时，Agent 能召回正确代码块并在回答中标注 `[文件路径:起止行号]`。

---

### 里程碑 M3：写代码、跑测试与 HITL 人工审批（安全与自纠错闭环）

**目标**：让 Agent 具备改代码和执行测试的能力，并通过人工审批与反思循环实现安全、自动的修 Bug 闭环。

**核心知识点**：
- Unified Diff 生成与安全文件编辑
- 受控命令执行（超时、工作目录限制、黑名单/白名单防越权）
- 动态步骤规划工具（`update_plan` / Agentic Checklist）：并行 Tool Calling 实时维护步骤状态（`pending` / `in_progress` / `waiting_approval` / `done` / `failed`）与后端防卡死兜底收尾
- Human-in-the-Loop（HITL）：中断挂起（Interrupt）→ 持久化状态 → 人工批准/拒绝 → 恢复执行（Resume）
- Reflection（读取测试报错堆栈自我修正代码）

**任务清单**：
- [x] 实现 `update_plan` 动态规划工具与 SSE `plan_update` 事件协议：支持复杂任务先拆解步骤再逐步推进；前端提供「规划模式」开关并在 Agent Loop 结束时由后端兜底闭合残留的 `in_progress` 状态
- [x] 实现 `edit_file`（支持精确文本块替换、修改前生成 Unified Diff 预览）与 `git_diff`
- [x] 实现 `run_shell`（强制限定在目标仓库目录内执行、设置超时、截断超长输出、拦截高危命令）
- [x] 在 `ToolRegistry` 中引入 `requires_approval: bool` 标记机制
- [x] 在 `memory/store.py`（SQLite/SQLAlchemy）中持久化会话状态、步骤计划与待审批记录；实现挂起/恢复逻辑与 `POST /api/approvals/{approval_id}` 接口
- [x] Web 端新增常驻「步骤进度卡片」（每步独立 Loading 动效，触发 HITL 时切换为等待审批状态）与审批交互面板：高亮展示待修改文件的 Diff 或待执行命令，支持「批准」「拒绝（附理由给 Agent）」

**验收标准**：
- 在测试仓库中人为制造 1 个导致 `pytest` 失败的 Bug，Agent 能先输出清晰步骤清单并逐步 Loading 推进：自主定位问题 → 弹出 Diff 等待审批（当前步显示等待审批） → 人工批准后写入 → 申请运行 `pytest` → 若仍失败则读报错继续修正，直至测试全绿且全部步骤自动勾选完成。

---

### 里程碑 M4：上下文工程、长期记忆、Multi-Agent 与 MCP

**目标**：解决长任务上下文膨胀问题，引入跨会话长期记忆、多智能体分工和标准工具协议 MCP。

**核心知识点**：
- Context Engineering：Token 预算管理、工具输出截断、历史对话自动压缩（Compaction）
- 分层记忆：短期工作记忆 + 跨会话长期记忆（项目规范、历史排坑经验自动沉淀）
- Multi-Agent 编排与上下文隔离（手写编排 vs LangGraph 状态图对比）
- MCP（Model Context Protocol）客户端协议与动态工具发现

**任务清单**：
- [x] 实现 `agent/context.py`：统计当前消息列表 Token，超过阈值时将早期多轮工具调用压缩为结构化摘要
- [x] 实现 `memory/long_term.py`：任务结束后提炼项目级记忆（如“测试命令约定”“常见踩坑点”）存入 SQLite/Qdrant，新会话自动召回注入
- [x] 实现 `agent/multi_agent.py`：拆分 `Planner`（只读分析并产出修改计划）→ `Coder`（按计划编码与跑测）→ `Reviewer`（基于 `git diff` 审查边界条件与回归风险），并直接复用 M3 的 `plan_update` SSE 协议与前端步骤 Loading 进度卡片
- [x] 实现 `tools/mcp_client.py`：接入至少 1 个外部 MCP Server（如 GitHub MCP 或 SQLite/Filesystem MCP），将其工具动态挂载到 `ToolRegistry`

**验收标准**：
- 连续执行 15+ 步复杂任务不触发上下文超限；新开会话能记住之前沉淀的项目测试命令或规范；可无缝调用外部 MCP Server 提供的工具。

---

### 里程碑 M5：可观测性（Observability）与自动化评测（Eval）

**目标**：建立数据驱动的优化闭环，看清每一步开销，用量化指标评估 Prompt、RAG 和模型改动效果。

**核心知识点**：
- Trace / Span 链路追踪（LLM 调用耗时、Prompt/Completion Token、费用、工具成功/失败率）
- RAG 评测指标（Recall / Hit Rate、MRR、忠实度 Faithfulness）
- Agent 任务评测（Pass@1 通过率、平均步数、平均 Token 消耗、LLM-as-a-Judge）

**任务清单**：
- [ ] 实现 `observability/tracer.py`（或接入开源 Langfuse）：记录每次会话的完整 `trace_id` 与子步骤 Span
- [ ] Web 右栏新增 Trace 观测视图：按步骤展示耗时条、Token 分布、工具输入输出详情
- [ ] 在 `eval/dataset.json` 中整理 10 条代码库问答用例 + 10 个带单测的 Bug 修复用例
- [ ] 编写 `eval/run_eval.py`：批量运行评测并输出对比报告（检索命中率、单测 Pass@1、平均步数、总费用）

**验收标准**：
- 修改切分策略、Rerank 开关或 System Prompt 后，能够一键跑完 `run_eval.py` 并通过指标对比明确判断改动是正优化还是负优化。

---

## 5. 开发约定与避坑准则（给开发者与 AI 助手）

1. **工具输出必须限长**：`read_file`、`grep_search`、`run_shell` 必须做分页或首尾截断，禁止单次返回数千行原始日志撑爆上下文。
2. **工具报错即观测（Observation）**：参数错误、文件不存在、命令返回非零退出码时，应返回清晰的错误描述字符串给 LLM 自我修复，而不是让整个 Agent Loop 崩溃。
3. **代码检索坚持“双引擎”**：向量 RAG 负责语义/概念召回，`grep_search` 负责精确符号与堆栈定位，两者均作为独立工具交由 Agent 组合使用。
4. **安全第一**：所有写文件与命令执行工具必须校验路径在目标仓库内（防止路径穿越），且高危操作默认开启 HITL 审批。
5. **渐进式演进**：严格按 `M1 → M5` 顺序推进，每个里程碑先跑通端到端验收标准，再进入下一阶段，避免前期过度设计。
6. **里程碑分支管理策略（阶梯留存、后含前）**：每个里程碑对应独立分支 `milestone/m1` ~ `milestone/m5`（并可配只读标签 `v0.1-m1` ~ `v0.5-m5`）。开启新里程碑时基于上一个已验收里程碑切出分支（天然包含前置阶段代码）；验收完成后合入 `master` 并永久保留该里程碑分支不删除，方便随时切换复习或通过 `git diff milestone/m1..milestone/m2` 对比演进细节。
