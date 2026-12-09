"""假人平台事件识别（不依赖 AstrBot 导入，便于单元测试）。"""

from __future__ import annotations

from typing import Any

AVATAR_PLATFORM_ID = "angelavatar"


def is_avatar_platform_event(event: Any) -> bool:
    """判断事件是否属于本插件的假人平台。

    除了合成的 AngelAvatarEvent（platform name=angelavatar），还要识别 AstrBot 的
    cron/future_task 唤醒事件：其 platform name 为 ``cron``，但 platform_id 与 umo
    前缀仍是 ``angelavatar``，会话 ID 即假人 astrbot_id。
    """
    if event is None:
        return False
    try:
        if str(event.get_platform_name() or "") == AVATAR_PLATFORM_ID:
            return True
    except Exception:
        pass
    getter = getattr(event, "get_platform_id", None)
    if callable(getter):
        try:
            if str(getter() or "") == AVATAR_PLATFORM_ID:
                return True
        except Exception:
            pass
    umo = getattr(event, "unified_msg_origin", None)
    return isinstance(umo, str) and umo.startswith(f"{AVATAR_PLATFORM_ID}:")
