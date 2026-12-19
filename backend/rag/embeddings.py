"""代码向量化（Embedding）抽象层：同时支持 OpenAI 兼容远程接口与零依赖本地确定性向量器。"""

from __future__ import annotations  # 启用延迟类型注解解析

import hashlib  # 导入哈希模块用于本地特征哈希映射
import math  # 导入数学模块用于 L2 归一化与对数词频缩放
import re  # 导入正则模块用于代码标识符分词
from abc import ABC, abstractmethod  # 导入抽象基类定义统一向量化接口

from openai import OpenAI  # 导入 OpenAI 同步客户端用于调用兼容 Embeddings 接口

from backend.config import Settings  # 导入全局配置类

# 匹配英文标识符、数字或连续中文汉字的分词正则
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")  # 提取中英文与标识符词元
# 驼峰命名拆分正则（如 ChatService -> Chat Service）
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")  # 识别小写/数字与大写边界


def tokenize_code_text(text: str) -> list[str]:
    """面向源码与中文业务描述的统一分词器（支持驼峰、蛇形拆词与中文双字切分）。"""
    if not text:  # 空文本直接返回空词表
        return []  # 返回空列表
    tokens: list[str] = []  # 初始化输出词元列表
    for raw in _TOKEN_RE.findall(text):  # 遍历每个正则命中的原始片段
        if "\u4e00" <= raw[0] <= "\u9fff":  # 中文连续字符串
            tokens.append(raw)  # 保留完整中文词组
            if len(raw) >= 2:  # 对长度 >=2 的中文追加双字 Bi-gram 提升模糊业务召回
                for i in range(len(raw) - 1):  # 滑动窗口取相邻两字
                    tokens.append(raw[i : i + 2])  # 加入双字词元
            else:  # 单字直接保留
                tokens.append(raw)  # 加入单字
        else:  # 英文 / 数字 / 代码标识符
            lower_full = raw.lower()  # 完整小写标识符
            tokens.append(lower_full)  # 保留原标识符以利精确符号命中
            # 拆解蛇形与驼峰子词（如 run_agent_loop / ChatService -> run, agent, loop / chat, service）
            split_camel = _CAMEL_RE.sub(r"\1 \2", raw).replace("_", " ")  # 替换分隔符为空格
            parts = [p.lower() for p in split_camel.split() if len(p) >= 2]  # 过滤单字符噪声
            if len(parts) > 1:  # 若拆分出多个有意义子词则一并加入
                tokens.extend(parts)  # 追加子词提升语义泛化
    return tokens  # 返回完整词元列表


class BaseEmbedder(ABC):
    """向量化器抽象基类：定义统一的名称、维度探测与批量向量化接口。"""

    provider_name: str = "base"  # 向量化提供方名称
    model_name: str = "base"  # 向量化模型名称

    @abstractmethod
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """将一组文本批量转换为等长浮点向量列表。"""

    def embed_query(self, query: str) -> list[float]:
        """将单条检索查询文本转换为向量。"""
        vectors = self.embed_texts([query])  # 复用批量接口编码单条查询
        return vectors[0] if vectors else []  # 返回首条向量


class LocalHashEmbedder(BaseEmbedder):
    """零外部依赖的本地代码特征哈希向量器（384 维 L2 归一化，支持余弦检索与离线测试）。"""

    def __init__(self, dim: int = 384) -> None:
        """初始化固定维度本地特征向量器。"""
        self.dim = dim  # 向量维度（默认 384 维，兼顾区分度与 Qdrant 写入速度）
        self.provider_name = "local"  # 标记为本地向量化器
        self.model_name = f"local-code-hash-{dim}d"  # 展示用模型名

    def _encode_one(self, text: str) -> list[float]:
        """将单条文本通过多特征哈希投影为 L2 归一化稠密向量。"""
        vec = [0.0] * self.dim  # 初始化全零向量
        tokens = tokenize_code_text(text)  # 使用代码专用分词器切词
        if not tokens:  # 空文本返回极小安全向量避免零向量余弦异常
            vec[0] = 1.0  # 置首维为 1.0
            return vec  # 返回兜底单位向量

        # 统计词频并做次线性缩放（1 + log(tf)），压制高频样板关键字权重
        tf_map: dict[str, int] = {}  # 词频统计字典
        for tok in tokens:  # 遍历全部词元
            tf_map[tok] = tf_map.get(tok, 0) + 1  # 累加频次

        for tok, freq in tf_map.items():  # 将每个词元及字符三元组哈希投影到固定维度
            weight = 1.0 + math.log(freq)  # 对数词频权重
            digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()  # 快速确定性哈希
            bucket = int.from_bytes(digest[:4], "little") % self.dim  # 映射到目标槽位
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0  # 随机正负符号哈希（Signed Hashing 降低碰撞偏差）
            vec[bucket] += sign * weight  # 累加带符号权重

            # 对较长词元补充字符 3-gram 特征，增强拼写相近词与中文字串泛化
            if len(tok) >= 4:
                for i in range(len(tok) - 2):  # 滑动提取 3-gram
                    gram = f"~{tok[i:i+3]}"  # 构造三元组特征键
                    g_digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()  # 计算哈希
                    g_bucket = int.from_bytes(g_digest[:4], "little") % self.dim  # 映射槽位
                    g_sign = 1.0 if (g_digest[4] & 1) == 0 else -1.0  # 符号位
                    vec[g_bucket] += g_sign * (0.35 * weight)  # 以较低权重累加 3-gram

        norm = math.sqrt(sum(v * v for v in vec))  # 计算 L2 范数
        if norm <= 1e-12:  # 防止极端哈希完全抵消导致除零
            vec[0] = 1.0  # 兜底设为单位向量
            return vec  # 返回兜底向量
        return [v / norm for v in vec]  # 返回单位球面归一化向量

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """批量将文本列表编码为固定维度归一化向量列表。"""
        return [self._encode_one(t) for t in texts]  # 逐条编码返回


class OpenAIEmbedder(BaseEmbedder):
    """基于 OpenAI 兼容 `/embeddings` 接口的远程向量化器（支持 OpenAI / 通义 / 智谱 / Ollama）。"""

    def __init__(
        self,
        *,
        api_key: str,  # 接口密钥
        base_url: str,  # 兼容接口 Base URL
        model: str,  # Embedding 模型名
        batch_size: int = 32,  # 每批最多发送条数
    ) -> None:
        """初始化 OpenAI 兼容远程 Embedding 客户端。"""
        self.provider_name = "openai"  # 标记提供方
        self.model_name = model  # 记录模型名
        self.batch_size = max(1, batch_size)  # 保障批量大小至少为 1
        self._client = OpenAI(api_key=api_key, base_url=base_url)  # 初始化同步客户端

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """按 batch_size 分批调用远程 Embeddings 接口并返回全部向量。"""
        if not texts:  # 空输入直接返回空列表
            return []  # 返回空列表
        all_vectors: list[list[float]] = []  # 汇总结果向量列表
        for start in range(0, len(texts), self.batch_size):  # 按批次切片调用
            batch = [t if t.strip() else " " for t in texts[start : start + self.batch_size]]  # 防止空串触发接口 400
            resp = self._client.embeddings.create(model=self.model_name, input=batch)  # 发起批量 Embedding 请求
            sorted_data = sorted(resp.data, key=lambda item: item.index)  # 按返回 index 严格保序
            all_vectors.extend(list(item.embedding) for item in sorted_data)  # 收集浮点向量
        return all_vectors  # 返回完整向量列表


def create_embedder(cfg: Settings) -> BaseEmbedder:
    """根据全局配置自动选择远程 OpenAI 兼容向量器或本地零依赖向量器。"""
    mode = (cfg.embedding_provider or "auto").strip().lower()  # 读取规范化模式
    explicit_key = cfg.embedding_api_key.strip()  # 读取独立 Embedding 密钥
    effective_key = explicit_key or (cfg.llm_api_key.strip() if mode == "openai" else "")  # 按模式决定有效密钥
    effective_url = cfg.embedding_base_url.strip() or cfg.llm_base_url.strip()  # 解析接口 Base URL

    if mode == "openai" and effective_key and effective_key != "your_api_key_here":  # 显式指定远程模式且有密钥
        return OpenAIEmbedder(  # 返回远程 OpenAI 兼容向量化器
            api_key=effective_key,
            base_url=effective_url,
            model=cfg.embedding_model,
            batch_size=cfg.embedding_batch_size,
        )
    if mode == "auto" and explicit_key and explicit_key != "your_api_key_here":  # 自动模式且配置了专用 Embedding Key
        return OpenAIEmbedder(  # 优先使用用户显式配置的远程 Embedding
            api_key=explicit_key,
            base_url=effective_url,
            model=cfg.embedding_model,
            batch_size=cfg.embedding_batch_size,
        )
    return LocalHashEmbedder()  # 默认降级为开箱即用的本地代码特征哈希向量器
