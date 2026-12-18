# Everflow 生产财报任务切流手册（旧任务 → 按人任务 `dalton-my-earnings-calendar`）

把 Richard 现有财报任务（`dalton-richard-earnings`）切换为按人任务 `dalton-my-earnings-calendar`（设计见 [earnings-calendar-per-user.md](../../../../docs/dalton/design/earnings-calendar-per-user.md) §6.1）。切换始终新建或复用个人任务、旧任务只改为 `disabled`（原字段与旧账本保留在原工作区）。

**全部命令均在运行中的后端容器内执行**（自动初始化数据库连接池）：

```bash
PY="docker exec dalton-langalpha-backend-1 uv run --no-sync python"
CUTOVER="$PY scripts/dalton/ops/prod/earnings_calendar_cutover.py"
# 目标成员的 user_id 按他的登录邮箱查一次（.env 里已设 DALTON_TRACKER_CALENDAR_OWNER_ID 时直接使用该值）：
RICHARD_USER_ID=$(docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc \
  "SELECT user_id FROM users WHERE lower(email) = lower('<目标成员邮箱>');")
```

> **注意**：
> - 切换窗口放在两次周六周扫之间；**切换窗口内不要在网页手动运行旧任务或新任务**。
> - `plan` 与 `verify` 在 OAuth 令牌过期时会走正常刷新路径（可能更新数据库连接记录中的令牌与状态），其余严格只读（不改任务、不写日程、不改账本）。

## 1. 确认 Home 正在运行并执行预检（`plan`，旧任务仍启用时即可运行）

1. 先在网页打开 Richard 的 **Home** 工作区，确认 Home 处于 `running` 状态（沙箱为实际文件来源，`apply` 与 `verify` 均要求 Home 运行中）。
2. 运行只读预检：
   ```bash
   $CUTOVER plan --user-id "$RICHARD_USER_ID"
   ```
   `plan` 默认按脚本自己的顺序解析目标日历；仅当返回 `missing_target_calendar_id` 时，再附带 `--calendar-id` 重跑（值取宿主机研究服务配置 `~/.config/dalton/research-host.env` 中的 `DALTON_GCAL_CALENDAR_ID`，通过 `scripts/dalton/ops/gws_migration_probe.py` 的 `_load_research_host_env()` 静默读入变量或手动查看后传入，后续 `apply` 同样附带该参数）。
- **通过**：退出码 `0`、`ok: true`、`reasons: []`；核对 `home_workspace.running: true`、`legacy_automation`（旧任务 ID、原工作区与旧账本路径）、`target_automation.mode`（`create_personal` 或 `reuse_existing`）、`calendar.owner_verified: true`、`calendar.missing_remote_event_ids: []`、`calendar.unowned_remote_event_ids: []`；复用已有个人任务时其目标账本须不存在或为空。
- **回退**：无业务写入；未通过时按 `reasons` 排查后再继续。

## 2. 暂停旧任务、确认目标任务暂停并排空在途执行

1. 在网页「自动化」暂停旧任务（`DALTON_TRACKER_CALENDAR_AUTOMATION_ID`）；若已存在目标个人任务 `dalton-my-earnings-calendar`，确认它同样为非 `active`（`paused`）。
2. 在后端容器内排空，确认两条任务均无 `pending` / `waiting` / `running` 三态在途执行（若复用已有个人任务，同时传入两条 `--automation-id`）：
   ```bash
   $PY scripts/dalton/ops/gws_migration_probe.py drain --target calendar --wait-seconds 60 \
     --automation-id "<旧任务 ID>" [--automation-id "<已有目标任务 ID>"]
   ```
- **通过**：两条任务均非 `active`，且 `drain` 退出码 `0`、`drained: true`、`running_count: 0`（`pending`/`waiting`/`running` 合计 0）。
- **回退**：重新启用旧任务即可（尚未执行切换）。

## 3. 执行切换（`apply --confirm`）

```bash
$CUTOVER apply --user-id "$RICHARD_USER_ID" --confirm
```

命令按序执行：确认 Home 正在运行、旧/目标任务均非 `active` 且无 `pending`/`waiting`/`running` 执行 → 旧任务只改为 `disabled`（其余字段原样保留）、持久化层新建或复用 `scope="personal"` 目标任务 → 对未来 `confirmed` 与 `pending_delete_event_ids` 原地补写 `automation_id` 标记（带 `notificationLevel=NONE`、保留事件 ID）→ 经后端工作区文件入口写入运行中的 Home 沙箱 `state/earnings-calendar-sync/<automation_id>/watchlist.json` 并立即读回核对（重跑命中 `already_copied` 同样读回核对）→ 逐条读回远端事件用新任务归属判断复核。每步幂等可重跑；失败即停并输出 `completed_steps` 与 `failed_step`。

- **通过**：退出码 `0`、`ok: true`、`failed_step: null`、`copy_ledger_with_binding.readback_verified: true`、`verify_remote_event_ids.event_ids_match: true`、`all_owned_by_target_automation: true`。
- **回退**：暂停新任务 `dalton-my-earnings-calendar`，重新启用旧任务（旧任务其余字段与旧账本均原样留在原工作区；原地补标仅在 description 末尾追加标记、不改事件 ID，不影响旧任务运行）。

## 4. 连通验证（`verify`）

```bash
$CUTOVER verify --user-id "$RICHARD_USER_ID"
```

- **通过**：退出码 `0`、`ok: true`、`ledger.ok: true`（从运行中的 Home 沙箱读回通过）、`connectivity_check.calendar_ok: true`（复用后端无 `plan` 的 `earnings_sync` 只读连通检查）。
- **回退**：保持新任务暂停，重新启用旧任务。

## 5. 恢复新任务并观察首跑

在网页「自动化」恢复 `dalton-my-earnings-calendar`，观察切换后第一次周六实跑（产物位于本人 Home `state/earnings-calendar-sync/<automation_id>/scans/<ET日期>/`）：

- **通过（两种正常结果均算通过）**：
  1. **有变更（`plan.json` 中 `has_changes: true`）**：`plan.json`、`sync_result.json`（`mode: "sync"`）与 `commit.json` 均为 `ok: true` 且 `errors: []`，远端零重复新建、零误删。
  2. **无变更（`plan.json` 中 `has_changes: false`）**：不调用写日历、不产出 `sync_result.json` 属正常；`plan.json`（`has_changes: false`）与 `commit.json`（`ok: true`, `applied: []`, `deleted: []`, `errors: []`）即通过。
- **回退 / 异常处理**：
  - **首跑还没开始就失败**（新任务没有任何本次扫描产物）：暂停新任务 `dalton-my-earnings-calendar` 并重新启用旧任务（补标不影响旧任务运行）。
  - **首跑已经开始**（无论结果是否完整）：先在日历上核对本次涉及的事件，再沿新任务往前修复；不退回旧任务，因为旧账本可能仍指向首跑已删除的事件。

## 后续：第 4b 步（不在本手册执行）

首跑观察通过后，另行执行第 4b 步：清理旧技能 `plugins/dalton/skills/dalton-richard-earnings/`、单属主旧代码、以及 `.env` 中的 `DALTON_TRACKER_CALENDAR_OWNER_ID` 与 `DALTON_TRACKER_CALENDAR_AUTOMATION_ID`（`legacy_gws` 本体按 2027-01-31 退役）。
