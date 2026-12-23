# 「企业信号」插件设计稿：招聘岗位与公司技术栈（`dalton_company_signals`）

状态：设计稿第 3 版（2026-12-23 定稿）｜顺序：① 宿主机采集存储 → ② 域名 TXT 扫描 → ③ 连接器查询与加公司 → ④ 5 天对账切周报、自愈与扩池 → ⑤ TheirStack 补充。

## 0. 定位、分工与插件化边界

内置插件 **`plugins/dalton_company_signals/`**（包名 `dalton-company-signals`，MCP 服务名 `dalton_company_signals`，路由 `/mcp/company-signals`）负责公开招聘采集、JD 去重存储、产品采用反查、域名指纹与技术栈补充。与上游 `plugins/alternative_data/skills/alt-data/channels/jobs.greenhouse.md:1-27` 等按页计费即时通道分工：看长期趋势、开关岗、按产品反查、查技术栈或纳入跟踪走本插件；临时看未跟踪公司挂牌走上游 `alt-data` 的 `jobs.*`。

### 0.1 插件启用、内置连接器加载与归属

1. **只看 `CapabilityId.DATA_JOBS`**：`plugin.json` 声明 `"capability": "data_jobs"` + `"connector_tier": "research_host"`，由 `_is_declaration_enabled()`（`src/dalton/capability_parts/plugins.py:91-191`）按 `CapabilityId.DATA_JOBS`（`src/dalton/capability_parts/specs.py:92, 243-248`）判定。插件进开源仓库并登记在 `scripts/dalton/dalton_paths.txt:1-8`；独立核心安装默认不启用（`scripts/standalone/release_exclusions.py:334`）。启用时直接注册 `/mcp/company-signals`，库未生成时查询返 `missing_data`。
2. **第 2 步加载内置 `connector.py` 最小改法**：`src/dalton/plugin_loader.py:1317-1318` 已解析 `connector.py`，但现有加载器把内置 `route_id` 作保留名跳过且只取 `extra_only=True`。改三处：① `src/dalton/capability_parts/plugins.py:268, 335-353` 加 `builtin_research_connector_specs()`；② `src/dalton/research_host/connector_registry.py:540-558` 先以 `frozenset({"all", "federated"} | set(registry.connectors))` 保留集加载内置插件，再并入内置 `route_id` 后加载外部插件；③ `src/dalton/research_source_access.py:905-920` 合并内置规格。

| 路径 | 独立核心安装 | 说明 |
|---|---|---|
| `plugins/dalton_company_signals/**`、`src/dalton/**` | **包含**（默认不启用） | 通用采集、存储、自愈、DoH、TheirStack 与连接器，零名单/任务名/频道硬编码 |
| `plugins/dalton_data/data_jobs/{manifest.yaml,builders.py}` | **不包含**（`scripts/standalone/release_exclusions.py:217`） | Everflow 任务声明（`T88`–`T91`）与 `T73` 周报配置 |
| `scripts/dalton/data_assets/scripts/{company_signals_seed.yaml,company_signals_fde_weekly.py}` | **入 `scripts/dalton/data_assets/everflow_only.txt`** | 233 家种子、`fde` 规则与 `tier1b` 裁定、周报脚本 |

### 0.2 平台机制复用表

| 机制 | 复用位置（`文件:行号`） | 接入方式 |
|---|---|---|
| 形态与能力 | `src/dalton/profile.py:48-95`、`src/dalton/capability_parts/eval.py:55-90` | 单层 `CapabilityId.DATA_JOBS` |
| 鉴权与身份 | `src/dalton/research_host/app.py:1049-1056`、`src/dalton/research_host/auth.py:49-50, 89-121` | `_require_mcp_token` + `resolve_verified_caller_identity` |
| 外部可读与额度 | `src/dalton/research_host/external_access.py:22, 74-86`、`src/dalton/research_host/connector_quota.py:36, 49-60` | `external_readable = False`；`ConnectorDailyQuotaSpec(500, 100)` |
| 数据地图与体检 | `src/dalton/plugin_loader.py:1346-1353`、`src/dalton/data_map/health.py:105-152` | `plugin.json` 声明 `data_map` 与 `probe` |
| 公网防 SSRF | `src/utils/egress_guard.py:409-482`、`src/server/services/mcp_oauth/http.py:267-288` | `pin_public_url` + `pinned_stream_client` |
| 调度与密钥 | `src/dalton/data_jobs/scheduler.py:272-304, 5346-5371`、`src/dalton/ops_notify_targets.py:48` | `runner: "host"`、Vault `secret_names`、失败告警 |
| 覆盖名单 | `src/dalton/coverage/service.py:749-838` | 内部端点投影 `(ticker, market, name)` |

## 1. 存储位置、路径解析与任务排期

### 1.1 存储与唯一绝对路径

生产 `DALTON_RESEARCH_HOME` 为 `~/Library/Application Support/Everflow/research`（`scripts/dalton/ops/prod/host_task_daemon.py:114-116`），不在备份范围。库放 **`var/dalton/openclaw-data/company_signals/signals.sqlite3`**，宿主机采集与 `research-host` 同机读写（`WAL`、`busy_timeout = 5000`、只读 `?mode=ro`），自动进每周 SQLite 快照（`scripts/dalton/ops/prod/data_backup.sh:71, 436-445`）。

**共用 `plugins/dalton_company_signals/company_signals/db.py:resolve_signals_db_path(environ)`**：
- 取值：`DALTON_DATA_TASKS_DATA_ROOT` → `OPENCLAW_WORKSPACE` → `Path(__file__).resolve().parents[3] / "var/dalton/openclaw-data"`（同 `scripts/dalton/ops/prod/host_task_daemon.py:109-111`），拼 `company_signals/signals.sqlite3`。
- **采集端**：`scripts/dalton/launchd/com.dalton.host-task-daemon.plist.template:37-38` 已设 `DALTON_DATA_TASKS_DATA_ROOT`，`scripts/dalton/research_runtime/host_runner/manager.py:715` 已注入 `OPENCLAW_WORKSPACE = str(data_root)`（`scripts/dalton/bridge_subprocess_env.py:399-448` 保留），**`manager.py` 无需修改**。
- **研究宿主端**：跑在同一仓库根（`scripts/dalton/launchd/com.dalton.research-host.plist.template:22-28`），`load_shared_and_host_env()`（`src/dalton/research_host/__main__.py:91-103, 134-155`）加载 `.env` 到 `config.environ`，按第 1 或第 3 项得同一路径。
- **容量与内存**：旧快照 126 天 209 MB；存首末次日与去重压缩正文后，233→500 家首年 **`0.5–0.9 GB`**。单公司流式短事务（4 并发、单响应 25 MiB），采集 RSS **`< 150 MiB`**，宿主页缓存 16 MiB。

### 1.2 清单条目、排期与试跑启用

全局单执行位。避开 `T8`（`05:40`）、`T9`（`06:20`）、`T34`（`18:20`），在 `plugins/dalton_data/data_jobs/manifest.yaml` 加每日早班 **`T88`（`05:08 ET`）**、晚班 **`T89`（`19:10 ET`）**。两班跑**同一条命令**（跳过当天已有 `ok` 的公司，无班次参数），照宿主任务写法（`plugins/dalton_data/data_jobs/manifest.yaml:1147-1172`）调 `.venv/bin/python`，不改 `src/dalton/data_jobs/manifest.py`、容器挂载或部署脚本：

```yaml
  - task_code: "T88"
    job_key: "company-signals-collect-am"
    title: "企业信号公开招聘每日采集（早班）"
    batch_no: 1
    runner: "host"
    host_mode: "run"
    cron: "8 5 * * *"
    timezone: "America/New_York"
    timeout_seconds: 1500
    no_output_timeout_seconds: 600
    output_max_bytes: 50000
    cwd: "var/dalton/openclaw-data"
    command: "../../../.venv/bin/python ../../../plugins/dalton_company_signals/cli.py collect --json"
    command_argv:
      - "../../../.venv/bin/python"
      - "../../../plugins/dalton_company_signals/cli.py"
      - "collect"
      - "--json"
    secret_names: []
    freeze_paths: []
    notify_enabled: false
    payload_source: "none"
    enabled: false
```

`T89`（`company-signals-collect-pm`）仅任务号、`job_key`、标题与 `cron: "10 19 * * *"` 不同。**试跑启用**：`enabled: false` 合入经 `sync_manifest_to_db()`（`src/dalton/data_jobs/manifest.py:383-486`）同步；`POST /api/v1/dalton/system-jobs/data:company-signals-collect-am/run`（`src/dalton/app/router.py:2640-2656`）试跑通过后，`POST /api/v1/dalton/system-jobs/data:<job_key>` 传 `{"enabled": true}`（`src/dalton/app/router.py:2566-2590`）启用。

## 2. 表结构、写入、关岗与换源规则

### 2.1 表结构（第 1 步只留前 5 张表必需列）

| 步 | 表名 | 主键 / 唯一键 | 字段 |
|---|---|---|---|
| 1 | `meta` | `key` | `value`（`full_collection_start_date`、`schema_version`） |
| 1 | `companies` | `company_key` | `name`, `aliases_json`, `ticker`, `market`, `domain`, `source_id`, `source_type`, `source_config_json`, `status`（`active`\|`no_source`\|`inactive`）, `status_note`, `baseline_pending`, `source_baseline_date`, `last_full_ok_date`, `last_ok_date`, `last_ok_total`, `consecutive_zero_days`, `last_zero_date`, `updated_at`（第 3 步增 `prev_source_json`, `pending_candidate_json`, `consecutive_failures`, `next_probe_after`；5 步增 `theirstack_checked_at`） |
| 1 | `company_daily` | `(company_key, poll_date)` | `source_id`, `fetch_status`（`ok`\|`rate_limited`\|`http_error`\|`timeout`\|`parse_error`\|`suspect_zero`）, `http_status`, `error_detail`, `mode`（`full`\|`search`）, `is_complete`, `total_postings`（非 `ok` 为 `NULL`）, `total_basis`, `active_reqs`, `opened_reqs`, `closed_reqs`, `baseline_reset`, `category_counts_json` |
| 1 | `job_descriptions` | `body_sha256` | `raw_chars`, `body_zlib`, `first_stored_date` |
| 1 | `postings` | `posting_id`（`UNIQUE(company_key, source_id, external_id)`） | `req_key`（`sha1(company_key\|norm_title\|dept)[:16]`）, `title`, `department`, `location`, `url`, `role_bucket`（`eng`\|`gtm`\|`ops`\|`other`）, `categories_json`, `first_seen_date`, `last_seen_date`, `ended_reason`（`NULL`\|`'closed'`\|`'source_switched'`）, `body_sha256`, `body_updated_date` |
| 2 | `domain_pool` | `(domain, pool)` | `name`, `ticker`（可空）, `added_date`, `removed_date`（可空）；与 `companies` 互不关联，名单文件未再出现的 `pool` 内域名写 `removed_date`，重新出现则清空 |
| 2 | `domain_scans` | `(domain, scan_date)` | `status`（`ok`\|`nxdomain`\|`failed`）, `error_detail`, `is_baseline`, `record_count` |
| 2 | `domain_txt` | `(domain, value_sha256)` | `value`（完整原文，不截断、不改大小写）, `first_seen_date`, `last_seen_date`, `removed_date`（可空）, `is_baseline`（首次 `ok` 扫描记录记 `1`） |
| 3 | `postings_fts` | `rowid = posting_id` | `USING fts5(title, department, location, body_text, content='')`；取 `rowid`/`bm25`，解压 `body_zlib` 出摘要 |
| 3 | `product_mentions` | `(posting_id, product_id)` | `relation`（`adopt`\|`gtm_partner`）, `evidence_snippet`（`<= 200` 字） |
| 5 | `tech_signals` | `(company_key, source, product_id, raw_evidence)` | `source`（`dns_txt`\|`theirstack`）, `first_seen_date`, `last_seen_date`, `removed_date` |

### 2.2 写入、关岗、换源与假零规则

1. **增量写入**：抓取与清洗在写事务外；短事务比对 `(source_id, external_id)` 与 `body_sha256`，未变只更 `last_seen_date`，新增或变化写 `job_descriptions`。
2. **关岗**：**只有完整、同口径的成功列表**（`ok` + `mode = 'full'`、未封顶、分页完整，`is_complete = 1`）才把同 `source_id` 未见岗标 `ended_reason = 'closed'`；关键词检索、封顶或分页中途失败只更看到的岗位（`closed_reqs = NULL`）。新开和关闭都跟**上一次完整成功日**（`last_full_ok_date`）比。
3. **换源**：唯一键含 `source_id`。换源时旧源在招岗标 `ended_reason = 'source_switched'`（「因换源结束」），不计关闭；历史按 `req_key` 去重；置 `baseline_pending = 1`，新基线落在**换源后首次完整成功日**（`source_baseline_date = poll_date`、`baseline_reset = 1`、`opened_reqs = 0`、`closed_reqs = 0`；首日同）。
4. **假零**：`last_ok_total > 0` 而本次返 `0` 按公司和日期累计（`last_zero_date != poll_date`，每天最多加 1）：前 6 天记 `suspect_zero`、`total_postings = NULL`，不关岗；失败、限流或缺采不加也不清零；有岗清零；换源重算；满 7 天认定真 `0`。
5. **限速与词表**：**所有 Workday 排单队列、间隔 `2.5s`**；其余 429 退避重试，记 `rate_limited`。第 2 步 `data/products.yaml`：自家产品丢弃；`gtm` 岗或销售/合作词记 `gtm_partner`；其余记 `adopt`。

## 3. 连接器接口与权限

走 `/mcp/company-signals`，默认 `external_readable = False`：外部成员在研究宿主入口即被拦下（`tools/list` 返 `[]` `src/dalton/research_host/app.py:1399-1405`；`tools/call` 拦截 `src/dalton/research_host/app.py:791-810`）。打开外部可读后，`list_tools(is_internal=False)`（`src/dalton/research_host/app.py:1300-1311, 1409-1417`）不列 `track_company`，且 `call_tool` 查 `CURRENT_CALLER_IDENTITY.get().is_internal_or_admin`（`src/dalton/research_host/auth.py:49-50`、`src/dalton/research_host/app.py:812-859`）返 `403`，外部成员看不到也不能调用 `track_company`。

| 工具 | 权限 | 参数 | 返回要点 |
|---|---|---|---|
| `hiring_trend` | 随外部可读 | `company`, `start_date`, `end_date`, `granularity='week'`, `category` | 总量/`req`、开关岗、`baseline_reset`、职能时序；缺数据返 `missing_data`/`null` |
| `search_postings` | 随外部可读 | `query`, `company`, `category`, `role_bucket`, `active_only=True`, `since_date`, `limit=25` | 标题、部门、地点、URL、首末次日、在招状态与摘要 |
| `adoption_by_product` | 随外部可读 | `product`, `relation='adopt'`, `active_only=False`, `since_date`, `limit=50` | 采用公司（`req_key` 去重数、首末次日、DNS 印证、样板岗）与月趋势 |
| `company_tech_stack` | 随外部可读 | `company`, `include_gtm=False` | 按产品汇总 `jd_adopt`、`dns_*`（含 `removed_date`）与 `theirstack` |
| `track_company` | **仅内部/管理员** | `name`, `ticker`, `domain`, `careers_url` | 写事务外经 `pin_public_url` 寻源后入 `companies`（`active`/`no_source`），永久保留 |

```json
{"ok": true, "status": "missing_data", "as_of_date": "2026-12-23", "full_collection_start_date": "2026-12-24",
 "company": {"company_key": "accenture", "ticker": "ACN", "source_type": "workday", "source_baseline_date": "2026-12-24", "coverage_status": "active", "latest_fetch_status": "rate_limited"},
 "latest": {"poll_date": "2026-12-23", "total_postings": null, "active_reqs": null}}
```

## 4. 各来源可得性与耗时

| 来源 | 家数 | 可得性（总数 / 全量 / 正文） | 每日请求 | 限速与早班耗时 |
|---|---:|---|---:|---|
| Greenhouse（`?content=true`，支持 `metadata` 过滤） | ~86 | 精确总数+全量+HTML 正文 | ~86 | 4 并发，`~40s` |
| Ashby（`includeCompensation=true`） | ~58 | 精确总数+全量+正文 | ~58 | 4 并发，`~25s` |
| Lever / SmartRecruiters / Recruitee / Breezy | ~36 | 精确总数+全量+正文 | ~75 | 4 并发，`~30s` |
| Sitemap XML（可配 URL 正则） | ~16 | 全量 URL 数+标题；新关注岗补详情 | ~30–90 | 4 并发，同域 `0.5s`，`~45s` |
| **Workday CXS JSON** | ~14 | `total`/`facets` 总数+分页或关键词 | ~160–210 | **单队列、间隔 `2.5s`**，**`7–9m`** |
| Phenom / Eightfold / Oracle HCM / Avature / 自建 | ~22 | 搜索/分页（Avature 封顶 999 按词取实数） | ~80 | 4 并发，同域 `1s`，`~50s` |
| DoH / TheirStack（第 2/5 步，每周） | 独立域名名单 / 覆盖池 | DoH 只查域名 TXT 原文；TS 补无正文公司 | DoH 1/域名；TS `<=25` | DoH 8 并发；TS `6.5s` 间隔 `~2.5m` |

非 Workday 约 2m 跑完，与 Workday 单队列并行，**早班总耗时 `8–10m`**；晚班仅补未 `ok` 公司，约 `0–3m`。

## 5. 寻源校验、自愈扩池与 20 家实测结论

### 5.1 公网校验、自动换源与扩池

- **寻源抓取**：`track_company` 与自动换源的每个网址（含每次跳转）均在写事务外走 `pin_public_url()`（`src/utils/egress_guard.py:409-482`）及 `pinned_stream_client()`（`src/server/services/mcp_oauth/http.py:267-288`，同 `src/server/services/plugins/fetch.py:610-650`），不另写。
- **换源只认官网证据**：连续非 429 失败 `>= 3` 天或连续 `7` 天为 0 查官网；仅官网直链新板、或官网跳新域名后由新官网直链新板才自动换源（旧岗标 `source_switched`、置 `baseline_pending = 1`）。名字猜中的进 `pending_candidate_json` 待周报确认；不用标题重合。
- **先入名单再找来源**：每周 `T91` 用 `secret_names: ["INTERNAL_SERVICE_TOKEN"]` 调内部端点，只返 `get_company_coverage()`（`src/dalton/coverage/service.py:749-838`）中 `core`/`watch` 的 `(ticker, market, name)`（不限市场，不并 `list_coverage_units()`，不露关注人）。先入 `companies`，找到设 `active`，否则 `no_source` 每月重试；移出 `core`/`watch` 续采，初始 233 家保留。

### 5.2 20 家异常来源实测结论（12-23，第 1 步写入种子）

| 公司 | 结论 | 实测岗位数 |
|---|---|---:|
| HubSpot | greenhouse `hubspotjobs`（官网同步显示 33 个） | 33 |
| Hightouch | ashby `hightouch-inc`（同名 `hightouch` 板只剩 1 个岗，是错的） | 81 |
| Thoughtworks | ashby `thoughtworks`（与官网接口一致） | 45 |
| Gigs | ashby `gigs` | 19 |
| Defense Unicorns | ashby `defenseunicorns` | 34 |
| Norm AI | ashby `norm` | 29 |
| Aircall | greenhouse `aircallioinc` | 100 |
| Beacon Software | ashby `beaconholdings`（官网跳转到 `beaconholdings.com`） | 46 |
| Pryzm | 已改名 Belisar（`pryzm.io` 跳 `belisar.com` 链到 ashby `belisar`），改名并留旧名 | 5 |
| ServiceNow | 网站地图不变，编号变 `jbr0002160` 格式，改匹配规则 | 1065 |
| SAP | 改用 `https://jobs.sap.com/en/jobs/sitemap.xml`（`/en/jobs/<数字>/<标题>/`） | 1594 |
| Capgemini | 旧接口停用，改用 `https://careers.capgemini.com/sitemap.xml`（`/job/<地点-标题>/<数字>/`） | 6396 |
| Deloitte | 标签变 `article__content--result`，链接 `/JobDetail/<标题>/<编号>`；总数封顶 999，按关键词拿实数（`forward deployed` 为 62），改解析规则 | 按关键词 |
| Cranston | 自建官网 `https://cranston.ai/sitemap.xml` 里 `/careers/<标题>` | 1 |
| xAI | 已并入 SpaceX：greenhouse `spacex` 板，取 `metadata` 里 `Program` 含 `SpaceXSI` | 411 |
| Cursor | 官网写明已并入 Grok，不再挂岗；停采，标「已并入 xAI」，保留历史 | — |
| Accenture、PwC、Zendesk、Palo Alto Networks | 来源未变，系限流；**所有 Workday 排成一个队列、间隔 2.5 秒**，4 家 16 次全成功 | 正常 |

## 6. FDE 周报（`T73`）切换与 `T9` 退役

- **5 天对账同步上线**：与旧每日快照 `T9`（`plugins/dalton_data/data_jobs/manifest.yaml:632-657`）并行 **5 天**，未变源一致即切换；自动换源和扩池（`T91`）与周报切换同在第 4 步上线。旧 126 天快照一次性导入，`full_collection_start_date` 标断点。
- **保留 `T73` 与三项契约**：`T73`（`fde-hiring-weekly-report`，`plugins/dalton_data/data_jobs/manifest.yaml:659-681`）保留任务号与通知约定，改 `runner: "host"`, `host_mode: "run"`, `cwd: "var/dalton/openclaw-data"` 调 `scripts/company_signals_fde_weekly.py` 读新库；保留 `company_signals_seed.yaml` 内 `tier1b` 裁定文件、写 `research-outputs/fde-hiring/${DATE}.md`、失败前缀 `⚠️ FDE 周报生成失败（${DATE}），最后 15 行错误：`（`plugins/dalton_data/data_jobs/builders.py:81-87, 144-146`）。
- **停用 `T9`**：`T73` 试跑成功后调 `soft_delete_data_task("fde-hiring-snapshot-daily", ...)`（`src/dalton/services/automation_recycle.py:1498-1595`）停 `T9`，再删 `T9`、旧脚本与导入分支。

## 7. 域名 TXT 扫描与 TheirStack 补充

- **域名 TXT 扫描（第 2 步，`T90`）**：只查 **TXT（type 16）**，不查 MX/CNAME。`httpx` 并发 8 调 `https://dns.google/resolve?name=<域名>&type=TXT`（429 按 `Retry-After` 等待，5xx/超时最多重试 3 次）；CNAME 链后的 TXT 仍计入，`value` 保存完整原文（不截断、不改大小写）。`Status=0` 记 `ok`（无应答为 0 条），`Status=3` 记 `nxdomain`，其余或 `TC: true` 记 `failed`。仅 `ok` 更新 `domain_txt`（未见写 `removed_date`，再现清空）；`nxdomain` 和 `failed` 只写 `domain_scans`，不动 `domain_txt`。每域名首次 `ok` 记 `is_baseline=1`（当天记录同记 `1`），后续新出现记 `0`。同一天重跑跳过当天已 `ok` 的域名。
- **厂商识别（第 3 步查询时计算，原文表不变）**：从 TXT 原文提取厂商前缀，去掉末尾随机后缀后归并（`giga-domain-verification-p1ztr7` 归为 `giga`），兼容 `-verification`、`_verification`、`-domain-verify`、`-site-validation` 等写法。不设厂商白名单：查询直接返回每个前缀的公司数、首次出现日期和当周新增公司。带 6 位随机后缀的写法单独标记，新兴 AI 厂商多见于此。前缀对应哪家公司由周报核实后再写，查询只返回前缀原文。
- **TheirStack（第 5 步）**：条款已确认可用。主管理员 Vault 存可选 `THEIRSTACK_API_KEY`，由 `T91` `secret_names` 注入（`src/dalton/data_jobs/scheduler.py:272-304, 5346-5371`，未配跳过）。每周对无正文公司按最久未查优先、间隔 `6.5s` 查技术栈（`3` 积分/家），`X-Credits-Remaining < 20` 即停。

## 8. 分步计划（每步独立合并）

| 步 | 内容 | 文件清单 | 验收 |
|---|---|---|---|
| **1** | §5.2 修复、`T88`/`T89` 采集、5 表必需列、正文去重、Workday 单队列 `2.5s`、完整关岗、7 天假零 | 增：`plugins/dalton_company_signals/{plugin.json,cli.py}`、`plugins/dalton_company_signals/company_signals/{__init__.py,db.py,adapters.py,classify.py}`、`scripts/dalton/data_assets/scripts/company_signals_seed.yaml`、`tests/unit/dalton/test_company_signals_collect.py`；改：`scripts/dalton/dalton_paths.txt`、`scripts/dalton/data_assets/everflow_only.txt`、`plugins/dalton_data/data_jobs/manifest.yaml` | 试跑 `T88` 产出 `signals.sqlite3` 并启用 `T88`/`T89`；§5.2 恢复；次日零重复正文，RSS `< 150 MiB` |
| **2** | 每周扫描公司域名 TXT 原文（`domain_pool` / `domain_scans` / `domain_txt`）、`domains-import` / `domains-scan`、`T90`（周日 `02:30 ET`，`enabled: false`） | 增：`plugins/dalton_company_signals/company_signals/domains.py`、`tests/unit/dalton/test_company_signals_domains.py`；改：`plugins/dalton_company_signals/company_signals/db.py`、`plugins/dalton_company_signals/cli.py`、`plugins/dalton_data/data_jobs/manifest.yaml`、`docs/dalton/design/company-signals.md` | 首扫为基准；次周新增/消失准确；失败/截断不改记录；长 TXT 原样保存；名单移除保留历史 |
| **3** | 内置 `connector.py` 加载、4 查询 + `track_company`、FTS5、`data/products.yaml` 回填 | 增：`plugins/dalton_company_signals/{mcp.json,connector.py,data/products.yaml}`、`tests/unit/dalton/test_company_signals_connector.py`；改：`src/dalton/capability_parts/plugins.py`、`src/dalton/research_host/connector_registry.py`、`src/dalton/research_source_access.py` | 查询与 `track_company` 跑通；缺库/失败返 `missing_data`；外部成员入口被拦，开外部可读后仍不可见不可调 `track_company` |
| **4** | 5 天对账、旧快照导入、`T73` 改宿主任务、停 `T9` 删旧码、同步上线 `T91` 自愈扩池 | 增：`scripts/dalton/data_assets/scripts/company_signals_fde_weekly.py`、`plugins/dalton_company_signals/company_signals/discovery.py`、`src/dalton/app/` 覆盖端点、单测；改：`plugins/dalton_data/data_jobs/manifest.yaml`、`scripts/dalton/data_assets/everflow_only.txt`；删旧脚本 | 5 天对账一致；`T73` 试跑后 `soft_delete_data_task` 停 `T9`；端点只返 `(ticker, market, name)`，换源标 `source_switched`、基线落首次完整成功日 |
| **5** | `T91` 加管理员 Vault `THEIRSTACK_API_KEY` 补充 | 增：`plugins/dalton_company_signals/company_signals/theirstack.py`、单测；改：`plugins/dalton_data/data_jobs/manifest.yaml` | 未配跳过；配后按最久未查补齐，`< 20` 积分停 |

## 9. 明确不做的事

- 不登录、不绕验证码、不抓聚合站（LinkedIn/Indeed/Glassdoor）；不依赖 `crt.sh`；不逐条 JD 调大模型。
- 不重复封装上游 `alt-data` 的 `jobs.*`；不改 `src/dalton/data_jobs/manifest.py`、容器挂载或部署脚本。
- 不建网页后台、多层开关、超大源特判、`source_events` 表、积分账本表或凭据探针。
- 不读取、不保存、不输出覆盖股的关注人或档位；不自动拉入 `radar` 档公司。
