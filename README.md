# 天使化身兼容插件（Angel Avatar Plugin）

为 Minecraft **26.1.2（NeoForge）** 模组「天使化身」（`angelavatar`）配套的 AstrBot 插件（`astrbot_plugin_angel_avatar`），负责维护与模组间的 WebSocket 长连接、接收游戏状态/事件，并通过统一的 `mc_action` 与 `query_avatar_state` 工具完成动作下发与状态查询。**本插件可独立运行**（支持 AstrBot 原生人格与 15 分钟短期对话记忆），**推荐搭配「天使之魂」（`astrbot_plugin_angel_memory`）使用，以获得完整的跨群/跨世界长期记忆能力。**

> **支持版本**：当前仅支持 **Minecraft 26.1.2（NeoForge，客户端与服务端均需安装）**，**本插件 `1.1.0-beta` 及以上仅兼容模组 `1.2.0-beta` 及以上**，AstrBot 版本要求 `>=4.24,<5`。本仓库仅包含 AstrBot 插件侧实现，不包含 Minecraft 模组（Java/NeoForge）代码。
>
> **配套模组下载（`angelavatar`）**：
> - **GitHub Releases**：[0x-supdriver/angel-avatar/releases](https://github.com/0x-supdriver/angel-avatar/releases)
> - **CurseForge**：[angel-avatar](https://www.curseforge.com/minecraft/mc-mods/angel-avatar)
> - **Modrinth**：待上架（占位）
>
> **AI 辅助开发声明**：本项目代码与文档在人工架构设计、审查与测试把关下，大量借助 AI 编程助手（LLM）辅助生成与迭代，请按需审阅后再用于生产环境。
>
> **画个大饼**：鉴于造房子、挖矿等长执行链的复杂任务极其消耗 Token 且会拖慢 LLM 回复时间，等把普通的拟真和实时交互打磨完成后，再去实现这些大工程。

---

## 核心特性

1. **双向 WebSocket 长连接（正向明文监听 + 反向主动建联）**
   - **正向模式（`MOD_TO_BOT`）**：插件监听明文 WS（默认 `0.0.0.0:6199`，支持可选 `ws_path`，公网 `wss://` 交由外部反代终止 TLS），首帧 `auth` 校验插件全局 `ws_token` 与 `astrbot_id`。
   - **反向模式（`BOT_TO_MOD_WS` / `BOT_TO_MOD_WSS`）**：插件按假人独立配置的对端 MC 地址与 `server_token` 主动建联，在初始 HTTP Upgrade 请求头中携带 `Authorization: Bearer <server_token>` 完成握手。
2. **多假人接入与配置面板唯一事实源**
   - 单插件实例支持同时接入多个 Minecraft 假人。
   - 插件在加载与配置保存时自动扫描 AstrBot 可用人格/机器人，生成默认 `astrbot_id` 并输出到配置面板 `available_astrbot_bots` 与 `bots` 列表中。
   - 用户可在插件配置面板自行修改每个假人的 `astrbot_id`、显示名与绑定人格；**配置面板中的 `astrbot_id` 即为插件与模组双方的唯一事实源**，未登记或已停用的 `astrbot_id` 将被拒绝接入。
3. **方案 A 主管道接入 + 天使之魂兼容 + 天使之心隔离**
   - 模组上行的聊天与触发式事件会合成为 `AngelAvatarEvent`（`AstrMessageEvent` 子类）推入 AstrBot 主事件队列，天然触发人格系统提示词与「天使之魂」的记忆检索/反思/笔记工具（`angel_remember`、`angel_recall`、`angel_note_read`、`angel_note_create`）。
   - 同时构造与天使之魂兼容的 `event.angelheart_context`（含 `secretary_decision` 检索线索）并显式设置 `angelheart_prompt_rewritten = False`。
   - **冲突隔离**：使用 `MessageType.OTHER_MESSAGE`（避开天使之心的 `GROUP_MESSAGE | PRIVATE_MESSAGE` 群聊监听），并在处理链 `StarRequestSubStage` 阶段自动将 `astrbot_plugin_angel_heart` 从本合成事件的 `plugins_name` 列表中剔除，防止天使之心的防抖扣押、账本重写或长文转图拦截影响假人控制，从而实现与天使之心安全共存。
4. **33 项动态能力集 + 本地自主本能层 + 统一动作/查询工具**
   - 注册 `mc_action`（动作任务队列）与 `query_avatar_state`（读取本地缓存状态摘要 `summary`）两个工具，不硬编码动作白名单，按 `astrbot_id` 动态缓存模组上报的 `state_report(kind="capabilities")` 并写入 `system_prompt` 命中前缀缓存。
   - 配套轻量化双端模组（客户端与服务端均需安装）支持 **Fox Model Loader（YSM 3D 模型）→ 2D 皮肤 → 内置皮肤**三级降级，内置 **3D A\* 寻路**、**坐船钓鱼**、**自适应放风筝/跳劈**、**低血量零延迟保命反射**以及 `telemetry.yml` 空闲退避降级，软兼容 TPA Anywhere、WarpUtils、Curios API 等生态模组。
   - **任务队列与运行态感知**：通过 `type="action"`（`s2c`）直接下发 `{"tasks": [...]}` 队列（含 `action`、`args`），并消费模组上报的 `state_report(kind="runtime")`（`running`/`queued`/可选 `cooldowns`）与带 `task_ack` 回执的 `task_finished` 终态事件回灌给 LLM。
   - 支持 **`schedule`**：插件侧相对延时（`delay_sec`）与绝对时间戳（`at_sec`，Unix 秒）定时投递，受 `action_time_window_sec`（可配置，默认 `60` 秒）强制校验。
5. **QQ / IM 跨端状态查询与可选远程动作（带安全白名单）**
   - `cross_platform.enable_im_query`（**默认关闭**）：开启后允许授权 IM 会话通过 `query_avatar_state` 查询假人在 MC 里的最新状态摘要（`summary`，零额外网络往返）。
   - `cross_platform.enable_im_remote_action`（**默认关闭**）：仅当开启且 `im_remote_action_whitelist` 非空并命中会话 UMO / 用户 ID 时，才允许在 IM 中远程调用 `mc_action`。
   - **安全警告**：远程控制容易引发误操作或越权风险，请**仅对本人/可信管理员私聊**配置 `im_remote_action_whitelist`，切勿在公开群聊开放，以免造成游戏内物品损失或建筑破坏。
6. **独立 WebUI 配置页与 Token / 前缀缓存监控**
   - 提供独立左侧导航配置页，支持 `ws_port` / `ws_token` 快捷管理与一键复制。
   - 假人 `astrbot_id` 强制校验 Minecraft Java 版用户名规范（`[A-Za-z0-9_]{3,16}`），并提供编辑/锁定保护。
   - 内置 **Token 消耗与前缀缓存监控卡片**，实时汇总输入/缓存/输出 Token、缓存命中率与各假人单轮耗时分布。
7. **优先级事件调度与长稳上下文防膨胀治理**
   - **优先级调度器**：`chat > death > damage > other`，玩家 `chat` 到达时自动丢弃积压的低优状态事件，连续受击自动合并，配合看门狗兜底防止回合卡死。
   - **高/低水位上下文裁剪与时效淘汰**：`on_llm_request` 自动按时间淘汰过期游戏事件（`[MC事件:*]` 默认 180s、`[MC聊天]` 默认 900s），并采用 `12 -> 6` 轮高/低水位迟滞裁剪与旧轮次 `think`/冗余工具结果压缩，既防止长时运行 Token 膨胀，又保护 LLM 前缀缓存命中率。
   - **工具兼容与静默兜底**：`mc_action` 同时兼容嵌套 `args` 与 LLM 扁平顶层参数写法；当玩家 `chat` 轮次未调用有效 `say` 时，自动将最终纯文本回复兜底转发至游戏公屏，杜绝动作轮静默。
8. **AstrBot 定时任务与主动消息投递**
   - 统一识别 `angelavatar` 合成事件与 AstrBot `cron` / `future_task` 唤醒事件：cron 唤醒会沿用会话对应的假人身份执行 `mc_action` / `query_avatar_state`，不再被误判为普通 IM 会话拒绝。
   - 注册名为 `angelavatar` 的虚拟平台实例，使 `send_message_to_user`、cron 投递等主动消息能定位到假人会话，并按 `forward_llm_reply_as_say` 配置转为游戏内 `say`（默认关闭，避免长状态报告刷屏；默认建议让模型显式调用 `mc_action(say)`）。
   - `future_task` 创建/编辑/删除期间临时把事件发送者固定为假人 `astrbot_id`，保证假人能在后续 cron 唤醒里管理自己创建的定时任务。

---

## 安装与配置

### 1. 安装插件

将本仓库放入 AstrBot 的 `data/plugins/astrbot_plugin_angel_avatar` 目录（或通过 AstrBot 插件管理器安装），确保依赖已安装：

```bash
pip install -r requirements.txt
```

### 2. 插件配置面板说明

在 AstrBot WebUI 中打开本插件配置页：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `ws_host` | `0.0.0.0` | WebSocket 明文服务端监听地址（Docker 保持 `0.0.0.0` 并映射 `127.0.0.1:6199:6199`；裸机同机反代可改 `127.0.0.1`） |
| `ws_port` | `6199` | WebSocket 监听端口（1024~65535） |
| `ws_path` | `/` | WebSocket 监听路径（可选，挂在反代子路径时可设为如 `/angelavatar`） |
| `ws_token` | `""` | 插件实例全局鉴权 Token（首次启动自动生成），供 `MOD_TO_BOT` 正向接入鉴权 |
| `action_time_window_sec` | `60` | `mc_action` 允许下发的最大时间窗口（秒） |
| `event_rate_limit_sec` | `1.5` | 非聊天类高频状态触发 LLM 思考的最小冷却秒数 |
| `damage_cooldown_sec` | `2.5` | 受击事件触发最小冷却秒数，防止持续掉血刷爆 LLM |
| `context_max_turns` | `12` | 假人上下文高水位轮数上限（超限触发批量裁剪，`0` 关闭） |
| `context_keep_turns` | `6` | 触发高水位裁剪后保留的最近轮数（保护前缀缓存） |
| `context_chat_ttl_sec` | `900` | 游戏聊天历史过期淘汰时间（秒，默认 15 分钟） |
| `context_event_ttl_sec` | `180` | 受击/死亡/进出等高时效游戏事件过期淘汰时间（秒，默认 3 分钟） |
| `token_consumption.surroundings_max_entities` | `16` | 状态摘要展示给 LLM 的附近实体条数上限（1~64）；实体包括玩家、掉落物、生物等 |
| `bypass_angelheart` | `true` | 是否对假人事件隔离天使之心 |
| `forward_llm_reply_as_say` | `false` | 是否把 LLM 额外输出的纯文本回复自动转为 `say` 动作；同时控制 cron/主动消息能否回投游戏公屏（关闭时长报告不会刷屏，建议让模型显式 `mc_action(say)`） |
| `auto_discover_bots` | `true` | 是否自动扫描 AstrBot 可用人格并生成默认 `astrbot_id` |
| `available_astrbot_bots` | `[]` | 只读对照 JSON，实时展示检测到的可用机器人及其当前生效的 `astrbot_id` |
| `bots` | `[]` | 假人实例绑定列表（服务器与插件全局唯一 `astrbot_id`） |

### 3. AstrBot 全局会话白名单注意

如果你的 AstrBot 在 **配置 -> 访问控制 -> 白名单** 中开启了 `enable_id_white_list` 且白名单列表非空，请将配置面板中假人的 `astrbot_id`（或完整 UMO：`angelavatar:OtherMessage:<astrbot_id>`）加入白名单，否则 AstrBot 框架的 `WhitelistCheckStage` 会拦截该假人事件。

### 4. 双向连接模式与公网 WSS 反向代理模板

每个假人可在独立配置页按需选择三种连接模式（与模组 `1.2.0-beta` 镜像对称）：
- **`MOD_TO_BOT`**（默认）：模组主动连插件（使用本插件实例的全局 `ws_token`）。插件只监听明文 WS，公网 `wss://` 交由外部反代终止 TLS；同一 `astrbot_id` 原子占用（健康旧连接优先，后到者返回 `already_connected`）。
- **`BOT_TO_MOD_WS`** / **`BOT_TO_MOD_WSS`**：插件主动连模组（按假人分别填写服务地址、路径前缀默认 `/avatar`、目标 `player_id` 与目标 MC 服签发的全局 `server_token`，后台自动组装为 `ws(s)://<地址><路径>/<player_id>` 并通过 HTTP `Authorization: Bearer <server_token>` 握手；由独立配置页手动点击「上线 / 下线」控制，断线后指数退避重连且总时限 5 分钟）。

> **安全边界**：切勿将明文 `6199` 端口直接暴露到公网。Docker 部署请在 `docker-compose.yml` 中绑定回环端口 `127.0.0.1:6199:6199`，由宿主机反代提供 `wss://`。

**Caddy 反代示例（假设 `ws_path` 设为 `/angelavatar`）：**

```caddyfile
bot.example.com {
    reverse_proxy /angelavatar* 127.0.0.1:6199
}
```

**Nginx 反代示例（假设 `ws_path` 设为 `/angelavatar`）：**

```nginx
location /angelavatar {
    proxy_pass http://127.0.0.1:6199;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
}
```

> 若反代用于 `BOT_TO_MOD` 模组侧入口，请在反代配置中保留 `Authorization` 请求头，且不要在访问日志中打印 `Authorization` 头的值。

---

## 协议摘要（c2s / s2c）

连接地址：`ws://<host>:6199/`，统一 JSON 信封：

```json
{
  "v": 1,
  "id": "uuid-or-seq",
  "dir": "c2s",
  "type": "auth",
  "ts": 1764200000000,
  "payload": {}
}
```

首帧 `auth` 示例（`c2s`）：

```json
{
  "v": 1,
  "id": "auth-1",
  "dir": "c2s",
  "type": "auth",
  "ts": 1764200000000,
  "payload": {
    "astrbot_id": "bot_default_a1b2c3d4",
    "token": "your-secret-token",
    "client": "angel-avatar",
    "player_id": "angel_avatar_001",
    "protocol_min": 1,
    "protocol_max": 1
  }
}
```

`mc_action` 工具调用示例（对齐模组 `args` + `tasks` 队列 + 插件侧相对/绝对定时）：

```json
{
  "actions": [
    {"action": "look_at", "args": {"x": 120.5, "y": 65.0, "z": -310.5}},
    {"action": "move", "args": {"x": 120.5, "y": 64.0, "z": -310.5, "mode": "walk"}},
    {"action": "say", "args": {"text": "我过来了！"}}
  ],
  "schedule": [
    {"delay_sec": 5, "action": "emote", "args": {"anim": "wave"}},
    {
      "at_sec": 1764200030,
      "actions": [
        {"action": "posture", "args": {"pose": "sneak"}},
        {"action": "say", "args": {"text": "时间到了！"}}
      ]
    }
  ]
}
```

---

## 记忆共享与社区扩展钩子（独立记忆分柜）

当前版本默认采用 **共享记忆模式**：所有通过本插件接入的假人共用 AstrBot 既有人格记忆与「天使之魂」长期记忆（当天使之魂使用 `persona` 模式或公共池时可直接跨群/跨世界共享回忆；同时合成事件设置了 `group_id = astrbot_id`，使知识库自动域配置可按假人 ID 独立生效）。

本插件暂不内置“按假人实例完全隔离长期记忆”的开关，但在 [`core/event_factory.py`](core/event_factory.py) 中保留了扩展钩子 `resolve_memory_scope_hook(bot)`。如需在社区二开中为每个 `astrbot_id` 分配独立记忆空间，可按以下方式扩展：

1. **方式一（零改代码，直接配天使之魂）**：在「天使之魂」中将 `conversation_scope_mode` 设为 `group`，并在 `conversation_scope_map` 中为每个假人 UMO（`angelavatar:OtherMessage:<astrbot_id>`）映射独立的记忆分组名。
2. **方式二（插件侧二次开发）**：完善 `core/event_factory.py` 中的 `resolve_memory_scope_hook(bot)`，并通过事件 extra 或同步调用天使之魂 `plugin_context.resolve_memory_scope()` / 自定义映射逻辑，为不同 `astrbot_id` 注入独立记忆域。

---

## 遇到问题

**模组连不上或鉴权被拒**：确认插件配置了非空 `ws_token` 且与模组 `astrbot_token` 一致；检查模组 `astrbot_id` 是否在插件配置面板 `bots` 列表中且处于启用状态，端口默认 `6199`（根路径 `/`）。

**假人收到游戏聊天但没反应**：如果 AstrBot 开启了「全局会话白名单（`enable_id_white_list`）」，记得把 `astrbot_id` 或 `angelavatar:OtherMessage:<astrbot_id>` 加入白名单。

**动作下发失败**：确认模组已完成建连并上报 `capabilities`，且对应能力在模组侧处于启用状态；定时任务需落在 `action_time_window_sec`（默认 60 秒）内。

**QQ 里远程下发动作被拒**：`cross_platform.enable_im_remote_action` 默认关闭且强制校验白名单，请确认已开启并在 `im_remote_action_whitelist` 中填写了当前私聊 UMO 或用户 ID。

**查看在线状态**：在任意聊天窗口发送 `/avatar` 即可核对已配置假人与实时连接状态。

## 长稳运行表现与资源占用（实测基准）

在 `AstrBot v4.29.4`（Docker 容器）+ `LongCat-2.5` + `MC 26.1.2` 联合长稳压测（两段累计 **7 小时 13 分**、**1,004 轮有效混合场景** / **1,269 次 LLM 调用**）下的实测指标：

- **容器内存占用**：`astrbot-dev` 容器（含 AstrBot 主程序与本插件）全程稳定在 **~322.5 MiB**，无内存泄漏或持续上涨趋势。
- **上下文与缓存控制**：假人会话历史稳定控制在 **1–13 轮（约 12.7 KB）**，单轮 `token_input_cached` `p50 = 16,256`、`p90 = 22,016`，前缀缓存命中率 **91.15%**。
- **稳定性与延迟**：1,004 轮有效对话与动作 **0 业务失败**、容器 `ERROR` 日志 **0 条**；游戏内对话首字延迟 `p50 = 4.17s`（`avg = 6.76s`），受击响应 `p50 = 5.48s`，洪峰插话抢占 `p50 = 3.76s`。

---

## 开发与测试

技术调研文档见 [天使之心联动机制调查](docs/天使之心联动机制调查.md)。使用 Python 标准库 `unittest` 运行单元测试：

```bash
python3 -m unittest discover -s tests -v
```

## 许可证

[MIT License](LICENSE)

本插件与第三方插件的联动仅通过 AstrBot 事件契约与工具接口完成，不拷贝、不直接导入第三方插件源码。

## 致谢

- [AstrBot](https://github.com/AstrBotDevs/AstrBot) — 强大而开放的聊天机器人框架
- [天使之魂 (astrbot_plugin_angel_memory)](https://github.com/kawayiYokami/astrbot_plugin_angel_memory) 与 [天使之心 (astrbot_plugin_angel_heart)](https://github.com/kawayiYokami/astrbot_plugin_angel_heart)（作者 `kawayiYokami`）— 赋予 AI 温度与长期记忆的生态标杆
- 所有愿意把 AI 人格带进方块世界一起冒险的人

---

让熟悉的人格，走进同一个方块世界。Angel Avatar Plugin
