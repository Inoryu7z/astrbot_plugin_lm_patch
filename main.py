"""astrbot_plugin_lm_patch 插件主入口。

负责插件注册、生命周期管理、组件装配与 Web API 注册。
除 `/lmpause`（暂停/恢复会话记忆记录）外不暴露聊天指令，其余操作通过 WebUI 进行。
"""

from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, StarTools, register

from .config import (
    PLUGIN_AUTHOR,
    PLUGIN_DESCRIPTION,
    PLUGIN_NAME,
    PLUGIN_REPO,
    PLUGIN_VERSION,
)
from .core.diary_filter import (
    install_with_retries as install_diary_filter_with_retries,
    uninstall_diary_filter,
)
from .core.forget_rule import split_index_for_rounds, user_message_indices
from .core.llm_helper import LLMHelper
from .core.lm_client import LMClient
from .core.memory_compactor import MemoryCompactor
from .core.pause_guard import (
    PauseGuard,
    install_pause_guard,
    install_with_retries as install_pause_with_retries,
    uninstall_pause_guard,
)
from .core.persona_patcher import PersonaPatcher
from .core.scheduler import Scheduler
from .core.store import Store
from .core.webui import WebUI


@register(
    PLUGIN_NAME,
    PLUGIN_AUTHOR,
    PLUGIN_DESCRIPTION,
    PLUGIN_VERSION,
    PLUGIN_REPO,
)
class LMPatchPlugin(Star):
    """LivingMemory 记忆演化插件。

    功能：
    1. 人设补丁：周期性读取 LivingMemory 新增记忆，由 LLM 提议人设变更，
       WebUI 审批后写回 PersonaManager，并保存快照支持回滚。
    2. 记忆压缩：低重要性记忆累积到阈值时，由 LLM 归纳成更少的摘要记忆，
       重新评估重要性，全自动执行。
    """

    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.context = context
        self.config: dict[str, Any] = config or {}

        # 插件数据目录与数据库路径
        data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        self.db_path = f"{data_dir}/lm_patch.db"

        # 装配组件（生命周期相关操作留到 initialize/terminate）
        self.lm_client = LMClient()
        self.store = Store(self.db_path)
        self.llm_helper = LLMHelper(context)

        self.persona_patcher = PersonaPatcher(
            context=context,
            lm_client=self.lm_client,
            store=self.store,
            llm_helper=self.llm_helper,
            config=self.config,
        )

        self.memory_compactor = MemoryCompactor(
            context=context,
            lm_client=self.lm_client,
            store=self.store,
            llm_helper=self.llm_helper,
            config=self.config,
        )

        self.scheduler = Scheduler(
            persona_patcher=self.persona_patcher,
            memory_compactor=self.memory_compactor,
            config=self.config,
        )

        self.webui = WebUI(
            context=context,
            persona_patcher=self.persona_patcher,
            memory_compactor=self.memory_compactor,
            store=self.store,
            lm_client=self.lm_client,
            scheduler=self.scheduler,
            config=self.config,
        )

        # 日记过滤补丁：后台安装任务与已安装的 engine 引用（用于 terminate 时卸载）
        self._diary_filter_task: asyncio.Task | None = None
        self._diary_filter_engine: Any = None

        # 会话暂停补丁：暂停状态 + 写入拦截（/lmpause）
        self.pause_guard = PauseGuard(store=self.store, lm_client=self.lm_client)
        self._pause_install_task: asyncio.Task | None = None
        self._pause_conversation_manager: Any = None

        # 标记是否完成初始化
        self._initialized = False

        logger.info(
            f"[LMPatch] {PLUGIN_NAME} v{PLUGIN_VERSION} 已加载，"
            f"等待 initialize 完成数据库与调度器启动"
        )

    async def initialize(self) -> None:
        """插件初始化：建立本地数据库、注册 Web API、启动后台调度。"""
        try:
            # 1. 初始化本地状态存储
            await self.store.initialize()

            # 2. 加载持久化的会话暂停状态
            await self.pause_guard.load()

            # 3. 注册 Web API 路由
            self.webui.register()

            # 4. 启动后台周期调度
            await self.scheduler.start()

            # 5. 启动日记过滤补丁安装任务（后台等待 livingmemory 就绪后安装）
            self._start_diary_filter_install()

            # 6. 启动会话暂停补丁安装任务（同上，就绪后包装 add_message）
            self._start_pause_install()

            # 7. 自检：补丁钩子是否被「可用插件」名单过滤（被过滤时静默失效，需告警）
            self._check_hooks_not_filtered()

            self._initialized = True
            logger.info(
                f"[LMPatch] 初始化完成："
                f"人设补丁={'on' if self.scheduler.patch_enabled else 'off'}，"
                f"记忆压缩={'on' if self.scheduler.compact_enabled else 'off'}，"
                f"日记过滤={'on' if self._diary_filter_enabled else 'off'}，"
                f"暂停会话={await self.pause_guard.count()}"
            )
        except Exception as e:
            logger.error(f"[LMPatch] 初始化失败: {e}", exc_info=True)

    # ==================== 启动自检 ====================

    def _check_hooks_not_filtered(self) -> None:
        """自检：本插件的补丁钩子是否被 AstrBot 的「可用插件」名单过滤掉。

        AstrBot 分发事件钩子时会按 event.plugins_name 过滤 handler
        （call_event_hook → get_handlers_by_event_type），而 plugins_name 取自
        当前**配置文件**（abconf）的 plugin_set（WebUI 里的「可用插件」）。
        名单既不是 ["*"] 又不含本插件时，本插件注册的所有 handler 会被静默丢弃：
        /reset、/forget 两条补丁完全失效，且不会有任何报错 —— 极难排查。

        插件无法绕过这份名单（所有 EventType 钩子都要过 get_handlers_by_event_type，
        也拿不到 reserved 身份），因此这里只能主动检测并给出可操作的告警。

        自检失败一律静默（DEBUG），绝不影响插件运行。
        """
        try:
            mgr = getattr(self.context, "astrbot_config_mgr", None)
            confs: dict[str, Any] = {}
            if mgr is not None:
                confs = getattr(mgr, "confs", None) or {}

            if not confs:
                # 旧版 AstrBot 没有配置文件管理器，退化为只检查默认配置
                try:
                    confs = {"default": self.context.get_config()}
                except Exception:
                    return

            abconf_data = getattr(mgr, "abconf_data", None) if mgr is not None else None

            blocked: list[str] = []
            for conf_id, conf in confs.items():
                try:
                    plugin_set = conf.get("plugin_set", ["*"])
                except Exception:
                    continue
                if not isinstance(plugin_set, list) or "*" in plugin_set:
                    continue
                if PLUGIN_NAME not in plugin_set:
                    label = ""
                    if isinstance(abconf_data, dict):
                        meta = abconf_data.get(str(conf_id))
                        if isinstance(meta, dict):
                            label = str(meta.get("name") or "")
                    blocked.append(f"{label}（{conf_id}）" if label else str(conf_id))

            if blocked:
                logger.warning(
                    f"[LMPatch] 补丁钩子已被 AstrBot 的「可用插件」名单过滤，"
                    f"以下配置未勾选 {PLUGIN_NAME}：{'; '.join(blocked)}。"
                    f"在这些配置生效的会话里，/reset、/forget 两条钩子补丁会被静默跳过，"
                    f"/lmpause 命令也不会被分发（不会产生任何报错或日志）。"
                    f"请在 WebUI「插件 → 可用插件」中勾选本插件并重启 AstrBot。"
                )
        except Exception as e:
            logger.debug(f"[LMPatch] 可用插件自检失败（不影响运行）: {e}")

    # ==================== 日记过滤补丁 ====================

    @property
    def _diary_filter_enabled(self) -> bool:
        """日记过滤补丁是否启用。"""
        return bool(self.config.get("diary_filter_enable", True))

    @property
    def _diary_filter_max(self) -> int:
        """检索结果中允许的最大日记条数。"""
        try:
            value = int(self.config.get("diary_filter_max_in_recall", 1))
            return max(0, value)
        except (TypeError, ValueError):
            return 1

    def _start_diary_filter_install(self) -> None:
        """启动后台任务安装日记过滤补丁。

        livingmemory 的初始化是异步的，可能在 lm_patch 加载后才完成。
        本方法创建后台任务，周期性尝试获取 memory_engine 并安装补丁。
        """
        if not self._diary_filter_enabled:
            logger.info("[LMPatch] 日记过滤补丁未启用（配置 diary_filter_enable=false）")
            return

        if self._diary_filter_task is not None and not self._diary_filter_task.done():
            return  # 已在安装中

        max_diaries = self._diary_filter_max
        self._diary_filter_task = asyncio.create_task(
            self._install_diary_filter_loop(max_diaries)
        )
        self._diary_filter_task.set_name("lm_patch_diary_filter_install")

    async def _install_diary_filter_loop(self, max_diaries: int) -> None:
        """后台循环：等待 livingmemory 就绪后安装日记过滤补丁。"""
        try:
            success = await install_diary_filter_with_retries(
                get_engine_fn=self.lm_client.get_memory_engine,
                max_diaries=max_diaries,
                max_attempts=20,
                interval=30.0,
            )
            if success:
                # 记录已安装的 engine 引用，便于 terminate 时卸载
                try:
                    self._diary_filter_engine = await self.lm_client.get_memory_engine()
                except Exception:
                    self._diary_filter_engine = None
        except asyncio.CancelledError:
            logger.debug("[LMPatch] 日记过滤补丁安装任务被取消")
            raise
        except Exception as e:
            logger.warning(f"[LMPatch] 日记过滤补丁安装任务异常: {e}", exc_info=True)

    # ==================== 会话暂停补丁（/lmpause） ====================

    def _start_pause_install(self) -> None:
        """启动后台任务：等待 livingmemory 就绪后安装暂停拦截。"""
        if self._pause_install_task is not None and not self._pause_install_task.done():
            return
        self._pause_install_task = asyncio.create_task(self._install_pause_loop())
        self._pause_install_task.set_name("lm_patch_pause_install")

    async def _install_pause_loop(self) -> None:
        """后台循环：等待 livingmemory 就绪后包装 add_message。"""
        try:
            conversation_manager = await install_pause_with_retries(
                get_cm_fn=self.lm_client.get_conversation_manager,
                guard=self.pause_guard,
                max_attempts=120,
                interval=10.0,
            )
            if conversation_manager is not None:
                self._pause_conversation_manager = conversation_manager
        except asyncio.CancelledError:
            logger.debug("[LMPatch] 会话暂停补丁安装任务被取消")
            raise
        except Exception as e:
            logger.warning(f"[LMPatch] 会话暂停补丁安装任务异常: {e}", exc_info=True)

    async def _ensure_pause_guard_installed(self) -> bool:
        """确保暂停拦截已安装（命令路径的兜底，覆盖启动后迟到的就绪）。"""
        conversation_manager = await self.lm_client.get_conversation_manager()
        if conversation_manager is None:
            return False
        if not install_pause_guard(conversation_manager, self.pause_guard):
            return False
        self._pause_conversation_manager = conversation_manager
        return True

    # ==================== 聊天指令 ====================

    @filter.command("lmpause", alias={"记忆暂停"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_lmpause(self, event: AstrMessageEvent):
        """[Admin] 暂停/恢复当前会话的记忆记录。

        暂停期间的消息不写入 LivingMemory，因此不计入轮次、不会被总结进
        长期记忆；群聊的被动消息捕获一并停止。恢复时按「截断」处理：
        暂停前的待总结轮次作废，之后从 0 重新计数。固定 24 小时自动恢复。
        """
        try:
            return await self._handle_lmpause(event)
        except Exception as e:
            logger.error(f"[LMPatch] 执行 /lmpause 失败: {e}", exc_info=True)
            return event.plain_result("执行 /lmpause 时出错，请查看后台日志。")

    async def _handle_lmpause(self, event: AstrMessageEvent):
        session_id = event.unified_msg_origin
        if not session_id:
            return event.plain_result("无法识别当前会话，操作未执行。")

        parts = (event.message_str or "").strip().split()
        arg = parts[1].lower() if len(parts) > 1 else ""

        if arg in ("on", "开", "开启", "pause"):
            return await self._pause_session(event, session_id)
        if arg in ("off", "关", "关闭", "resume"):
            return await self._resume_session(event, session_id)
        if arg in ("status", "状态"):
            return await self._pause_status(event, session_id)
        if arg:
            return event.plain_result(
                "用法：/lmpause [on|off|status]，不带参数为切换开关。"
            )

        # 无参数：按当前状态切换
        remaining = await self.pause_guard.get_remaining(session_id)
        if remaining is None:
            return await self._pause_session(event, session_id)
        return await self._resume_session(event, session_id)

    async def _pause_session(self, event: AstrMessageEvent, session_id: str):
        if not await self._ensure_pause_guard_installed():
            return event.plain_result(
                "LivingMemory 尚未就绪，暂停未生效。请等记忆系统初始化完成后再试。"
            )
        await self.pause_guard.pause(session_id)
        return event.plain_result(
            "已暂停本会话的记忆记录。暂停期间的消息不计轮次、不写入长期记忆；"
            "再次发送 /lmpause 恢复，24 小时后自动恢复。"
        )

    async def _resume_session(self, event: AstrMessageEvent, session_id: str):
        if await self.pause_guard.phase(session_id) is None:
            return event.plain_result("本会话当前未处于暂停状态。")
        cut_ok = await self.pause_guard.resume(session_id, reason="manual")
        if cut_ok:
            return event.plain_result(
                "已恢复本会话的记忆记录。暂停前的待总结轮次已作废，"
                "从现在起重新计数。"
            )
        return event.plain_result(
            "已切换为恢复状态，但进度截断尚未完成（记忆系统未就绪或有总结任务在执行），"
            "待其空闲后会自动完成截断。"
        )

    async def _pause_status(self, event: AstrMessageEvent, session_id: str):
        phase = await self.pause_guard.phase(session_id)
        if phase == "pending_cut":
            return event.plain_result(
                "本会话记忆记录：已恢复，进度截断待记忆系统空闲后自动完成。"
            )
        if phase != "paused":
            return event.plain_result("本会话记忆记录：正常计数。")
        remaining = await self.pause_guard.get_remaining(session_id) or 0.0
        hours = int(remaining // 3600)
        minutes = int((remaining % 3600) // 60)
        return event.plain_result(
            f"本会话记忆记录：已暂停（约 {hours} 小时 {minutes} 分后自动恢复）。"
        )

    async def terminate(self) -> None:
        """插件停止：先停止调度器与初始化任务，再关闭数据库连接。"""
        logger.info("[LMPatch] 插件正在停止...")

        # 1. 停止后台调度（cancel 所有 task）
        try:
            await self.scheduler.stop()
        except Exception as e:
            logger.warning(f"[LMPatch] 停止调度器时出错: {e}")

        # 2. 取消记忆压缩初始化后台任务（如有）
        try:
            task = getattr(self.memory_compactor, "_init_task", None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except Exception:
                    pass
        except Exception as e:
            logger.warning(f"[LMPatch] 取消压缩初始化任务时出错: {e}")

        # 3. 取消日记过滤补丁安装任务并卸载已安装的补丁
        try:
            if self._diary_filter_task is not None and not self._diary_filter_task.done():
                self._diary_filter_task.cancel()
                try:
                    await self._diary_filter_task
                except Exception:
                    pass
            self._diary_filter_task = None
        except Exception as e:
            logger.warning(f"[LMPatch] 取消日记过滤安装任务时出错: {e}")

        try:
            if self._diary_filter_engine is not None:
                uninstall_diary_filter(self._diary_filter_engine)
                self._diary_filter_engine = None
        except Exception as e:
            logger.warning(f"[LMPatch] 卸载日记过滤补丁时出错: {e}")

        # 4. 取消会话暂停补丁安装任务并卸载已安装的拦截
        try:
            if self._pause_install_task is not None and not self._pause_install_task.done():
                self._pause_install_task.cancel()
                try:
                    await self._pause_install_task
                except Exception:
                    pass
            self._pause_install_task = None
        except Exception as e:
            logger.warning(f"[LMPatch] 取消会话暂停安装任务时出错: {e}")

        try:
            if self._pause_conversation_manager is not None:
                uninstall_pause_guard(self._pause_conversation_manager)
                self._pause_conversation_manager = None
            # LivingMemory 可能在运行期重载过，当前实例也要尝试卸载一次
            current_cm = await self.lm_client.get_conversation_manager()
            if current_cm is not None:
                uninstall_pause_guard(current_cm)
        except Exception as e:
            logger.warning(f"[LMPatch] 卸载会话暂停补丁时出错: {e}")

        # 5. 关闭本地数据库
        try:
            await self.store.close()
        except Exception as e:
            logger.warning(f"[LMPatch] 关闭数据库时出错: {e}")

        self._initialized = False
        logger.info("[LMPatch] 插件已停止")

    # ==================== 事件钩子（补丁） ====================

    @filter.after_message_sent()
    async def handle_session_reset_patch(self, event: AstrMessageEvent):
        """[Patch] /reset 后复核并兜底清空 livingmemory 的会话上下文。

        AstrBot 4.26+ 把 /reset 的 extra 键名从 _clean_ltm_session 改为
        _clean_group_context_session，旧版 livingmemory 只监听旧键名，导致
        /reset 后对话消息仍留在 livingmemory 自己的数据库里，最终被总结进
        长期记忆（"重置后 Bot 还记得重置前的事"）。

        v1.1.6 及以前：本钩子无条件代为触发清理（与 livingmemory 自身钩子重复，
        幂等，但日志里会出现两条清理记录）。

        v1.1.7：改为探测 livingmemory 源码里是否有 _clean_group_context_session
        字符串，有就让位。**这是能力探测，不是结果验证** —— AstrBot 的钩子分发会
        按当前配置文件的「可用插件」名单过滤 handler（plugins_name），
        "livingmemory 有能力处理" 并不等于 "它的钩子真会被调用"；一旦它被过滤
        或被更早的 handler 用 stop_event 中断，就会变成两边都不清理的静默失效。

        v1.1.8：不再依赖对方，改为**运行时复核结果**——直接读 livingmemory 中该
        会话的消息条数：为 0 说明已被清理，无需干预；仍有残留则兜底补一次。

        复核是无竞态的：call_event_hook 串行 await 各 after_message_sent handler，
        本次钩子执行期间不可能有新消息写入，因此不会误删用户刚发的新消息。
        顺序也无关：无论两个钩子谁先执行，最终结果都一致（幂等）。
        """
        if not event.get_extra("_clean_group_context_session", False):
            return

        session_id = event.unified_msg_origin
        if not session_id:
            return

        plugin = await self.lm_client.get_plugin()
        if plugin is None:
            logger.debug("[LMPatch] /reset 补丁：livingmemory 插件不可用，跳过")
            return

        event_handler = getattr(plugin, "event_handler", None)
        if event_handler is None:
            logger.debug("[LMPatch] /reset 补丁：livingmemory 无 event_handler，跳过")
            return

        conv_mgr = getattr(event_handler, "conversation_manager", None)
        if conv_mgr is None:
            logger.debug("[LMPatch] /reset 补丁：livingmemory 无 conversation_manager，跳过")
            return

        store = getattr(conv_mgr, "store", None)
        if store is None or getattr(store, "connection", None) is None:
            logger.debug("[LMPatch] /reset 补丁：livingmemory 会话存储不可用，跳过")
            return

        # 复核：该会话在 livingmemory 里还剩多少条消息
        try:
            remaining = await store.get_message_count(session_id)
        except Exception as e:
            logger.warning(
                f"[LMPatch] /reset 补丁：复核 livingmemory 会话消息数失败，"
                f"将直接兜底清理（幂等）: {e}"
            )
            remaining = -1

        if remaining == 0:
            logger.debug(
                "[LMPatch] /reset 补丁：livingmemory 已自行清空该会话，无需补清"
            )
            return

        # 仍有残留（或复核失败）→ 兜底补一次清理
        try:
            await event_handler.handle_session_reset(event)
            residue = remaining if remaining >= 0 else "未知"
            logger.info(
                f"[LMPatch] /reset 补丁：livingmemory 未清空该会话（残留 {residue} 条），已兜底补清"
            )
        except Exception as e:
            logger.warning(f"[LMPatch] /reset 补丁：兜底清理 livingmemory 会话失败: {e}")

    @filter.after_message_sent()
    async def handle_forget_patch(self, event: AstrMessageEvent):
        """[Patch] 同步 amnesia 插件 /forget 命令到 livingmemory。

        amnesia 插件的 /forget 只清 AstrBot 的 conversation_manager（删除
        conversation_history 最新 N 轮），完全不触碰 livingmemory 的独立
        SQLite 数据库。导致被 /forget 的对话仍留在 livingmemory 中，仍被
        计入 unsummarized_rounds，最终被总结进长期记忆。

        本钩子在 /forget 执行后，同步删除 livingmemory 中对应的最新 N 轮
        消息，使其不计入轮次也不会被总结进记忆。

        **轮次定义必须与 amnesia 保持一致**：amnesia v1.1.7（2026-09-01）起
        改为「以每条 user 消息作为独立轮次起点」，并明确不再依赖历史长度的
        奇偶性。本钩子同步改为调用 `core/forget_rule.split_index_for_rounds`
        —— 该函数是本插件里这条规则的唯一来源，amnesia 再改时只同步它。

        ⚠️ 不兼容 amnesia 的 /cancel_forget 反悔机制：反悔时 AstrBot 侧
        恢复，但 livingmemory 侧不恢复（影响是"少记"，而非"记错"）。
        """
        # 检测是否是 /forget 命令（排除 /forget_status /forget_help /cancel_forget）
        message_str = (event.message_str or "").strip()
        if not message_str.startswith("/forget"):
            return
        if message_str.startswith("/forget_"):
            return
        if message_str == "/cancel_forget":
            return

        # 解析 round_count
        parts = message_str.split()
        if len(parts) == 1:
            round_count = 1
        elif len(parts) == 2:
            try:
                round_count = int(parts[1])
            except ValueError:
                return  # 非数字参数，amnesia 会报错，跳过
        else:
            return

        if not 1 <= round_count <= 10:
            return

        # 获取 livingmemory 插件实例
        plugin = await self.lm_client.get_plugin()
        if plugin is None:
            logger.debug("[LMPatch] /forget 补丁：livingmemory 插件不可用，跳过")
            return

        event_handler = getattr(plugin, "event_handler", None)
        if event_handler is None:
            logger.debug("[LMPatch] /forget 补丁：livingmemory 无 event_handler，跳过")
            return

        conv_mgr = getattr(event_handler, "conversation_manager", None)
        if conv_mgr is None:
            logger.debug("[LMPatch] /forget 补丁：livingmemory 无 conversation_manager，跳过")
            return

        store = getattr(conv_mgr, "store", None)
        if store is None or store.connection is None:
            logger.debug("[LMPatch] /forget 补丁：livingmemory store 不可用，跳过")
            return

        session_id = event.unified_msg_origin

        try:
            # 获取当前消息总数
            total = await store.get_message_count(session_id)
            if total == 0:
                logger.debug(f"[LMPatch] /forget 补丁：session={session_id} 无消息，跳过")
                return

            # 获取全部消息（按时间升序），用于定位最近 N 轮的切割点
            messages = await store.get_messages_range(
                session_id, offset=0, limit=total
            )

            # 与 amnesia v1.1.7 对齐：以每条 user 消息为轮次起点定位切割点
            # （规则与依据见 core/forget_rule.py；不要再退回「(user, assistant) 成对回溯」）
            split_index = split_index_for_rounds(messages, round_count)
            if split_index is None:
                rounds_found = len(user_message_indices(messages))
                logger.warning(
                    f"[LMPatch] /forget 补丁：livingmemory 中只找到 {rounds_found} 轮"
                    f"可删除（请求 {round_count} 轮），session={session_id}，本次不删除"
                )
                return

            # 收集要删除的消息 ID
            to_delete = messages[split_index:]
            delete_ids = [m.id for m in to_delete if hasattr(m, "id")]
            if not delete_ids:
                return

            # 执行删除（加写锁，事务内删除消息 + 更新 session 计数）
            async with store._write_lock:
                placeholders = ",".join("?" * len(delete_ids))
                cursor = await store.connection.execute(
                    f"DELETE FROM messages WHERE id IN ({placeholders}) AND session_id = ?",
                    (*delete_ids, session_id),
                )
                deleted = max(0, cursor.rowcount)

                # 更新 session 的 message_count
                new_count = max(0, total - deleted)
                await store.connection.execute(
                    "UPDATE sessions SET message_count = ? WHERE session_id = ?",
                    (new_count, session_id),
                )
                await store.connection.commit()

            # 清除 conversation_manager 的 LRU 缓存（下次读取时重新加载）
            cache = getattr(conv_mgr, "_cache", None)
            cache_lock = getattr(conv_mgr, "_cache_lock", None)
            if cache is not None and cache_lock is not None:
                async with cache_lock:
                    if session_id in cache:
                        del cache[session_id]

            logger.info(
                f"[LMPatch] /forget 补丁：已从 livingmemory 删除 {deleted} 条消息"
                f"（{round_count} 轮），session={session_id}，剩余 {new_count} 条"
            )
        except Exception as e:
            logger.warning(f"[LMPatch] /forget 补丁：同步删除 livingmemory 消息失败: {e}")
