# 更新日志（Changelog）

本文件遵循 AstrBot 插件市场官方更新日志规范（插件根目录 `CHANGELOG.md`），用于在 AstrBot WebUI 插件管理页展示各版本变更记录。

---

## [1.1.1-beta] - 2026-12-16

### 修复
- **刷新插件市场发版包**：补齐 `1.1.0-beta` 完整发布内容（此前市场提前打包了开发中间态 `11d0208`），确保通过 AstrBot 插件市场更新即可获取完整的新版独立配置页（在线状态 10 秒慢刷新、悬浮蓝色刷新按钮、UMO 展示与一键复制、卡片分隔增强）、公屏聊天默认接入天使之心、`display_name` 同步、私聊 `sender_id` 修复、隔离天使之心防锁死修复及统一事件注册中心。

---

## [1.1.0-beta] - 2026-12-15

> **破坏性更新（Breaking Change）**：本版本重构了网络连接模型与独立配置页交互，**仅兼容模组 `1.2.0-beta` 及以上版本**。请同步升级 Minecraft 服务端与客户端模组至 `1.2.0-beta`+。

### 新增
- **公屏聊天默认接入天使之心（多假人防误唤醒）**：
  - 假人合成事件统一采用 `GroupMessage` 模拟群组身份（`angelavatar:GroupMessage:<astrbot_id>`），`bypass_angelheart` 默认改为 `false`（未安装或未启用天使之心时自动安全降级直通）。
  - 公屏聊天交由天使之心的离场/在场两态、唤醒词与轻量秘书模型判断是否接话（直呼假人名称/ID 或 `@` 自动挂 `At(self)` 唤醒，避免对 A 说话时误唤醒 B），且不占用 `event_scheduler` 串行槽位；**私聊消息**（`private`/`whisper`/`tell`/`direct`/`dm`/`pm`，抬头显式附 `sender_id=...` 供模型准确填写 `say.target_player`）与**受击/死亡/任务完成等游戏事件**仍始终绕过天使之心、0 延迟直通。
  - **模组 `display_name` 三处透传与天使之心唤醒词自动同步**：完整接入 M2B `auth`、`B2M` HTTP 101 响应头 `X-Avatar-Display-Name`/`X-Avatar-Player-Id`（UTF-8 百分号解码）及 `capabilities`/`runtime` 上报；假人上线、改名与下线时自动刷新天使之心 `ChatProfileStore` 托管模板的唤醒词（尊重用户手动绑定的自定义模板），并在 `[化身身份]`、独立配置页与 `/avatar` 同步展示游戏内显示名与真实游戏 ID。
- **独立配置页在线状态 10 秒慢刷新与 UMO 展示**：新增超轻量只读内存接口 `GET /live_status`，前端每 10 秒静默局部刷新 WS、各假人在线状态及游戏内显示名（不重建表单、不覆盖未保存修改，切后台自动暂停）；每张假人卡片增强边框与左侧状态色条分隔、展示会话 UMO 与一键复制（开启 AstrBot 全局白名单时自动检测漏配提醒）；「刷新状态」按钮改为蓝底大号样式并固定悬浮在页面右下角「保存配置」上方。
- **双向 WebSocket 三模式支持**（与模组 `1.2.0-beta` 镜像对齐）：
  - `MOD_TO_BOT`（默认）：插件作为明文 WS 服务端，复用插件实例全局 `ws_token`；公网 `wss://` 交由外部反代（Caddy / Nginx 等）终止 TLS。
  - `BOT_TO_MOD_WS` / `BOT_TO_MOD_WSS`：插件作为客户端主动连模组，按假人拆分填写 **服务地址 + 路径前缀（默认 `/avatar`）+ 目标 `player_id`** 与目标 MC 服务器签发的 `server_token`，后台按模式自动拼接完整 `ws://`/`wss://` URL 并通过 HTTP `Authorization: Bearer <server_token>` 握手；缺失 `server_token` 时不建联且绝不回退全局 `ws_token`。反向模式下不自动连接，由独立配置页的「上线 / 下线」按钮手动控制，断线后按指数退避重连（总时限 5 分钟，重新点击上线重置计时）。
- **防抢占与占用状态区分**：
  - M2B 按 `astrbot_id` 原子占用、健康旧连接优先：已有连接时直接拒绝新连接（`auth_result` 返回 `ok=false, error="already_connected"`），不重置旧快照 `seq`、不断开旧连接、不触发旧会话清理；
  - B2M 独立识别模组返回的 `HTTP 409`（已被占用）与 `HTTP 401/403`（凭据错误），在配置页分开提示并退避重试。
- **实体感知协议迁移至 `entities` 与 `query` 通道精简**（破坏性变更，移除旧 `surroundings` 与 WS 实时 `query` RPC）：
  - `state_report.kind` 统一迁移为 `entities`（默认半径 16 格），普通 `periodic` 快照静默覆盖缓存（空列表清空、缺失可选字段不沿用旧值）不唤醒 LLM；
  - 清理底层 WS `query` / `query_result` 协议帧与 `query_compact`，`query_avatar_state` 收口为纯本地缓存摘要查询（`summary`，0 网络往返），同时 `WorldSnapshot.format_compact_summary()` 改为**全量输出背包非空槽位**（不再截断为 10 格）、补齐穿戴护甲装备及 `1.2.0-beta` `entities` 完整通道字段（`uuid`、`equipment`、`tangential_speed`/`vertical_speed`、`baby`/`tamed`/`target_uuid`、`size`、`dragon_phase`、`VEHICLE`、`AREA_EFFECT_CLOUD` 等），并统一受 `token_consumption.surroundings_max_entities`（1~64，默认 16）控制实体展示上限；
  - 同步更新 `system_prompt` 中 `entities` 字段语义说明与查询指引，避免与模组版本不一致。
- **任务运行态与完成回执协议（`runtime` + `task_finished` / `task_ack`，破坏性变更）**：
  - `runtime` 改为完整可覆盖快照（移除 `done`、`active_targets` 及 `start_time`/`end_time`/`timeout_ticks`，缺失 `cooldowns` 时清空；`target_uuid` 仅关联最新 `entities[].uuid`）；
  - `mc_action` 移除并拒绝 `start_time`/`end_time`/`timeout_ticks`（含 `0`），返回值新增 `request_id` 与 `dispatched_only: true`，明确区分已投递与执行成功；保留 `schedule` 与 `args.queue`/`args.preempt`/`duration_ticks`；
  - 协议新增 `s2c` 独立信封 `task_ack`，按假人与 `task_id` 跨重连去重（不依赖 32 条展示缓存）、同连接回执（含首次最多 4 次 ACK，写缓存失败不发 ACK）；支持 `request_id`/`task_index`/`message`/`reason`/`finish_cause`/`result` 与新终态集合（`completed`/`failed`/`rejected`/`cancelled`/`preempted`/`skipped`，移除通用 `timeout`）；仅首次收到且 `notify=true` 时唤醒模型，拒绝等终态默认静默记录。
- **第一人称视野、跟随暂停与新游戏事件适配（对齐模组 `1.2.0-beta`）**：
  - 新增第九类状态 `sight`（`眼前视野` 第一人称方块感知短句，空串清除缓存）；`chat`/`damage`/`death` 优先消费事件内联 `data.sight`，并自动避免在 `[当前游戏状态]` 重复注入；
  - `runtime.running` 支持展示 `suspended=true`（`已暂停`，攻击锁定目标期间暂停跟随、结束后自动恢复）；连接换代时自动清空旧世界状态与 `seq` 水位（保留跨重连 `task_ack` 去重记录）；
  - 新增 `inventory_changed`（玩家存取假人物品净变化，不二次改写背包缓存）、`nearby_player_death`（附近玩家死亡位置与死因）、`kill_player` 位置字段、`ore_spotted`（视野内矿石整条合并提醒）以及 `dimension_changed` / `structure_changed` / `environment_changed`（跨维度、进出结构与地表/洞穴环境变化）事件解析。
- **事件筛选与 `damage.nearby` 边界（破坏性变更）**：
  - 移除已下线的 `sight_player` 事件及 `trigger_on_sight_player` 配置项；
  - `damage.nearby` 仅用于当次受击提示，不再写回 `nearby_entities` 避免覆盖完整 `entities` 缓存。
- **可选监听路径 `ws_path`**（默认 `/`）：方便在外部反向代理下挂载子路径（如 `/angelavatar`）。
- **状态摘要实体上限可配置**：新增 `token_consumption.surroundings_max_entities`（1~64，默认 16）。
- **文档补充**：在 `README.md` 新增 Caddy / Nginx 反代模板与 Docker `127.0.0.1:6199:6199` 安全映射示例。

### 优化
- **统一事件类型抽象与注册中心（`core/event_registry.py`）**：将原先分散在 `context_builder`、`event_scheduler`、`instance_registry` 与 `envelope_handler` 的 14 类游戏事件元数据（规范名/别名、调度优先级、冷却策略、内联 `sight` 标记、`task_ack` 标记、发送者提取、快照钩子与格式化器）收口为单一事实源 `EventSpec` + `GAME_EVENT_REGISTRY`，未知事件自动走通用兜底。
- **系统提示词维护**：重整控制说明结构，对齐摘要中文标签与 `1.2.0-beta` 协议字段，并强化「回复要么全中文要么全英文，绝不混杂」规范——明确要求中文回答时将状态/视野中的英文方块、物品、生物、群系 ID 全部译为自然中文（仅玩家 ID 允许保留原文）。
- **独立配置页交互升级**：
  - 假人列表支持卡片式展开反向连接配置（拆分为服务地址、路径前缀、目标 `player_id` 与实时组装 URL 预览）及连接状态/占用/错误提示；
  - 在 `BOT_TO_MOD_WS` 与 `BOT_TO_MOD_WSS` 之间切换时自动切换 `ws://` ↔ `wss://` 前缀并保留已填字段；切回 `MOD_TO_BOT` 时保留已填配置不丢失；
  - 增加未保存修改提示、刷新/重置/删除确认框与保存防连点保护。

### 修复
- 修复开启隔离天使之心时仅剔除 `event.plugins_name` 未同步清理 `activated_handlers` 导致天使之心 `assistant_busy` 锁死 300 秒的问题。
- 修复私聊事件抬头缺少 `sender_id` 导致模型误用中文昵称填写 `say(target_player=...)` 的问题。
- 修复 B2M 模式下因留空 `server_token` 触发「配置不完整（`config_error`）」后，补全 Token 并保存配置仍残留旧报错状态的 Bug（现 `sync_bots` 会自动重新校验并清除已修复状态）。
- 修复首次进入独立配置页不自动扫描人格、以及手动新增/切换人格后保存导致重复生成或覆盖假人条目的 Bug（现每次进入页面自动扫描并追加新增人格的默认假人）。
- 修复独立配置页与后端 API 中 `enable_im_query` 默认值与 schema 不一致（静默开启）的问题。
- 修复多项表单数值校验漏洞、非 JSON 响应报错、确认框快捷键误触、IPv6 地址拼接及 SQLite 统计查询阻塞事件循环的问题。

---

## [1.0.6-beta] - 2026-12-09

### 修复
- 独立配置页移除误导性的 `astrbot_id`/背包绑定警告。
- 使用页面自绘确认框替代被 iframe sandbox 拦截的原生 `window.confirm`，并清理示例占位文本。

---

## [1.0.5-beta] - 2026-12-09

### 新增
- 支持 AstrBot `cron` / `future_task` 定时唤醒识别与虚拟平台注册，使假人可正常使用定时任务并在 `future_task` 调用期间保持一致的创建者身份以便删除自己创建的任务。

### 变更
- CI Release 流程改为发布正式 GitHub Release（非 prerelease），便于版本检测。

---

## [1.0.4-beta] - 2026-12-08

### 新增
- 适配模组 `v1.1.2-beta` 的 `task_finished` 任务结束事件格式化。

### 优化
- 大幅优化 Token 消耗与上下文体积：去重 `on_llm_request` 注入、精简 `query_avatar_state` 返回体（去除原版 `minecraft:` 前缀并限制实体数量）、上下文裁剪新增字符预算与思考内容压缩。
- `cross_platform.enable_im_query` 默认值改为关闭（`false`）。

---

## [1.0.3-beta] - 2026-12-07

### 新增
- 接入 GitHub Actions 自动发布工作流（推送 `v*` tag 自动跑测试并创建 Release）。
- 新增假人断连定时任务与事件队列清理机制、自主空闲巡检配置项及独立配置页 Token 统计监控。
