"""对话持久化业务逻辑层（Service）：负责会话建档、实时落库以及 LLM / UI 双视图还原。"""

from __future__ import annotations  # 启用延迟类型注解解析

import json  # 导入 JSON 解析模块用于从历史 update_plan 工具入参还原步骤清单
from typing import Any  # 导入通用类型注解

from backend.db import ChatMessage, ChatSession, DatabaseManager  # 导入数据库管理器与 ORM 实体
from backend.repository import ApprovalRepository, ChatRepository  # 导入底层数据访问对象


def _build_session_title(first_message: str, max_len: int = 36) -> str:
    """从首条用户提问中提炼清爽单行标题，超长时优雅截断。"""
    compact = " ".join(first_message.strip().split())  # 合并多行与多余空格为单行文本
    if not compact:  # 兜底处理纯空白输入
        return "新对话"  # 默认标题
    if len(compact) <= max_len:  # 未超长直接返回
        return compact  # 返回原文
    return compact[:max_len].rstrip() + "..."  # 截断并追加省略号


def _format_iso(dt: Any) -> str:
    """将数据库 UTC datetime 格式化为带 Z 后缀的标准 ISO-8601 字符串，便于前端本地化展示。"""
    return dt.isoformat() + "Z" if dt is not None else ""  # 统一输出 UTC ISO 字符串


class ChatService:
    """企业级对话服务：桥接控制层、Agent 执行循环与数据库仓储。"""

    def __init__(
        self,
        db_manager: DatabaseManager,
        repo: ChatRepository | None = None,
        approval_repo: ApprovalRepository | None = None,
    ) -> None:
        """注入数据库管理器与仓储实例，便于单元测试隔离替换。"""
        self.db_manager = db_manager  # 数据库引擎与事务管理器
        self.repo = repo or ChatRepository()  # 对话数据访问层实例
        self.approval_repo = approval_repo or ApprovalRepository()  # 审批数据访问层实例

    def ensure_session(
        self,
        *,
        session_id: str,  # 前端传入的会话唯一 ID
        first_message: str,  # 本轮用户提问文本（新建会话时用于生成标题）
        repo_path: str,  # 目标代码仓库路径
        model_name: str,  # 当前大模型名称
    ) -> dict[str, Any]:
        """确保活跃会话已落库（不存在则自动创建并生成标题），返回会话摘要字典。"""
        with self.db_manager.session_scope() as db:  # 开启标准事务作用域
            record = self.repo.get_active_session(db, session_id)  # 查询是否已存在活跃会话
            if record is None:  # 首次发言，自动创建会话主记录
                title = _build_session_title(first_message)  # 根据首句提炼标题
                record = self.repo.create_session(  # 落库新建会话
                    db,
                    session_id=session_id,
                    title=title,
                    repo_path=repo_path,
                    model_name=model_name,
                )
            else:  # 已存在会话时同步刷新仓库路径与模型记录
                if repo_path and record.repo_path != repo_path:  # 若用户切换了仓库路径
                    record.repo_path = repo_path  # 更新绑定仓库
                if model_name and record.model_name != model_name:  # 若切换了模型
                    record.model_name = model_name  # 更新模型记录
            return self._session_to_dict(record)  # 转为标准 DTO 字典返回

    def create_empty_session(
        self,
        *,
        session_id: str,  # 新会话 ID
        title: str = "新对话",  # 初始标题
        repo_path: str = "",  # 初始仓库路径
        model_name: str = "",  # 初始模型名称
    ) -> dict[str, Any]:
        """显式创建一个空会话主记录，供 POST /api/sessions 使用。"""
        with self.db_manager.session_scope() as db:  # 开启事务
            existing = self.repo.get_active_session(db, session_id)  # 幂等检查
            if existing is not None:  # 若已存在直接返回
                return self._session_to_dict(existing)  # 返回现有摘要
            record = self.repo.create_session(  # 创建新会话
                db,
                session_id=session_id,
                title=title.strip() or "新对话",
                repo_path=repo_path,
                model_name=model_name,
            )
            return self._session_to_dict(record)  # 返回新会话摘要

    def list_sessions(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """分页查询活跃历史会话列表及总数，供左侧边栏渲染。"""
        with self.db_manager.session_scope() as db:  # 开启只读查询事务
            records = self.repo.list_active_sessions(db, limit=limit, offset=offset)  # 分页拉取列表
            total = self.repo.count_active_sessions(db)  # 查询总条数
            return {  # 组装分页响应
                "items": [self._session_to_dict(r) for r in records],  # 会话摘要数组
                "total": total,  # 活跃会话总数
            }

    def rename_session(self, session_id: str, title: str) -> dict[str, Any] | None:
        """重命名指定活跃会话，不存在时返回 None。"""
        clean_title = title.strip()  # 去除首尾空白
        with self.db_manager.session_scope() as db:  # 开启事务
            record = self.repo.rename_session(db, session_id, clean_title)  # 执行改名
            return self._session_to_dict(record) if record is not None else None  # 转换返回

    def delete_session(self, session_id: str) -> bool:
        """软删除指定会话，返回是否成功命中并删除。"""
        with self.db_manager.session_scope() as db:  # 开启事务
            return self.repo.soft_delete_session(db, session_id)  # 执行软删除

    def record_user_message(self, *, session_id: str, turn_id: str, content: str) -> None:
        """立即持久化用户提问消息（防中途断网丢消息）。"""
        with self.db_manager.session_scope() as db:  # 开启事务落库
            self.repo.append_message(  # 追加 user 消息
                db,
                session_id=session_id,
                turn_id=turn_id,
                role="user",
                content=content,
            )

    def record_assistant_step(
        self,
        *,
        session_id: str,  # 会话 ID
        turn_id: str,  # 轮次 ID
        step: int,  # 当前推理步号
        content: str | None,  # 助手输出正文或中间思考
        reasoning_content: str | None = None,  # 深度思考模型思维链
        tool_calls: list[dict[str, Any]] | None = None,  # 本步发起的工具调用列表
        usage: dict[str, int] | None = None,  # Token 消耗字典
        elapsed_s: float | None = None,  # 最终回复步骤的总耗时（秒）
    ) -> None:
        """实时持久化每一步助手输出（含思维链与 tool_calls 协议体）。"""
        token_info = usage or {}  # 兜底空字典
        with self.db_manager.session_scope() as db:  # 开启事务落库
            self.repo.append_message(  # 追加 assistant 消息
                db,
                session_id=session_id,
                turn_id=turn_id,
                role="assistant",
                content=content,
                reasoning_content=reasoning_content or None,
                tool_calls_json=tool_calls or None,
                step=step,
                prompt_tokens=int(token_info.get("prompt_tokens", 0) or 0),
                completion_tokens=int(token_info.get("completion_tokens", 0) or 0),
                total_tokens=int(token_info.get("total_tokens", 0) or 0),
                elapsed_s=elapsed_s,
            )

    def record_tool_result(
        self,
        *,
        session_id: str,  # 会话 ID
        turn_id: str,  # 轮次 ID
        step: int,  # 所属步号
        call_id: str,  # 工具调用唯一 ID
        tool_name: str,  # 工具名称
        ok: bool,  # 执行是否成功
        output: str,  # Observation 输出文本
        duration_ms: float,  # 执行耗时（毫秒）
    ) -> None:
        """实时持久化单次工具执行结果与耗时指标。"""
        with self.db_manager.session_scope() as db:  # 开启事务落库
            self.repo.append_message(  # 追加 tool 消息
                db,
                session_id=session_id,
                turn_id=turn_id,
                role="tool",
                content=output,
                tool_call_id=call_id,
                tool_name=tool_name,
                tool_ok=ok,
                duration_ms=duration_ms,
                step=step,
            )

    def load_llm_messages(self, session_id: str) -> list[dict[str, Any]]:
        """视图 1：从数据库完整还原供大模型多轮推理使用的标准 OpenAI messages 列表。"""
        with self.db_manager.session_scope() as db:  # 开启查询事务
            rows = self.repo.list_messages(db, session_id)  # 按 seq 升序读取全部历史行

        llm_messages: list[dict[str, Any]] = []  # 初始化模型上下文消息列表
        for row in rows:  # 按角色还原为严格合法的 OpenAI 协议消息
            if row.role == "user":  # 用户消息
                llm_messages.append({"role": "user", "content": row.content or ""})
            elif row.role == "assistant":  # 助手消息（区分带 tool_calls 与纯回复）
                msg: dict[str, Any] = {"role": "assistant", "content": row.content}  # 组装基础字段
                if row.tool_calls_json:  # 带工具调用意图时挂载 tool_calls
                    msg["tool_calls"] = row.tool_calls_json  # 还原完整调用列表
                    if not msg["content"]:  # 无过渡文本时按协议置为 None
                        msg["content"] = None
                else:  # 纯文本回复兜底为空字符串而非 None
                    msg["content"] = row.content or ""
                llm_messages.append(msg)  # 加入列表
            elif row.role == "tool":  # 工具观察结果消息
                llm_messages.append(
                    {
                        "role": "tool",  # 角色固定为 tool
                        "tool_call_id": row.tool_call_id or "",  # 对应调用 ID
                        "name": row.tool_name or "",  # 工具名称
                        "content": row.content or "",  # 工具返回 Observation
                    }
                )
        return llm_messages  # 返回可直接传入 Agent Loop 的上下文列表

    def get_session_detail(self, session_id: str) -> dict[str, Any] | None:
        """视图 2：查询会话元信息并聚合还原前端展示消息（含三层折叠思考过程、工具详情与耗时）。"""
        with self.db_manager.session_scope() as db:  # 开启查询事务
            session_record = self.repo.get_active_session(db, session_id)  # 查询活跃会话
            if session_record is None:  # 会话不存在或已删除
                return None  # 返回 None 供控制层报 404
            rows = self.repo.list_messages(db, session_id)  # 按 seq 升序加载全部明细行
            pending_approvals = self.approval_repo.list_by_session(db, session_id, status="pending")  # 查询未处理的待审批项
            pending_by_turn = {  # 按 turn_id 索引待审批项，刷新页面后依然可直接审批恢复
                rec.turn_id: {
                    "approval_id": rec.id,
                    "session_id": rec.session_id,
                    "turn_id": rec.turn_id,
                    "step": rec.step,
                    "call_id": rec.call_id,
                    "tool_name": rec.tool_name,
                    "arguments": rec.arguments_text,
                    "preview": rec.preview_json or {},
                    "repo_path": rec.repo_path,
                    "status": rec.status,
                }
                for rec in pending_approvals
            }
            session_dto = self._session_to_dict(session_record)  # 转换主表元数据

        ui_messages = self._aggregate_ui_messages(rows, pending_by_turn=pending_by_turn)  # 聚合还原前端可视化气泡列表
        return {  # 返回会话详情响应
            "session": session_dto,  # 会话摘要信息
            "messages": ui_messages,  # 前端可直接渲染的消息列表
        }

    @staticmethod
    def _aggregate_ui_messages(
        rows: list[ChatMessage],
        *,
        pending_by_turn: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """将数据库中按 step/tool 拆存的明细行，按 turn_id 聚合还原为前端 ChatMessage 列表。"""
        ui_messages: list[dict[str, Any]] = []  # 最终渲染消息数组
        pending_map = pending_by_turn or {}  # 轮次待审批映射
        # 按 turn_id 缓存每轮对应的助手气泡及 call_id -> toolItem 索引，保证顺序还原
        assistant_by_turn: dict[str, dict[str, Any]] = {}  # 轮次 ID 到助手消息字典的映射
        tool_index_by_turn: dict[str, dict[str, dict[str, Any]]] = {}  # 轮次内工具卡片快速查找表

        def _ensure_assistant_bubble(turn_id: str, row_id: int) -> dict[str, Any]:
            """获取或新建指定 turn_id 的助手渲染气泡。"""
            existing = assistant_by_turn.get(turn_id)  # 查找已有气泡
            if existing is not None:  # 已存在直接复用
                return existing
            bubble: dict[str, Any] = {  # 构造与前端 App.vue 完全一致的助手消息结构
                "id": f"a_{turn_id}_{row_id}",  # 唯一渲染键
                "role": "assistant",  # 角色：助手
                "streaming": False,  # 历史回放默认非流式态（折叠面板自动收起）
                "statusText": "",  # 无进行中状态
                "elapsedSec": 0.0,  # 总耗时（秒）
                "planSteps": [],  # M3 动态步骤清单（常驻进度卡片）
                "pendingApproval": None,  # M3 待人工审批卡片（挂起未决策时非空）
                "processItems": [],  # 三层折叠面板内的思维链、过渡思考与工具明细
                "finalText": "",  # 最终 Markdown 回答正文
                "error": "",  # 错误信息
                "meta": {  # 底部汇总统计指标
                    "steps": 0,  # 最大步数
                    "tool_calls": 0,  # 工具调用次数
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},  # Token 累计
                },
            }
            assistant_by_turn[turn_id] = bubble  # 登记轮次映射
            tool_index_by_turn[turn_id] = {}  # 初始化本轮工具映射
            ui_messages.append(bubble)  # 按出现顺序插入消息流
            return bubble  # 返回新建气泡

        for row in rows:  # 严格按 seq 顺序回放每一条落库记录
            if row.role == "user":  # 用户提问直接映射为用户气泡
                ui_messages.append(
                    {
                        "id": f"u_{row.id}",  # 唯一键
                        "role": "user",  # 角色：用户
                        "text": row.content or "",  # 提问原文
                    }
                )
                continue  # 处理下一条

            bubble = _ensure_assistant_bubble(row.turn_id, row.id)  # 获取本轮助手气泡
            if row.role == "assistant":  # 回放某一步模型输出
                step_no = row.step or 1  # 当前步号
                bubble["meta"]["steps"] = max(bubble["meta"]["steps"], step_no)  # 更新本轮最大推理步数
                bubble["meta"]["usage"]["prompt_tokens"] += row.prompt_tokens  # 累加输入 Token
                bubble["meta"]["usage"]["completion_tokens"] += row.completion_tokens  # 累加输出 Token
                bubble["meta"]["usage"]["total_tokens"] += row.total_tokens  # 累加总 Token

                if row.reasoning_content:  # 还原深度思考思维链片段
                    bubble["processItems"].append(
                        {
                            "type": "reasoning",  # 深度思考类型
                            "step": step_no,  # 所属步号
                            "content": row.reasoning_content,  # 思维链正文
                        }
                    )

                if row.tool_calls_json:  # 本步发起了工具调用：过渡文本归入 thought，工具逐条建项
                    if row.content and row.content.strip():  # 还原调用工具前的过渡思考说明
                        bubble["processItems"].append(
                            {
                                "type": "thought",  # 中间思考类型
                                "step": step_no,  # 步号
                                "content": row.content.strip(),  # 思考内容
                            }
                        )
                    for tc in row.tool_calls_json:  # 遍历本步发起的每个工具调用
                        call_id = tc.get("id", "")  # 调用唯一 ID
                        fn = tc.get("function", {}) or {}  # 函数定义字典
                        fn_name = fn.get("name", "")  # 工具名称
                        fn_args = fn.get("arguments", "{}")  # 原始入参 JSON
                        # 若为动态步骤规划工具 `update_plan`，同步还原最新步骤进度清单
                        if fn_name == "update_plan":
                            try:  # 安全解析 steps 数组
                                parsed_plan = json.loads(fn_args) if isinstance(fn_args, str) else fn_args
                                if isinstance(parsed_plan, dict) and isinstance(parsed_plan.get("steps"), list):
                                    bubble["planSteps"] = [
                                        {"title": str(s.get("title", "")), "status": str(s.get("status", "pending"))}
                                        for s in parsed_plan["steps"]
                                        if isinstance(s, dict) and s.get("title")
                                    ]
                            except Exception:  # 忽略格式异常
                                pass
                        tool_item = {  # 构造与前端 ThinkingProcess 完全对齐的工具项
                            "type": "tool",  # 工具类型
                            "callId": call_id,  # 调用 ID
                            "step": step_no,  # 步号
                            "name": fn_name,  # 工具名
                            "arguments": fn_args,  # 原始入参 JSON
                            "status": "done",  # 历史记录默认已完成
                            "ok": True,  # 默认成功，后续由 tool 行覆盖真实状态
                            "output": "",  # 后续由 tool 行回填 Observation
                            "durationMs": None,  # 后续由 tool 行回填毫秒耗时
                        }
                        bubble["processItems"].append(tool_item)  # 加入折叠过程列表
                        tool_index_by_turn[row.turn_id][call_id] = tool_item  # 建立索引便于回填
                        bubble["meta"]["tool_calls"] += 1  # 工具总调用次数加 1
                else:  # 本步无工具调用 -> 即为本轮最终回答正文
                    bubble["finalText"] = row.content or ""  # 还原最终 Markdown 回答
                    if row.elapsed_s is not None:  # 还原整轮耗时
                        bubble["elapsedSec"] = row.elapsed_s

            elif row.role == "tool":  # 回放工具执行 Observation 并关联到对应工具卡片
                target_tool = tool_index_by_turn[row.turn_id].get(row.tool_call_id or "")  # 按 call_id 查找
                if target_tool is not None:  # 找到则回填执行结果与耗时
                    target_tool["ok"] = True if row.tool_ok is None else bool(row.tool_ok)  # 还原成功/失败态
                    target_tool["output"] = row.content or ""  # 还原 Observation 内容
                    target_tool["durationMs"] = row.duration_ms  # 还原毫秒耗时

        # 回填仍处于挂起态的待审批卡片，并同步步骤清单终态（防历史回放出现残留转圈）
        for turn_id, bubble in assistant_by_turn.items():  # 遍历所有轮次助手气泡
            pending = pending_map.get(turn_id)  # 查询该轮是否有待审批记录
            if pending is not None:  # 存在挂起审批：挂载审批卡片并将进行中步骤标为 waiting_approval
                bubble["pendingApproval"] = pending  # 挂载审批元数据
                for step_item in bubble["planSteps"]:  # 更新步骤状态
                    if step_item["status"] == "in_progress":  # 挂起态切换为等待审批
                        step_item["status"] = "waiting_approval"
            elif bubble["finalText"]:  # 已完成最终回答：将残留 in_progress 自动闭合为 done
                for step_item in bubble["planSteps"]:  # 兜底闭合
                    if step_item["status"] in ("in_progress", "waiting_approval"):  # 统一置为 done
                        step_item["status"] = "done"

        return ui_messages  # 返回完整前端渲染消息数组

    @staticmethod
    def _session_to_dict(record: ChatSession) -> dict[str, Any]:
        """将 ChatSession ORM 实体转换为标准化字典 DTO。"""
        return {  # 组装前端与接口层共用的会话摘要结构
            "id": record.id,  # 会话 ID
            "title": record.title,  # 会话标题
            "repo_path": record.repo_path,  # 绑定的代码仓库路径
            "model_name": record.model_name,  # 模型名称
            "status": record.status,  # 状态（active / deleted）
            "message_count": record.message_count,  # 累计消息数
            "total_tokens": record.total_tokens,  # 累计 Token 消耗
            "created_at": _format_iso(record.created_at),  # 创建时间 ISO
            "updated_at": _format_iso(record.updated_at),  # 最近活跃时间 ISO
        }
