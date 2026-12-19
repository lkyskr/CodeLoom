"""代码知识库 Qdrant 向量索引引擎：支持全量建库与基于文件 SHA-256 Hash 的增量更新。"""

from __future__ import annotations  # 启用延迟类型注解解析

import time  # 导入计时器统计建库耗时
from collections import Counter  # 导入计数器统计仓库各编程语言分布
from datetime import datetime, timezone  # 导入 UTC 时间工具记录最近索引时间
from pathlib import Path  # 导入 Path 类处理仓库路径
from typing import Any, Callable  # 导入通用类型与进度回调类型

from qdrant_client import QdrantClient, models  # 导入 Qdrant 官方客户端与过滤/点位模型

from backend.config import Settings, settings as default_settings  # 导入全局配置类与单例
from backend.rag.chunker import (  # 导入切分器与文件扫描工具
    CodeChunk,
    chunk_file,
    compute_file_hash,
    compute_repo_id,
    scan_repo_files,
)
from backend.rag.embeddings import BaseEmbedder, create_embedder  # 导入向量化器基类与工厂


def build_embedding_text(chunk: CodeChunk) -> str:
    """将代码块与其路径、符号、语言元数据拼接为高信息密度的待向量化文本。"""
    return (  # 注入路径与符号上下文，增强业务概念与模块路径的语义召回
        f"File: {chunk.file_path}\n"
        f"Symbol: {chunk.symbol_name}\n"
        f"Language: {chunk.language}\n"
        f"Lines: {chunk.start_line}-{chunk.end_line}\n\n"
        f"{chunk.content}"
    )


class CodebaseIndexer:
    """面向代码仓库的 Qdrant 增量索引管理器。"""

    def __init__(
        self,
        *,
        cfg: Settings | None = None,  # 可选配置对象，默认使用全局单例
        client: QdrantClient | None = None,  # 可选注入 Qdrant 客户端（单元测试可传 :memory:）
        embedder: BaseEmbedder | None = None,  # 可选注入向量化器
    ) -> None:
        """初始化索引器配置、延迟连接客户端与向量化组件。"""
        self.cfg = cfg or default_settings  # 绑定配置
        self._client: QdrantClient | None = client  # 缓存 Qdrant 客户端（支持惰性建连）
        self.embedder: BaseEmbedder = embedder or create_embedder(self.cfg)  # 绑定向量化器
        self.collection_name: str = self.cfg.qdrant_collection  # 目标 Qdrant Collection 名称
        self._last_indexed_at: dict[str, str] = {}  # 内存缓存各 repo_id 最近一次建库时间（UTC ISO）

    @property
    def client(self) -> QdrantClient:
        """惰性获取 QdrantClient，避免服务启动时因 Qdrant 暂未运行而阻断应用启动。"""
        if self._client is None:  # 首次使用时按配置地址建连
            self._client = QdrantClient(url=self.cfg.qdrant_url, timeout=15.0)  # 连接本地独立 Qdrant 服务
        return self._client  # 返回客户端实例

    def _repo_filter(self, repo_id: str, file_path: str | None = None, language: str | None = None) -> models.Filter:
        """构造按 repo_id（及可选文件路径、语言）精准过滤的 Qdrant Filter。"""
        must_conditions: list[models.Condition] = [  # 必选过滤条件列表
            models.FieldCondition(key="repo_id", match=models.MatchValue(value=repo_id)),  # 限定所属仓库
        ]
        if file_path is not None:  # 可选精确匹配单个相对文件路径
            must_conditions.append(
                models.FieldCondition(key="file_path", match=models.MatchValue(value=file_path)),
            )
        if language:  # 可选按语言过滤（如 python / vue / markdown）
            must_conditions.append(
                models.FieldCondition(key="language", match=models.MatchValue(value=language.lower())),
            )
        return models.Filter(must=must_conditions)  # 返回组合过滤对象

    def ensure_collection(self, vector_size: int, *, recreate_if_mismatch: bool = False) -> None:
        """确保目标 Qdrant Collection 存在且向量维度匹配；必要时创建 payload 索引。"""
        exists = self.client.collection_exists(self.collection_name)  # 检查集合是否已存在
        if exists:  # 已存在时校验向量维度一致性
            info = self.client.get_collection(self.collection_name)  # 获取集合元信息
            vectors_cfg = info.config.params.vectors  # 读取向量配置
            existing_size = getattr(vectors_cfg, "size", None)  # 读取已有向量维度
            if existing_size is not None and existing_size != vector_size:  # 维度冲突处理
                if recreate_if_mismatch:  # 全量重建时允许删旧建新
                    self.client.delete_collection(self.collection_name)  # 删除旧维度集合
                    exists = False  # 标记为待重建
                else:  # 增量更新时拒绝静默覆盖并给出清晰提示
                    raise ValueError(
                        f"Qdrant 集合 `{self.collection_name}` 现有向量维度为 {existing_size}，"
                        f"与当前 Embedding 维度 {vector_size} 不一致，请勾选「全量重建索引」。"
                    )

        if not exists:  # 集合不存在时新建 Cosine 距离集合
            self.client.create_collection(
                collection_name=self.collection_name,  # 集合名称
                vectors_config=models.VectorParams(
                    size=vector_size,  # 向量维度
                    distance=models.Distance.COSINE,  # 使用余弦相似度度量
                ),
            )
            # 为常用过滤字段建立 payload 索引，加速多仓库隔离与按语言检索（内存模式静默忽略）
            for field_name in ("repo_id", "file_path", "language"):  # 遍历需要建索引的元数据字段
                try:  # 兼容不同 Qdrant 版本与内存客户端
                    self.client.create_payload_index(
                        collection_name=self.collection_name,
                        field_name=field_name,
                        field_schema=models.PayloadSchemaType.KEYWORD,
                    )
                except Exception:  # 内存模式或已存在索引时安全跳过
                    pass  # 不阻断建库流程

    def _load_existing_file_hashes(self, repo_id: str) -> dict[str, str]:
        """从 Qdrant 中分页拉取指定仓库当前已索引的 `{file_path: file_hash}` 映射表。"""
        if not self.client.collection_exists(self.collection_name):  # 集合尚不存在则返回空字典
            return {}  # 空映射

        file_hashes: dict[str, str] = {}  # 初始化路径到哈希的映射
        offset: Any = None  # 分页滚动游标
        repo_filter = self._repo_filter(repo_id)  # 限定当前仓库范围
        while True:  # 循环滚动拉取全部点位元数据
            points, next_offset = self.client.scroll(
                collection_name=self.collection_name,  # 目标集合
                scroll_filter=repo_filter,  # 仓库过滤条件
                limit=256,  # 单页拉取条数
                offset=offset,  # 当前游标
                with_payload=["file_path", "file_hash"],  # 仅拉取必要两列降低网络开销
                with_vectors=False,  # 无需拉回稠密向量
            )
            for pt in points:  # 遍历本页返回的点
                payload = pt.payload or {}  # 安全读取 payload
                fp = payload.get("file_path")  # 相对文件路径
                fh = payload.get("file_hash")  # 文件 SHA-256 哈希
                if fp and fh:  # 有效记录写入映射
                    file_hashes[str(fp)] = str(fh)  # 记录该文件当前已索引哈希
            if next_offset is None or not points:  # 无下一页时结束滚动
                break  # 跳出循环
            offset = next_offset  # 推进下一页游标
        return file_hashes  # 返回完整已索引文件哈希表

    def _delete_points_by_filter(self, flt: models.Filter) -> None:
        """按过滤条件删除 Qdrant 中的过期点位（支持整仓清空或单文件清理）。"""
        if not self.client.collection_exists(self.collection_name):  # 集合不存在直接返回
            return  # 无需删除
        self.client.delete(
            collection_name=self.collection_name,  # 目标集合
            points_selector=models.FilterSelector(filter=flt),  # 按条件批量删除
            wait=True,  # 等待删除生效后再写入新点，避免脏读
        )

    def index_repository(
        self,
        repo_root: Path,  # 目标代码仓库根目录
        *,
        full_rebuild: bool = False,  # 是否强制全量重建（清空该仓库旧点后重算）
        on_progress: Callable[[dict[str, Any]], None] | None = None,  # 可选实时进度回调（供 SSE 推送）
    ) -> dict[str, Any]:
        """执行仓库全量或基于文件 Hash 的增量索引更新，返回完整统计结果字典。"""
        started_at = time.perf_counter()  # 记录建库开始时间
        root = repo_root.resolve()  # 规范化仓库绝对路径
        if not root.exists() or not root.is_dir():  # 校验仓库目录存在性
            raise ValueError(f"目标代码仓库路径不存在或不是目录：{root}")  # 抛出清晰错误

        repo_id = compute_repo_id(root)  # 计算仓库唯一标识

        def _emit(stage: str, message: str, current: int = 0, total: int = 0, extra: dict[str, Any] | None = None) -> None:
            """安全触发外部进度回调。"""
            if on_progress is None:  # 未传入回调时直接跳过
                return  # 无操作
            payload: dict[str, Any] = {  # 组装标准进度帧
                "stage": stage,  # 阶段标识（scanning / diffing / indexing / done）
                "message": message,  # 人类可读提示文案
                "current": current,  # 当前已处理数
                "total": total,  # 总计待处理数
                "percent": round((current / total) * 100, 1) if total > 0 else 0.0,  # 进度百分比
            }
            if extra:  # 合并附加字段
                payload.update(extra)  # 合并
            on_progress(payload)  # 回调通知调用方

        _emit("scanning", f"正在扫描仓库文件：{root.name} ...")  # 推送扫描阶段事件
        disk_files = scan_repo_files(root)  # 递归扫描全部可索引文件
        disk_rel_map: dict[str, Path] = {  # 构建相对路径 -> 绝对路径映射
            fp.relative_to(root).as_posix(): fp for fp in disk_files
        }

        # 读取已有索引指纹（全量重建时先清空该仓库所有旧向量点）
        existing_hashes: dict[str, str] = {}  # 已索引文件哈希映射
        if full_rebuild:  # 全量重建模式
            _emit("diffing", "全量重建模式：正在清理旧向量索引...")  # 推送清理状态
            self._delete_points_by_filter(self._repo_filter(repo_id))  # 清空该仓库旧点
        else:  # 增量更新模式
            _emit("diffing", "增量更新模式：正在比对文件 SHA-256 哈希...")  # 推送比对状态
            existing_hashes = self._load_existing_file_hashes(repo_id)  # 拉取已存哈希

        # 识别已删除文件并从 Qdrant 清理
        deleted_paths = sorted(set(existing_hashes.keys()) - set(disk_rel_map.keys()))  # 计算磁盘已删文件集合
        for del_rel in deleted_paths:  # 逐个清理已删除文件的向量点
            self._delete_points_by_filter(self._repo_filter(repo_id, file_path=del_rel))  # 按路径删除旧点

        # 比对磁盘文件与已索引哈希，划分新增、更新、跳过三类文件
        files_to_index: list[tuple[str, Path, bool]] = []  # (相对路径, 绝对路径, 是否为更新旧文件)
        skipped_files = 0  # 哈希未变直接跳过的文件计数
        for rel_path, abs_path in disk_rel_map.items():  # 遍历磁盘全部可索引文件
            try:  # 计算当前磁盘文件哈希
                cur_hash = compute_file_hash(abs_path.read_bytes())  # 读取字节并求 SHA-256
            except OSError:  # 跳过瞬时无法读取的文件
                continue  # 继续下一文件
            old_hash = existing_hashes.get(rel_path)  # 查询历史哈希
            if old_hash is not None and old_hash == cur_hash:  # 哈希完全一致，跳过不重算向量
                skipped_files += 1  # 跳过数加 1
                continue  # 无需重复切分与 Embedding
            files_to_index.append((rel_path, abs_path, old_hash is not None))  # 加入待切分与向量化队列

        added_files = 0  # 新增文件计数
        updated_files = 0  # 更新文件计数
        new_chunks_written = 0  # 本次新写入的代码块数量
        total_work = len(files_to_index)  # 本次实际需要计算向量的文件数
        collection_ready = False  # 标记本次建库是否已完成 Collection 维度校验

        for idx, (rel_path, abs_path, is_update) in enumerate(files_to_index, start=1):  # 逐文件执行 AST 切分与向量写入
            _emit("indexing", f"正在索引 ({idx}/{total_work})：{rel_path}", current=idx, total=total_work)  # 推送实时文件进度
            _, chunks = chunk_file(root, abs_path, repo_id=repo_id)  # AST / 语义切分
            if is_update:  # 若为修改文件，先清除旧代码块防止残留过期行号片段
                self._delete_points_by_filter(self._repo_filter(repo_id, file_path=rel_path))  # 删除旧点

            if chunks:  # 存在有效代码块时计算 Embedding 并 upsert 至 Qdrant
                texts = [build_embedding_text(c) for c in chunks]  # 构造富元数据向量化文本
                vectors = self.embedder.embed_texts(texts)  # 批量生成向量
                if not collection_ready and vectors:  # 首次拿到真实向量维度后确保集合就绪
                    self.ensure_collection(len(vectors[0]), recreate_if_mismatch=full_rebuild)  # 校验/创建集合
                    collection_ready = True  # 置位集合已就绪
                points = [  # 组装 Qdrant PointStruct 列表
                    models.PointStruct(
                        id=chunk.chunk_id,  # 确定性 UUIDv5 点 ID
                        vector=vec,  # 稠密语义向量
                        payload=chunk.to_payload(),  # 完整代码块与行号元数据
                    )
                    for chunk, vec in zip(chunks, vectors)  # 一一配对代码块与向量
                ]
                self.client.upsert(collection_name=self.collection_name, points=points, wait=True)  # 同步写入 Qdrant
                new_chunks_written += len(points)  # 累加写入块数

            if is_update:  # 更新统计计数
                updated_files += 1  # 更新数加 1
            else:  # 新增统计计数
                added_files += 1  # 新增数加 1

        # 统计当前仓库在 Qdrant 中的最终总块数与已索引文件数
        all_chunks = self.list_repo_chunks(root)  # 拉取当前仓库全部块用于汇总精确状态
        indexed_file_set = {c.file_path for c in all_chunks}  # 去重统计已索引文件数
        duration_ms = round((time.perf_counter() - started_at) * 1000, 1)  # 计算总耗时（毫秒）
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")  # 生成 UTC ISO 时间戳
        self._last_indexed_at[repo_id] = now_iso  # 缓存最近索引时间

        summary: dict[str, Any] = {  # 组装完整建库统计结果
            "repo_path": str(root),  # 仓库绝对路径
            "repo_id": repo_id,  # 仓库唯一 ID
            "collection": self.collection_name,  # Qdrant 集合名
            "full_rebuild": full_rebuild,  # 是否全量重建
            "total_files": len(disk_rel_map),  # 仓库当前可索引文件总数
            "indexed_files": len(indexed_file_set),  # 知识库中已索引文件数
            "added_files": added_files,  # 本次新增文件数
            "updated_files": updated_files,  # 本次更新文件数
            "deleted_files": len(deleted_paths),  # 本次清理已删除文件数
            "skipped_files": skipped_files,  # 本次哈希未变跳过文件数
            "written_chunks": new_chunks_written,  # 本次新写入代码块数
            "total_chunks": len(all_chunks),  # 仓库当前总代码块数
            "duration_ms": duration_ms,  # 本次耗时（毫秒）
            "last_indexed_at": now_iso,  # 最近建库时间
        }
        _emit("done", f"索引完成：共 {len(indexed_file_set)} 个文件 / {len(all_chunks)} 个代码块", current=total_work, total=total_work, extra={"summary": summary})  # 推送完成事件
        return summary  # 返回统计摘要

    def list_repo_chunks(
        self,
        repo_root: Path,  # 目标仓库路径
        *,
        path_prefix: str = "",  # 可选相对路径前缀过滤（如 backend/agent）
        language: str = "",  # 可选编程语言过滤
    ) -> list[CodeChunk]:
        """从 Qdrant 中读取指定仓库的全部代码块（供状态统计与 BM25 稀疏检索复用）。"""
        if not self.client.collection_exists(self.collection_name):  # 集合不存在直接返回空列表
            return []  # 返回空列表

        repo_id = compute_repo_id(repo_root.resolve())  # 计算仓库 ID
        clean_prefix = path_prefix.strip().replace("\\", "/").lstrip("./")  # 规范化路径前缀
        flt = self._repo_filter(repo_id, language=language.strip().lower() or None)  # 构造过滤条件

        chunks: list[CodeChunk] = []  # 初始化结果代码块列表
        offset: Any = None  # 分页游标
        while True:  # 循环滚动拉取全部匹配点
            points, next_offset = self.client.scroll(
                collection_name=self.collection_name,  # 集合名
                scroll_filter=flt,  # 过滤条件
                limit=256,  # 每页大小
                offset=offset,  # 游标
                with_payload=True,  # 需要完整 payload 还原 CodeChunk
                with_vectors=False,  # 无需拉回向量
            )
            for pt in points:  # 还原每个代码块对象
                if not pt.payload:  # 跳过无 payload 的异常点
                    continue  # 跳过
                chunk = CodeChunk.from_payload(pt.payload)  # 构造 CodeChunk
                if clean_prefix and not chunk.file_path.startswith(clean_prefix):  # 路径前缀过滤
                    continue  # 不匹配前缀则跳过
                chunks.append(chunk)  # 加入结果列表
            if next_offset is None or not points:  # 翻页完毕退出循环
                break  # 跳出
            offset = next_offset  # 推进游标
        return chunks  # 返回全部满足条件的代码块

    def get_index_status(self, repo_root: Path) -> dict[str, Any]:
        """查询指定仓库在 Qdrant 中的索引状态、文件数、代码块数与语言分布。"""
        root = repo_root.resolve()  # 规范化仓库路径
        repo_id = compute_repo_id(root)  # 计算仓库 ID
        base_status: dict[str, Any] = {  # 初始化状态响应结构
            "repo_path": str(root),  # 目标仓库路径
            "repo_id": repo_id,  # 仓库唯一 ID
            "collection": self.collection_name,  # Qdrant 集合名
            "qdrant_url": self.cfg.qdrant_url,  # Qdrant 地址
            "qdrant_connected": False,  # 是否成功连通 Qdrant
            "qdrant_error": "",  # 连接失败时的错误提示
            "embedding_provider": self.embedder.provider_name,  # 当前向量化提供方
            "embedding_model": self.embedder.model_name,  # 当前向量化模型名
            "rerank_enabled": self.cfg.rerank_enabled,  # 是否开启精排
            "indexed_files": 0,  # 已索引文件数
            "total_chunks": 0,  # 已索引代码块数
            "languages": {},  # 各语言代码块计数分布
            "last_indexed_at": self._last_indexed_at.get(repo_id, ""),  # 最近索引时间
        }
        try:  # 尝试连接 Qdrant 并统计当前仓库数据
            chunks = self.list_repo_chunks(root)  # 读取该仓库全部已索引块
            lang_counter = Counter(c.language for c in chunks)  # 统计语言分布
            file_set = {c.file_path for c in chunks}  # 统计唯一文件数
            base_status["qdrant_connected"] = True  # 标记连通正常
            base_status["indexed_files"] = len(file_set)  # 写入已索引文件数
            base_status["total_chunks"] = len(chunks)  # 写入总代码块数
            base_status["languages"] = dict(lang_counter.most_common())  # 写入按数量降序的语言分布
        except Exception as exc:  # Qdrant 未启动或网络异常时优雅降级返回错误说明
            base_status["qdrant_connected"] = False  # 标记未连通
            base_status["qdrant_error"] = f"{type(exc).__name__}: {exc}"  # 记录报错详情供前端展示指引
        return base_status  # 返回完整状态字典
