"""AstrBot 天使化身桥接插件入口（main.py）。"""

from __future__ import annotations

import asyncio
import os
import random
import time
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.message import TextPart

from .bridge.action_dispatcher import ActionDispatcher
from .bridge.instance_registry import InstanceRegistry
from .bridge.protocol import (
    DIR_C2S,
    DIR_S2C,
    MSG_ACTION,
    MSG_STATE_REPORT,
    Envelope,
    generate_ws_token,
    make_envelope,
    normalize_ws_path,
    validate_port,
)
from .bridge.ws_client import BridgeWebSocketClientManager
from .bridge.ws_server import BridgeWebSocketServer
from .core.action_tool import McActionTool
from .core.angelheart_sync import sync_angel_heart_profile_aliases
from .core.context_builder import (
    ParsedGameInput,
    format_avatar_system_instruction,
    format_temp_world_context,
    parse_incoming_envelope,
)
from .core.context_pruner import prune_avatar_contexts
from .core.cross_platform import can_im_query, can_im_remote_action
from .core.event_factory import (
    PLATFORM_NAME,
    AngelAvatarEvent,
    create_synthetic_event,
    discover_available_astrbot_bots,
    sync_bot_persona,
)
from .core.event_scheduler import BotEventScheduler
from .core.platform_utils import is_avatar_platform_event
from .core.query_tool import QueryAvatarStateTool

ANGEL_HEART_PLUGIN_NAME = "astrbot_plugin_angel_heart"


def _plugin_version() -> str:
    try:
        meta_path = os.path.join(os.path.dirname(__file__), "metadata.yaml")
        with open(meta_path, encoding="utf-8") as f:
            for line in f:
                if line.startswith("version:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "1.0.2-beta"


@register(
    "astrbot_plugin_angel_avatar",
    "0x-supdriver",
    "把 Minecraft 假人接入 AstrBot 人格与记忆系统（兼容天使之魂，隔离天使之心）",
    _plugin_version(),
    "https://github.com/0x-supdriver/astrbot_plugin_angel_avatar",
)
class AngelAvatarPlugin(Star):
    """天使化身 AstrBot 桥接插件。"""

    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None) -> None:
        super().__init__(context)
        self.context = context
        self.config = config if isinstance(config, dict) else {}
        self.registry = InstanceRegistry()
        self.dispatcher = ActionDispatcher(self.registry, logger)
        self.event_scheduler = BotEventScheduler()
        self._ws_server: BridgeWebSocketServer | None = None
        self._ws_host: str = ""
        self._ws_port: int = 0
        self._ws_path: str = "/"
        self._ws_client_mgr = BridgeWebSocketClientManager(
            registry=self.registry,
            dispatcher=self.dispatcher,
            on_game_event=self._handle_game_envelope,
            logger=logger,
            on_connect=self._handle_bot_connect,
            on_disconnect=self._handle_bot_disconnect,
        )
        self._sync_lock = asyncio.Lock()
        self._idle_task: asyncio.Task[None] | None = None
        self._last_autonomous_at: dict[str, float] = {}
        self._virtual_platform: Any = None

        # 首次启动若 ws_token 为空，自动生成高强度随机 Token 并持久化
        self._ensure_ws_token()

        # 先按现有配置建好本地注册表，避免启动早期请求找不到条目
        self.registry.sync_from_config(self.config, discovered_bots=[])

        self._mc_action_tool = McActionTool(
            dispatcher=self.dispatcher,
            get_window_limit=self._get_action_window_sec,
            allow_im_remote_action=lambda ev: can_im_remote_action(ev, self.config),
        )
        self._query_state_tool = QueryAvatarStateTool(
            dispatcher=self.dispatcher,
            allow_im_query=lambda ev: can_im_query(ev, self.config),
            max_entities_getter=self._get_surroundings_max_entities,
        )
        self.context.add_llm_tools(self._mc_action_tool, self._query_state_tool)

        # 注册独立配置页 WebUI API 路由
        try:
            from .web_api import register_all_routes

            register_all_routes(self.context, self)
            logger.info("[angel_avatar] 已注册独立配置页 WebUI API 路由")
        except Exception as exc:
            logger.warning(f"[angel_avatar] WebUI API 路由注册失败（不影响核心功能）: {exc}")

    def _ensure_ws_token(self) -> bool:
        """确保 ws_token 非空；为空时自动随机生成并写回配置。"""
        token = str(self.config.get("ws_token") or "").strip()
        if not token:
            new_token = generate_ws_token()
            self.config["ws_token"] = new_token
            self._save_config_if_supported()
            logger.info("[angel_avatar] 检测到 ws_token 为空，已自动生成随机鉴权 Token 并写入配置。")
            return True
        return False

    def _get_action_window_sec(self) -> float:
        raw = self.config.get("action_time_window_sec", 60)
        try:
            val = float(raw)
            return val if val > 0 else 60.0
        except (TypeError, ValueError):
            return 60.0

    def _get_surroundings_max_entities(self) -> int:
        group = self.config.get("token_consumption")
        raw = group.get("surroundings_max_entities", 16) if isinstance(group, dict) else 16
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return 16
        return max(1, min(64, val))

    def _save_config_if_supported(self) -> None:
        save_fn = getattr(self.config, "save_config", None)
        if callable(save_fn):
            try:
                save_fn()
            except Exception as exc:
                logger.warning(f"[angel_avatar] 保存配置失败: {exc}")

    async def _refresh_registry_from_astrbot(self) -> None:
        async with self._sync_lock:
            discovered = await discover_available_astrbot_bots(self.context)
            changed, removed_ids = self.registry.sync_from_config(
                self.config, discovered_bots=discovered
            )
            for removed_id in removed_ids:
                await self.dispatcher.cancel_bot_tasks(removed_id)
                conn = self.registry.get_connection(removed_id)
                if conn is not None:
                    try:
                        await conn.close_ws(4003, "bot removed or disabled in config")
                    except Exception:
                        pass
                    self.registry.unregister_connection(removed_id, conn)
            if changed:
                self._save_config_if_supported()

    def _check_global_whitelist_hint(self) -> None:
        try:
            global_cfg = self.context.get_config()
            psettings = global_cfg.get("platform_settings", {}) or {}
            if not psettings.get("enable_id_white_list", False):
                return
            whitelist = {
                str(item).strip()
                for item in (psettings.get("id_whitelist") or [])
                if str(item).strip()
            }
            if not whitelist:
                return
            missing = [
                bot.umo
                for bot in self.registry.list_bots()
                if bot.enabled and bot.umo not in whitelist and bot.astrbot_id not in whitelist
            ]
            if missing:
                logger.warning(
                    "[angel_avatar] 检测到 AstrBot 全局会话白名单已开启，以下假人 ID 尚未在白名单中，"
                    f"事件可能被 WhitelistCheckStage 拦截：{missing}。"
                    "请在 AstrBot WebUI -> 配置 -> 访问控制 -> 白名单 中添加上述 UMO 或 astrbot_id。"
                )
        except Exception as exc:
            logger.debug(f"[angel_avatar] 白名单状态检查失败: {exc}")

    def _get_plugin_policy(self) -> dict[str, Any]:
        return {
            "event_rate_limit_sec": float(self.config.get("event_rate_limit_sec", 1.5) or 0.0),
            "damage_cooldown_sec": float(self.config.get("damage_cooldown_sec", 2.5) or 0.0),
            "action_time_window_sec": int(self._get_action_window_sec()),
        }

    async def _ensure_ws_server(self) -> None:
        host = str(self.config.get("ws_host") or "0.0.0.0").strip() or "0.0.0.0"
        port, port_err = validate_port(self.config.get("ws_port", 6199))
        if port_err:
            logger.warning(f"[angel_avatar] {port_err}")
            self.config["ws_port"] = port
            self._save_config_if_supported()

        path, path_err = normalize_ws_path(self.config.get("ws_path", "/"))
        if path_err:
            logger.warning(f"[angel_avatar] {path_err}，已回退默认路径 /")
            self.config["ws_path"] = path
            self._save_config_if_supported()

        self._ensure_ws_token()
        token = str(self.config.get("ws_token") or "").strip()

        if self._ws_server is not None:
            if host == self._ws_host and port == self._ws_port and path == self._ws_path:
                self._ws_server.update_token(token)
                return
            await self._ws_server.close()
            self._ws_server = None

        self._ws_server = BridgeWebSocketServer(
            host=host,
            port=port,
            path=path,
            token=token,
            registry=self.registry,
            dispatcher=self.dispatcher,
            on_game_event=self._handle_game_envelope,
            logger=logger,
            policy_provider=self._get_plugin_policy,
            on_connect=self._handle_bot_connect,
            on_disconnect=self._handle_bot_disconnect,
        )
        self._ws_host = host
        self._ws_port = port
        self._ws_path = path
        await self._ws_server.start()

    async def _sync_reverse_clients(self) -> None:
        try:
            await self._ws_client_mgr.sync_bots(self.registry.list_bots())
        except Exception as exc:
            logger.error(f"[angel_avatar] 同步反向 WebSocket 客户端失败: {exc}", exc_info=True)

    def _get_angel_heart_plugin(self) -> Any:
        """获取已激活的天使之心插件实例（未安装或未激活时返回 None）。"""
        try:
            all_stars = self.context.get_all_stars() or []
            for star in all_stars:
                if getattr(star, "name", "") == ANGEL_HEART_PLUGIN_NAME and bool(
                    getattr(star, "activated", True)
                ):
                    return getattr(star, "star_cls", None) or getattr(star, "instance", None)
        except Exception:
            pass
        return None

    def _sync_angel_heart_aliases(self, astrbot_id: str, *, online: bool = True) -> None:
        bot = self.registry.get_bot(astrbot_id)
        if bot is None:
            return
        ah_plugin = self._get_angel_heart_plugin()
        if ah_plugin is None:
            return
        snap = self.registry.get_snapshot(astrbot_id)
        conn = self.registry.get_connection(astrbot_id)
        meta = (conn.metadata if conn else {}) or {}
        mc_display_name = (
            snap.mc_display_name
            or str(meta.get("display_name") or "").strip()
            if online
            else ""
        )
        mc_player_id = (
            snap.mc_player_id
            or str(meta.get("player_id") or "").strip()
            if online
            else ""
        )
        sync_angel_heart_profile_aliases(
            ah_plugin,
            bot,
            mc_display_name=mc_display_name,
            mc_player_id=mc_player_id,
            online=online,
            logger=logger,
        )

    async def _handle_bot_connect(self, astrbot_id: str) -> None:
        """假人上线时同步最新游戏内 display_name / player_id 到天使之心唤醒词。"""
        self._sync_angel_heart_aliases(astrbot_id, online=True)

    async def _handle_bot_disconnect(self, astrbot_id: str) -> None:
        """假人断连时清理其定时任务与待处理事件队列，并刷新天使之心唤醒词清除旧服运行时名称。"""
        cancelled = await self.dispatcher.cancel_bot_tasks(astrbot_id)
        self.event_scheduler.clear_bot(astrbot_id)
        self._sync_angel_heart_aliases(astrbot_id, online=False)
        if cancelled:
            logger.debug(f"[angel_avatar] 假人 {astrbot_id} 断连，已取消 {cancelled} 个定时任务")

    async def _send_proactive_text(self, astrbot_id: str, text: str) -> None:
        """AstrBot 主动发送（send_message_to_user / cron 投递）到假人会话：按配置转为游戏内 say。"""
        if not bool(self.config.get("forward_llm_reply_as_say", False)):
            logger.debug(f"[angel_avatar] 主动消息发往假人 {astrbot_id}（未开启回复转 say，已忽略）: {text[:60]}")
            return
        await self._send_say_from_event(astrbot_id, text)

    def _register_virtual_platform(self) -> None:
        """把虚拟平台实例挂进 platform_manager，让 Context.send_message 能找到 angelavatar。"""
        if self._virtual_platform is not None:
            return
        try:
            from .core.platform_adapter import AngelAvatarPlatform

            inst = AngelAvatarPlatform(self.context.get_event_queue(), self._send_proactive_text)
            insts = self.context.platform_manager.platform_insts
            if any(getattr(p.meta(), "id", None) == inst.meta().id for p in insts):
                return
            insts.append(inst)
            self._virtual_platform = inst
            logger.info("[angel_avatar] 已注册虚拟平台 angelavatar（支持主动消息/定时任务投递）")
        except Exception as exc:
            logger.warning(f"[angel_avatar] 虚拟平台注册失败（不影响核心功能）: {exc}")

    def _unregister_virtual_platform(self) -> None:
        inst, self._virtual_platform = self._virtual_platform, None
        if inst is None:
            return
        try:
            insts = self.context.platform_manager.platform_insts
            if inst in insts:
                insts.remove(inst)
        except Exception:
            pass

    @filter.on_astrbot_loaded()
    async def on_loaded(self) -> None:
        self._register_virtual_platform()
        await self._refresh_registry_from_astrbot()
        self._check_global_whitelist_hint()
        try:
            await self._ensure_ws_server()
        except Exception as exc:
            logger.error(f"[angel_avatar] 启动 WebSocket 服务失败: {exc}", exc_info=True)
        await self._sync_reverse_clients()
        self._ensure_autonomous_idle_task()

    async def _on_config_saved_async(self) -> None:
        await self._refresh_registry_from_astrbot()
        self._check_global_whitelist_hint()
        await self._ensure_ws_server()
        await self._sync_reverse_clients()

    def on_config_saved(self) -> None:
        """WebUI 保存插件配置后热更新唯一事实源、Token 与监听端口。"""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._on_config_saved_async())
        except RuntimeError:
            self.registry.sync_from_config(self.config, discovered_bots=[])

    async def terminate(self) -> None:
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
            try:
                await self._idle_task
            except asyncio.CancelledError:
                pass
        self._idle_task = None
        self.event_scheduler.shutdown()
        self._unregister_virtual_platform()
        await self.dispatcher.shutdown()
        await self._ws_client_mgr.close()
        if self._ws_server is not None:
            await self._ws_server.close()
            self._ws_server = None
        try:
            self.context.provider_manager.llm_tools.remove_func("mc_action")
            self.context.provider_manager.llm_tools.remove_func("query_avatar_state")
        except Exception:
            pass

    async def _send_say_from_event(self, astrbot_id: str, text: str) -> None:
        conn = self.registry.get_connection(astrbot_id)
        if conn is None:
            return
        env = make_envelope(
            MSG_ACTION,
            {
                "tasks": [
                    {
                        "action": "say",
                        "args": {"text": text},
                    }
                ]
            },
            direction=DIR_S2C,
        )
        try:
            await conn.send_text(env.to_json())
        except Exception as exc:
            logger.warning(f"[angel_avatar] 转发 say 给 {astrbot_id} 失败: {exc}")

    async def _handle_game_envelope(self, astrbot_id: str, envelope: Envelope) -> None:
        """把模组上行的 state_report / event 转为合成 AstrMessageEvent 推入主管道。"""
        bot = self.registry.get_bot(astrbot_id)
        if bot is None or not bot.enabled:
            return

        snapshot = self.registry.get_snapshot(astrbot_id)
        conn = self.registry.get_connection(astrbot_id)
        prev_identity = (snapshot.mc_display_name, snapshot.mc_player_id)
        player_id = snapshot.mc_player_id or str((conn.metadata if conn else {}).get("player_id") or "")

        parsed = parse_incoming_envelope(
            bot,
            envelope,
            snapshot,
            bot_player_id=player_id,
        )
        # capabilities / runtime 携带最新 display_name 或 player_id 时同步更新连接元数据与天使之心唤醒词
        curr_identity = (snapshot.mc_display_name, snapshot.mc_player_id)
        if curr_identity != prev_identity:
            if conn is not None:
                if snapshot.mc_display_name:
                    conn.metadata["display_name"] = snapshot.mc_display_name
                if snapshot.mc_player_id:
                    conn.metadata["player_id"] = snapshot.mc_player_id
            self._sync_angel_heart_aliases(astrbot_id, online=True)
        if not parsed.should_trigger or not parsed.prompt_text:
            return

        min_interval = float(self.config.get("event_rate_limit_sec", 1.5) or 0.0)
        damage_cooldown = float(self.config.get("damage_cooldown_sec", 2.5) or 0.0)
        if not self.registry.should_trigger_pipeline(
            astrbot_id,
            event_name=parsed.event_name,
            min_interval_sec=min_interval,
            damage_cooldown_sec=damage_cooldown,
            high_priority=parsed.is_high_priority,
        ):
            return

        await self._enqueue_bot_turn(astrbot_id, parsed, envelope)

    def _is_angel_heart_active(self) -> bool:
        """检测天使之心插件是否已安装并激活（未安装时公屏聊天自动降级直通，防止消息被框架静音）。"""
        try:
            all_stars = self.context.get_all_stars() or []
            return any(
                getattr(star, "name", "") == ANGEL_HEART_PLUGIN_NAME
                and bool(getattr(star, "activated", True))
                for star in all_stars
            )
        except Exception:
            return False

    async def _enqueue_bot_turn(
        self,
        astrbot_id: str,
        parsed: ParsedGameInput,
        envelope: Envelope,
    ) -> None:
        bypass_angelheart = bool(self.config.get("bypass_angelheart", False))
        route_chat_to_angelheart = (
            (not bypass_angelheart)
            and parsed.is_chat
            and (not parsed.is_private_chat)
            and self._is_angel_heart_active()
        )

        async def _dispatch_to_pipeline() -> None:
            if self.registry.get_connection(astrbot_id) is None:
                return
            latest_bot = self.registry.get_bot(astrbot_id)
            if latest_bot is None or not latest_bot.enabled:
                return
            try:
                await sync_bot_persona(self.context, latest_bot)
            except Exception as exc:
                logger.debug(f"[angel_avatar] 同步假人 {astrbot_id} 人格失败（继续使用默认）: {exc}")

            latest_snapshot = self.registry.get_snapshot(astrbot_id)
            live_conn = self.registry.get_connection(astrbot_id)
            conn_meta = (live_conn.metadata if live_conn else {}) or {}
            rt_pid = str((latest_snapshot.runtime_state or {}).get("player_id") or "").strip()
            mention_aliases = [
                latest_snapshot.mc_display_name,
                latest_snapshot.mc_player_id,
                str(conn_meta.get("player_id") or "").strip(),
                str(conn_meta.get("display_name") or "").strip(),
                rt_pid,
            ]
            event = create_synthetic_event(
                bot=latest_bot,
                parsed=parsed,
                envelope=envelope,
                snapshot=latest_snapshot,
                bypass_angelheart=bypass_angelheart,
                route_chat_to_angelheart=route_chat_to_angelheart,
                forward_reply_as_say=bool(self.config.get("forward_llm_reply_as_say", False)),
                say_callback=self._send_say_from_event,
                mention_aliases=mention_aliases,
            )
            self.context.get_event_queue().put_nowait(event)

        if route_chat_to_angelheart:
            # 交由天使之心处理时，天使之心自身负责防抖/离场拦截/单飞锁；
            # 若走 event_scheduler，被天使之心 stop_event() 的消息不会触发 after_message_sent 而占用槽位。
            await _dispatch_to_pipeline()
            return

        action = await self.event_scheduler.enqueue(
            astrbot_id,
            parsed.event_name,
            _dispatch_to_pipeline,
        )
        if action != "dispatched":
            logger.debug(
                f"[angel_avatar] 假人 {astrbot_id} 事件 {parsed.event_name} 调度结果: {action} "
                f"(待处理={self.event_scheduler.pending_count(astrbot_id)})"
            )

    def _ensure_autonomous_idle_task(self) -> None:
        if self._idle_task is not None and not self._idle_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            self._idle_task = loop.create_task(self._autonomous_idle_loop())
        except RuntimeError:
            pass

    async def _autonomous_idle_loop(self) -> None:
        """空闲自主找事做后台巡检：仅在开启且假人长期无交互/无任务时按概率触发。"""
        while True:
            try:
                await asyncio.sleep(30.0)
                if not bool(self.config.get("enable_autonomous_idle", False)):
                    continue
                interval_sec = max(
                    30.0, float(self.config.get("autonomous_idle_interval_sec", 180) or 180.0)
                )
                prob = float(self.config.get("autonomous_idle_probability", 0.35) or 0.0)
                prob = max(0.0, min(1.0, prob))
                if prob <= 0.0:
                    continue

                now = time.time()
                for bot in self.registry.list_bots():
                    if not bot.enabled or self.registry.get_connection(bot.astrbot_id) is None:
                        continue
                    if self.event_scheduler.is_busy(bot.astrbot_id):
                        continue
                    snap = self.registry.get_snapshot(bot.astrbot_id)
                    rt = snap.runtime_state or {}
                    if rt.get("running") or rt.get("queued"):
                        continue
                    last_active = max(
                        float(snap.updated_at or 0.0),
                        self._last_autonomous_at.get(bot.astrbot_id, 0.0),
                    )
                    if (now - last_active) < interval_sec:
                        continue
                    self._last_autonomous_at[bot.astrbot_id] = now
                    if random.random() >= prob:
                        continue

                    parsed = ParsedGameInput(
                        prompt_text=(
                            "[自主空闲时刻] 当前周围暂时没有玩家对话或待执行任务。"
                            "请结合当前状态与周围环境，按你的人格自然决定是否找点事做"
                            "（例如围绕家巡回 wander(anchor=\"home\")、去钓鱼、环顾四周、做个轻松的 emote 等）；"
                            "若想休息也可以不调用任何工具。"
                        ),
                        sender_id=bot.astrbot_id,
                        sender_name=bot.display_name,
                        event_name="state_idle",
                        is_chat=False,
                        should_trigger=True,
                    )
                    env = make_envelope(
                        MSG_STATE_REPORT,
                        {"kind": "autonomous_idle"},
                        direction=DIR_C2S,
                    )
                    await self._enqueue_bot_turn(bot.astrbot_id, parsed, env)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug(f"[angel_avatar] 自主空闲巡检异常: {exc}")

    @filter.after_message_sent(priority=10)
    async def on_avatar_after_message_sent(self, event: AstrMessageEvent) -> None:
        """假人单回合管线完成后立即释放调度槽位，放出高优先级待处理事件。"""
        if not isinstance(event, AngelAvatarEvent) and event.get_platform_name() != PLATFORM_NAME:
            return
        if event.get_extra("angelavatar_routed_to_angelheart", False):
            return
        astrbot_id = str(
            event.get_extra("angelavatar_bot_id") or event.get_session_id() or ""
        ).strip()
        if astrbot_id:
            await self.event_scheduler.on_turn_finished(astrbot_id)

    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE | filter.EventMessageType.OTHER_MESSAGE,
        priority=999,
    )
    async def on_avatar_other_message(self, event: AstrMessageEvent) -> None:
        """隔离天使之心事件钩子：非公屏聊天游戏事件始终跳过天使之心，保留天使之魂；公屏聊天按开关决定是否接入天使之心。"""
        if not isinstance(event, AngelAvatarEvent) and event.get_platform_name() != PLATFORM_NAME:
            return

        if not event.get_extra("angelavatar_bypass_angelheart", True):
            return

        # 1. 在 StarRequestSubStage 阶段提前将天使之心从本事件启用插件列表剔除，
        #    避免后续 on_llm_request / on_agent_done / on_decorating_result / after_message_sent 触发。
        if event.plugins_name is None:
            all_stars = self.context.get_all_stars() or []
            event.plugins_name = [
                star.name
                for star in all_stars
                if getattr(star, "activated", True) and star.name != ANGEL_HEART_PLUGIN_NAME
            ]
        else:
            event.plugins_name = [
                name for name in event.plugins_name if name != ANGEL_HEART_PLUGIN_NAME
            ]

        # 2. WakingCheckStage 已提前生成 activated_handlers 列表，且 StarRequestSubStage 直接遍历该列表；
        #    必须同步从当前 activated_handlers 中原地移除排在后面的天使之心 handler，
        #    否则 smart_reply_handler 会照常运行并锁住 assistant_busy，而后续 after_message_sent 又被 plugins_name 拦掉导致死锁 300s。
        activated_handlers = event.get_extra("activated_handlers", None)
        if isinstance(activated_handlers, list):
            for idx in range(len(activated_handlers) - 1, -1, -1):
                handler = activated_handlers[idx]
                mod_path = str(getattr(handler, "handler_module_path", "") or "")
                if ANGEL_HEART_PLUGIN_NAME in mod_path:
                    activated_handlers.pop(idx)

    @filter.on_using_llm_tool()
    async def on_avatar_using_tool(self, event: AstrMessageEvent, tool: Any, tool_args: Any = None) -> None:
        """future_task 创建/删除按“假人身份”记录创建者。

        AstrBot 以 (umo, sender_id) 判定任务归属，而假人事件的 sender_id 随发言人/系统事件变化，
        cron 唤醒事件则固定为会话 ID，导致假人删不掉自己建的任务。仅在 future_task 调用期间，
        把该事件的 get_sender_id 临时固定为假人 astrbot_id（不影响天使之心/天使记忆对发言人的识别）。
        """
        if str(getattr(tool, "name", "") or "") != "future_task" or not is_avatar_platform_event(event):
            return
        astrbot_id = str(
            event.get_extra("angelavatar_bot_id") or event.get_session_id() or ""
        ).strip()
        if astrbot_id:
            event.get_sender_id = lambda _bid=astrbot_id: _bid  # type: ignore[method-assign]

    @filter.on_llm_tool_respond()
    async def on_avatar_tool_respond(
        self, event: AstrMessageEvent, tool: Any, tool_args: Any = None, tool_result: Any = None
    ) -> None:
        if str(getattr(tool, "name", "") or "") == "future_task":
            event.__dict__.pop("get_sender_id", None)

    @filter.on_llm_request(priority=30)
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """为假人事件注入临时游戏状态与动作指南；为普通会话隐藏 mc_action 工具。"""
        is_avatar = isinstance(event, AngelAvatarEvent) or is_avatar_platform_event(event)
        is_cron_avatar = is_avatar and not isinstance(event, AngelAvatarEvent) and (
            event.get_platform_name() != PLATFORM_NAME
        )
        if not is_avatar:
            allow_query = can_im_query(event, self.config)
            allow_remote = can_im_remote_action(event, self.config)
            if req.func_tool is not None:
                if not allow_query:
                    req.func_tool.remove_tool("query_avatar_state")
                if not allow_remote:
                    req.func_tool.remove_tool("mc_action")
            online_ids = self.registry.list_online_ids()
            if (allow_query or allow_remote) and online_ids:
                bot_desc = ", ".join(
                    f"{b.display_name}(astrbot_id={b.astrbot_id})"
                    for b in self.registry.list_bots()
                    if b.astrbot_id in online_ids
                )
                hint = f"[跨端 MC 化身在线] 当前在线假人: {bot_desc}。"
                if allow_query:
                    hint += " 用户询问游戏内情况时可调用 query_avatar_state 查询。"
                if allow_remote:
                    hint += " 当前会话已获白名单授权，必要时可调用 mc_action 远程下发指令。"
                already_has_im_hint = any(
                    isinstance(p, TextPart) and p.text.startswith("[跨端 MC 化身在线]")
                    for p in req.extra_user_content_parts
                )
                if not already_has_im_hint:
                    req.extra_user_content_parts.append(TextPart(text=hint).mark_as_temp())
            return

        astrbot_id = str(
            event.get_extra("angelavatar_bot_id") or event.get_session_id() or ""
        ).strip()
        bot = self.registry.get_bot(astrbot_id)
        if bot is None:
            return

        # 普通 MC 事件的回复已走 say，隐藏 send_message_to_user 防重复；
        # cron/future_task 唤醒事件保留该工具（虚拟平台可投递）。
        if req.func_tool is not None and not is_cron_avatar:
            req.func_tool.remove_tool("send_message_to_user")

        snapshot = self.registry.get_snapshot(astrbot_id)
        if (
            not bool(event.get_extra("angelheart_prompt_rewritten", False))
            and isinstance(req.contexts, list)
            and req.contexts
        ):
            pruned, stats = prune_avatar_contexts(
                req.contexts,
                max_turns=int(self.config.get("context_max_turns", 12) or 0),
                keep_turns=int(self.config.get("context_keep_turns", 6) or 6),
                chat_ttl_sec=float(self.config.get("context_chat_ttl_sec", 900) or 0),
                event_ttl_sec=float(self.config.get("context_event_ttl_sec", 180) or 0),
            )
            if stats.changed:
                req.contexts = pruned
                logger.debug(
                    f"[angel_avatar] 假人 {astrbot_id} 上下文裁剪: "
                    f"{stats.turns_before}->{stats.turns_after} 轮 "
                    f"(过期淘汰={stats.expired_dropped}, 水位淘汰={stats.overflow_dropped})"
                )

        snapshot_text = event.get_extra("angelavatar_snapshot_text")
        if not isinstance(snapshot_text, str) or not snapshot_text.strip():
            event_ttl = float(self.config.get("context_event_ttl_sec", 180) or 0)
            snapshot_text = format_temp_world_context(
                snapshot,
                bot,
                recent_event_ttl_sec=event_ttl,
                exclude_latest_event=True,
                max_entities=self._get_surroundings_max_entities(),
                include_sight=not bool(event.get_extra("angelavatar_has_inline_sight")),
            )

        already_has_snapshot = any(
            isinstance(p, TextPart) and p.text.startswith("[化身身份]")
            for p in req.extra_user_content_parts
        )
        if not already_has_snapshot:
            req.extra_user_content_parts.append(TextPart(text=snapshot_text).mark_as_temp())

        window_sec = int(self._get_action_window_sec())
        sys_marker = f"# Minecraft 天使化身控制说明 ({bot.display_name} / {bot.astrbot_id})"
        if sys_marker not in (req.system_prompt or ""):
            req.system_prompt = (req.system_prompt or "") + format_avatar_system_instruction(
                bot,
                window_sec,
                capabilities_text=snapshot.format_capabilities_prompt(),
            )

    @filter.command("avatar")
    async def avatar_status_command(self, event: AstrMessageEvent):
        """查看当前假人配置与在线连接状态。"""
        bots = self.registry.list_bots()
        if not bots:
            yield event.plain_result("[AngelAvatar] 暂无已配置假人实例。")
            return
        lines = ["[AngelAvatar 假人列表]"]
        for bot in bots:
            conn = self.registry.get_connection(bot.astrbot_id)
            snap = self.registry.get_snapshot(bot.astrbot_id)
            online = "在线" if conn else "离线"
            state = "启用" if bot.enabled else "停用"
            mc_dname = snap.mc_display_name or str((conn.metadata if conn else {}).get("display_name") or "").strip()
            mc_pid = snap.mc_player_id or str((conn.metadata if conn else {}).get("player_id") or "").strip()
            mc_info = ""
            if mc_dname and mc_pid and mc_dname != mc_pid:
                mc_info = f" | mc={mc_dname}({mc_pid})"
            elif mc_dname or mc_pid:
                mc_info = f" | mc={mc_dname or mc_pid}"
            lines.append(
                f"- {bot.display_name} | id={bot.astrbot_id} | persona={bot.persona_id}{mc_info} | {state}/{online}"
            )
        yield event.plain_result("\n".join(lines))
