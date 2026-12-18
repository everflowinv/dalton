# 成员可用自己的订阅 / API Key 设计文档

> **状态**：定稿（2026-12-17）  
> **适用形态**：`DALTON_PROFILE=everflow` 与 `DALTON_PROFILE=core`；个人凭据功能在双形态多用户模式固定开启（沿用代码常量，零新增能力覆盖开关），个人订阅登录沿用既有 `CapabilityId.NATIVE_OAUTH_SYNC`（Everflow 默认开、Core 默认关）。

## 0. 摘要

团队共用凭据开启时，管理员继续维护团队订阅与 API Key，所有已登录成员（管理员、内部与外部成员）同时可在个人设置页绑定自己的订阅、API Key 与个人自定义端点：
- **单一归属入口**：由 `resolve_credential_owner`（`src/dalton/personal_credentials.py`）唯一输出 `(owner_kind: personal|team, owner_user_id)`；对话按发送人、后台任务按任务所有者 `user_id`（个人任务归属本人、公司任务一律团队）解析，准入、凭据解析与用量记账三处使用同一个 `user_id`，候选凭据复用上游 `byok_candidates` / `key_fits`，团队行统一存放在 `COMPANY_SYSTEM_USER_ID`（`system:dalton-company`）。
- **按调用归属与先定归属再查额度**：每个模型客户端自带归属标签，子任务、动态 `Task` 与辅助槽位各自按模型解析归属；对话、定时任务执行器与 `dalton_complete` 统一先定归属再做额度准入。
- **全账目打标与分账汇总**：`conversation_usages`、`dalton_llm_journal` 与 `dalton_llm_journal_attempts` 全链路写入 `credential_scope`；团队现金与 #998 按成员每日订阅限额只汇总 `team`；个人 API 上限只汇总本人 `personal` 有价调用（无价格模型记用量并标明独立于限额）；个人订阅照常记用量且免限额。
- **出站范围与管理员网页会话**：保存、测试密钥、自定义端点发现模型、已保存密钥拉模型列表与正式调用 5 处出站点统一经单一 Dalton 函数按归属决定出站范围（保持上游函数签名原样，个人范围仅公网）；团队凭据写入复用 `require_deployment_admin_session` 网页会话守卫，OAuth 流绑定并核对操作者、所有者与作用域。
- **极简界面与固定三步顺序**：成员视图只留个人连接、个人自定义端点与可选个人每日 API 上限，每处说明一句话以内，新手引导追加一句提示；发布严格按「Step 1 表结构与准备 → Step 2 一次切换 → Step 3 设置界面与引导提示」顺序推进。

---

## 1. 现状盘点（`文件:行号`）

### 1.1 共用凭据底座与「只看持有人」模块

- **持有人解析与写守卫**：`src/dalton/credentials.py:187-429, 483-492` 将成员折叠到 `dalton_credential_holder.holder_user_id`，写守卫仅核验管理员角色，尚未接入管理员网页会话校验（`src/dalton/deployment_credentials/auth.py:83`）。
- **数据库与写入路由**：`src/server/database/api_keys.py:39-409`、`src/server/database/oauth_tokens.py:49-444`、`src/server/database/user.py:79-86, 133, 358, 499, 589, 696, 1177`、`src/server/app/api_keys.py:352-467`、`src/server/app/oauth.py:70-502`、`src/dalton/app/oauth_native.py:79-539` 全部将读写映射到持有人行。
- **直接依赖持有人或先准入后解析的模块**：
  - 系统与后台任务：`src/dalton/app/internal_llm_router.py:322`（传主管理员 ID）、`src/dalton/coverage/dedup.py:1205-1212`（传旧持有人 ID）、`src/server/services/automation_executor.py:1356-1357, 1574-1582`（两处准入早于模型解析）、`src/dalton/llm/complete.py:2099, 2376`（显式模型早于客户端构建准入）。
  - 缓存、锁与出站：`src/server/services/llm/clients.py:1017-1058`（`_prefetch_byok_cache` 按单服务商键缓存）、`src/server/services/llm/provider_models/service.py:160-166, 586, 692`（单参数 `available_models_key(user_id)` 与拉取模型列表调用 `user_endpoint_transport`）、`src/server/services/oauth_health.py:163-168`、`src/dalton/llm/oauth_refresh.py:65-85`、`src/dalton/llm/providers/{antigravity,muse,xai_grok}/oauth.py`、`src/dalton/llm/{model_resilience_dalton.py:397-455,unattended_fallback.py:334-342,role_policy.py,egress_policy.py:199-265,351}`、`src/server/services/llm/egress.py:781`（`user_endpoint_transport` 读团队与部署者私网白名单）。
  - 账本、巡检与界面：`src/dalton/database/llm_journal.py:374-377, 1222`、`src/dalton/database/budget.py:1004`、`src/dalton/services/{provider_status.py,model_availability_watch.py,team_model_catalog/service.py}`、`src/server/services/llm/payers.py:136-205`、`web/src/pages/Settings/panels/{ModelsPanel.tsx,ModelAccessSection.tsx}`、`web/src/pages/Setup/steps/connectStep/CustomProviderConnect.tsx:36-52`。

### 1.2 凭据解析全入口（5 条出站路径 + 子代理 + 自动任务 + 旁路）

| 入口 | 代码位置（`文件:行号`） | 现行链路 |
|---|---|---|
| **路径 1：主客户端** | `config.py:783-1234`、`clients.py:391-880, 1476-1578`、`byok.py:13-146` | `resolve_clients` 按 `OAuth → BYOK → Platform` 构客户端；目录变体走 `resolve_catalog_variant_binding_async`。 |
| **路径 2：`LLMService.complete` 旁路** | `service.py:55-178`、`complete.py:1917-2405`、`internal_llm_router.py:322`、`dedup.py:1205` | `user_id` 非空走 `resolve_llm_config`，空走 `_build_system_client`；`dalton_complete` 支持显式 `credential_user_id`。 |
| **路径 3：备用链、辅助槽位与子代理** | `clients.py:1124-1440`、`task_model.py:250-350` | `_resolve_role_clients`、`_resolve_fallback_clients` 与动态子代理 `TaskModelGate.resolve` 复用 `resolve_model_client`。 |
| **路径 4：可用模型与本地发现** | `provider_models/{service.py:96-166,692,matching.py:115-178}`、`app/api_keys.py:601-727` | `_resolve_credential` 解析凭据，经 `user_endpoint_transport(cred.base_url)` 拉列表，并由 `filter_hidden_picker_others`（`compiled.py:1182`）过滤隐藏模型。 |
| **路径 5：测连与自定义端点发现** | `app/api_keys.py:525-596, 753-775`、`egress.py:781` | 用提交的密钥与地址探测，经 `user_endpoint_transport` 发出请求。 |
| **定时任务与自动化** | `automation_executor.py:1145-1220, 1356-1357, 1574-1582`、`automation_subscription_fallback.py:976-1057` | 个人任务 `user_id` 为成员本人，公司任务 `user_id` 为 `COMPANY_SYSTEM_USER_ID`。 |

---

## 2. 目标行为（成员极简呈现与两端点分工）

严格照现有设置页组件、尺寸、间距、颜色令牌与交互实现（清单第 4、8–15 条），成员视图每处说明控制在**一句话以内**。

### 2.1 非管理员成员视图（仅留三块）

价格表、团队模型目录、审计记录与团队凭据详情全部留在管理员页，非管理员成员只见 3 块：
1. **个人密钥 / 订阅连接与个人自定义端点** — **设置 → 模型 → 模型接入**（`ModelsPanel.tsx:291` 内 `ModelAccessSection scope="personal"`）：
   - 沿用上游 `Group`、`AccessRow`、`KeyRow`、`ModalShell`、`SubscriptionChoices`、`KeyProviderList`、`KeySheet`、`ManageSheet`、`RemoveAccessDialog`；订阅组由既有 `useCapabilities().capabilityState('native_oauth_sync') === 'on'` 控制；保存首个个人密钥自动置位本人 `users.byok_enabled = TRUE`。
   - **如何看出当前归属**：个人接入页只投影本人已绑定行（标 `个人` / `Personal`；待重连订阅提示「待重新连接，当前已临时使用团队凭据」），空态仅一句「绑定后优先使用个人凭据」；模型选择器与默认模型设置（`PayerBadge` / `usePayerLabel.ts`）读取 `ModelPayer.credential_scope` 显示 `个人订阅` / `团队订阅` / `个人密钥` / `团队密钥`。
   - **模型名单与无价格标注**：沿用上游 `provider_models` 的 `available-models`（清单可用 `ready` + 实时列表 `others` 标 `未调优`），管理员在团队目录隐藏的模型经既有 `filter_hidden_picker_others`（`compiled.py:1182`）对个人凭据、个人已保存模型与端点发现同步隐藏；个人自定义端点模型保存在本人 `custom_models`，仅本人可见可用；**仅当该行使用个人 API 密钥且无价格时**，`ModelPicker.tsx` 标注 `无价格，不计入限额`（团队调用沿用保底规则，保持原样）。
2. **个人每日 API 花费上限（可选）** — **设置 → 用量与预算**（`DaltonBudgetCard.tsx`）：
   - 在既有 `SettingRow` + `Input` 表单组新增「个人每日 API 花费上限（USD，可选）」与今日个人 API 花费汇总（若含无价格个人调用附注一句说明）；留空按需使用，整组沿用「保存」按钮；同步登记至 `src/dalton/settings_registry.yaml` 与设置地图 `plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md:25`（研究总监只读并指引跳转）。
3. **新手引导一句话提示** — 注册后选模型页 `DefaultStep.tsx:534`：
   - 复用 `<SetupNote>`（`parts.tsx:177`）与预加载的 `settings` 语言包，经薄组件 `web/src/lib/dalton/PersonalCredsSetupHint.tsx` 在 `isDaltonBuild && team.available` 时展示一句话（按 `native_oauth_sync` 切换是否提及订阅），零新增必填步骤。

### 2.2 管理员视角与两处端点入口分工

| 入口 | 页面位置 | 归属与规则 |
|---|---|---|
| **团队模型目录 → 新增团队提供商变体** | **设置 → 团队管理 → 模型与供应商**（`TeamModelCatalogCard.tsx:400`、`TeamModelEditSheet.tsx:1439`） | **全团队可用**（仅管理员网页会话操作）：含定价、审计与独立凭据。团队共用凭据开启时，管理员为全员添加端点统一走此入口；同页 `ModelAccessSection scope="team"` 隐藏「添加自定义端点」链接。 |
| **API 密钥 → 添加个人自定义端点** | **设置 → 模型 → 模型接入 → 添加 API 密钥**（`ModelAccessSection.tsx:547` + `CustomProviderConnect.tsx`） | **仅自己可用**（所有成员均可添加）：仅写入本人 `custom_providers` 与个人 `user_api_keys`，移除 `CustomProviderConnect.tsx:36-52` 对成员的阻断。 |

- **管理员成员列表脱敏摘要**：**设置 → 团队管理 → 成员与权限**（`DaltonMembersCard.tsx:696-750`）展示只读脱敏服务商徽章（如 `个人凭据：OpenAI（密钥）、Claude（订阅）`），全程免解密，密钥内容、掩码、邮箱与地址全部隐藏。

### 2.3 双语文案（每处一句话以内，正面表述）

| 键名 | 中文（`zh-CN`） | 英文（`en-US`） |
|---|---|---|
| `settings:modelAccess.personalTitle` | 个人模型接入 | Personal model access |
| `settings:modelAccess.personalDesc` | 绑定你自己的订阅或 API 密钥，调用对应服务商时优先使用。 | Connect your own subscriptions or API keys to use them first for those providers. |
| `settings:modelAccess.personalKeysOnlyDesc` | 绑定你自己的 API 密钥，调用对应服务商时优先使用。 | Connect your own API keys to use them first for those providers. |
| `modelAccess.personalEmptyHint` | 绑定后优先使用个人凭据。 | Connect your own credentials to use them first. |
| `modelAccess.scopeBadge.personal` / `team` | 个人 / 团队 | Personal / Team |
| `modelAccess.personalNeedsReauthFallback` | 待重新连接，当前已临时使用团队凭据。 | Reconnection needed; using the team credential for now. |
| `modelAccess.payerScope.personalSub` / `teamSub` | 个人订阅 / 团队订阅 | Personal sub / Team sub |
| `modelAccess.payerScope.personalKey` / `teamKey` | 个人密钥 / 团队密钥 | Personal key / Team key |
| `modelAccess.customProvider`（个人入口） | 添加个人自定义端点（仅自己可用） | Add personal custom endpoint (only you) |
| `setup:addCustomProvider` / `addCustomProviderPersonalDesc` | 添加个人自定义端点 / 仅自己可见与使用，通过你的个人 API 密钥连接兼容端点。 | Add personal custom endpoint / Visible and usable only by you with your personal API key. |
| `settings:dalton.teamCatalog.addVariantButton` / `addVariantScopeDesc` | 新增团队提供商变体 / 全团队可用，统一管理定价、审计与独立凭据。 | Add team provider variant / Available to the whole team with shared pricing, audit history, and dedicated credentials. |
| `modelAccess.models.unpricedNoCap` | 无价格，不计入限额 | Unpriced · excluded from cap |
| `settings:dalton.budget.personalApiTodayLabel` | 今日个人 API 花费 | Today's personal API spend |
| `settings:dalton.budget.personalApiCapLabel` / `personalApiCapHint` | 个人每日 API 花费上限（USD，可选） / 仅统计本人 API 密钥下有价格模型的每日花费，留空按需使用。 | Personal daily API cap (USD, optional) / Tracks daily spend on priced models with your own API keys; leave blank for flexible usage. |
| `settings:dalton.budget.personalUnpricedNote` | 含无价格模型调用，照常记录用量且独立于个人上限。 | Includes unpriced model calls, tracked for usage and excluded from your cap. |
| `settings:dalton.budget.personalApiCapReached` | 你的个人每日 API 花费上限（{{cap}}）已达标，可在「设置 → 用量与预算」调整。 | Your personal daily API cap ({{cap}}) has been reached. Adjust it in Settings → Usage & Budget. |
| `settings:modelAccess.onboardingPersonalHintWithSub` | 之后可以随时在「设置 → 模型」添加自己的 API 密钥或订阅。 | You can add your own API keys or subscriptions anytime in Settings → Model. |
| `settings:modelAccess.onboardingPersonalHintKeysOnly` | 之后可以随时在「设置 → 模型」添加自己的 API 密钥。 | You can add your own API keys anytime in Settings → Model. |
| `settings:dalton.members.personalCredsLabel` | 个人凭据 | Personal credentials |

---

## 3. 单一归属入口、存储与按调用解析

### 3.1 存储分离与成对迁移

- **团队行收口**：沿用上游 `user_api_keys`、`user_oauth_tokens` 原表（主键 `(user_id, provider)` 与既有 `pgp_sym_encrypt` 加密）。多用户模式下团队共用凭据固定存于 `TEAM_CREDENTIAL_OWNER_ID = COMPANY_SYSTEM_USER_ID`（`system:dalton-company`，由 `d035` 保障在 `users` 表存在），所有真人成员（含主管理员与原持有人）用本人 `user_id` 存个人行；单人模式（`is_dalton_auth_enabled() == False`）保持 `TEAM_CREDENTIAL_OWNER_ID = None`。
- **团队凭据与自定义端点迁移（`d088`，与运行切换同一次上线）**：
  - 幂等将原 `holder_user_id` 的团队 `user_api_keys`、`user_oauth_tokens`（`claude-code` 按现有门闩 `user.py:80-86` 始终保留在原真人名下，排除出团队回落）、`users.byok_enabled` 与 `team_base_url_classes` 迁至 `COMPANY_SYSTEM_USER_ID`。
  - 今天团队在用的自定义端点（原持有人 `model_preference.custom_providers`、关联 `custom_models` 与对应 `user_api_keys` 行）**统一迁成团队模型目录里的「提供商变体」**（团队级，凭据写入 `dalton_catalog_provider_credentials`，走团队凭据），迁移完成后删除原持有人偏好里的该条定义；个人自定义端点从此只存在于成员本人名下。

### 3.2 凭据归属唯一入口 `resolve_credential_owner`

在 `src/dalton/personal_credentials.py` 收口唯一解析函数 `resolve_credential_owner(actor_user_id, provider, model_entry=None, ...) -> CredentialOwner(owner_kind: "personal" | "team", owner_user_id: str)`。所有对话与后台任务均按同一主体执行准入、凭据解析与用量记账，三处完全一致：

| 调用来源 | 传入 `actor_user_id`（归属主体） | 解析行为 |
|---|---|---|
| **对话回合**（含共享工作区） | 本轮发送人 `identity.sender` | 先本人、再团队；共享工作区 A/B 各自独立结算与使用各自凭据（上游已拦截跨人插话/替答）。 |
| **个人定时 / 后台任务** | 任务所有者 `user_id`（真人成员） | 先本人、再团队；准入、凭据解析与用量记账均用该 `user_id`。 |
| **公司任务与系统任务**（`user_id == COMPANY_SYSTEM_USER_ID` 的公司定时任务、宿主机 `/internal/llm/complete`、内部去重 `coverage/dedup.py`、晨晚报与巡检） | `TEAM_CREDENTIAL_OWNER_ID`（`COMPANY_SYSTEM_USER_ID`） | 公司任务属于团队，一律使用团队凭据与团队额度，直接返回 `("team", COMPANY_SYSTEM_USER_ID)`，与任何管理员个人凭据彻底隔离。 |

- **候选凭据统一复用上游规则（清单第 16 条）**：
  1. `catalog_defined == True` → 专属目录变体凭据（`owner_kind="team"`）。
  2. 发起人个人自定义提供商（位于发起人 `custom_providers`）→ 仅查 `(actor_user_id, provider)`（`owner_kind="personal"`）。
  3. OAuth 订阅（`NATIVE_OAUTH_SYNC` 开启且 `provider != 'claude-code'`）→ 先查发起人有效且套餐满足 `oauth_plans` 的行，否则查 `TEAM_CREDENTIAL_OWNER_ID`。
  4. 内置 API Key / 编程套餐 → 对发起人与 `TEAM_CREDENTIAL_OWNER_ID` 依次调用**同一套上游 `byok_candidates`（`byok.py:13-31`）与 `key_fits`（`byok.py:55-90`）**（天然覆盖嵌套子变体与独立编程套餐隔离），发起人命中即 `personal`，否则团队命中为 `team`，最终回落部署环境变量密钥。

### 3.3 按调用归属与缓存隔离

- **按调用归属，不按回合绑定**：每个模型客户端构建后在既有 `client.metadata` 写入 `credential_scope`（`"personal" | "team"`）与 `credential_owner_id`。主模型、子代理、动态 `Task`（`task_model.py:335`）、压缩、抓取与备用链各自按自己的模型经 `resolve_credential_owner` 独立解析归属，同一服务商不同模型按各自 `oauth_plans` 与适配规则准确落归属；恢复直接复用既有 `verify_resume_route` 与回合归属校验，零新增额外恢复 400 分支。
- **缓存与锁按所有者隔离（防覆盖、保持上游签名）**：
  - `_prefetch_byok_cache`（`clients.py:1017-1058`）：在 `src/dalton/personal_credentials.py` 维护 `(owner_user_id, provider)` 双键预取表，查询时按「本人优先、团队兜底」返回单把密钥，保持上游 `dict[str, dict | None]` 契约且本人与团队密钥互不覆盖。
  - `available_models_key(user_id)` 与整组失效（`provider_models/service.py:160, 586`）：保持原单参数签名不变，在调用点先确定实际 `owner_user_id` 再传入。
  - OAuth 刷新锁（`oauth_health.py:168`）、401 重建 `OAuthRebuildSpec`（`oauth_refresh.py:65`）、限流冷却键（`model_resilience_dalton.py:453`、`unattended_fallback.py:342`）及厂商 OAuth 缓存键（`antigravity/oauth.py`、`muse/oauth.py`、`xai_grok/oauth.py`）全部以实际 `owner_user_id` 为键。

---

## 4. 先定归属再查额度与全账目打标

### 4.1 统一顺序：先定归属，再做额度准入

所有调用路径在查额度前先调用 `resolve_credential_owner`（或客户端解析）拿到 `(owner_kind, owner_user_id, billing_type, priced)`：
1. **对话主路径**（`messaging.py:1073 → 1120`）：已有「先解析客户端、后 `enforce_credit_limit`」顺序，直接传主客户端归属与定价标志。
2. **定时任务执行器**（`automation_executor.py:1356-1357, 1574-1582` 两处准入）：在 `enforce_credit_limit` 之前均以任务所有者 `user_id` 预解析目标模型的 `(owner_kind, billing_type, priced)`（个人任务按该成员 `personal → team`，公司任务 `COMPANY_SYSTEM_USER_ID` 固定为 `team`），与后续工作流解析及记账使用同一个 `user_id`。
3. **`dalton_complete`**（`complete.py:2099, 2376`）：无论显式 `model=` 还是延迟解析，均在 `_admit_and_claim` 前先定归属与定价状态再查额度。
4. **轮内续租与混合子任务**（`credit_gate.py:390` → `LocalBudgetPort.acquire`）：`PerCallTokenTracker` 分别累计团队现金 `_cash_usd` 与个人有价 API `_personal_api_usd`，`LocalBudgetPort.acquire` 按本次调用归属分别校验——个人主模型 + 团队子任务时，团队子任务仍照常受团队额度与单任务上限约束，个人调用仅受个人 API 上限约束。
5. **准入判定规则（复用 `enforce_local_admission`、`LocalBudgetPort.acquire`、`dalton_complete._admit_and_claim`）**：
   - `owner_kind == "personal"` 且 `billing_type == "oauth"`（个人订阅）：直接放行，免一切限额。
   - `owner_kind == "personal"` 且 `billing_type == "byok"`（个人 API Key）：跳过团队现金额度与 #998 按成员每日订阅限额；模型无价格（`priced == False`）直接放行；模型有价格且设置了 `personal_api_daily_cap_usd` 时校验个人 API 当日花费（Core 部署即便关闭团队 `DALTON_BUDGET_GATE`，仍对设置了个人上限的成员生效），超限返回 HTTP `429`（`type: "dalton_personal_api_budget"`）。
   - `owner_kind == "team"`：完全沿用现有团队现金额度（含无价格保底 `_conservative_pricing_floor_usd()`）与 #998 按成员每日订阅限额。

### 4.2 全账目打标与汇总口径（读哪张表、按谁汇总、如何去重）

`d087` 为 `dalton_budget_config` 增加可空列 `personal_api_daily_cap_usd NUMERIC(12,6) NULL CHECK (>= 0)`，为 `dalton_llm_journal` 与 `dalton_llm_journal_attempts` 增加 `credential_scope TEXT NOT NULL DEFAULT 'team' CHECK (credential_scope IN ('team','personal'))`，并在 `llm_journal.py:1222` 尝试表 `INSERT` 完整写入 `credential_scope`（覆盖成功调用与已计费的解析失败调用）：

| 汇总口径 | 读取来源表与函数 | 按谁汇总与去重规则 | 过滤条件 |
|---|---|---|---|
| **团队现金花费** | ① `conversation_usages` 经更新后的 `dalton_cash_usd`（只算模型费用，网页搜索与抓取费用自 d088 起不计入；按 `reservation_id` 与预留表去重）；② `dalton_llm_journal_attempts` 经 `fetch_journal_cash_today`（`budget.py:1004`） | 按调用方 `user_id`（公司任务按 `COMPANY_SYSTEM_USER_ID`）在部署时区自然日内汇总 | `billing_type <> 'oauth'` 且 `COALESCE(credential_scope, 'team') = 'team'`（含无价格保底） |
| **团队订阅名义花费（#998）** | ① `conversation_usages.token_usage->'per_call_costs'`（`compute_subscription_notional_usd`）；② `dalton_llm_journal_attempts`（`journal_notional_usd`） | 按调用方 `user_id` 汇总 | `billing_type = 'oauth'` 且 `COALESCE(credential_scope, 'team') = 'team'` |
| **个人 API 花费（个人自限额）** | ① `conversation_usages` 经新增 `dalton_personal_api_usd`；② `dalton_llm_journal_attempts` 个人现金查询 | 按成员本人 `user_id` 在部署时区自然日内汇总 | `billing_type = 'byok'` 且 `credential_scope = 'personal'` 且 `NOT COALESCE(unpriced, FALSE)`（无价格个人调用记 `$0`、跳过保底） |
| **个人订阅用量** | `conversation_usages` 与 `dalton_llm_journal_attempts` 原样落库 | 按成员本人 `user_id` 记录 Token 与名义费用 | `billing_type = 'oauth'` 且 `credential_scope = 'personal'`，免一切限额 |

---

## 5. 安全、出站范围与管理员网页会话

1. **团队凭据写入强制管理员网页会话（清单第 6 条）**：
   - 团队 API Key 的保存、删除，以及团队 OAuth 的发起与完成，全部复用现有 `require_deployment_admin_session`（`src/dalton/deployment_credentials/auth.py:83` / `AdminSessionUserId`），阻断内部服务令牌 + `X-User-Id`、PAT 与 CLI 令牌修改团队凭据。
   - **作用域由服务端路由决定**：个人读写路由（`/api/v1/users/me/api-keys`、个人 OAuth）只操作 `CurrentUserId` 本人行（读接口只投影本人行，返回连接状态或掩码）；团队读写路由经管理员网页会话固定操作 `TEAM_CREDENTIAL_OWNER_ID`。
   - **OAuth 流三元组绑定核对**：OAuth 发起（设备流 / 回调流 / Antigravity / Muse / xAI）在 Redis state 绑定 `{actor_user_id, owner_user_id, scope}`，轮询与回调完成时同时核对当前会话操作者、目标 `owner_user_id` 与路由对应的 `scope` 三项完全一致后落库。
   - **最小可见性与离职清理**：管理员 `GET /members` 仅读 SQL 聚合 `[{provider, kind}]` 免解密；离职沿用 `member_purge_sql.py:340-360` 自动清理个人密钥、订阅与 `custom_providers`。
2. **出站范围由单一 Dalton 函数按归属决定（覆盖全部 5 处出站点，上游签名保持原样）**：
   - 在 `src/dalton/personal_credentials.py` 提供统一函数与作用域上下文（`egress_scope_context(owner_kind)` / `resolve_egress_scope()`），由 Dalton 侧 `ContextVar`（或客户端已有结构）承载范围，**上游 `egress.user_endpoint_transport(base_url)`（`egress.py:781`）保持单参数签名原样**（清单第 25 条）：
     - **个人范围（`owner_kind == "personal"`）**：仅允许公网地址 + DNS 固定 + `follow_redirects=False`，同时跳过 `saved_team_endpoints` 团队私网白名单与 `DALTON_OPERATOR_LLM_ENDPOINTS` 部署者私网白名单（`egress_policy.py:351`）；全路径经 `check_custom_model_against_catalog_variants` 隔离团队目录变体 `bound_base_url`。
     - **团队范围（`owner_kind == "team"`）**：按 `TEAM_CREDENTIAL_OWNER_ID` 读取 `saved_team_endpoints` 与部署者白名单，并按 `owner_kind == "team"` 触发 #485 `enforce_shared_byok_endpoint_policy`。
   - **全部 5 处出站点统一接入**：
     1. **保存**：`PUT /api/v1/users/me/api-keys`、`PUT /users/me/preferences`（个人路线设 `personal`，管理员团队路线设 `team`）。
     2. **测试密钥**：`POST /api/v1/keys/test`（`src/server/app/api_keys.py:573`）。
     3. **自定义端点发现模型**：`POST /api/v1/providers/custom/models`（`src/server/app/api_keys.py:773`，以及本地发现 `:665`）。
     4. **已保存密钥拉模型列表**：`src/server/services/llm/provider_models/service.py:692` 调用 `egress.user_endpoint_transport(cred.base_url)` 处，按该已保存凭据实际 `owner_kind` 绑定出站范围。
     5. **正式调用**：`src/server/services/llm/clients.py` 构建客户端处，按该次调用的 `owner_kind` 绑定出站范围。
   - **必验场景**：在 Core 多用户环境配置私网测试端点（含团队已保存白名单与 `DALTON_OPERATOR_LLM_ENDPOINTS`），验收同一端点在团队入口可用，在个人上述 5 处出站点一律被拒绝。
3. **外部成员（`tier = "external"`）**：享有同等个人凭据与个人自定义端点能力；团队管理页、数据源、工作区隔离与账号模型策略保持原边界。

---

## 6. 分离与插件化

### 6.1 逻辑归属与上游薄钩子清单（清单第 24、25 条）

Dalton 逻辑集中放 `src/dalton/personal_credentials.py`（新建）、`src/dalton/credentials.py`、`web/src/lib/dalton/personalCredentials.ts`（新建）与 `web/src/lib/dalton/PersonalCredsSetupHint.tsx`（新建）；上游受保护配置文件与上游 `migrations/` 零修改；新迁移进入 Dalton 迁移链（`d087`、`d088`）。上游文件仅留 1–3 行 `DALTON-HOOK(<名字>)` 薄调用并严格保持原参数与返回类型：

| # | 上游文件 | 钩子位置 | 1–3 行薄调用（类型与上游一致） |
|---|---|---|---|
| 1 | `src/server/database/api_keys.py` | 既有 15 处持有人调用 | 委托 `personal_credentials.py` 读写归属；返回 `dict \| None` / `bool` 不变。 |
| 2 | `src/server/database/oauth_tokens.py` | 既有 12 处持有人调用 | 委托 `personal_credentials.py` 读写归属；返回 `dict \| None` / `bool` 不变。 |
| 3 | `src/server/database/user.py` | `:82-83, 133, 358, 499, 589, 696, 1177` | `credential_check_user_ids(user_id)` 查 `[user_id, team_owner]`；返回结构不变。 |
| 4 | `src/server/app/api_keys.py` | `:233, 352, 466, 545, 573, 629, 665, 753-773` | 个人路由仅读写本人，团队写走 `require_deployment_admin_session`，入口以 `egress_scope_context` 绑定保存/测连/发现出站范围。 |
| 5 | `src/server/app/oauth.py` | `:72, 107, 193, 243, 384, 412, 477, 500` | 团队 OAuth 走 `require_deployment_admin_session`，发起/完成全字段核对 `{actor, owner, scope}`。 |
| 6 | `src/server/services/oauth_health.py` | `valid_token:166-168` | `oauth_refresh_lock_key(owner_user_id, provider)`；返回 `Optional[TokenSet]` 不变。 |
| 7 | `src/server/services/llm/clients.py` | `:124, 188, 467-593, 756, 1017-1058` | 调 `resolve_credential_owner`、双键预取、`egress_scope_context` 并在 `client.metadata` 打标。 |
| 8 | `src/server/services/llm/egress.py` | `user_endpoint_transport:781` | 保持单参数 `(base_url)` 签名不变，内部 1–2 行读 Dalton `resolve_egress_scope()` 决定公网或团队策略。 |
| 9 | `src/server/services/llm/custom_catalog.py` | `:284-315, 417-476` | 仅 `resolved_scope == "team"` 拦截端点，放行本人自定义端点并守目录变体隔离。 |
| 10 | `src/server/services/llm/payers.py` | `model_payers:155-267` | 在 `ModelPayer` 附带可选 `credential_scope`；返回 `list[ModelPayer]` 不变。 |
| 11 | `src/server/services/llm/provider_models/service.py` | `:96-166, 586, 692` | 调用点先定实际 `owner_user_id` 沿用单参数 `available_models_key(owner)`，并在 `:692` 外包 `egress_scope_context(owner_kind)`。 |
| 12 | `src/server/services/automation_executor.py` | `:1356-1357, 1574-1582` | 以任务所有者 `user_id` 预解析归属与定价后再调 `enforce_credit_limit`（与后续执行、记账同主体）。 |
| 13 | `src/llms/llm.py` | `LLM.get_llm:1076-1083` | 写入 `client.metadata["credential_scope"]` 与 `credential_owner_id`；`billing_type` 不变。 |
| 14 | `src/utils/tracking/core.py` | `:571-589` | 在 `per_call_costs[]` 写入 `credential_scope` 与 `unpriced`；汇总结构兼容。 |
| 15 | `src/utils/tracking/per_call_token_tracker.py` | `:412-432` | 分账累计团队 `_cash_usd` 与个人有价 `_personal_api_usd`；公开签名不变。 |
| 16 | `web/src/hooks/useConfiguredProviders.ts` | `:85-133` | 透传个人/团队视图并委托 `personalCredentials.ts`。 |
| 17 | `web/src/pages/Settings/panels/ModelAccessSection.tsx` | `:147-158, 386-555` | `scope="personal"` 开放个人连接与自定义端点，`scope="team"` 隐藏自定义端点链接。 |
| 18 | `web/src/pages/Settings/panels/ModelsPanel.tsx` | `:240-305` | 极简一句话说明。 |
| 19 | `web/src/pages/Setup/steps/connectStep/CustomProviderConnect.tsx` | `:36-52` | 放行全体成员个人自定义端点并显示「仅自己可用」说明。 |
| 20 | `web/src/components/modelAccess/ModelPicker.tsx` | `:77-105, 218-228` | 仅对走个人 API 密钥且无价格模型标 `modelAccess.models.unpricedNoCap`。 |
| 21 | `web/src/hooks/usePayerLabel.ts` | `:12-23` | 委托 `formatPersonalOrTeamPayerLabel`；签名不变。 |
| 22 | `web/src/pages/Setup/steps/DefaultStep.tsx` | `:534` | 渲染 `<PersonalCredsSetupHint teamAvailable={team.available} />`；原引导零变动。 |

### 6.2 形态、能力与双形态对照（清单第 1、2、20–22、26 条）

形态仅走 `src.dalton.profile`，不新增个人凭据能力覆盖开关（两形态多用户固定开启，遵循清单第 1 条）；个人订阅 OAuth 继续唯一受既有 `CapabilityId.NATIVE_OAUTH_SYNC` 门控（前端 `useCapabilities().capabilityState('native_oauth_sync')`，零前端默认表）；核心代码零硬编码服务商名、人名或 Everflow 地址：

| 运行模式 | 团队共用 | 个人凭据与自定义端点 | 个人订阅（`NATIVE_OAUTH_SYNC`） | 出站与预算 |
|---|---|---|---|---|
| **Core 单用户**（`DALTON_AUTH_MODE=oss`） | 关（`TEAM_OWNER=None`） | 沿用上游单层「模型接入」（`scope="all"`） | 默认关（显式开启即生效） | 单用户预算与出站保持原样 |
| **Core 多用户**（`local` / `supabase`） | 开（`COMPANY_SYSTEM_USER_ID`） | 固定开启：可绑个人 API Key、加个人自定义端点、设个人每日上限 | 默认关（显式开启即自动联动） | 个人出站独立于团队白名单；即便关闭团队门禁，已设个人上限仍生效 |
| **Everflow 生产** | 开（`COMPANY_SYSTEM_USER_ID`） | 固定开启：可绑个人 API Key、个人订阅与个人自定义端点；目录与额度由配置/目录表驱动 | 默认开 | 团队现金额度与 #998 排除个人调用；个人 API 仅计有价模型 |

- **运维脚本边界（清单第 26 条）**：迁移走既有 Alembic Dalton 迁移链；若后续新增巡检脚本，生产放 `scripts/dalton/ops/prod/`、独立核心放 `scripts/standalone/`，共用逻辑统一调用 `src/dalton/personal_credentials.py`。

---

## 7. 三步实施计划与验收（固定顺序，每子步 ≤ 10 文件）

> **固定上线顺序与强依赖**：**Step 1（表结构与准备，行为不变） → Step 2（一次切换上线） → Step 3（设置界面与引导提示）**。  
> Step 3 的成员个人设置入口**严格在 Step 2 上线完成后再发布**；Step 2 切换前，界面维持现状且仅开放团队管理页，避免个人入口提前把密钥写进旧持有人行。同时 Step 2a 同步将既有团队设置表单（`web/src/api/model.ts:415`）切向团队凭据路由，保障 Step 2 单独上线期间管理员轮换团队密钥准确写入团队行。

### Step 1：表结构与读写准备（无行为变化，可独立上线，6 个文件）
- **改动**：`d087_personal_model_credentials_schema.py`（新）、`src/dalton/personal_credentials.py`（新）、`src/dalton/credentials.py`、`src/dalton/database/{budget.py,llm_journal.py,members.py}`。
- **验收**：
  ```bash
  uv run pytest -q -n 2 \
    tests/unit/dalton/test_team_credentials.py \
    tests/unit/dalton/test_budget_gate.py \
    tests/unit/dalton/test_complete_parse_failure_billing.py
  ```

### Step 2：一次切换上线（数据迁移 + 全调用方切至单一入口 + 账目打标 + 额度排除 + 会话与出站守卫）
> **合并策略**：Step 2a–2d 按模块拆为 4 个小 PR（均 ≤ 10 文件），在同一发布窗口一次性切换上线，保障迁移、调用解析、团队表单路由与额度排除同步生效。

- **Step 2a（迁移、存储层、管理员网页会话守卫与团队表单切路由，10 个文件）**：`d088_migrate_team_credentials_owner.py`（新，存量团队自定义端点迁入团队目录提供商变体并删除原持有人该条偏好）、`src/dalton/credentials.py`、`src/server/database/{api_keys.py,oauth_tokens.py,user.py}`、`src/server/app/{api_keys.py,oauth.py}`、`src/dalton/app/oauth_native.py`、`src/dalton/llm/egress_policy.py`、`web/src/api/model.ts`。
- **Step 2b（按调用解析、双键缓存、5 处出站范围与厂商 OAuth 缓存隔离，10 个文件）**：`src/server/services/llm/{clients.py,egress.py,custom_catalog.py,payers.py}`、`src/server/services/llm/provider_models/service.py`、`src/server/services/oauth_health.py`、`src/dalton/llm/oauth_refresh.py`、`src/dalton/llm/providers/{antigravity,muse,xai_grok}/oauth.py`。
- **Step 2c（系统任务显式归属团队、定时任务按 `user_id` 先定归属再准入与巡检切团队，9 个文件）**：`src/server/services/automation_executor.py`、`src/dalton/app/internal_llm_router.py`、`src/dalton/coverage/dedup.py`、`src/dalton/llm/{model_resilience_dalton.py,unattended_fallback.py,role_policy.py}`、`src/dalton/services/{provider_status.py,model_availability_watch.py,team_model_catalog/service.py}`。
- **Step 2d（全账目打标、尝试表写入、团队额度排除、个人上限准入与接口，9 个文件）**：`src/llms/llm.py`、`src/utils/tracking/{core.py,per_call_token_tracker.py}`、`src/dalton/budget/{service.py,gate.py,port.py}`、`src/dalton/llm/complete.py`、`src/dalton/app/router.py`、`src/dalton/services/team_model_catalog/follow.py`。
- **必补断言与双形态/双 worker 验收**：
  - 新增单测断言：① 共享工作区 A/B 先后发消息各付各账；② 个人定时任务（`user_id=成员`）准入/解析/记账一致走成员优先，公司定时任务（`user_id=COMPANY_SYSTEM_USER_ID`）、`/internal/llm/complete` 与去重一律走团队凭据与团队额度；③ 个人 API 成功调用与已计费解析失败均写入 `dalton_llm_journal_attempts(credential_scope='personal')`、团队 `dalton_cash_usd` 增量为 0、个人上限精确累加；④ 个人上限已满时无价格个人模型仍放行；⑤ Core 私网测试端点（含团队已保存白名单与 `DALTON_OPERATOR_LLM_ENDPOINTS`）团队入口可用，个人保存 / 测连 / 自定义发现 / 已保存密钥拉列表（`provider_models/service.py:692`）/ 正式调用 5 处一律 400；⑥ 服务令牌 + `X-User-Id` 调团队凭据写接口返回 403，OAuth 跨 `scope` 回调返回 403；⑦ 原持有人存量团队自定义端点迁成团队目录提供商变体后全员可用且原偏好已清理。
  ```bash
  uv run pytest -q -n 2 \
    tests/unit/dalton/test_team_credentials.py \
    tests/unit/dalton/test_team_key_endpoint.py \
    tests/unit/dalton/test_standalone_b4b_local_invites_roles_egress.py \
    tests/unit/dalton/test_budget_gate.py \
    tests/unit/dalton/test_budget_port.py \
    tests/unit/dalton/test_budget_subscription_subagent_settle.py \
    tests/unit/dalton/test_complete_parse_failure_billing.py \
    tests/unit/dalton/test_members_api.py \
    tests/unit/server/services/llm/
  # 集成前补充：真实 PostgreSQL 跑 d087/d088 升降级与 scripts/multiworker_gate/ 双 worker 验收
  ```

### Step 3：设置界面极简呈现、新手引导提示、注册表与设置地图同步更新（依赖 Step 2 已上线）
- **Step 3a（个人上限、管理员脱敏视图、注册表与设置地图同步，8 个文件含 2 份快照）**：`web/src/pages/Settings/panels/dalton/{DaltonBudgetCard.tsx,DaltonMembersCard.tsx}`、`web/src/locales/settings/{zh-CN.json,en-US.json}`、`src/dalton/settings_registry.yaml`、`plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md`、`tests/unit/dalton/snapshots/everflow/{app_env_dalton,app_env_empty}/langalpha_doc_assembled.txt`。
- **Step 3b（成员个人接入、来源徽章、团队变体文案与新手引导提示，8 个文件）**：`web/src/lib/dalton/{personalCredentials.ts,PersonalCredsSetupHint.tsx}`（新）、`web/src/hooks/{useConfiguredProviders.ts,usePayerLabel.ts}`、`web/src/pages/Settings/panels/{ModelAccessSection.tsx,ModelsPanel.tsx}`、`web/src/pages/Settings/panels/dalton/TeamModelEditSheet.tsx`、`web/src/pages/Setup/steps/DefaultStep.tsx`。
- **Step 3c（个人自定义端点、无价格标注与通用/引导双语文案，6 个文件）**：`web/src/pages/Setup/steps/connectStep/CustomProviderConnect.tsx`、`web/src/components/modelAccess/ModelPicker.tsx`、`web/src/locales/{zh-CN.json,en-US.json}`、`web/src/locales/setup/{zh-CN.json,en-US.json}`。
- **验收（含运行时形态/能力夹具、类型检查与首屏体积）**：
  ```bash
  cd web && pnpm typecheck && pnpm exec vitest run \
    src/pages/Settings/panels/__tests__/ModelAccessSection.capabilities.test.tsx \
    src/pages/Settings/panels/dalton/__tests__/DaltonBudgetCard.test.tsx \
    src/pages/Settings/panels/dalton/__tests__/DaltonMembersCard.test.tsx \
    src/pages/Settings/panels/dalton/__tests__/TeamModelCatalogCard.test.tsx \
    src/components/modelAccess/__tests__/useModelPicker.test.tsx \
    src/pages/Setup/__tests__/CustomProviderConnectHint.test.tsx \
    src/pages/Setup/steps/__tests__/DefaultStep.test.tsx \
    src/pages/Setup/__tests__/SetupWizard.dalton.test.tsx
  # 合并前跑一次现有构建检查确认首屏包体积保持不变
  ```

---

## 8. 风险与范围边界

- **主要风险与应对**：
  1. **`d088` 迁移窗口**：与 Step 2 停旧 worker → 跑 `d088` → 启新 worker 同批次上线；存量团队自定义端点迁为团队目录提供商变体并保留可逆 `downgrade`。
  2. **既有测试夹具**：Step 2a 同步更新把团队密钥直接插到 `holder_user_id` 的既有测试夹具，并补齐原持有人同时持有个人凭据的回归用例。
  3. **隐藏模型全路径一致性**：验收同时覆盖 `available-models`、已保存个人模型与端点发现，确认管理员隐藏的模型在所有入口保持隐藏。
- **本期范围边界**：个人 API 上限采用账户级每日上限，仅统计有价格模型；公司定时任务属于团队，统一走团队凭据与团队额度；研究总监对个人凭据与上限保持只读并按 `settings-map.md` 指引页面路径；管理员在成员页仅见脱敏绑定摘要（离职时自动清理）；本地推理服务与团队目录变体由管理员统一维护；托管模式（`HOST_MODE=platform`）与单人本地模式（`DALTON_AUTH_MODE=oss`）维持现状。
