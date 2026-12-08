"""QQ / IM 跨端查询与远程动作白名单权限校验测试。"""

import unittest

from bridge.instance_registry import InstanceRegistry, LiveConnection
from core.cross_platform import (
    can_im_query,
    can_im_remote_action,
    resolve_target_bot_id,
)


class _DummyEvent:
    def __init__(self, umo: str, sender_id: str) -> None:
        self.unified_msg_origin = umo
        self._sender_id = sender_id

    def get_sender_id(self) -> str:
        return self._sender_id


class CrossPlatformTests(unittest.IsolatedAsyncioTestCase):
    def test_im_query_permissions(self) -> None:
        ev = _DummyEvent("default:FriendMessage:10001", "10001")
        ev_other = _DummyEvent("default:GroupMessage:99999", "20002")

        # 默认关闭：未显式开启时一律拒绝
        self.assertFalse(can_im_query(ev, {}))
        self.assertFalse(can_im_query(ev, {"cross_platform": {"enable_im_query": False}}))
        # 开启且白名单为空：默认放行所有 IM 会话
        self.assertTrue(can_im_query(ev, {"cross_platform": {"enable_im_query": True}}))
        self.assertTrue(can_im_query(ev_other, {"cross_platform": {"enable_im_query": True, "im_query_whitelist": []}}))
        # 配置白名单后仅命中 UMO 或 sender_id 放行
        cfg = {
            "cross_platform": {
                "enable_im_query": True,
                "im_query_whitelist": ["10001"],
            }
        }
        self.assertTrue(can_im_query(ev, cfg))
        self.assertFalse(can_im_query(ev_other, cfg))

    def test_im_remote_action_fail_closed_and_whitelist(self) -> None:
        ev_owner = _DummyEvent("default:FriendMessage:10001", "10001")
        ev_stranger = _DummyEvent("default:GroupMessage:88888", "20002")

        # 默认关闭
        self.assertFalse(can_im_remote_action(ev_owner, {}))

        # 即使开启，白名单为空也必须拒绝（强制白名单）
        self.assertFalse(
            can_im_remote_action(
                ev_owner,
                {
                    "cross_platform": {
                        "enable_im_remote_action": True,
                        "im_remote_action_whitelist": [],
                    }
                },
            )
        )

        # 开启且命中白名单才放行
        cfg = {
            "cross_platform": {
                "enable_im_remote_action": True,
                "im_remote_action_whitelist": ["default:FriendMessage:10001"],
            }
        }
        self.assertTrue(can_im_remote_action(ev_owner, cfg))
        self.assertFalse(can_im_remote_action(ev_stranger, cfg))

    async def test_resolve_target_bot_id(self) -> None:
        reg = InstanceRegistry()
        bot_id, err = resolve_target_bot_id(reg)
        self.assertIsNone(bot_id)
        self.assertIn("没有在线", err)

        async def _noop_send(_: str) -> None:
            return None

        async def _noop_close(_code: int, _reason: str) -> None:
            return None

        await reg.register_connection(
            LiveConnection(astrbot_id="bot_001", send_text=_noop_send, close_ws=_noop_close)
        )
        # 单假人在线时自动选中
        self.assertEqual(resolve_target_bot_id(reg), ("bot_001", ""))
        self.assertEqual(resolve_target_bot_id(reg, "bot_001"), ("bot_001", ""))

        # 多假人在线时必须显式指定
        await reg.register_connection(
            LiveConnection(astrbot_id="bot_002", send_text=_noop_send, close_ws=_noop_close)
        )
        bot_id2, err2 = resolve_target_bot_id(reg)
        self.assertIsNone(bot_id2)
        self.assertIn("多个在线假人", err2)
        self.assertEqual(resolve_target_bot_id(reg, "bot_002"), ("bot_002", ""))


if __name__ == "__main__":
    unittest.main()
