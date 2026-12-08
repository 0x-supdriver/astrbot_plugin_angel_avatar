"""context_pruner 模块单元测试（高/低水位迟滞裁剪、游戏事件时效淘汰、工具配对保护）。"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from core.context_pruner import prune_avatar_contexts


def _make_turn(
    text: str,
    ts: datetime,
    *,
    with_tool: bool = True,
    with_think: bool = True,
    tool_output: str = '{"ok": true, "astrbot_id": "ava1"}',
) -> list[dict]:
    ts_str = ts.strftime("%Y-%m-%d %H:%M")
    msgs: list[dict] = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {
                    "type": "text",
                    "text": f"<system_reminder>Current datetime: {ts_str} (CST), Weekday: Friday</system_reminder>",
                },
            ],
        }
    ]
    if with_tool:
        assistant_content = []
        if with_think:
            assistant_content.append({"type": "think", "think": "internal reasoning..."})
        msgs.append(
            {
                "role": "assistant",
                "content": assistant_content,
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "call_1",
                        "function": {"name": "mc_action", "arguments": "{}"},
                    }
                ],
            }
        )
        msgs.append(
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": tool_output,
            }
        )
    msgs.append(
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "已执行"}],
        }
    )
    return msgs


class ContextPrunerTests(unittest.TestCase):
    def test_under_watermark_and_fresh_preserves_prefix_unchanged(self) -> None:
        now = datetime(2026, 12, 4, 12, 0)
        contexts: list[dict] = []
        for i in range(6):
            contexts.extend(_make_turn(f"[MC聊天] player: msg {i}", now - timedelta(minutes=1)))

        pruned, stats = prune_avatar_contexts(
            contexts,
            max_turns=12,
            keep_turns=6,
            chat_ttl_sec=900,
            event_ttl_sec=180,
            now=now,
        )
        self.assertFalse(stats.changed)
        self.assertIs(pruned, contexts)
        self.assertEqual(stats.turns_before, 6)
        self.assertEqual(stats.turns_after, 6)

    def test_high_watermark_trims_to_keep_turns_and_preserves_tool_pairing(self) -> None:
        now = datetime(2026, 12, 4, 12, 0)
        contexts: list[dict] = []
        for i in range(13):
            contexts.extend(
                _make_turn(
                    f"[MC聊天] player: msg {i}",
                    now - timedelta(seconds=30),
                    tool_output="x" * 600,
                )
            )

        pruned, stats = prune_avatar_contexts(
            contexts,
            max_turns=12,
            keep_turns=6,
            chat_ttl_sec=900,
            event_ttl_sec=180,
            compact_keep_recent=2,
            now=now,
        )
        self.assertTrue(stats.changed)
        self.assertEqual(stats.turns_before, 13)
        self.assertEqual(stats.turns_after, 6)
        self.assertEqual(stats.overflow_dropped, 7)

        user_msgs = [m for m in pruned if m["role"] == "user"]
        self.assertEqual(len(user_msgs), 6)
        self.assertIn("msg 7", user_msgs[0]["content"][0]["text"])
        self.assertIn("msg 12", user_msgs[-1]["content"][0]["text"])

        # 较旧的 4 轮应移除 think 块并截断超长 tool 输出，最近 2 轮保持原样
        tool_msgs = [m for m in pruned if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 6)
        self.assertIn("...[truncated]", tool_msgs[0]["content"])
        self.assertEqual(len(tool_msgs[-1]["content"]), 600)

        # assistant(tool_calls) 后必须紧跟对应 tool 消息
        for idx, msg in enumerate(pruned):
            if msg.get("tool_calls"):
                self.assertEqual(pruned[idx + 1]["role"], "tool")

    def test_volatile_events_expire_faster_than_chat(self) -> None:
        now = datetime(2026, 12, 4, 12, 10)
        contexts: list[dict] = []
        # 5 分钟前的受击事件（>180s -> 过期）
        contexts.extend(_make_turn("[MC事件:受击] 受到来自 Zombie 的 3 点伤害", now - timedelta(minutes=5)))
        # 5 分钟前的玩家聊天（<=900s -> 保留）
        contexts.extend(_make_turn("[MC聊天] Dev: 去挖点石头", now - timedelta(minutes=5)))
        # 20 分钟前的玩家聊天（>900s -> 过期）
        contexts.extend(_make_turn("[MC聊天] Dev: 早安", now - timedelta(minutes=20)))
        # 1 分钟前的受击事件（<=180s -> 保留）
        contexts.extend(_make_turn("[MC事件:受击] 受到来自 Skeleton 的 2 点伤害", now - timedelta(minutes=1)))

        pruned, stats = prune_avatar_contexts(
            contexts,
            max_turns=12,
            keep_turns=6,
            chat_ttl_sec=900,
            event_ttl_sec=180,
            now=now,
        )
        self.assertTrue(stats.changed)
        self.assertEqual(stats.turns_before, 4)
        self.assertEqual(stats.turns_after, 2)
        self.assertEqual(stats.expired_dropped, 2)

        user_texts = [m["content"][0]["text"] for m in pruned if m["role"] == "user"]
        self.assertEqual(len(user_texts), 2)
        self.assertIn("去挖点石头", user_texts[0])
        self.assertIn("Skeleton", user_texts[1])

    def test_leading_system_kept_and_orphan_tool_dropped(self) -> None:
        now = datetime(2026, 12, 4, 12, 0)
        contexts: list[dict] = [
            {"role": "system", "content": "prelude"},
            {"role": "tool", "tool_call_id": "orphan", "content": "bad"},
        ]
        contexts.extend(_make_turn("[MC事件:死亡] 假人已死亡", now - timedelta(minutes=10)))
        contexts.extend(_make_turn("[MC聊天] Dev: 在吗", now - timedelta(minutes=1)))

        pruned, stats = prune_avatar_contexts(contexts, event_ttl_sec=180, now=now)
        self.assertTrue(stats.changed)
        self.assertEqual(pruned[0], {"role": "system", "content": "prelude"})
        self.assertFalse(any(m.get("tool_call_id") == "orphan" for m in pruned))
        self.assertEqual(len([m for m in pruned if m["role"] == "user"]), 1)

    def test_state_trigger_and_idle_use_event_ttl_and_char_budget_compacts_think(self) -> None:
        now = datetime(2026, 12, 4, 12, 0)
        contexts: list[dict] = []
        # 5 分钟前的状态触发与空闲提示应按 event_ttl_sec=180 淘汰
        contexts.extend(_make_turn("[MC状态触发:vitals] hp=10", now - timedelta(minutes=5)))
        contexts.extend(_make_turn("[自主空闲时刻] 巡逻一下", now - timedelta(minutes=4)))
        # 3 轮新鲜聊天，其中第 1 轮带有超长 think 块（总字符超过 max_total_chars）
        contexts.extend(
            _make_turn(
                "[MC聊天/avatar_coop] 队友: 你好",
                now - timedelta(minutes=2),
                with_think=True,
                tool_output="A" * 1000,
            )
        )
        # 往第 1 轮新鲜聊天的 think 块灌入大体积内容
        contexts[-3]["content"][0]["think"] = "T" * 6000
        contexts.extend(_make_turn("[MC聊天] Dev: 收到", now - timedelta(minutes=1)))
        contexts.extend(_make_turn("[MC聊天] Dev: 走吧", now - timedelta(seconds=10)))

        pruned, stats = prune_avatar_contexts(
            contexts,
            max_turns=12,
            event_ttl_sec=180,
            chat_ttl_sec=900,
            compact_keep_recent=2,
            max_total_chars=4000,
            now=now,
        )
        self.assertTrue(stats.changed)
        self.assertEqual(stats.expired_dropped, 2)
        self.assertEqual(stats.turns_after, 3)
        # 第 1 轮新鲜聊天超过 compact_keep_recent=2，其 think 块应被剥离且 tool 被截断
        first_assistant = [m for m in pruned if m["role"] == "assistant"][0]
        self.assertNotIn("think", str(first_assistant))


if __name__ == "__main__":
    unittest.main()
