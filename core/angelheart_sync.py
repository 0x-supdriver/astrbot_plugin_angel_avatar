"""与天使之心（astrbot_plugin_angel_heart）的唤醒词自动同步器。

在假人上线、收到模组 capabilities/runtime 改名、以及下线时，自动维护天使之心
ChatProfileStore 中对应假人会话（angelavatar:GroupMessage:<astrbot_id>）的托管群模板
``wake_interaction.alias``，免去用户手动逐个填写唤醒词，同时尊重用户手动绑定的自定义模板。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..bridge.instance_registry import BotEntry

MANAGED_DESC_PREFIX = "auto_managed_by=angel_avatar:"
_SKIP_ALIASES = frozenset({"default", "bot", "ai"})


def build_avatar_alias_string(
    bot: BotEntry,
    *,
    mc_display_name: str = "",
    mc_player_id: str = "",
    include_runtime: bool = True,
) -> str:
    """按优先级收集并去重假人唤醒词，以 ``|`` 拼接供天使之心 ``wake_interaction.alias`` 使用。"""
    raw_items: list[str] = []
    if include_runtime:
        raw_items.extend([mc_display_name, mc_player_id])
    raw_items.extend([bot.display_name, bot.astrbot_id])
    if include_runtime and bot.mod_player_id:
        raw_items.append(bot.mod_player_id)

    seen_lower: set[str] = set()
    aliases: list[str] = []
    for item in raw_items:
        val = str(item or "").strip()
        if len(val) < 2:
            continue
        low = val.lower()
        if low in _SKIP_ALIASES or low in seen_lower:
            continue
        seen_lower.add(low)
        aliases.append(val)
    return "|".join(aliases)


def sync_angel_heart_profile_aliases(
    angel_heart_plugin: Any,
    bot: BotEntry,
    *,
    mc_display_name: str = "",
    mc_player_id: str = "",
    online: bool = True,
    logger: Any = None,
) -> bool:
    """将假人最新唤醒词同步到天使之心的群模板中；若发生变化返回 True。"""
    if angel_heart_plugin is None:
        return False
    profile_store = getattr(angel_heart_plugin, "profile_store", None)
    if profile_store is None:
        return False

    alias_str = build_avatar_alias_string(
        bot,
        mc_display_name=mc_display_name,
        mc_player_id=mc_player_id,
        include_runtime=online,
    )
    if not alias_str:
        return False

    chat_id = bot.umo
    managed_marker = f"{MANAGED_DESC_PREFIX}{bot.astrbot_id}"
    tpl_name = f"天使化身 · {bot.astrbot_id}"

    try:
        bound_tid = str(profile_store.get_binding(chat_id) or "").strip()
        if bound_tid:
            tpl = profile_store.get_template(bound_tid)
            if isinstance(tpl, dict):
                desc = str(tpl.get("description") or "")
                if MANAGED_DESC_PREFIX not in desc:
                    # 尊重用户手动绑定的自定义模板，不强行覆盖其配置
                    return False
                cfg = dict(tpl.get("config") or {})
                wake = dict(cfg.get("wake_interaction") or {})
                if wake.get("alias") == alias_str:
                    return False
                wake["alias"] = alias_str
                cfg["wake_interaction"] = wake
                profile_store.update_template(
                    bound_tid,
                    {"name": tpl_name, "description": managed_marker, "config": cfg},
                )
            else:
                bound_tid = ""

        if not bound_tid:
            # 尝试复用历史已创建的托管模板，避免反复产生孤儿模板
            reused_tid = ""
            for item in profile_store.list_templates() or []:
                if str(item.get("description") or "") == managed_marker:
                    reused_tid = str(item.get("id") or "")
                    break
            if reused_tid:
                tpl = profile_store.get_template(reused_tid) or {}
                cfg = dict(tpl.get("config") or {})
                wake = dict(cfg.get("wake_interaction") or {})
                wake["alias"] = alias_str
                cfg["wake_interaction"] = wake
                profile_store.update_template(
                    reused_tid,
                    {"name": tpl_name, "description": managed_marker, "config": cfg},
                )
                profile_store.set_binding(chat_id, reused_tid)
            else:
                created = profile_store.create_template(
                    name=tpl_name,
                    description=managed_marker,
                    config={"wake_interaction": {"alias": alias_str}},
                )
                profile_store.set_binding(chat_id, created["id"])

        cfg_mgr = getattr(angel_heart_plugin, "config_manager", None)
        if cfg_mgr is not None and hasattr(cfg_mgr, "mark_changed"):
            cfg_mgr.mark_changed()
        if logger is not None:
            state_label = "上线" if online else "下线"
            logger.info(
                f"[angel_avatar] 已同步天使之心唤醒词({state_label}) {bot.astrbot_id} -> {alias_str}"
            )
        return True
    except Exception as exc:
        if logger is not None:
            logger.debug(f"[angel_avatar] 同步天使之心唤醒词失败({bot.astrbot_id}): {exc}")
        return False
