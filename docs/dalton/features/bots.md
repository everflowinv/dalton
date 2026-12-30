# Bot（智能体机器人）与对话短名架构说明

> **文档性质**：面向开发者的架构与实现参考文档，覆盖上游引入的 Bot（智能体机器人）与对话短名（Thread Handles）内核、Dalton 侧增强（预设插件、研究总监经确认卡建 Bot、背景调用计费、授权短链、交付文本与分享脱敏），以及飞书 / Discord / 微信渠道网关的私聊 Bot 切换与线程监听交接。
> **关联文档**：`docs/dalton/features/standalone-core.md`、`docs/dalton/features/channel-phase2.md`、`integrations/dalton-channel-gateway/README.md`、`integrations/dalton-channel-gateway/PROTOCOL.md`

---

## 一、总体分层与边界

整套能力横跨上游内核、Dalton 业务层与渠道网关三层：

1. **上游内核（`src/server/`、`src/config/features.py`、`migrations/versions/`、`web/src/`）**：
   - `bots` 表与 `conversation_threads.(bot_id, bot_role)` 关系、`BotCreateIn` / `BotUpdateIn` / `BotSettings` 校验与 `/api/v1/bots` CRUD 接口、自动命名建议（`suggest_bot_names`）与自维护职责笔记（`notes.py`）、前端侧栏 `BotsSection` / `CreateBotDialog` / `BotSettings`。
   - `thread_handles` 表、短名签发与解析（`src/server/services/thread_handles.py`）、`GET /api/v1/threads/by-handle/{handle}` 路由与前端 `ThreadHandleRoute`（`/chat/t/<handle>` 解析跳转）。
2. **Dalton 业务增强（`src/dalton/`、`plugins/dalton_presets/`）**：
   - **声明式 Bot 预设与通用配置（`profile`）**：`plugins/dalton_presets/plugin.json` 通过 `extensions["ai.dalton"]["bot_presets"]` 声明预设项（首个预设为 `research-director` / `@director`），经 `load_declared_bot_presets` 与 `GET /api/v1/dalton/capabilities` 下发至前端 `web/src/lib/dalton/botPresets.ts`（`useDaltonBotPresets`），并入 `CreateBotDialog` 顶部的「从这里开始」预设行（预填描述与初始配置，点「继续」进入命名步再点「创建 Bot」）；上游三个基础预设（通用助理、写作伙伴、研究员）与「通用」配置（`general`）均已开放，插件预设追加在基础预设之后展示。
   - **工具/插件/技能/子代理配置与工具开关过滤**：`src/dalton/bot_profiles.py` 统一定义 `profile_scope`（默认 `finance`，平台工具与插件显式声明 `platform`）与工具开关判断 `is_tool_word_on`。在 `general` 配置下，隐藏金融工具、插件、子代理、技能与数据地图金融条目，记忆与引用提示词使用中性文案 `dalton_profile_copy`；`offers_coverage_registration()` 在 `general` 配置下跳过公司覆盖登记建议。数据地图（`src/dalton/data_map/builder.py`）、提示词模板与 `dalton_registry.py` 技能清单同步跟随 Bot「工具」设置。
   - **Bot 外观与反应动效**：同步上游外观定制（形状、配色、眼睛、配饰与照片上传）与标题栏角色交互动效（跟随鼠标、打字、工作中动作、拖动与连拍掉落）。
   - **回复转发到渠道私聊与跨对话协作**：
     - `src/dalton/channels/forward_reply.py` 提供 `forward_reply_to_dm`，将已完成运行的正文安全转发至本人已绑定且允许接收的飞书 / Discord / 微信私聊（检查主动消息开关、外发安全规则与微信会话令牌，转义外部图片链接，支持内外部成员），前端历史回复操作栏提供「发送到…」入口。
     - `message_agent` 支持按 `@handle` 发送给本人 Bot 与任意个人对话并要求回报，消息对象用 `la message agents` 查看。`src/dalton/agent_message_cli_cap.py` 在投递时重查目标对话的外部聊天绑定，并为 `la message` 保留每对会话的往返循环上限。
   - **研究总监经确认卡建 Bot**：`manage_threads(action="create_bot")` 由 `src/dalton/tools/bot_tools.py` 的 `threads_create_bot` 实现，经 `hitl_confirm` 与 `confirm_token` 校验后调用 `bots_service.create_bot`。
   - **背景模型调用计费**：Bot 笔记更新、名称推荐与对话标题生成统一经 `complete_user_background`（`src/dalton/llm/complete.py`）接入 Dalton 计费与预算准入。
   - **同事工作区的短名解析**：`src/dalton/database/thread_handles.py`（同事共享工作区可见性过滤）与 `src/dalton/thread_handles.py`（授权短名查询 `authorized_thread_handle` 及工具入参解析 `resolve_thread_ref`）。
   - **Bot 交付文本、分享脱敏与删对话防误删**：`src/dalton/channels/deliverable_text.py` 处理 Bot 回合正文提取与 `posted_nothing`；`src/dalton/share_redaction.py` 脱敏分享页中出站 `send_message` 气泡目标标识；`src/dalton/tools/thread_settings.py` 的 `refuse_bot_conversation_delete` 在研究总监删除对话确认前拦截 Bot 自身持续对话。
3. **渠道私聊 Bot 切换与监听交接（`src/dalton/migrations/versions/d085_channel_session_bot.py`、`src/dalton/database/channel_gateway.py`、`src/dalton/app/channels_router.py`、`integrations/dalton-channel-gateway/`）**：
   - 为一对一私聊会话增加 `override_bot_id`（与 `override_workspace_id` 互斥），支持飞书、Discord 与微信私聊通过 `/bot` 查看与切换个人 `reach='all'` Home Bot，Discord 右键菜单私聊投递沿用当前 Bot，并在跨渠道私聊发言时交接 `dalton_channel_thread_watches`。

---

## 二、数据结构与迁移

### 2.1 上游表：`bots` 与 `conversation_threads`（迁移 `migrations/versions/172_bots.py`）

- **`bots` 表**：
  - `bot_id`（`UUID` 主键）、`user_id`（外键引用 `users(user_id) ON DELETE CASCADE`）。
  - `name`（展示名，校验上限 `NAME_MAX = 40`）、`handle`（小写 ASCII 字母/数字/连字符，2–24 字符，匹配 `HANDLE_PATTERN`，按 `(user_id, lower(handle))` 建唯一索引）。
  - `description`（职责说明，校验上限 `DESCRIPTION_MAX = 2000`；非空，仅当 `keeps_description = TRUE` 时允许为空）。
  - `reach`（`all` 或 `workspace`，创建后不可修改）、`workspace_id`（可空外键引用 `workspaces(workspace_id) ON DELETE SET NULL`；`reach='all'` 时为默认派活目标工作区，`reach='workspace'` 时为所属工作区）。
  - `settings`（`JSONB` 对象，存储 `work_style`〔`hand_off` / `in_chat` / `auto`〕与 `reply_style`〔`messages` / `one_answer`〕）。
  - `keeps_description`（是否由服务端根据对话自动维护说明）、`notes_messages`（上次生成说明时累计的用户消息数，可空）、`created_at`、`updated_at`。
- **`conversation_threads` 新增列**：
  - `bot_id`（可空 `UUID`，外键引用 `bots(bot_id) ON DELETE SET NULL`）。
  - `bot_role`（可空 `VARCHAR(20)`，取值 `conversation` 表示 Bot 自身的持续主对话，`work` 表示 Bot 派发出去的工作对话；`bot_id` 非空时必有合法 `bot_role`）。
  - 部分唯一索引约束每个 `bot_id` 最多只有一条 `bot_role = 'conversation'` 主对话；另建 `(bot_id, created_at DESC, conversation_thread_id DESC)` 部分索引服务 Bot 派发工作列表查询。删除 Bot 时（`src/server/database/bots.py`）会先归档主对话并清空关联线程的 `bot_id` 与 `bot_role`，派发出去的工作对话保留在各自工作区中。

### 2.2 上游表：`thread_handles`（迁移 `migrations/versions/173_thread_handles.py`）

- 主键 `(user_id, handle)`，`user_id` 为对话发起人（发起人账号已删除时归于工作区属主，外键 `ON DELETE CASCADE`）。
- `thread_id`（可空 `UUID`，外键 `ON DELETE SET NULL`，删除对话后保留历史短名占位行避免重用）。
- `is_current`（部分唯一索引 `uq_thread_handles_current` 保证每条对话最多一个当前短名）、`placeholder`（是否为占位短名 `thread-xxxx`）、`created_at`。
- **签发与升级时机**：
  - 普通新对话（`src/server/app/threads/create.py`）先启动 `schedule_title_generation`，标题模型可直接通过 `write_words` 签发正式短名（1–3 个英文关键词加随机数字，如 `nvda-margins-4821`）；创建时已自带标题或派活交接等需立即可用短名的路径走 `issue_new` / `handle_now`，无可用主题词时签发占位短名 `thread-xxxx`。
  - 占位短名仅在 `replace_placeholder` 为真且模型产出非空 `words`（`words is not None`，见 `src/server/database/thread_handles.py`）时才升级为正式短名，旧占位行保留为 `is_current = FALSE` 且继续可解析；若标题模型未给出可用主题词，原占位短名保留；正式短名落地后手动改标题不更换短名。
  - 前端 `ThreadHandleRoute` 打开 `/chat/t/<handle>` 后会将网页地址替换为 `/chat/t/<thread_id>`；解析成功的引用卡片（`ThreadHandleLinkChip`）直接按 `thread_id` 跳转。
- **迁移回填**：迁移 173 分批为既有对话回填短名，查询条件排除已删除工作区（`w.status <> 'deleted'`），归档对话也会入选。

### 2.3 Dalton 表变更：`dalton_channel_session_generations.override_bot_id`（迁移 `src/dalton/migrations/versions/d085_channel_session_bot.py`）

- 新增可空列 `override_bot_id UUID NULL REFERENCES bots(bot_id) ON DELETE SET NULL`。
- 新增表级互斥约束 `ck_dalton_channel_session_target_exclusive`：`CHECK (NOT (override_workspace_id IS NOT NULL AND override_bot_id IS NOT NULL))`，保证同一渠道会话同一时刻只能指向默认 Home、指定工作区或指定 Bot 三者之一。
- 私聊的默认工作区取自 `dalton_channel_user_settings.apps`：先看 `<平台>.chats["<平台>:@me"]`，没有这一项再看 `default`；工作区已删除或失去写权限时用 Home。新私聊从默认工作区开始，未选 Bot 的私聊静默 6 小时后回到默认工作区；群聊从 Home 开始。`/main`、`/workspace`、`/bot` 的选择在此之前一直有效（`_default_dm_workspace_in_tx`）。
- 新增部分索引 `idx_dalton_channel_session_gen_bot ON dalton_channel_session_generations (override_bot_id) WHERE override_bot_id IS NOT NULL`。
- 删除 Bot 时外键立即将 `override_bot_id` 置空；下一条普通私聊进入 I-1 时读到已是空值，直接按个人主空间（Home）普通渠道会话应答（不因这次删除再清一次 `override_bot_id` 或推进 `generation`，无遗留待确认中断时不附回退提示）。

### 2.4 关联渠道运行表

- `dalton_channel_inbound_events`：命中个人 Home Bot 时直接写入该 Bot 主对话的 `thread_id`，将 `external_thread_id` 置为 `NULL`，并在 `raw_payload` 记录 `bot_id`、`bot_handle`、`bot_name`、`bot_reply_style`。
- `dalton_channel_thread_watches`：以 `thread_id` 为键记录该对话当前由哪一端渠道私聊监听后台回报，用于多端私聊向同一 Bot 发消息时的监听交接（见第四节）。

---

## 三、后端接口

### 3.1 上游 Bot 与短名 REST 接口

| 路由 | 所在文件 | 说明与鉴权 |
| :--- | :--- | :--- |
| `GET /api/v1/bots` | `src/server/app/bots.py` | 列出当前用户的全部 Bot 及其主对话摘要；`bots` 功能对当前用户未开启时全部 `/api/v1/bots/*` 返回 `404` |
| `POST /api/v1/bots/suggest` | `src/server/app/bots.py` | 推荐最多 3 个未占用的名称与 `@handle` 及建议工作区；无描述与备注时从固定词池返回且不计频控，调用模型时按 `throttle`（`_SUGGEST_CALLS = 40` / `_SUGGEST_WINDOW_S = 600`）限流并走 `complete_user_background` |
| `POST /api/v1/bots` | `src/server/app/bots.py` | 网页端直接创建入口：校验本人会话与 `bots` 功能开关（无需已有对话），同事务创建 Bot 与其主对话线程（`reach='all'` 建在 Home，`reach='workspace'` 建在自有目标工作区） |
| `GET /api/v1/bots/{bot_id}` | `src/server/app/bots.py` | 读取单个 Bot 详情 |
| `PATCH /api/v1/bots/{bot_id}` | `src/server/app/bots.py` | 更新名称、短名、说明、默认派活工作区或 `settings`（`reach` 不可变更；模型与推理强度通过 `PATCH /api/v1/threads/{thread_id}` 修改） |
| `DELETE /api/v1/bots/{bot_id}` | `src/server/app/bots.py` | 归档 Bot 主对话并删除 Bot，保留派发出去的工作对话 |
| `GET /api/v1/bots/{bot_id}/threads` | `src/server/app/bots.py` | 分页返回该 Bot 派发出去的工作对话（按最新倒序） |
| `GET /api/v1/threads/by-handle/{handle}` | `src/server/app/threads/crud.py` | 按对话短名解析并校验调用方可见性；开启 `CapabilityId.COLLEAGUE_SHARING` 时通过 `src/dalton/database/thread_handles.py` 的 `visible_sql_parts` 与 `filter_visible_rows` 支持同事共享工作区对话解析 |

### 3.2 Dalton 能力接口与研究总监工具

- **`GET /api/v1/dalton/capabilities`**：`src/dalton/capabilities.py` 的 `get_capabilities_payload` 在部署级 `system_flag("bots").enabled` 为真时调用 `load_declared_bot_presets()`（`src/dalton/plugin_loader.py`），从已启用插件包（含 `plugins/dalton_presets/plugin.json`）读取并校验 `extensions["ai.dalton"]["bot_presets"]`（经 `BotCreateIn` 与 `BotSettings` 校验，禁止声明 `reach`、`workspace_id`、`settings`、`keeps_description`）；部署级 `bots` 关闭时返回空列表 `[]`。
- **`manage_threads(action="create_bot", bot={...})`**：由 `src/tools/secretary/chief_of_staff.py` 委托至 `src/dalton/tools/bot_tools.py` 的 `threads_create_bot`：
  1. 强制校验 `is_user_started_turn(config)`（仅在用户本人直接发起的合格轮次弹卡，自动任务、定时唤醒、任务回报、派发、子智能体与令牌轮次均被拒绝）、`_verify_own_thread`（当前对话及工作区均属用户本人）与 `bots_service.enabled(uid)`。
  2. 支持传入 `preset`（按 `id` 或 `handle` 匹配已声明预设，文案按用户账户保存的 `locale` 选取）或显式字段（`name`、`handle`、`description`、`reach`、`workspace_id`、`work_style`、`reply_style`），预检自有工作区与短名冲突。
  3. 计算冻结摘要 `confirm_token`（`compute_confirm_token`），通过 `hitl_confirm("dalton_create_bot", ...)` 弹出确认卡片（同时生成网页 `args` 与渠道 `description`；`_format_card_args` 仅在 `body.reach == "all"` 时写入「分工方式」，单工作区 Bot 的确认卡省略该项）。
  4. 恢复执行后校验 `verify_confirm_token`、复验 `bots_service.enabled` 与自有空间/工作区归属，再调用 `bots_service.create_bot` 创建并返回 `bot_id`、`thread_id` 与 `chat_path`（`/chat/t/<ref>`）；仅当新建结果已取得对话短名时，返回值才附带 `thread_handle`（与 `conversation.handle`）。
  5. 渠道侧确认令牌分类见 `src/dalton/channel_action_tokens.py`，checkpoint 确认校验见 `src/server/handlers/checkpoint_handler.py`；已有 Bot 的修改与删除固定由网页端「Bot 设置」操作（见 `src/dalton/settings_registry.yaml`）。

### 3.3 渠道网关内部接口（`src/dalton/app/channels_router.py`，前缀 `/api/v1/dalton/channels`）

| 内部接口 | 关键行为与 Bot 扩展 |
| :--- | :--- |
| **I-1** `POST /api/v1/dalton/channels/internal/inbound/register-and-resolve` | 锁定 `dalton_channel_session_generations` 行后调用单入口 `_normalize_session_state_in_tx`：校验 `is_verified_dm`（三个平台的私聊同样处理），解析 `override_bot_id`（仅匹配本人 `reach='all'` 且主对话未归档的 Home Bot，见 `_query_personal_home_bots`）。命中有效 Bot 时直接路由到 Bot 主对话 `thread_id`（`external_thread_id = NULL`），在同事务内调用 `_handover_bot_thread_watch_in_tx` 交接监听，并在响应附带 `bot_id`、`bot_handle`、`bot_name`、`bot_reply_style`。`bot_fallback_notice` 仅在两种情形产生：① `override_bot_id` 仍有值但 Bot 解析失败（如 `bots` 功能被关闭）；② `check_orphaned_interrupt=True` 且会话上留有指向该 Bot 线程的 `pending_interrupt`。若 Bot 已被正常删除且无遗留待确认中断，外键已将 `override_bot_id` 置空，下一条私聊直接按 Home 普通渠道会话应答，不附提示也不推进 `generation`。 |
| **I-3** `POST /api/v1/dalton/channels/internal/session/command` | 支持 `bot_list` 与 `bot_switch`（要求必填 `message_id`，用于飞书 / Discord / 微信经校验私聊；群聊返回 `bot_dm_only`）。`bot_list` 返回 `bots_enabled`、`bots`、`current_target_type`、`current_bot`、`override_bot_id`；`bot_switch` 按 `clean_bot_handle` 查本人 Home Bot 后经单入口 `_write_session_target_in_tx` 写入 `override_bot_id` 并清空 `override_workspace_id`。会话状态规范化中，6 小时闲置过期把 `override_workspace_id` 换成默认工作区（没有就清空），`override_bot_id` 长期保留；处于 Bot 持续对话时 `/new` 返回 `bot_continuous_conversation`；`/main` 与 `/workspace` 清空 `override_bot_id` 并推进会话 `generation` 切回普通渠道会话（按平台、私聊作用域与代次定位）；`/stop` 经 `_select_stoppable_channel_run_in_tx` 仅取消当前渠道会话发起的运行。 |
| **右键核销** `POST /api/v1/dalton/channels/internal/context-menu/consume` | 核销 Discord 右键弹窗草稿时，若投递模式为 `dm`（默认），对目标私聊会话执行同一 `_normalize_session_state_in_tx`；若该私聊已切换至某个人 Home Bot，则把本次右键研判直接绑定到该 Bot 的 `thread_id` 并返回 `bot_id` / `bot_handle` / `bot_name` / `bot_reply_style`。若投递模式为 `public_thread`（仅限已授权的 `GuildText` 普通文字频道及其 `PublicThread` 公开子区且点击者非外部成员），目标类型为 `group`（`is_verified_dm = False`），不命中个人 Bot，按常规公开子区创建对话。 |
| **内部状态与短链** `get_channel_internal_state` | 在 `src/dalton/database/channel_gateway.py` 中仅对私聊候选对话调用 `authorized_thread_handle(user_id, thread_id)`（`src/dalton/thread_handles.py`），经 `src/server/services/thread_handles.py` 的 `resolve` 核验可读权限后才返回 `thread_handle`；无短名、未授权或查询失败时回退使用 UUID。 |

---

## 四、渠道网关处理流程（`integrations/dalton-channel-gateway/`）

### 4.1 `/bot` 命令注册、解析与执行

1. **原生命令清单（`src/native-commands/manifest.ts`）**：
   - `DALTON_NATIVE_COMMANDS` 新增 `bot`：说明为「查看或切换个人 Bot（仅私聊）」，包含 1 个可选字符串参数 `bot`（`autocomplete: false`）。
   - Discord 侧声明 `discordContexts: DISCORD_DM_ONLY_CONTEXTS`（仅 `BOT_DM = 1`），全局注册时只在机器人私聊菜单出现，按 `--guild-id` 同步到指定测试服务器时自动过滤掉；飞书侧同步注册为 v7 应用斜杠命令，运行时在群聊中拦截提示仅私聊可用。
2. **斜杠命令解析（`src/commands.ts`）**：
   - `parseSlashCommand` 将空参 `/bot` 解析为 `cmd: "bot_list"`，将 `/bot @handle` 或 `/bot handle` 归一化为 `cmd: "bot_switch"`（去除前导 `@` 写入 `botHandle`），带空格的多余参数返回格式错误提示。
   - `/help`（`formatSlashCommandHelp`）同步补充 `/bot` 与 `/bot @短名` 说明。
3. **Discord 原生交互分发（`src/channels/discord/interactions.ts`）**：
   - `validateNativeCommandOptions` 按 `DALTON_NATIVE_COMMAND_MAP` 校验 `/bot` 的可选 `bot` 参数（拒绝 autocomplete）。
   - `mapDiscordNativeCommandToSlashCommand` 将 Discord 原生 `/bot` 映射为统一的 `bot_list` / `bot_switch` 命令结构。
4. **网关编排执行（`src/orchestrator.ts`）**：
   - 入站前置检查：群聊直接返回 `bot_dm_only`（原生交互返回私密回复）。
   - 调用 `I-3` 后由 `formatSessionCommandReply` 渲染当前对接对象、可用 Bot 列表（标记 `[current]`）、切换结果或拒绝原因（`bots_disabled`、`bot_not_found`、`bot_continuous_conversation` 等）。
   - 执行 `/workspace` 时同步展示当前若处于 Bot 会话的名称与 `@handle`，切换后清空 `override_bot_id`。

### 4.2 Discord 右键菜单与 Bot 会话协同

- 用户右键点击消息触发「转入 `<品牌名>` 研判」时，先调用 `/internal/context-menu/prepare` 校验绑定状态与成员等级（未绑定账号与服务器频道内的外部成员会被拒绝），仅对已授权的普通文字频道及其公开子区开放投递位置选择器（`interactions.ts`）；私聊与其他频道类型仅展示可选的补充研判问题输入框，提交后默认发往自己的机器人私聊。
- 提交弹窗后网关消费 `POST /api/v1/dalton/channels/internal/context-menu/consume` 返回的 `ContextMenuConsumeResponse`。当响应携带 `thread_id`、`bot_id`、`bot_handle`、`bot_name` 与 `bot_reply_style` 时，`src/orchestrator.ts` 直接将该右键研判构造为指向该 Bot 对话的入站执行上下文，并透传 `bot_reply_style` 给交付文本提取器（`src/shared/deliverable-text.ts`）。

### 4.3 跨私聊线程监听交接（Thread-Watch Handover）

同一个个人 Home Bot 共享一条主对话（单个 `thread_id`）。当用户在另一个渠道私聊给同一个 Bot 发消息时，系统按两层机制将渠道监听交接给新渠道：

1. **数据库层（`src/dalton/database/channel_gateway.py`）**：
   - 当 `I-1` 新注册一条命中个人 Home Bot 的私聊入站消息时，同事务调用 `_handover_bot_thread_watch_in_tx` 对 `dalton_channel_thread_watches` 执行 `ON CONFLICT (thread_id) DO UPDATE`，原子切换 `platform`、`target_address`、`scope_key`、`generation`（仅限同一 `dalton_user_id`），同时保留已有的 `last_seen_turn_index` 与 `pending_interrupt`。
   - 后续通过 `I-7` 写入普通进度/完成监听更新时，`ON CONFLICT (thread_id) DO UPDATE` 附带条件 `WHERE dalton_channel_thread_watches.platform = EXCLUDED.platform`，防止旧 DM 平台迟到的完成更新把已交接的监听抢回。
2. **网关内存层（`src/orchestrator.ts`）**：
   - 在 Step 2b-watch：仅对新注册的入站行（`resolved.existing_status === null`，重放旧行不触发）且当前网关内存中已存在 `this.activeWatches.has(resolved.thread_id)` 时，立即调用 `ensureThreadWatch` 更新内存中的 `platform`、`targetAddress` 与 `scopeKey`，使纯 `steer` 回合（`steering_accepted`，无新 `metadata`/`turn_start`）也能将后续实时监听指向新渠道。
3. **边界说明**：
   - 网页端发言不触发渠道 I-1，不会改变当前的渠道监听。
   - 对于在交接前已登记进 `dalton_channel_background_runs` 的后台运行记录，若网关在其完成前重启，启动恢复（`src/dalton/database/channel_gateway.py` 与 `src/orchestrator.ts`）仍按该记录原有的平台与目标地址重放或续跑。

### 4.4 授权短链与交付正文

- **授权短链（`src/shared/sandbox-links.ts`）**：`buildPublicThreadDeepLink` 统一拼装 `<publicWebBase>/chat/t/<threadHandle || threadId>`，优先使用后端授权返回的 `thread_handle`，缺少短名时使用 `threadId`；公网地址缺失或为本机回环地址时返回 `null` 降级为文字引导。
- **交付正文与空回复（`src/shared/deliverable-text.ts`、`src/dalton/channels/deliverable_text.py`）**：统一提取 Bot 回合的可交付文本，结合 `MESSAGE_TOOL` / `marks_post` 与 `posted_nothing` 语义避免误发过程性旁白或错误空回复提示。

---

## 五、上游实现与 Dalton 钩子清单

### 5.1 归属划分

- **上游实现（保持上游设计）**：
  - 数据库与服务：`migrations/versions/172_bots.py`、`migrations/versions/173_thread_handles.py`、`src/server/app/bots.py`、`src/server/database/bots.py`、`src/server/models/bot.py`、`src/server/services/bots/{service,profile,notes,suggest}.py`、`src/server/database/thread_handles.py`、`src/server/services/thread_handles.py`、`src/server/app/threads/crud.py`、`src/config/features.py`。
  - 前端：`web/src/api/bots.ts`、`web/src/hooks/useBots.ts`、`web/src/pages/Bots/BotSettings.tsx`、`web/src/pages/ChatAgent/components/bots/*`、`web/src/pages/ChatAgent/ThreadHandleRoute.tsx`、`web/src/pages/ChatAgent/hooks/useThreadHandles.ts`、`web/src/locales/bots/{zh-CN,en-US}.json`。
- **Dalton 专属模块（无上游侵入）**：
  - `plugins/dalton_presets/plugin.json`、`src/dalton/plugin_loader.py`、`src/dalton/tools/bot_tools.py`、`src/dalton/thread_handles.py`、`src/dalton/database/thread_handles.py`、`src/dalton/migrations/versions/d085_channel_session_bot.py`、`src/dalton/database/channel_gateway.py`、`src/dalton/app/channels_router.py`、`src/dalton/channels/deliverable_text.py`、`src/dalton/share_redaction.py`、`web/src/lib/dalton/botPresets.ts`、`integrations/dalton-channel-gateway/`。

### 5.2 与 Bot 相关的主要钩子（完整位置以 `rg "DALTON-HOOK\(" src web/src` 为准）

下表仅列出与 Bot 及对话短名直接相关的主要上游入口钩子（`scripts/dalton/check_hooks.sh` 负责扫描源码中的实际标记格式与必选钩子，不以静态文档表作为登记源）：

| 钩子名称 | 主要入口文件 | 用途 |
| :--- | :--- | :--- |
| `DALTON-HOOK(bot-presets)` | `web/src/hooks/useCapabilities.ts`、`web/src/pages/ChatAgent/components/bots/CreateBotDialog.tsx`、`web/src/pages/ChatAgent/components/bots/createBot/DescribeStep.tsx` | 通过 `useCapabilities()` 暴露 `bot_presets`，经 `web/src/lib/dalton/botPresets.ts`（`useDaltonBotPresets`）将插件预设并入 `CreateBotDialog` 顶部「从这里开始」预设行，点击预填描述与初始配置（研究总监预设同时预填 `@director`），点「继续」进入命名步再点「创建 Bot」 |
| `DALTON-HOOK(cos-bot-create)` | `src/tools/secretary/chief_of_staff.py`、`src/tools/secretary/_commands.py`、`src/server/handlers/checkpoint_handler.py`、`web/src/pages/ChatAgent/session/interrupts/toolApprovalCard.ts` | 为 `manage_threads` 增加 `action="create_bot"` 路由至 `threads_create_bot`，接入确认卡 `confirm_token` 校验与前端审批卡展示 |
| `DALTON-HOOK(bot-background-billing)` | `src/server/services/bots/notes.py`、`src/server/services/bots/suggest.py`、`src/server/services/thread_title.py`、`src/server/services/llm/service.py` | 让 Bot 笔记更新、名称推荐和对话标题生成经 `complete_user_background` 走 Dalton 计费与预算准入 |
| `DALTON-HOOK(bot-conversation-delete)` | `src/tools/secretary/tools.py` | 研究总监删除对话前调用 `refuse_bot_conversation_delete` 拦截 Bot 自身持续对话，避免误弹删除确认 |
| `DALTON-HOOK(colleague-dispatch)` | `src/server/database/thread_handles.py`、`src/server/services/thread_handles.py`、`src/server/database/conversation/thread_existence.py`、`src/server/app/threads/crud.py`、`src/server/app/threads/items.py` | 同事共享工作区的短名解析可见性过滤（`thread_handles.py`）、新建线程打 `user_id`（`thread_existence.py`），以及同事派发对话读写与列表字段适配（`crud.py`、`items.py`） |
| `DALTON-HOOK(computer-cli-tokens-off)` | `src/server/agent_runtime/part.py`、`src/server/services/report_back/handoff/executor.py`、`src/server/services/thread_handles.py`、`src/server/services/thread_output.py`、`src/tools/secretary/chief_of_staff.py`、`src/tools/secretary/dispatch.py`、`src/tools/secretary/_commands.py` | 关闭沙箱 CLI 令牌时，让服务端工具直接接受对话短名并将提示文案指向服务端工具而非 `la` 命令 |
| `DALTON-HOOK(short-thread-links)` | `src/tools/secretary/chief_of_staff.py` | 研究总监工具输出附带经授权校验的对话短名 |
| `DALTON-HOOK(deliverable-text)` | `src/server/services/automation_excerpt.py`、`src/server/services/history/committed.py`、`src/server/services/history/projector.py`、`src/server/services/thread_output.py`、`web/src/pages/ChatAgent/components/messageList/contentProjection.ts` | 统一 Bot 回合与常规回合的可交付正文提取、重试跳过及 `posted_nothing` 处理 |
| `DALTON-HOOK(share-redaction)` | `src/server/services/share_redaction.py`、`src/server/services/history/projector.py` | 脱敏共享对话中出站 `send_message` 气泡目标标识并处理历史阶段拆分 |

---

## 六、能力开关、部署形态与独立核心安装行为

部署形态统一由 `src/dalton/profile.py`（`resolve_profile()`、`DeploymentProfile.EVERFLOW` / `DeploymentProfile.CORE`）解析，功能与能力门控按 `src/config/features.py` 与 `src/dalton/capabilities.py` 单一真相源生效：

| 开关 / 能力 | 决定位置 | Everflow 形态（`APP_ENV=dalton`） | 独立核心安装（`DALTON_PROFILE=core` / `APP_ENV=core`） |
| :--- | :--- | :--- | :--- |
| **`bots` 功能开关** | `src/config/features.py` + `config.<env>.yaml` | `config.dalton.yaml` 覆写为 `enabled: true, gate: none`，全员默认启用 | `config.core.yaml` 不覆写 `bots`，跟随上游默认 `enabled: true, gate: opt_out`（默认开启，网页设置不提供个人关闭入口）；管理员如需关闭或统一锁定，可在 `config.core.yaml` 的 `features.bots` 下设置 `enabled: false`（或 `enabled: true, gate: none`） |
| **`thread_handles` 功能开关** | `src/config/features.py` | 默认 `enabled: true, gate: none`（开启） | 默认 `enabled: true, gate: none`（开启；仅控制新短名签发，已有短名始终可解析） |
| **Bot 预设插件 `dalton-presets`** | `plugins/dalton_presets/plugin.json`、`src/dalton/capabilities.py`（`"dalton-presets": CORE_CAPABILITY`） | `bots` 开启时通过 `GET /api/v1/dalton/capabilities` 下发 `bot_presets`（含 `research-director`） | 插件本身归为 `CORE_CAPABILITY`（不绑定专有能力）；随 `bots` 默认开启自动下发已声明预设，部署级关闭 `bots` 后 `get_capabilities_payload` 返回空列表 `[]` |
| **渠道 `/bot` 与右键菜单** | `CapabilityId.CHANNEL_GATEWAY` + `CapabilityId.CHANNEL_FEISHU` / `CapabilityId.CHANNEL_DISCORD` / `CapabilityId.CHANNEL_WEIXIN`（`src/dalton/capabilities.py`） | 默认开启，飞书、Discord 与微信私聊支持 `/bot` 及 Discord 右键菜单对接当前 Bot | 渠道能力默认全部关闭，所有 `/api/v1/dalton/channels/*` 端点返回 `404`；当核心安装显式开启渠道能力、接入渠道网关且 `bots` 处于开启状态时，飞书、Discord 与微信私聊均支持 `/bot`（Discord 同步支持右键菜单） |
| **同事共享短名解析** | `CapabilityId.COLLEAGUE_SHARING`（经 `src/dalton/sharing.py`） | 默认开启，同事共享工作区对话可通过短名解析 | 默认关闭，`visible_sql_parts` 返回空附加条件并保持上游原样 `LIMIT 2` |
