# 电脑命令行（`la`）开放设计

状态：第 3 轮定稿，只写设计不改代码

## 1. 结论总览

1. 两形态（Profile）由能力开关（Capability）`CapabilityId.COMPUTER_CLI` 默认开启沙箱（Sandbox）内 `la` 命令行（CLI，Command-Line Interface），应急留 `DALTON_CAP_COMPUTER_CLI=false`，`specs.py:67`。
2. 个人云盘（Drive）不挂载，直用上游提示词、参考页与备忘录（Memo）检出，传二进制或目录走 `la drive get / put`，`drive_support.py:31`、`drive.md.j2:1-22`。
3. 跨人任务在记录落库后、进沙箱前原地过期该机令牌并清 Redis 镜像，失败不进沙箱，不逐请求查库，`computer_token_core.py:293`。
4. 同事回合与系统账号 `system:dalton-company` 不暴露 `la`，4 个教 `la` 的技能按声明隐藏，删 YAML 开关、替代工具及关闭文案。

## 2. 现状

`dalton*.yaml`、`settings.py:224,701`、`eval.py:358` 叠两层开关，在 `cli_tokens.py:143`、`cli_token_sweep.py:58,104`、`principal.py:250` 关停；`Dockerfile.dalton:43` 未编 `la.mjs`，`docker-compose.dalton.yml:71` 用内存文件系统（`tmpfs`）遮 `/app/cli`，维护替代工具与关闭文案，且 `guards.py:269` 关盘。

## 3. 方案

### 3.1 单层能力开关、回退重建与两周清理
`specs.py:67-97` 注册 `CapabilityId.COMPUTER_CLI = "computer_cli"`，两形态默认 `True`，前端经 `payload.py:114`、`useCapabilities.ts:185` 直读。回退时改 `.env` 设 `DALTON_CAP_COMPUTER_CLI=false` 后重建后端容器，仅 `docker restart` 不重读 `.env`；`_principal()` 在读 5 分钟存活期（TTL，Time To Live）Redis 镜像前直回 `401`，令牌立失效，`principal.py:250`、`computer_token_core.py:31`。再跑 `revoke_computer_cli_tokens.py --yes`（核心形态进 `backend` 容器跑）清空当前与 `prev_token_sha256` 槽位并关满 5 分钟，`:45-102`。上线满两周没有关过，就删掉这个应急开关和关闭分支。

### 3.2 跨人任务启动即作废令牌与时序证明
1. **进沙箱前严格作废与重启恢复**：同机共用用户使 `0600` 令牌互读，不按发起人发令牌，`cli_tokens.py:45,213`。`cli_tokens.py:67-75` 的 `KIND` 复用 `livefs/cache.py:16` 的 `invalidation_client`，防止进程启动连不上 Redis 时把无缓存客户端当作清除成功。跨人回合在 `begin_run` 后、`acquire_session` 前，跨人子代理在 `sr_db.start_task_run` 后、进沙箱前，调 `computer_token_core.revoke` 原地过期双槽位并删 Redis `:auth`、增 `:gen`，不用吞错删行的 `cli_tokens.revoke`；报错或抛 `RevocationPending` 即拒进沙箱，子代理照 `subagent_run_coordinator.py:255-285` 的 `lane_open` 失败分支标为失败收尾再拒，不留永久进行中记录，`agent_run.py:1001,1260`、`subagent_run_coordinator.py:180`、`cli_tokens.py:196`、`computer_token_core.py:104,293-305`。`report_back/restart.py:229-233` 改为 `run_user_id` 非空就一律用它，防同事回合进图后重启以主人身份续跑绕过作废。
2. **原地过期且留 `attempted_at`**：定时补写 `claim_due` 只扫已有行，故原地过期不删行，`computer_cli_tokens.py:177-216`。跨人启动作废与 `keep()` 铸后作废共用同一过期语句：置 `expires_at`、`updated_at` 为 `'epoch'`，清 `prev_*` 和 `held_by`，保留 `attempted_at` 沿用 5 分钟间隔，使并发 `save_token` 比对失败并避开 2 分钟 `MINT_SETTLES`，`:90,136,212-215`、`cli_token_sweep.py:29-33`。
3. **`keep()` 铸后按摘要作废与不加铸前查询**：`cli_tokens.keep()` 铸出后、写沙箱前查一次 `computer_has_active_cross_user_run`，为真或失败即按摘要比对只过期刚铸出的那一枚并清镜像、不写沙箱，防迟到清理作废后来补发的主人令牌，`cli_tokens.py:165-178`、`colleague_outbound_guard.py:689`。不加铸前查询：安全靠铸后查询闭合，省不掉铸后查；常规 30 分钟续期一次，加铸前查多一次查库，而跨人期未写沙箱的密钥仅在内存且巡检限频 5 分钟，无泄漏面，`cli_tokens.py:43`、`cli_token_sweep.py:28`。
4. **查询条件与移交无空档**：`computer_has_active_cross_user_run` 补 `command_runs` 分支，按实际电脑编号查 `computer_id = %s AND status = 'running' AND user_id <> '' AND user_id <> %s`（索引 `idx_command_runs_due`），实时挂载（LiveFS）同步受益，`colleague_outbound_guard.py:638`、`090_command_runs.py:61,80`、`app/livefs.py:56`。移交后台时 `HandOff._write_row` 先提交 `command_runs`，外层回合后结束 `in_progress`，无空档，`command_handoff.py:788-814`；子代理命令结束杀进程组，`execution.py:428`；等待期 `wakeups` 不算活跃，到期或命令回报进沙箱前先写新回合记录并作废令牌，`082_wakeups.py:75`、`wakeups/delivery.py:355`、`report_back/command.py:155`。
5. **四时刻时序证明**：设跨人记录提交为 $t_1$、作废完成为 $t_2$，$t_1 < t_2$ 后进沙箱；并发 `keep()` 提交为 $s_1$、铸后查询为 $s_2$，$s_1 < s_2$ 通过才写沙箱。若 $s_1 < t_2$，$t_2$ 在 $s_1$ 后过期双槽位并清镜像；若 $t_2 < s_1$，由 $t_1 < t_2 < s_1 < s_2$ 知 $s_2$ 必见 $t_1$ 记录而作废不写。两种交错都无可用令牌进沙箱。
6. **主人侧恢复与可读提示**：同事任务期主人调 `la` 得 `401`，结束后由下次回合或约 5 分钟巡检补写恢复，`workspace_manager.py:467`、`cli_token_sweep.py:28`。`la` 在 `tokenFile` 模式遇 `401` 重读重试一次后直印 `detail.message` 且无个人登录提示，`cli/src/credentials.ts:279`、`cli/src/http.ts:176,250`；在 `_computer_principal` 的 `Refused` 慢路径查到跨人任务在跑时回中文停用与恢复提示，正常请求零开销，`principal.py:161`。已建只读服务端事件流（SSE，Server-Sent Events）和等待审批请求按原语义走完，不逐帧检查。

### 3.3 回合隔离与声明式技能隐藏
`computer_cli_guard.py` 提供 `is_turn_cli_available(*, user_id, is_cross_user)`，仅在 `COMPUTER_CLI` 开启、非跨人且非 `is_company_system_user` 时为真，`company_automations.py:108`。同事回合、群聊同事触发与系统账号均使该值为假并同样传给 `SubagentCompiler`；系统账号在 `principal.py:224,242,441` 已拒且 `keep()` 不签发，模板与基线隐去 `la skills save`、`la vault request`、`la models list`，跨人回合关 `<drive_system>` 并同步不挂 `messaging` 工具组，`orchestrator.ts:958`、`langalpha_doc.md.j2:10`、`security_policy.md.j2:31`、`baseline_model.md.j2:10`、`baseline.py:635`、`task_model.py:36`、`task_actions.py:912`、`agent.py:610,1251,1878,1904`、`compiler.py:201,427`。

核对源码，`langalpha-doc`、`chart-layout:16`、`org-catalog:12`、`org-admin:9` 均教 `la`，`knowledge-base` 已随关闭的 `knowledge_bases` 隐藏，`skills/registry.py:157`。在 `plugins/dalton/skill_overrides.yaml` 为这 4 个技能声明 `requires_turn_cli: true`，一处声明两处生效：部署级作 `dalton_registry.py:436,460` 条件，`COMPUTER_CLI` 关闭时 `/api/v1/skills`（`app/skills.py:144`）不列出；回合级经 `turn_skill_registry`（`dalton_registry.py:317`、`skills/registry.py:490,522`）覆盖 `agent.py:895` 与斜杠命令检测 `request_prep.py:1006`，核心代码不写技能名。本人机器人助手（Bot）与私聊回合正常可用，`cli_approval` 限网页点批，30 分钟超时退出，`config.dalton.yaml:60`、`cli_approvals.py:45`、`cli_approval/core.py:39`。

### 3.4 工具分工、单份镜像产物与前端审批
- **工具分工**：消息目标改回 `la message targets / agents`，省两份参数结构（JSON Schema）；研究总监（Chief of Staff）留 `CHIEF_OF_STAFF_TOOLS` 不写 `la workspaces / threads`，`chief_of_staff.py:42,318`、`chief_of_staff.md.j2:85`；分析师跨区留 `colleague_workspace`，发消息与自动任务留既有工具与 `.agents/user/automations/*.json`，不教 `la threads send`、`la <app>`、`la automations`，`colleague_workspace_tools.py:538`。
- **单份镜像产物与漂移清单**：`Dockerfile.dalton` 新增阶段沿用同文件 `chart-render`（`:7`）的 `node:24-alpine`，构建只调 `cli/package.json:24` 已有的 `pnpm run build`，把同一产物的 `dist/la.mjs`、`sandbox/shim`、`sandbox/identity.json` 拷入 `/app/cli/`，供 `src/config/cli.py:13,40`、`sandbox/_shared.py:423-430` 下发；`docker-compose.dalton.yml:58-72` 的 `volumes: !override` 替换整个列表，保留 `docker-compose.yml:126-156` 与 `:58-63` 全部既有挂载，只去掉 `./cli` 和遮挡它的 `tmpfs`。`cli` 纳入 `openclaw_admin.py:29`、`Dockerfile.dalton:203`、`deploy_main.sh:1680`，`cli` 与 `revoke_computer_cli_tokens.py` 加入 `package_release.sh:185-226`。`Dockerfile.sandbox:20,104` 免重建；存量电脑重连按 `internal_packages` 哈希同步并写令牌，`assets.py:397,1009`、`_mcp.py:279`。
- **前端审批**：`CliApprovalHost.tsx:37`、`App.tsx:463`、`Caddyfile:145,196` SSE 已就绪，仅在 `cliApprovals/copy.ts:146` 补 `computer_archive` 词条，`archive_http.py:467`。

### 3.5 不处理的边角
同事进程抹 `LIVEFS_CALL_ID` 潜伏到任务结束后执行命令，或命令转后台落库前后端崩溃致进程遗留，均属同机共用用户边界，`colleague-agent-access.md` §11.1；已关特性的 `la groups / spaces / knowledge`、`la automations delete` 缺版本体返 422（`automations.py:827`）、已建只读流与等待审批逐帧复查不处理。

## 4. 权限核对表与边界收口

1. **读取边界收口与列表过滤**：电脑令牌一律读不到同事工作区及其对话，也一律读不到带 `has_personal_integration_data` 的对话（去掉 `CliCall.thread_id` 相同放行的例外，调用编号同机可借用）；同一 Dalton 函数提供条件，无权资源维持既有拒绝语义。
   - **单目标路由**：接入 `principal.py:394-415` 的 `_computer_limits()`，覆盖 `workspaces.py:461-1185`（`:390` 仅查本人库 `workspace.py:1290`）、`threads/crud.py:105,284-591`、`threads/messaging.py:336,1612-2613`（含 `messages/stream`、`replay`、`status`、`context`、`turns`、`retry`、`stream`）及 `automations.py:331,441` `delivery-options`；另在 `crud.py:252` `by-handle`、`messaging.py:320`、`turns.py:38,181,218` 短接入。
   - **列表分页和计数前过滤**：对 `lac1.*` 由同一函数在分页和计数前过滤 `GET /threads`（带与不带 `workspace_id`，`crud.py:105,180,207`、`threads_read.py:182,294`）、`GET /threads/{id}/side-chats`（`fork.py:76`、`threads_read.py:161`）、`GET /message-agents`（`agent_targets.py:24`、`agent_messages.py:110,141`）、`GET /automations`（含 `saved_from_thread_id`，`automations.py:253`、`automation.py:571`）与自动化执行列表（`automations.py:329,1086`、`automation_executions.py:1177`）。
2. **转交边界与渠道绑定对话**：在发送 `turns.py:114`、重试 `:171`、自动任务 `:218` 及 `restore / rollback` `automations.py:842,859`、`automation_recycle.py:1697,1731`，按请求自带 `CliCall` 复用 `is_run_outbound_blocked` 与 `check_personal_thread_dispatch_allowed`，不扫同机回合，`colleague_outbound_guard.py:388`。`la threads send` 发往渠道绑定对话须与 `message_agent` 一致调 `is_channel_bound` 回 `403`，防污染外部会话或触发渠道监听推向群聊绕过外发守卫，`agent_messages.py:326`、`stop_notice_guard.py:88`。
3. **`SCOPES` 与专属接口核对**，`cli_tokens.py:48-56`，删去工作区更新、空白建对话、分叉数、自动化落点、`app_cli` 与云盘多余守卫：

| 权限域 / 接口 | 既有拦截与行为 | 补齐 |
|---|---|---|
| `workspaces` / `threads` | 建删归档过审批；跨区发回合过审批或限 6 次，`agent_message_cli_cap.py:20` | §4.1、§4.2、归档词条 |
| `automations` | 公司任务读 403、写要会话、触发 404，`company_automations.py:807,814`、`automation_executions.py:2103` | §4.1、§4.2 |
| `messaging/skills/computers/data` | 仅本人资源；`/apps/{app}/cli` 404；无确认卡 `turn_origin.py:55`；移除归档过审批 | 无 |
| `drive` / `cli/vault` / 专属接口 | 清历史拒令牌 `drive.py:725`；外部禁分享 `drive_links.py:81`；密钥不回明文且写过审批 `cli_vault.py:55,76`；团队设置、`search.py:37`、`report_delivery.py:3698` 要会话 | 无 |

## 5. 删除清单与保留清单

- **删除**：① 开关、阻断与调用方：`dalton.yaml:23-28`、`dalton.core.yaml:21-22`、`settings.py:224-237,410,701-706`、`eval.py:356-362`、`capabilities.py:34,176` 重导出、`guards.py:269-270`、`payload.py:126,147`、`dalton_registry.py:54,432-458`、`useCapabilities.ts:116-382`、`LayoutPicker.tsx:6,37,172`，及先迁再删旧读取的 `prompts/loader.py:246-257`、`baseline.py:635-639`、`task_model.py:36-50`、`task_actions.py:912-921`、`agent_runtime/part.py:130,191,208`；② 替代工具：`messaging_targets.py:1-165`、`part.py:130,191`、`messaging/tools.py:936-939`、`conversation.py:440-449`、`channels.py:109-110`，恢复 `chat.md:4,28-29` 的 `la message` 并留第 4 行 `DALTON_CAP` 渠道名单；③ 关闭文案：`thread_handles.py:171-181,195-216,253-302`、`services/thread_handles.py:239`、`thread_output.py:543`、`message_targets.py:273`、`content_assembly.py:317-319,336-367,403-435`（`392-402` 与 `drive.md:3-10` 留到开盘步再删）、`test_computer_cli_tokens_off.py`、`test_side_chats_db.py:244-707`、`personal-drive.md` 原 §2.5。
- **保留与收口**：① `thread_handles.py:19-21,29-155,225-250` 短链与命名空间；② 研究总监 `send_message` 工作区固定为 `manage_workspaces(action="list")`，`messaging/tools.py:686,850`；占位、回报尾注与委派固定为 `manage_threads`、`agent_output`，归入 `cos-settings-tools`，`part.py:208`、`dispatch.py:858`、`executor.py:1041`；③ `should_quote_side_chat_attachment` 留共享侧聊、跨人回合、私密对话走引用全文，`thread_handles.py:218`、`transcript_output.py:225`；④ `share_redaction.py:92-93` 脱敏，模板与 §3.3 各处接 `is_turn_cli_available`，留 `revoke_computer_cli_tokens.py`。

## 6. 分步计划（每步单独上线正常启动）

| 步骤 | 改动范围 | 可见变化 | 验收方法 |
|---|---|---|---|
| **1. 服务端守卫** | 注册 `COMPUTER_CLI` 默认关；落地 §3.2（作废入口只在 `COMPUTER_CLI` 开启时执行）与 §4 | `la` 仍关 | 单测验过期、`keep()` 摘要互斥、读写与列表过滤；同事回合已进图后被重启，续跑仍是同事身份并作废令牌 |
| **2. 迁走调用方** | 签发、鉴权、巡检、能力、提示词与 §5①、`SubagentCompiler`、`skill_overrides.yaml` 及依赖开关的关闭文案一起改读新能力并保持关；只收口无关开关的固定文案与归档词条；直删 `guards.py:269-270` | 补归档词条 | 单测与 `pnpm typecheck` 验跨人及系统无 `la`、`requires_turn_cli` 两处生效 |
| **3. 开启与打包** | 默认开 `COMPUTER_CLI`；按 §3.4 打包 `/app/cli/`、留全部现有挂载仅去 `./cli` 与 `tmpfs`、加漂移与打包清单；删替代工具与关闭文案（只删 `content_assembly.py:317-319,336-367,403-435`） | **电脑 `la` 可用** | 对比改前改后 `docker compose config` 挂载，连上一台存量电脑实测下发与作废恢复，过漂移与打包测试 |
| **4. 删旧开关** | 迁净后删 `dalton*.yaml`、`settings.py`、`eval.py`、`capabilities.py` 重导出、`dalton_registry.py` 旧开关、读取函数、`requires_switches` 与旧单测 | 代码收净 | 搜 `is_computer_cli_tokens_enabled`、`runtime_switch_enabled`、`DALTON_COMPUTER_CLI_TOKENS_ENABLED`、`requires_switches` 零命中，`ruff check` 与单测过 |

## 7. 隔离环境实测清单

主人 A（共享区 W1、私密对话 `T_mail`、渠道对话 `T_chat`）、同事 B、外部成员 E（云盘仍关返 `404`，云盘读写移至开盘步）：
1. **主人与下发**：A 连上存量电脑发回合拿 `la`，跑通 `la workspaces list`、`la threads list`、`la message targets / agents`。
2. **跨人作废、重启与复制令牌**：A 先出令牌，B 在 W1 发含子代理与后台 20 秒命令的回合（另测进图后重启续跑），提示词与 4 技能隐藏，容器跑 `la threads list` 回 `401`，A 并发跑 `la` 见中文提示；任务期间复制的令牌在任务结束后再用仍回 `401`；A 下次回合或 5 分钟巡检恢复。
3. **补签与开跑并发**：并发跑 `cli_tokens.keep()` 与跨人任务启动，无可用令牌写沙箱。
4. **边界与回退**：B 查 W1、A 用令牌读 `T_mail`（含同对话、`by-handle` 及 §4.1 五类列表）均拒或过滤，染色回合 `la threads new -w home`、`T_mail` 外传、`la threads send <T_chat>` 及染色 `restore / rollback` 均回 `403`；`la vault request` 与归档弹中文审批；改 `.env` 设 `DALTON_CAP_COMPUTER_CLI=false` 重建后端容器立回 `401`，跑 `revoke_computer_cli_tokens.py --yes` 清表。

## 8. 需要用户决定的点

没有。
