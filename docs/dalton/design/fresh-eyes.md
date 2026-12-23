# 「独立回答」功能设计

## 1. 结论总览

在每条助手主回答底栏的赞、踩按钮旁，通过上游改动标记 `DALTON-HOOK(fresh-eyes)` 挂入「独立回答」按钮（`MessageBubble.tsx:557`），点开弹层带入本轮问题、引用与已授权附件（可修改或移除），并复用输入框的模型与思考强度控件（`chat-input.modelPicker.tsx:144`）。服务端**不建对话线程、不进回合表、不开工作区电脑**，而是在 Dalton 独立表里落一行记录，由 `src/dalton/fresh_eyes/` 自建无检查点的最小单轮图直调只读外部数据源（`ResearchHostClient.call_tool`，`src/dalton/mcp_gateway/research_client.py:371`），经内存库 Redis 事件流在原回答下方流式展开且绝不覆盖原回答；完成后点「对照两份回答」走现有发消息通道（`ChatView.tsx:781`）把两份回答一并交给主代理对照。

## 2. 用户看到的样子

1. 用户点击主回答下方赞、踩旁的按钮（图标取自 `lucide-react` 图标库）打开弹层：上方原样填入本轮问题与其中的引用、附件（不能直读的附件标明「这份附件无法带入」，可一键移除），下方选择模型与思考强度（记住上次选择；首次预选与原回答不同厂商的模型，无异厂商模型时留空待选，思考强度取该模型默认值），点「开始」。
2. 原回答保持不变，正下方展开卡片，标明「独立回答 · 未参考本对话和内部研究」、所用模型与思考强度以及针对的问题（改过则标「问题已修改」）；正文与工具调用流式输出，支持同一条主回答下多份并存，刷新页面按父对话一次查出恢复。
3. 回答完成后，用户点击卡片底部的「对照两份回答」，主对话以用户身份发出一条附带主回答与这份独立回答引用块的可见消息，交由主代理输出分歧、独特观点与共同判断。

```text
[桌面 >=768px(像素)]      [手机 <768px]
| [源][复][赞][踩][独立] || [复][赞][踩][独立]  |
| +- 浮层 --------------+|| +- 底部弹窗 -------+|
| | 问题(可改)+引用/附件||| | 问题框(36px)+附件||
| | [异厂商·强度][开始] ||| | [异厂商·强度][始]||
| +- 独立#1·未参内研 ---+|| +- 独立#1·已修改 --+|
| | 正文... [对照两份]  ||| | 正文.. [对照两份]||
```

| 界面元素 | 复用组件与参照位置 | 各状态表现 |
|---|---|---|
| 入口按钮 | 复用操作栏 `ACTION_BUTTON`、`ICON`、`QUIET_INK`（`MessageBubble.tsx:78-80`），懒加载接入同 `ForwardReplySlot`（`ForwardReplySlot.tsx:19`），保证 44px 触控热区且触屏常显。 | **等待**：显示加载圈、计时（`runCard.tsx:86,174`）与「停止」。**流式**：复用光标 `TurnLiveMark.tsx:31`、推理折叠行 `ReasoningRow.tsx:1` 与工具行 `ToolCallRow.tsx:1`。 |
| 配置弹层 | 桌面用浮层 `Popover`（`popover.tsx:43`），手机切底部弹窗 `Dialog`（`BotsPanel.tsx:235,252`，高度用动态视口高度 `dvh`）配 `ComposerPopoverHost`（`chat-input.composerPopover.tsx:39`），复用编辑框 `EditMessageField.tsx:1`、选模器 `ModelPicker`（`chat-input.modelPicker.tsx:144`）与强度栏 `ModelTuning`（`chat-input.modelTuning.tsx:33`）。 | **完成**：底部显示来源胶囊 `ThreadTurnTail.tsx:64`、复制、发送到渠道、重新生成与默认按钮 `Button`（`button.tsx:10`）「对照两份回答」。**出错 / 已中断**：保留已生成正文，渲染错误或中断提示（`MessageBubble.tsx:698`）与「重试」。 |
| 回答卡片 | 外框用主题变量 `--color-bg-subtle`、`--color-border-muted`，头部含模型标签（`MessageBubble.tsx:595`）、徽章 `TagBadge` 与折叠容器 `FoldPanel.tsx:16`，正文复用标记文本 `Markdown` 分段组件（`MessageBubble.tsx:644`）。 | **停止**：调独立回答停止接口，保留已输出正文并标 `StopChip.tsx:22`。**多份并存**：按 `#1`、`#2` 纵向排列且互不覆盖，刷新按父对话批量查表恢复。 |

## 3. 现状

1. 主对话链路（`src/server/handlers/chat/agent_run.py:1`）每轮都会获取工作区电脑（`computer_acquire.py:70`），同机工作区共用系统用户与虚拟文件挂载 `LiveFS`（`src/harness/core/sandbox/AGENTS.md:3`），对话分叉 `forks`（`src/server/services/forks/service.py:100`）也会复制父历史（`thread_fork.py:95`）与草稿夹（`agent_run.py:1369`）。
2. 服务端已具备无电脑直调基础：研究宿主直调客户端 `ResearchHostClient.call_tool`（`research_client.py:371`，含专家访谈库 `guidepoint.py:408`）、调用令牌签名 `sign_caller_token`（`src/dalton/sandbox_caller_identity.py:210`）、服务进程（worker）本机 Claude Code 启动器 `LocalLauncher`（`src/harness/agent/claude_code/launcher.py:422`）以及非回合模型用量持久化 `between_turns`（`src/server/services/persistence/between_turns.py:44`）。

## 4. 方案

1. **独立表存储（否决隐藏子线程与分叉）**：隐藏子线程会被全文检索索引、转录导出、未读角标、消息推送、近期动态与空闲压缩等十几处按普通对话处理，漏排一处主代理就会提前读到独立回答，且通用 `/retry`、`/messages` 接口也会把它带回主代理路径，故予否决；`forks` 专拷父上下文且仍起电脑，同样否决。改为在 Dalton 迁移链（`src/dalton/migrations/versions/`）新建 `dalton_fresh_eyes_runs` 表，一行即一份独立回答：`fresh_eyes_id`（主键）、`parent_thread_id` 与 `parent_response_id`（外键关联 `conversation_responses(conversation_response_id) ON DELETE CASCADE`，随父回合与父对话删除自动级联，`migrations/versions/001_initial_schema.py:337`）、`parent_turn_index`、`user_id`（点击者）、`current_attempt_user_id`（本次执行的实际账号，新建与重试时写入，供 Claude Code 并发计数按执行人与执行锁统计）、`question`（含引用块）与 `question_modified`、`attachment_refs`、`model_name`、`reasoning_effort`、`current_attempt_id`（每次执行一个新编号）、`status`（`in_progress / completed / cancelled / interrupted / error`）与 `cancel_requested_at`、`reply_text`、`process_items`（推理与工具行）、`sources`、`error`、`usage`、`created_at / completed_at`。建 `(parent_thread_id, parent_turn_index, created_at)` 索引，刷新对话时按父对话一次查出全部记录。
2. **无检查点运行、多进程流式与原地重试**：`src/dalton/fresh_eyes/runner.py` 用 `create_agent`（`src/harness/agent/agent.py:2050`）构建 `checkpointer=None, store=None` 的最小单轮图，只挂独立提示词与只读工具。流式帧由服务端事件流生成器 `RunSSEProducer`（`src/server/services/runs/sse_producer.py:191`）产出，经 `stream_append_with_retry` 与配额守卫 `StreamQuota`（`src/utils/cache/stream_append.py:152`、`src/utils/cache/stream_quota.py:28`）写入 Redis 流 `fresh_eyes:stream:{current_attempt_id}`；任意 worker 上的看流接口通过 `XREAD BLOCK` 从头续读，前端直接复用现有流式渲染组件。执行 worker 先取得数据库会话咨询锁再把行标为运行中，并在运行期间持有 `advisory_key("fresh_eyes", fresh_eyes_id)`（`src/server/database/sql_fences.py:177`）；停止请求落到任意 worker 时先写 `cancel_requested_at` 再经共享发布订阅池 `get_shared_pubsub_client`（`src/utils/cache/pubsub_pool.py:87`）跨进程通知（辅以 5 秒库表轮询兜底，同 `src/server/services/runs/cancel.py:66,144`）。完成、停止、超时与优雅排空（`restart_drain.draining()`，`src/server/services/runs/restart_drain.py:55`）均在 `finally` 把已有正文与过程落表并标终态；进程崩溃遗留的 `in_progress` 行在读取时一旦探测咨询锁已释放，即从 Redis 流回收已缓冲文本并原子标为 `interrupted`（「已中断」）。**重试选在同一行上原地重新开始**（仅对 `error / interrupted / cancelled` 行原子清空旧正文与错误、换一个新的 `current_attempt_id` 并更新 `current_attempt_user_id` 后重跑；预算预留、用量和流都用执行编号，所以重试有自己的预留和用量记录）：卡片序号与位置不变，不留半截废卡，用户想换模型另跑一份则点主回答入口新增一行。
3. **点击者准入与非回合扣费**：核查现有非回合模型记账有两条路：单次调用 `LLMService.complete`（`src/server/services/llm/service.py:85`）经 `dalton_complete`（`src/dalton/llm/complete.py:2028,3344`）写 `dalton_llm_journal`；多步非回合调用（如对话建议 `_from_thread` 与维护压缩，`src/server/handlers/prompt_suggestion.py:224-237`、`src/server/handlers/thread_maintenance.py:673-683`）经 `admit_resolved_config` 准入，并用 `tracked_calls` 写 `conversation_usages`（其 `conversation_response_id` 无回合表外键约束，`001_initial_schema.py:364`）。独立回答选后一条现成多步路径：启动前对点击者调 `admit_resolved_config(user_id, config)`（`src/dalton/budget/gate.py:147`，覆盖团队现金、订阅名义额度与个人密钥日上限），运行中挂 `maybe_build_local_run_gate`（`src/dalton/budget/gate.py:426`，`run_ref=current_attempt_id`，新增可选参数 `kind`，独立回答传 `"task"`：沿用逐次模型调用前的额度检查（`src/dalton/llm/model_resilience_dalton.py:2376`），触顶时抛 `CreditStopError`，运行器保存已有正文并把卡片标为额度不足；`credit_ledger.heartbeat` 未命中回合表仅返 `False`，`src/server/database/runs/credit_ledger.py:45`），结束或中止时在 `tracked_calls`（`between_turns.py:44`）的 `finally` 调 `UsagePersistenceService.persist_usage(response_id=current_attempt_id, charged=True)`（`src/server/services/persistence/usage.py:263`，写入点击者 `user_id` 与 `token_usage["between_turns"]="fresh_eyes"`，不走按工作区所有者记账的 `between_turns.recorded`）。用量先落库，再释放租约。租约释放后由 `reconcile_reservations_sql` 现成的无回合分支（`orphan_released`，`src/dalton/database/budget.py:608`）及未预留汇总（`src/dalton/database/budget.py:864,1098,1118`）自动结算，预算与账本代码零改动。
4. **单轮输入、附件、首次选模与 Claude Code 运行**：
   - **单轮输入与父回合附件**：弹层原样带入该轮文本（含引用块，`web/src/components/ui/chat-input.wire.ts:74,83`），不做模型改写，文中路径字面不读工作区文件。附件只允许引用父回合 `conversation_queries.metadata["attachments"]`（`agent_run.py:768`）已授权的条目：当前所选模型支持的图片与 10 MB 以内便携文档 `PDF`（`INLINE_UNSAVED_PDF_MAX_BYTES`，`src/server/utils/multimodal_context.py:37`）走现有原生内容块（`inject_multimodal_context`，`multimodal_context.py:296`）；文本类文件（`text/*` 及 `.md/.csv/.tsv/.json/.yaml/.xml/.py/.sql/.txt` 等）由服务端读成 UTF-8 文本放入用户消息；超 10 MB 的 PDF、所选模型不支持的多模态文件及其他二进制文件在弹层标明「这份附件无法带入」，用户移除后即可开始。
   - **首次选模与偏好存储**：用户上次选择存入关系库 `PostgreSQL` 的 `user_preferences.other_preference.fresh_eyes`（`src/server/database/user.py:777,975`、`web/src/hooks/usePreferenceKey.ts:92`）。首次打开读取主模型选择器目录（`useModelPickerOptions`，`web/src/hooks/useModelPickerOptions.ts:23`），以原回答实际运行模型 `turnModel`（`MessageBubble.tsx:594`）所属厂商分组（`catalogBrandOf / modelGroups`，`web/src/lib/modelGroups.ts:55,66`）为基准，预选第一个可用的异厂商模型，思考强度取该模型默认值（`resolveTuning`，`web/src/lib/modelTuning.ts:222`）；无可用异厂商模型时留空让用户自选。
   - **Claude Code 模型无电脑运行**：复用 `claude_code_graph`（`src/harness/agent/claude_code/agent.py:157`，`checkpointer=None`）、`LocalLauncher`（`launcher.py:422`）及 `require_runnable` 凭据与套餐准入（`src/server/services/llm/claude_code.py:293`），放置判断不绑父工作区（`workspace_id=None`）。核对实际返回：`cloud_placement(user_id, None, token=True)`（`src/server/services/claude_code/hosted.py:458`）在 `cloud_runs_in()=="worker"` 时校验本机策略与保存令牌后返 `OnCloud(Hosted("saved_token"), None)`；在 `cloud_runs_in()=="sandbox"` 时因 `computer=None` 跳过规格校验仍返 `OnCloud(..., None)`；在云端不跑 CLI 时走 `own_cli_computer` 返 `OnOwn(computer, picked=True)` 或 `Refused`。随后 `off_computer_launcher(admitted, user_id=user_id, workspace_id=None)`（`src/server/services/claude_code/launchers.py:148`）仅在 `cloud_runs_in()=="worker"` 的 `OnCloud` 下返回 worker 本机 `LocalLauncher`（工作目录隔离在 `/tmp/langalpha-claude/<current_attempt_id>`）；在 `"sandbox"` 下因 `runs_off_computer`（`hosted.py:166`）为假返回 `None`；在 `OnOwn(picked=True)` 下返回用户自有电脑的 `SSHLauncher`（会接触自有电脑文件与会话，独立回答禁用）。因此仅当部署具备 worker 本机执行位置（`rows_available()` 且 `cloud_runs_in()=="worker"`，由独立回答接口按服务端放置结果返回是否可用，前端不自行推断）时模型列表才列出 Claude Code 模型，否则直接隐藏。
5. **工具直调与 `tier="external"` 混合库过滤**：核心公开只读工具（见 §6）直接绑定；研究宿主连接器不新增 `fresh_eyes_access` 插件字段与新令牌字段，统一按现有 `external_readable` 声明（`src/dalton/research_host/connector_registry.py:60`、`src/dalton/research_source_access.py:828`）挂载，由 `ResearchHostClient.call_tool`（`research_client.py:371`）直调，调用令牌经 `sign_caller_token`（`sandbox_caller_identity.py:210`）签发 `tier="external"`，同时 `quota_user / quota_tier` 填点击者真实身份与档位（`verify_caller_token_live` 实时钳制，`sandbox_caller_identity.py:402`）。此时卖方报告与业绩会库（`scripts/dalton/research_runtime/host_connectors/alphaengine.py:263,277,937`）的 `_is_record_externally_allowed` 与参数收窄立即生效，日配额仍计入点击者本人真实档位；为此 `verify_caller_token_live` 要改一处：`tier` 照旧只降不升，`quota_tier` 改按 `quota_uid` 在数据库里的实时档位钳制，不再用主动降低后的 `tier` 二次压低（`sandbox_caller_identity.py:402`），并让 `ResearchHostClient.call_tool` 能传入 `tier`、`quota_user`、`quota_tier`；`company-wiki`（`src/dalton/research_host/wiki_store.py:2326`）与 `office`（`host_connectors/office.py:86`）因 `external_readable=False` 自动拒绝。**销售笔记库（`sales-notes`）最小改法**：该库虽声明 `external_readable=True`（`host_connectors/library_connectors.py:1214`），但嵌入式库 `SQLite`（`vectors.db`）混有原始邮件、晨晚报摘要（`chunks` 表 / `digest:<id>`）与手工转发笔记（`email_chunks` 中 `doc_key LIKE 'manual:%'`，`scripts/dalton/research_runtime/scripts/research_library.py:649,685,728`），外部成员原本因后台覆盖关闭或混库而不可单读原始邮件。最小改法为：① 在 `library_connectors.py` 与 `research_library.py` 共用同一个外部原文判定（当 `CURRENT_CALLER_IDENTITY` 非 `is_internal_or_admin` 时，锁死 `layer='raw'` 禁 `chunks / digest:`，并统一加 `KEY_SQL NOT LIKE 'alphaengine:%' AND KEY_SQL NOT LIKE 'manual:%'`），使 `search`（含混合、语义与关键词）、`list` 与按编号直读 `read`（含 `/mcp/sales-notes` 与 `/mcp/federated`）共用同一判定；对非内部身份关闭该库的配图检索，并在 `WikiStore.read_image` 与 `search_images`（`src/dalton/research_host/wiki_store.py:825,725`）拒绝 `source="sales-notes"` 的图片，手工转发的截图因此读不到；② 研究宿主 `is_source_external_readable`（`src/dalton/research_host/app.py:449`、`federated.py:424`）对真实外部账号（`effective_quota_tier=="external"`）继续执行后台 `DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE` 覆盖，对内部成员发起的独立回答（`tier=="external"` 且 `effective_quota_tier in ("internal","admin")`）按连接器代码 `external_readable` 默认值放行。首版不开电脑、不跑代码与子进程 `stdio` 工具；以后需要计算时可加一台不挂任何内部文件的空白隔离电脑，本版不设计、不留抽象。
6. **系统提示词**：独立回答用自己的一份提示词文件，主代理 `system.md.j2` 的任何一段都不原样进入。正文如下，另加可用工具说明、当前日期时间、用户的语言和时区：

   > 请独立回答用户的问题，结论和分析角度由你自己决定。
   > - 涉及最新股价、财报、预期或事件时，先用工具查证；价格等实时数据必须现查。查不到就直接说明。
   > - 关键事实和数字附来源与日期，写清期间、单位和口径。
   > - 区分已核实的事实、公司或他人的说法，以及你自己的推断。
   > - 不编造来源、数据、引文或市场一致预期。
   > - 用户问题里带有的观点只当作待检验的说法，不当作事实。
   > - 用用户提问的语言回答，格式自定；不显示内部工具名和报错原文。

7. **模型请求**：一律经系统现有的模型客户端发出。接入层自带的包装（例如 Antigravity 客户端补上的固定工具、Claude Code 自带的提示词）原样保留。
8. **长期记忆双向隔离**：个人记忆、工作区记忆、个人与团队说明不注入，也没有读取或搜索它们的工具；独立回答的正文不写入长期记忆，独立回答不进入对话结束后的记忆整理、近期动态和历史对话检索。用户点「对照两份回答」后，引用的正文属于主对话的一条普通消息，按主对话的规则处理。
9. **对照两份回答与父对话权限联动**：点击卡片底「对照两份回答」时，**不分是否最后一轮，一律同时附上父回合主回答与该卡片独立回答两份正文**（`web/src/pages/ChatAgent/components/messageList/messageText.ts:1`），经 `formatQuoteBlock`（`chat-input.wire.ts:74`）包成两个不截断引用块（`src/server/models/chat.py:345`），在消息气泡内折为引用卡（`SentMessageBody.tsx:33`、`chat-input.quoteCard.tsx:16`），配多语言目录 `web/src/locales/dalton/` 的中英文对照文案（「请如实引用独立回答（不改写），对照主回答列出：① 分歧及所落事实或假设；② 仅一方提到的独特观点（注明哪方）；③ 共同判断。」/ `"Faithfully quote the independent answer without altering it, compare with the main answer, and list: (1) divergences and the underlying fact/assumption; (2) unique points per side; (3) shared conclusions."`），经 `ChatView.tsx:781` 以用户身份发出，沿用额度、发言权及插话排队（`MessageBubble.tsx:788`）。创建、读取、停止、重试、看流均按父对话权限校验（读与看流走 `thread_access`，`src/server/services/shared_workspaces/access.py:415`，分享走脱敏 `src/dalton/share_redaction.py:3342`；写操作走 `turn_access` 与外线程写授权，`access.py:496`、`src/server/app/threads/messaging.py:99`）；父对话撤权即时拒读，父对话或父回合删除由外键级联清除，个人邮箱或日历断连清理回合范围时在 `src/dalton/services/integration_data_purge.py:2082` 按同一批 `suffix_run_ids` 同步删除对应独立回答行与 Redis 流键。两种部署形态（`src/dalton/profile.py:19`）均需此功能，不加能力开关。
10. **独立回答上的操作（用户追加）**：
   - **选中文字**：弹出与普通回答相同的菜单（引用、加入上下文、复制），卡片正文放在 `MessageSelectionQuote` 已有的选区范围内（`web/src/pages/ChatAgent/components/selectionQuote/MessageSelectionQuote.tsx`），在 `MessageSelectionQuote` 加一处短钩子，按卡片容器属性把引用来源写成「独立回答」。引用随用户的下一条消息进入主代理，属于用户主动带入，按普通引用处理。
   - **整篇复制**：与普通回答相同。
   - **发送到飞书 / 微信 / Discord**：复用 `ForwardReplySlot` 与 `POST /api/v1/dalton/channels/forward-reply`。请求体增加可选的 `fresh_eyes_id`；`forward_reply_to_dm`（`src/dalton/channels/forward_reply.py:98`）只在取正文这一步分开：带编号时读独立表的 `reply_text`（要求已完成且属于该父回合），并跳过「回合没有发出内容」的检查，否则照旧读检查点。渠道能力、对话权限、同事派活外发限制、个人邮箱 / 日历限制、图片处理、主动消息设置、发送前复核和去重键共用同一段代码，限制按父回合判断。
   - **重新生成**：等于按同样的问题、模型和强度再出一份，不覆盖。
   - **不做**：赞 / 踩（`conversation_feedback` 用外键绑定对话回合，独立回答没有回合）、从这里分叉、编辑消息。

## 5. 上下文隔离表

| 内部上下文项与位置 | 服务端关闭开关与隔离做法 |
|---|---|
| 前序问答、压缩摘要与草稿夹（`agent_run.py:1532`、`agent.py:562,1552`） | 不建线程、不挂检查点（`checkpointer=None`），不挂压缩与草稿夹中间件。 |
| 电脑、工作区文件、挂载与云盘（`computer_acquire.py:70`、`agent.py:595,783-941,1998`、`system.md.j2:39`、`agent_run.py:1311`） | 不获取工作区电脑且不归档备忘，不挂代码执行、文件工具、挂载通知与云盘段；Claude Code 仅允许 worker 本机隔离目录 `LocalLauncher`。 |
| 工作区指令 `agent.md`、长期记忆与知识对账（`baseline.py:196`、`agent.py:608,1987`） | 存储 `store=None`，不挂基线注入与知识对账中间件，结果亦不写回记忆或会话索引。 |
| 用户画像、成员资料与系统提醒（`agent_run.py:625,1323,1666`、`agent.py:1182,1726`） | 不读画像、成员资料与提醒，仅注入当前日期时间、语言、时区及本轮已授权引用附件。 |
| 技能目录、主系统提示词与数据地图（`agent.py:854,1148`、`agent_run.py:1563`、`system.md.j2:10-96`、`agent_build.py:372`） | 不扫技能目录，不用 `system.md.j2` 与写作模板，改用 §4.6 独立提示词文件。 |
| 子代理、工作流、计划、提问、唤醒与写工具（`agent.py:1270-1870`、`src/dalton/tools/__init__.py:211`） | 不挂子代理、工作流、提问、计划、唤醒及任何主代理写工具。 |

## 6. 数据源核对表（`tier="external"` 行为）

| 数据源 / 工具 | 位置 | 判定 | `tier="external"` 下的行为与服务端处理 |
|---|---|---|---|
| 工作区及同机文件、云盘 | `agent.py:595,941`、`sandbox/AGENTS.md:3` | 内部 | 不开工作区电脑、不挂文件与代码工具，物理不可达。 |
| 公司资料库、内部办公会议 | `wiki_store.py:2326`、`host_connectors/office.py:86` | 内部 | 已声明 `external_readable=False`，不挂载，研究宿主入口（`app.py:783`）与跨库直读（`federated.py:533`）自动拒读返空。 |
| 频道历史、对话检索、观察名单、知识层、看板、赔率、监控、同事、邮箱/日历 | `research_source_access.py:92`、`src/dalton/tools/__init__.py:211-485`、`integrations_router.py:1` | 内部 | 频道历史对 `external` 隐藏且无令牌，其余为主代理或个人专属工具，一律不挂载。 |
| 卖方报告与业绩会库 | `host_connectors/alphaengine.py:263,277,668,937` | **混合** | `external_readable=True`；`_is_record_externally_allowed` 现成生效，只留卖方报告与公开业绩会，拦内部会议、观察名单与预约，配额按 `quota_user/quota_tier` 记点击者本人。 |
| 销售笔记库 | `host_connectors/library_connectors.py:298,1214`、`research_library.py:661,728` | **混合** | `external_readable=True`；补单一外部原文判定（锁 `layer='raw'` 禁 `chunks/digest:`，排 `manual:%` 手工转发），`search / list / read` 共用；内部成员独立回答按连接器默认可读放行。 |
| 专家访谈、一致预期、港 A 公告、公众号文章、外部简报、彭博、拥挤度、外部社区 | `guidepoint.py:415`、`estimates.py:62`、`cnhk.py:84`、`dalton-wechat-mp/connector.py:257`、`library_connectors.py:1296,1378`、`bbg.py:97`、`market_regime.py:84`、`community.py:142` | 外部 | 均已声明 `external_readable=True` 且无内部结论，经 `ResearchHostClient.call_tool` 带 `tier="external"` 令牌直调（跨库 `federated.py:107` 按子源过滤）。 |
| 公开网页、社交、行情/期权/选股、三表、美股公告、财报语言 `XBRL`、美联储 `FRED` 与财政部账户 `TGA` 宏观 | `agent.py:980,994`、`src/packs/finance/agent.py:40`、`src/tools/sec/tool.py:491`、`src/dalton/mcp_gateway/data_tools.py:509-968` | 外部 | 服务端进程内直绑只读工具（去掉盯盘唤醒 `watch_market`）。 |

## 7. 分步计划

1. **销售笔记库外部原文判定与研究宿主放行校准（可单独上线）**：在 `library_connectors.py` 与 `research_library.py` 落地 `search / list / read` 共用的原始邮件判定，并在 `research_host/{app.py,federated.py}` 按 `effective_quota_tier` 区分内部成员独立回答与真实外部成员的覆盖规则。**验收**：用 `tier="external", quota_tier="internal"` 令牌实测可检出卖方报告、公开业绩会、销售原始邮件、专家访谈、公众号文章，搜不到且直读被拒公司库、内部会议、晨晚报（`digest:`）与手工转发（`manual:`，含经跨库 `read("image:…")` 直读的截图）；真实外部账号仍受后台数据源覆盖限制。
2. **独立表迁移、多进程运行器与扣费接口（可单独上线）**：新增 Dalton 迁移 `dalton_fresh_eyes_runs`、`src/dalton/fresh_eyes/` 运行器与路由，接通 Redis 流、跨 worker 停止、咨询锁中断回收、父回合附件读取、`LocalLauncher` 无电脑 Claude Code 路径、非回合扣费及 `integration_data_purge.py` 同步清理。**验收**：多 worker 下流式、停止、崩溃标「已中断」、原地重试、父回合级联删除与点击者扣费跑通；**抓实际发给模型的完整请求**，确认除独立系统提示词、只读工具说明、本轮消息（含所选引用附件）与接入层自带包装外无其他内容；做**个人/工作区记忆与内部底稿暗语测试**确认零泄露且答完不写回记忆；`check_hooks.sh` 钩子检查零未标改动。
3. **前端入口、弹层、流式卡片与对照发送（可单独上线）**：在 `web/src/lib/dalton/` 与 `web/src/components/dalton/` 新增懒加载槽位、配置弹层（含不可带入附件提示、异厂商预选与无 worker 执行位置时隐藏 Claude Code 模型）及多份并存卡片，文案入 `web/src/locales/dalton/`，`MessageBubble.tsx` 留两处、`MessageSelectionQuote.tsx` 留一处 `DALTON-HOOK(fresh-eyes)` 短接入。**验收**：首屏体积不增，前端单测 `vitest` 与类型检查 `pnpm typecheck` 通过，提交**桌面与手机、深色与浅色**四组实测截图，验证点击「对照两份回答」始终附带主回答与对应独立回答两份引用块。选中独立回答的文字能引用、加入上下文、复制；发送到飞书 / 微信收到的是独立回答正文，且受限对话同样被拦。

## 8. 隔离实测清单

1. **抓实际模型请求**：拦截发往模型客户端（含普通模型与 worker `LocalLauncher` 下的 Claude Code）的完整请求，确认除 §4.6 系统提示词、只读工具说明、这一轮用户消息（含保留的引用与已授权图片 / <=10 MB PDF / 文本附件）和接入层自带包装外没有别的内容。
2. **内部底稿暗语测试**：把一个只有内部底稿才有的独有数字同时放进当前工作区、同机另一工作区、`agent.md` 和前序对话历史，发起独立回答确认零工作区电脑启动且答不出该数字；点「对照两份回答」，确认主对话消息同时附有两份回答且主代理准确列出该分歧。
3. **长期记忆双向暗语测试**：在个人记忆、工作区记忆、偏好与观察名单各放独有暗语，抓请求并查输出确认答不出来；独立回答结束并触发记忆整理、全文检索与近期动态后，确认无任何独立回答内容混入。
4. **混合资料库与附件边界测试**：在公司库、内部会议、晨晚报、手工转发放独有词，在卖方报告、公开业绩会、销售原始邮件、专家访谈、公众号放对照词，确认后五类可读、前四类搜不到且按编号直读被拒；验证超 10 MB PDF 与二进制附件在弹层标「这份附件无法带入」且伪造非本回合附件引用被服务端拒绝。
5. **权限、中断与清理联动测试**：验证只读成员无入口且直调接口返 `403`；跨 worker 停止与进程退出后已有正文落表并标「已停止 / 已中断」，点重试在同一张卡片原地重跑，且两次执行的用量都入账；运行中额度用完时保留已有正文并提示额度不足；删父回合或断连清理邮箱/日历后对应记录与 Redis 流一并清除，原回答与工作区零改动。

## 9. 需要用户决定的点

无。
