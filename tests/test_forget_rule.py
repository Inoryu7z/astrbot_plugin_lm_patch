# -*- coding: utf-8 -*-
"""`/forget` 轮次切割规则的回归测试。

只依赖标准库，且**不 import 插件主模块**（main.py 需要 astrbot 环境），
直接按路径加载 `core/forget_rule.py` —— 那里是这条规则的唯一来源。

运行：
    python tests/test_forget_rule.py
"""

from __future__ import annotations

import importlib.util
import os
import random
import sys
from typing import Any

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_RULE_PATH = os.path.join(_PLUGIN_DIR, "core", "forget_rule.py")

_spec = importlib.util.spec_from_file_location("lm_patch_forget_rule", _RULE_PATH)
assert _spec and _spec.loader
forget_rule = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(forget_rule)

split_index_for_rounds = forget_rule.split_index_for_rounds
user_message_indices = forget_rule.user_message_indices


class Msg:
    """最小消息替身：只要有 role 属性即可。

    注意：规则比较的是字面量 "user" / "assistant"，所以这里必须把短名
    "u" / "a" 展开成真实 role，不能用缩写顶着（否则断言会全部假阴性）。
    """

    __slots__ = ("role",)

    _ALIASES = {"u": "user", "a": "assistant"}

    def __init__(self, role: str) -> None:
        self.role = self._ALIASES.get(role, role)


def hist(*roles: str) -> list[Any]:
    return [Msg(r) for r in roles]


# amnesia v1.1.7 的参考实现（用于差分测试）
def amnesia_reference(messages: list[Any], round_count: int) -> int | None:
    user_indices = [i for i, m in enumerate(messages) if m.role == "user"]
    if round_count <= 0 or len(user_indices) < round_count:
        return None
    return user_indices[-round_count]


PASS = 0
FAIL: list[str] = []


def check(name: str, got: Any, want: Any) -> None:
    global PASS
    if got == want:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL.append(f"{name}: got={got!r} want={want!r}")
        print(f"  [FAIL] {name}: got={got!r} want={want!r}")


def main() -> int:
    print("[1] 基本成对历史  u a u a")
    check("N=1 切在最后一轮起点", split_index_for_rounds(hist("u", "a", "u", "a"), 1), 2)
    check("N=2 切到开头", split_index_for_rounds(hist("u", "a", "u", "a"), 2), 0)

    print("\n[2] /stop 场景：历史以 user 结尾（旧实现在这里彻底失配）")
    stopped = hist("u", "a", "u", "a", "u")
    check("N=1 只删末尾那条 user", split_index_for_rounds(stopped, 1), 4)
    check("N=2 删到第 2 个 user", split_index_for_rounds(stopped, 2), 2)
    check("N=3 删到开头", split_index_for_rounds(stopped, 3), 0)

    print("\n[3] 连续 user（/stop 后紧接着又发消息）")
    double_user = hist("u", "a", "u", "u")
    check("N=1 切在最后一条 user", split_index_for_rounds(double_user, 1), 3)
    check("N=2 切在中间那条 user", split_index_for_rounds(double_user, 2), 2)
    check("N=3 切在开头", split_index_for_rounds(double_user, 3), 0)

    print("\n[4] 含 tool 等非 user/assistant 角色")
    with_tool = hist("u", "a", "tool", "u", "a")
    check("N=1 忽略 tool 角色", split_index_for_rounds(with_tool, 1), 3)
    check("user 索引正确", user_message_indices(with_tool), [0, 3])

    print("\n[5] 边界：轮次不足 / 非法参数 / 空历史")
    check("轮次不足返回 None", split_index_for_rounds(hist("u", "a"), 3), None)
    check("空历史返回 None", split_index_for_rounds([], 1), None)
    check("全是 assistant 返回 None", split_index_for_rounds(hist("a", "a"), 1), None)
    check("N=0 返回 None", split_index_for_rounds(hist("u", "a"), 0), None)
    check("N 为负返回 None", split_index_for_rounds(hist("u", "a"), -2), None)

    print("\n[6] amnesia 上限 10 轮")
    ten = hist(*(["u", "a"] * 10))
    check("N=10 切到开头", split_index_for_rounds(ten, 10), 0)
    check("N=11 轮次不足", split_index_for_rounds(ten, 11), None)

    print("\n[7] 差分测试：与 amnesia v1.1.7 参考实现逐例一致（500 组随机历史）")
    rng = random.Random(20260921)
    pool = ["u", "a", "tool", "system"]
    mismatches = 0
    for _ in range(500):
        length = rng.randint(0, 24)
        messages = hist(*[rng.choice(pool) for _ in range(length)])
        for n in range(1, 11):
            if split_index_for_rounds(messages, n) != amnesia_reference(messages, n):
                mismatches += 1
    check("500 组 × 10 个 N 全部一致", mismatches, 0)

    print("\n" + "=" * 46)
    print(f"通过 {PASS} 项，失败 {len(FAIL)} 项")
    for item in FAIL:
        print("  -", item)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
