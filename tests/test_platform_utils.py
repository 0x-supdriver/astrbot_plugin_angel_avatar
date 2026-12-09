import importlib.util
import pathlib
import unittest

_spec = importlib.util.spec_from_file_location(
    "platform_utils",
    pathlib.Path(__file__).resolve().parent.parent / "core" / "platform_utils.py",
)
platform_utils = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(platform_utils)


class _Ev:
    def __init__(self, name="", pid="", umo=""):
        self._n, self._p, self.unified_msg_origin = name, pid, umo

    def get_platform_name(self):
        return self._n

    def get_platform_id(self):
        return self._p


class PlatformUtilsTest(unittest.TestCase):
    def test_avatar_event(self):
        self.assertTrue(platform_utils.is_avatar_platform_event(_Ev("angelavatar", "angelavatar")))

    def test_cron_event_with_avatar_platform_id(self):
        ev = _Ev("cron", "angelavatar", "angelavatar:OtherMessage:ava1")
        self.assertTrue(platform_utils.is_avatar_platform_event(ev))

    def test_cron_event_by_umo_only(self):
        self.assertTrue(platform_utils.is_avatar_platform_event(_Ev("cron", "", "angelavatar:OtherMessage:x")))

    def test_real_im_event(self):
        ev = _Ev("aiocqhttp", "aiocqhttp", "aiocqhttp:GroupMessage:123")
        self.assertFalse(platform_utils.is_avatar_platform_event(ev))

    def test_none(self):
        self.assertFalse(platform_utils.is_avatar_platform_event(None))


if __name__ == "__main__":
    unittest.main()
