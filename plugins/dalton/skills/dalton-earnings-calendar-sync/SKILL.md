---
name: dalton-earnings-calendar-sync
description: "按个人指定代码或覆盖列表，每周核查官方财报披露日并同步至本人拥有的 Google 或飞书日历；支持对话按需创建、修改与停用。"
report_profiles: [earnings-calendar-sync]
report_profile_labels: {earnings-calendar-sync: {zh-CN: "个人财报日历同步", en-US: "Personal Earnings Calendar Sync"}}
reads_owner_watchlist: true
writes_tracker_calendar: true
depends_on_skills: [dalton-conventions]
---

# 个人财报日历同步

按个人指定的股票代码列表或本人覆盖列表，每周核查官方财报披露日并同步至本人拥有的 Google 日历或飞书日历。每位成员最多维护一条同步任务，账本与日程按任务隔离。

## 1. 对话配置（新建 / 改绑 / 改名单 / 启停）

在本人私密对话（如 Home 工作区对话）中执行：

1. **查询可用日历**：调用 `dalton_calendar(action="list_calendars", owner_only=True)`，获取本人已连接且拥有 `owner` 权限的 Google / 飞书日历候选列表。如尚未连接或未授予日历写入权限，按 `references/setup-and-troubleshoot.md` 指引前往「设置 → 外部集成」完成授权。
2. **确认未明确选项**：仅向用户确认尚未给出的选项——目标日历（已连接两个渠道时二选一）、同步名单（明确代码列表，或传 `tickers=[]` 动态跟随本人覆盖列表中开启「财报日历」的公司——按「设置 → 关注列表 → 档位策略」的财报日历开关与单家公司覆盖决定）以及运行时间（默认每周六 07:00）。
3. **保存或启停任务**：调用 `dalton_schedule_automation`：
   - 新建、改绑或改名单：`action="upsert"`，传入 `calendar_provider`（<!-- DALTON_CAP:feishu_calendar -->`"google"` 或 `"feishu"`<!-- DALTON_CAP_ELSE -->`"google"`<!-- /DALTON_CAP -->，取 `list_calendars` 返回的渠道）、`calendar_id`、`tickers`（更新时省略某项即保留原值），可选 `cron_expression`。
   - 仅改运行时间：`action="upsert", name="dalton-my-earnings-calendar", cron_expression="..."`。
   - 暂停或恢复：`action="pause", name="dalton-my-earnings-calendar"` 或 `action="resume", name="dalton-my-earnings-calendar"`。
   - 服务端固定任务名为 `dalton-my-earnings-calendar`、固定执行本技能指令、设置 `scope="personal"` 并落在本人 Home 工作区；跨日历平台或换子日历改绑会在同一条 `automation_id` 上更新绑定。

## 2. 定时周扫执行

脚本位于 `.agents/skills/dalton-earnings-calendar-sync/scripts/earnings_calendar_sync.py`。所有命令均使用 `--workspace-dir <workspace>`、`--automation-id <automation_id>` 与 `--json`，状态统一保存在工作区相对路径 `state/earnings-calendar-sync/<automation_id>/`。本轮输入名单路径取自唤醒说明 `<watchlist_input>` 的 `coverage_file`。

### 步骤 1：日历连通检查与本地自检

先调用一次只读连通检查（省略 `plan`）：

```python
dalton_calendar(action="earnings_sync")
```

从返回结果取得 `automation_id`、`provider`、`calendar_id` 与 `provider_account_id`。连通失败时直接向用户说明返回的原因（例如需要重新授权或权限缺失）并结束本轮。

接着运行本地自检：

```bash
python3 .agents/skills/dalton-earnings-calendar-sync/scripts/earnings_calendar_sync.py \
  --json self-test --workspace-dir <workspace> \
  --automation-id <automation_id> \
  --coverage-file <coverage_file>
```

收到 `<watchlist_owner_notice>` 且无输入文件时，改为传 `--owner-status <status>`。

### 步骤 2：账本滚动与队列读取

```bash
python3 .agents/skills/dalton-earnings-calendar-sync/scripts/earnings_calendar_sync.py \
  --json roll --workspace-dir <workspace> \
  --automation-id <automation_id> \
  --provider <provider> --calendar-id <calendar_id> \
  --provider-account-id <provider_account_id>
```

- 首轮运行时自动初始化空账本并写入当前绑定头。
- 检测到 `(provider, calendar_id)` 与原账本不同时，按新目标初始化空账本（旧目标历史日程原样保留并在汇总中告知用户）。
- 已有过期 `confirmed` 条目会自动滚入 `reported` 并在 `pending` 登记下一期标签。
- 若本轮跳过个人名单（`skipped_personal_watchlist` 为 true），直接跳到步骤 5 输出跳过汇总。

运行 `list` 获取按优先级（`pending` → 未来 `confirmed` → 其余，按 A→D 分组）排好的待核查队列：

```bash
python3 .agents/skills/dalton-earnings-calendar-sync/scripts/earnings_calendar_sync.py \
  --json list --workspace-dir <workspace> \
  --automation-id <automation_id> \
  --coverage-file <coverage_file>
```

### 步骤 3：逐家核查与记录

按 `references/source-rules.md` 的市场口径逐家核查官方财报发布日与盘前/盘后时段。每家查完立即将 JSON 写入 `state/earnings-calendar-sync/<automation_id>/scans/<美东日期>/inbox/<ticker>.json` 并调用 `record`：

```bash
python3 .agents/skills/dalton-earnings-calendar-sync/scripts/earnings_calendar_sync.py \
  --json record --workspace-dir <workspace> \
  --automation-id <automation_id> \
  --coverage-file <coverage_file> \
  --input state/earnings-calendar-sync/<automation_id>/scans/<美东日期>/inbox/<ticker>.json
```

必填字段：`ticker`、`name`、`status`、`earnings_date`、`timing`、`quarter_label`、`confidence`、`source_url`、`evidence`、`notes`、`group`。

### 步骤 4：生成计划、单次同步日历与落盘

运行 `plan` 生成带绑定信息的同步计划（事件标题、起止时间、时区、受管标记与去重均由后端统一生成；移出本轮名单的公司未来日程会自动加入 `deletes` 并在 `commit` 后清理）：

```bash
python3 .agents/skills/dalton-earnings-calendar-sync/scripts/earnings_calendar_sync.py \
  --json plan --workspace-dir <workspace> \
  --automation-id <automation_id> \
  --coverage-file <coverage_file> \
  --provider <provider> --calendar-id <calendar_id>
```

- 若返回 `has_changes` 为 true，调用 1 次 `dalton_calendar(action="earnings_sync", plan=<plan>)`，将返回的 JSON 写入 `state/earnings-calendar-sync/<automation_id>/scans/<美东日期>/sync_result.json`，再运行 `commit`：
  ```bash
  python3 .agents/skills/dalton-earnings-calendar-sync/scripts/earnings_calendar_sync.py \
    --json commit --workspace-dir <workspace> \
    --automation-id <automation_id> \
    --coverage-file <coverage_file> \
    --sync-result state/earnings-calendar-sync/<automation_id>/scans/<美东日期>/sync_result.json
  ```
- 若 `has_changes` 为 false，直接运行 `commit --no-changes` 记录本轮完成状态。

### 步骤 5：输出汇总

```bash
python3 .agents/skills/dalton-earnings-calendar-sync/scripts/earnings_calendar_sync.py \
  --json summary --workspace-dir <workspace> \
  --automation-id <automation_id> \
  --coverage-file <coverage_file>
```

（跳过个人名单时改为传 `--owner-status <status> --owner-reason <reason>`。）

将返回的 `text` 直接作为本轮最终回复输出。若任务同时配置了 `report_profile` 且会话挂载了 `automation_report`，再以脚本返回的 `report_run_id` 提交 `automation_report(action="submit", report_run_id=..., material="yes", text=...)`。

## 按需参考

- 接入配置、授权排错与改绑说明：`references/setup-and-troubleshoot.md`
- 美/港/A 股官方来源判定口径与字段规范：`references/source-rules.md`
