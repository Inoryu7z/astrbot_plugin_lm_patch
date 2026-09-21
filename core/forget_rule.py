"""`/forget` 轮次切割规则的唯一来源。

本文件**不依赖 astrbot**，只有纯函数，便于单元测试与后续演进。

规则来源：`astrbot_plugin_llm_amnesia` **v1.1.7（2026-09-01）** 更新日志 ——
  - 「`/stop` 兼容修复 …… 改为**以每条 user 消息作为独立轮次起点**，兼容连续 user 和 Agent tool 消息」
  - 「**不再依赖历史消息数量的奇偶性**，增强非标准历史结构下的轮次定位能力」

amnesia 侧实现（`main.py`）等价于：
    user_indices = [i for i, m in enumerate(history) if m.get("role") == "user"]
    split_index  = user_indices[-round_count]
    deleted      = history[split_index:]

**若 amnesia 再次修改轮次定义，只需同步这一个文件**（另一处对齐点是
`tests/test_forget_rule.py`，它锁住了本文件的预期行为）。
"""

from __future__ import annotations

from typing import Any


def user_message_indices(messages: list[Any]) -> list[int]:
    """返回历史中每条 user 消息的下标（保持升序）。

    `/stop` 会留下没有 assistant 回复的 user 消息，Agent 一轮内也可能插入
    其他角色，因此不能假设历史严格按 user → assistant 成对排列。
    """
    return [
        i for i, message in enumerate(messages) if getattr(message, "role", None) == "user"
    ]


def split_index_for_rounds(messages: list[Any], round_count: int) -> int | None:
    """定位「最近 round_count 轮」的切割点。

    Returns:
        int | None: 应被删除区间的起始下标（即 `messages[split:]` 全部删除）；
        轮次不足或参数非法时返回 ``None``，调用方应**放弃删除**（与 amnesia
        发现轮次不足时报错、不删的行为一致）。

    为什么不能用「从末尾按步长 2 回溯、要求 (user, assistant) 相邻」：
    那种写法依赖历史长度的奇偶性，且遇到连续 user 会整体错位 —— 例如历史为
    ``[问1, 答1, 问2, 答2, 问3被stop]`` 时，步长 2 取到的两组都是
    ``(assistant, user)``，一轮都匹配不上，结果一条都删不掉。
    """
    if round_count <= 0:
        return None

    indices = user_message_indices(messages)
    if len(indices) < round_count:
        return None
    return indices[-round_count]
