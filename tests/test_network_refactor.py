"""1.0.7-beta 网络重构单元测试与本地 aiohttp 联调测试。"""

from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any

try:
    import aiohttp
    from aiohttp import web

    _HAS_AIOHTTP = True
except ModuleNotFoundError:
    aiohttp = None  # type: ignore[assignment]
    web = None  # type: ignore[assignment]
    _HAS_AIOHTTP = False

from bridge.action_dispatcher import ActionDispatcher
from bridge.instance_registry import BotEntry, InstanceRegistry
from bridge.protocol import (
    CONN_MODE_BOT_TO_MOD_WS,
    CONN_MODE_BOT_TO_MOD_WSS,
    CONN_MODE_MOD_TO_BOT,
    DIR_C2S,
    MSG_AUTH,
    MSG_EVENT,
    MSG_HEARTBEAT,
    MSG_STATE_REPORT,
    Envelope,
    build_mod_ws_url,
    make_envelope,
    normalize_connection_mode,
    normalize_ws_path,
    redact_url,
    split_mod_ws_url,
    validate_mod_ws_url,
)

if _HAS_AIOHTTP:
    from bridge.ws_client import BridgeWebSocketClientManager
    from bridge.ws_server import BridgeWebSocketServer


class _CaptureLogger:
    def __init__(self) -> None:
        self.records: list[str] = []

    def info(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.records.append(str(msg))

    def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.records.append(str(msg))

    def error(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.records.append(str(msg))

    def debug(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.records.append(str(msg))


class ProtocolNetworkTests(unittest.TestCase):
    def test_normalize_ws_path(self) -> None:
        self.assertEqual(normalize_ws_path(""), ("/", None))
        self.assertEqual(normalize_ws_path("/"), ("/", None))
        self.assertEqual(normalize_ws_path("angelavatar"), ("/angelavatar", None))
        self.assertEqual(normalize_ws_path("/angelavatar/"), ("/angelavatar", None))
        self.assertEqual(normalize_ws_path("//a//b/"), ("/a/b", None))

        _, err = normalize_ws_path("/bad?token=1")
        self.assertIsNotNone(err)
        _, err = normalize_ws_path("/../etc")
        self.assertIsNotNone(err)

    def test_validate_mod_ws_url(self) -> None:
        url, err = validate_mod_ws_url("ws://127.0.0.1:6200/mc", CONN_MODE_BOT_TO_MOD_WS)
        self.assertIsNone(err)
        self.assertEqual(url, "ws://127.0.0.1:6200/mc")

        url, err = validate_mod_ws_url("wss://mc.example.com/avatar", CONN_MODE_BOT_TO_MOD_WSS)
        self.assertIsNone(err)
        self.assertEqual(url, "wss://mc.example.com/avatar")

        # 协议不匹配
        _, err = validate_mod_ws_url("wss://127.0.0.1:6200/", CONN_MODE_BOT_TO_MOD_WS)
        self.assertIsNotNone(err)
        _, err = validate_mod_ws_url("ws://mc.example.com/", CONN_MODE_BOT_TO_MOD_WSS)
        self.assertIsNotNone(err)

        # 禁止 0.0.0.0 和 ::
        _, err = validate_mod_ws_url("ws://0.0.0.0:6200/", CONN_MODE_BOT_TO_MOD_WS)
        self.assertIsNotNone(err)
        _, err = validate_mod_ws_url("ws://[::]:6200/", CONN_MODE_BOT_TO_MOD_WS)
        self.assertIsNotNone(err)

        # 禁止 URL 中夹带 token 或 userinfo
        _, err = validate_mod_ws_url("ws://127.0.0.1:6200/?token=abc", CONN_MODE_BOT_TO_MOD_WS)
        self.assertIsNotNone(err)
        _, err = validate_mod_ws_url("ws://user:pass@127.0.0.1:6200/", CONN_MODE_BOT_TO_MOD_WS)
        self.assertIsNotNone(err)

    def test_redact_url(self) -> None:
        self.assertEqual(
            redact_url("wss://user:secret@mc.example.com:8443/path?token=xyz"),
            "wss://mc.example.com:8443/path",
        )

    def test_normalize_connection_mode(self) -> None:
        self.assertEqual(normalize_connection_mode(""), CONN_MODE_MOD_TO_BOT)
        self.assertEqual(normalize_connection_mode("MOD_TO_BOT_WSS"), CONN_MODE_MOD_TO_BOT)
        self.assertEqual(normalize_connection_mode("bot_to_mod_ws"), CONN_MODE_BOT_TO_MOD_WS)
        self.assertEqual(normalize_connection_mode("BOT_TO_MOD_WSS"), CONN_MODE_BOT_TO_MOD_WSS)

    def test_build_and_split_mod_ws_url(self) -> None:
        url, err = build_mod_ws_url(CONN_MODE_BOT_TO_MOD_WS, "127.0.0.1:6200", "/avatar", "alice")
        self.assertIsNone(err)
        self.assertEqual(url, "ws://127.0.0.1:6200/avatar/alice")

        # 切 WSS 且兼容用户误粘贴 ws:// 前缀
        url, err = build_mod_ws_url(CONN_MODE_BOT_TO_MOD_WSS, "ws://mc.example.org", "/mc/avatar/", "bob")
        self.assertIsNone(err)
        self.assertEqual(url, "wss://mc.example.org/mc/avatar/bob")

        # 禁止 0.0.0.0 与非法 player_id
        _, err = build_mod_ws_url(CONN_MODE_BOT_TO_MOD_WS, "0.0.0.0:6200", "/avatar", "alice")
        self.assertIsNotNone(err)
        _, err = build_mod_ws_url(CONN_MODE_BOT_TO_MOD_WS, "127.0.0.1:6200", "/avatar", "a/b")
        self.assertIsNotNone(err)

        self.assertEqual(
            split_mod_ws_url("wss://mc.example.org:8443/mc/avatar/alice"),
            ("mc.example.org:8443", "/mc/avatar", "alice"),
        )


class RegistryReverseModeTests(unittest.TestCase):
    def test_preserve_reverse_fields_and_hide_server_token(self) -> None:
        reg = InstanceRegistry()
        cfg: dict[str, Any] = {
            "auto_discover_bots": True,
            "bots": [
                {
                    "__template_key": "bot",
                    "astrbot_id": "ava_rev_01",
                    "display_name": "反向假人",
                    "persona_id": "p1",
                    "astrbot_ref": "persona:p1",
                    "enabled": True,
                    "connection_mode": CONN_MODE_BOT_TO_MOD_WSS,
                    "mod_ws_url": "wss://mc.example.com/bridge",
                    "server_token": "super_secret_srv_tok",
                }
            ],
        }
        discovered = [
            {"persona_id": "p1", "display_name": "p1", "astrbot_ref": "persona:p1"},
            {"persona_id": "p2", "display_name": "新人格", "astrbot_ref": "persona:p2"},
        ]
        changed, _ = reg.sync_from_config(cfg, discovered_bots=discovered)
        self.assertTrue(changed)
        self.assertEqual(len(reg.list_bots()), 2)

        bot1 = reg.get_bot("ava_rev_01")
        assert bot1 is not None
        self.assertEqual(bot1.connection_mode, CONN_MODE_BOT_TO_MOD_WSS)
        self.assertEqual(bot1.mod_ws_url, "wss://mc.example.com/bridge")
        self.assertEqual(bot1.server_token, "super_secret_srv_tok")
        self.assertNotIn("super_secret_srv_tok", repr(bot1))
        self.assertNotIn("super_secret_srv_tok", cfg["available_astrbot_bots"])

        # 切回 MOD_TO_BOT 后仍保留 mod_ws_url 和 server_token
        cfg["bots"][0]["connection_mode"] = CONN_MODE_MOD_TO_BOT
        reg.sync_from_config(cfg, discovered_bots=discovered)
        bot1_after = reg.get_bot("ava_rev_01")
        assert bot1_after is not None
        self.assertEqual(bot1_after.connection_mode, CONN_MODE_MOD_TO_BOT)
        self.assertEqual(bot1_after.mod_ws_url, "wss://mc.example.com/bridge")
        self.assertEqual(bot1_after.server_token, "super_secret_srv_tok")


@unittest.skipUnless(_HAS_AIOHTTP, "aiohttp 未安装，跳过实时 WebSocket 集成测试")
class WebSocketServerPathAndReverseClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_ws_server_custom_path_and_mode_guard(self) -> None:
        logger = _CaptureLogger()
        reg = InstanceRegistry()
        reg.sync_from_config(
            {
                "auto_discover_bots": False,
                "bots": [
                    {
                        "astrbot_id": "ava_fwd",
                        "display_name": "正向假人",
                        "persona_id": "default",
                        "enabled": True,
                        "connection_mode": CONN_MODE_MOD_TO_BOT,
                    },
                    {
                        "astrbot_id": "ava_rev",
                        "display_name": "反向假人",
                        "persona_id": "default",
                        "enabled": True,
                        "connection_mode": CONN_MODE_BOT_TO_MOD_WS,
                        "mod_ws_url": "ws://127.0.0.1:6200/",
                        "server_token": "tok_rev",
                    },
                ],
            }
        )
        dispatcher = ActionDispatcher(reg, logger)
        received: list[tuple[str, Envelope]] = []

        async def _on_event(aid: str, env: Envelope) -> None:
            received.append((aid, env))

        server = BridgeWebSocketServer(
            host="127.0.0.1",
            port=0,
            path="/angelavatar",
            token="global_inst_token",
            registry=reg,
            dispatcher=dispatcher,
            on_game_event=_on_event,
            logger=logger,
        )
        await server.start()
        try:
            url = f"ws://127.0.0.1:{server.actual_port}/angelavatar"
            async with aiohttp.ClientSession() as session:
                # 1. 正向假人通过自定义路径鉴权成功
                async with session.ws_connect(url) as ws:
                    auth_env = make_envelope(
                        MSG_AUTH,
                        {"token": "global_inst_token", "astrbot_id": "ava_fwd"},
                        direction=DIR_C2S,
                    )
                    await ws.send_str(auth_env.to_json())
                    reply = json.loads(await ws.receive_str())
                    self.assertTrue(reply["payload"]["ok"])
                    self.assertEqual(reply["payload"]["astrbot_id"], "ava_fwd")

                # 2. 反向模式假人误用正向连接应被拒绝
                async with session.ws_connect(url) as ws:
                    auth_env = make_envelope(
                        MSG_AUTH,
                        {"token": "global_inst_token", "astrbot_id": "ava_rev"},
                        direction=DIR_C2S,
                    )
                    await ws.send_str(auth_env.to_json())
                    reply = json.loads(await ws.receive_str())
                    self.assertFalse(reply["payload"]["ok"])
                    self.assertIn("反向连接模式", reply["payload"]["error"])
        finally:
            await server.close()
            await dispatcher.shutdown()

    async def test_reverse_client_handshake_auth_isolation_and_messaging(self) -> None:
        logger = _CaptureLogger()
        expected_tokens = {
            "/bot_a": "secret_token_alpha_999",
            "/bot_b": "secret_token_beta_888",
        }
        server_received_actions: list[dict[str, Any]] = []
        server_saw_headers: dict[str, str] = {}
        accepted_event = asyncio.Event()

        async def _mock_mod_ws(request: web.Request) -> web.StreamResponse:
            path = request.path
            auth_header = request.headers.get("Authorization", "")
            server_saw_headers[path] = auth_header
            expected = expected_tokens.get(path)
            if not expected or auth_header != f"Bearer {expected}":
                return web.Response(status=401, text="Unauthorized")

            ws = web.WebSocketResponse()
            await ws.prepare(request)
            accepted_event.set()

            # 升级成功后直接发送业务帧（不走 auth 帧）
            hb = make_envelope(MSG_HEARTBEAT, {"seq": 7}, direction=DIR_C2S)
            await ws.send_str(hb.to_json())

            ev = make_envelope(
                MSG_EVENT,
                {"name": "chat", "sender": "Steve", "text": "hello reverse"},
                direction=DIR_C2S,
            )
            await ws.send_str(ev.to_json())

            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    if data.get("type") == "action":
                        server_received_actions.append(data)
                        await ws.close()
                        break
            return ws

        app = web.Application()
        app.router.add_get("/bot_a", _mock_mod_ws)
        app.router.add_get("/bot_b", _mock_mod_ws)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        mod_port = site._server.sockets[0].getsockname()[1]

        reg = InstanceRegistry()
        dispatcher = ActionDispatcher(reg, logger)
        plugin_received: list[tuple[str, Envelope]] = []
        event_arrived = asyncio.Event()

        async def _on_event(aid: str, env: Envelope) -> None:
            plugin_received.append((aid, env))
            if env.type == MSG_EVENT:
                event_arrived.set()

        client_mgr = BridgeWebSocketClientManager(
            registry=reg,
            dispatcher=dispatcher,
            on_game_event=_on_event,
            logger=logger,
            initial_backoff_sec=0.2,
            max_backoff_sec=0.5,
        )

        bots = [
            # 1. 正确 Token -> 建联成功并收发业务帧
            BotEntry(
                astrbot_id="ava_a",
                display_name="A",
                enabled=True,
                connection_mode=CONN_MODE_BOT_TO_MOD_WS,
                mod_ws_url=f"ws://127.0.0.1:{mod_port}/bot_a",
                server_token="secret_token_alpha_999",
            ),
            # 2. 错误 Token（拿着 A 的 Token 去连 B）-> 401 auth_rejected
            BotEntry(
                astrbot_id="ava_b",
                display_name="B",
                enabled=True,
                connection_mode=CONN_MODE_BOT_TO_MOD_WS,
                mod_ws_url=f"ws://127.0.0.1:{mod_port}/bot_b",
                server_token="secret_token_alpha_999",
            ),
            # 3. 缺少 server_token -> config_error，不建联
            BotEntry(
                astrbot_id="ava_notok",
                display_name="NoTok",
                enabled=True,
                connection_mode=CONN_MODE_BOT_TO_MOD_WS,
                mod_ws_url=f"ws://127.0.0.1:{mod_port}/bot_a",
                server_token="",
            ),
        ]
        reg._bots = {b.astrbot_id: b for b in bots}

        try:
            # 1. sync_bots 默认不自动建联（由插件侧手动上线控制）
            await client_mgr.sync_bots(bots)
            await asyncio.sleep(0.15)
            self.assertEqual(len(server_saw_headers), 0)
            self.assertFalse(client_mgr.is_active("ava_a"))

            # 2. 手动上线：A 成功、B 发起后 401 被拒、NoTok 校验直接拦截
            ok_a, _ = await client_mgr.connect_bot(bots[0])
            self.assertTrue(ok_a)
            ok_b, _ = await client_mgr.connect_bot(bots[1])
            self.assertTrue(ok_b)
            ok_notok, _ = await client_mgr.connect_bot(bots[2])
            self.assertFalse(ok_notok)

            await asyncio.wait_for(event_arrived.wait(), timeout=3.0)

            self.assertEqual(server_saw_headers.get("/bot_a"), "Bearer secret_token_alpha_999")
            self.assertEqual(len(plugin_received), 1)
            self.assertEqual(plugin_received[0][0], "ava_a")
            self.assertEqual(plugin_received[0][1].payload["text"], "hello reverse")

            # 插件侧通过 ActionDispatcher 下发动作给反向连接的假人
            conn_a = reg.get_connection("ava_a")
            self.assertIsNotNone(conn_a)
            res = await dispatcher.dispatch(
                astrbot_id="ava_a",
                actions=[{"action": "say", "args": {"text": "hi mod"}}],
                schedule=None,
                max_window_sec=60.0,
            )
            self.assertTrue(res["ok"])
            await asyncio.sleep(0.15)
            self.assertEqual(len(server_received_actions), 1)

            # 校验 B 鉴权被拒、NoTok 未建联
            self.assertEqual(client_mgr.get_status("ava_b")["state"], "auth_rejected")
            self.assertEqual(client_mgr.get_status("ava_notok")["state"], "config_error")

            # 3. 手动下线后立即停止连接/重连
            await client_mgr.disconnect_bot("ava_a")
            await client_mgr.disconnect_bot("ava_b")
            self.assertFalse(client_mgr.is_active("ava_a"))
            self.assertEqual(client_mgr.get_status("ava_a")["state"], "idle")

            # 校验日志中绝不泄露任何明文 server_token
            all_logs = "\n".join(logger.records)
            self.assertNotIn("secret_token_alpha_999", all_logs)
            self.assertNotIn("secret_token_beta_888", all_logs)
        finally:
            await client_mgr.close()
            await dispatcher.shutdown()
            await runner.cleanup()

    async def test_reverse_client_reconnect_budget_and_reset(self) -> None:
        logger = _CaptureLogger()
        reg = InstanceRegistry()
        dispatcher = ActionDispatcher(reg, logger)

        async def _noop(aid: str, env: Envelope) -> None:
            _ = (aid, env)

        # 使用极短窗口 (0.25s) 验证指数退避 + 总时限到达后自动停止重连，以及再次上线重新计时
        client_mgr = BridgeWebSocketClientManager(
            registry=reg,
            dispatcher=dispatcher,
            on_game_event=_noop,
            logger=logger,
            initial_backoff_sec=0.05,
            max_backoff_sec=0.1,
            max_reconnect_window_sec=0.25,
            connect_timeout_sec=1.0,
        )
        bot = BotEntry(
            astrbot_id="ava_timeout",
            display_name="TimeoutTest",
            enabled=True,
            connection_mode=CONN_MODE_BOT_TO_MOD_WS,
            mod_ws_url="ws://127.0.0.1:1/unreachable",
            server_token="tok_timeout",
        )
        try:
            ok, _ = await client_mgr.connect_bot(bot)
            self.assertTrue(ok)
            self.assertTrue(client_mgr.is_active("ava_timeout"))
            await asyncio.sleep(0.55)
            # 超过总时限后应自动停止重连并回到可再次点击上线状态
            self.assertFalse(client_mgr.is_active("ava_timeout"))
            self.assertIn("已自动停止重连", client_mgr.get_status("ava_timeout")["error"])

            # 再次点击上线重新计数
            ok2, _ = await client_mgr.connect_bot(bot)
            self.assertTrue(ok2)
            self.assertTrue(client_mgr.is_active("ava_timeout"))
            await client_mgr.disconnect_bot("ava_timeout")
            self.assertFalse(client_mgr.is_active("ava_timeout"))
        finally:
            await client_mgr.close()
            await dispatcher.shutdown()

    async def test_b2m_config_error_cleared_after_sync_bots(self) -> None:
        logger = _CaptureLogger()
        reg = InstanceRegistry()
        dispatcher = ActionDispatcher(reg, logger)

        async def _noop(aid: str, env: Envelope) -> None:
            _ = (aid, env)

        client_mgr = BridgeWebSocketClientManager(
            registry=reg,
            dispatcher=dispatcher,
            on_game_event=_noop,
            logger=logger,
        )
        bot_missing_tok = BotEntry(
            astrbot_id="ava_cfg",
            display_name="CfgTest",
            enabled=True,
            connection_mode=CONN_MODE_BOT_TO_MOD_WS,
            mod_address="127.0.0.1:6200",
            mod_path="/avatar",
            mod_player_id="alice",
            server_token="",
        )
        try:
            ok, err = await client_mgr.connect_bot(bot_missing_tok)
            self.assertFalse(ok)
            self.assertIn("server_token", err)
            self.assertEqual(client_mgr.get_status("ava_cfg")["state"], "config_error")

            # 补全 server_token 并保存配置触发 sync_bots -> 不应继续显示 config_error
            bot_fixed = BotEntry(
                astrbot_id="ava_cfg",
                display_name="CfgTest",
                enabled=True,
                connection_mode=CONN_MODE_BOT_TO_MOD_WS,
                mod_address="127.0.0.1:6200",
                mod_path="/avatar",
                mod_player_id="alice",
                server_token="tok_valid",
            )
            await client_mgr.sync_bots([bot_fixed])
            st = client_mgr.get_status("ava_cfg")
            self.assertEqual(st["state"], "idle")
            self.assertEqual(st["error"], "")
        finally:
            await client_mgr.close()
            await dispatcher.shutdown()

    async def test_m2b_preemption_guard_and_release_reconnect(self) -> None:
        logger = _CaptureLogger()
        reg = InstanceRegistry()
        reg.sync_from_config(
            {
                "auto_discover_bots": False,
                "bots": [
                    {
                        "astrbot_id": "ava_solo",
                        "display_name": "Solo",
                        "persona_id": "default",
                        "enabled": True,
                        "connection_mode": CONN_MODE_MOD_TO_BOT,
                    }
                ],
            }
        )
        dispatcher = ActionDispatcher(reg, logger)
        disconnects: list[str] = []

        async def _on_event(aid: str, env: Envelope) -> None:
            _ = (aid, env)

        async def _on_disconnect(aid: str) -> None:
            disconnects.append(aid)

        server = BridgeWebSocketServer(
            host="127.0.0.1",
            port=0,
            path="/",
            token="tok_solo",
            registry=reg,
            dispatcher=dispatcher,
            on_game_event=_on_event,
            logger=logger,
            on_disconnect=_on_disconnect,
        )
        await server.start()
        try:
            url = f"ws://127.0.0.1:{server.actual_port}/"
            async with aiohttp.ClientSession() as session:
                # 1. 第一个 MC 服先连入并写入快照 seq
                ws1 = await session.ws_connect(url)
                await ws1.send_str(
                    make_envelope(MSG_AUTH, {"token": "tok_solo", "astrbot_id": "ava_solo"}, direction=DIR_C2S).to_json()
                )
                r1 = json.loads(await ws1.receive_str())
                self.assertTrue(r1["payload"]["ok"])
                snap = reg.get_snapshot("ava_solo")
                snap.apply_state_report("pose", {"x": 1}, seq=42)

                # 2. 第二个 MC 服争抢同一 astrbot_id -> 返回 already_connected，旧连接与 seq 完好且无断连回调
                async with session.ws_connect(url) as ws2:
                    await ws2.send_str(
                        make_envelope(MSG_AUTH, {"token": "tok_solo", "astrbot_id": "ava_solo"}, direction=DIR_C2S).to_json()
                    )
                    r2 = json.loads(await ws2.receive_str())
                    self.assertFalse(r2["payload"]["ok"])
                    self.assertEqual(r2["payload"]["error"], "already_connected")

                self.assertFalse(ws1.closed)
                self.assertEqual(snap.last_seq_by_kind.get("pose"), 42)
                self.assertEqual(disconnects, [])

                # 3. 第一个连接断开释放后，第二个连接重试成功
                await ws1.close()
                await asyncio.sleep(0.15)
                self.assertEqual(disconnects, ["ava_solo"])

                async with session.ws_connect(url) as ws3:
                    await ws3.send_str(
                        make_envelope(MSG_AUTH, {"token": "tok_solo", "astrbot_id": "ava_solo"}, direction=DIR_C2S).to_json()
                    )
                    r3 = json.loads(await ws3.receive_str())
                    self.assertTrue(r3["payload"]["ok"])
        finally:
            await server.close()
            await dispatcher.shutdown()

    async def test_b2m_http_409_occupied_then_recovers(self) -> None:
        logger = _CaptureLogger()
        attempts = 0
        connected_event = asyncio.Event()

        async def _mock_mod(request: web.Request) -> web.StreamResponse:
            nonlocal attempts
            attempts += 1
            if request.headers.get("Authorization") != "Bearer srv_tok_409":
                return web.Response(status=401, text="Unauthorized")
            if attempts == 1:
                return web.Response(status=409, text="occupied")
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            connected_event.set()
            async for _ in ws:
                pass
            return ws

        app = web.Application()
        app.router.add_get("/avatar/alice", _mock_mod)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        reg = InstanceRegistry()
        dispatcher = ActionDispatcher(reg, logger)

        async def _noop(aid: str, env: Envelope) -> None:
            _ = (aid, env)

        client_mgr = BridgeWebSocketClientManager(
            registry=reg,
            dispatcher=dispatcher,
            on_game_event=_noop,
            logger=logger,
            initial_backoff_sec=0.1,
            max_backoff_sec=0.2,
            max_reconnect_window_sec=5.0,
        )
        bot = BotEntry(
            astrbot_id="ava_409",
            display_name="Alice",
            enabled=True,
            connection_mode=CONN_MODE_BOT_TO_MOD_WS,
            mod_address=f"127.0.0.1:{port}",
            mod_path="/avatar",
            mod_player_id="alice",
            server_token="srv_tok_409",
        )
        try:
            ok, _ = await client_mgr.connect_bot(bot)
            self.assertTrue(ok)
            await asyncio.sleep(0.05)
            # 第一次遇到 409 后应处于 occupied 状态，随后自动退避重连成功
            self.assertEqual(client_mgr.get_status("ava_409")["state"], "occupied")
            await asyncio.wait_for(connected_event.wait(), timeout=2.0)
            await asyncio.sleep(0.05)
            self.assertGreaterEqual(attempts, 2)
            self.assertEqual(client_mgr.get_status("ava_409")["state"], "connected")
        finally:
            await client_mgr.close()
            await dispatcher.shutdown()
            await runner.cleanup()


if __name__ == "__main__":
    unittest.main()
