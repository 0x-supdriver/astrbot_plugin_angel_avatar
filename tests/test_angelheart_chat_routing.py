"""测试公屏聊天接入天使之心与非聊天游戏事件强制隔离逻辑。"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if os.path.isdir("/AstrBot") and "/AstrBot" not in sys.path:
    sys.path.insert(0, "/AstrBot")

from bridge.instance_registry import BotEntry, WorldSnapshot  # noqa: E402
from bridge.protocol import DIR_C2S, MSG_EVENT, make_envelope  # noqa: E402
from core.context_builder import ParsedGameInput  # noqa: E402


class AngelHeartChatRoutingTests(unittest.TestCase):
    def test_bot_umo_uses_group_message(self) -> None:
        bot = BotEntry(astrbot_id="ava1", display_name="一号机")
        self.assertEqual(bot.umo, "angelavatar:GroupMessage:ava1")

    def test_chat_routed_to_angelheart_without_at_does_not_force_wake(self) -> None:
        from astrbot.api.platform import MessageType
        from astrbot.core.message.components import At
        from core.event_factory import create_synthetic_event

        bot = BotEntry(astrbot_id="ava_b", display_name="二号机")
        snap = WorldSnapshot()
        env = make_envelope(
            MSG_EVENT,
            {"event": "chat", "data": {"sender": "supdriver", "sender_uuid": "u1", "text": "一号机你去挖点铁"}},
            direction=DIR_C2S,
        )
        parsed = ParsedGameInput(
            prompt_text="[MC聊天] supdriver: 一号机你去挖点铁",
            sender_id="u1",
            sender_name="supdriver",
            event_name="chat",
            is_chat=True,
            should_trigger=True,
        )
        ev = create_synthetic_event(
            bot=bot,
            parsed=parsed,
            envelope=env,
            snapshot=snap,
            bypass_angelheart=False,
            route_chat_to_angelheart=True,
        )
        self.assertEqual(ev.message_obj.type, MessageType.GROUP_MESSAGE)
        self.assertEqual(ev.message_str, "一号机你去挖点铁")
        self.assertFalse(ev.is_wake)
        self.assertFalse(ev.is_at_or_wake_command)
        self.assertFalse(any(isinstance(c, At) for c in ev.message_obj.message))
        self.assertFalse(ev.get_extra("angelavatar_bypass_angelheart", True))
        self.assertTrue(ev.get_extra("angelavatar_routed_to_angelheart", False))

    def test_chat_explicit_mention_sets_at_and_wake(self) -> None:
        from astrbot.core.message.components import At
        from core.event_factory import create_synthetic_event

        bot = BotEntry(astrbot_id="ava_a", display_name="一号机")
        snap = WorldSnapshot()
        env = make_envelope(
            MSG_EVENT,
            {"event": "chat", "data": {"sender": "supdriver", "sender_uuid": "u1", "text": "@一号机 过来帮忙"}},
            direction=DIR_C2S,
        )
        parsed = ParsedGameInput(
            prompt_text="[MC聊天] supdriver: @一号机 过来帮忙",
            sender_id="u1",
            sender_name="supdriver",
            event_name="chat",
            is_chat=True,
            should_trigger=True,
        )
        ev = create_synthetic_event(
            bot=bot,
            parsed=parsed,
            envelope=env,
            snapshot=snap,
            bypass_angelheart=False,
            route_chat_to_angelheart=True,
        )
        self.assertTrue(ev.is_wake)
        self.assertTrue(ev.is_at_or_wake_command)
        self.assertTrue(any(isinstance(c, At) for c in ev.message_obj.message))
        self.assertFalse(ev.get_extra("angelavatar_bypass_angelheart", True))

    def test_non_chat_game_event_always_bypasses_angelheart(self) -> None:
        from astrbot.core.message.components import At
        from core.event_factory import create_synthetic_event

        bot = BotEntry(astrbot_id="ava_a", display_name="一号机")
        snap = WorldSnapshot()
        env = make_envelope(
            MSG_EVENT,
            {"event": "damage", "amount": 4.0, "source": "zombie"},
            direction=DIR_C2S,
        )
        parsed = ParsedGameInput(
            prompt_text="[MC事件:受击] 受到 zombie 伤害 4.0",
            sender_id="mc_event:damage",
            sender_name="Minecraft世界",
            event_name="damage",
            is_chat=False,
            should_trigger=True,
        )
        ev = create_synthetic_event(
            bot=bot,
            parsed=parsed,
            envelope=env,
            snapshot=snap,
            bypass_angelheart=False,
            route_chat_to_angelheart=True,
        )
        self.assertTrue(ev.is_wake)
        self.assertTrue(ev.is_at_or_wake_command)
        self.assertTrue(any(isinstance(c, At) for c in ev.message_obj.message))
        self.assertTrue(ev.get_extra("angelavatar_bypass_angelheart", False))
        self.assertFalse(ev.get_extra("angelavatar_routed_to_angelheart", True))
        self.assertIs(ev.get_extra("angelheart_prompt_rewritten"), False)

    def test_private_chat_always_bypasses_angelheart(self) -> None:
        from astrbot.core.message.components import At
        from core.context_builder import parse_incoming_envelope
        from core.event_factory import create_synthetic_event

        bot = BotEntry(astrbot_id="ava_b", display_name="二号机")
        snap = WorldSnapshot()
        for ch in ("private", "whisper", "tell", "dm"):
            env = make_envelope(
                MSG_EVENT,
                {"event": "chat", "data": {"sender": "supdriver", "sender_uuid": "u1", "text": "悄悄告诉你", "channel": ch}},
                direction=DIR_C2S,
            )
            parsed = parse_incoming_envelope(bot, env, snap)
            self.assertTrue(parsed.is_chat)
            self.assertTrue(parsed.is_private_chat)
            ev = create_synthetic_event(
                bot=bot,
                parsed=parsed,
                envelope=env,
                snapshot=snap,
                bypass_angelheart=False,
                route_chat_to_angelheart=True,
            )
            self.assertTrue(ev.is_wake)
            self.assertTrue(ev.is_at_or_wake_command)
            self.assertTrue(any(isinstance(c, At) for c in ev.message_obj.message))
            self.assertTrue(ev.get_extra("angelavatar_bypass_angelheart", False))
            self.assertFalse(ev.get_extra("angelavatar_routed_to_angelheart", True))
            self.assertIs(ev.get_extra("angelheart_prompt_rewritten"), False)

    def test_chat_fallback_when_angelheart_unavailable(self) -> None:
        from astrbot.core.message.components import At
        from core.event_factory import create_synthetic_event

        bot = BotEntry(astrbot_id="ava_a", display_name="一号机")
        snap = WorldSnapshot()
        env = make_envelope(
            MSG_EVENT,
            {"event": "chat", "sender": "supdriver", "sender_uuid": "u1", "text": "你好"},
            direction=DIR_C2S,
        )
        parsed = ParsedGameInput(
            prompt_text="[MC聊天] supdriver: 你好",
            sender_id="u1",
            sender_name="supdriver",
            event_name="chat",
            is_chat=True,
            should_trigger=True,
        )
        ev = create_synthetic_event(
            bot=bot,
            parsed=parsed,
            envelope=env,
            snapshot=snap,
            bypass_angelheart=False,
            route_chat_to_angelheart=False,
        )
        self.assertTrue(ev.is_wake)
        self.assertTrue(ev.is_at_or_wake_command)
        self.assertTrue(any(isinstance(c, At) for c in ev.message_obj.message))
        self.assertTrue(ev.get_extra("angelavatar_bypass_angelheart", False))


if __name__ == "__main__":
    unittest.main()
