# 按用户设置每日花费限额设计文档

> **状态**：设计稿（第 3 轮定稿，2026-12-17）  
> **适用形态**：Everflow 生产形态（`DALTON_PROFILE=everflow`）与独立核心安装形态（`DALTON_PROFILE=core`），统一挂 `CORE_CAPABILITY`。

---

## 0. 结论概要

管理员在**「设置 → 团队管理 → 成员与权限 → 团队成员」**卡片内按成员（管理员、内部成员、外部成员）设置两项每日美元限额：**每日总上限**直接复用现有 `dalton_budget_config.daily_cap_usd`（默认值继承链、准入保底额 `BUDGET_ADMISSION_FLOOR_USD` 与轮内续租保持原样，多用户模式写权限收归管理员），**订阅额度上限（按市价估算）**在同表新增可空列 `notional_daily_cap_usd`（迁移 `d086`，默认 `NULL` 为无上限）。限额在现有部署开关 `DALTON_BUDGET_GATE=1` 开启时生效（生产已开启）；日汇总计算 `subscription_notional_usd` 时仅累计 `user_id` 等于该成员的账本行（SQL 与其他汇总保持原样，零额外查询）；名义超限判断收敛为单点函数供每轮准入与自动任务预检（门禁开启时）共用；超限提示统一为一句中英双语红底横幅文案并指引联系管理员，前端多用户模式统一提供站内「查看用量」链接，部署时区次日 `00:00` 自动恢复。分后端（Step 1）与前端（Step 2）两步开发，合并后一起部署。

| 维度 | 核心决定 |
|---|---|
| **每日总上限（现金）** | 复用 `dalton_budget_config.daily_cap_usd`、`spent_usd` 口径、`BUDGET_ADMISSION_FLOOR_USD` 保底与轮内续租；默认值维持「个人值 → 团队新成员默认 → `dalton.yaml` `default_daily_cap_usd` → 全空按 `$0` 闭锁」；多用户模式仅管理员可写。 |
| **订阅额度上限（按市价估算）** | `dalton_budget_config` 新增 `notional_daily_cap_usd`（`d086`，默认 `NULL` = 无上限）；`service.py` 算 `subscription_notional_usd` 时只累计 `user_id == 该成员` 的行；单点函数供 `enforce_local_admission` 与 `preflight._check_budget_available`（仅 `local_gate_enabled()` 为真时）调用。 |
| **门禁、开销与低额行为** | 沿用现有 `DALTON_BUDGET_GATE=1`（生产已打开）；正常放行轮次新增 `0` 次 SQL 查询；现金低于 `BUDGET_ADMISSION_FLOOR_USD`（含 `0`）或订阅额度填 `0` 均拒绝该成员所有新轮次，直至管理员改值。 |
| **冷却提示与解除** | 删除 `format_daily_budget_exhausted_message`，替换为统一单句双语函数 `format_daily_limit_cooldown_message`；对话内保持红底 `<ErrorBanner>` 横幅，仅在 `type === "dalton_daily_budget"` 时替换链接；`Retry-After` 按两个 UTC 时刻相减计算；次日 `00:00` 自动解除。 |
| **界面、保底透传与搜索** | 收口至 `DaltonMembersCard.tsx` 行内 `<Disclosure>`，用词对齐 `DaltonBudgetCard`（「每日总上限」「订阅额度，按市价估算」），输入沿用 `step="0.5"` 与点击保存校验（可存 `$0.01`）；接口响应带出 `admission_floor_usd` 供前端判断与插值；搜索词放 `budgetSettings.ts` 并保留 `visibleWhen: canShowDaltonMembersCard` 与锚点 `dalton-members`。 |

---

## 1. 现状与复用决策

**结论：现金与订阅额度按日汇总、部署时区日切、每轮准入与成员管理卡片均已就绪；现金限额规则与账本查询 SQL 保持现状，多用户写权限迁至管理员接口，新增 `notional_daily_cap_usd` 列、`service.py` 名义归属过滤、单点名义超限判定及统一单句双语提示。**

### 1.1 现状核实

1. **统计口径**：`reconcile_and_summarize_day`（`src/dalton/budget/service.py:539-702`）按部署时区（`_local_day_bounds`，`src/dalton/budget/service.py:60-82`）同事务算出两项当日累计：
   - **实际现金花费 `spent_usd`**（`src/dalton/budget/service.py:553-563, 618-647, 682`）：汇总 `dalton_budget_reservations`、无预留 `conversation_usages` 现金花费（`src/dalton/database/budget.py:907-997`）与 `dalton_llm_journal` 现金花费（`src/dalton/database/budget.py:1000-1062`）。
   - **订阅名义花费 `subscription_notional_usd`**（`src/dalton/budget/service.py:564-581, 684`）：由 `compute_subscription_notional_usd(tu_rows)`（`:150-252`，`tu_rows` 来自按 `user_id = %s` 过滤的 `fetch_today_token_usages`，`src/dalton/database/budget.py:1150-1169`）累加 `journal_notional_usd`（`:568-580`）得出。因 `journal_rows` 含无归属系统行（`user_id IS NULL`），在 `service.py:568-580` 汇总 `journal_notional_usd` 处增加 `j.get("user_id") == user_id` 过滤即可只算该成员自己的用量，同时保持 SQL、`by_provider`、`journal_unknown_usage_*` 与现金口径原样。
2. **默认值与写权限现状**：`daily_cap_usd`（`src/dalton/migrations/versions/d001_budget.py:19`，`d079_budget_daily_cap_inherit.py:31` 改为可空）当前由成员本人在 `DaltonBudgetCard.tsx:308-328` 调 `PUT /api/v1/dalton/budget`（`src/dalton/app/router.py:946-1025`）自设（生产已有 7 名成员自设值）。个人值为 `NULL` 时，`resolve_user_budget_config`（`src/dalton/budget/service.py:504-536`）依次继承团队 `new_member_daily_cap_usd`（`src/dalton/budget/team_defaults.py:30`）→ `src/dalton/dalton.yaml:87` `default_daily_cap_usd: 100`，三层全空时按 `$0` 闭锁（`configured = False`）。
3. **准入与提示现状**：当 `HOST_MODE == "oss"` 且 `DALTON_BUDGET_GATE=1`（`local_gate_enabled`，`src/dalton/budget/gate.py:34-44`；生产已开启）时，每轮开始前 `enforce_credit_limit`（`src/server/dependencies/usage_limits.py:234-237`）调 `enforce_local_admission`（`src/dalton/budget/gate.py:91-155`），现金余额低于后端常量 `BUDGET_ADMISSION_FLOOR_USD`（`$0.25`，`src/dalton/budget_constants.py:12`）或 `<= 0` 时抛 HTTP `429`；轮内续租走 `LocalBudgetPort.acquire`（`src/dalton/budget/port.py:75-520`）。当前 `format_daily_budget_exhausted_message`（`src/dalton/budget/port.py:31-47`）仅输出中文且引导成员自行去设置页调额，前端 `rateLimitError.ts:135-185` 拼托管 `/account` 外链，`creditPauseCard.ts:30-32` 覆写为「调整日预算」。

### 1.2 复用与调整对照

| 模块 | 保持复用 | 本次新增 / 调整 |
|---|---|---|
| **每日总上限（现金）** | `daily_cap_usd` 列、三层默认继承链与全空 `$0` 闭锁、`spent_usd` 口径、`BUDGET_ADMISSION_FLOOR_USD` 保底与轮内续租逻辑。 | 多用户模式写权限收归管理员 `PUT /api/v1/dalton/members/{user_id}/budget`，个人 `PUT /api/v1/dalton/budget` 拒写日限额；既有 7 个自设值原样保留。 |
| **订阅额度上限** | `fetch_journal_rows_in_window` SQL、`by_provider`、`journal_unknown_usage_*` 与 `compute_subscription_notional_usd`。 | 新增 `notional_daily_cap_usd` 列（`d086`）；`service.py:568-580` 仅累计 `j.get("user_id") == user_id` 的行；新增单点函数 `is_notional_daily_cap_exhausted` 供准入与门禁开启时的自动任务预检调用。 |
| **日界线与 `Retry-After`** | `DALTON_BUDGET_GATE` 单层门禁与 `_local_day_bounds` 部署时区自然日窗口。 | `_local_day_bounds` 的 `retry_after` 改为两个 UTC 时刻（`day_end_utc - now_utc`）相减。 |
| **提示与链接** | HTTP `429`（`type: "dalton_daily_budget"`）、红底 `<ErrorBanner>` 与暂停卡组件。 | 替换为统一单句双语函数 `format_daily_limit_cooldown_message`；`rateLimitError.ts` 仅在 `type === "dalton_daily_budget"` 时替换链接，多用户下与 `creditPauseCard.ts` 统一显示「查看用量」，单人 OSS 保留「调整日预算」。 |

---

## 2. 数据字段

**结论：沿用 `dalton_budget_config` 表，在 Dalton 迁移链新增 `d086_per_user_notional_daily_cap.py`（`down_revision = "d085"`，`src/dalton/migrations/versions/d085_channel_session_bot.py:19-20`）加 1 列 `notional_daily_cap_usd NUMERIC(12, 6) NULL`。**

```sql
-- upgrade (d085 -> d086)
SET LOCAL lock_timeout = '5s';
ALTER TABLE dalton_budget_config
    ADD COLUMN IF NOT EXISTS notional_daily_cap_usd NUMERIC(12, 6) NULL
    CHECK (notional_daily_cap_usd >= 0);

-- downgrade (d086 -> d085)
SET LOCAL lock_timeout = '5s';
ALTER TABLE dalton_budget_config
    DROP COLUMN IF EXISTS notional_daily_cap_usd;
```

| 字段名 | 类型与约束 | 写入方 | 留空（`NULL`）与特殊值含义 |
|---|---|---|---|
| `daily_cap_usd`（已有） | `NUMERIC(12, 6) NULL CHECK (daily_cap_usd >= 0)` | 管理员（单人 `oss` 为本机所有者） | **每日总上限（USD / 天）**。留空（`NULL`）沿用现有继承链（团队 `new_member_daily_cap_usd` → `dalton.yaml` `default_daily_cap_usd`，三层全空按 `$0` 闭锁）。低于 `BUDGET_ADMISSION_FLOOR_USD`（含填 `0`）会拒绝该成员所有新轮次，直至管理员改值。 |
| `notional_daily_cap_usd`（新增） | `NUMERIC(12, 6) NULL CHECK (notional_daily_cap_usd >= 0)` | 管理员（单人 `oss` 为本机所有者） | **订阅额度上限（USD / 天，按市价估算）**。留空（`NULL`）= **不限（默认）**。显式填 `0` 会拒绝该成员所有新轮次，直至管理员改值。 |
| `default_task_cap_usd` / `unattended_cash_daily_cap_usd`（已有） | `NUMERIC(12, 6) NULL` | 成员本人 / 管理员（公司主体） | 个人单任务上限与自动任务每日现金保底上限，保持原样。 |

---

## 3. 接口

**结论：管理员通过 `GET /api/v1/dalton/members` 读取各成员限额、通过 `PUT /api/v1/dalton/members/{user_id}/budget`（复用 `AdminSessionUserId`）写入两项限额；成员本人通过 `GET /api/v1/dalton/budget` 与 `GET /api/v1/dalton/budget/today` 只读查看；预算与成员接口响应统一带出 `admission_floor_usd` 供前端使用。**

1. **管理员读取：`GET /api/v1/dalton/members`**（`src/dalton/app/router.py:3406-3434`，挂 `AdminSessionUserId`，`src/dalton/deployment_credentials/auth.py:136`）
   - `list_members_with_roles` 与 `get_member_with_role`（`src/dalton/database/members.py:58-120`）增加 `LEFT JOIN dalton_budget_config bc ON bc.user_id = r.user_id`（零额外 SQL 查询）；`_format_member_role_row`（`src/dalton/database/members.py:32-56`）输出 `daily_cap_usd: float | None` 与 `notional_daily_cap_usd: float | None`（将 `Decimal` 转为 `float` 以支持 `JSONResponse` 直接 JSON 序列化）；顶层响应附 `admission_floor_usd: float(BUDGET_ADMISSION_FLOOR_USD)`。
2. **管理员写入：`PUT /api/v1/dalton/members/{user_id}/budget`**（新增 `update_member_budget_endpoint`，挂 `AdminSessionUserId`）
   - 目标校验：拒绝系统主体 `is_company_system_user`（`400`）、删除/封存态成员 `has_active_member_removal`（`409 member_removed`，同 `PATCH /members/{user_id}` `:3469-3478`）及未知用户（`404`）。
   - 请求体 `MemberBudgetUpdateRequest`（`ConfigDict(extra="forbid")`）：`daily_cap_usd` 与 `notional_daily_cap_usd` 均为 `float | None = Field(default=None, ge=0.0)`；传 `null` 清空为留空，省略字段按 `model_fields_set` 传 `_UNSET` 保留原值，对 `default_task_cap_usd` 与 `unattended_cash_daily_cap_usd` 固定传 `_UNSET`。返回 `{"member": member_payload}`（`Cache-Control: no-store`）。
3. **成员只读、个人 `PUT /api/v1/dalton/budget` 收口与设置登记**：
   - `GET /api/v1/dalton/budget`（`src/dalton/app/router.py:931-940` → `get_budget_settings`，`src/dalton/budget/service.py:852-910`）补返 `notional_daily_cap_usd: float | null` 与 `admission_floor_usd: float`。
   - `GET /api/v1/dalton/budget/today`（`src/dalton/app/router.py:1058-1061` → `get_budget_today`，`src/dalton/budget/service.py:705-718`）补返 `notional_cap_usd: float | null`。
   - `PUT /api/v1/dalton/budget`（`BudgetSettingsUpdateRequest`，`src/dalton/app/router.py:83-91, 946-1025`）请求模型加入 `notional_daily_cap_usd`：多用户模式（`is_dalton_auth_enabled()`）下携带 `daily_cap_usd` 或 `notional_daily_cap_usd` 直接返回 `403`（`code: "admin_required"`）；单人免密 `oss` 模式（`is_dalton_single_user_oss_mode()`）经 `refuse_non_web_session` 校验本机所有者网页会话后允许自管。
   - **设置地图替换原句**（`plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md:25`）：
     `| 预算与花费上限（每日总上限、订阅额度上限、单任务默认上限、按工作区覆盖单任务上限、订阅额度用完后自动任务每天最多花多少现金；管理员另有公司自动任务的现金上限和新成员默认日预算） | 多用户下，两项每日限额（每日总上限、订阅额度上限）只能由管理员在「设置 → 团队管理 → 成员与权限 → 团队成员」修改；单任务上限和自动任务现金上限仍在个人「设置 → 用量与预算」页；单人 OSS 下，两项每日限额仍由本机所有者在「设置 → 用量与预算」页修改；公司自动任务现金上限与新成员默认日预算在「设置 → 团队管理 → 成员与权限 → 团队预算」（单人模式在「设置 → 用量与预算 → 团队预算」） | **只能查看。** 用 \`dalton_coverage_board\` 查看今日预算，现金上限也能查看；多用户下修改两项每日限额时告诉用户去找管理员，修改其余项时告诉用户到对应页面操作 |`
   - **设置登记表替换原句**（`src/dalton/settings_registry.yaml:939-949`，另在 `:1624-1632` 旁新增 `dalton.members.budget` 覆盖 `PUT /api/v1/dalton/members/{user_id}/budget` 的 `daily_cap_usd`、`notional_daily_cap_usd`，`cos: excluded:admin_session_only`）：
     ```yaml
     - key: dalton.budget
       stored_in: dalton_budget_config（daily_cap_usd / notional_daily_cap_usd / default_task_cap_usd）
       web_entry: 多用户下两项每日限额只能由管理员在「设置 → 团队管理 → 成员与权限 → 团队成员」修改，单任务默认上限仍在个人「设置 → 用量与预算」页；单人 OSS 下两项每日限额与单任务默认上限均由本机所有者在「设置 → 用量与预算」页修改
       cos: excluded:涉及花费上限与成本风控，研究总监只读；多用户下两项每日限额告诉用户去找管理员修改，单任务上限（及单人 OSS 下两项每日限额）由本人在「用量与预算」页修改
       profiles: [everflow, core]
       routes:
         - PUT /api/v1/dalton/budget
       route_fields:
         - daily_cap_usd
         - notional_daily_cap_usd
         - default_task_cap_usd
     ```

---

## 4. 准入检查

**结论：限额在 `DALTON_BUDGET_GATE=1` 开启时生效（生产已打开）；现金口径与轮内续租保持现状；名义归属过滤放在 `service.py` 汇总处（不改 SQL），名义超限判断只在 `src/dalton/budget/service.py` 实现一处，由每轮准入与门禁开启时的自动任务预检两处调用，放行轮次多 0 次查询。**

### 4.1 汇总处归属过滤、单点名义检查与查询开销

1. **名义归属过滤放在 `service.py` 汇总处**：不改动 `llm_journal.py` 的 SQL；在 `reconcile_and_summarize_day`（`src/dalton/budget/service.py:568-581`）累加 `journal_notional_usd` 时增加 `and j.get("user_id") == user_id`，仅将归属该成员的账本行计入 `subscription_notional_usd`。`by_provider`（`:582`）、`journal_unknown_usage_*`（`:584-610`）和现金口径保持原样，查询次数零增加。
2. **名义判定单点实现、两处调用**：
   - 在 `src/dalton/budget/service.py` 新增 `is_notional_daily_cap_exhausted(summary: Mapping[str, Any]) -> bool`：读取同一份 `reconcile_and_summarize_day` 结果中的 `notional_cap_usd` 与 `subscription_notional_usd`，当 `notional_cap_usd is not None and sub_notional_usd >= notional_cap_usd` 时返回 `True`。
   - **调用处 1 — 每轮准入 `enforce_local_admission`**（`src/dalton/budget/gate.py:91-155`，由 `src/server/dependencies/usage_limits.py:234-237` 在 `local_gate_enabled()` 为真时调用）：现金判定保持现有公式；现金通过后调用 `is_notional_daily_cap_exhausted(summary)`。两项同时触顶只出一条提示（现金优先）。准入在每轮开始前统一执行，现金低于 `BUDGET_ADMISSION_FLOOR_USD`（含 `0`）或订阅额度填 `0` 均拒绝该成员所有新轮次。轮内续租 `LocalBudgetPort.acquire`（`src/dalton/budget/port.py:75-520`）与单次后台调用 `_check_cash_budget_admission`（`src/dalton/llm/complete.py:1246-1272`）保持现有现金判定逻辑。
   - **调用处 2 — 自动任务预检 `_check_budget_available`**（`src/dalton/autonomy/preflight.py:414-444`）：原有现金预检维持现状；新增的 `is_notional_daily_cap_exhausted(snap)` 判断仅在 `local_gate_enabled()` 为真时执行，与交互轮门禁开关保持一致，命中时返回 `(False, "budget_exhausted")`。
3. **查询开销与 `Retry-After`**：正常放行轮次新增 **`0` 次** SQL 查询（`fetch_budget_config` `src/dalton/database/budget.py:33-44` 同行读出 `notional_daily_cap_usd`）；超限慢路径读取 `users.locale` 后经 `resolve_user_locale`（`src/dalton/user_locale.py:33-56`）选定语言。`_local_day_bounds`（`src/dalton/budget/service.py:71-82`）按两个 UTC 时刻相减计算 `max(1, int((day_end_utc - now_utc_val).total_seconds()))`。

### 4.2 自动任务、子任务、Bot、唤醒与共享工作区去向（沿用现有机制）

| 入口类型 | 超限后实际去向（现有代码路径） |
|---|---|
| **周期自动任务** | 预检跳过或 `AutomationExecutor`（`src/server/services/automation_executor.py:1357, 1580, 1742`）遇 `429` 按 `LIMITED` 结算当次触发，下次调度照常。（公司公共任务归属 `system:dalton-company`，继续由 `company_unattended_cash_daily_cap_usd` 独立控制。） |
| **一次性自动任务（`once`）** | 受 Dalton 预检管理的 `once` 任务在 `local_gate_enabled()` 为真且超限时走 `_defer_once_automation_on_budget_exhausted`（`src/dalton/autonomy/preflight.py:447-490, 2012-2016`）顺延 `+1 day`；普通自动任务界面创建的 `once` 任务在名义超限时按现有流程收到 `429` 并结算为 `LIMITED`（接受该结果，不另加顺延）。 |
| **同步与后台子智能体** | 已开始的父轮次内子智能体（`src/harness/agent/middleware/background_subagent/run_executor.py:228`）放行跑完，用量记入父轮次属主；后台子任务完工回报（`src/server/services/report_back/subagent.py:393` → `notify_turn.py:353-389`）遇 `429` 先按 `busy_cap = 120s` 重试约 120 秒再 `repark` 挂起，结果保留待后续轮次消费。 |
| **定时 / 到价唤醒（Wakeups）** | `src/server/services/wakeups/delivery.py:453-468, 542-562`（`refusal_fails_fast=True`）遇 `429` 经 `_lasting_refusal`（`notify_turn.py:869, 999-1016`）转 `exhaust_alert` 暂存，通知留给同一对话的下一轮捎带。 |
| **Bot 回合、渠道网关与共享工作区** | Bot 对话经 `src/server/app/threads/messaging.py:1114` 准入；渠道网关 `integrations/dalton-channel-gateway/src/orchestrator.ts:5737-5770` 把 `429` 的 `detail.message` 原样回给用户且单次完成；共享工作区按 `TurnIdentity.recorded_as`（`src/server/services/shared_workspaces/turn.py:25-33`）计入当前发言人 `sender` 本人限额。 |

---

## 5. 冷却提示

**结论：删除 `port.py` 的 `format_daily_budget_exhausted_message`，替换为统一单句双语函数 `format_daily_limit_cooldown_message`；对话内保持模型报错同款红底 `<ErrorBanner>` 横幅，仅在 `type === "dalton_daily_budget"` 时按多用户 / 单人 OSS 替换跳转链接，部署时区次日 `00:00` 自动解除。**

### 5.1 统一中英文冷却文案（原文）

所有每日限额阻断场景（现金超限、订阅额度超限、限额填 `0`、低于准入保底额、未配置闭锁及轮内续租失败）统一使用同一句文案：

- **中文**：`今日剩余额度不足以开启新一轮对话，额度于每日 00:00（部署时区）重算。如需调整请联系管理员。`
- **英文**：`Insufficient remaining daily quota to start a new turn. Quota resets daily at 00:00 (deployment timezone). Contact an administrator to adjust your limit.`
- **网页端跳转链接**：多用户模式复用 `chat.errorLinkViewUsage`（`查看用量` / `View usage`，`web/src/locales/zh-CN.json:1620`、`web/src/locales/en-US.json:1633`）；单人 OSS 模式保留 `dalton.budget.adjust`（`调整日预算`）。

### 5.2 对话内红底横幅展示与解除时机

1. **后端调用方收敛**：`format_daily_budget_exhausted_message` 全仓共 3 处生产调用方（准入拒绝 `src/dalton/budget/gate.py:130`、轮内续租失败 `src/dalton/budget/port.py:450`、单次现金调用 `src/dalton/llm/complete.py:1268`），统一改为调用 `format_daily_limit_cooldown_message(locale)` 并删除旧函数。`429` 载荷保留 `type: "dalton_daily_budget"`、`used_credits`、`credit_limit`、`remaining_credits`、`retry_after`，补充 `limit_kind: "cash" | "notional"`。
2. **前端红底横幅与暂停卡链接统一**：在 `web/src/lib/dalton/budgetSettings.ts` 提供 `buildDaltonBudgetLinks()`（`isDaltonAuth` 多用户返回 `chat.errorLinkViewUsage` 指向 `/settings?tab=budget#dalton-budget`，单人 OSS 返回 `dalton.budget.adjust`）：
   - **准入拒绝红底横幅**：`web/src/utils/rateLimitError.ts:135-185`（`buildRateLimitError`）增加 2 行 `DALTON-HOOK(budget-admission)`，**仅当 `info.type === 'dalton_daily_budget'` 时**替换为 `buildDaltonBudgetLinks()`，其他 `429` 交给上游原逻辑；对话底部继续由 `<ErrorBanner>`（`ChatView.tsx:1924-1934` → `error-banner.tsx:205-255`）以模型报错同款红底警示样式渲染。
   - **轮内暂停卡（实时与历史回放共用）**：实时流 `web/src/pages/ChatAgent/session/interrupts/fromLiveEvent.ts:256` 与历史记录 `fromHistoryEvent.ts:375` 共用 `buildCreditPauseState`（`creditPauseCard.ts:12-34`），将其 `:30-32` 链接改为调用 `buildDaltonBudgetLinks()`。
3. **解除时机**：到达部署时区次日 `00:00` 当日累计归零自动恢复；管理员在成员面板调高或清空保存后直写 `dalton_budget_config`，下一轮即时恢复。

---

## 6. 界面

**结论：成员限额编辑放入 `DaltonMembersCard.tsx` 每行内置 `<Disclosure>` 展开区，用词、输入 `step` 与校验方式对齐 `DaltonBudgetCard.tsx`（可保存 `$0.01`），保底额由后端接口透传供前端判断与插值。**

### 6.1 管理员侧：成员列表行内限额编辑（`DaltonMembersCard.tsx`）

1. **复用现有预算查询与保底透传**：同页 `DaltonTeamMembersPanel.tsx:18-24` 已挂载 `DaltonTeamBudgetCard.tsx:38` 调用 `useDaltonBudget(allowed)`（`GET /api/v1/dalton/budget`）；`DaltonMembersCard.tsx` 复用该查询缓存读取 `team_default_daily_cap_usd`、`budget_gate_enabled`（门禁关闭时复用一行 `settings:dalton.budget.gateOffAdminDesc`）及后端带出的 `admission_floor_usd`（亦由 `GET /api/v1/dalton/members` 带出）。
2. **控件、输入写法与用词（对齐 `DaltonBudgetCard.tsx:114-127, 230-232, 308-328`）**：
   - `meta` 区：该成员设置了任一专属限额时常显摘要，沿用用量卡用词：`每日总上限 $20.00 · 订阅额度（按市价估算）$50.00`。
   - `trailing` 区（档位 `<Select>` 左侧）：`<Button type="button" variant="outline" size="sm" className="h-9 md:h-8 text-xs gap-1" aria-expanded={isExpanded}>` 配折叠箭头与「限额 / Limits」。
   - `<Disclosure>` 展开区（`DaltonKeyValueList.tsx:33-53`）：放置两行 `<SettingRow>`（`SettingsLayout.tsx:54-94`），输入框统一采用 `DaltonBudgetCard.tsx:314-327` 的写法 `<Input type="number" min="0" step="0.5" className="w-full md:w-44 h-9 md:h-8 text-xs tabular-nums" />`，点击底部「保存」`<Button type="button">` 时按 `inputRef.current?.validity?.badInput` 与 `Number.isFinite(n) && n >= 0` 校验（能正常输入并保存 `$0.01`）：
     - 第 1 行复用 `settings:dalton.budget.dailyCapLabel`（`每日总上限（USD）`），团队默认占位文字复用 `settings:dalton.budget.dailyCapPlaceholderTeam`；当输入非空且 `< admission_floor_usd`（含 `0`）时渲染 `<DaltonInlineNotice tone="warning">`。
     - 第 2 行使用 `settings:dalton.members.subDailyCapLabel`（`订阅额度上限（USD，按市价估算）`），占位符 `不限`；当 `isExplicitZeroInput` 为真时渲染 `<DaltonInlineNotice tone="warning">`。
3. **搜索词收归 Dalton 侧**：在 `web/src/lib/dalton/budgetSettings.ts` 定义 `DALTON_MEMBERS_SEARCH_ENTRIES`（原样带上 `anchor: 'dalton-members'` 与 `visibleWhen: canShowDaltonMembersCard`，追加每日限额中英关键词），上游 `web/src/pages/Settings/sections.ts:444-445` 既有 `// DALTON-HOOK(settings-section)` 下只留一行 `...DALTON_MEMBERS_SEARCH_ENTRIES`。

### 6.2 成员个人侧：只读限额与单人 OSS 自管（`DaltonBudgetCard.tsx`）

- 顶部双列 `<DaltonKeyValueGrid columns={2}>`（`DaltonBudgetCard.tsx:277-292`）：左列 `todayCashLabel` 显示 `$spent / $cap`；右列 `todaySubEquivLabel`（「今日个人已用（订阅额度，按市价估算）」）显示 `$sub_notional / $notional_cap`（未设上限显示 `$sub_notional / 不限`）。
- 表单与保存逻辑（`DaltonBudgetCard.tsx:83-179, 307-338`）：多用户模式（`isDaltonAuth`）隐藏日限额输入行、提示由管理员设置，并在 `handleSaveBudget` 中仅校验和提交 `default_task_cap_usd` 与 `unattended_cash_daily_cap_usd`；单人免密 `oss` 模式在 `applySettings`（`:88-102`）与 `handleSaveBudget`（`:110-179`）中同步初始化、校验并提交 `daily_cap_usd` 与 `notional_daily_cap_usd`。

### 6.3 界面新增与复用中英文案（`web/src/locales/settings/{zh-CN,en-US}.json`）

- **直接复用已有键**：`budget.dailyCapLabel`（`每日总上限（USD）` / `Daily total cap (USD)`）、`budget.dailyCapPlaceholderTeam`（`团队默认 {{amount}}` / `Team default {{amount}}`）、`budget.gateOffAdminDesc`。
- **新增词条**：

| i18n 键（`settings:dalton.*`） | 中文（`zh-CN`） | 英文（`en-US`） |
|---|---|---|
| `members.limitsAction` / `members.limitsActionAria` | `限额` / `设置 {{name}} 的每日花费限额` | `Limits` / `Set daily spending limits for {{name}}` |
| `members.limitsSummary` | `每日总上限 {{cash}} · 订阅额度（按市价估算）{{sub}}` | `Daily total cap {{cash}} · Subscription quota (at list price) {{sub}}` |
| `members.limitUnlimited` | `不限` | `Unlimited` |
| `members.dailyCapHint` | `统计按量付费与自带现金密钥的真实扣费。留空跟随团队默认；低于 {{floor}}（含填 0）时等同暂停该成员所有新轮次。` | `Counts real charges from pay-as-you-go and personal cash API keys. Leave blank to follow the team default; a limit below {{floor}} (including 0) pauses all new turns for this member.` |
| `members.subDailyCapLabel` | `订阅额度上限（USD，按市价估算）` | `Subscription quota cap (USD, at list price)` |
| `members.subDailyCapHint` | `统计订阅额度（按市价估算）的每日用量。留空表示不限；填 0 会拒绝该成员所有新轮次。` | `Counts daily subscription quota usage (estimated at list price). Leave blank for unlimited; entering 0 blocks all new turns for this member.` |
| `members.lowLimitWarning` | `当前输入会拒绝该成员所有新对话轮次，直到管理员调高或清空保存。` | `This value blocks all new turns for this member until an administrator raises or clears it.` |
| `members.limitsSavedNotice` / `members.limitsSaveFailed` | `已保存「{{name}}」的每日限额。` / `保存每日限额失败，请稍后重试。` | `Saved daily limits for “{{name}}”.` / `Failed to save daily limits. Please try again.` |
| `budget.managedByAdminHint` | `每日总上限与订阅额度上限（按市价估算）由管理员在「成员与权限」中统一设置。` | `Daily total cap and subscription quota cap (at list price) are managed by administrators under Members & Access.` |

---

## 7. 分离与插件化

**结论：挂 `CORE_CAPABILITY`，Everflow 与独立核心安装共用同一套代码与迁移；核心代码零 Everflow 专属内容；后端零上游改动，前端上游文件仅 3 处 1–2 行 `DALTON-HOOK`。**

1. **能力与单层开关**：`src/dalton/capabilities.py:2146-2150` 登记 `("router.py", "update_member_budget_endpoint"): CORE_CAPABILITY`；沿用现有 `DALTON_BUDGET_GATE`，语言回退复用 `src/dalton/user_locale.py:33-72`（内部仅读 `src.dalton.profile.resolve_profile`）。独立核心安装（`DALTON_PROFILE=core`、`DALTON_AUTH_MODE=local`）直接可用。
2. **上游 `DALTON-HOOK` 边界与类型一致**：后端上游文件 `0` 处改动；前端 `web/src/utils/rateLimitError.ts:135`（2 行 `DALTON-HOOK(budget-admission)`，仅拦截 `type === 'dalton_daily_budget'`）、`web/src/pages/ChatAgent/session/interrupts/creditPauseCard.ts:28-33`（既有 `DALTON-HOOK(pause-links)` 改调 `buildDaltonBudgetLinks()`）、`web/src/pages/Settings/sections.ts:444-445`（既有 `DALTON-HOOK(settings-section)` 下留 1 行 `...DALTON_MEMBERS_SEARCH_ENTRIES`），入参与返回类型与上游一致；受保护清单文件零改动，迁移 `d086` 进 Dalton 迁移链。

---

## 8. 拆分计划（两步合并后一起部署）

### Step 1：后端（迁移、汇总归属与名义检查、单句双语文案、管理员接口、实跑脚本与登记）

1. `src/dalton/migrations/versions/d086_per_user_notional_daily_cap.py`（新增：基于 `d085_channel_session_bot.py:19-20` 加 `notional_daily_cap_usd` 列）
2. `src/dalton/database/budget.py:33-85`（`fetch_budget_config`、`upsert_budget_config` 读写 `notional_daily_cap_usd`）
3. `src/dalton/budget/service.py:60-82, 504-718, 852-1008`（`_local_day_bounds` 按两个 UTC 时刻相减算 `retry_after`；`:568-581` 算 `subscription_notional_usd` 时仅累计 `j.get("user_id") == user_id` 的行；输出 `notional_daily_cap_usd`、`notional_cap_usd` 与 `admission_floor_usd`；新增单点函数 `is_notional_daily_cap_exhausted`）
4. `src/dalton/budget/port.py:31-48, 447-457`（删除 `format_daily_budget_exhausted_message`，新增统一单句双语函数 `format_daily_limit_cooldown_message` 并在轮内续租失败 `:450` 调用）
5. `src/dalton/budget/gate.py:14-18, 91-155`（`enforce_local_admission` 现金通过后调用 `is_notional_daily_cap_exhausted`，超限调 `format_daily_limit_cooldown_message` 输出双语 `429` 与 `limit_kind`）
6. `src/dalton/autonomy/preflight.py:414-444`（`_check_budget_available` 在 `local_gate_enabled()` 为真时调用 `is_notional_daily_cap_exhausted(snap)`）
7. `src/dalton/llm/complete.py:21, 1268`（`_check_cash_budget_admission` 现金逻辑保持原样，仅把旧文案函数调用切至 `format_daily_limit_cooldown_message`）
8. `src/dalton/database/members.py:32-120`（`_format_member_role_row` 输出 JSON 可序列化的 `float | None` 类型 `daily_cap_usd` 与 `notional_daily_cap_usd`；`list_members_with_roles` 与 `get_member_with_role` `LEFT JOIN dalton_budget_config`）
9. `src/dalton/app/router.py:83-91, 946-1025, 3406-3520`（`GET /members` 带出 `admission_floor_usd`；新增 `PUT /api/v1/dalton/members/{user_id}/budget`；`BudgetSettingsUpdateRequest` 加 `notional_daily_cap_usd` 并在多用户模式拒写两项日限额）
10. `src/dalton/capabilities.py:2146-2150`（登记 `("router.py", "update_member_budget_endpoint"): CORE_CAPABILITY`）
11. `src/dalton/settings_registry.yaml:939-949, 1624-1632` 与 `plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md:25`（按第 3 节原句替换并新增 `dalton.members.budget`，同步更新 `tests/unit/dalton/snapshots/everflow/{app_env_dalton,app_env_empty}/{manifest.json,langalpha_doc_assembled.txt}`）
12. 实跑脚本与证据工具：
    - `scripts/dalton/realrun/check_env.py:487-523, 705-706`：新增 `upsert_test_daily_cap_usd(user_id, daily_cap_usd, *, dsn=None)`，用 `psycopg` 对 `dalton_budget_config` 执行 `INSERT ... ON CONFLICT (user_id) DO UPDATE`（支持具体美元数与 `None` 恢复继承），`_restore_budget_state` 与 `check_conversation_transport` 改调该函数；
    - `scripts/dalton/realrun/_common.py:231-260, 406-410`：`settings_api_budget` 的 `_SETTINGS_BUDGET_RE` 入口改为新直写标识 `check_env.upsert_test_daily_cap_usd`，`:244` 的 `direct_budget_insert` 禁止规则原样保留；
    - `scripts/dalton/realrun/g1_budget.py:273-276, 586-589, 856-859, 938-942`、`g3_publish.py:808-812, 835-840`、`g4_autonomy.py:971-981, 1490-1495, 1515-1519`：设置与恢复 `daily_cap_usd` 统一调用 `upsert_test_daily_cap_usd` 并同步 `synthetic` 的 `entry_point`，`g1_budget.py:273` 横幅匹配改为新统一文案；
    - `scripts/dalton/realrun/g2_providers.py:276-280, 313-316, 365-369, 537-540`：`daily_cap_usd` 设置与恢复改调 `upsert_test_daily_cap_usd`；`:313-315` 与 `:365-369` 保留个人 `PUT /api/v1/dalton/budget` 调用且仅传 `{"default_task_cap_usd": 1.0}`；新管理员路由 `PUT /api/v1/dalton/members/{user_id}/budget` 由 G2 复用 `_invoke_and_record` 以现有服务令牌调用一次并断言 `403`（覆盖拒绝路径），不新增豁免表。
13. 后端单测：`tests/unit/dalton/test_budget_port.py:16, 49-60`、`tests/unit/dalton/test_autonomy_preflight.py:659-685`、`tests/unit/dalton/test_budget_team_fields.py`、`tests/unit/dalton/test_members_api.py:121-180`（更新 `test_list_members_returns_formatted_roster_for_admin` 并增补管理员限额接口用例）、`tests/unit/dalton/test_realrun_evidence_tools.py:128-165, 615, 1034-1102`。

### Step 2：前端（成员面板限额编辑、个人只读视图、两处链接钩子、搜索词与双语文案）

1. `web/src/lib/dalton/budgetSettings.ts:74-98`（新增 `buildDaltonBudgetLinks`、`buildDaltonRateLimitError` 与保留 `visibleWhen: canShowDaltonMembersCard` 和 `anchor: 'dalton-members'` 的 `DALTON_MEMBERS_SEARCH_ENTRIES`）
2. `web/src/utils/rateLimitError.ts:135-145`（2 行 `DALTON-HOOK(budget-admission)`：仅在 `info.type === 'dalton_daily_budget'` 时调用 `buildDaltonRateLimitError`）
3. `web/src/pages/ChatAgent/session/interrupts/creditPauseCard.ts:28-33`（`DALTON-HOOK(pause-links)` 改调 `buildDaltonBudgetLinks`，多用户用 `chat.errorLinkViewUsage`、单人 OSS 保留 `dalton.budget.adjust`）
4. `web/src/pages/Settings/sections.ts:30-31, 444-445`（`DALTON-HOOK(settings-section)` 下改为一行 `...DALTON_MEMBERS_SEARCH_ENTRIES`）
5. `web/src/pages/Settings/utils/daltonApi.ts:36-65, 323-365, 526-605`（扩展 `admission_floor_usd`、成员与预算响应类型，新增 `updateDaltonMemberBudget`）
6. `web/src/pages/Settings/panels/dalton/DaltonMembersCard.tsx:149-165, 498-586`（复用 `useDaltonBudget` 与后端 `admission_floor_usd`，成员行增加限额摘要、「限额」按钮及 `<Disclosure>` 内 `step="0.5"` 双限额表单）
7. `web/src/pages/Settings/panels/dalton/DaltonBudgetCard.tsx:83-179, 277-338`（顶部双列只读显示现金与订阅额度「已用 / 限额」；多用户模式隐藏日限额输入行并在保存逻辑中跳过，单人 OSS 模式同步初始化、校验与保存两项日限额）
8. `web/src/locales/settings/zh-CN.json:990-1140` 与 `web/src/locales/settings/en-US.json:891-1040`（新增第 6.3 节中英文词条）
9. 前端单测：`web/src/pages/Settings/panels/dalton/__tests__/DaltonMembersCard.test.tsx`、`web/src/pages/Settings/panels/dalton/__tests__/DaltonBudgetCard.test.tsx`、`web/src/utils/__tests__/rateLimitError.test.ts`、`web/src/config/__tests__/publicConfig.test.ts:610-643`。

---

## 9. 验收

### 9.1 Step 1（后端）验证命令与验收点

- **核心测试点**：① `notional_daily_cap_usd` 为 `NULL` 时订阅不限，达上限或填 `0` 时 `enforce_local_admission` 抛 `429`；`_check_budget_available` 仅在 `local_gate_enabled()` 为真时执行名义超限判断；② `service.py` 算 `subscription_notional_usd` 同时覆盖两类数据：尝试表（`dalton_llm_journal_attempts`）中归属该成员的行计入、旧账本（`dalton_llm_journal`）中 `user_id IS NULL` 的行排除，且 `by_provider`、`journal_unknown_usage_*` 与现金口径保持原样；③ 现金三层默认继承链与全空 `$0` 闭锁保持现有断言全绿，`Retry-After` 在夏令时切换日等于两个 UTC 时刻秒差；④ 准入与轮内续租均按 `users.locale` 返回第 5.1 节统一单句中英文案；⑤ `_format_member_role_row` 输出的限额可经 `JSONResponse` 正常序列化，`PUT /members/{user_id}/budget` 仅放行管理员网页会话，多用户个人 `PUT /budget` 拒写两项日限额。
- **定向验证命令**：
  ```bash
  .venv/bin/ruff check --select F821,F841,F811,F401 src/dalton/budget src/dalton/database src/dalton/autonomy src/dalton/llm src/dalton/app src/dalton/migrations/versions scripts/dalton/realrun tests/unit/dalton
  .venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/unit/dalton/test_budget_port.py tests/unit/dalton/test_budget_gate.py tests/unit/dalton/test_autonomy_preflight.py tests/unit/dalton/test_budget_team_fields.py tests/unit/dalton/test_members_api.py tests/unit/dalton/test_settings_registry.py tests/unit/dalton/test_core_capabilities_gate.py tests/unit/dalton/test_everflow_profile_parity.py tests/unit/dalton/test_realrun_evidence_tools.py tests/unit/server/dependencies/test_usage_limits.py tests/unit/dalton/test_billing_gaps.py tests/unit/dalton/test_complete_parse_failure_billing.py
  ```
- **数据库迁移验收**（lead 在测试库执行）：`alembic -c src/dalton/alembic.ini upgrade head` → `alembic -c src/dalton/alembic.ini downgrade -1` → `alembic -c src/dalton/alembic.ini upgrade head` 往返通过。

### 9.2 Step 2（前端）验证命令与端到端验收

- **核心测试点**：① `DaltonMembersCard` 展开成员限额编辑、可输入并保存 `$0.01`、清空发 `null`、利用后端返回的 `admission_floor_usd` 做低额警示与文案插值、复用 `budget.dailyCapPlaceholderTeam` 与「每日总上限」「订阅额度（按市价估算）」用词；② `DaltonBudgetCard` 多用户模式隐藏日限额输入并只提交单任务/自动任务上限，单人 OSS 模式可读写两项日限额；③ **准入拒绝红底横幅**（`rateLimitError.ts` 仅拦截 `type === 'dalton_daily_budget'`，其余 `429` 保持上游原逻辑）与**轮内暂停卡**（实时 `fromLiveEvent.ts:256` 与历史 `fromHistoryEvent.ts:375` 共用 `buildCreditPauseState`）在多用户下均展示 `chat.errorLinkViewUsage`「查看用量」链接，单人 OSS 下均保留「调整日预算」链接；④ 设置搜索命中锚点 `dalton-members` 且遵守 `canShowDaltonMembersCard` 可见性。
- **定向验证命令**：
  ```bash
  set -o pipefail; (cd web && pnpm exec vitest run src/pages/Settings/panels/dalton/__tests__/DaltonMembersCard.test.tsx src/pages/Settings/panels/dalton/__tests__/DaltonBudgetCard.test.tsx src/utils/__tests__/rateLimitError.test.ts src/config/__tests__/publicConfig.test.ts 2>&1 | grep -aE "FAIL|Test Files|Tests ")
  (cd web && pnpm typecheck)
  DALTON_BASE_REF=HEAD bash scripts/dalton/check_hooks.sh
  ```
- **手工端到端验收**（两步合并部署后）：管理员在「设置 → 成员与权限 → 团队成员」将某测试成员订阅额度上限设为 `0.01` 保存 → 切该成员在「用量与预算」确认只读看到 `$0.01` 上限 → 发起第 1 轮订阅模型对话跑完超 `$0.01` → 发第 2 轮确认被拦并在对话底部弹出红底冷却横幅（统一单句中/英文案 +「查看用量」链接），且历史与实时轮内额度暂停卡同样显示「查看用量」链接 → 管理员清空该成员限额保存后，该成员再次发送立即恢复。

---

## 10. 不处理

1. **单轮运行中途跨越名义限额**：一轮对话（含其已派发的同步或后台子智能体）开始时未达名义限额、结束时超出属已接受行为，本轮正常跑完，下一轮开始时进入冷却。
2. **同一时刻并发起跑跨越名义限额**：名义限额免预留，同一成员在首轮落账前同时获准的并发新轮次允许跑完，落账后阻断后续新轮次。
3. **存量 7 名成员自设的 `daily_cap_usd`**：原值保留在 `dalton_budget_config`，上线后直接作为管理员在成员面板里看到和可修改的每日总上限；上线时由 lead 把这 7 个值告诉管理员确认。


## 11. 定稿补充（第 3 轮评审后，lead 定）

1. **实跑恢复单任务上限**：`_restore_budget_state` 用 `upsert_test_daily_cap_usd` 恢复 `daily_cap_usd`，并照旧用个人 `PUT /api/v1/dalton/budget` 只传原 `default_task_cap_usd` 恢复单任务上限（多用户下该字段仍允许本人写）；`test_realrun_evidence_tools.py` 同时核对两项恢复。
2. **轮内暂停卡链接不按类型区分**：`DALTON-HOOK(pause-links)` 维持现状对所有额度暂停卡统一替换链接（多用户「查看用量」、单人 OSS「调整日预算」），不在暂停载荷里新增拒绝类型字段。单任务预算暂停卡显示「查看用量」同样合适。准入横幅仍只在 `type === "dalton_daily_budget"` 时替换链接。
3. **门禁关闭时的低额警示**：成员行沿用 `DaltonBudgetCard.tsx:329` 一带现有的按门禁状态切换警示文案的做法（同一判断，不另写一份）。
4. **登记表**：`dalton.members.budget` 补 `web_entry`：「设置 → 团队管理 → 成员与权限 → 团队成员 → 限额」。
5. 验收命令：前端两条命令各在子 shell 中执行；账本回归测试（`test_billing_gaps.py`、`test_complete_parse_failure_billing.py`）已加入 §9.1 定向命令。
