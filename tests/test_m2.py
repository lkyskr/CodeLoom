"""M2 代码级知识库与 Agentic RAG 自动化验收测试套件。

覆盖核心验收标准：
1. Python AST、JS/Vue 语法与 Markdown 标题层级切分（精确符号名与 1-based 行号）。
2. 基于文件 SHA-256 Hash 的 Qdrant 增量索引（未改文件 0 重算、修改单文件仅重算该文件、删文件自动清理）。
3. 混合检索（Qdrant Vector + BM25 + RRF 融合）+ Rerank 精排 + path_prefix/language 过滤。
4. REST/SSE 建库接口（/api/rag/status、/api/rag/index、/api/rag/index/stream、/api/rag/search）与 `search_codebase` 工具闭环。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import asyncio  # 导入异步运行工具用于执行异步工具注册表测试
import json  # 导入 JSON 解析模块校验 SSE 载荷
from pathlib import Path  # 导入 Path 类操作临时测试仓库

from fastapi.testclient import TestClient  # 导入 FastAPI 同步测试客户端
from qdrant_client import QdrantClient  # 导入 Qdrant 内存模式客户端用于零外部依赖测试

from backend.main import create_app  # 导入应用工厂函数
from backend.rag import CodebaseIndexer, HybridRetriever, LocalHashEmbedder, chunk_file  # 导入 M2 核心组件
from backend.tools import ToolContext  # 导入工具执行上下文


class CountingEmbedder(LocalHashEmbedder):
    """带调用计数统计的本地向量化器，用于断言增量索引确实跳过未变更文件。"""

    def __init__(self, dim: int = 128) -> None:
        """初始化低维计数向量化器加速单元测试。"""
        super().__init__(dim=dim)  # 调用父类构造
        self.embedded_text_count = 0  # 累计已向量化的文本总条数
        self.embed_call_count = 0  # 累计批量调用次数

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """记录批量向量化次数并委派父类计算确定性向量。"""
        self.embed_call_count += 1  # 调用次数加 1
        self.embedded_text_count += len(texts)  # 累加文本条数
        return super().embed_texts(texts)  # 返回归一化向量


def _create_sample_repo(base_dir: Path) -> Path:
    """在临时目录构建包含 Python、Vue、JS 与 Markdown 的微型多语言测试仓库。"""
    repo = base_dir / "sample_repo"  # 临时仓库根目录
    (repo / "backend").mkdir(parents=True)  # 创建后端目录
    (repo / "frontend").mkdir(parents=True)  # 创建前端目录
    (repo / "docs").mkdir(parents=True)  # 创建文档目录

    # 1. 写入带类与方法的 Python 业务源码
    (repo / "backend" / "billing.py").write_text(
        '''"""账单与折扣计算模块。"""

class OrderService:
    """订单计费服务类。"""

    def calculate_discount(self, total_price: float, vip_level: int) -> float:
        """根据会员等级计算订单折后实付金额。"""
        rate = 0.85 if vip_level >= 3 else 0.95  # 高级会员享 85 折
        return round(total_price * rate, 2)  # 保留两位小数

    def issue_invoice(self, order_id: str) -> dict:
        """生成电子发票抬头与状态记录。"""
        return {"order_id": order_id, "status": "issued"}


def verify_payment_signature(payload: str, secret: str) -> bool:
    """校验支付回调签名是否合法，防止伪造支付通知。"""
    return bool(payload and secret and secret in payload)
''',
        encoding="utf-8",
    )

    # 2. 写入 JS 工具源码
    (repo / "frontend" / "auth.js").write_text(
        """/**
 * 刷新本地访问令牌
 */
export async function refreshAccessToken(token) {
  if (!token) return null
  return `Bearer ${token}`
}

export class SessionGuard {
  checkExpired(ts) {
    return Date.now() > ts
  }
}
""",
        encoding="utf-8",
    )

    # 3. 写入 Vue 单文件组件
    (repo / "frontend" / "Banner.vue").write_text(
        """<script setup>
function toggleBanner(open) {
  return !open
}
</script>

<template>
  <div class="banner">Welcome CodeLoom</div>
</template>
""",
        encoding="utf-8",
    )

    # 4. 写入含代码块内 `#` 注释的 Markdown 架构文档
    (repo / "docs" / "architecture.md").write_text(
        """# 系统架构说明

本仓库负责订单计费、支付签名校验与前端令牌管理。

## 支付回调安全机制

支付回调必须先经过签名验证，防止重放攻击：

```python
# 这行注释不应被误识别为 Markdown 标题
ok = verify_payment_signature("data", "sec")
```

## 折扣规则

VIP 等级大于等于 3 的用户享受 85 折优惠。
""",
        encoding="utf-8",
    )
    return repo  # 返回构造完成的临时仓库路径


def test_chunker_python_js_vue_markdown(tmp_path: Path) -> None:
    """验收测试 1：验证 Python AST、JS/Vue 语法与 Markdown 标题切分的符号与精确行号。"""
    repo = _create_sample_repo(tmp_path)  # 创建测试仓库

    # 验证 Python 文件切分（设定较小 max_chars 触发大类按方法拆分）
    py_hash, py_chunks = chunk_file(repo, repo / "backend" / "billing.py", max_chars=260)  # 执行切分
    assert len(py_hash) == 64  # SHA-256 为 64 位十六进制串
    py_symbols = [c.symbol_name for c in py_chunks]  # 收集符号名
    assert "OrderService.calculate_discount" in py_symbols  # 精确提取类方法符号
    assert "verify_payment_signature" in py_symbols  # 精确提取顶层函数符号
    sig_chunk = next(c for c in py_chunks if c.symbol_name == "verify_payment_signature")  # 取出目标函数块
    assert sig_chunk.start_line >= 15 and sig_chunk.end_line >= sig_chunk.start_line  # 行号单调且合法
    assert sig_chunk.citation == f"[backend/billing.py:{sig_chunk.start_line}-{sig_chunk.end_line}]"  # 引用格式正确

    # 验证 JS 文件切分
    _, js_chunks = chunk_file(repo, repo / "frontend" / "auth.js")  # 切分 JS
    js_symbols = [c.symbol_name for c in js_chunks]  # 收集 JS 符号
    assert "refreshAccessToken" in js_symbols  # 提取导出异步函数
    assert "SessionGuard" in js_symbols  # 提取导出类

    # 验证 Vue SFC 切分
    _, vue_chunks = chunk_file(repo, repo / "frontend" / "Banner.vue")  # 切分 Vue
    vue_symbols = [c.symbol_name for c in vue_chunks]  # 收集 Vue 符号
    assert "toggleBanner" in vue_symbols  # 提取 script 内函数
    assert "Banner.<template>" in vue_symbols  # 提取 template 分区

    # 验证 Markdown 标题切分且不把围栏代码块中的 `# 注释` 误判为标题
    _, md_chunks = chunk_file(repo, repo / "docs" / "architecture.md")  # 切分 Markdown
    md_symbols = [c.symbol_name for c in md_chunks]  # 收集章节面包屑
    assert any("支付回调安全机制" in s for s in md_symbols)  # 命中二级标题
    assert not any("这行注释不应被误识别" in s for s in md_symbols)  # 围栏内注释未误判


def test_incremental_index_only_recomputes_changed_file(tmp_path: Path) -> None:
    """验收测试 2：验证基于文件 Hash 的增量更新仅重算改动文件，并自动清理已删除文件。"""
    repo = _create_sample_repo(tmp_path)  # 创建测试仓库
    qdrant = QdrantClient(":memory:")  # 使用内存 Qdrant 客户端
    embedder = CountingEmbedder()  # 使用计数向量化器
    indexer = CodebaseIndexer(client=qdrant, embedder=embedder)  # 创建索引器

    # 第 1 次建库：4 个文件全部新增
    s1 = indexer.index_repository(repo, full_rebuild=False)  # 执行首次建库
    assert s1["added_files"] == 4  # 全部 4 个文件新增
    assert s1["updated_files"] == 0  # 无更新
    assert s1["skipped_files"] == 0  # 无跳过
    assert s1["indexed_files"] == 4  # 库内 4 个文件
    assert s1["total_chunks"] > 0  # 写入有效代码块
    first_embed_count = embedder.embedded_text_count  # 记录首次向量化条数
    assert first_embed_count == s1["total_chunks"]  # 首次条数与总块数一致

    # 第 2 次增量建库（未修改任何文件）：应 100% 跳过，0 次 Embedding 计算
    s2 = indexer.index_repository(repo, full_rebuild=False)  # 再次增量建库
    assert s2["added_files"] == 0  # 无新增
    assert s2["updated_files"] == 0  # 无更新
    assert s2["skipped_files"] == 4  # 全部 4 个文件命中缓存跳过
    assert embedder.embedded_text_count == first_embed_count  # 向量化总次数零增长

    # 第 3 次增量建库（仅修改 docs/architecture.md）：仅重算该 1 个文件
    md_file = repo / "docs" / "architecture.md"  # 定位单个文件
    md_file.write_text(md_file.read_text(encoding="utf-8") + "\n## 审计日志\n所有操作写审计表。\n", encoding="utf-8")
    s3 = indexer.index_repository(repo, full_rebuild=False)  # 触发增量更新
    assert s3["updated_files"] == 1  # 仅更新 1 个文件
    assert s3["skipped_files"] == 3  # 其余 3 个文件未变直接跳过
    assert embedder.embedded_text_count > first_embed_count  # 仅增量重算了该文件的新块

    # 第 4 次增量建库（删除 frontend/Banner.vue）：自动清理向量库中已删文件的点
    (repo / "frontend" / "Banner.vue").unlink()  # 删除磁盘文件
    s4 = indexer.index_repository(repo, full_rebuild=False)  # 触发增量同步
    assert s4["deleted_files"] == 1  # 清理 1 个已删文件
    assert s4["indexed_files"] == 3  # 库内剩余 3 个文件
    remaining_paths = {c.file_path for c in indexer.list_repo_chunks(repo)}  # 检查剩余文件路径集合
    assert "frontend/Banner.vue" not in remaining_paths  # 已删文件无残留


def test_hybrid_search_rrf_rerank_and_filters(tmp_path: Path) -> None:
    """验收测试 3：验证混合检索（Vector + BM25 + RRF + Rerank）与路径/语言过滤。"""
    repo = _create_sample_repo(tmp_path)  # 创建测试仓库
    qdrant = QdrantClient(":memory:")  # 内存 Qdrant
    indexer = CodebaseIndexer(client=qdrant, embedder=LocalHashEmbedder(dim=128))  # 索引器
    retriever = HybridRetriever(indexer=indexer)  # 混合检索器
    indexer.index_repository(repo, full_rebuild=True)  # 全量建库

    # 模糊业务语义查询：应准确召回 billing.py 中的折扣计算或签名校验代码
    hits = retriever.search(repo_root=repo, query="会员等级 订单 折扣 calculate_discount", top_k=3)  # 执行混合检索
    assert len(hits) >= 1  # 至少命中一条
    top_hit = hits[0]  # 取出精排首位命中
    assert top_hit.chunk.file_path == "backend/billing.py"  # 首条命中目标业务文件
    assert top_hit.rrf_score > 0.0 and top_hit.rerank_score > 0.0  # RRF 与精排得分均生效
    assert top_hit.chunk.citation.startswith("[backend/billing.py:")  # 携带标准行号引用

    # 路径前缀过滤：限定 frontend 目录时不应返回 backend 文件
    fe_hits = retriever.search(repo_root=repo, query="refreshAccessToken 令牌", path_prefix="frontend", top_k=3)
    assert len(fe_hits) >= 1  # 命中前端认证函数
    assert all(h.chunk.file_path.startswith("frontend/") for h in fe_hits)  # 全部满足路径前缀

    # 语言过滤：限定 markdown 时仅返回文档章节
    md_hits = retriever.search(repo_root=repo, query="支付回调 签名验证", language="markdown", top_k=3)
    assert len(md_hits) >= 1  # 命中架构文档
    assert all(h.chunk.language == "markdown" for h in md_hits)  # 全部为 markdown


def test_rag_api_and_agent_tool_e2e(tmp_path: Path) -> None:
    """验收测试 4：验证 FastAPI 知识库全套接口（含 SSE 进度流）与 `search_codebase` 工具闭环。"""
    repo = _create_sample_repo(tmp_path)  # 创建测试仓库
    db_file = tmp_path / "m2_test.db"  # 独立临时 SQLite 库
    app = create_app(  # 注入独立测试库、内存 Qdrant 与本地向量器
        database_url=f"sqlite:///{db_file.as_posix()}",
        qdrant_client=QdrantClient(":memory:"),
        embedder=LocalHashEmbedder(dim=128),
    )

    with TestClient(app) as client:  # 启动应用生命周期上下文
        # 1. 验证 /api/config 已自动挂载 M2 工具 `search_codebase`
        cfg_resp = client.get("/api/config")  # 查询系统配置
        assert cfg_resp.status_code == 200  # 返回 200
        tool_names = [t["name"] for t in cfg_resp.json()["tools"]]  # 读取已注册工具名
        assert "search_codebase" in tool_names  # 确认 Agentic RAG 工具已挂载

        # 2. 验证未建库前 /api/rag/status 返回已连接但 0 文件
        st0 = client.get("/api/rag/status", params={"repo_path": str(repo)})  # 查询初始状态
        assert st0.status_code == 200  # 返回 200
        assert st0.json()["qdrant_connected"] is True  # 内存 Qdrant 已连通
        assert st0.json()["indexed_files"] == 0  # 初始 0 文件

        # 3. 验证 SSE 进度流建库接口 /api/rag/index/stream
        stream_resp = client.post("/api/rag/index/stream", json={"repo_path": str(repo), "full_rebuild": False})
        assert stream_resp.status_code == 200  # SSE 流建立成功
        events: list[tuple[str, dict]] = []  # 收集解析后的事件帧
        for block in stream_resp.text.split("\n\n"):  # 按 SSE 分隔符拆块
            if not block.strip():  # 跳过空块
                continue
            ev_name = ""  # 事件名
            ev_data = ""  # 数据串
            for line in block.splitlines():  # 逐行解析
                if line.startswith("event:"):  # 提取事件名
                    ev_name = line[6:].strip()
                elif line.startswith("data:"):  # 提取 JSON 载荷
                    ev_data = line[5:].strip()
            if ev_name and ev_data:  # 收集完整帧
                events.append((ev_name, json.loads(ev_data)))
        event_names = [name for name, _ in events]  # 提取事件序列
        assert "progress" in event_names  # 包含实时进度事件
        assert "done" in event_names  # 包含完成事件
        done_payload = next(data for name, data in events if name == "done")  # 读取完成摘要
        assert done_payload["summary"]["indexed_files"] == 4  # 4 个文件全部建库完成

        # 4. 验证混合检索 HTTP 接口 /api/rag/search
        search_resp = client.post(
            "/api/rag/search",
            json={"query": "校验支付回调签名 verify_payment_signature", "repo_path": str(repo), "top_k": 3},
        )
        assert search_resp.status_code == 200  # 返回 200
        search_body = search_resp.json()  # 解析响应
        assert search_body["total"] >= 1  # 命中有效片段
        assert search_body["hits"][0]["file_path"] == "backend/billing.py"  # 首条命中目标文件

        # 5. 验证 Agent 通过 ToolRegistry 调用 `search_codebase` 获取带行号引用的 Observation
        ok, output = asyncio.run(
            app.state.registry.execute(
                "search_codebase",
                {"query": "支付回调签名 verify_payment_signature", "top_k": 3},
                ToolContext(repo_root=repo),
            )
        )
        assert ok is True  # 工具执行成功
        assert "[backend/billing.py:" in output  # 输出包含标准行号引用
        assert "verify_payment_signature" in output  # 输出包含目标源码
