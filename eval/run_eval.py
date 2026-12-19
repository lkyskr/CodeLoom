"""CodeLoom M5 自动化评测跑分脚本（eval/run_eval.py）。

核心评测指标：
1. RAG 检索质量：Hit Rate@K（命中率）与 MRR（平均倒数排名），支持 `--rerank` / `--no-rerank` 消融对比。
2. Bug 修复闭环：在隔离临时目录运行真实 `pytest`，统计 Pass@1 通过率、平均步数、平均 Token 与估算费用。
3. 基准对比：通过 `--compare <baseline.json>` 量化展示本次改动是正优化还是负优化。
"""

from __future__ import annotations  # 启用延迟类型注解解析

import argparse  # 导入命令行参数解析器
import asyncio  # 导入异步运行器用于实盘 LLM 评测
import json  # 导入 JSON 读写评测集与报告
import subprocess  # 导入子进程运行真实 pytest 验证单测
import sys  # 导入当前 Python 解释器路径与模块路径注入
import tempfile  # 导入临时目录模块隔离每个 Bug 修复沙箱
import time  # 导入计时器统计评测耗时
from pathlib import Path  # 导入 Path 类处理跨平台路径
from typing import Any  # 导入通用类型注解

# 确保从任意工作目录运行脚本时均可正确导入 backend 包
PROJECT_ROOT = Path(__file__).resolve().parent.parent  # 项目根目录
if str(PROJECT_ROOT) not in sys.path:  # 加入 sys.path
    sys.path.insert(0, str(PROJECT_ROOT))

from qdrant_client import QdrantClient  # 导入内存 Qdrant 客户端实现零外部服务依赖跑分

from backend.agent.loop import run_agent_loop  # 导入原生 Agent 执行循环（--live 模式使用）
from backend.config import settings  # 导入全局配置
from backend.observability import estimate_cost_usd  # 导入费用估算函数
from backend.rag import CodebaseIndexer, HybridRetriever, LocalHashEmbedder  # 导入 RAG 核心组件
from backend.tools import ToolContext, build_default_registry  # 导入工具注册表与上下文

DEFAULT_DATASET_PATH = Path(__file__).resolve().parent / "dataset.json"  # 默认评测集路径


def load_dataset(path: Path = DEFAULT_DATASET_PATH) -> dict[str, Any]:
    """加载 JSON 格式的标准化评测数据集。"""
    return json.loads(path.read_text(encoding="utf-8"))  # 解析并返回评测集字典


def evaluate_rag(
    dataset: dict[str, Any],  # 已加载的评测集字典
    repo_root: Path = PROJECT_ROOT,  # 目标代码仓库根目录
    *,
    enable_rerank: bool = True,  # 是否开启精排（便于消融对比）
    top_k: int = 5,  # 检索 Top-K 上限
) -> dict[str, Any]:
    """对全部问答用例执行混合检索评测，计算 Hit Rate@K 与 MRR。"""
    started_at = time.perf_counter()  # 记录开始时间
    qdrant = QdrantClient(":memory:")  # 内存模式 Qdrant 保证跑分可复现且无需外启服务
    indexer = CodebaseIndexer(client=qdrant, embedder=LocalHashEmbedder(dim=384))  # 本地确定性向量器
    indexer.index_repository(repo_root, full_rebuild=True)  # 为当前仓库建立完整内存索引
    retriever = HybridRetriever(indexer=indexer)  # 构造混合检索器

    qa_cases: list[dict[str, Any]] = list(dataset.get("qa_cases") or [])  # 读取问答用例列表
    hit_count = 0  # 命中用例计数
    rr_sum = 0.0  # 倒数排名累加值（用于计算 MRR）
    case_details: list[dict[str, Any]] = []  # 每条用例明细

    for case in qa_cases:  # 逐条执行混合检索
        expected_files = set(case.get("expected_files") or [])  # 期望命中的相对文件路径集合
        hits = retriever.search(  # 执行 Vector + BM25 + RRF (+ Rerank)
            repo_root=repo_root,
            query=case["query"],
            top_k=top_k,
            enable_rerank=enable_rerank,
        )
        returned_files = [h.chunk.file_path for h in hits]  # 提取返回路径序列
        first_rank = 0  # 首次命中排名（1-based，0 表示未命中）
        for rank, fpath in enumerate(returned_files, start=1):  # 查找首个命中位置
            if fpath in expected_files:  # 命中目标文件
                first_rank = rank
                break
        is_hit = first_rank > 0  # 是否命中
        rr = (1.0 / first_rank) if is_hit else 0.0  # 计算单条倒数排名
        if is_hit:  # 累加命中数
            hit_count += 1
        rr_sum += rr  # 累加 MRR 分子
        case_details.append(  # 记录单条明细
            {
                "id": case["id"],
                "hit": is_hit,
                "first_rank": first_rank,
                "rr": round(rr, 4),
                "top_files": returned_files[:3],
            }
        )

    total = len(qa_cases)  # 总用例数
    hit_rate = round((hit_count / total) * 100.0, 2) if total > 0 else 0.0  # Hit Rate 百分比
    mrr = round(rr_sum / total, 4) if total > 0 else 0.0  # 平均倒数排名 MRR
    return {  # 返回 RAG 评测汇总报告
        "total_cases": total,
        "top_k": top_k,
        "enable_rerank": enable_rerank,
        "hit_count": hit_count,
        "hit_rate_pct": hit_rate,
        "mrr": mrr,
        "duration_ms": round((time.perf_counter() - started_at) * 1000.0, 1),
        "details": case_details,
    }


def _run_pytest_in_dir(repo_dir: Path) -> tuple[bool, str]:
    """在隔离沙箱目录中运行真实 `pytest -q`，返回 `(是否全绿, 输出摘要)`。"""
    completed = subprocess.run(  # 启动子进程运行 pytest（-B 禁用 .pyc 缓存，防止同秒等长替换读到旧字节码）
        [sys.executable, "-B", "-m", "pytest", "-q"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    out = (completed.stdout or "") + ("\n" + completed.stderr if completed.stderr else "")  # 合并输出
    return completed.returncode == 0, out.strip()[-400:]  # 返回通过布尔与尾段日志


def evaluate_bugfix(
    dataset: dict[str, Any],  # 已加载评测集
    *,
    live: bool = False,  # False 使用参考补丁验证沙箱与工具链路；True 调用真实 .env 大模型端到端修 Bug
) -> dict[str, Any]:
    """对全部带单测 Bug 修复用例执行隔离评测，统计 Pass@1、平均步数、Token 与估算费用。"""
    started_at = time.perf_counter()  # 记录开始时间
    cases: list[dict[str, Any]] = list(dataset.get("bugfix_cases") or [])  # 读取 Bug 用例
    registry = build_default_registry()  # 构建完整工具注册表

    passed_count = 0  # Pass@1 通过数
    total_steps = 0  # 累计步数
    total_tokens = 0  # 累计 Token
    total_cost = 0.0  # 累计费用
    details: list[dict[str, Any]] = []  # 明细列表

    for case in cases:  # 为每条 Bug 用例创建独立沙箱目录
        with tempfile.TemporaryDirectory(prefix=f"codeloom_eval_{case['id']}_") as tmp_dir:
            repo = Path(tmp_dir)  # 沙箱仓库根目录
            for rel_p, code in (case.get("buggy_files") or {}).items():  # 写入有 Bug 源码
                fp = repo / rel_p
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(code, encoding="utf-8")
            for rel_p, code in (case.get("test_files") or {}).items():  # 写入验证单测
                fp = repo / rel_p
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(code, encoding="utf-8")

            # 先确认初始状态单测确实失败（防止无效用例虚高 Pass@1）
            initial_ok, _ = _run_pytest_in_dir(repo)  # 初始跑测
            case_steps = 1  # 单条步数
            case_tokens = 0  # 单条 Token
            case_cost = 0.0  # 单条费用

            if live and settings.is_llm_configured:  # 实盘模式：交由真实大模型自主读代码、改代码并跑测
                async def _solve_live() -> tuple[int, dict[str, int]]:
                    """异步执行单条实盘 Agent 修 Bug 任务。"""
                    steps_used = 1
                    usage_acc = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
                    async for evt in run_agent_loop(
                        messages=[{"role": "user", "content": case["prompt"]}],
                        registry=registry,
                        tool_ctx=ToolContext(repo_root=repo),
                        cfg=settings,
                    ):
                        if evt["event"] == "done":
                            steps_used = int(evt["data"].get("steps") or 1)
                            usage_acc = evt["data"].get("usage") or usage_acc
                    return steps_used, usage_acc

                case_steps, usage_dict = asyncio.run(_solve_live())  # 运行实盘 Agent
                p_tok = int(usage_dict.get("prompt_tokens", 0) or 0)
                c_tok = int(usage_dict.get("completion_tokens", 0) or 0)
                case_tokens = int(usage_dict.get("total_tokens", 0) or (p_tok + c_tok))
                case_cost = estimate_cost_usd(settings.llm_model, p_tok, c_tok)
            else:  # 离线基准模式：通过真实 `edit_file` 工具应用参考补丁验证工具与沙箱闭环
                patch = case["reference_patch"]  # 读取参考补丁
                asyncio.run(registry.execute("edit_file", patch, ToolContext(repo_root=repo)))  # 调用真实 edit_file

            after_ok, tail_log = _run_pytest_in_dir(repo)  # 修复后再次运行真实 pytest 验收
            passed = (not initial_ok) and after_ok  # 仅当「修前失败、修后全绿」才计入 Pass@1
            if passed:
                passed_count += 1
            total_steps += case_steps
            total_tokens += case_tokens
            total_cost += case_cost
            details.append(
                {
                    "id": case["id"],
                    "title": case["title"],
                    "initial_failed": not initial_ok,
                    "passed": passed,
                    "steps": case_steps,
                    "tokens": case_tokens,
                    "cost_usd": case_cost,
                    "pytest_tail": tail_log,
                }
            )

    total = len(cases)  # 总用例数
    return {  # 返回 Bugfix 评测汇总报告
        "mode": "live" if (live and settings.is_llm_configured) else "dry_run_reference",
        "total_cases": total,
        "passed_count": passed_count,
        "pass_at_1_pct": round((passed_count / total) * 100.0, 2) if total > 0 else 0.0,
        "avg_steps": round(total_steps / total, 2) if total > 0 else 0.0,
        "avg_tokens": round(total_tokens / total, 1) if total > 0 else 0.0,
        "total_cost_usd": round(total_cost, 6),
        "duration_ms": round((time.perf_counter() - started_at) * 1000.0, 1),
        "details": details,
    }


def compare_reports(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    """对比当前评测报告与历史基准报告的核心指标变化，判断改动是正优化还是负优化。"""
    diff: dict[str, Any] = {}  # 差异字典
    if "rag" in current and "rag" in baseline:  # 对比 RAG 指标
        diff["rag_hit_rate_delta"] = round(current["rag"]["hit_rate_pct"] - baseline["rag"]["hit_rate_pct"], 2)
        diff["rag_mrr_delta"] = round(current["rag"]["mrr"] - baseline["rag"]["mrr"], 4)
    if "bugfix" in current and "bugfix" in baseline:  # 对比 Bugfix 指标
        diff["bugfix_pass_at_1_delta"] = round(
            current["bugfix"]["pass_at_1_pct"] - baseline["bugfix"]["pass_at_1_pct"], 2
        )
        diff["bugfix_avg_steps_delta"] = round(
            current["bugfix"]["avg_steps"] - baseline["bugfix"]["avg_steps"], 2
        )
    return diff  # 返回量化对比结果


def main() -> None:
    """命令行入口：支持 --mode rag/bugfix/all、--rerank/--no-rerank、--live、--output 与 --compare。"""
    parser = argparse.ArgumentParser(description="CodeLoom M5 自动化评测跑分脚本")
    parser.add_argument("--dataset", type=str, default=str(DEFAULT_DATASET_PATH), help="评测集 JSON 路径")
    parser.add_argument("--mode", choices=["rag", "bugfix", "all"], default="all", help="评测模式")
    parser.add_argument("--top-k", type=int, default=5, help="RAG 检索 Top-K")
    parser.add_argument("--rerank", dest="rerank", action="store_true", default=True, help="开启 Rerank 精排")
    parser.add_argument("--no-rerank", dest="rerank", action="store_false", help="关闭 Rerank（用于消融对比）")
    parser.add_argument("--live", action="store_true", default=False, help="Bugfix 评测使用真实 .env 大模型（默认离线基准校验）")
    parser.add_argument("--output", type=str, default="", help="可选将 JSON 评测报告保存到指定路径")
    parser.add_argument("--compare", type=str, default="", help="可选指定历史基线报告 JSON 进行指标对比")
    args = parser.parse_args()

    dataset = load_dataset(Path(args.dataset))  # 加载评测集
    report: dict[str, Any] = {"dataset_version": dataset.get("version", "1.0")}  # 初始化报告

    if args.mode in ("rag", "all"):  # 运行 RAG 评测
        report["rag"] = evaluate_rag(dataset, PROJECT_ROOT, enable_rerank=args.rerank, top_k=args.top_k)
        r = report["rag"]
        print(f"[RAG Eval] rerank={r['enable_rerank']} | Hit@{r['top_k']}={r['hit_rate_pct']}% ({r['hit_count']}/{r['total_cases']}) | MRR={r['mrr']} | {r['duration_ms']}ms")

    if args.mode in ("bugfix", "all"):  # 运行 Bugfix 评测
        report["bugfix"] = evaluate_bugfix(dataset, live=args.live)
        b = report["bugfix"]
        print(f"[Bugfix Eval] mode={b['mode']} | Pass@1={b['pass_at_1_pct']}% ({b['passed_count']}/{b['total_cases']}) | avg_steps={b['avg_steps']} | cost=${b['total_cost_usd']}")

    if args.compare:  # 若指定基线报告则输出涨跌对比
        baseline = json.loads(Path(args.compare).read_text(encoding="utf-8"))
        report["comparison"] = compare_reports(report, baseline)
        print(f"[Baseline Diff] {json.dumps(report['comparison'], ensure_ascii=False)}")

    if args.output:  # 按需导出完整 JSON 报告
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"评测报告已保存至：{out_path}")


if __name__ == "__main__":  # 支持直接通过 python eval/run_eval.py 执行
    main()
