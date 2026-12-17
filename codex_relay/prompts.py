"""Prompt builders used by the review command."""

from __future__ import annotations

from pathlib import Path


def build_review_prompt(
    workdir: Path,
    *,
    focus: str | None = None,
    max_findings: int = 15,
) -> str:
    """Build a read-only review prompt that asks for small, verifiable findings."""
    if max_findings < 1:
        raise ValueError("max_findings must be at least 1")

    goal = (focus or "").strip() or "正确性、安全性、边界条件和可维护性"
    return "\n".join(
        [
            "你是只读代码审查员。不要创建、修改或删除任何文件，也不要执行会改动工作区的命令。",
            f"工作目录：{workdir}",
            f"审查重点：{goal}",
            "",
            "请先读实际代码再下结论，只报告能从代码中证实的发现。",
            f"输出问题清单，按严重程度从高到低排序，最多 {max_findings} 条。",
            "每条固定写：严重度 | 文件:行号 | 现象（一句话） | 最小改法（1-3 行）。",
            "优先给最小改法，不要整文件重写，不要展开整篇新实现。",
            "读取文件时请用能正确处理 UTF-8 的 UTF-8 工具；若没有具体发现，就只写：未发现具体问题。",
        ]
    )
