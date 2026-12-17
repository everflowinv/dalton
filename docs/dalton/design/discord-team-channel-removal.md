# Discord 团队频道移除与个人解绑联动设计（第 4 稿）

> **状态**：设计定稿 r4（2026-12-17）  
> **核心结论**：
> 1. **个人解绑联动（第 1 步独立合入）**：网页端 `DELETE /api/v1/dalton/channels/bindings/{platform}` 与机器人 `/unbind` 在飞书和 Discord 两个平台统一保留 `dalton_channel_user_settings.apps[platform].chats` 中的非私聊团队群/频道列表与共享表 `dalton_channel_chat_bindings`，仅清理个人身份、会话代数、线程监听与个人路由字段；同步撤除前端 618 线飞书与 Discord 共用的解绑拦截提示。
> 2. **职责收窄与权限边界（第 2 步独立合入）**：整表保存（`PUT /api/v1/dalton/channels/settings`、`PUT /api/v1/dalton/channels/internal/settings`、研究总监写 `.agents/user/channels/channels.json`）删掉某个 Discord 键时，直接跳过 `for app_key in GROUP_PLATFORMS` 共享同步循环（不放进 `changed_group_addrs`、不做群权限检查、不拿群锁与共享行锁），仅改操作者本人的 `apps.discord.chats`，不再删除 `dalton_channel_chat_bindings` 共享登记行，新增与修改保持现状。Discord 团队频道登记只能通过「设置 → 团队管理 → 团队渠道与运维 → Discord 频道」的单条 `remove` 动作移除；仅 `remove` 动作改用现有管理员网页会话 `AdminSessionUserId`（`src/dalton/deployment_credentials/auth.py:154`）并照旧保留管理员档位判断，其他动作（`add` / `rename` / 在线校验）维持现状不动，无个人设置行时版本基准沿用 `v1`。
> 3. **单条 `remove` 六步干净事务、统一群锁排序与防并发补回**：`remove` 先做无锁只读引用预检（命中引用或运维通知目标解密失败报「运维通知目标未能核对」均返回 HTTP 409）；零引用时开启干净新事务，按 `Level 1（按 user_id 升序锁持有人与操作者）-> Level 2 / 6（拿群锁与共享行锁）` 执行，持锁重读持有人名单（多出未锁新持有人返 409「频道刚被更新，请重试」）、无锁普通读复核引用后双处删除。报告保存 `sync_owner_group_chat_settings`、整表保存与单条 `remove` 统一调用同一个群锁排序辅助函数（先按平台在 `GROUP_PLATFORMS` 中的位置，再按 `chat_address` 升序），保证三者锁序完全一致、双向串行且零死锁。
> 4. **分离与插件化**：新建 `src/dalton/channels/discord/` 模块收拢雪花 ID 唯一校验、在线文字频道校验、四类生效引用扫描与单条团队频道增删改；上游文件零改动、零数据库迁移、零新增配置键。

---

## 1. 现状核查（双处登记、增删接口与个人解绑）

### 1.1 团队频道登记的两处存储与读取耦合

Discord 团队频道登记同时保存在以下两张表中（建表迁移见 `src/dalton/migrations/versions/d030_channel_gateway.py:68-89`）：

| 存储位置 | 表名与字段 | 键格式与内容 | 主要写入方 | 主要读取方 |
|---|---|---|---|---|
| **个人设置副本** | `dalton_channel_user_settings.apps -> 'discord' -> 'chats'`（`src/dalton/migrations/versions/d030_channel_gateway.py:68-74`） | JSONB 对象，键为 `discord:<channel_id>`（17–20 位雪花 ID），值为 `{"workspace_id": <uuid\|null>, "name": <str>}` | ① 管理员添加/重命名频道（`src/dalton/database/channel_gateway.py:8866-8983`）；② 整表保存 `PUT /settings` 与 `PUT /internal/settings`（`src/dalton/database/channel_gateway.py:9118-9152, 9518-9535`）；③ 自动任务群报告保存时同步给任务属主的 `sync_owner_group_chat_settings`（`src/dalton/services/report_delivery.py:667-750`） | ① 管理卡片列表渲染 `DaltonDiscordChannelsCard`（`web/src/pages/Settings/panels/dalton/DaltonDiscordChannelsCard.tsx:257-301`）；② 群投递鉴权 `_verify_group_target_deliverable`（`src/dalton/database/channel_gateway.py:2497-2516`）；③ 主动发送认领 `authorize_and_claim_delivery`（`src/dalton/database/channel_gateway.py:12700-12716`） |
| **共享登记表** | `dalton_channel_chat_bindings`（`src/dalton/migrations/versions/d030_channel_gateway.py:80-89`） | 主键 `(platform, chat_address)`，行值为 `('discord', 'discord:<channel_id>')`，存 `chat_name`、`workspace_id`、`bound_by_user_id`、`updated_at` | `update_user_channel_settings` 在个人副本变更时同步 `INSERT ... ON CONFLICT DO UPDATE` 或按条件 `DELETE`（`src/dalton/database/channel_gateway.py:9286-9514`） | ① 群报告授权列表 `list_authorized_group_bindings`（`src/dalton/services/report_delivery.py:587-635`）与测试发送（`src/dalton/notify/dispatch.py:3682-3695`）；② 运维通知候选列表 `list_ops_notify_target_candidates`（`src/dalton/ops_notify_targets.py:520-563`）；③ 内部状态查询 `get_channel_internal_state`（`src/dalton/database/channel_gateway.py:8220-8265`）；④ `_verify_group_target_deliverable` 与 `authorize_and_claim_delivery` 同时校验共享行与个人副本 |

> **与独立数据任务镜像的边界**：声明了 `discord_mirror` 的定时数据任务（如 ETF Discord 镜像，`plugins/dalton_data/data_jobs/manifest.yaml:570`、`plugins/dalton_data/data_jobs/builders.py:1008`、`src/dalton/database/data_task_notifications.py:191-217, 688-695, 796-804`）直接从工作区配置与运行期快照读取目标并做在线文字频道校验，独立于上述两处团队频道登记。

### 1.2 现行增删接口与调用权限

1. **单条管理接口 `POST /api/v1/dalton/channels/discord-channels`**：
   - **代码路径**：`src/dalton/app/channels_router.py:358-363, 2264-2299`（`DiscordChannelEntryRequest`、`web_mutate_discord_channel_endpoint`）→ `update_user_channel_settings(..., discord_channel_entry=...)`（`src/dalton/database/channel_gateway.py:8728-8749, 8816-8983`）；添加前前端调在线校验接口 `POST /api/v1/dalton/notify/discord-channels/verify`（`src/dalton/app/router.py:3974-4026`）。
   - **鉴权与版本基准**：两条路由现行采用 `CurrentUserId` + 管理员档位鉴权（`get_user_tier(user_id) == "admin"`，`src/dalton/app/channels_router.py:2270, 2275-2277`；`src/dalton/app/router.py:3939-3948, 3981, 3984`）；其中 `CurrentUserId` 同时接受内部服务令牌加 `X-User-Id`。单条请求体 `DiscordChannelEntryRequest.version` 已为必填非空字符串（`src/dalton/app/channels_router.py:361`、`src/dalton/database/channel_gateway.py:8836-8840, 8858-8865`）；当管理员尚无 `dalton_channel_user_settings` 行时，读取接口与单条写接口的版本基准统一为 `"v1"`（`src/dalton/database/channel_gateway.py:8213, 8805`、`web/src/pages/Settings/panels/dalton/DaltonDiscordChannelsCard.tsx:258`）。
   - **现存缺口**：
     - `action == "remove"` 在 `src/dalton/app/channels_router.py:2279-2286` 与 `src/dalton/database/channel_gateway.py:8820-8827` 直接返回 HTTP 400 `unsupported_action`。
     - `action == "rename"` 在 `src/dalton/database/channel_gateway.py:8948-8955` 要求操作者本人的 `apps.discord.chats` 中必有该键，另一位仅有共享表记录而无个人副本的管理员改名时会收到 HTTP 404；前端 `DaltonDiscordChannelsCard`（`web/src/pages/Settings/panels/dalton/DaltonDiscordChannelsCard.tsx:280-301`）也只遍历操作者本人的 `apps.discord.chats`。
2. **整表保存接口 `PUT /api/v1/dalton/channels/settings` 与 `PUT /api/v1/dalton/channels/internal/settings`**：
   - **代码路径**：Web 路由 `src/dalton/app/channels_router.py:2231-2261`（`web_put_channel_settings_endpoint`）与网关/研究总监内部路由 `src/dalton/app/channels_router.py:1578-1608`（`internal_settings_put_endpoint`，承接 `src/server/services/channel_settings.py:480-510` 编辑 `.agents/user/channels/channels.json` → `integrations/dalton-channel-gateway/src/agent-routes.ts:731-739` `PUT /agent/settings`）共用 `_update_user_channel_settings_once`（`src/dalton/database/channel_gateway.py:8752-9550`）。
   - **现存问题**：整表保存 `for app_key in GROUP_PLATFORMS`（`:9286`）把 Discord 的 `deleted_group_set` 放进 `changed_group_addrs`（`:9339-9344`）——既在 `:9348-9358` 对解绑后的成员因查无身份报 403 阻止其删除本人副本，又在 `:9383-9441` 调不完整的 `_find_discord_channel_references`（`:8560-8725`），并在 `:9442-9462` 留有「删掉最后一个副本时连带删除 `dalton_channel_chat_bindings` 共享行」的绕过路径。

### 1.3 个人解绑现行数据改动与误删分析

- **代码路径**：网页端 `DELETE /api/v1/dalton/channels/bindings/{platform}`（`src/dalton/app/channels_router.py:2301-2332` `web_delete_binding_endpoint`）与机器人私聊 `/unbind` 指令（`src/dalton/app/channels_router.py:1445-1485` `internal_bind_code_consume_endpoint`）对 `feishu` 和 `discord` 均调用 `consume_bind_code_or_unbind` → `_consume_bind_code_or_unbind_once`（`src/dalton/database/channel_gateway.py:4957-5093, 5352-5500`；同文件 `:4601-4649` 为重绑合并逻辑）。
- **现行事务改动与误删根因**：
  - 事务依次锁定本人 `dalton_channel_user_settings`（`:5377-5388`）、删除 `dalton_channel_identities`（`:5390-5398`）、**执行 `apps.pop(cleaned_platform, None)` 整块弹出 `apps[platform]`**（**`src/dalton/database/channel_gateway.py:5426-5441`**）、推进该平台全部 `dalton_channel_session_generations` 代数并清覆盖态（`:5400-5423, 5445-5472`）、关闭该平台活跃 `dalton_channel_thread_watches`（`:5475-5491`）。
  - **误删结论**：`apps.pop(cleaned_platform, None)` 会把本人 `apps[platform].chats` 中登记的飞书团队群（`feishu:oc_*`）和 Discord 团队频道（`discord:<id>`）副本一并清空，导致本人名下走 `report_profile`（如 Discord `text_targets`、飞书 `report_targets` / `text_targets`）的群报告在 `_verify_group_target_deliverable`（`src/dalton/database/channel_gateway.py:2514`）因缺个人副本而投递失败。618 线为此在 `web/src/pages/Settings/panels/dalton/DaltonChannelBindingsCard.tsx:38-51, 399-402, 472-507` 对飞书和 Discord 统一加了临时解绑阻断提示 `channelBindingsUnbindBlockedByGroups`。

---

## 2. 团队频道移除流程、生效引用检查与并发串行设计

### 2.1 入口收窄与单条 `remove` 网页会话鉴权

1. **整表保存删除 Discord 键直接跳过共享同步循环**：
   - 在 `src/dalton/database/channel_gateway.py:9286-9462` 的 `for app_key in GROUP_PLATFORMS` 循环里，**`app_key == "discord"` 的删除项（`deleted_group_set`）不再放进 `changed_group_addrs`**（即 Discord 的 `changed_group_addrs` 仅含 `routing_changed_set | name_changed_set`，`force_sync_discord_addrs` 随单条 `add` 分支迁走后不再出现在整表计算里，同时删除 `:9383-9441` 整表 Discord 引用检查分支，且 Discord 永远不会进入 `:9442-9462` 删共享行分支）。
   - **效果与原因**：通过 `PUT /api/v1/dalton/channels/settings`、`PUT /api/v1/dalton/channels/internal/settings` 或研究总监写 `.agents/user/channels/channels.json` 删掉某个 Discord 键时，仅更新操作者本人的 `dalton_channel_user_settings.apps.discord.chats`，**不做群权限检查（`_user_can_manage_or_view_group_chat`）、不拿群锁与共享行锁，也不删除 `dalton_channel_chat_bindings` 共享登记行**——确保成员在解绑 Discord 后，即便已无个人身份记录，仍可正常删除自己的个人副本而不被 403 拦截，同时彻底关闭绕过引用检查删除共享登记的唯一路径。
   - 整表保存对 Discord 键的**新增与修改（`routing_changed_set | name_changed_set`）保持现状**；飞书（`app_key == "feishu"`）既有的整表群同步与删除逻辑保持现状；整表接口不再返回 `channel_in_use` 409。
2. **团队登记唯一移除入口与管理员网页会话鉴权**：
   - Discord 团队频道共享登记只能通过设置卡片调用单条接口 `POST /api/v1/dalton/channels/discord-channels`（`action="remove"`，沿用 `DiscordChannelEntryRequest` 已必填的 `version`）移除。
   - **仅 `remove` 动作要求管理员网页会话**：在 `src/dalton/app/channels_router.py:2264-2299`（`web_mutate_discord_channel_endpoint`）中，`cleaned_action == "remove"` 分支改用现有的 `AdminSessionUserId`（`src/dalton/deployment_credentials/auth.py:83, 154` 底层依赖 `require_deployment_admin_session(request, credentials)`，参照同仓 `src/dalton/app/router.py:943-953, 977` 模式，从而只约束 `remove` 动作、不改动上游 `tests/unit/server/test_account_suspended_gate.py`），并**照旧保留 `get_user_tier(user_id) == "admin"` 管理员档位判断**。内部服务令牌加 `X-User-Id`、PAT / CLI / OAuth 令牌均返回 `403 session_auth_required`，杜绝服务调用以管理员身份删除团队共享登记。**只有 `remove` 这一个动作这样改，`add`、`rename` 与在线校验接口维持现状不动。**
   - 在设置地图 `plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md:57` 中写明完整路径：**「移除团队频道请在『设置 → 团队管理 → 团队渠道与运维 → Discord 频道』操作。」**

### 2.2 四类实际生效引用检查（复用真实投递与运行时判定规则）

单条 `remove` 的目标匹配统一调用 `parse_channel_target(raw)`（`src/dalton/channel_targets.py:134-160`）：解析结果满足 `parsed.platform == "discord" and parsed.kind == "group" and parsed.ident == channel_id` 即判定命中。**扫描严格限定在实际生效的运行期配置上**，已失效或运行时已忽略的残留字段一律跳过：

| 引用类别 | 查询表与生效范围 | 实际生效字段与复用入口 | 管理员可见的结构化引用项 |
|---|---|---|---|
| **1. 自动任务** | `automations`<br>`WHERE deleted_at IS NULL` | ① **报告配置 `metadata -> 'report_profile'`**：调用 `is_shared_company_agent(auto_row)`（`src/dalton/services/company_task_read.py:119`）区分任务范围——个人任务检查 `report_targets`、`text_targets`、`failure_targets`；**公司任务（`scope = 'company'`）在运行时卡片目标仅取 `notify_routes` 且忽略 `metadata.report_profile.report_targets`（`src/dalton/database/automation_reports.py:340-368, 410-411`），扫描公司任务时跳过 `report_profile.report_targets`**，仅检查仍生效的 `text_targets` / `failure_targets`；<br>② **任务行推送路由 `notify_routes`**：当 `notify_storage_mode = 'task_row'`（含全部公司任务，`src/dalton/database/company_automations.py:686-700`）时检查 `automations.notify_routes` 数组；<br>③ **执行器投递 `delivery_config -> 'methods'`**：直接调用从 `I-8` `register_automation_run`（`src/dalton/database/channel_gateway.py:19271-19290`）抽出的共用单条解析函数 `resolve_automation_delivery_entry(entry_str, apps_cfg=owner_apps, delivery_workspace_id=eff_ws_id)`，其中 `eff_ws_id` 严格按执行器 `AutomationExecutor` 规则（`src/server/services/automation_executor.py:176-183`、`src/dalton/automations/capacity_retry.py:453-466`）通过 `turn_route(owner_uid, ws_row)`（`src/server/services/turn_runtime.py:95-108`，仅 `route.role == "analyst"` 时传 `route.workspace_id`，否则传 `None`）求得，零手写 Home 判断（同一 `automation_id` 去重合并） | 公司任务：`{"kind": "company_automation", "name": auto_name, "automation_id": auto_id}`<br>个人/跟踪任务：`{"kind": "personal_automation", "name": auto_name, "owner": owner_label, "automation_id": auto_id}` |
| **2. 定时数据任务** | `dalton_data_task_defs`<br>`WHERE deleted_at IS NULL` | ① `notify_storage_mode = 'task_row'` 时检查 `dalton_data_task_defs.notify_routes`（`src/dalton/database/company_data_tasks.py:220, 238-239`、`src/dalton/database/data_task_notifications.py:657-669`）；<br>② 仅当某活跃数据任务仍处于 `notify_storage_mode = 'legacy'` 时，才检查首位管理员 `user_preferences.model_preference -> 'dalton_notify_routes'` 下的 `"data:<job_key>"`（`src/dalton/autonomy/system_jobs.py:1219-1260`）；已切到 `task_row` 的任务忽略 `user_preferences` 中可能残留的旧 `"data:<job_key>"` | `{"kind": "data_task", "name": task_title, "job_key": job_key}` |
| **3. 个人推送路由** | ① `user_preferences`（关联 `users`）；<br>② `dalton_channel_user_settings`（全表扫描 `apps -> 'discord'`，关联 `users` 与 `workspaces`） | ① `user_preferences.model_preference -> 'dalton_notify_routes'`：跳过 `data:*`（已归入第 2 类按 `legacy` 生效性处理）；对 `automation:<uuid>` 键仅在对应任务满足 `deleted_at IS NULL AND notify_storage_mode <> 'task_row'`（运行期实际读取个人偏好的任务，`src/dalton/notify/dispatch.py:2849-2912`）时计入并解析任务名；其余分类/自定义路由键正常计入；<br>② 全员 `apps -> 'discord'` 下的 `preferred` 与 `automation_output`（解析 `workspaces.name`）；<br>③ **主动发送名单 `agent_messages.allowed` 直接复用运行时函数 `is_proactive_target_allowed_in_settings(row["apps"], "discord", f"discord:{channel_id}")[0]`（`src/dalton/database/channel_gateway.py:907-935`）**：仅当 `agent_messages.enabled` 为真且目标在 `allowed` 名单中时才算生效引用，不另写判断 | ① `{"kind": "personal_notify_route", "owner": owner_label, "route": route_label}`<br>② `{"kind": "personal_preferred", "owner": owner_label}`<br>③ `{"kind": "workspace_output", "owner": owner_label, "workspace": ws_label}`<br>④ `{"kind": "agent_messages_allowed", "owner": owner_label}` |
| **4. 运维通知目标** | `deployment_settings`<br>`WHERE name = 'DALTON_OPS_NOTIFY_TARGETS'` | 调用 `read_ops_notify_targets(conn=conn, raise_on_decrypt_error=True)`（`src/dalton/ops_notify_targets.py:221-330`）：<br>① 解密成功且 `f"discord:channel:{channel_id}" in snapshot.targets` 时记为 `ops_notify_target`；<br>② **捕获 `OpsNotifyTargetsReadError`（缺加密密钥、密文解密失败或载荷损坏，`src/dalton/ops_notify_targets.py:54-56, 250-310`）时，绝不抛出 500**：记入 `{"kind": "ops_notify_unverified"}` 并以 **HTTP 409** 返回，响应 `message` 明确写明「运维通知目标未能核对」 | 命中：`{"kind": "ops_notify_target"}`<br>未能解密核对：`{"kind": "ops_notify_unverified"}` |

- **命中引用时的策略（二选一结论）**：选择 **「列出引用方，返回 HTTP 409 `channel_in_use` 阻断移除，让管理员先改引用」**。
  - **理由**：公司任务、数据任务与运维通知目标直接关系生产报告与告警投递，顺手清空会导致任务因空路由静默跳过投递（`src/dalton/notify/dispatch.py:2869-2870`），个人 `dalton_notify_routes[key]` 变为空数组 `[]` 还会切断本人私信回退（`src/dalton/llm/model_prefs.py:181-184`），且跨 5 套表与审计机制联动改写耦合过高；409 列出具体引用方由管理员指定新目标最为稳妥直观。

### 2.3 单条 `remove` 六步干净事务、统一群锁排序与防并发补回

1. **统一群锁排序辅助函数（消除报告保存与整表保存跨平台死锁）**：
   - `GROUP_PLATFORMS` 定义为 `("feishu", "discord")`（`src/dalton/database/channel_gateway.py:86`），整表保存循环 `for app_key in GROUP_PLATFORMS:`（`:9286`）使飞书排在 Discord 前面；若报告保存按 `(platform, chat_address)` 字典序排序，Discord 会排在飞书前面，两条同时触达飞书群与 Discord 频道的并发事务会反向加群锁形成死锁。
   - **唯一排序入口**：在 `src/dalton/database/channel_gateway.py`（紧邻 `GROUP_PLATFORMS` `:86` 与 `_acquire_group_chat_lock` `:1041-1052`）新增共用辅助函数 `sort_group_chat_lock_keys(keys)`，排序键固定为 `(GROUP_PLATFORMS.index(plat) if plat in GROUP_PLATFORMS else len(GROUP_PLATFORMS), plat, chat_address)`——**先按平台在 `GROUP_PLATFORMS` 中的位置排序，再按 `chat_address` 升序排序**，并同步更新 `src/dalton/database/channel_gateway.py:11` 锁序注释。
   - **三处统一调用**：**报告保存 `sync_owner_group_chat_settings`（`src/dalton/services/report_delivery.py:667-750`）、整表保存 `_update_user_channel_settings_once`（`src/dalton/database/channel_gateway.py:9286-9371`，统一先按该辅助函数排好全部待同步的 `(platform, chat_address)` 拿完 Level 2 群锁再拿 Level 6 共享行锁）与单条 `remove`（`src/dalton/channels/discord/team_channels.py`）全部调用这同一个辅助函数，不各写一份**。
2. **单条 `remove` 固定六步流程（独立干净事务，锁序 `Level 1 -> Level 2 -> Level 6`）**：
   1. **无锁只读预检引用**：不加任何锁，先只读扫描 §2.2 四类引用；若存在生效引用或运维通知目标未能核对，直接返回 HTTP 409 `channel_in_use`（携带 `references` 清单），不改任何数据。
   2. **开启干净新事务，锁 Level 1 个人设置行**：查询当前 `dalton_channel_user_settings` 中 `apps -> 'discord' -> 'chats'` 含有 `chat_addr`（`discord:<channel_id>`）的持有人名单，并入当前操作者 `user_id`，调用 `_lock_user_settings_rows_in_tx(cur, target_uids)`（`src/dalton/database/channel_gateway.py:814-830`）按 `user_id` 升序加咨询锁与 `FOR UPDATE` 行锁（Level 1，见 `src/dalton/database/channel_gateway.py:7-19`）；校验操作者传入的 `version`（**操作者没有 `dalton_channel_user_settings` 行时，版本基准沿用现有的 `"v1"`，`src/dalton/database/channel_gateway.py:8805`**；失配返回 HTTP 409 `version_conflict`）。
   3. **按统一辅助函数拿 Level 2 群锁与 Level 6 共享行锁**：经 `sort_group_chat_lock_keys([("discord", chat_addr)])` 调用 `_acquire_group_chat_lock(cur, "discord", chat_addr)`（Level 2，`src/dalton/database/channel_gateway.py:1041-1052`），并执行 `SELECT workspace_id, chat_name FROM dalton_channel_chat_bindings WHERE platform = 'discord' AND chat_address = %s FOR UPDATE`（Level 6）；若共享行与已锁个人设置行中均不存在该频道，返回 HTTP 404 `not_found`。
   4. **持锁重读持有人名单**：在持有群锁与共享行锁后，重新查询一次 `dalton_channel_user_settings` 中持有 `chat_addr` 的用户集合；若多出了未在第 2 步锁住的新持有人（预检到拿共享行锁间隙，并发 `add` 或报告保存刚写入了个人副本），立即回滚并返回 **HTTP 409**（`code="channel_concurrent_update"`，文案「频道刚被更新，请重试」），不做自动重试。
   5. **持锁无锁读复核引用**：用不加锁的普通 `SELECT` 复核一次 §2.2 四类引用（不对 `automations`、`dalton_data_task_defs`、`user_preferences`、`deployment_settings` 加 `FOR UPDATE`）；命中引用或运维通知目标未能核对时回滚并返回 HTTP 409 `channel_in_use`。
   6. **删除个人副本与共享行**：在同一事务内删去所有已锁持有人 `dalton_channel_user_settings` 行中的 `apps.discord.chats[chat_addr]`（仅实际持有该键并被修改的行调用 `bump_version_str` 递增 `version`；操作者无个人设置行时保持不插空行，响应返回 `version: "v1"`），并执行 `DELETE FROM dalton_channel_chat_bindings WHERE platform = 'discord' AND chat_address = %s`。
3. **三路径锁序一致与防并发补回保证**：
   - **锁序一致**：单条 `remove`、报告保存 `sync_report_delivery_routes_in_tx` → `sync_owner_group_chat_settings`（`src/dalton/services/report_delivery.py:667-750, 3099-3142`）与整表保存 `_update_user_channel_settings_once` 三者均从尚未持有任何渠道锁的干净事务起点出发——先按 `user_id` 升序拿 Level 1（`dalton_user_settings:<uid>` 咨询锁 + `dalton_channel_user_settings FOR UPDATE`），再统一按 `sort_group_chat_lock_keys`（先 `GROUP_PLATFORMS` 位次、再 `chat_address` 升序）依次拿完 Level 2 群锁（`_acquire_group_chat_lock`）与 Level 6 共享行锁（`dalton_channel_chat_bindings FOR UPDATE`），三者锁序完全一致、严格单向递增，绝无死锁。
   - **防并发补回双向串行**：
     - **若 `remove` 先拿到共享行锁**：`remove` 删掉个人副本与共享行并提交；随后 `sync_owner_group_chat_settings` 拿到共享行锁发现共享行已不存在，立即抛出 `ReportDeliveryError("该频道或群已移除，请刷新目标列表后重新选择。", code="conflict")`（由 `src/server/app/automations.py:136-161` 的 `_report_delivery_http_error` 在 `:156-157` 映射为 HTTP 409），外层报告保存事务整体回滚，不会补回个人副本。
     - **若报告保存先拿到共享行锁**：报告保存确认共享行存在、写完个人副本与报告路由后提交；随后 `remove` 拿到共享行锁——若 `owner_user_id` 原本不在第 2 步锁集合中，第 4 步重读持有人名单立即返回 409「频道刚被更新，请重试」；若 `owner_user_id` 原本已在第 2 步锁集合中，报告保存先于 `remove` 第 2 步完成并在第 5 步被 `READ COMMITTED` 最新快照复核检出新引用返回 409 `channel_in_use`。
4. **重命名不套全员锁（以共享表 `chat_name` 为权威名称）**：
   - `POST /api/v1/dalton/channels/discord-channels`（`action="rename"`）同样从干净事务开始，仅锁操作者本人的 `dalton_channel_user_settings`（Level 1，校验本人 `version`，无行时基准为 `"v1"`，`src/dalton/database/channel_gateway.py:8805`）→ `_acquire_group_chat_lock`（Level 2）→ `dalton_channel_chat_bindings FOR UPDATE`（Level 6）。
   - 只要共享表 `dalton_channel_chat_bindings` 或操作者本人 `apps.discord.chats` 之一存在该频道即允许改名（两者皆无才返回 404），修复无个人副本管理员改名报 404 的问题。
   - 更新 `dalton_channel_chat_bindings.chat_name = cleaned_name`；仅当操作者本人的 `apps.discord.chats` 已含该键时同步更新本人副本 `name` 并递增本人 `version`。后端投递与列表读取（`src/dalton/database/channel_gateway.py:2531-2535`、`src/dalton/services/report_delivery.py:627`、`integrations/dalton-channel-gateway/src/agent-routes.ts:716`）已优先取 `chat_bindings.chat_name`，前端 `web/src/pages/Settings/panels/dalton/DaltonDiscordChannelsCard.tsx:298` 同步改为 `bindingName || cfgName`。

---

## 3. 个人解绑联动设计（飞书与 Discord 双平台保留团队群列表）

### 3.1 保留与清理的数据边界

网页端 `DELETE /api/v1/dalton/channels/bindings/{platform}`（`src/dalton/app/channels_router.py:2301-2332`）与机器人 `/unbind`（`src/dalton/app/channels_router.py:1445-1485`）在 `_consume_bind_code_or_unbind_once`（`src/dalton/database/channel_gateway.py:5352-5500`）中对 **`feishu` 与 `discord` 两个平台**执行相同的解耦策略（`weixin` 仅支持私聊且走 `wx_db.unbind_weixin_account`，保持现状）：

| 数据表 / 字段 | 个人解绑时的动作 | 运行期真实投递效果 |
|---|---|---|
| `dalton_channel_chat_bindings` | **原样保留** | 团队共享飞书群与 Discord 频道登记完整保留 |
| `dalton_channel_user_settings.apps[platform].chats` 中的**非私聊条目** | **原样保留** | 保留所有满足 `not _is_dm_address(platform, addr)` 的团队群/频道条目（`feishu:oc_*`、`discord:<channel_id>` 及其 `workspace_id`、`name`）：走 `metadata.report_profile`（Discord 群报告走 `text_targets`，飞书群报告走 `report_targets` / `text_targets`）的群报告由机器人经 `_verify_group_target_deliverable`（`src/dalton/database/automation_reports.py:1654-1666, 2470, 3852, 4222`、`src/dalton/database/channel_gateway.py:2467-2536`）校验共享行与个人副本均在，**继续投递成功** |
| `dalton_channel_user_settings.apps[platform]` 的**个人路由字段**与私聊 `chats` 条目 | **清空重置** | 若存在保留的非私聊 `chats` 条目，写为 `{"preferred": None, "chats": kept_group_chats, "automation_output": {}, "agent_messages": {"enabled": False, "allowed": []}}` 并递增 `version`；若非私聊 `chats` 为空，执行 `apps.pop(platform, None)` 并递增 `version` |
| `dalton_channel_identities` | **删除 `(user_id, platform)` 行** | ① 依赖 `automations.delivery_config.methods` 的定时投递在 `I-8` `register_automation_run`（`src/dalton/database/channel_gateway.py:19291-19302`）注册时因无绑定身份被**直接拒绝（`ok=False`）**；<br>② 对原团队频道发起显式目标的主动发送（`I-6` `authorize_and_claim_delivery`，`src/dalton/database/channel_gateway.py:12218-12224, 12648-12654`）在身份检查处返回 **`code="not_linked"`** |
| `dalton_channel_session_generations` | **推进代数并清覆盖态** | 补齐 `dm:<platform_user_id>` 后将该用户在该平台全部 `scope_key` 的 `generation + 1`，清空工作区/Bot 覆盖与挂起中断 |
| `dalton_channel_thread_watches` | **关闭活跃监听** | 该用户在该平台全部 `watch_active = TRUE` 记录置为 `FALSE` |

后续重新绑定时，`_bind_identity_in_tx` 以 `same_account=False` 调用 `_ensure_platform_default_settings`（`src/dalton/database/channel_gateway.py:4601-4649, 4684-4694`），自动将个人默认路由（`preferred: "<platform>:@me"`、`agent_messages` 默认白名单）与保留的团队群 `chats` 合并，同步更新 `:4630` 注释。

### 3.2 撤除前端 618 线双平台临时解绑拦截

- 在 `web/src/pages/Settings/panels/dalton/DaltonChannelBindingsCard.tsx` 中删除飞书与 Discord 共用的 `hasRegisteredGroupChats`（`:38-51`）、`hasTeamChats`（`:399-402`）、`!hasTeamChats` 条件（`:472`）及 `dalton-channel-unbind-blocked-${platform}` 提示节点（`:497-507`），所有 `linked === true` 的飞书或 Discord 账号均直接展示 `DaltonActionConfirmButton` 解除绑定。
- 删除已零调用的语言键 `channelBindingsUnbindBlockedByGroups`（`web/src/locales/settings/zh-CN.json:1236`、`web/src/locales/settings/en-US.json:1137`）。

---

## 4. 界面与中英文案设计

### 4.1 控件复用、合并列表徽章保留与多管理员无副本交互

1. **入口、合并列表与保留 `missingBindingBadge`**：保持在「设置 → 团队管理 → 团队渠道与运维 → Discord 频道」（`web/src/pages/Settings/panels/dalton/DaltonDiscordChannelsCard.tsx`，位于按需懒加载的 `Settings` 路由块 `web/src/components/Main/Main.tsx:45-47`）。列表合并 `bindingsQuery.data.chat_bindings`（`platform === 'discord'` 且匹配规范 `discord:<17-20位数字>`）与当前管理员本人的 `settings.apps.discord.chats`（版本基准 `rawSettings?.version ?? 'v1'`，`web/src/pages/Settings/panels/dalton/DaltonDiscordChannelsCard.tsx:258`），显示名称取 `bindingName || cfgName`：
   - 共享表存在记录的条目 `hasSharedBinding = true`，展示 `registeredBadge`，无个人副本的管理员 B 登录时同样完整看到全部团队频道并执行测试、改名与移除；
   - 仅存在于当前操作者个人副本 `rawChats` 而共享表缺失的条目 `hasSharedBinding = false`，**原样保留现有的 `missingBindingBadge` 警示徽章与测试按钮禁用态**（`web/src/pages/Settings/panels/dalton/DaltonDiscordChannelsCard.tsx:604, 632-644`），并允许通过单条 `remove` 清理该残留个人副本。
2. **移除按钮与确认弹窗**：在每行 `DaltonItemRow` 的 `trailing` 操作区（`web/src/pages/Settings/panels/dalton/DaltonDiscordChannelsCard.tsx:598-645`）复用 **`DaltonActionConfirmButton`**（`web/src/components/dalton/primitives/DaltonActionConfirmButton.tsx`，底层为上游 `ConfirmDialog` `web/src/components/ui/confirm-dialog.tsx`，补可选 `ariaLabel?: string` 属性透传给 `Button`），配置 `variant="ghost"`、`tone="danger"`、`size="sm"`、`icon={<Trash2 className="h-3.5 w-3.5" />}`、`className="h-8 gap-1 text-xs tap-target"`、`testId="dalton-discord-channel-remove-${item.channelId}"`。
2a. **免登录模式下不显示移除按钮**：`remove` 要求管理员网页会话，`oss` 免登录模式下会固定返回 `403 login_mode_required`。卡片复用现有调用者身份状态（`web/src/hooks/useCallerIdentity.ts`）判断登录模式，免登录时不渲染移除按钮，改用现有的登录模式提示说明「移除团队频道需要管理员登录」。Everflow 生产始终是登录模式，不受影响。
3. **行内冲突与引用警示**：收到 HTTP 409 `channel_in_use`（含 `ops_notify_unverified`）时，在对应频道 `DaltonItemRow` 子区域渲染 **`DaltonInlineNotice`**（`tone="warning"`，`testId="dalton-discord-channel-in-use-${item.channelId}"`），按 `kind` 本地化展示引用方或「运维通知目标未能核对」提示；收到 409 `channel_concurrent_update` 时刷新列表并提示「频道刚被更新，请重试」；收到 409 `version_conflict` 时沿用既有卡片级版本冲突提示；收到 404 `not_found` 时刷新列表并提示频道已移除。

### 4.2 中英文案原文（写入延迟加载命名空间 `web/src/locales/settings/{zh-CN,en-US}.json`）

确认文案严格按「移除团队频道登记」的实际作用表述（独立从工作区配置读取目标的 ETF Discord 镜像等任务按各自配置运行，不在确认文案中夸大为停止一切自动任务发送）：

| 键名（`settings:dalton.<key>`） | 中文原文（`web/src/locales/settings/zh-CN.json`） | 英文原文（`web/src/locales/settings/en-US.json`） |
|---|---|---|
| `discordChannelsRemoveButton` | `移除` | `Remove` |
| `discordChannelsRemoving` | `移除中…` | `Removing…` |
| `discordChannelsRemoveAria` | `移除 {{name}}` | `Remove {{name}}` |
| `discordChannelsRemoveTitle` | `移除 Discord 团队频道` | `Remove Discord team channel` |
| `discordChannelsRemoveConfirm` | `确认移除「{{name}}」（频道 ID：{{channelId}}）的团队频道登记吗？移除后该频道将从团队可选频道列表中移除，依赖团队频道登记的群报告与群聊路由将无法再向该频道投递。` | `Remove the team channel registration for "{{name}}" (Channel ID: {{channelId}})? It will be removed from team channel pickers, and group reports or chat routes that rely on team registration will no longer deliver to it.` |
| `discordChannelsRemoveSuccess` | `已移除 Discord 团队频道「{{name}}」。` | `Removed Discord team channel "{{name}}".` |
| `discordChannelsNotFound` | `该 Discord 频道登记已移除，列表已刷新。` | `This Discord channel registration was already removed. The list has been refreshed.` |
| `discordChannelsConcurrentUpdate` | `频道刚被更新，请重试。` | `This channel was just updated. Please retry.` |
| `discordChannelsInUseIntro` | `该频道仍被以下生效配置引用（或存在未能核对的配置），请先处理后再移除：` | `This channel is still referenced by active settings (or has targets that could not be verified). Resolve them before removing:` |
| `discordChannelsRefCompanyAutomation` | `公司自动任务：{{name}}` | `Company automation: {{name}}` |
| `discordChannelsRefPersonalAutomation` | `自动任务：{{name}}（{{owner}}）` | `Automation: {{name}} ({{owner}})` |
| `discordChannelsRefDataTask` | `定时数据任务：{{name}}` | `Scheduled data task: {{name}}` |
| `discordChannelsRefPersonalNotifyRoute` | `个人推送路由：{{owner}}（{{route}}）` | `Personal notification route: {{owner}} ({{route}})` |
| `discordChannelsRefPersonalPreferred` | `个人默认 Discord 目标：{{owner}}` | `Personal default Discord target: {{owner}}` |
| `discordChannelsRefWorkspaceOutput` | `工作区默认输出：{{workspace}}（{{owner}}）` | `Workspace default output: {{workspace}} ({{owner}})` |
| `discordChannelsRefAgentMessagesAllowed` | `允许主动发送名单：{{owner}}` | `Proactive message allowlist: {{owner}}` |
| `discordChannelsRefOpsNotifyTarget` | `全局运维通知目标` | `Global ops notification targets` |
| `discordChannelsRefOpsNotifyUnverified` | `运维通知目标未能核对（请检查部署加密密钥状态后重试）` | `Global ops notification targets could not be verified (check the deployment encryption key and retry)` |

---

## 5. 分离原则与插件化边界

1. **新建独立 Discord 渠道模块 `src/dalton/channels/discord/`**（与 `src/dalton/channels/feishu/` 对称）：
   - `src/dalton/channels/discord/__init__.py` 与 `src/dalton/channels/discord/team_channels.py` 收拢全部 Discord 团队频道专属逻辑：
     - **单一雪花 ID 与在线文字频道校验入口**：将 `is_valid_discord_channel_snowflake`、`discord_channel_is_guild_text`、`_fetch_discord_channel_sync`、`lookup_discord_guild_text_channel`、`verify_discord_channel_is_guild_text` 从 `src/dalton/database/data_task_notifications.py:64-75, 124-189` 迁入，同时删除 `src/dalton/database/channel_gateway.py:8548-8558` 的重复函数 `_is_valid_discord_channel_id`。
     - **四类实际生效引用扫描入口**：`find_discord_team_channel_references(...)`（替代并删除 `src/dalton/database/channel_gateway.py:8560-8725` 的 `_find_discord_channel_references`），内部直接复用 `parse_channel_target`、`read_ops_notify_targets`、`is_shared_company_agent`、`turn_route`、`channel_gateway.resolve_automation_delivery_entry` 与 `channel_gateway.is_proactive_target_allowed_in_settings`。
     - **单条团队频道变更干净事务入口**：`mutate_discord_team_channel(...)` 独立承载单条 `add` / `rename` / `remove` 干净事务（调用 `channel_gateway.sort_group_chat_lock_keys` 统一群锁顺序），`channels_router.py` 直接调用，不再塞入整表 `_update_user_channel_settings_once` 分支。
2. **能力开关与上游零改动**：
   - 仅依赖既有 `CapabilityId.CHANNEL_GATEWAY` 与 `CapabilityId.CHANNEL_DISCORD`（前端 `useCapabilities()`），零形态判断、零写死任务名或频道 ID。
   - 对照 `scripts/dalton/dalton_paths.txt` 与 `scripts/dalton/check_hooks.sh:72-149`，涉及文件全部位于 Dalton 自有路径及豁免语言文件内，**上游文件零改动**。

---

## 6. 实施拆分（两步均可独立合并）

### 第 1 步：个人解绑保留团队群 / 频道登记并撤除 618 线拦截提示

- **改动文件**：
  - `src/dalton/database/channel_gateway.py`（修改 `_consume_bind_code_or_unbind_once` `:5425-5441` 与 `:4624-4635` 注释：飞书和 Discord 网页解绑及机器人 `/unbind` 均保留 `apps[platform].chats` 非私聊条目，仅重置个人路由字段）
  - `web/src/pages/Settings/panels/dalton/DaltonChannelBindingsCard.tsx`（删除 `hasRegisteredGroupChats` `:38-51`、`hasTeamChats` `:399-402`、`!hasTeamChats` `:472` 与阻断提示 `:497-507`）
  - `web/src/locales/settings/zh-CN.json`（删除 `:1236` `channelBindingsUnbindBlockedByGroups`）
  - `web/src/locales/settings/en-US.json`（删除 `:1137` `channelBindingsUnbindBlockedByGroups`）
  - `integrations/dalton-channel-gateway/PROTOCOL.md`（更新 `:83` `I-2 consumeBindCode` 中 `unbind` 保留非私聊团队群列表的说明）
  - `plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md`（更新 `:56` 个人渠道解绑说明，并同步组装快照 `tests/unit/dalton/snapshots/everflow/app_env_dalton/langalpha_doc_assembled.txt`、`tests/unit/dalton/snapshots/everflow/app_env_empty/langalpha_doc_assembled.txt`）
  - 测试文件：`tests/unit/dalton/test_channel_gateway.py`、`tests/integration/dalton/test_channel_gateway_db.py`、`web/src/pages/Settings/panels/dalton/__tests__/DaltonChannelBindingsCard.test.tsx`
- **测试点与真实投递路径验证**：
  1. **网页解绑与机器人 `/unbind` 双入口双平台**：在飞书和 Discord 各自绑定个人账号并登记团队群/频道后，分别走 `DELETE /api/v1/dalton/channels/bindings/{platform}` 与 `POST /api/v1/dalton/channels/internal/bind-code/consume`（`action="unbind"`），断言 `dalton_channel_identities` 已删、`session_generations` 递增、`thread_watches` 关闭、`preferred`/`automation_output`/`agent_messages` 已重置，同时 `apps[platform].chats` 非私聊条目与 `dalton_channel_chat_bindings` 原样保留，重绑后正常恢复默认个人路由并保留团队群。
  2. **真实投递路径 ①（`delivery_config.methods` 在 `I-8` 拒绝）**：解绑 Discord 后，携带 `entries=["discord"]` 或 `entries=["discord:<channel_id>"]` 调用 `POST /api/v1/dalton/channels/internal/automation-runs`（`I-8` `register_automation_run`），断言返回 `targets[0]["ok"] is False`（未连接 Discord 账号）。
  3. **真实投递路径 ②（走 `text_targets` 的群报告继续投递成功）**：解绑后，任务属主名下配置了该 Discord 团队频道的 `report_profile.text_targets` 群报告（及飞书团队群报告）走真实报告投递鉴权与机器人发送链路（`src/dalton/database/automation_reports.py:1654-1666, 2470, 4222` → `_verify_group_target_deliverable`），断言授权通过并投递成功。
  4. **真实投递路径 ③（显式目标主动发送返回 `not_linked`）**：解绑后，调用 `POST /api/v1/dalton/channels/internal/deliveries/authorize-and-claim`（`I-6` `kind="agent_send"`, `target="discord:<channel_id>"`），断言返回 `claim_status="denied"`, `code="not_linked"`。
  5. **前端解绑交互**：`DaltonChannelBindingsCard.test.tsx` 验证飞书与 Discord 存在团队群/频道时均正常显示「解除绑定」按钮，确认后调用 `DELETE /bindings/{platform}` 并刷新缓存。
- **手工验收方法**：
  1. 登录已登记飞书团队群与 Discord 团队频道的账号，打开「设置 → 消息与渠道 → 飞书与 Discord 账号绑定」，确认两个平台均正常显示「解除绑定」按钮；执行网页解绑（及在另一测试号私聊机器人发送 `/unbind`），核实 `GET /api/v1/dalton/channels/bindings` 中 `linked: false` 且团队群/频道列表完好保留。
  2. 触发该用户名下一条通过 `report_profile.text_targets` 发往该 Discord 团队频道的定时群报告，确认机器人正常送达频道；再触发一条依赖 `delivery_config.methods: ["discord"]` 的普通定时任务，确认 `I-8` 注册拒绝投递。

### 第 2 步：Discord 团队频道移除后端、整表职责收窄、设置卡片与中英文案

- **改动文件**：
  - 新增 `src/dalton/channels/discord/__init__.py`、`src/dalton/channels/discord/team_channels.py`
  - `src/dalton/database/channel_gateway.py`（新增共用群锁排序辅助函数 `sort_group_chat_lock_keys` 并更新 `:11` 注释；抽出 `resolve_automation_delivery_entry` 供 `I-8` `:19271-19290` 与引用扫描共用；删除内联 Discord 函数 `:8548-8725` 与单条分支 `:8816-8983`；在整表保存 `:9286-9462` 中，Discord 的 `deleted_group_set` 不再放进 `changed_group_addrs`、跳过共享同步循环且删去 `:9383-9441`，新增与修改保持现状，共享锁排序统一改调 `sort_group_chat_lock_keys`）
  - `src/dalton/services/report_delivery.py`（`sync_owner_group_chat_settings` `:667-750` 写个人副本前调用 `sort_group_chat_lock_keys` 按 `Level 1 -> Level 2 -> Level 6` 锁住 `dalton_channel_chat_bindings` 行并复核存在性，已移除时抛 `ReportDeliveryError(..., code="conflict")`，由 `src/server/app/automations.py:136-161` `_report_delivery_http_error` 映射为 HTTP 409 并回滚）
  - `src/dalton/database/data_task_notifications.py`（迁出 `:64-75, 124-189` Discord 校验函数，`:797` 改从 `src.dalton.channels.discord` 导入）
  - `src/dalton/app/channels_router.py`（`:2264-2299` 仅在 `cleaned_action == "remove"` 分支改用现有 `AdminSessionUserId` 底层依赖 `require_deployment_admin_session`（`src/dalton/deployment_credentials/auth.py:83, 154`）并照旧保留 `get_user_tier == "admin"` 档位判断，移除 `src/dalton/app/channels_router.py:2279-2286` 的 400 拦截并改调 `mutate_discord_team_channel`；`add` / `rename` 保持原样不动）
  - `src/dalton/app/router.py`（`:3985-3994` 维持 `_require_notify_tier_admin` 档位鉴权，改从 `src.dalton.channels.discord` 导入雪花 ID 与频道查询函数）
  - `src/dalton/settings_registry.yaml`（更新 `:1374-1380` `channels.discord.channels` 的双处存储与单条 `add` / `rename` / `remove` 说明）
  - `integrations/dalton-channel-gateway/PROTOCOL.md`（更新 `:86, 128, 151`：去掉 `I-5` 与 `PUT /agent/settings` 的 `channel_in_use` 错误码，将 `:151` 旧文 `DELETE /discord-channels` 更正为 `POST /api/v1/dalton/channels/discord-channels` `action="remove"` 及其 `channel_in_use` / `channel_concurrent_update` 409 契约）
  - `plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md`（在 `:57` 补充写明「移除团队频道请在『设置 → 团队管理 → 团队渠道与运维 → Discord 频道』操作」，并同步组装快照文件）
  - `web/src/components/dalton/primitives/DaltonActionConfirmButton.tsx`（增加可选 `ariaLabel?: string`）
  - `web/src/pages/Settings/utils/daltonApi.ts`（`DaltonDiscordChannelEntryRequest.action` 扩展 `'remove'`，新增 `DaltonDiscordChannelReference` 类型）
  - `web/src/pages/Settings/panels/dalton/DaltonDiscordChannelsCard.tsx`（合并 `chat_bindings` 与 `rawChats`、名称取 `bindingName || cfgName`、保留 `missingBindingBadge` `:632-644`；接入 `DaltonActionConfirmButton` 移除确认与行内 409 `DaltonInlineNotice` 引用清单）
  - `web/src/locales/settings/zh-CN.json`、`web/src/locales/settings/en-US.json`（新增 §4.2 的 18 条中英文案）
  - 测试文件：`tests/unit/dalton/test_channel_gateway.py`、`tests/unit/dalton/test_notify_chat_routes.py`、`tests/unit/dalton/test_data_jobs_batch3.py`、`tests/unit/dalton/test_data_jobs_batch4.py`、`tests/unit/dalton/test_data_task_notifications.py`、`tests/integration/dalton/test_channel_gateway_db.py`、`web/src/pages/Settings/panels/dalton/__tests__/DaltonDiscordChannelsCard.test.tsx`
- **测试点与真实路径验证**：
  1. **整表保存职责收窄与解绑后删除个人副本**：验证 `PUT /api/v1/dalton/channels/settings` 与 `PUT /api/v1/dalton/channels/internal/settings`（含删除最后一个个人副本的场景）删掉某 `discord:<channel_id>` 键时返回 200、仅删除操作者本人的个人副本，`dalton_channel_chat_bindings` 共享行保持完好；**补充验证成员先解绑 Discord（保留个人副本与共享登记），再用整表保存删除个人副本，返回 200 成功（不因无身份报 403）、个人副本清除且共享登记仍在**；同时验证整表新增/修改 Discord 键保持现状，以及携带 `X-Service-Token` + `X-User-Id`（即使为管理员 ID）调用单条 `action="remove"` 返回 `403 session_auth_required`（而 `add` / `rename` 维持原样）。
  2. **四类生效引用、主动发送 `enabled` 判定与残留配置过滤**：验证个人自动任务、公司自动任务（`notify_routes` 命中阻断，运行时已忽略的残留 `metadata.report_profile.report_targets` 放行）、定时数据任务（`task_row` 读表列、`legacy` 读首位管理员偏好，已切 `task_row` 的残留偏好键放行）、裸 `"discord"` 执行器 `turn_route` + `I-8` 解析复用、个人推送路由（其中 `agent_messages.allowed` 复用 `is_proactive_target_allowed_in_settings`，`enabled=False` 时放行、`enabled=True` 时阻断）、全局运维通知目标的 409 `channel_in_use` 拦截；`OpsNotifyTargetsReadError` 解密失败时返回 HTTP 409 且包含 `ops_notify_unverified`（「运维通知目标未能核对」）。
  3. **单条 `remove` 六步干净事务、统一群锁顺序与 PostgreSQL 并发场景**：在 `test_channel_gateway_db.py` 使用两个真实 PostgreSQL 连接并发执行 `sync_report_delivery_routes_in_tx`（含 `sync_owner_group_chat_settings`）与单条 `remove`（及跨平台飞书 + Discord 报告保存与整表保存并发）：验证统一 `sort_group_chat_lock_keys` 锁序无死锁；移除先获共享行锁时报告保存以 409 整单回滚、零个人副本补回；报告保存或并发 `add` 先获共享行锁新增了未锁持有人时，`remove` 在第 4 步持锁重读持有人名单处返回 409 `channel_concurrent_update`（「频道刚被更新，请重试」）；已有持有人先完成报告保存时，`remove` 在第 5 步无锁读复核处返回 409 `channel_in_use`。
  4. **管理员 B 仅有共享记录、无个人设置行（版本基准 `v1`）全流程**：管理员 A 添加频道后，管理员 B（管理员网页会话，无 `dalton_channel_user_settings` 行，默认版本 `v1`）执行列表查询（可见）、`action="rename"`（传 `version="v1"` 返回 200，共享表 `chat_name` 更新，不锁管理员 A 设置行）、测试推送（`POST /notify/test` 成功）、`action="remove"`（传 `version="v1"` 返回 200，同步清除共享行与管理员 A 的个人副本）。
  5. **移除团队频道后独立镜像任务继续送达**：将某 Discord 频道从团队频道登记中移除（确认 `dalton_channel_chat_bindings` 与全员 `apps.discord.chats` 均已无该频道）后，执行一次指向同一频道 ID 的独立镜像任务（如声明了 `discord_mirror` 的 ETF Discord 镜像，走 `src/dalton/database/data_task_notifications.py:191-217, 688-695, 796-804` 真实投递授权与发送链路），断言镜像不依赖团队登记、仍能校验通过并正常送达。
  6. **前端交互与类型检查**：`DaltonDiscordChannelsCard.test.tsx` 覆盖合并列表、残留个人副本展示 `missingBindingBadge`、移除确认文案、409 引用清单、`ops_notify_unverified` 与 `channel_concurrent_update` 双语渲染；`cd web && pnpm typecheck` 通过。
- **手工验收方法**：
  1. 管理员 A 登录「设置 → 团队管理 → 团队渠道与运维 → Discord 频道」添加测试频道；换用无个人设置行（版本 `v1`）的管理员 B 登录，依次点击该频道的「发送测试」与「重命名」，确认测试消息送达且新名称在管理员 A、B 页面一致生效。
  2. 将该频道配入一条自动任务或开启 `agent_messages.enabled` 的主动发送名单，在管理员 B 页面点击「移除 → 确认」，检查行内黄色警示框列出具体引用项；关闭 `agent_messages.enabled`（且无其他生效引用）或仅在公司任务残留旧 `report_profile.report_targets` 时，确认移除不被非生效项卡住。
  3. 清空生效引用后由管理员 B 确认移除，核实 `GET /api/v1/dalton/channels/bindings` 中共享行与个人副本均已清空、测试推送返回 404 未登记；随后运行一次配置了同一频道 ID 的独立 ETF Discord 镜像数据任务，确认镜像消息仍正常送达该 Discord 频道。

---

## 7. 不处理（超出最小设计或生产不触发的场景）

1. **已软删任务的引用**：引用扫描仅检查活跃记录（`deleted_at IS NULL`）；回收站任务保持原状，若日后恢复，运行期投递鉴权（`_verify_group_target_deliverable`）已有登记状态核验兜底。
2. **历史投递与入站流水表**：`dalton_channel_deliveries`、`dalton_channel_inbound_events`、`dalton_channel_bot_topics`、`dalton_channel_context_menu_drafts`、`dalton_notify_deliveries` 作为审计与幂等流水原样保留。
3. **独立于团队登记的工作区镜像配置（如 ETF Discord 镜像）**：此类任务从工作区文件与运行快照读取目标（`src/dalton/database/data_task_notifications.py:191-217`），与团队频道登记互不依赖，保持各自配置管理。
4. **个人通知目标显示别名（`user_preferences.model_preference.dalton_notify_target_labels`）**：仅作界面显示别名映射（`src/dalton/llm/model_prefs.py:167-175`），原样保留。
5. **旧格式 Discord 键（如子线程地址 `discord:<guild_id>/<channel_id>`）**：管理卡片仅面向规范 17–20 位服务器文字频道（`web/src/pages/Settings/panels/dalton/DaltonDiscordChannelsCard.tsx:30, 282-286`），旧格式条目维持底部只读计数提示。
6. **个人微信（`weixin`）解绑流程**：个人微信仅支持一对一私聊（`src/dalton/database/channel_gateway.py:9103-9108`）并走独立的 `wx_db.unbind_weixin_account`（`src/dalton/app/channels_router.py:2313-2327`），保持现状。
