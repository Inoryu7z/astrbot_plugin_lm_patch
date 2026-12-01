"""会话级记忆暂停（/lmpause）。

设计（v1.1.10 定稿）：

- **暂停口径是「整会话」**：以 ``event.unified_msg_origin`` 为键，私聊与群聊
  都按整个会话生效。群聊里未唤醒 Bot 的被动消息捕获也走同一个写入入口
  （``ConversationManager.add_message``），因此一并被拦截。
- **暂停期间不写任何消息**：包装 ``ConversationManager.add_message``，命中
  暂停状态时直接返回 ``None``。LivingMemory 的轮次、总结、原始消息存储全部
  停摆——轮次是 ``(总消息数 - last_summarized_index) // 2``，不写消息就
  不会增长，也不会触发总结。
- **恢复时按「截断」处理**：把 ``last_summarized_index`` 推到当前消息总数，
  并清掉 ``pending_summary``。暂停前的待总结轮次一并作废，之后从 0 重新计数。
  这是用户明确拍板的语义：不保留暂停前的进度，避免总结窗口出现空洞。
- **固定 24 小时自动恢复**，不提供配置项。到期后在下一次写入前执行截断，
  保证暂停前的待总结轮次不会被带进恢复后的计数。
- **状态持久化**在 lm_patch 自己的 SQLite（``pause_state`` 表），重启后仍生效。

状态机（``pause_state.state``）：

- ``paused``：拦截写入，``expires_at`` 到期后转 ``pending_cut``。
- ``pending_cut``：恢复已发生但截断尚未成功（LivingMemory 未就绪等）。
  写入放行，下一次写入前再尝试截断；成功后删除该行。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from astrbot.api import logger

# 固定 24 小时自动恢复（用户要求：不做配置项）
PAUSE_TIMEOUT_SECONDS = 24 * 60 * 60

_STATE_PAUSED = "paused"
_STATE_PENDING_CUT = "pending_cut"

_PATCH_MARKER = "_lmpatch_pause_installed"
_ORIGINAL_REF = "_lmpatch_pause_original_add_message"
_GUARD_REF = "_lmpatch_pause_guard"

# pending_cut 补做截断的最小间隔（秒），避免每条消息都打一次失败日志
_CUT_RETRY_INTERVAL = 30.0
# 暂停状态加载失败后的重试间隔（秒）
_LOAD_RETRY_INTERVAL = 30.0


class PauseGuard:
    """维护会话暂停状态，并负责恢复时的进度截断。"""

    def __init__(self, store: Any, lm_client: Any) -> None:
        self._store = store
        self._lm_client = lm_client
        # session_id -> {"state": str, "expires_at": float}
        self._states: dict[str, dict[str, Any]] = {}
        self._loaded = False
        self._load_retry_at = 0.0
        self._cut_retry_at: dict[str, float] = {}
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # 状态加载
    # ------------------------------------------------------------------

    async def load(self) -> None:
        """从本地数据库加载暂停状态（插件启动时调用一次）。"""
        if self._loaded:
            return
        now = time.time()
        if now < self._load_retry_at:
            return
        async with self._lock:
            if self._loaded:
                return
            try:
                rows = await self._store.list_pause_states()
            except Exception as e:
                # 不置 _loaded：30 秒后再试，避免一次瞬时 DB 错误丢掉全部状态
                self._load_retry_at = time.time() + _LOAD_RETRY_INTERVAL
                logger.warning(
                    f"[LMPatch] 加载会话暂停状态失败，{int(_LOAD_RETRY_INTERVAL)} 秒后重试: {e}"
                )
                return
            self._states = {
                str(row["session_id"]): {
                    "state": str(row.get("state") or _STATE_PAUSED),
                    "expires_at": float(row.get("expires_at") or 0.0),
                }
                for row in rows
            }
            self._loaded = True
        if self._states:
            logger.info(
                f"[LMPatch] 已恢复 {len(self._states)} 个会话的暂停状态（/lmpause）"
            )

    async def _ensure_loaded(self) -> None:
        if not self._loaded:
            await self.load()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    async def is_paused(self, session_id: str) -> bool:
        """返回该会话当前是否应拦截消息写入。

        到期或 ``pending_cut`` 的状态会在这里顺手收敛：先补截断，再放行写入，
        保证暂停前的待总结轮次不会跟着恢复后的对话一起被计数。
        """
        if not session_id:
            return False
        await self._ensure_loaded()
        info = self._states.get(session_id)
        if info is None:
            return False

        state = info.get("state")
        if state == _STATE_PENDING_CUT:
            await self._try_pending_cut(session_id)
            return False

        if float(info.get("expires_at") or 0.0) <= time.time():
            await self.resume(session_id, reason="timeout")
            return False
        return True

    async def get_remaining(self, session_id: str) -> float | None:
        """返回剩余暂停秒数；未暂停返回 None。"""
        await self._ensure_loaded()
        info = self._states.get(session_id)
        if info is None:
            return None
        if info.get("state") == _STATE_PENDING_CUT:
            await self._try_pending_cut(session_id)
            return None
        remaining = float(info.get("expires_at") or 0.0) - time.time()
        if remaining <= 0:
            await self.resume(session_id, reason="timeout")
            return None
        return remaining

    async def count(self) -> int:
        """当前处于暂停（或待截断）状态的会话数。"""
        await self._ensure_loaded()
        return len(self._states)

    async def phase(self, session_id: str) -> str | None:
        """返回会话状态：``paused`` / ``pending_cut`` / ``None``（未暂停）。

        到期的暂停会顺手转成恢复并截断。
        """
        await self._ensure_loaded()
        info = self._states.get(session_id)
        if info is None:
            return None
        if info.get("state") == _STATE_PENDING_CUT:
            return _STATE_PENDING_CUT
        if float(info.get("expires_at") or 0.0) <= time.time():
            await self.resume(session_id, reason="timeout")
            return None
        return _STATE_PAUSED

    # ------------------------------------------------------------------
    # 状态切换
    # ------------------------------------------------------------------

    async def pause(self, session_id: str) -> float:
        """开启暂停，返回到期时间戳。重复调用会重置 24 小时计时。"""
        await self._ensure_loaded()
        now = time.time()
        expires_at = now + PAUSE_TIMEOUT_SECONDS
        async with self._lock:
            # 先落库再改内存：DB 写失败时不能让内存误以为已暂停
            await self._store.upsert_pause_state(
                session_id, _STATE_PAUSED, now, expires_at
            )
            self._states[session_id] = {
                "state": _STATE_PAUSED,
                "expires_at": expires_at,
            }
        logger.info(
            f"[LMPatch] 会话 {session_id} 已暂停记忆记录，"
            f"{PAUSE_TIMEOUT_SECONDS // 3600} 小时后自动恢复"
        )
        return expires_at

    async def resume(self, session_id: str, reason: str = "manual") -> bool:
        """关闭暂停并截断待总结进度。返回截断是否已生效。

        截断失败时保留 ``pending_cut`` 状态，下一次写入前会再次尝试；
        期间写入放行，避免因 LivingMemory 未就绪而把会话永久卡住。
        """
        await self._ensure_loaded()
        async with self._lock:
            info = self._states.get(session_id)
            if info is None:
                await self._store.delete_pause_state(session_id)
                return True
            # 先落库再改内存：DB 写失败时保持原暂停状态
            await self._store.upsert_pause_state(
                session_id, _STATE_PENDING_CUT, time.time(), 0.0
            )
            self._states[session_id] = {
                "state": _STATE_PENDING_CUT,
                "expires_at": 0.0,
            }

        cut_ok = await self._apply_cut(session_id)
        if cut_ok:
            async with self._lock:
                # 截断在锁外执行，期间可能有并发的 pause()：只清理仍处于
                # pending_cut 的状态，避免把新开的暂停行静默删掉
                info = self._states.get(session_id)
                if info is not None and info.get("state") == _STATE_PENDING_CUT:
                    self._states.pop(session_id, None)
                    await self._store.delete_pause_state(session_id)

        logger.info(
            f"[LMPatch] 会话 {session_id} 已恢复记忆记录"
            f"（触发={reason}，截断={'成功' if cut_ok else '延后'}）"
        )
        return cut_ok

    async def _try_pending_cut(self, session_id: str) -> None:
        """尝试补做一次截断；成功后清掉状态。

        失败后冷却 30 秒，避免在消息写入热路径上每条消息都重试并刷日志。
        """
        now = time.time()
        if now < self._cut_retry_at.get(session_id, 0.0):
            return
        cut_ok = await self._apply_cut(session_id)
        if not cut_ok:
            self._cut_retry_at[session_id] = time.time() + _CUT_RETRY_INTERVAL
            return
        self._cut_retry_at.pop(session_id, None)
        async with self._lock:
            info = self._states.get(session_id)
            if info is not None and info.get("state") == _STATE_PENDING_CUT:
                self._states.pop(session_id, None)
                await self._store.delete_pause_state(session_id)

    # ------------------------------------------------------------------
    # 截断待总结进度
    # ------------------------------------------------------------------

    async def _apply_cut(self, session_id: str) -> bool:
        """把 last_summarized_index 推到当前消息总数，丢弃待总结进度。

        LivingMemory 的 ``update_session_metadata`` 会吞掉写库异常、连接为
        None 时也静默返回，因此这里必须：
        1. 先确认 store 连接可用；
        2. 写入后回读校验，确认索引真的落库。
        否则会把「截断失败」误判成「会话不存在、无需截断」，进而删掉
        pending_cut 状态，使暂停前的轮次重新进入计数。
        """
        try:
            conversation_manager = await self._lm_client.get_conversation_manager()
        except Exception as e:
            logger.warning(f"[LMPatch] 获取 LivingMemory 会话管理器失败: {e}")
            return False
        if conversation_manager is None:
            logger.warning(
                "[LMPatch] LivingMemory 未就绪，暂停恢复的进度截断将延后到下次写入前"
            )
            return False

        store = getattr(conversation_manager, "store", None)
        if store is None or getattr(store, "connection", None) is None:
            logger.warning(
                "[LMPatch] LivingMemory 会话存储连接不可用，进度截断将延后重试"
            )
            return False

        # 有 in-flight 总结任务时不能截断：任务结束时会无条件把
        # last_summarized_index 写回它创建时的旧 end_index，覆盖掉我们的截断。
        try:
            plugin = await self._lm_client.get_plugin()
            event_handler = getattr(plugin, "event_handler", None)
            inflight = getattr(event_handler, "_storage_sessions_inflight", None)
            if inflight is not None and session_id in inflight:
                logger.info(
                    f"[LMPatch] 会话 {session_id} 有进行中的记忆总结，进度截断延后重试"
                )
                return False
        except Exception as e:
            logger.debug(f"[LMPatch] 检查 in-flight 总结任务失败（忽略）: {e}")

        try:
            session_info = await conversation_manager.get_session_info(session_id)
            if session_info is None:
                # 连接已确认可用，此处为真正的「会话不存在」，没有进度可截断
                return True

            total = await store.get_message_count(session_id)
            await conversation_manager.update_session_metadata(
                session_id, "last_summarized_index", total
            )
            await conversation_manager.update_session_metadata(
                session_id, "pending_summary", None
            )

            # 回读校验：update_session_metadata 内部会吞异常
            check_index = await conversation_manager.get_session_metadata(
                session_id, "last_summarized_index", None
            )
            check_pending = await conversation_manager.get_session_metadata(
                session_id, "pending_summary", None
            )
            if check_pending is not None or check_index is None or int(check_index) != int(total):
                logger.warning(
                    f"[LMPatch] 待总结进度截断未落库（{session_id}）："
                    f"期望 index={total}，实际={check_index}，"
                    f"pending_summary={check_pending}"
                )
                return False
        except Exception as e:
            logger.warning(f"[LMPatch] 截断待总结进度失败（{session_id}）: {e}")
            return False

        logger.info(
            f"[LMPatch] 会话 {session_id} 的待总结进度已截断到 {total} 条消息"
        )
        return True


# ----------------------------------------------------------------------
# 消息写入拦截（monkey-patch ConversationManager.add_message）
# ----------------------------------------------------------------------


def install_pause_guard(conversation_manager: Any, guard: PauseGuard) -> bool:
    """在 ConversationManager 实例上安装暂停拦截。

    LivingMemory 的三条写入路径——私聊用户消息（memory_recall）、
    Bot 回复（memory_reflection）、群聊用户消息含被动捕获（group_capture）
    ——最终都调用 ``ConversationManager.add_message``，因此只包装这一处
    就能覆盖全部写入。

    Returns:
        True 表示已安装或已处于安装状态；False 表示对象不可用。
    """
    if conversation_manager is None:
        return False

    current = getattr(conversation_manager, "add_message", None)
    if current is None:
        return False
    if getattr(current, _PATCH_MARKER, False):
        if getattr(current, _GUARD_REF, None) is guard:
            return True
        # 已被上一版插件实例包装过：先还原，再用当前 guard 重新包装
        stored_original = getattr(current, _ORIGINAL_REF, None)
        if stored_original is None:
            logger.warning(
                "[LMPatch] 检测到无原始引用的暂停包装，无法重装（需重启 AstrBot）"
            )
            return False
        current = stored_original

    original = current

    async def _pause_aware_add_message(session_id: str, *args, **kwargs):
        """暂停会话的消息写入直接丢弃，其余情况透传。"""
        try:
            if await guard.is_paused(session_id):
                logger.debug(
                    f"[LMPatch] 会话 {session_id} 处于暂停状态，跳过本次消息写入"
                )
                return None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # 状态判断失败不应阻断正常记忆写入
            logger.warning(
                f"[LMPatch] 检查会话暂停状态失败，按正常写入处理: {e}"
            )
        return await original(session_id, *args, **kwargs)

    setattr(_pause_aware_add_message, _PATCH_MARKER, True)
    setattr(_pause_aware_add_message, _ORIGINAL_REF, original)
    setattr(_pause_aware_add_message, _GUARD_REF, guard)
    conversation_manager.add_message = _pause_aware_add_message
    return True


def uninstall_pause_guard(conversation_manager: Any) -> bool:
    """卸载暂停拦截，恢复原始 add_message。"""
    if conversation_manager is None:
        return False
    current = getattr(conversation_manager, "add_message", None)
    if current is None:
        return False
    if not getattr(current, _PATCH_MARKER, False):
        return True
    original = getattr(current, _ORIGINAL_REF, None)
    if original is None:
        logger.warning("[LMPatch] 暂停补丁卸载失败：找不到原始 add_message 引用")
        return False
    conversation_manager.add_message = original
    return True


async def install_with_retries(
    get_cm_fn: Callable[[], Awaitable[Any]],
    guard: PauseGuard,
    max_attempts: int = 120,
    interval: float = 10.0,
) -> Any | None:
    """等待 LivingMemory 就绪后安装暂停拦截。

    LivingMemory 的初始化是异步的，本插件启动时它可能还没 ready。
    这里周期性重试，直到拿到 conversation_manager 并安装成功。

    Returns:
        安装成功的 ConversationManager 实例；失败返回 None。
    """
    for attempt in range(1, max_attempts + 1):
        try:
            conversation_manager = await get_cm_fn()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(
                f"[LMPatch] 暂停补丁：第 {attempt} 次获取会话管理器失败: {e}"
            )
            conversation_manager = None

        if conversation_manager is not None and install_pause_guard(
            conversation_manager, guard
        ):
            logger.info(
                f"[LMPatch] 会话暂停补丁已安装（第 {attempt} 次尝试）"
            )
            return conversation_manager

        if attempt < max_attempts:
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise

    logger.warning(
        f"[LMPatch] 会话暂停补丁安装失败：{max_attempts} 次尝试后 "
        f"LivingMemory 仍未就绪"
    )
    return None
