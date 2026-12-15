"""chat 轮次未调用 say 时的纯文本兜底转发单元测试。"""

from __future__ import annotations

import asyncio
import sys
import types
import unittest


def _ensure_astrbot_stubs() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")

    class _FunctionTool:
        def __class_getitem__(cls, _item):
            return cls

    api.FunctionTool = _FunctionTool  # type: ignore[attr-defined]

    api_event = types.ModuleType("astrbot.api.event")

    class _Plain:
        def __init__(self, text: str) -> None:
            self.text = text

    class _MessageChain:
        def __init__(self, chain: list) -> None:
            self.chain = chain

    class _AstrMessageEvent:
        def __init__(self, message_str: str = "", message_obj=None, platform_meta=None, session_id: str = "") -> None:
            self.message_str = message_str
            self.message_obj = message_obj
            self.platform_meta = platform_meta
            self.session_id = session_id
            self._extras: dict = {}

        def set_extra(self, k: str, v) -> None:
            self._extras[k] = v

        def get_extra(self, k: str, default=None):
            return self._extras.get(k, default)

        def get_session_id(self) -> str:
            return self.session_id

        async def send(self, _message) -> None:
            return None

    api_event.AstrMessageEvent = _AstrMessageEvent  # type: ignore[attr-defined]
    api_event.MessageChain = _MessageChain  # type: ignore[attr-defined]

    api_mc = types.ModuleType("astrbot.api.message_components")
    api_mc.Plain = _Plain  # type: ignore[attr-defined]

    class _KwObj:
        def __init__(self, **kwargs) -> None:
            self.__dict__.update(kwargs)

    api_platform = types.ModuleType("astrbot.api.platform")
    api_platform.AstrBotMessage = _KwObj  # type: ignore[attr-defined]
    api_platform.MessageMember = _KwObj  # type: ignore[attr-defined]
    api_platform.MessageType = type(
        "MessageType", (), {"OTHER_MESSAGE": "other", "GROUP_MESSAGE": "group"}
    )  # type: ignore[attr-defined]

    class _PlatformMetadata:
        def __init__(self, **kwargs) -> None:
            self.__dict__.update(kwargs)

    api_platform.PlatformMetadata = _PlatformMetadata  # type: ignore[attr-defined]

    core = types.ModuleType("astrbot.core")
    core_agent = types.ModuleType("astrbot.core.agent")
    core_rc = types.ModuleType("astrbot.core.agent.run_context")
    core_rc.ContextWrapper = type("ContextWrapper", (), {"__class_getitem__": classmethod(lambda cls, _: cls)})  # type: ignore[attr-defined]
    core_ctx = types.ModuleType("astrbot.core.astr_agent_context")
    core_ctx.AstrAgentContext = type("AstrAgentContext", (), {})  # type: ignore[attr-defined]
    core_msg = types.ModuleType("astrbot.core.message")
    core_msg_comp = types.ModuleType("astrbot.core.message.components")
    core_msg_comp.At = _KwObj  # type: ignore[attr-defined]
    core_msg_comp.Plain = _Plain  # type: ignore[attr-defined]
    core_msg_res = types.ModuleType("astrbot.core.message.message_event_result")
    core_msg_res.MessageChain = _MessageChain  # type: ignore[attr-defined]
    core_plat = types.ModuleType("astrbot.core.platform")
    core_plat_ame = types.ModuleType("astrbot.core.platform.astr_message_event")
    core_plat_ame.AstrMessageEvent = _AstrMessageEvent  # type: ignore[attr-defined]
    core_plat_meta = types.ModuleType("astrbot.core.platform.platform_metadata")
    core_plat_meta.PlatformMetadata = _PlatformMetadata  # type: ignore[attr-defined]
    core_plat_abm = types.ModuleType("astrbot.core.platform.astrbot_message")
    core_plat_abm.AstrBotMessage = _KwObj  # type: ignore[attr-defined]
    core_plat_abm.Group = _KwObj  # type: ignore[attr-defined]
    core_plat_abm.MessageMember = _KwObj  # type: ignore[attr-defined]
    core_plat_mt = types.ModuleType("astrbot.core.platform.message_type")
    core_plat_mt.MessageType = api_platform.MessageType  # type: ignore[attr-defined]

    for name, mod in [
        ("astrbot", astrbot),
        ("astrbot.api", api),
        ("astrbot.api.event", api_event),
        ("astrbot.api.message_components", api_mc),
        ("astrbot.api.platform", api_platform),
        ("astrbot.core", core),
        ("astrbot.core.agent", core_agent),
        ("astrbot.core.agent.run_context", core_rc),
        ("astrbot.core.astr_agent_context", core_ctx),
        ("astrbot.core.message", core_msg),
        ("astrbot.core.message.components", core_msg_comp),
        ("astrbot.core.message.message_event_result", core_msg_res),
        ("astrbot.core.platform", core_plat),
        ("astrbot.core.platform.astr_message_event", core_plat_ame),
        ("astrbot.core.platform.platform_metadata", core_plat_meta),
        ("astrbot.core.platform.astrbot_message", core_plat_abm),
        ("astrbot.core.platform.message_type", core_plat_mt),
    ]:
        sys.modules[name] = mod


_ensure_astrbot_stubs()

from core.action_tool import _contains_say_action  # noqa: E402
from core.event_factory import AngelAvatarEvent  # noqa: E402
from astrbot.api.event import MessageChain  # noqa: E402
from astrbot.api.message_components import Plain  # noqa: E402
from astrbot.api.platform import PlatformMetadata  # noqa: E402


class SayFallbackTests(unittest.TestCase):
    def test_contains_say_action_variants(self) -> None:
        self.assertTrue(_contains_say_action([{"action": "look_dir"}, {"action": "say", "args": {"text": "hi"}}], None))
        self.assertTrue(_contains_say_action([{"action": "say", "text": "扁平写法"}], None))
        self.assertFalse(_contains_say_action([{"action": "say"}], None))
        self.assertFalse(_contains_say_action([{"action": "say", "args": {}}], None))
        self.assertFalse(_contains_say_action([{"action": "say", "args": {"text": "   "}}], None))
        self.assertFalse(_contains_say_action([{"action": "look_dir"}, {"action": "posture"}], None))
        self.assertTrue(
            _contains_say_action(
                None,
                [{"delay_sec": 1, "actions": [{"action": "say", "args": {"text": "later"}}]}],
            )
        )
        self.assertTrue(_contains_say_action(None, [{"delay_sec": 1, "action": "say", "text": "later"}]))
        self.assertFalse(_contains_say_action(None, [{"delay_sec": 1, "action": "say"}]))
        self.assertFalse(_contains_say_action(None, [{"delay_sec": 1, "action": "jump"}]))

    def test_event_send_fallback_logic(self) -> None:
        sent: list[tuple[str, str]] = []

        async def _fake_say(bot_id: str, text: str) -> None:
            sent.append((bot_id, text))

        meta = PlatformMetadata(name="angelavatar", description="test", id="angelavatar")

        # 1. chat 轮次未调用 say -> 兜底转发
        ev1 = AngelAvatarEvent(
            message_str="转个圈",
            message_obj=object(),  # type: ignore[arg-type]
            platform_meta=meta,
            session_id="ava1",
            forward_reply_as_say=False,
            say_callback=_fake_say,
        )
        ev1.set_extra("angelavatar_bot_id", "ava1")
        ev1.set_extra("angelavatar_event_name", "chat")
        asyncio.run(ev1.send(MessageChain([Plain("已执行。")])))
        self.assertEqual(sent, [("ava1", "已执行。")])

        # 2. chat 轮次已调用 say -> 不重复转发
        sent.clear()
        ev2 = AngelAvatarEvent(
            message_str="你好",
            message_obj=object(),  # type: ignore[arg-type]
            platform_meta=meta,
            session_id="ava1",
            forward_reply_as_say=False,
            say_callback=_fake_say,
        )
        ev2.set_extra("angelavatar_bot_id", "ava1")
        ev2.set_extra("angelavatar_event_name", "chat")
        ev2.set_extra("angelavatar_say_called", True)
        asyncio.run(ev2.send(MessageChain([Plain("已执行。")])))
        self.assertEqual(sent, [])

        # 3. 非 chat 轮次（如 damage）未调用 say -> 不刷屏
        sent.clear()
        ev3 = AngelAvatarEvent(
            message_str="[MC事件:受击]",
            message_obj=object(),  # type: ignore[arg-type]
            platform_meta=meta,
            session_id="ava1",
            forward_reply_as_say=False,
            say_callback=_fake_say,
        )
        ev3.set_extra("angelavatar_bot_id", "ava1")
        ev3.set_extra("angelavatar_event_name", "damage")
        asyncio.run(ev3.send(MessageChain([Plain("已执行。")])))
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
