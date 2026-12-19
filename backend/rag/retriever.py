"""混合检索（Qdrant 向量 + BM25 关键词 + RRF 融合）与 Rerank 精排模块。"""

from __future__ import annotations  # 启用延迟类型注解解析

from dataclasses import dataclass  # 导入数据类装饰器
from pathlib import Path  # 导入 Path 类表示仓库路径
from typing import Any  # 导入通用类型注解

import httpx  # 导入 httpx 用于可选调用外部 Rerank HTTP 接口
from rank_bm25 import BM25Okapi  # 导入标准 BM25 稀疏关键词检索算法

from backend.config import Settings, settings as default_settings  # 导入全局配置类与单例
from backend.rag.chunker import CodeChunk, compute_repo_id  # 导入代码块数据类与仓库 ID 函数
from backend.rag.embeddings import tokenize_code_text  # 导入代码与中文专用分词器
from backend.rag.indexer import CodebaseIndexer  # 导入知识库索引管理器


@dataclass
class SearchHit:
    """单条混合检索命中结果（含各阶段得分与精确代码引用）。"""

    chunk: CodeChunk  # 命中的原始代码块对象
    vector_score: float = 0.0  # Qdrant 稠密向量余弦相似度得分
    bm25_score: float = 0.0  # BM25 关键词匹配得分
    rrf_score: float = 0.0  # RRF 倒数排名融合得分
    rerank_score: float = 0.0  # 精排阶段得分
    final_score: float = 0.0  # 最终排序得分

    def to_dict(self) -> dict[str, Any]:
        """将命中结果序列化为标准响应字典（供 API 与前端引用卡片使用）。"""
        return {  # 组装前端与 Agent 均易消费的命中结构
            "chunk_id": self.chunk.chunk_id,  # 代码块唯一 ID
            "citation": self.chunk.citation,  # 标准引用格式 `[文件路径:起止行号]`
            "file_path": self.chunk.file_path,  # 相对文件路径
            "language": self.chunk.language,  # 编程语言
            "symbol_name": self.chunk.symbol_name,  # 符号或章节名称
            "chunk_type": self.chunk.chunk_type,  # 块类型（function / class / method / section）
            "start_line": self.chunk.start_line,  # 起始行号
            "end_line": self.chunk.end_line,  # 结束行号
            "content": self.chunk.content,  # 代码正文
            "scores": {  # 透明暴露各检索阶段得分，便于可观测性与调优
                "vector": round(self.vector_score, 4),  # 向量得分
                "bm25": round(self.bm25_score, 4),  # BM25 得分
                "rrf": round(self.rrf_score, 4),  # RRF 融合得分
                "rerank": round(self.rerank_score, 4),  # 精排得分
                "final": round(self.final_score, 4),  # 最终得分
            },
        }


class HybridRetriever:
    """代码级混合检索引擎：Qdrant Vector Search + BM25 → RRF 融合 → Rerank 精排。"""

    def __init__(
        self,
        indexer: CodebaseIndexer,  # 注入索引器实例（复用 Qdrant 客户端与 Embedder）
        *,
        cfg: Settings | None = None,  # 可选配置对象
        rrf_k: int = 60,  # RRF 融合平滑常数（业界标准默认 60）
    ) -> None:
        """初始化混合检索器。"""
        self.indexer = indexer  # 绑定索引器
        self.cfg = cfg or default_settings  # 绑定全局配置
        self.rrf_k = rrf_k  # 绑定 RRF 常数 k

    def _vector_search(
        self,
        *,
        repo_root: Path,  # 目标仓库路径
        query: str,  # 查询语句
        path_prefix: str = "",  # 可选路径前缀过滤
        language: str = "",  # 可选语言过滤
        limit: int = 15,  # 向量召回条数
    ) -> list[tuple[CodeChunk, float]]:
        """执行 Qdrant 稠密向量相似度召回（带仓库与语言 Metadata 过滤）。"""
        if not self.indexer.client.collection_exists(self.indexer.collection_name):  # 集合不存在直接返回空
            return []  # 无召回结果
        repo_id = compute_repo_id(repo_root.resolve())  # 计算仓库 ID
        query_vec = self.indexer.embedder.embed_query(query)  # 将查询文本向量化
        flt = self.indexer._repo_filter(repo_id, language=language.strip().lower() or None)  # 构造元数据过滤器
        # 若指定了路径前缀，适当放大 Qdrant 召回条数后再做前缀精确过滤
        clean_prefix = path_prefix.strip().replace("\\", "/").lstrip("./")  # 规范化路径前缀
        fetch_limit = limit * 3 if clean_prefix else limit  # 前缀过滤时放大候选集

        response = self.indexer.client.query_points(  # 调用 Qdrant 新版统一查询接口
            collection_name=self.indexer.collection_name,  # 目标集合
            query=query_vec,  # 查询向量
            query_filter=flt,  # 元数据过滤
            limit=fetch_limit,  # 召回条数
            with_payload=True,  # 返回完整 payload
        )
        results: list[tuple[CodeChunk, float]] = []  # 初始化召回列表
        for pt in response.points:  # 遍历 Qdrant 返回的相似点
            if not pt.payload:  # 跳过异常空载荷
                continue  # 跳过
            chunk = CodeChunk.from_payload(pt.payload)  # 还原 CodeChunk
            if clean_prefix and not chunk.file_path.startswith(clean_prefix):  # 校验路径前缀
                continue  # 不满足前缀则过滤
            results.append((chunk, float(pt.score)))  # 记录代码块与余弦相似度
            if len(results) >= limit:  # 达到召回上限即止
                break  # 结束收集
        return results  # 返回向量召回结果

    def _bm25_search(
        self,
        *,
        candidates: list[CodeChunk],  # 当前仓库（已过滤语言/前缀）的全部候选代码块
        query: str,  # 查询语句
        limit: int = 15,  # BM25 召回条数
    ) -> list[tuple[CodeChunk, float]]:
        """基于 BM25Okapi 对代码块路径、符号名与源码正文执行稀疏关键词召回。"""
        if not candidates:  # 无候选块直接返回空
            return []  # 返回空列表
        query_tokens = tokenize_code_text(query)  # 对查询做代码/中文分词
        if not query_tokens:  # 查询无有效词元直接返回空
            return []  # 返回空列表

        corpus_tokens = [  # 为每个候选块构建包含路径、符号名（加权重复）与正文的词袋
            tokenize_code_text(f"{c.file_path} {c.symbol_name} {c.symbol_name} {c.content}")
            for c in candidates
        ]
        bm25 = BM25Okapi(corpus_tokens)  # 构建 BM25 索引
        scores = bm25.get_scores(query_tokens)  # 计算每个候选块的 BM25 相关性得分

        scored_pairs: list[tuple[CodeChunk, float]] = [  # 过滤得分大于 0 的有效命中
            (chunk, float(score))
            for chunk, score in zip(candidates, scores)
            if float(score) > 0.0
        ]
        scored_pairs.sort(key=lambda item: item[1], reverse=True)  # 按 BM25 得分降序排列
        return scored_pairs[:limit]  # 截断返回 Top-limit

    def _rrf_fuse(
        self,
        vector_hits: list[tuple[CodeChunk, float]],  # 向量召回列表（按相似度降序）
        bm25_hits: list[tuple[CodeChunk, float]],  # BM25 召回列表（按 BM25 降序）
    ) -> list[SearchHit]:
        """使用 Reciprocal Rank Fusion（RRF）算法融合向量与 BM25 两路召回结果。"""
        merged: dict[str, SearchHit] = {}  # 按 chunk_id 归并两路命中

        for rank, (chunk, score) in enumerate(vector_hits, start=1):  # 累加向量路 RRF 贡献
            hit = merged.setdefault(chunk.chunk_id, SearchHit(chunk=chunk))  # 获取或新建命中条目
            hit.vector_score = score  # 记录向量原始得分
            hit.rrf_score += 1.0 / (self.rrf_k + rank)  # 累加 RRF 分数

        for rank, (chunk, score) in enumerate(bm25_hits, start=1):  # 累加 BM25 路 RRF 贡献
            hit = merged.setdefault(chunk.chunk_id, SearchHit(chunk=chunk))  # 获取或新建命中条目
            hit.bm25_score = score  # 记录 BM25 原始得分
            hit.rrf_score += 1.0 / (self.rrf_k + rank)  # 累加 RRF 分数

        fused_list = list(merged.values())  # 转为列表
        fused_list.sort(key=lambda h: h.rrf_score, reverse=True)  # 按 RRF 融合分降序排序
        for h in fused_list:  # 默认先将 RRF 分同步为 final_score（若未开 Rerank 则以此为准）
            h.final_score = h.rrf_score  # 初始化最终得分
        return fused_list  # 返回融合候选列表

    def _rerank_remote(self, query: str, hits: list[SearchHit]) -> list[SearchHit] | None:
        """可选调用外部 HTTP Rerank 接口（兼容 SiliconFlow / Jina / Cohere 协议）。"""
        api_url = self.cfg.rerank_api_url.strip()  # 读取外部 Rerank 地址
        if not api_url or not hits:  # 未配置远程 Rerank 时返回 None 走内置精排
            return None  # 交由内置精排处理

        headers: dict[str, str] = {"Content-Type": "application/json"}  # 请求头
        api_key = self.cfg.rerank_api_key.strip()  # 读取可选密钥
        if api_key:  # 附加 Bearer 鉴权头
            headers["Authorization"] = f"Bearer {api_key}"  # 设置鉴权头

        documents = [  # 构造待精排文档文本
            f"File: {h.chunk.file_path} | Symbol: {h.chunk.symbol_name}\n{h.chunk.content[:1500]}"
            for h in hits
        ]
        payload: dict[str, Any] = {  # 构造标准 Rerank 请求体
            "model": self.cfg.rerank_model or "BAAI/bge-reranker-v2-m3",  # 模型名
            "query": query,  # 查询语句
            "documents": documents,  # 候选文档列表
            "top_n": len(hits),  # 返回全部重排分数
        }
        try:  # 发起外部精排请求，超时或失败时静默降级为内置精排
            with httpx.Client(timeout=10.0) as client:  # 创建短生命周期客户端
                resp = client.post(api_url, json=payload, headers=headers)  # 发送 POST 请求
                resp.raise_for_status()  # 校验 HTTP 状态码
                body = resp.json()  # 解析响应 JSON
            for item in body.get("results", []):  # 回填每条文档的精排相关性得分
                idx = int(item.get("index", -1))  # 候选下标
                score = float(item.get("relevance_score", 0.0))  # 相关性得分
                if 0 <= idx < len(hits):  # 下标合法时更新得分
                    hits[idx].rerank_score = score  # 写入精排得分
                    hits[idx].final_score = score  # 以精排得分作为最终排序依据
            hits.sort(key=lambda h: h.final_score, reverse=True)  # 按精排得分降序重排
            return hits  # 返回外部精排结果
        except Exception:  # 网络异常时优雅降级
            return None  # 回退至内置多信号精排器

    def _rerank_local(self, query: str, hits: list[SearchHit]) -> list[SearchHit]:
        """内置轻量多信号代码精排器：融合 RRF、符号命中、路径相关性与查询词覆盖率。"""
        if not hits:  # 空列表直接返回
            return []  # 返回空列表

        query_lower = query.strip().lower()  # 完整小写查询串
        query_tokens = list(dict.fromkeys(tokenize_code_text(query)))  # 去重后的查询词元列表
        max_rrf = max((h.rrf_score for h in hits), default=1.0) or 1.0  # 归一化基准 RRF 最大值

        for h in hits:  # 逐条计算多维代码特征精排分
            norm_rrf = h.rrf_score / max_rrf  # 归一化到 [0, 1] 的 RRF 基础分
            symbol_lower = h.chunk.symbol_name.lower()  # 小写符号名
            path_lower = h.chunk.file_path.lower()  # 小写相对路径
            content_lower = h.chunk.content.lower()  # 小写正文

            # 特征 1：符号精确/子串命中加分（代码检索中命中函数名/类名权重最高）
            symbol_bonus = 0.0  # 初始化符号加分
            if query_lower and query_lower in symbol_lower:  # 完整查询直接出现在符号名中
                symbol_bonus = 1.0  # 满分符号加分
            elif query_tokens:  # 按词元统计符号名命中比例
                sym_hits = sum(1 for t in query_tokens if t in symbol_lower)  # 命中的查询词数
                symbol_bonus = sym_hits / len(query_tokens)  # 命中率 [0, 1]

            # 特征 2：文件路径命中加分（如用户提问涉及 rag / controller / sidebar）
            path_bonus = 0.0  # 初始化路径加分
            if query_tokens:  # 按词元统计路径命中比例
                path_hits = sum(1 for t in query_tokens if t in path_lower)  # 路径命中词数
                path_bonus = path_hits / len(query_tokens)  # 路径覆盖率 [0, 1]

            # 特征 3：代码正文查询词覆盖率（衡量单块是否同时回答了查询中的多个要点）
            coverage_bonus = 0.0  # 初始化正文覆盖率加分
            if query_tokens:  # 统计正文覆盖词元比例
                doc_hits = sum(1 for t in query_tokens if t in content_lower)  # 正文命中词数
                coverage_bonus = doc_hits / len(query_tokens)  # 正文覆盖率 [0, 1]

            # 特征 4：双路共现加分（同时被向量与 BM25 召回说明语义与字面双确认）
            dual_bonus = 0.12 if (h.vector_score > 0.0 and h.bm25_score > 0.0) else 0.0  # 双路共现奖励

            # 加权合成最终精排分（RRF 占 48%，符号占 24%，覆盖率占 18%，路径占 10%，叠加双路奖励）
            rerank_score = (
                0.48 * norm_rrf
                + 0.24 * symbol_bonus
                + 0.18 * coverage_bonus
                + 0.10 * path_bonus
                + dual_bonus
            )
            h.rerank_score = rerank_score  # 记录精排得分
            h.final_score = rerank_score  # 更新最终排序得分

        hits.sort(key=lambda h: h.final_score, reverse=True)  # 按精排分降序排列
        return hits  # 返回精排后列表

    def search(
        self,
        *,
        repo_root: Path,  # 目标代码仓库路径
        query: str,  # 检索问题或关键词
        path_prefix: str = "",  # 可选相对路径前缀过滤（如 backend/agent）
        language: str = "",  # 可选语言过滤（如 python / vue）
        top_k: int = 5,  # 返回前 K 条最相关代码块
        enable_rerank: bool | None = None,  # 可选显式开关精排（默认读取全局配置）
    ) -> list[SearchHit]:
        """执行端到端混合检索（Vector + BM25 → RRF → Rerank）并返回 Top-K 命中结果。"""
        clean_query = query.strip()  # 去除首尾空白
        if not clean_query:  # 空查询直接返回空列表
            return []  # 返回空列表

        safe_top_k = max(1, min(top_k, 20))  # 约束返回条数在 1~20 之间
        recall_k = max(safe_top_k * 3, 12)  # 初筛召回条数适当放大以给融合和精排留空间

        # 1. 拉取当前仓库候选代码块供 BM25 稀疏检索使用（若尚未建库则直接返回空）
        candidates = self.indexer.list_repo_chunks(
            repo_root,
            path_prefix=path_prefix,
            language=language,
        )
        if not candidates:  # 仓库尚未建库或过滤后无任何代码块
            return []  # 返回空列表

        # 2. 并行概念的两路召回：Qdrant 向量语义召回 + BM25 精确关键词召回
        vector_hits = self._vector_search(
            repo_root=repo_root,
            query=clean_query,
            path_prefix=path_prefix,
            language=language,
            limit=recall_k,
        )
        bm25_hits = self._bm25_search(
            candidates=candidates,
            query=clean_query,
            limit=recall_k,
        )

        # 3. RRF 倒数排名融合两路召回结果
        fused_hits = self._rrf_fuse(vector_hits, bm25_hits)  # 合并去重并按 RRF 排序
        if not fused_hits:  # 若两路均未命中，兜底返回前若干向量候选
            return []  # 返回空列表

        # 4. Rerank 精排（优先尝试可选外部 Rerank API，否则使用内置多信号精排器）
        use_rerank = self.cfg.rerank_enabled if enable_rerank is None else enable_rerank  # 确定是否启用精排
        if use_rerank:  # 启用精排阶段
            reranked = self._rerank_remote(clean_query, fused_hits)  # 尝试外部精排
            if reranked is None:  # 未配置外部精排或异常时执行内置精排
                reranked = self._rerank_local(clean_query, fused_hits)  # 本地多信号精排
            return reranked[:safe_top_k]  # 返回精排后 Top-K

        return fused_hits[:safe_top_k]  # 关闭精排时直接返回 RRF Top-K
