"""M4 分层长期记忆管理器：支持跨会话项目规范、测试命令与历史修 Bug 经验的自动提炼与语义召回。"""

from __future__ import annotations  # 启用延迟类型注解解析

import json  # 导入 JSON 模块解析工具调用参数
import re  # 导入正则模块识别测试/构建命令与用户约定指令
import uuid  # 导入 UUID 工具生成记忆主键
from pathlib import Path  # 导入 Path 类处理仓库路径
from typing import Any  # 导入通用类型注解

from sqlalchemy import select  # 导入 SQLAlchemy 2.0 查询构造器

from backend.db import DatabaseManager, ProjectMemory  # 导入数据库管理器与长期记忆 ORM 模型
from backend.db.models import utc_now  # 导入 UTC 时间工具
from backend.rag.chunker import compute_repo_id  # 复用仓库短 ID 计算函数
from backend.rag.embeddings import tokenize_code_text  # 复用中英文与代码标识符分词器

# 识别常见测试与构建命令的正则模式（自动沉淀为项目测试命令约定）
_TEST_CMD_RE = re.compile(
    r"\b(pytest|unittest|npm\s+(?:run\s+)?(?:test|build|lint)|pnpm\s+test|vitest|jest|cargo\s+test|go\s+test)\b",
    re.IGNORECASE,
)  # 匹配常见测试/构建命令

# 识别用户明确表达“记住/规范/约定”类指令的关键词
_CONVENTION_HINTS = ("记住", "规范", "约定", "必须使用", "总是使用", "不要使用", "注意以后", "项目要求")  # 约定触发词


def _format_iso(dt: Any) -> str:
    """将数据库 UTC datetime 格式化为带 Z 后缀的标准 ISO-8601 字符串。"""
    return dt.isoformat() + "Z" if dt is not None else ""  # 统一输出 UTC ISO 格式


class LongTermMemoryManager:
    """跨会话项目长期记忆引擎（按 repo_id 隔离存储于关系型数据库）。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        """注入数据库管理器实例。"""
        self.db_manager = db_manager  # 绑定数据库事务管理器

    def save_memory(
        self,
        repo_root: Path,  # 目标代码仓库根目录
        *,
        category: str,  # 类别：test_command / convention / bugfix_lesson / architecture
        title: str,  # 简短标题（同仓库同类下用于幂等去重更新）
        content: str,  # 详细记忆内容
        source_session_id: str = "",  # 来源会话 ID
    ) -> dict[str, Any]:
        """写入或幂等更新一条项目长期记忆，返回标准化字典 DTO。"""
        root = repo_root.resolve()  # 规范化仓库路径
        repo_id = compute_repo_id(root)  # 计算仓库短 ID
        clean_cat = (category or "convention").strip().lower()  # 规范化类别
        clean_title = title.strip()[:180]  # 截断过长标题
        clean_content = content.strip()  # 清理正文空白

        with self.db_manager.session_scope() as db:  # 开启事务
            stmt = select(ProjectMemory).where(  # 按 repo_id + category + title 幂等查找已有记录
                ProjectMemory.repo_id == repo_id,
                ProjectMemory.category == clean_cat,
                ProjectMemory.title == clean_title,
            )
            existing = db.scalars(stmt).first()  # 查询首条匹配
            if existing is not None:  # 已存在则原地更新内容与活跃时间，避免重复刷屏
                existing.content = clean_content  # 更新内容
                existing.repo_path = str(root)  # 刷新路径
                if source_session_id:  # 更新来源会话
                    existing.source_session_id = source_session_id
                existing.updated_at = utc_now()  # 刷新更新时间
                db.flush()  # 刷新事务
                return self._to_dict(existing)  # 返回更新后记录

            record = ProjectMemory(  # 新建长期记忆实体
                id=f"mem_{uuid.uuid4().hex[:14]}",
                repo_id=repo_id,
                repo_path=str(root),
                category=clean_cat,
                title=clean_title,
                content=clean_content,
                source_session_id=source_session_id,
                hit_count=0,
                created_at=utc_now(),
                updated_at=utc_now(),
            )
            db.add(record)  # 加入事务
            db.flush()  # 刷新落库
            return self._to_dict(record)  # 返回新建 DTO

    def list_memories(
        self,
        repo_root: Path,  # 目标仓库路径
        *,
        category: str | None = None,  # 可选按类别过滤
        limit: int = 50,  # 最大返回条数
    ) -> list[dict[str, Any]]:
        """按最近更新时间倒序查询指定仓库的全部长期记忆。"""
        repo_id = compute_repo_id(repo_root.resolve())  # 计算仓库短 ID
        with self.db_manager.session_scope() as db:  # 开启只读事务
            stmt = select(ProjectMemory).where(ProjectMemory.repo_id == repo_id)  # 限定当前仓库
            if category:  # 可选类别过滤
                stmt = stmt.where(ProjectMemory.category == category.strip().lower())  # 追加类别条件
            stmt = stmt.order_by(ProjectMemory.updated_at.desc()).limit(max(1, min(limit, 200)))  # 倒序限条
            rows = list(db.scalars(stmt).all())  # 执行查询
            return [self._to_dict(r) for r in rows]  # 转为 DTO 列表

    def delete_memory(self, memory_id: str) -> bool:
        """按主键删除单条项目长期记忆，返回是否命中删除。"""
        with self.db_manager.session_scope() as db:  # 开启事务
            record = db.get(ProjectMemory, memory_id)  # 主键查询
            if record is None:  # 不存在返回 False
                return False  # 未命中
            db.delete(record)  # 删除记录
            db.flush()  # 刷新事务
            return True  # 删除成功

    def recall_memories(
        self,
        repo_root: Path,  # 目标代码仓库路径
        query: str,  # 当前用户提问（用于按词元重叠度排序相关性）
        *,
        top_k: int = 5,  # 最多召回条数
    ) -> list[dict[str, Any]]:
        """结合词元相关性与类别基础优先级，召回当前仓库最相关的长期记忆并累加命中计数。"""
        repo_id = compute_repo_id(repo_root.resolve())  # 计算仓库短 ID
        query_tokens = set(tokenize_code_text(query))  # 对提问分词去重

        # 类别基础权重：测试命令与规范具有高通用性，即使提问未显式提及也应优先保留
        cat_base_weight = {
            "test_command": 0.45,  # 测试/构建命令约定权重最高
            "convention": 0.40,  # 项目通用规范权重次之
            "bugfix_lesson": 0.30,  # 历史修 Bug 经验
            "architecture": 0.25,  # 架构要点
        }

        with self.db_manager.session_scope() as db:  # 开启事务（同时更新 hit_count）
            stmt = (  # 读取该仓库全部记忆（单仓库通常几十条内，内存精排极快）
                select(ProjectMemory)
                .where(ProjectMemory.repo_id == repo_id)
                .order_by(ProjectMemory.updated_at.desc())
                .limit(100)
            )
            rows = list(db.scalars(stmt).all())  # 加载候选记忆
            if not rows:  # 尚无长期记忆直接返回空
                return []

            scored: list[tuple[float, ProjectMemory]] = []  # (综合分, 记录) 列表
            for row in rows:  # 逐条计算综合相关性得分
                mem_tokens = set(tokenize_code_text(f"{row.title} {row.content}"))  # 记忆文本词袋
                overlap = len(query_tokens & mem_tokens) / max(1, len(query_tokens)) if query_tokens else 0.0  # 词元重合率
                score = cat_base_weight.get(row.category, 0.20) + 1.2 * overlap  # 合成基础分与重合分
                scored.append((score, row))  # 写入待排序列表

            scored.sort(key=lambda item: item[0], reverse=True)  # 按相关性降序排列
            selected = [row for _, row in scored[: max(1, top_k)]]  # 截取 Top-K
            for row in selected:  # 累加召回命中次数便于可观测性统计
                row.hit_count += 1  # 命中数加 1
            db.flush()  # 刷新落库
            return [self._to_dict(r) for r in selected]  # 返回召回结果

    @staticmethod
    def format_memories_for_prompt(memories: list[dict[str, Any]]) -> str:
        """将召回的长期记忆列表格式化为可注入 System Prompt 的精简 Markdown 段落。"""
        if not memories:  # 无召回记录返回空串
            return ""  # 不增加多余 Prompt 噪声
        cat_labels = {  # 类别中文展示名映射
            "test_command": "测试/构建命令",
            "convention": "项目规范",
            "bugfix_lesson": "历史排坑经验",
            "architecture": "架构要点",
        }
        lines = ["以下是本仓库跨会话沉淀的长期记忆（请在回答、改代码或跑测试时优先遵守）："]  # 引导语
        for mem in memories:  # 逐条格式化
            label = cat_labels.get(mem.get("category", ""), "经验")  # 类别标签
            lines.append(f"- [{label}] **{mem['title']}**：{mem['content']}")  # 紧凑列表项
        return "\n".join(lines)  # 拼装返回

    def extract_from_turn(
        self,
        repo_root: Path,  # 目标仓库路径
        *,
        session_id: str,  # 当前会话 ID
        user_message: str,  # 本轮用户提问
        turn_messages: list[dict[str, Any]],  # 本轮完整对话与工具轨迹
    ) -> list[dict[str, Any]]:
        """任务完成后自动从本轮工具轨迹与用户约定中提炼有价值的长期记忆并持久化。"""
        saved: list[dict[str, Any]] = []  # 记录本次新沉淀/更新的记忆列表

        # 1. 识别用户显式给出的项目规范/约定指令
        clean_user = user_message.strip()  # 清理首尾空白
        if clean_user and any(h in clean_user for h in _CONVENTION_HINTS):  # 命中约定触发词
            title = clean_user[:40] + ("..." if len(clean_user) > 40 else "")  # 提炼简短标题
            saved.append(
                self.save_memory(
                    repo_root,
                    category="convention",
                    title=f"用户约定：{title}",
                    content=clean_user[:500],
                    source_session_id=session_id,
                )
            )

        # 2. 扫描本轮成功执行的 run_shell（测试/构建命令）与 edit_file（修 Bug 经验）
        call_args_by_id: dict[str, tuple[str, dict[str, Any]]] = {}  # call_id -> (工具名, 入参字典)
        for msg in turn_messages:  # 第 1 遍收集工具入参
            if msg.get("role") == "assistant" and msg.get("tool_calls"):  # 助手工具调用
                for tc in msg["tool_calls"]:  # 遍历每条调用
                    cid = str(tc.get("id", ""))  # 调用 ID
                    fn = tc.get("function", {}) or {}  # 函数体
                    fname = str(fn.get("name", ""))  # 工具名
                    raw_a = fn.get("arguments", "{}")  # 原始参数
                    try:  # 反序列化参数
                        parsed = json.loads(raw_a) if isinstance(raw_a, str) else dict(raw_a)
                    except Exception:  # 容错空字典
                        parsed = {}
                    call_args_by_id[cid] = (fname, parsed)  # 登记映射

        for msg in turn_messages:  # 第 2 遍结合工具 Observation 提炼已验证成功的经验
            if msg.get("role") != "tool":  # 仅处理工具返回
                continue
            cid = str(msg.get("tool_call_id", ""))  # 对应调用 ID
            out_text = str(msg.get("content") or "")  # 工具输出文本
            fname, args = call_args_by_id.get(cid, (str(msg.get("name") or ""), {}))  # 取回入参

            # 2.1 成功通过（退出码：0）的测试/构建命令自动沉淀为项目测试命令约定
            if fname == "run_shell" and "退出码：0" in out_text:  # 验证通过的终端命令
                cmd = str(args.get("command") or "").strip()  # 提取命令原文
                if cmd and _TEST_CMD_RE.search(cmd):  # 命中测试/构建命令模式
                    saved.append(
                        self.save_memory(
                            repo_root,
                            category="test_command",
                            title="已验证可用的项目测试/构建命令",
                            content=f"在本仓库根目录可直接运行 `{cmd}` 进行验证（最近一次执行退出码为 0）。",
                            source_session_id=session_id,
                        )
                    )

            # 2.2 成功修改文件的记录沉淀为历史修复经验
            if fname == "edit_file" and "已成功修改文件" in out_text:  # 成功落盘的代码修改
                rel_path = str(args.get("path") or "").strip()  # 被修改文件相对路径
                if rel_path:  # 非空路径时记录修复经验
                    goal_preview = clean_user[:120] + ("..." if len(clean_user) > 120 else "")  # 关联任务背景
                    saved.append(
                        self.save_memory(
                            repo_root,
                            category="bugfix_lesson",
                            title=f"修改经验：{rel_path}",
                            content=f"针对需求「{goal_preview}」，已通过修改 `{rel_path}` 完成修复。",
                            source_session_id=session_id,
                        )
                    )

        return saved  # 返回本次提炼出的全部长期记忆

    @staticmethod
    def _to_dict(record: ProjectMemory) -> dict[str, Any]:
        """将 ProjectMemory ORM 实体转换为标准 DTO 字典。"""
        return {  # 组装返回结构
            "id": record.id,  # 记忆主键
            "repo_id": record.repo_id,  # 仓库短 ID
            "repo_path": record.repo_path,  # 仓库绝对路径
            "category": record.category,  # 记忆类别
            "title": record.title,  # 记忆标题
            "content": record.content,  # 记忆正文
            "source_session_id": record.source_session_id,  # 来源会话 ID
            "hit_count": record.hit_count,  # 累计召回次数
            "created_at": _format_iso(record.created_at),  # 创建时间 ISO
            "updated_at": _format_iso(record.updated_at),  # 更新时间 ISO
        }
