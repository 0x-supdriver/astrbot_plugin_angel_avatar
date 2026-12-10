"""天使化身独立配置页后端 API（与 AstrBot 原生配置共享同一份 AstrBotConfig）。"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from ..bridge.instance_registry import generate_default_astrbot_id, validate_mc_id
from ..bridge.protocol import generate_ws_token, validate_port
from ..core.event_factory import discover_available_astrbot_bots

if TYPE_CHECKING:
    from astrbot.api.star import Context

PLUGIN_NAME = "astrbot_plugin_angel_avatar"


def _ok(data: Any = None, message: str = ""):
    return json_response({"status": "ok", "message": message, "data": data})


def _err(message: str, status_code: int = 400):
    return error_response(message, status_code=status_code)


def _clean_str_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        parts = [line.strip() for line in raw.replace(",", "\n").splitlines()]
        return [p for p in parts if p]
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


async def _read_json_body() -> Any:
    """兼容 AstrBot FastAPI/Starlette (request.json) 与旧版 Quart (request.get_json)。"""
    try:
        if hasattr(request, "json"):
            return await request.json()
        if hasattr(request, "get_json"):
            return await request.get_json(silent=True)
    except Exception:
        return None
    return None


def _resolve_astrbot_db_path() -> Path | None:
    candidates: list[Path] = []
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        candidates.append(Path(get_astrbot_data_path()) / "data_v4.db")
    except Exception:
        pass
    candidates.extend([Path("/AstrBot/data/data_v4.db"), Path("data/data_v4.db")])
    for path in candidates:
        if path.is_file():
            return path
    return None


def _calc_cache_rate(input_other: int, input_cached: int) -> float:
    total_in = input_other + input_cached
    if total_in <= 0:
        return 0.0
    return round(input_cached * 100.0 / total_in, 1)


def _query_token_stats() -> dict[str, Any]:
    """从 AstrBot 的 data_v4.db (provider_stats) 只读汇总天使化身 Token 消耗与缓存命中率。"""
    empty_bucket = {
        "calls": 0,
        "input_other": 0,
        "input_cached": 0,
        "output": 0,
        "avg_duration_sec": 0.0,
        "cache_hit_rate": 0.0,
    }
    result: dict[str, Any] = {
        "available": False,
        "total": dict(empty_bucket),
        "last_24h": dict(empty_bucket),
        "by_bot": [],
    }
    db_path = _resolve_astrbot_db_path()
    if db_path is None:
        return result

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)

        def _agg(where_extra: str = "") -> dict[str, Any]:
            sql = (
                "SELECT COUNT(*), "
                "COALESCE(SUM(token_input_other), 0), "
                "COALESCE(SUM(token_input_cached), 0), "
                "COALESCE(SUM(token_output), 0), "
                "COALESCE(AVG(CASE WHEN end_time > start_time THEN end_time - start_time END), 0.0) "
                "FROM provider_stats WHERE umo LIKE 'angelavatar:%'"
                + where_extra
            )
            row = conn.execute(sql).fetchone()
            calls = int(row[0] or 0)
            in_other = int(row[1] or 0)
            in_cached = int(row[2] or 0)
            out_tok = int(row[3] or 0)
            avg_dur = round(float(row[4] or 0.0), 2)
            return {
                "calls": calls,
                "input_other": in_other,
                "input_cached": in_cached,
                "output": out_tok,
                "avg_duration_sec": avg_dur,
                "cache_hit_rate": _calc_cache_rate(in_other, in_cached),
            }

        result["total"] = _agg()
        result["last_24h"] = _agg(" AND created_at >= datetime('now', '-1 day')")

        rows = conn.execute(
            "SELECT umo, "
            "COUNT(*), "
            "COALESCE(SUM(token_input_other), 0), "
            "COALESCE(SUM(token_input_cached), 0), "
            "COALESCE(SUM(token_output), 0), "
            "COALESCE(AVG(CASE WHEN end_time > start_time THEN end_time - start_time END), 0.0), "
            "MAX(provider_model) "
            "FROM provider_stats WHERE umo LIKE 'angelavatar:%' "
            "GROUP BY umo ORDER BY COUNT(*) DESC LIMIT 20"
        ).fetchall()
        by_bot: list[dict[str, Any]] = []
        for r in rows:
            umo = str(r[0] or "")
            parts = umo.split(":")
            aid = parts[-1] if parts else umo
            in_other = int(r[2] or 0)
            in_cached = int(r[3] or 0)
            by_bot.append(
                {
                    "astrbot_id": aid,
                    "umo": umo,
                    "calls": int(r[1] or 0),
                    "input_other": in_other,
                    "input_cached": in_cached,
                    "output": int(r[4] or 0),
                    "avg_duration_sec": round(float(r[5] or 0.0), 2),
                    "cache_hit_rate": _calc_cache_rate(in_other, in_cached),
                    "model": str(r[6] or ""),
                }
            )
        result["by_bot"] = by_bot
        result["available"] = True
    except Exception as exc:
        logger.debug(f"[angel_avatar] 读取 provider_stats 失败（忽略）: {exc}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return result


class AvatarPanelAPI:
    """独立管理页 API 处理器。"""

    def __init__(self, context: Context, plugin: Any) -> None:
        self.context = context
        self.plugin = plugin

    async def _build_state_payload(self) -> dict[str, Any]:
        discovered = await discover_available_astrbot_bots(self.context)
        personas = sorted({item["persona_id"] for item in discovered if item.get("persona_id")})
        if "default" not in personas:
            personas.insert(0, "default")

        cfg = self.plugin.config
        ws_server = getattr(self.plugin, "_ws_server", None)
        ws_host = str(cfg.get("ws_host") or "0.0.0.0")
        ws_port, _ = validate_port(cfg.get("ws_port", 6199))
        actual_port = ws_server.actual_port if ws_server is not None else ws_port

        online_ids = set(self.plugin.registry.list_online_ids())
        bots_view: list[dict[str, Any]] = []
        for bot in self.plugin.registry.list_bots():
            conn = self.plugin.registry.get_connection(bot.astrbot_id)
            snap = self.plugin.registry.get_snapshot(bot.astrbot_id)
            bots_view.append(
                {
                    "astrbot_id": bot.astrbot_id,
                    "display_name": bot.display_name,
                    "persona_id": bot.persona_id,
                    "astrbot_ref": bot.astrbot_ref,
                    "enabled": bot.enabled,
                    "online": bot.astrbot_id in online_ids,
                    "umo": bot.umo,
                    "player_id": str((conn.metadata if conn else {}).get("player_id") or ""),
                    "capabilities_count": len(snap.capabilities),
                }
            )

        cp = cfg.get("cross_platform") if isinstance(cfg.get("cross_platform"), dict) else {}
        tc = cfg.get("token_consumption") if isinstance(cfg.get("token_consumption"), dict) else {}
        return {
            "ws": {
                "running": ws_server is not None,
                "host": ws_host,
                "port": actual_port,
                "url": f"ws://{ws_host}:{actual_port}/",
            },
            "config": {
                "ws_host": ws_host,
                "ws_port": ws_port,
                "ws_token": str(cfg.get("ws_token") or ""),
                "action_time_window_sec": int(cfg.get("action_time_window_sec") or 60),
                "event_rate_limit_sec": float(cfg.get("event_rate_limit_sec", 1.5)),
                "damage_cooldown_sec": float(cfg.get("damage_cooldown_sec", 2.5)),
                "trigger_on_sight_player": bool(cfg.get("trigger_on_sight_player", False)),
                "bypass_angelheart": bool(cfg.get("bypass_angelheart", True)),
                "forward_llm_reply_as_say": bool(cfg.get("forward_llm_reply_as_say", False)),
                "auto_discover_bots": bool(cfg.get("auto_discover_bots", True)),
                "token_consumption": {
                    "surroundings_max_entities": int(tc.get("surroundings_max_entities", 16) or 16),
                },
                "cross_platform": {
                    "enable_im_query": bool(cp.get("enable_im_query", True)),
                    "im_query_whitelist": _clean_str_list(cp.get("im_query_whitelist")),
                    "enable_im_remote_action": bool(cp.get("enable_im_remote_action", False)),
                    "im_remote_action_whitelist": _clean_str_list(cp.get("im_remote_action_whitelist")),
                },
            },
            "bots": bots_view,
            "personas": personas,
            "discovered_sources": discovered,
            "token_stats": _query_token_stats(),
        }

    async def get_state(self):
        try:
            return _ok(await self._build_state_payload())
        except Exception as exc:
            logger.error(f"[angel_avatar] WebUI 读取状态失败: {exc}", exc_info=True)
            return _err(f"读取配置状态失败: {exc}", status_code=500)

    async def get_token_stats(self):
        try:
            return _ok(_query_token_stats())
        except Exception as exc:
            logger.error(f"[angel_avatar] WebUI 读取 Token 统计失败: {exc}", exc_info=True)
            return _err(f"读取 Token 统计失败: {exc}", status_code=500)

    async def regenerate_token(self):
        try:
            new_token = generate_ws_token()
            self.plugin.config["ws_token"] = new_token
            self.plugin._save_config_if_supported()
            await self.plugin._ensure_ws_server()
            return _ok({"ws_token": new_token}, message="已重新生成鉴权 Token 并立即生效")
        except Exception as exc:
            logger.error(f"[angel_avatar] 重新生成 Token 失败: {exc}", exc_info=True)
            return _err(f"重新生成 Token 失败: {exc}", status_code=500)

    async def generate_bot_id(self):
        try:
            body = await _read_json_body()
            body = body if isinstance(body, dict) else {}
            seed = str(body.get("seed") or body.get("persona_id") or "").strip()
            return _ok({"astrbot_id": generate_default_astrbot_id(seed)})
        except Exception as exc:
            return _err(f"生成 ID 失败: {exc}", status_code=500)

    async def save_config(self):
        try:
            body = await _read_json_body()
            if not isinstance(body, dict):
                return _err("请求体必须为 JSON 对象")

            cfg_in = body.get("config")
            bots_in = body.get("bots")
            if not isinstance(cfg_in, dict):
                return _err("缺少 config 字段")

            # 1. 严格校验端口号（1024~65535）
            raw_port = cfg_in.get("ws_port", 6199)
            port_val, port_err = validate_port(raw_port)
            if port_err is not None:
                return _err(f"端口无效：{port_err}")

            ws_host = str(cfg_in.get("ws_host") or "0.0.0.0").strip() or "0.0.0.0"
            ws_token = str(cfg_in.get("ws_token") or "").strip()
            if not ws_token:
                ws_token = generate_ws_token()

            try:
                action_window = int(cfg_in.get("action_time_window_sec", 60))
                if action_window < 1 or action_window > 3600:
                    return _err("动作时间窗口上限必须在 1~3600 秒之间")
            except (TypeError, ValueError):
                return _err("动作时间窗口上限必须为整数")

            try:
                event_rate = float(cfg_in.get("event_rate_limit_sec", 1.5))
                damage_cd = float(cfg_in.get("damage_cooldown_sec", 2.5))
                if event_rate < 0 or damage_cd < 0:
                    return _err("冷却间隔不能为负数")
            except (TypeError, ValueError):
                return _err("冷却间隔必须为数字")

            tc_in = cfg_in.get("token_consumption")
            tc_in = tc_in if isinstance(tc_in, dict) else {}
            try:
                max_entities = int(tc_in.get("surroundings_max_entities", 16))
            except (TypeError, ValueError):
                return _err("状态查询实体上限必须为 1~64 的整数")
            if not (1 <= max_entities <= 64):
                return _err("状态查询实体上限必须为 1~64 的整数")

            cp_in = cfg_in.get("cross_platform")
            cp_in = cp_in if isinstance(cp_in, dict) else {}

            # 2. 校验并规整假人列表（保证全局唯一 ID 不重复）
            normalized_bots: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            if isinstance(bots_in, list):
                for idx, item in enumerate(bots_in):
                    if not isinstance(item, dict):
                        continue
                    persona_id = str(item.get("persona_id") or "default").strip() or "default"
                    display_name = str(item.get("display_name") or persona_id).strip() or persona_id
                    aid = str(item.get("astrbot_id") or "").strip()
                    if not aid:
                        aid = generate_default_astrbot_id(persona_id)
                    aid_ok, aid_err = validate_mc_id(aid)
                    if not aid_ok:
                        return _err(f"第 {idx + 1} 行假人 ID '{aid}' 不符合 MC 玩家 ID 规范：{aid_err}")
                    if aid in seen_ids:
                        return _err(f"第 {idx + 1} 行假人 ID '{aid}' 重复，服务器与插件全局唯一 ID 不能重复")
                    seen_ids.add(aid)
                    normalized_bots.append(
                        {
                            "__template_key": "bot",
                            "astrbot_id": aid,
                            "display_name": display_name,
                            "persona_id": persona_id,
                            "astrbot_ref": str(item.get("astrbot_ref") or f"persona:{persona_id}").strip(),
                            "enabled": bool(item.get("enabled", True)),
                        }
                    )

            cfg = self.plugin.config
            cfg["ws_host"] = ws_host
            cfg["ws_port"] = port_val
            cfg["ws_token"] = ws_token
            cfg["action_time_window_sec"] = action_window
            cfg["event_rate_limit_sec"] = event_rate
            cfg["damage_cooldown_sec"] = damage_cd
            cfg["trigger_on_sight_player"] = bool(cfg_in.get("trigger_on_sight_player", False))
            cfg["bypass_angelheart"] = bool(cfg_in.get("bypass_angelheart", True))
            cfg["forward_llm_reply_as_say"] = bool(cfg_in.get("forward_llm_reply_as_say", False))
            cfg["auto_discover_bots"] = bool(cfg_in.get("auto_discover_bots", True))
            cfg["token_consumption"] = {
                "surroundings_max_entities": max_entities,
            }
            cfg["cross_platform"] = {
                "enable_im_query": bool(cp_in.get("enable_im_query", True)),
                "im_query_whitelist": _clean_str_list(cp_in.get("im_query_whitelist")),
                "enable_im_remote_action": bool(cp_in.get("enable_im_remote_action", False)),
                "im_remote_action_whitelist": _clean_str_list(cp_in.get("im_remote_action_whitelist")),
            }
            if isinstance(bots_in, list):
                cfg["bots"] = normalized_bots

            self.plugin._save_config_if_supported()
            await self.plugin._on_config_saved_async()
            return _ok(await self._build_state_payload(), message="配置已保存并热生效")
        except Exception as exc:
            logger.error(f"[angel_avatar] WebUI 保存配置失败: {exc}", exc_info=True)
            return _err(f"保存配置失败: {exc}", status_code=500)


def register_all_routes(context: Context, plugin: Any) -> None:
    """将独立管理页 API 注册到 AstrBot。"""
    api = AvatarPanelAPI(context, plugin)
    routes = [
        (f"/{PLUGIN_NAME}/state", api.get_state, ["GET"], "读取天使化身配置与在线状态"),
        (f"/{PLUGIN_NAME}/token_stats", api.get_token_stats, ["GET"], "读取天使化身 Token 消耗与缓存命中率"),
        (f"/{PLUGIN_NAME}/save", api.save_config, ["POST"], "保存天使化身配置并热生效"),
        (f"/{PLUGIN_NAME}/regenerate_token", api.regenerate_token, ["POST"], "重新随机生成鉴权 Token"),
        (f"/{PLUGIN_NAME}/generate_bot_id", api.generate_bot_id, ["POST"], "随机生成假人全局唯一 ID"),
    ]
    for path, handler, methods, description in routes:
        context.register_web_api(path, handler, methods, description)
