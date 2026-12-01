"""会话暂停（/lmpause）的纯逻辑测试。

运行：python tests/test_pause_guard.py

不依赖 AstrBot：只 stub 掉 astrbot.api.logger，然后按路径加载
core/pause_guard.py。覆盖状态持久化、24h 超时、恢复截断、写入拦截与卸载。
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _stub_astrbot() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("lm_patch_test")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_stub_astrbot()
pause_guard = _load_module("lm_patch_pause_guard", ROOT / "core" / "pause_guard.py")
PauseGuard = pause_guard.PauseGuard
install_pause_guard = pause_guard.install_pause_guard
uninstall_pause_guard = pause_guard.uninstall_pause_guard


class FakeStore:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    async def list_pause_states(self):
        return [{"session_id": sid, **row} for sid, row in self.rows.items()]

    async def upsert_pause_state(self, session_id, state, paused_at, expires_at):
        self.rows[session_id] = {
            "state": state,
            "paused_at": paused_at,
            "expires_at": expires_at,
        }

    async def delete_pause_state(self, session_id):
        self.rows.pop(session_id, None)


class FakeConversationManager:
    def __init__(self, total: int = 6, exists: bool = True) -> None:
        self.total = total
        self.exists = exists
        self.connection = object()
        self.fail_write = False
        self.metadata = {
            "last_summarized_index": 0,
            "pending_summary": {"start_index": 0, "end_index": 6},
        }
        self.calls: list[tuple] = []
        self.store = self

    async def get_session_info(self, session_id):
        if self.connection is None:
            return None
        return object() if self.exists else None

    async def get_message_count(self, session_id):
        return self.total

    async def update_session_metadata(self, session_id, key, value):
        if self.fail_write:
            return
        self.metadata[key] = value

    async def get_session_metadata(self, session_id, key, default=None):
        return self.metadata.get(key, default)

    async def add_message(self, session_id, role, content, **kwargs):
        self.calls.append((session_id, role, content))
        return "written"


class FakeLMClient:
    def __init__(self, conversation_manager=None) -> None:
        self._cm = conversation_manager

    async def get_conversation_manager(self):
        return self._cm

    async def get_plugin(self):
        return None


async def test_pause_persists() -> None:
    store = FakeStore()
    guard = PauseGuard(store, FakeLMClient())
    await guard.load()

    expires_at = await guard.pause("s1")
    assert expires_at - time.time() > pause_guard.PAUSE_TIMEOUT_SECONDS - 5
    assert await guard.is_paused("s1") is True
    assert store.rows["s1"]["state"] == "paused"
    assert await guard.is_paused("other") is False


async def test_timeout_cuts_and_clears() -> None:
    store = FakeStore()
    cm = FakeConversationManager(total=6)
    guard = PauseGuard(store, FakeLMClient(cm))
    await guard.load()
    await guard.pause("s1")
    # 手动把到期时间拨到过去，模拟 24h 到期
    guard._states["s1"]["expires_at"] = time.time() - 1

    assert await guard.is_paused("s1") is False
    assert cm.metadata["last_summarized_index"] == 6
    assert cm.metadata["pending_summary"] is None
    assert "s1" not in store.rows


async def test_manual_resume_cuts() -> None:
    store = FakeStore()
    cm = FakeConversationManager(total=8)
    guard = PauseGuard(store, FakeLMClient(cm))
    await guard.load()
    await guard.pause("s1")

    assert await guard.resume("s1", reason="manual") is True
    assert cm.metadata["last_summarized_index"] == 8
    assert cm.metadata["pending_summary"] is None
    assert store.rows == {}


async def test_resume_defers_cut_when_lm_unavailable() -> None:
    store = FakeStore()
    cm = FakeConversationManager(total=4)
    lm = FakeLMClient(None)
    guard = PauseGuard(store, lm)
    await guard.load()
    await guard.pause("s1")

    assert await guard.resume("s1", reason="manual") is False
    assert store.rows["s1"]["state"] == "pending_cut"
    assert cm.metadata["last_summarized_index"] == 0

    # LivingMemory 就绪后，下一次写入前补做截断
    lm._cm = cm
    assert await guard.is_paused("s1") is False
    assert cm.metadata["last_summarized_index"] == 4
    assert "s1" not in store.rows


async def test_resume_without_session_is_clean() -> None:
    store = FakeStore()
    cm = FakeConversationManager(exists=False)
    guard = PauseGuard(store, FakeLMClient(cm))
    await guard.load()
    await guard.pause("ghost")

    assert await guard.resume("ghost") is True
    assert store.rows == {}


async def test_patch_blocks_and_uninstall_restores() -> None:
    store = FakeStore()
    cm = FakeConversationManager()
    guard = PauseGuard(store, FakeLMClient(cm))
    await guard.load()

    assert install_pause_guard(cm, guard) is True
    assert install_pause_guard(cm, guard) is True  # 幂等

    await guard.pause("s1")
    assert await cm.add_message("s1", "user", "hi") is None
    assert cm.calls == []

    # 未暂停的会话照常写入
    assert await cm.add_message("s2", "user", "hello") == "written"
    assert len(cm.calls) == 1

    await guard.resume("s1")
    assert await cm.add_message("s1", "user", "back") == "written"
    assert len(cm.calls) == 2

    assert uninstall_pause_guard(cm) is True
    await guard.pause("s1")
    assert await cm.add_message("s1", "user", "still writes") == "written"
    assert len(cm.calls) == 3


async def test_remaining_and_count() -> None:
    store = FakeStore()
    guard = PauseGuard(store, FakeLMClient())
    await guard.load()
    await guard.pause("s1")

    remaining = await guard.get_remaining("s1")
    assert remaining is not None and remaining > 0
    assert await guard.count() == 1
    assert await guard.get_remaining("missing") is None
    assert await guard.phase("s1") == "paused"
    assert await guard.phase("missing") is None


async def test_phase_reports_pending_cut() -> None:
    store = FakeStore()
    guard = PauseGuard(store, FakeLMClient(None))
    await guard.load()
    await guard.pause("s1")
    assert await guard.resume("s1") is False
    assert await guard.phase("s1") == "pending_cut"


async def test_keyword_call_form() -> None:
    """生产调用是 add_message(session_id=..., role=..., content=...)。"""
    store = FakeStore()
    cm = FakeConversationManager()
    guard = PauseGuard(store, FakeLMClient(cm))
    await guard.load()
    install_pause_guard(cm, guard)
    await guard.pause("s1")

    assert (
        await cm.add_message(session_id="s1", role="user", content="hi") is None
    )
    assert cm.calls == []

    await guard.resume("s1")
    assert (
        await cm.add_message(session_id="s1", role="assistant", content="yo")
        == "written"
    )
    assert len(cm.calls) == 1


async def test_reinstall_with_new_guard() -> None:
    """插件重载后旧 wrapper 残留时，新 guard 必须能重新接管。"""
    cm = FakeConversationManager()
    store_old, store_new = FakeStore(), FakeStore()
    guard_old = PauseGuard(store_old, FakeLMClient(cm))
    guard_new = PauseGuard(store_new, FakeLMClient(cm))
    await guard_old.load()
    await guard_new.load()

    install_pause_guard(cm, guard_old)
    assert install_pause_guard(cm, guard_new) is True
    assert install_pause_guard(cm, guard_new) is True  # 幂等

    await guard_new.pause("s1")
    assert await cm.add_message("s1", "user", "hi") is None
    assert store_new.rows["s1"]["state"] == "paused"

    # 旧 guard 已不再被引用
    assert await guard_old.is_paused("s1") is False


async def test_cut_fails_when_connection_unavailable() -> None:
    store = FakeStore()
    cm = FakeConversationManager(total=6)
    cm.connection = None
    guard = PauseGuard(store, FakeLMClient(cm))
    await guard.load()
    await guard.pause("s1")

    assert await guard.resume("s1") is False
    assert store.rows["s1"]["state"] == "pending_cut"
    assert cm.metadata["last_summarized_index"] == 0


async def test_cut_fails_when_metadata_write_fails() -> None:
    store = FakeStore()
    cm = FakeConversationManager(total=6)
    cm.fail_write = True
    guard = PauseGuard(store, FakeLMClient(cm))
    await guard.load()
    await guard.pause("s1")

    assert await guard.resume("s1") is False
    assert store.rows["s1"]["state"] == "pending_cut"

    # 写库恢复后，下一次写入前补做截断
    cm.fail_write = False
    guard._cut_retry_at.clear()
    assert await guard.is_paused("s1") is False
    assert cm.metadata["last_summarized_index"] == 6
    assert "s1" not in store.rows


async def test_load_retries_after_db_failure() -> None:
    class FlakyStore(FakeStore):
        def __init__(self) -> None:
            super().__init__()
            self.fail = True

        async def list_pause_states(self):
            if self.fail:
                raise RuntimeError("db down")
            return await super().list_pause_states()

    store = FlakyStore()
    store.rows["s1"] = {
        "state": "paused",
        "paused_at": time.time(),
        "expires_at": time.time() + 3600,
    }
    guard = PauseGuard(store, FakeLMClient())
    await guard.load()
    assert guard._loaded is False
    assert await guard.count() == 0

    store.fail = False
    guard._load_retry_at = 0.0  # 跳过 30 秒冷却
    assert await guard.count() == 1
    assert await guard.phase("s1") == "paused"


async def test_install_with_retries_returns_cm() -> None:
    cm = FakeConversationManager()
    guard = PauseGuard(FakeStore(), FakeLMClient(cm))
    attempts = {"n": 0}

    async def get_cm():
        attempts["n"] += 1
        return None if attempts["n"] < 3 else cm

    result = await pause_guard.install_with_retries(
        get_cm, guard, max_attempts=5, interval=0.0
    )
    assert result is cm
    assert attempts["n"] == 3


async def main() -> None:
    tests = [
        test_pause_persists,
        test_timeout_cuts_and_clears,
        test_manual_resume_cuts,
        test_resume_defers_cut_when_lm_unavailable,
        test_resume_without_session_is_clean,
        test_patch_blocks_and_uninstall_restores,
        test_remaining_and_count,
        test_phase_reports_pending_cut,
        test_keyword_call_form,
        test_reinstall_with_new_guard,
        test_cut_fails_when_connection_unavailable,
        test_cut_fails_when_metadata_write_fails,
        test_load_retries_after_db_failure,
        test_install_with_retries_returns_cm,
    ]
    for test in tests:
        await test()
        print(f"PASS {test.__name__}")
    assert pause_guard.PAUSE_TIMEOUT_SECONDS == 24 * 60 * 60
    print(f"\n{len(tests)}/{len(tests)} passed")


if __name__ == "__main__":
    asyncio.run(main())
