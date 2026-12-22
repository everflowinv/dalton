# 组织身份接入上游与同事共享简化设计稿（#838）

> **状态**：已定稿，用户 2026-12-23 已选定全部决定点（2026-12-22，按上游第 33 次同步迁移 `183` 已合入编写）  
> **适用形态**：Everflow 生产形态（`DALTON_PROFILE=everflow`）与独立核心形态（`DALTON_PROFILE=core`），形态由 `src.dalton.profile` 判断，能力由 `src.dalton.capabilities` 控制。

## 0. 结论总览

1. **组织身份单层接入**：新增 `src/dalton/org_identity.py`，仅在 `membership.py` 与 `account.py` 挂 **2 处** `DALTON-HOOK(org-identity)`，直接随多用户认证生效，保持 YAML `features.teams.enabled: false` 不变，单用户核心安装自然关门。整个部署算一个组织（`id="dalton-org"`，名称取品牌配置）：管理员与内部成员在内，外部成员与公司系统账号在外。先打开组织内分享链接与唯一组织云盘空间，删掉 `share_audience.py` 等平行受众分支。
2. **同事共享选方案甲，准入与历史归属彻底分开**：收敛为每个内部非 `Home` 工作区单一布尔开关 `shared`（去掉只读档、网页与研究总监〔`Chief of Staff`〕双通道、发起人排他、尾回合裁剪与 `DALTON_COLLEAGUE_DISPATCH_ENABLED`）。准入钩子挂在 `thread_access` 的 `if owner == caller:` **之前**；不伪造 `SharedAccess`，`Access` 新增 `multi_sender: bool = False` 与 `checks_senders` 属性（恒为真，随甲次先上），使撤权与回退后历史轮次归属始终受保护。

## 1. 现状核实

- **组织门禁常闭**：`teams_door_open()` 要求 `platform_gating_active()`，Dalton 以 `HOST_MODE=oss`（开源自托管模式）运行，`read_standing()` 恒返 `Standing(NO_ORG, NO_ORG)`，导致 `share_audience.py` 与 `threads/sharing.py` 维护平行受众判断。
- **共享双轨与生产基线（12-22 只读查询）**：内部 4 人、外部约 10 人；近 30 天活跃 14 人，人均 12.2 个、最多 90 个工作区；跨人对话 41 个。`dalton_workspace_sharing` 共 37 行：`web_access` 全为 `'rw'`，`cos_access` 26 行 `'ro'`、11 行 `'rw'`；未设过的工作区网页默认 `'hidden'`，研究总监在派活下读 `dalton_user_sharing.cos_rw_enabled`（默认 `True`；是否有 `FALSE` 行与 37 行属主层级未核实，上线前用只读 `SQL` 核对）。

> 行号：`src/server/services/membership.py:41-44`、`src/server/services/platform_client.py:59-61`、`src/dalton/budget/gate.py:341`、`src/server/services/account.py:180-181`、`.agy/ref/upstream183/share_audience.py:63-77,208-225`、`src/server/app/threads/sharing.py:88-105`、`src/dalton/sharing.py:86-90,454-575,1343-1363,1595-1730,1861-2685`。

## 2. 组织身份接入上游

### 2.1 单层门禁、两处钩子与组织云盘发布

- **单层门禁**：保持 `config.dalton.yaml:101`、`config.core.yaml:40`、`src/config/features.py:508` 的 `features.teams.enabled: false`。`is_dalton_org_identity_active()` 直接返回 `is_dalton_multiuser_auth_enabled()`（`src/dalton/settings.py:1051`）。`effective_flags()` 经 `forced` 为有组织账号置 `resolved["teams"]=True`；`GET /api/v1/features` 跳过 `enabled=False` 项，外部成员与单用户 `/users/me` 的 `organization` 为 `null`。
- **两处钩子、删平行分支与组织云盘发布顺序**：① `src/server/services/membership.py:44` `teams_door_open()` 改为原条件 `or is_dalton_org_identity_active()`；② `src/server/services/account.py:182`（同步 33 `.agy/ref/upstream183/account.py:186`，位于 `is_holder`、`is_space_owner` 之后）非平台模式调 `await read_dalton_standing(user_id, recheck=recheck)`。删掉 `.agy/ref/upstream183/share_audience.py:63-77,208-225` 回退分支（保留 `:215-219` 移除账本校验）与 `src/server/app/threads/sharing.py:88-105` `_offered_thread_audiences`，区分 `offered()` 附回旧受众与允许新选受众。普通内部成员发布组织云盘文件链接时，先走空间与受众解析，仅在生效受众为 `public` 时才执行 `_require_admin_for_public_publish`。

> 行号：`src/config/features.py:780-811`、`src/server/services/features.py:142,356`、`src/server/app/features.py:57`、`src/server/app/users.py:424-436`、`src/harness/agent/agent.py:613`、`.agy/ref/upstream183/drive_links.py:51,100`、`src/server/app/artifacts/records.py:281,762-785,829-850`。

### 2.2 `read_dalton_standing` 顺序、故障语义与迁移 `183` 兼容

1. **公司系统账号**：`is_company_system_user()` 零查库返 `Standing(NO_ORG, NO_ORG)`。
2. **移除账本（同次缓存读取返回 `(phase, previous_tier)`，不查已删角色表）**：查 `dalton_member_removals` 阻塞阶段并**在同一 5 秒围栏缓存读取里一并返回 `previous_tier`**（异常捕获转 `Standing(None, None)`）。命中移除时直接按账本 `previous_tier` 分支：原属 `admin`/`internal` 返 `Org(id="dalton-org", name=brand, suspended=True)`；原属 `external` 返 `Standing(NO_ORG, NO_ORG)`（零组织信息暴露，由前置 `admit_member_not_removed` 拦截）。
3. **活跃角色层级**：`recheck=False` 调 `classify_owner_tier()`，`recheck=True` 直查无缓存 `get_owner_tier_row()`。`external` 返 `Standing(NO_ORG, NO_ORG)`；`admin`/`internal` 返 `Account(org=Org(id="dalton-org", name=brand, suspended=False, admin=(tier=="admin")), features=MappingProxyType({"teams": True}), teams=())`；异常或 `unknown` 返 `Standing(None, None)`。

- **故障语义与策略调用影响**：`Standing(None, None)` 在 `admit()` 放行（靠前置钩子 `503`），在 `require_policy()` / `org_member()` / `member_of()` 返 `503`。开门后原来仅走部署策略的调用（自带密钥/订阅、自带机器、个人连接器、`serves_public_links`）在正常、外部、系统账号下照旧；角色库故障时暂返 `503` 或暂关公开链接（上游统一经 `read_standing` 读取，恢复即自愈）。
- **边界、契约哨兵与迁移 `183`**：`shared_workspaces`、`org_library`、`org_connectors` 保持 `false`；单测只留 `ACCOUNT_CONTRACT == 6` 一条哨兵。迁移 `183` 按空间推导 `drive_link` 属主（`drive-space-<space_id>`），离职后组织文件与组织链接天然保留，清除个人 `drive_spaces` 级联删个人链接；未来团队空间（`team-<name>`）在同一插件填 `Account.teams`。

> 行号：`src/dalton/company_identity.py:18`、`src/dalton/database/member_removals.py:61,94-119`、`src/dalton/services/member_removal_state.py:224-265`、`src/dalton/access_tiers.py:860`、`src/dalton/auth/roles.py:72`、`src/server/utils/api.py:194-207`、`.agy/ref/upstream183/account.py:101-149,183-185,259-278`、`src/server/services/account.py:345-419`、`src/server/services/account_contract.py:47,51-60,111-139`、`.agy/ref/upstream183/records.py:51-58`、`src/dalton/database/member_purge_sql.py:523-526`、`migrations/versions/155_drive_comment_records.py:118-122`、`src/dalton/storage_refs.py:3403-3446`。

### 2.3 门打开后调用点核对简表

| 类别 | 门打开后的行为变化 | 处理结论 |
|---|---|---|
| `membership` / `account` | 按 Dalton 名册开门与返组织身份；`is_space_owner` 先走空间分支 | **挂钩子 #1、#2** |
| `api.admit` / `users` / `features` / `owner_flags` | 命中 5 秒缓存；内部 `/users/me` 带组织名，外部与单用户无组织信息 | 保持原样 |
| `drive/access` / `drive/knowledge` / `drive_links` | 内部得 `org` 空间与组织链接，外部 `404`；知识库关 | 发布路由改顺序（§2.1） |
| `share_audience` / `threads/sharing` / `share_redaction` | 原生开内部组织受众、外部仅公开；校验同组织活跃 | **删平行兜底分支** |
| `activity` / `artifacts` / `workspace_files` / `preview_*` | 审计后台写库；原内部成员停用后按 `previous_tier` 返 `suspended` 断流 | 保持原样 |
| `require_policy` / `own_access` / `serves_public_links` / `refuse_*` | 正常/外部/系统账号照旧；角色库故障时暂 `503` 或暂关公开链接 | 如实记录（§2.2） |
| `workspace_entitlements` / `egress` / `automation_*` / `account_stop` | 停用账号停任务；公司系统账号返 `NO_ORG` 照常运行 | §2.2 第 1 步保障 |
| `org_connectors` / `org_catalog` / `finder` / `shared_workspaces/*` / `credit_gate_port` | 特性关闭或走 `LocalBudgetPort`，不生效 | 保持原样 |
| `company_agent_writes` / `monitors` / `channel_gateway` / `pats` / `web_push` / `task_owner` | 实时复核管理员未停用；外部 `NO_ORG` 非 `None` 返 `"active"` | 保持原样 |

> 行号：`src/server/services/membership.py:41,57,273`、`src/server/services/account.py:151,205-216,266,294,306,312,350-419`、`src/server/services/llm/config.py:624`、`src/server/services/user_skills/audience.py:163`、`src/server/services/drive/knowledge.py:81,116`、`src/dalton/share_redaction.py:476,507`、`src/server/services/activity.py:307,388`、`src/server/app/workspace_files/serve.py:386-395`、`src/server/preview_proxy/artifacts.py:249`、`src/server/services/preview_capabilities.py:301-345`、`src/server/services/workspace_entitlements.py:574-595`、`src/server/services/automation_executor.py:1242,1431,1545`、`src/dalton/services/company_agent_writes.py:689-706`、`src/dalton/watchlist/task_owner.py:163`。

## 3. 同事共享简化与多人同对话发言

### 3.1 新共享规则总表（前提：`CapabilityId.COLLEAGUE_SHARING` 开启；核心形态默认关）

| 工作区 / 对话类型 | 谁能看 | 谁能写工作区 | 谁能继续问 | 模型、预算与用量记谁 |
|---|---|---|---|---|
| 内部/管理员非 `Home`，已设为共享（`shared=True`） | 主人 + 活跃内部/管理员；外部 `404` | 主人 + 活跃内部/管理员；外部 `404` | 主人 + 活跃内部/管理员 | **当轮发送人** |
| 内部/管理员非 `Home`，默认状态（`shared=False`，含新建与没设过的存量） | 仅主人（非主人含创建者 `404`） | 仅主人 | 仅主人 | 主人 |
| `Home` / `home_stand_in` / `former_home` | 仅主人（替身与外部 `404`，其余 `403`） | 仅主人 | 仅主人 | 主人 |
| 读过个人邮箱/日历的对话 | 仅创建者（他人 `404`，禁分享） | 共享区内拒调个人集成 | 仅创建者 | 创建者 |
| 外部成员自己的工作区（无共享开关） | 仅本人 | 仅本人 | 仅本人 | 本人 |

### 3.2 `thread_access` 前置准入与 `checks_senders` 属性（不伪造 `SharedAccess`）

- **准入位置**：钩子放在 `src/server/services/shared_workspaces/access.py:445` 的 `if owner == caller:` **之前**（外部隔离、`Home` 替身、个人邮箱私有守卫之后）。Dalton 非 `holder` 的内部非 `Home` 工作区统一由此决定：**工作区主人始终放行**；**其他人（含对话创建者）仅在 `shared == True` 时放行，否则 `404`**。
- **不伪造 `SharedAccess`**：`access.is_shared` 保持只指上游 `holder` 共享工作区。`Access` 新增 `multi_sender: bool = False` 与只读属性 `checks_senders`（`is_shared or multi_sender`），`TurnIdentity` 同步新增 `multi_sender` / `checks_senders`。上述 Dalton 工作区的对话 `multi_sender` **一律为真（与当前是否共享无关，随甲次上线）**：单人对话发送人即本人天然通过；关共享或乙次退回甲次后，既有跨人轮次仍受保护（待确认轮次**主人不能替点 `403`，但主人可调 `/cancel` 按 `by="member"` 停止**）。
- **模型规则**：同事未手选模型且无对话保存模型的凭据时，以 `fall_back=True, clear_dead=False` 回退本人默认主对话模型；同事手选模型仅本轮生效（`thread_picks = None`），不改对话保存模型；主人选择照常保存。

**表 A：哪里改一行**（共 11 处上游文件，每文件一行；Dalton 渠道确认与模型回退在 `src/dalton/` 内同步）

| 上游文件 | 改动内容 |
|---|---|
| `src/server/services/shared_workspaces/access.py` | `Access` 加 `multi_sender`/`checks_senders`；`:445` 前挂 Dalton 准入钩子；`ThreadWatch` 对 `multi_sender` 复核该准入，不查 `thread_reach.hidden` |
| `src/server/services/shared_workspaces/turn.py` | `TurnIdentity` 加 `multi_sender`/`checks_senders`，驱动 `refuse_other_roles`、`message_sender`、`announced` |
| `src/server/app/threads/messaging.py` | 回放与 `/status` 走统一准入；重复请求/`refuse_others_turns`/排队署名/`refuse_others_retry` 读 `checks_senders`；`/cancel` 先判电脑令牌 `by="agent"` 再走 `stop_target`（未选中直返）；同事 `thread_picks=None` |
| `src/server/app/threads/feedback.py` | `:74,118` 由 `access.is_shared` 改读 `access.checks_senders`，执行 `refuse_others_review` |
| `src/server/app/threads/tasks.py` | `:169` 由 `access.is_shared` 改读 `access.checks_senders`（执行 `refuse_others_task` 与署名），删旧重复写检查 |
| `src/server/app/threads/crud.py` | 详情走第 1 条准入并投影发送人（不查 `thread_reach`）；删除仅限工作区主人或共享期创建者（不走 `_as_manager`）；持久模型 `PATCH` 仅限主人 |
| `src/server/handlers/checkpoint_handler.py` | `:552` 按 `checks_senders` 一律核对 `latest_turn_sender`（`src/dalton/channel_action_tokens.py:5708` 同改，随甲次上） |
| `src/server/services/history/replay/borrowed.py` | `:80` 对多人对话回放调 `name_turn_senders` 标注每轮实际发送人 |
| `src/server/handlers/chat/agent_run.py` | `:523` `wait_or_steer` 传 `shared=identity.checks_senders`；曾有同事发言的对话固定 `own_data=False` |
| `web/src/pages/ChatAgent/components/ChatView.tsx` | `:594` 消费服务端下发的可发言状态与归属控制输入框及确认/停止/重试按钮 |
| `web/src/pages/ChatAgent/hooks/useSharedThreadView.ts` | `:21` 对 Dalton 多人对话展示消息发送人署名与「他人轮次运行/待答」提示 |

**表 B：哪里不用改**（自动生效或天然隔离）

| 范围 | 原因 |
|---|---|
| 4 条 `SSE` 流、辅助维护、命令停止、唤醒取消、用量、派生与侧边对话准入 | 均直调 `thread_access` / `turn_access` 且不读 `access.is_shared`，前置准入与撤权自动覆盖（删除 `forks` 等处旧重复写钩子即可） |
| 上游 `holder` 专属分支（工作区删除、产物强制组织受众、可见性开关、按人已读/置顶、`_as_manager`） | `access.is_shared` 与 `workspace_access()` 均保持 `False`，天然零触发 |

> 行号：表 A `src/server/services/shared_workspaces/access.py:95-120,445,567-582`、`src/server/services/shared_workspaces/turn.py:63-78,109-135`、`src/server/app/threads/messaging.py:106,473,788,885,908,1799-1874,2021-2105,2308-2321,2473-2492`、`src/server/app/threads/crud.py:297-315,488,540-546,608`、`src/dalton/services/automation_thread_model.py:1874-1895`、`src/server/services/llm/thread_model.py:63-95,143-174`；表 B `src/server/app/threads/messaging.py:1626,1693,2358-2393,2649`、`src/server/app/threads/tasks.py:108,146`、`src/server/app/threads/commands.py:77`、`src/server/app/threads/wakeups.py:47-61`、`src/server/app/threads/usage.py:18`、`src/server/app/threads/fork.py:34,60,76`、`src/server/services/forks/service.py:107,178`、`src/server/app/workspaces.py:615,1215`、`src/server/app/artifacts/records.py:623,772,902`、`src/server/services/shared_workspaces/thread_visibility.py:45`。

### 3.3 个人记忆永久脱敏（乙次新增）、互信边界与外发拦截

- **个人记忆与资料（lane 839 + 乙次跨人永久切换）**：lane 839 已使新同事对话不带主人个人资料。乙次新增规则：**一条对话只要有同事发过言，此后永久不带任何人的个人记忆与资料（`own_data=False`），主人回来继续问也一样；首次切换那一刻重建一次提示词基线**。三项实现要点：① **混用两家模型的历史里 `SystemPinMiddleware` 先于 `ReasoningCompatibilityMiddleware` 运行**，切换重建 `STATE_BASELINE` 时须同步清空 `STATE_SYSTEM_PIN`，并将切换前绑定前缀的旧推理消息记入 `_unsent_thinking_ids`，防止旧系统提示词被固定层贴回或向绑定模型重放失配推理块；② **派生与侧边对话**：源对话已跨人则继承无个人资料状态，同事从主人纯个人对话派生或开侧边对话时，首轮/物化处须同样重建基线并清旧 `STATE_SYSTEM_PIN`（防源检查点冻结的主人基线漏入）；③ **已写入历史的 `baseline_restated` 行**：送模前须一并剥离切换前历史消息里 `baseline_restated`（及 `profile_changed`、`memory_changed:user`）持久行中的 `<user_profile>` 与 `memory:user` 段落。
- **连接器、保险库与外发拦截**：同机内部同事互信（已接受边界，商业数据源仍按发送人过滤）；**个人邮箱与日历除外**，`personal_integration_guard.py` 在乙次同批改读 `shared`。外发拦截由 `colleague_outbound_guard.py` 原样覆盖，同事回合禁外发并暂停 `keep_updated` 至主人在网页会话 `CAS` 确认。

> 行号：`src/harness/agent/agent.py:1680-1681,2030-2031`、`src/harness/agent/middleware/runtime_context/frozen_prompt.py:122,280,362`、`src/harness/agent/middleware/thinking_binding.py:31,80,114`、`src/harness/agent/middleware/runtime_context/baseline.py:381,605-670`、`src/harness/agent/middleware/runtime_context/restate.py:49,73-147`、`src/server/services/forks/materialize.py:61-130`、`src/dalton/services/personal_integration_guard.py:539-585,1336`、`src/dalton/colleague_outbound_guard.py:211-256,510-637`。

## 4. 方案比较与云盘关系

- **方案甲（推荐）vs 方案乙（迁到上游共享工作区）**：只读档、双通道、发起人排他这 3 条已消失；仍有 **6 条障碍**：非真人 `holder` 破坏业务真人归属；每工作区一容器撑爆内存（方案甲最多 4 台）；`HOLDER_POLICY` 禁个人连接器与自有机器；定时任务/渠道/外发确认失主；对话默认私密且缺跨区读拷与外发守卫；对象键按 `user_id` 分前缀不可逆。**暂不并开「新建公司项目用上游共享工作区」**，避免双套共享概念与额外容器开销。
- **可整删清单与否决方案**：整删 `DaltonCosSharingCard.tsx`、`dalton_user_sharing`、`cos_access`/`web_access`、`is_colleague_dispatch_enabled`、三角色排他、`tail_turn_no_new_work`、`share_audience.py` 平行分支、`_offered_thread_audiences` 及无生产调用的一次性脚本 `merge_duplicate_company_workspace.py`（含其单测与文档条目）。否决伪造 `HOST_MODE=platform`、双层共享开关与自建云盘。
- **云盘关系**：按 837 决定，个人与组织云盘第一版均不挂载到电脑，只走 `DriveRoute` 与网页 `/drive`。

> 行号：`src/server/database/shared_workspaces.py:34`、`src/server/services/shared_workspaces/service.py:183-192`、`src/server/services/account.py:235-243`、`src/server/database/blob_keys.py:42`、`web/src/pages/Settings/dalton/DaltonCosSharingCard.tsx`、`src/dalton/settings.py:692`、`scripts/dalton/ops/merge_duplicate_company_workspace.py:1`。

## 5. 数据迁移、甲乙两次上线与清理

**默认不共享**：没有记录就是不共享，新建工作区也不共享；只有以前设过网页共享的 37 个工作区保持共享。12-23 只读核对：现有 41 个跨人对话全部在这批已共享的 13 个工作区里，没有同事会失去正在用的对话；研究总监此后读不到同事没共享的工作区内容。

1. **甲次上线（迁移 `d093` + 历史归属检查先行，用户看不到变化）**：`d093` 给 `dalton_workspace_sharing` 加 `shared BOOLEAN NOT NULL DEFAULT FALSE`，把 `web_access = 'rw'` 且不是 `Home` / `former_home` 的行回填为 `TRUE`；现有共享弹窗保存时同步写 `shared`。§3.2 的 `checks_senders` 归属检查随本次上线。访问规则此时仍读旧列。
2. **乙次上线与回退**：全部访问入口（`get_workspace_sharing(_batch)`、`require_workspace_access`、`require_thread_access` / `reader`、`thread_access` 前置钩子、`list_team_workspaces`、`list_colleague_cos_workspaces`、派活与启动事务复核、`personal_integration_guard.py`）改读 `shared` 一列；同批切单开关界面、去个人页卡、启用多人发言与 §3.3 的跨人永久去个人记忆，更新 `settings-map.md` 与 `settings_registry.yaml`。保存时继续双写旧列（共享写 `'rw'`，不共享写 `'hidden'`）。**回退**：退回甲次代码即可，访问范围恢复为今天的规则，乙次留下的跨人轮次仍受 `checks_senders` 保护。
3. **稳定后清理（`d094`）**：删 `dalton_user_sharing` 与 `cos_access`/`web_access`，切净 `sharing.py`、`member_transfer_sql.py`、`members.py`、`member_purge_sql.py` 并整删 `merge_duplicate_company_workspace.py`。

**重复公司工作区提醒照旧**：同事新建公司工作区时，不论已有的那个是否共享，都提醒工作区名称与所有者；没有权限时提示请所有者开放共享（`src/dalton/coverage/dedup.py:351-377` 已是这样，候选范围由 `is_colleague_dedup_enabled()` 决定，不看共享状态）。乙次用测试固定这条，提醒只含名称与所有者，不含内容。

> 行号：`src/dalton/migrations/versions/d092_web_push_subscriptions.py:19`、`src/dalton/sharing.py:210,281,395,543,1179,1457,1621,1750,2754,2948`、`web/src/pages/ChatAgent/components/dalton/WorkspaceSharingModal.tsx:329,365-385`、`src/dalton/database/member_transfer_sql.py:658`、`src/dalton/database/members.py:238`、`src/dalton/database/member_purge_sql.py:367`、`src/dalton/settings_registry.yaml:1036-1068,1690`、`plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md:65`。

## 6. 分步计划

| 步骤 | 前置依赖 | 上线后用户看到什么 | 验收方法 |
|---|---|---|---|
| **第 1 步：组织身份与云盘发布顺序** | 同步 33 | 内部见组织名与组织链接受众；外部与单用户无组织信息 | `check_hooks.sh` 不增；`ACCOUNT_CONTRACT == 6`；账本 `previous_tier` 停用/外部移除无组织/故障语义；普通内部成员发组织云盘链接互访 |
| **第 2 步（甲次）：`d093` 与历史归属** | 无 | 无变化 | `d093` 升降级与回填数量（生产 37 行）；弹窗保存双写；`checks_senders` 单人对话无感通过 |
| **第 3 步（乙次）：单开关与多人发言** | 第 2 步 + lane 839 | 单开关弹窗、默认不共享、去个人页卡、同一对话里多人接力各记各账 | `pnpm typecheck` 与 `vitest`；未共享工作区全路径拒绝（含创建者捷径与研究总监列表）；重复工作区提醒对未共享的仍出现；双顺序测流断流/`status`/确认卡/重试/停止/同事选模不落库/跨人后主人回问永久无个人记忆（混模型+派生+`baseline_restated`）/退回甲次 |
| **第 4 步（收尾）：`d094` 清理** | 第 3 步稳定 | 无变化 | 升降级；全仓零残留旧表旧列、死开关与 `merge_duplicate_company_workspace.py`；跑通 §7 矩阵 |

## 7. 越权与回归测试矩阵

| 入口 \ 场景 | 外部成员 | 不共享（`shared=False`） | `True → False` 撤权 | `Home` 三类 | 个人邮箱/日历对话 | 本人正常操作 |
|---|---|---|---|---|---|---|
| **网页 / `SSE` / 分享 / `/drive`** | 内部区/`org` 云盘/组织链接 `404`；禁组织受众 `403` | 列表隐藏；直连（含创建者）`404` | 同事流断开、发言/确认/重试 `404`；主人可停不可代确认 | 他人 `403`/外部 `404`；替身 `404` | 他人 `404`；禁开分享 | 主人正常用 `shared=False` 与 `Home`；外部用本人区 |
| **研究总监** | 列表空；读写派活未找到 | 列表隐藏；按 ID 未找到 | 列表消失，读写派活未找到 | 排除并拒绝 | 排除并返未找到 | 主人研究总监正常读写本人 `shared=False` 区 |
| **分析师跨区读拷** | 他人区未找到 | 非主人未找到 | 落盘前复核拒写 | 无条件拒绝 | 排除并返未找到 | 主人跨本人两工作区正常读拷 |
| **远程 `MCP`** | 无内部区；`not_found` | 无此区；`not_found` | 同事令牌即 `not_found` | 他人 `not_found` | 非创建者 `not_found` | 主人令牌正常读写全部本人区 |
| **飞书 / Discord / 微信** | 群与内部区不可达；微信按 `allow_external` | 禁切入；已绑发消息 `404` | 下一条消息即拒 `404` | 群禁绑个人 `Home` | 群拒个人集成；他人 `404` | 主人私聊正常收发与调个人集成 |
| **定时任务与唤醒** | 跨区 `404`；禁碰公司任务 | 非主人禁建 | 遗留 `wakeup` 置 `disabled` | 仅绑本人 `Home` | 非创建者 `404` | 主人任务与公司系统任务正常执行 |

## 8. 用户已定（2026-12-23）

1. 存量与新建工作区都默认**不共享**，只有以前共享过的保持共享。
2. 研究总监读不到同事未共享的工作区；重复公司工作区的提醒保留，未共享的也提醒。
3. 外部成员自己的工作区去掉共享开关，只归本人。
