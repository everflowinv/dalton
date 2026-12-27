# Everflow 生产数据任务配置说明

本目录包含 Everflow 生产运维脚本（不随 Standalone Core 发行包分发）。

仓库的通用脚本与核心发布产物中不包含任何 Everflow 专属真实值（飞书群/用户 ID、Discord 用户/频道、宿主机绝对路径、Windows 远端路径、公司邮箱等）。对于原来直接写在 `src/dalton/data_jobs/`（`batch3_messages.py` 与 `manifest.yaml`）里的默认值，T58 宿主机解释器路径仍留在 `plugins/dalton_data/data_jobs/everflow_defaults.yaml`；T2/T38 的两个真实账号目标（`DALTON_DATA_TASK_DISCORD_DM_TARGET`、`DALTON_DATA_TASK_FEISHU_A_SHARE_DM_TARGET`）已从该文件移除，须写入 `<var_data_root>/config/data_tasks.env`（容器、宿主桥与 `seed --apply` 预检均从此读取）：

- 该文件存在就读，环境变量或 `config/data_tasks.env` 若设置则优先覆盖；核心发布包按 `scripts/standalone/release_exclusions.py` 剔除整个 `plugins/dalton_data/`（`verify_release_tarball.py` 同步拦截），所以 Core 读不到它；T58 的解释器路径因此无需另外配置。T2/T38 的两个账号目标必须写在生产的 `config/data_tasks.env` 里。
- 当需要执行 `seed_openclaw_data.sh --apply` 同步版本化脚本到生产 `var/dalton/openclaw-data/scripts/` 时，请将下表全部必填键写入：

- **`<var_data_root>/config/data_tasks.env`**（默认 `var/dalton/openclaw-data/config/data_tasks.env`，也可在 `<var_data_root>` 挂载目录内通过 `DALTON_DATA_TASKS_CONFIG` 指定自定义文件）——任务容器（通过数据卷挂载）、宿主任务守护进程（`host_task_daemon.py`，`:8952`）与 `seed_openclaw_data.sh --apply` 预检统一以此为持久化配置源，重复键统一取最后一条；
- （可选）后端进程环境 / `.env` 中若同时设置下表键（含 `SEC_USER_AGENT` 与 `DALTON_DATA_TASKS_CONFIG`；解析出的 SEC 身份同时以 `SEC_USER_AGENT` 与 `EDGAR_IDENTITY` 两个键转发），`container_runner.py` 也会在创建临时任务容器时显式转发给容器内脚本（与 `seed_openclaw_data.sh` 共用 `src/dalton/data_jobs/task_config.py` 中的 `/workspace/` 路径映射函数），但**仅写在 `.env` 或当前 shell 环境、未写入 `<var_data_root>/config/data_tasks.env` 的键会被预检判为缺失**。

> **运行时策略**：容器任务与宿主机任务在运行时继续执行工作区 `var/dalton/openclaw-data/scripts/`（及工作区 `skills/.../run.sh`）下的副本。仓库中的 `scripts/dalton/data_assets/scripts/` 作为版本化来源与审查对象，常规 `deploy_main.sh` 不会改写工作区脚本或切换运行路径，部署结束时会检查数据工作区，落后时给出同步命令；需要同步到生产工作区时，由运维显式执行 `bash scripts/dalton/seed_openclaw_data.sh --apply`（内置预检）。
>
> **预检保护**：在 Everflow 形态下执行 `bash scripts/dalton/seed_openclaw_data.sh --apply` 前，脚本以**运行中后端容器实际持有的环境**（`docker inspect` 读取，与任务容器继承同源）及单个配置文件为准进行校验：未设置 `DALTON_DATA_TASKS_CONFIG` 时只检查 `<TARGET_DIR>/config/data_tasks.env`；若设置了自定义 `DALTON_DATA_TASKS_CONFIG`，若仅写入 `.env` 而运行中后端容器尚未更新（`docker restart` 不会重载 `.env`），预检会拦截并提示「需要重建后端」（`docker compose up -d --no-deps --force-recreate backend`）；路径映射与容器运行器共用 `task_config.resolve_data_tasks_config_relative_path`，并且仅检查该单一文件是否齐全（不与默认 `config/data_tasks.env` 合并，重复键取最后一条）。`seed_openclaw_data.sh` 通过统一形态解析器读取 `<repo>/.env` 中的 `APP_ENV` / `DALTON_PROFILE`，不会误把已初始化的 Core 安装当成 Everflow 拦截。

## 必填配置键（Everflow `seed --apply` 预检项）

| 键名 | 兼容旧键 | 用途 |
|---|---|---|
| `DALTON_DATA_TASK_BBG_HOST` | `DALTON_BBG_HOST` | Windows BBG 机器 SSH 目标（格式 `<user>@<host>`），供 `bbg_remote_refresh.sh` 连接刷新与拉取导出文件 |
| `DALTON_DATA_TASK_BBG_CSV_REMOTE` | `DALTON_BBG_CSV_REMOTE` | Windows 端 BBG 导出 CSV 的远端路径，供 `bbg_remote_refresh.sh` 拉取 |
| `DALTON_DATA_TASK_BBG_XLSX_REMOTE` | `DALTON_BBG_XLSX_REMOTE` | Windows 端 BBG 工作簿的远端路径，供 `bbg_remote_refresh.sh` 拉取 |
| `DALTON_DATA_TASK_BBG_REFRESH_CMD` | `DALTON_BBG_REFRESH_CMD` | Windows 端触发 BBG 刷新的命令（非 `--pull-only` 必填），供 `bbg_remote_refresh.sh` 远端执行 |
| `DALTON_DATA_TASK_FEISHU_TRACKING_CHAT_ID` | `DALTON_FEISHU_TRACKING_CHAT_ID` | 飞书 Tracking 群 `chat_id`（`us-etf-monthly-flows`、`weekly-token-usage` 统一读取） |
| `DALTON_DATA_TASK_FEISHU_SEMI_CHAT_ID` | `DALTON_FEISHU_SEMI_CHAT_ID` | 飞书 Semi 群 `chat_id`（`softbank-nav-monitor`、`tsmc-adr-premium` 使用） |
| `DALTON_DATA_TASK_FEISHU_ASIA_TARGET` | `DALTON_FEISHU_ASIA_TARGET` | 飞书 Market Alert 投递目标（`chat:<chat_id>`，`pt-watchlist-asia/us`、`china-2c-hk/us` 统一读取） |
| `DALTON_DATA_TASK_FEISHU_MEGACAP_TARGET` | `DALTON_MEGACAP_FEISHU_TARGET` | 六大科技股相对信号（`megacap_relative_signal_monitor.py`）飞书接收群 `chat_id` |
| `DALTON_DATA_TASK_FEISHU_SENTIMENT_CHAT_ID` | `DALTON_SENTIMENT_DIGEST_CHAT_ID`, `SENTIMENT_DIGEST_CHAT_ID` | 情绪看板每日速览（`sentiment_dashboard_digest.sh`）飞书接收群 `chat_id` |
| `DALTON_DATA_TASK_FEISHU_A_SHARE_DM_TARGET` | — | A 股底部放量监控（T38）飞书私聊目标（`user:<open_id>`），由任务清单的 `message_target.env` 声明 |
| `DALTON_DATA_TASK_DISCORD_DM_TARGET` | — | Discord 个人私聊目标（`user:<id>`，`e_watch_monitor.py`、`cron_command_tasks.py` 读取；消息类任务由任务清单的 `message_target.env` 声明） |
| `SEC_USER_AGENT` | — | SEC EDGAR API 请求头 `User-Agent`（供 T16/T36 半导体早晚报查询；后端按 `SEC_USER_AGENT`、`EDGAR_IDENTITY` 解析出的值转发进任务容器，也可写在 `config/data_tasks.env`） |
| `DALTON_DATA_TASK_GS_PB_PYTHON` | — | 宿主机高盛 PB 周报（T58 `gs-pb-weekly-rundown`）专用 venv Python 绝对路径，由宿主任务运行器（`scripts/dalton/research_runtime/host_runner/`）展开；周报 PDF 由调度器从主管理员飞书个人邮箱预取到 `$DALTON_RUN_DIR/mail/` |

## 可选配置键

| 键名 | 兼容旧键 | 用途 |
|---|---|---|
| `DALTON_DATA_TASK_WORKSPACE` | `DALTON_WORKSPACE`, `OPENCLAW_WORKSPACE`, `WORKDIR` | 运行时数据任务工作区路径（未设置时以当前运行目录 `$PWD` 为准） |
| `DALTON_DATA_TASKS_CONFIG` | — | 显式覆盖配置文件路径（默认 `<runtime_workspace>/config/data_tasks.env`） |
| `DALTON_DATA_TASK_LEGACY_WORKSPACE_PREFIX` | — | 飞书卡片旧绝对图片路径前缀改写（`feishu_send_card.py` 使用，未设置时不改写） |
| `DALTON_DATA_TASK_OPENCLAW_CONFIG` | `DALTON_OPENCLAW_CONFIG` | OpenClaw 配置文件路径（`etf_monthly_flows_tracker.py` 默认 `~/.openclaw/openclaw.json`） |
| `DALTON_DATA_TASK_CHINA_2C_UNIVERSE_DIR` | — | China 2C 股票池 JSON 目录（`china_2c_monitor.py` 默认 `<runtime_workspace>/state`） |

## 漂移检查（只读）

比较仓库基线（含 `seed_openclaw_data.sh` 正常生成的 Antigravity 序列模块与 JSON）与生产 `var/dalton/openclaw-data/`：

```bash
# 默认比较 scripts/dalton/data_assets/{scripts,skills} 与 var/dalton/openclaw-data/{scripts,skills}
.venv/bin/python scripts/dalton/ops/prod/check_data_assets_drift.py

# JSON 输出 / 自定义目录
.venv/bin/python scripts/dalton/ops/prod/check_data_assets_drift.py --json
.venv/bin/python scripts/dalton/ops/prod/check_data_assets_drift.py --repo-dir <repo_assets> --var-dir <prod_var>
```

退出码：`0` 全部一致；`1` 存在漂移或单侧文件（含生产 `var/` 下有而仓库没有的脚本）；`2` 检查根目录缺失或不可读。

## 宿主机任务

清单（`plugins/dalton_data/data_jobs/manifest.yaml`）里 `runner: "host"` 的任务由宿主任务守护进程执行，当前共 10 项：`T1`（`bbg-data-pull-asia`）与 `T29`（`bbg-data-pull-us`）经 SSH 触发 Windows 端拉取 BBG 数据，`T34`（`richard-relative-dashboard-refresh`），`T58`（`gs-pb-weekly-rundown`，由调度器按清单 `mail_attachments` 从主管理员飞书个人邮箱预取 PDF 附件到 `$DALTON_RUN_DIR/mail/`，任务结束后清理），`T60`（`podcast-weekly-pipeline`），`T61`（`weekly-token-usage`）用量统计，`T87`（`model-availability-watch`）模型可用性监控，`T88`、`T89`（`company-signals-collect-am` / `-pm`）采集招聘岗位，`T90`（`company-signals-domains-weekly`）扫描域名 TXT 记录。其余任务（例如 `T22` `us-top-monitor`）是容器任务。执行器说明见 [data-jobs.md](../../../../docs/dalton/features/data-jobs.md) §3。

---

# 异地备份与宿主机运维脚本（`scripts/dalton/ops/prod/`）

本目录集中存放 Everflow 生产专用的异地备份（B2 GitHub 私有仓库配置备份、B3b 每周数据库流式加密上传、B3 每周数据包流式加密上传）、宿主机服务切换、用量采集、模型可用性监控与 `launchd/` 模板。完整系统运维拓扑与故障处置另见 [OPERATIONS.md](../../../../docs/dalton/OPERATIONS.md)。

> 注：`var/dalton/openclaw-data` 当前是 Dalton 数据任务、市场情绪看板与工作区技能资产的活跃卷目录（OpenClaw 守护进程本身已退役，仅保留数据结构）；每周包会通过 `sqlite3` 在线备份 API 对其中 SQLite 库生成一致副本后再打包。

## 1. 加密口令备份到密码管理器

两套备份的加密均使用同一个口令文件（默认 `~/.config/dalton/backup.key`，权限 `0600`）：
- 首次运行脚本时若不存在会自动生成 32 字节随机口令（`openssl rand -base64 32`）。
- **`backup.key` 仅保留在本地与团队密码管理器中，隔离在 Git 仓库与 Google Drive 之外。**
- 生成后立即把 `~/.config/dalton/backup.key` 的内容另存到密码管理器（1Password / Bitwarden 等），供灾备恢复时解密 GitHub 中的 `.enc` 文件与 Google Drive 上的加密包。

手动预生成口令（可选）：
```bash
mkdir -p ~/.config/dalton && chmod 700 ~/.config/dalton
(umask 077 && openssl rand -base64 32 > ~/.config/dalton/backup.key)
chmod 600 ~/.config/dalton/backup.key
```

## 2. 安装 rclone 与 Google Drive 授权（B3）

Google Drive 上传使用 `rclone` 直传，并将 `RCLONE_CACHE_DIR`、`TMPDIR`、日志全部指向外置盘 `/Volumes/EveSSD`（所有 `rclone` 调用前均通过 `env -u` 清空代理环境变量）。

1. 安装 `rclone`：
   ```bash
   brew install rclone
   ```
2. 由用户本人在本机完成一次性的 Google Drive OAuth 浏览器授权：
   ```bash
   rclone config
   ```
   按交互提示新建名为 `gdrive`（与 `offsite-backup.env` 中的 `DALTON_RCLONE_REMOTE` 一致）的 Google Drive 远端，完成后确认 `rclone listremotes` 输出包含 `gdrive:`。

`data_backup.sh` 与 `db_offsite.sh` 在 `rclone` 或远端未配置时发送 `RCLONE_NOT_CONFIGURED` 告警并退出；外置盘未挂载时发送 `EXTERNAL_DRIVE_UNMOUNTED` 告警并退出。

## 3. 初始化配置文件与 GitHub 配置备份仓库（B1 / B2）

1. 复制配置模板并按宿主机真实路径修改（权限 `0600`）：
   ```bash
   mkdir -p ~/.config/dalton && chmod 700 ~/.config/dalton
   cp scripts/dalton/ops/prod/offsite-backup.env.example ~/.config/dalton/offsite-backup.env
   chmod 600 ~/.config/dalton/offsite-backup.env
   ```
2. 准备本地 Git 配置备份仓库并绑定 GitHub 私有仓库：
   ```bash
   mkdir -p ~/Backups/dalton-config-repo
   git -C ~/Backups/dalton-config-repo init -b main
   git -C ~/Backups/dalton-config-repo remote add origin git@github.com:<owner>/<private-repo>.git
   ```

## 4. 安装与启用 launchd 定时任务

`scripts/dalton/ops/prod/launchd/` 集中提供 Everflow 生产 `LaunchAgent` 模板（安装到 `~/Library/LaunchAgents/` 时按模板中的占位符替换为宿主机真实路径）：
- `com.dalton.config-git-backup.plist.template`（占位符 `__REPO_ROOT__`、`__HOME__`、`__PYTHON_BIN__`）：每 6 小时（00:15 / 06:15 / 12:15 / 18:15）执行 `scripts/dalton/ops/prod/dalton_config_git_backup.sh`（配置备份涵盖小而常变的配置与轻量状态；大目录由每周数据包负责）。
- `com.dalton.db-offsite.plist.template`（占位符 `__REPO_ROOT__`、`__HOME__`、`__PYTHON_BIN__`）：每周日 17:30 执行 `scripts/dalton/ops/prod/db_offsite.sh`（流式加密上传至 `<remote>:DaltonBackup/db/<日期>/`，核对远端大小与 MD5 后原子 `moveto`，保留 `DALTON_DB_RETAIN_COUNT` 默认 7 份，上传前校验远端剩余空间不少于 2 倍）。
- `com.dalton.data-backup.plist.template`（占位符 `__REPO_ROOT__`、`__HOME__`、`__PYTHON_BIN__`）：每周日 14:00 执行 `scripts/dalton/ops/prod/data_backup.sh`（流式加密上传 MinIO 卷、沙箱 `/home/workspace`、Redis 快照与宿主机 `DALTON_PROD_VAR_DIR`，保留 4 周；`var-dalton` 打包前按文件头 `SQLite format 3\0` 在外置盘 staging 目录生成 SQLite 在线一致副本）。
- `com.dalton.backend-watchdog.plist.template`（占位符 `__REPO__`、`__HOME__`、`__LOG_DIR__`）：每 60 秒执行 `watchdog.sh`。
- `com.dalton.colima.plist.template`：登录后前台保活运行 `colima_launch.sh`。
- `com.dalton.pg-backup.plist.template`：每周日 13:00 执行 `backup.sh`。
- `com.dalton.pg-basebackup.plist.template`：每天 12:45 执行增量物理备份（见 [PG_INCREMENTAL_BACKUP_RUNBOOK.md](./PG_INCREMENTAL_BACKUP_RUNBOOK.md)）。
- `com.dalton.wechat-mp-sync.plist.template`、`com.dalton.wechat-mp-backfill.plist.template`：公众号文章库每日同步与补库。
- `com.dalton.portwatch.plist.template`：每 300 秒执行 `portwatch.sh`，记录临时端口（49152–65535）占用与进程快照，写入 `~/Library/Logs/dalton-portwatch/portwatch.jsonl`。

首次安装后可手动运行一次并查看日志 `~/Library/Logs/dalton-offsite-backup.log` 与 `~/Library/Logs/dalton-offsite-backup-alerts.log`：
```bash
bash scripts/dalton/ops/prod/dalton_config_git_backup.sh
bash scripts/dalton/ops/prod/db_offsite.sh
bash scripts/dalton/ops/prod/data_backup.sh
```

## 5. 告警文件与 Gateway 通知说明（B5）

1. **本地告警日志**：`DALTON_OPS_ALERTS_FILE` 在 `dalton-channel-gateway` 中指向严格 JSON 配置（`ops-alerts.json`）；备份脚本将行式告警写入 `DALTON_BACKUP_ALERTS_FILE`（默认 `~/Library/Logs/dalton-offsite-backup-alerts.log`）。
2. **Gateway 飞书告警（`backup_failed`）**：`dalton-channel-gateway` 的 `POST /internal/ops-alerts` 支持 `{"code":"backup_failed","detail":"<一行说明>"}`，复用 `ops-alerts.json` 中的 `targets`，默认模板为 `Dalton 备份失败：{detail}`。在 `~/.config/dalton/offsite-backup.env`（`0600`）中配置 `DALTON_CHANNEL_GATEWAY_URL` 与 `INTERNAL_SERVICE_TOKEN` 后，显式失败或非零退出都会先发送告警再写日志（令牌通过标准输入传给 `curl -K -`）。

## 6. 生产部署与宿主机运维脚本

所有路径均从脚本所在仓库根目录自动推导，支持通过环境变量覆盖默认值（完整部署流程与参数说明见 [OPERATIONS.md](../../../../docs/dalton/OPERATIONS.md#14-生产部署)）：

| 文件 | 用途 | 关键环境变量（默认值） |
|---|---|---|
| `deploy_main.sh` | 生产发布主脚本：部署前增量物理备份、快进 `origin/dalton/main`、构建前端、后端有界排空后重启/重建 `backend`/`crawler`、按变更重建 `edge`、健康与公开入口检查 | `DALTON_REPO_ROOT`、`DALTON_PG_BASEBACKUP_LOG`、`DALTON_EDGE_PORT`（`8088`） |
| `wait_backend_idle.sh` | 轮询 Postgres `conversation_threads` 与 `subagent_runs`，连续两次间隔 60 秒均无进行中任务后返回 `0` | — |
| `backup.sh` | 每周一致性备份集：按同一数据库快照执行 `pg_dump -Fc`，记录对象存储版本清单与转写任务目录，核对 `storage_refs` 后原子落盘并分层保留 | `DALTON_REPO_ROOT`、`DALTON_BACKUP_ROOT`、`DALTON_BACKUP_DIR` |
| `watchdog.sh` | 每分钟探测 `127.0.0.1:8000/health`，连续失败 3 次重启后端容器，中断满 5 分钟及恢复时通过 Gateway `/internal/ops-alerts` 发送告警（网关不可用时改发 macOS 通知） | `DALTON_REPO_ROOT`、`DALTON_BACKUP_DIR`、`DALTON_OPS_STATE_DIR`、`DALTON_CHANNEL_GATEWAY_ENV_FILE` |
| `colima_launch.sh` | 等待外置盘 Colima 目录就绪后在前台启动 `colima start -f`，供 `launchd` 托管 | `DALTON_COLIMA_WAIT_DIR`（`/Volumes/EveSSD/Dalton/colima/_lima`） |
| `dalton_config_git_backup.sh` | 每 6 小时将加密后的宿主机与部署配置同步至本地 Git 仓库并推送私有远端 | `DALTON_OFFSITE_BACKUP_ENV_FILE`、`DALTON_BACKUP_KEY_FILE` |
| `_common.sh` / `backup_lib.py` | 异地备份与一致性备份共用的 Shell/Python 库（日志、环境加载、密钥管理、告警与 SQLite 在线快照） | — |
| `host_services_switch.sh` | 切换或重新渲染宿主机研究服务（`alphaengine-mcp`、`alphaengine-desktop-watchdog`）的 `launchd` plist | `DALTON_RESEARCH_HOST_ENV_FILE`、`DALTON_LAUNCH_AGENTS_DIR` |
| `usage_collector.py` / `usage_collector_run.sh` | 每 60 秒采集易轮转的模型用量日志写入账本，供 `T61` 周报汇总 | `DALTON_USAGE_STATE_DIR`、`DALTON_USAGE_PYTHON` |
| `model_availability_watch.py` | 宿主机数据任务 `T87`：每日检测订阅模型可用性并经 Gateway 发送去重告警 | `DALTON_MODEL_AVAILABILITY_STATE_DIR`、`DALTON_HOST_VAR_DIR` |
| `refresh_etf_features.py` | 离线补全美股 ETF 特点缓存（`config/etf_characteristics.json`），每月 1–2 日在后端容器内运行 | `--dry-run`、`--limit N`（默认 50） |

### AlphaEngine 本机 MCP 令牌（`DALTON_ALPHAENGINE_MCP_TOKEN`）

- 生成：`openssl rand -hex 32`
- 写入：`~/.config/dalton/research-host.env`（权限 `0600`，`DALTON_ALPHAENGINE_MCP_TOKEN=<生成的令牌>`；勿写入仓库 `.env` 或插件 `mcp.json`）
- 生效：依次重启 `launchctl kickstart -k gui/$(id -u)/com.dalton.alphaengine-mcp` 和 `launchctl kickstart -k gui/$(id -u)/com.dalton.research-host`
- 未配置时 `alphaengine-mcp` 照旧免验证运行并打启动警告；配置后 `/mcp` 强制校验 Bearer 令牌（`/health` 保持免验证且不含账号信息）。

## 7. 关闭主桶前必跑引用核验（`storage_refs`）

后端启动时的主桶引用检查记录 `WARNING`。执行 `check --strict` 需在暂停全部主桶写入的状态下按顺序完成，并一直保持到步骤 3 配置切换完成：

### 步骤 1：暂停并排空所有主桶写入（保持 PostgreSQL 运行）

1. 等待正在进行的对话轮次与子代理任务结束：
   ```bash
   bash scripts/dalton/ops/prod/wait_backend_idle.sh
   ```
2. 卸载后端看门狗，切换完成、`/health` 恢复正常后再装回：
   ```bash
   launchctl bootout gui/$(id -u)/com.dalton.backend-watchdog
   ```
3. 暂停写入主桶的定时/后台任务与外部写流量，停止后端写入进程（保持 PostgreSQL 运行供只读核验连接）。

### 步骤 2：只读全量核验

```bash
python -m src.dalton.storage_refs check --strict
```

- **退出码 `0`**：17 类主桶消费者均未检出确认引用，进入步骤 3（出现头像疑似告警时人工复核后再切换）。
- **退出码 `1`**：存在确认引用；保持 `STORAGE_PROVIDER=s3` 并按需恢复服务。
- **退出码 `2`**：检查失败或中断；保持暂停状态排障并重跑至退出码 `0`。

### 步骤 3：退出码 `0` 后切换配置

1. 在保持暂停写入状态下将 `STORAGE_PROVIDER` 设为 `none`（或清空 `STORAGE_BUCKET_NAME`），并用以下命令核对 `is_storage_enabled` 为 `false`：
   ```bash
   python -m src.dalton.storage_config show
   ```
2. 重建/启动后端容器，确认 `/health` 正常且启动日志 `storage_refs` 无命中告警后，恢复外部流量与定时任务。
