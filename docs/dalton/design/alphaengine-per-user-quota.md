# AlphaEngine 每人每日搜索额度与外部成员开放设计

> **状态**：设计稿第 3 轮定稿（2026-12-17）  
> **适用范围**：核心提供通用的「数据连接器每人每日调用额度（`connector_daily_quota`）」机制；AlphaEngine 作为 Everflow 专属能力（`CapabilityId.ALPHAENGINE`）与研究宿主连接器声明接入，独立核心安装零 AlphaEngine 代码分支与界面元素。

---

## 1. 现状核实

### 1.1 运行链路、身份与记账

旧版 `researchdata_bridge.py` 已退役，全部 AlphaEngine 请求经 `dalton-research-host`（`:8951`）的 `AlphaEngineConnector` 执行：

| 环节 | 现状与位置 |
|---|---|
| **沙箱与定时任务身份** | 沙箱经 `abound_caller_from_config` 签发 `DALTON_CALLER_TOKEN`（`src/dalton/sandbox_caller_identity.py:172-239, 407-472`）。PM 为覆盖单元建任务时，`user_id` 为执行分析师、`created_by` 为创建人（`src/dalton/autonomy/schedule.py:1416, 2643`）；`AutomationExecutor` 当前仅传执行者 `user_id`（`src/server/services/automation_executor.py:1214-1234`）。 |
| **宿主验签与实时档位** | `dalton-research-host` 经 `resolve_verified_caller_identity`（`src/dalton/research_host/auth.py:89-121`；`app.py:739-744, 1480-1484`）验签并经 `verify_caller_token_live` 夹紧实时档位，缺签名时回落为匿名 `verified=False`。 |
| **并发与本地账本** | `AlphaEngineConnector` 持独占锁 `.alphaengine.owner.lock`（`scripts/dalton/research_runtime/host_connectors/alphaengine.py:377, 505-528`）、并发限流 `FairConcurrencyLimiter`（`:160-247`，`max_inflight_per_caller=2`）、SQLite WAL 缓存库 `alphaengine_search_cache.db`（`scripts/dalton/alphaengine_search_cache.py:1152-1208`）与 JSONL 台账 `alphaengine_usage.jsonl`（`alphaengine.py:839-890, 2248-2262`）。 |
| **联邦与远程 MCP 网关** | `/mcp/federated` 经 `_ae_federated_leg` 进程内调用 `ae_conn.call_tool("search_library", ...)`（`host_connectors/__init__.py:282-296`），汇总在 `federated.py:730-742` 丢弃了 `error_code / retryable / quota`；远程网关 `connector_tools.py:233-257` 将未知错误转为 `retryable=True, retry_after_s=5`。 |
| **操作映射与报表口径** | `scripts/dalton/alphaengine_usage_report.py:33-56, 72-82` 定义 `_OP_CATEGORY_MAP` 与北京时间切日 `_beijing_day`；`legacy_shared.py:1770-1784` 另有一份映射且多出 `book_institution_meeting → write`，本次合并为一处。 |
| **团队额度设置** | 团队默认预算存于加密表 `deployment_settings`（`src/dalton/budget/team_defaults.py:30-157`），共享乐观锁与审计表；管理员入口在 `DaltonTeamBudgetCard.tsx:28-275`（挂于 `DaltonTeamMembersPanel.tsx:20-24`）。最新 Dalton 迁移为 `d086`。 |

### 1.2 外部成员访问闸门

- **能力与默认可读声明**：`CapabilityId.ALPHAENGINE` 仅在 Everflow macOS 宿主默认开启（`src/dalton/capabilities.py:100, 149-155, 479-490, 1079-1230`）；`AlphaEngineConnector.external_readable = True`（`alphaengine.py:327`）、联邦 leg `external_readable=True`（`host_connectors/__init__.py:315`）。
- **5 层通用覆写守卫**：实际可读性由 `deployment_settings.DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE` 控制（`research_source_access.py:14, 180-505`；`external_access.py:20, 111-208`），联动沙箱 MCP（`mcp_config.py:495-506`）、插件列表（`plugins.py:279`、`mcp_builtin.py:85, 132, 164`）、轮次视图与 `<data_map>`（`agent_build.py:337-354`、`builder.py:326-328, 1067-1072`）、`/mcp/{id}`（`app.py:746-766, 1524-1530`）与 `/mcp/federated`（`federated.py:423-444, 862-968`）。
- **待补齐项**：`app.py:1535` 尚未向 `_list_connector_tools` 传 `is_internal`；`alphaengine.py:2147-2159` 按 `doc_id` 转发文档读取且缺少外部白名单过滤。

---

## 2. 通用连接器日额度机制（`connector_daily_quota`）与 AlphaEngine 接入

### 2.1 核心通用机制：单处声明、团队覆写与同步

- **单处声明默认值**：核心新增 `ConnectorDailyQuotaSpec(default_internal: int, default_external: int)`（位于 `src/dalton/research_host/connector_quota.py`）。连接器类通过可选属性 `daily_quota` 声明一次（AlphaEngine 仅在 `AlphaEngineConnector` 声明 `1000 / 300`，设置页经现有 `GET /admin/sources` 读取同一份元数据，彻底避免双写）。
- **团队覆写与同步**：复用加密表 `deployment_settings`、乐观锁与审计表，新增通用键 **`DALTON_CONNECTOR_DAILY_QUOTA`**（按 `connector_id` 存 `{"internal": N, "external": M}`，零数据库迁移）。`dalton-research-host` 以 `ConnectorQuotaPolicyCache`（复用 `_db_pool` 与 `resolve_cache_ttl_s()` 10s TTL）读取覆写，取消刷新推送接口（不设 `/admin/connector-quota/refresh`），保存后依靠 10 秒缓存自动生效；通过 `ConnectorRegistry.quota_resolver` 注入给连接器。
- **读不到覆写时的默认行为**：曾成功读取时沿用进程内 LKG，冷启动或未配置时直接使用连接器声明默认值（`1000 / 300`）并记录告警日志；管理员留空即删除这一档覆写、恢复连接器声明的默认值；填 `0` 暂停该档搜索。

### 2.2 身份签名、定时任务归属与 AlphaEngine 计数口径

- **未签名调用与系统身份豁免**：未携带或验签失败 `X-Dalton-Caller-Token`（`not caller.verified`）的 `/mcp/*` 请求保持 Step 1a 行为（按外部成员处理，不返回 401/403），计数统一归入固定匿名键 `anonymous` 并适用外部成员日额度。仅已验签的系统身份（`is_system_caller_id(caller.user)` 为真，如 `system:dalton-company`、`ops:*`、`backend-discovery`）豁免额度；`ai_finance_internal.py:863-869` 以持有人身份签名，照常计入该持有人。
- **定时任务计入创建人**：`AutomationExecutor`（`automation_executor.py:1233`，加 `DALTON-HOOK(connector-daily-quota)`）按服务端权威字段解析 `quota_user_id = automation.created_by or automation.user_id` 传入 `extra_configurable`；`sandbox_caller_identity.py` 将 `quota_user` 与实时夹紧后的 `quota_tier` 作为独立声明签进 `DALTON_CALLER_TOKEN`（交互轮次默认等于 `user / tier`）。数据权限仍按执行身份（`user / tier`）判定，日额度按 `quota_user / quota_tier` 扣减。
- **单一操作映射与扣减口径**：
  - 将 `alphaengine_usage_report.py:41-56` 与 `legacy_shared.py:1770-1784` 收拢为唯一 `OP_CATEGORY_MAP`（补齐 `"book_institution_meeting": "write"`）与 `is_search_operation(op)`；归为 `search` 的有 `search_library`、`transcript`、`list_filters`、`list_recording_tasks`，未来新增且尚未登记进映射的操作保守按 `search` 计；`get_document`（`read`）、`meta`、`write`、`status` 免计。
  - **校验先于扣减、按实际请求数结算**：参数校验（含 `transcript` 必填 `ticker`、`list_filters` 校验）、就绪态检查与外部白名单检查全部通过后，在读缓存/进并发队列前原子预扣 1 次（额度为 0 或已用完时照旧拒绝）。请求结束后按实际上游请求数（各次成功响应 `upstream_pages_fetched` 之和，缺省按 1）补差：翻一页算一次；命中缓存 `hit`、单飞合并 `coalesced`、未真正发出的请求（熔断、排队超时）退回 1（净扣 0）；中途失败仅计已成功发出的页，换账号重试的失败请求不计。补差允许短暂超过上限，下一次请求再拒绝。按扣减时刻北京时间日期（与 `alphaengine_usage_report.py:33, 72-82` 共用同一个北京时间切日函数，`00:00 Asia/Shanghai` 重置）记账。
  - **找业绩会只搜标题与早停**：`transcript` 向上游传 `search_in: "title"`（并透传至 `coverage.continuation_params`），沿用既有标题公司名筛选规则；某一页中没有任何标题通过公司名筛选时立即停止翻页并视为搜完（不报「结果不完整」），10 页上限保留。
- **本地 SQLite 原子账本**：选定宿主现有 `alphaengine_search_cache.db`（WAL 模式 + 进程内 `self.cache._lock` + `BEGIN IMMEDIATE` + 跨进程 `.alphaengine.owner.lock`，单机重启自动走 `wal_recover_and_check_sync`，进程退出时经 `drain_and_release_alphaengine_owner_lock` 排空写线程后释放锁，避免热路径依赖 Postgres 与向核心库加表）。在 `alphaengine_search_cache.py:1152-1208` 新增表 `ae_user_daily_search_quota(beijing_date, user_id, used_count, updated_at, PRIMARY KEY(beijing_date, user_id))` 及原子方法 `try_consume_user_search_quota` / `adjust_user_search_quota`，随 `_cleanup_conn` 清理 14 天前旧行。

### 2.3 超额返回、远程网关转换与联邦汇总

超额时在 `AlphaEngineConnector.call_tool` 直接返回 HTTP `200` JSON-RPC 工具结果，与全局熔断器 `AlphaEngineSearchCircuitBreaker` 隔离，记告警日志且保持 `alphaengine_usage.jsonl` 仅记录已放行检索：

```json
{
  "ok": false,
  "status": "quota_exceeded",
  "error_code": "quota_exceeded",
  "retryable": false,
  "quota": { "used": 300, "limit": 300, "tier": "external", "date": "2026-12-17" },
  "error": "今天的 AlphaEngine 搜索额度（每日检索请求数 300 次，翻一页算一次，命中缓存不计）已用完（今日已用 300 / 300 次），北京时间 0 点恢复；如需调整请联系管理员。请直接如实转告用户，停止重试。"
}
```

- **远程 MCP 网关**：`scripts/dalton/research_runtime/extra_plugins/dalton-mcp-gateway/connector_tools.py:233-257` 的 `_raise_if_upstream_error` 识别 `status == "quota_exceeded"` 或 `error_code == "quota_exceeded"`，抛出 `McpToolError("quota_exceeded", msg, retryable=False)`，保持不可重试语义。
- **联邦汇总**：`src/dalton/research_host/federated.py:730-742` 在 `source_status[src]` 透传 `error_code`、`retryable` 与 `quota` 详情，同时完整保留其余数据源的检索结果。

---

## 3. 外部成员开放与内容白名单

### 3.1 开放顺序与闸门清单

1. 保持 `AlphaEngineConnector.external_readable = True`（`alphaengine.py:327`）与联邦 leg `external_readable=True`（`host_connectors/__init__.py:315`）。
2. Step 1 与 Step 2 上线并验收后，由管理员在「设置 → 团队管理 → 数据源访问」（`DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE`）开启 `alphaengine`，自动递增 `workspaces.mcp_config_version` 并推送 `/admin/external-access/refresh`，5 层通用访问守卫同步放行。
3. 确认生产 `dalton-research-host` 启动时 `open_db_pool` 预热 `external_access` 缓存（`app.py:393-427`）。

### 3.2 外部成员白名单、对象级校验与隔离边界

- **AlphaEngine 外部白名单（在 `AlphaEngineConnector` 内声明并强制）**：外部成员仅允许公开卖方研报（分类 `sell_side / sell_side_comment / sell_side_report / domestic_report / foreign_report`，文档 code `comment / chinaReport / foreignReport`）与公开业绩会纪要（`type_id == TRANSCRIPT_TYPE_ID` 且 `institution_meeting_flag`、`personal_meeting_flag` 均为假）。
  - **搜索参数与共享缓存前拦截**：外部调用 `search_library` 省略分类时默认收窄为 `document_categories=["sell_side"]`；凡传入 `meeting_scope`（`institution` / `personal`）、`institution_meetings`、`personal_meetings`、`expert_library`、`meeting_minutes`、非白名单 `document_categories / document_codes`、`stock_group_ids` 或 `own_reservations_only`，一律在**读取共享缓存之前**返回 `403 forbidden`；返回结果行再按白名单分类与会议标记过滤一遍（覆盖缓存命中、合并请求与联邦检索）。
  - **词典与专用工具拦截**：外部调用 `list_filters` 仅放行非自选词典，拒绝 `watchlist_groups`、`watchlist_stocks`；外部调用 `auth_status`、`book_institution_meeting`、`list_recording_tasks`、`get_recording_status`、`get_recording_task` 一律在 `call_tool` 返回 `403 forbidden`。
  - **文档对象级二次校验**：外部调用 `get_document`、`get_document_info`、`list_attachments` 时强制以 `mode="public"` 转发上游，取回后按 `institution_meeting_flag`、`personal_meeting_flag`、`document_code`、`type_id` 复核白名单，落于白名单之外即返回 `403 forbidden`。
  - **工具列表按真实档位生成**：`app.py:1535` 向 `_list_connector_tools` 透传 `is_internal=caller.is_internal_or_admin`，隐藏外部禁调工具，真实数据防线落在 `call_tool`。
- **其他内部源与记忆保持隔离**：`company-wiki`、`office`、`dalton_discord_history`、团队记忆、对话归档与同事工作区继续对外部隔离；`sales-notes`、`tmtb`、`funda-ai`、`guidepoint` 等维持管理员在「数据源访问」中的既有配置。

---

## 4. 管理员设置界面与成员可见性

- **唯一入口与权限**：复放在现有 `DaltonTeamBudgetCard.tsx`（多用户为「设置 → 团队管理 → 成员与权限 → 团队预算」，单人 OSS 为「设置 → 用量与预算 → 团队预算」），由 `GET / PUT /api/v1/dalton/deployment-settings/connector-daily-quotas`（多用户 `AdminSessionUserId`，单人 OSS 本机所有者网页会话，`Cache-Control: no-store`）读写。
- **能力门控与声明文案**：后端按 `effective_capabilities()` 过滤已启用且声明了 `daily_quota` 的连接器；前端在 `DaltonTeamBudgetCard.tsx` 经 `useCapabilities()` 核对 `item.required_capabilities`，独立核心安装或能力关闭时整组自动隐藏。连接器名称直接取自 `/admin/sources` 元数据的 `label_zh / label_en`。
- **控件与文案**：沿用团队预算卡的 `SettingRow`、`Input`（`type="number" min="0" step="1"`、`h-9 md:h-8 text-xs tabular-nums`）、`DaltonInlineNotice tone="warning"` 与统一「保存」按钮；文案写入现有 `web/src/locales/settings/{zh-CN,en-US}.json`（中文如 `{{connector}} — 内部/外部成员每日上限（次）`，说明「留空按默认 {{default}} 次；填 0 表示暂停该档搜索」；英文对等翻译）。成员余量随超额提示直接展示，同步登记 `settings_registry.yaml`（`cos: excluded:admin_session_only`）、`settings-map.md` 与 `budgetSettings.ts` 搜索词。

---

## 5. 分离与插件化

1. **核心通用机制**：`src/dalton/research_host/connector_quota.py`、`DALTON_CONNECTOR_DAILY_QUOTA` 与 `/connector-daily-quotas` 全部按 `connector_id` + 成员档位工作，核心代码与迁移零 AlphaEngine 字样。
2. **AlphaEngine 专属收口**：搜索操作分类（`OP_CATEGORY_MAP`）、默认值 `1000 / 300`、外部内容白名单、SQLite 计数与拦截文案全部留在 `scripts/dalton/` 与 `AlphaEngineConnector`，由连接器单处声明接入，核心零 AlphaEngine 分支。
3. **能力门控与声明文案**：设置卡仅在 `src.dalton.capabilities` 与前端 `useCapabilities()` 打开对应能力时显示，连接器名称来自连接器声明，独立核心安装完全不可见。
4. **外部开放走通用访问声明**：开放通过连接器 `external_readable` 与 `DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE` 完成，核心访问判断零 AlphaEngine 特例。
5. **形态、上游钩子、迁移与运维**：形态只用 `src.dalton.profile`；上游文件仅 `automation_executor.py` 留 2 行 `DALTON-HOOK(connector-daily-quota)` 传入 `quota_user_id`；本期零迁移，后续若有新表进 Dalton 迁移链（`d087+`）；生产运维脚本放 `scripts/dalton/ops/prod/`。
6. **清单核对**：样式对齐团队预算卡（第 8、9、12、13、15 条）；单入口、单层能力开关、沿用北京时间切日、管理员会话写入、单一映射与单一默认值来源、显式依赖注入零测试口子（第 1–7、16、17、27 条）。

---

## 6. 分步实施与验收

### 6.1 Step 1：签名强制、外部白名单、计数与错误转换（先合并上线，约 1 小时）

- **改动文件**：`src/dalton/sandbox_caller_identity.py`、`src/server/services/automation_executor.py`（`DALTON-HOOK`）、`src/dalton/research_host/{auth.py,connector_quota.py,connector_registry.py,app.py,federated.py}`、`src/dalton/capabilities.py`（`DALTON_ROUTE_CAPABILITY_REGISTRY` 登记宿主刷新路由）、`scripts/dalton/{alphaengine_usage_report.py,alphaengine_search_cache.py}`、`scripts/dalton/research_runtime/{legacy_shared.py,host_connectors/alphaengine.py,host_connectors/__init__.py,extra_plugins/dalton-mcp-gateway/connector_tools.py}`。
- **合并条件**：默认 `1000 / 300` 已生效，同步通过 `test_core_capabilities_gate.py` 与 `tests/unit/server/test_account_suspended_gate.py` 路由覆盖检查。

### 6.2 Step 2：设置读写接口与管理员设置卡（Step 1 合并后实施，约 1 小时）

- **改动文件**：`src/dalton/research_source_access.py`、`src/dalton/deployment_credentials/router.py`、`src/dalton/capabilities.py`（登记 GET/PUT 路由）、`web/src/lib/dalton/{deploymentCredentials.ts,budgetSettings.ts}`、`web/src/pages/Settings/panels/dalton/DaltonTeamBudgetCard.tsx`、`web/src/locales/settings/{zh-CN.json,en-US.json}`、`src/dalton/settings_registry.yaml`、`plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md`（同步更新 `tests/unit/server/test_account_suspended_gate.py`）。取消刷新推送接口，依靠研究宿主 10 秒缓存生效，保存后提示「约 10 秒内生效」。
- **上线顺序**：Step 1 上线 → Step 2 上线并验收 → 在「数据源访问」为外部成员开启 `alphaengine`。

### 6.3 验收命令与必测用例

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 \
  tests/unit/dalton/test_connector_daily_quota.py \
  tests/unit/dalton/test_connector_daily_quota_api.py \
  tests/unit/dalton/test_research_host_external_tier_gate.py \
  tests/unit/dalton/test_alphaengine_search_cache.py \
  tests/unit/dalton/test_core_capabilities_gate.py \
  tests/unit/server/test_account_suspended_gate.py
node --test scripts/dalton/research_runtime/scripts/alphaengine-mcp/server.test.mjs
pnpm --dir web test src/pages/Settings/panels/dalton/__tests__/DaltonBudgetCard.test.tsx
```

必测场景（随 Step 1 / Step 2 落入上述新测试文件）：① 外部成员按机构会议参数（`meeting_scope=institution`、`institution_meetings`）搜索在读共享缓存前被拒；② `get_document / get_document_info / list_attachments` 遇到机构或个人会议标记及非白名单文档被拒；③ 自选股过滤（`watchlist_groups`、`watchlist_stocks`、`stock_group_ids`）与 `auth_status` 被拒；④ 无签名或验签失败 `/mcp/*` 按外部成员处理（不返回 401/403），计入固定匿名键 `anonymous` 并适用外部额度；⑤ 同一成员并发争抢最后 1 次额度仅放行 1 次；⑥ 进程重启后当日计数保留且跨北京时间 0 点重置；⑦ 定时任务创建人（`created_by`）与执行者（`user_id`）不同时计入创建人、授权走执行者；⑧ 远程 MCP 网关与联邦汇总在超额时保留 `error_code="quota_exceeded"`、`retryable=false` 与额度详情且保留其他来源。

---

## 7. 风险与范围边界

- **读取覆写失败时的降级行为**：冷启动或数据库暂不可用时，额度缓存回退到连接器声明的默认上限（内部 `1000`、外部 `300`）并打告警日志；此时外部可读开关仍按既有闭锁策略拒绝外部请求，内部成员按默认 `1000` 放行。
- **本地 SQLite 持久范围**：`alphaengine_search_cache.db` 使用 `WAL` + `synchronous=NORMAL`，常规进程重启保留当日计数；若遭遇整机断电或运维手动删库，当日计数会从 0 重新累积。
- **本期边界**：聚焦两档团队默认值与 AlphaEngine 公开卖方/业绩会搜索限额；逐人额度覆写、个人设置页余量面板与其他连接器接入留待后续按需复用 `connector_daily_quota` 扩展。
