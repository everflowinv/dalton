# 宿主机独立研究连接器架构（研究宿主、转写、任务守护与公开插件）

> 状态：已全面落地（原单进程旧数据桥已于 2026-12-12 退役，历史切换记录见 git 历史）
> 前置文档：[standalone-core.md](./standalone-core.md)、[alphaengine-cache.md](./alphaengine-cache.md)、[data-jobs.md](./data-jobs.md)
> 关联代码：`src/dalton/research_host/`、`scripts/dalton/research_runtime/host_connectors/`、`scripts/dalton/ops/prod/host_task_daemon.py`、`src/dalton/transcription_service/`、`src/dalton/embeddings/`、`src/dalton/capabilities.py`、`src/dalton/content_assembly.py`、`plugins/dalton_sec/`、`plugins/dalton_macro/`、`plugins/dalton_company_wiki/`、`plugins/dalton_research_all/`、`plugins/dalton_discord_history/`、`plugins/dalton_data/`

## 0. 架构定位与核心原则

Dalton 的研究数据源、嵌入检索、语音转写、宿主机数据任务与频道历史已按职责解耦为独立服务与标准 Agent Plugins 1.0.0 插件包（原单进程旧数据桥已于 2026-12-12 退役，见 git 历史）。当前架构遵循以下七项核心原则：

1. **宿主平台由部署配置显式传入**：AlphaEngine 连接器面向 macOS 宿主设计，复用 macOS 钥匙串（`security` CLI）与 `/Applications/AlphaEngine.app` 桌面登录态。部署配置 `DALTON_HOST_PLATFORM`（`macos` | `linux`）由 Everflow 生产写入 `macos`、独立核心安装由 `scripts/standalone/init.sh` 按宿主 `uname -s` 写入；`src/dalton/capabilities.py` 按该配置判定 `alphaengine` 可用性。
2. **商业数据与供应商凭据留在宿主机侧，三类凭据严格分离**：商业数据库文件、原始文档目录与供应商密钥保留在宿主机进程内，令牌刷新由宿主机唯一持有方串行写盘。全链路区分三类凭据：① **沙箱只读连接器令牌**（`DALTON_RESEARCH_HOST_TOKEN`，仅访问已启用 `/mcp/<connector>`）；② **逐请求调用方身份签名**（`X-Dalton-Caller-Token`，用于并发队列、配额与数据源可见性校验）；③ **后端独立管理凭据**（`DALTON_RESEARCH_ADMIN_TOKEN` 用于研究宿主 `/ingest/*` 与 `/internal/*`，`DALTON_HOST_TASK_ADMIN_TOKEN` 用于 `:8952` 宿主任务守护进程，`DALTON_TRANSCRIPTION_TOKEN` 用于 `:8965` 转写服务）。
3. **连接器遵循 Agent Plugins 1.0.0 规范，同一公开声明按部署形态装配地址**：每个连接器独立成包（`plugin.json` + `mcp.json` + 技能文件）。公开数据（SEC 11 项操作、财政部 TGA/债务与 FRED）通过公开仓库 `stdio` 插件在沙箱内运行；开源服务型连接器（公司 Wiki、跨库联搜、转写）在公开仓库提供插件声明与服务端，独立核心安装接入 `sandbox-net` 按 Compose 服务名访问，Everflow 生产通过显式 `.env` 地址（`host.docker.internal`）访问。商业扩展连接器通过 `DALTON_EXTRA_PLUGINS_DIR` 挂载，在独立核心安装中默认关闭。
4. **跨库初筛在研究宿主内按有效能力逐来源核验**：`dalton_research_all`（`/mcp/federated`）由研究宿主聚合，支持按文档 ID 前缀（`wiki:`、`mail:`、`digest:`、`tmtb:`、`funda:`、`image:`）读取全文与部分失败状态返回；服务端加载当前部署的有效能力集合 `effective_capabilities()`，每次检索与全文读取仅访问已开启的来源库。
5. **嵌入模块在后端进程内直连，分离库内标签与 API 模型名**：`src/dalton/embeddings/` 结合 `dalton_embedding_metadata`（迁移 `d052`）分开记录库内标签与实际 API 请求模型名（具体默认配置与维度见 `src/dalton/embeddings/config.py`，Everflow 默认锁定 3072 维），保留每段文本构造独立 `Content` 的批量请求行为。独立核心新装按所选模型维度建库；已写入 1536 维数据的实例跨版本回退到只认 3072 维的旧版本前，须先用升级前备份恢复数据库。
6. **有状态服务单活运行，排他锁前置到管理器构造之前**：研究宿主的 Guidepoint/AlphaEngine 刷新锁、独立转写服务的 `.owner.lock` 与宿主任务守护进程的 `.dalton-host-runner.owner.lock` 均在初始化与状态恢复前先取锁，避免并发实例争抢写入。
7. **渠道消息、飞书文档与 Discord 历史统一归口渠道网关**：飞书卡片通知、飞书云文档、多渠道消息及 `/mcp/discord-history` 只读频道历史均由 `com.dalton.channel-gateway`（`:8962`）承接。

---

## 1. 现行宿主机服务与连接器总表

### 1.1 宿主机服务与核心模块

| 服务 / 模块 | 监听地址 / 形态 | 鉴权方式 | 职责范围 | 对应能力 |
|---|---|---|---|---|
| **研究宿主** `com.dalton.research-host`<br>（`src/dalton/research_host/` + `scripts/dalton/research_runtime/host_connectors/`） | Everflow：macOS `launchd`，`127.0.0.1:8951`（`~/.config/dalton/research-host.env`）<br>核心安装：`docker-compose.core.yml` `research-host:8951`（仅开源 Wiki 与联搜） | 免鉴权：`/healthz`<br>MCP 只读：`DALTON_RESEARCH_HOST_TOKEN` + `X-Dalton-Caller-Token`<br>后端管理：`DALTON_RESEARCH_ADMIN_TOKEN` | `/mcp/<connector>` 全部研究/金融/宏观/社区/办公连接器与扩展插件（如 `dalton-wechat-mp`）、`/ingest/wiki`、`/ingest/sales-notes`、`/internal/market-digest/*`、`/internal/ai-finance/*`、`/admin/drain` | 按各连接器与管理功能对应 `CapabilityId` 独立门控 |
| **AlphaEngine MCP** `com.dalton.alphaengine-mcp`<br>（`scripts/dalton/research_runtime/scripts/alphaengine-mcp/server.mjs`） | Everflow：macOS `launchd`，`127.0.0.1:8950` | 本机回环，由研究宿主 `dalton-alphaengine` 调用（公众号同步等也可直连） | 复用 macOS 钥匙串与 AlphaEngine Desktop 登录态提供研报与纪要底层访问；内置三账号循环轮换、FIFO 上游请求排队与逐次请求日志 | `alphaengine`（需 `DALTON_HOST_PLATFORM=macos`） |
| **宿主任务守护进程** `com.dalton.host-task-daemon`<br>（`scripts/dalton/ops/prod/host_task_daemon.py`） | Everflow：macOS `launchd`，`127.0.0.1:8952`（`~/.config/dalton/host-task-daemon.env`） | 后端管理：`DALTON_HOST_TASK_ADMIN_TOKEN`（`Authorization: Bearer` 与 `X-Dalton-Host-Task-Token`） | `/healthz`、`/admin/drain`、`/admin/undrain`、`/internal/data-tasks/{host-run,host-kill}`；执行清单中 `runner: "host"` 的宿主机数据任务，维护 `generation`、`pgid`+`lstart`、`fence_lost` 与按任务密钥注入 | `data_jobs` |
| **独立转写服务** `com.dalton.transcription`<br>（`src/dalton/transcription_service/`） | Everflow：macOS `launchd`，`127.0.0.1:8965`<br>核心安装：`docker-compose.core.yml` `transcription` profile（`http://transcription:8965`） | 后端管理：`DALTON_TRANSCRIPTION_TOKEN` | `/healthz` 及 `/transcriptions*` 6 个端点；前置 `.owner.lock` 排他锁接管 `DALTON_ASR_JOBS_DIR` 与用量账本，Everflow 接 Seed-ASR 2.0，核心版接通用 Whisper 接口 | `transcription`（同时要求转写对象存储配置就绪） |
| **渠道网关** `com.dalton.channel-gateway`<br>（`integrations/dalton-channel-gateway/`） | Everflow：macOS `launchd`，`127.0.0.1:8962`（`~/.config/dalton/channel-gateway.env`） | 内部接口：`INTERNAL_SERVICE_TOKEN`<br>Discord 历史：`DALTON_DISCORD_HISTORY_MCP_TOKEN` | 飞书 / Discord / 多账号微信消息收发、飞书卡片与文档、以及 `/mcp/discord-history` 只读频道历史端点（支持消息分页与附件链接刷新） | `channel_gateway` 及 `channel_feishu` / `channel_discord` / `channel_weixin` / `feishu_docs` |
| **运维状态导出器** `com.dalton.ops-status-exporter`<br>（`scripts/dalton/ops/prod/export_ops_status.py`） | Everflow：macOS `launchd` 每 60 秒执行 | 本机定时写文件，后端校验时效读取 | 原子导出 `var/dalton/ops_jobs_status.json`（备份、看门狗、Redis 诊断等状态），供 `src/dalton/autonomy/system_jobs.py` 展示 | `DALTON_PROFILE=everflow` 且状态文件存在时展示 |
| **后端直连嵌入模块**（`src/dalton/embeddings/`） | 运行在 `backend` 容器进程内 | 使用部署嵌入模型 API 密钥 | 承担对话归档向量嵌入，校验 `dalton_embedding_metadata` 维度与模型元数据 | `conversation_archive` |

### 1.2 MCP 连接器与插件清单

| 插件包 / 服务名 | 传输与端点 | 仓库归属 | 对应能力开关（`CapabilityId`） | 说明 |
|---|---|---|---|---|
| `plugins/dalton_sec/`（`dalton_sec`） | 沙箱 `stdio` | 公开仓库（核心包内置） | `CORE_CAPABILITY` | SEC EDGAR 11 项操作（仅需 `SEC_USER_AGENT`） |
| `plugins/dalton_macro/`（`dalton_macro`） | 沙箱 `stdio` | 公开仓库（核心包内置） | `CORE_CAPABILITY` | 美国财政部 Fiscal Data（TGA / 联邦债务）与 FRED 宏观序列 |
| `plugins/dalton_company_wiki/`（`dalton_company_wiki`） | `streamable-http` → `${DALTON_RESEARCH_HOST_BASE_URL}/mcp/company-wiki` | 公开仓库（核心包内置） | `company_wiki` | 公司 Wiki 检索（`search`/`read`/`list`/`topic`）；后端经 `POST /ingest/wiki` 入库 |
| `plugins/dalton_research_all/`（`dalton_research_all`） | `streamable-http` → `${DALTON_RESEARCH_HOST_BASE_URL}/mcp/federated` | 公开仓库（核心包内置） | 任一已启用的内部研究源 | 跨库联搜与前缀 `read`（`wiki:`、`mail:`、`digest:`、`tmtb:`、`funda:`、`image:`），执行时逐来源核对 `effective_capabilities()` |
| `plugins/dalton_discord_history/`（`dalton_discord_history`） | `streamable-http` → `${DALTON_DISCORD_HISTORY_MCP_URL}` | 公开仓库（显式配置开启） | `channel_discord` + 有效 `DALTON_DISCORD_HISTORY_MCP_URL` | 只读 Discord 白名单频道消息分页与附件刷新（由渠道网关 `:8962/mcp/discord-history` 提供） |
| `dalton-alphaengine`（`dalton_alphaengine`） | `streamable-http` → `:8951/mcp/alphaengine` | `DALTON_EXTRA_PLUGINS_DIR` | `alphaengine`（需 `DALTON_HOST_PLATFORM=macos`） | AlphaEngine 研报/纪要 9 项操作 + `transcript`；复用 `:8950`、SQLite v4 缓存、单飞与熔断 |
| `dalton-guidepoint`（`dalton_guidepoint`） | `streamable-http` → `:8951/mcp/guidepoint` | `DALTON_EXTRA_PLUGINS_DIR` | `guidepoint` | Guidepoint 专家访谈检索；研究宿主单一异步锁串行刷新 Auth0 令牌 |
| `dalton-sales-notes`（`dalton_sales_notes`） | `streamable-http` → `:8951/mcp/sales-notes` | `DALTON_EXTRA_PLUGINS_DIR` | `sales_notes` | 卖方销售纪要检索；后端经 `POST /ingest/sales-notes` 入库 |
| `dalton-tmtb`（`dalton_tmtb`） | `streamable-http` → `:8951/mcp/tmtb` | `DALTON_EXTRA_PLUGINS_DIR` | `tmtb` | TMT 行业简报检索（宿主机按来源分区隔离） |
| `dalton-funda-ai`（`dalton_funda_ai`） | `streamable-http` → `:8951/mcp/funda-ai` | `DALTON_EXTRA_PLUGINS_DIR` | `funda_ai` | Funda AI 独立研究库检索 |
| `dalton-bbg`（`dalton_bbg`） | `streamable-http` → `:8951/mcp/bbg` | `DALTON_EXTRA_PLUGINS_DIR` | `bbg` | 彭博终端只读导出数据序列 |
| `dalton-office`（`dalton_office`） | `streamable-http` → `:8951/mcp/office` | `DALTON_EXTRA_PLUGINS_DIR` | `fund_automations` | 腾讯会议录制纪要与转写（`tmeet`） |
| `dalton-estimates`（`dalton_estimates`） | `streamable-http` → `:8951/mcp/estimates` | `DALTON_EXTRA_PLUGINS_DIR` | `estimates` | 卖方一致预期与 `implied_model` 快照 |
| `dalton-cnhk`（`dalton_cnhk`） | `streamable-http` → `:8951/mcp/cnhk` | `DALTON_EXTRA_PLUGINS_DIR` | `cn_hk` | 港 A 股法定公告、问答与备用行情 |
| `dalton-market-regime`（`dalton_market_regime`） | `streamable-http` → `:8951/mcp/market-regime` | `DALTON_EXTRA_PLUGINS_DIR` | `data_jobs` | 市场状态快照（`snapshot`、`us_topbottom`、`crowding`、`cn_leverage`） |
| `dalton-community`（`dalton_community`） | `streamable-http` → `:8951/mcp/community` | `DALTON_EXTRA_PLUGINS_DIR` | `community_sources` | 雪球、员工评论、`last30days` 与 `x-timeline` |
| `dalton-wechat-mp` 等扩展插件 | `streamable-http` → `:8951/mcp/<slug>` | `DALTON_EXTRA_PLUGINS_DIR` | 按插件声明与研究宿主注册决定 | 如公众号文章库同步检索扩展 |

---

## 2. 架构设计细节

### 2.1 研究宿主形态与三类鉴权隔离

1. **单进程多模块研究宿主（`dalton-research-host`，`:8951`）**：研究宿主按路径对外暴露 `/mcp/<connector>`，仅保留 `:8950` `alphaengine-mcp`（`server.mjs`）独立运行。采用同进程多模块托管基于四点考量：① `sales-notes`、`tmtb` 与 `market-digest` 共用 `skills/market-digest/vectors.db`，同进程可在 SQL 层强制按来源过滤并协调写入；② Guidepoint 的 Auth0 令牌刷新由宿主机唯一异步锁串行写盘；③ AlphaEngine 的并发限流、SQLite v4 缓存与当日读文账本跨全部沙箱共享单实例状态；④ `/mcp/federated` 在同一进程内按有效能力扇出。独立核心安装启用 `company_wiki` 时，由同一公开代码入口（`python -m src.dalton.research_host`）启动开源 `research-host` 容器，仅装载公开的 `/mcp/company-wiki`、`/mcp/federated` 与 `/ingest/wiki`。
2. **三类凭据与逐来源权限检查**：
   - **逐来源能力检查**：`dalton-research-host` 及其联邦检索与 `sales_mail` 统一加载当前部署的 `effective_capabilities()`。每次联搜或按文档 ID 读取全文时，服务端逐一核对目标来源对应的 `CapabilityId` 是否开启（例如仅开启 `tmtb`、关闭 `sales_notes` 时，`all.search` 仅检索 `tmtb` 分区，`all.read("mail:123")` 返回 `403 capability_disabled`）。
   - **管理接口独立鉴权**：沙箱仅持有只读 MCP 调用令牌 `DALTON_RESEARCH_HOST_TOKEN` 及每次请求由后端签发的 `X-Dalton-Caller-Token`（`src/dalton/sandbox_caller_identity.py`）；`/ingest/wiki`、`/ingest/sales-notes`、`/internal/market-digest/*`、`/internal/ai-finance/*` 与 `/admin/drain` 强制校验仅由后端与宿主机运维脚本持有的独立管理令牌 `DALTON_RESEARCH_ADMIN_TOKEN`。

### 2.2 返回结构契约与关键操作规范

#### （1）返回信封、部分失败状态与溯源契约

对照 `plugins/dalton/skills/dalton-thesis-delta/scripts/collect.py` 与 `src/dalton/provenance/declared_sources.py`：

1. **条目与扁平分页字段**：常规研究与金融连接器在顶层或 `data.structuredContent` 下返回 `results`（`guidepoint` 保持 `data.structuredContent.data`；`transcript` 保持 `data.transcripts` + `data.coverage`），并在同一字典层级返回扁平分页键 `cursor`、`has_more`、`total_upstream`、`returned`。
2. **联邦检索部分失败状态契约**：顶层 `status` 取值为 `"ok"` | `"partial"` | `"empty"` | `"error"`。当任一已启用子来源超时（超过 20 秒 `fanout_grace_s`）、触发熔断或产生分块告警，同时其余已启用子来源正常返回时，顶层保持 `"ok": true`、`"status": "partial"`，并在 `"source_status"` 中按来源记录 `{"ok": false, "status": "timeout"|"error", "reason": "...", "count": 0}`，同时保留 `"alphaengine"`、`"guidepoint"` 顶层摘要块。
3. **溯源字段契约**：连接器统一写入非空的顶层 `"_sources": [...]`（省略空的 `_declared_sources` 键），每个连接器在自己的 `plugin.json` 里用 `trusted_provenance_servers` 声明服务名；插件启用时，`src/dalton/capabilities.py` 的 `enabled_trusted_provenance_servers()` 把它算作可信来源。

#### （2）核心连接器关键签名与逐操作规范

1. **`dalton-company-wiki` 与 `dalton-research-all`**：
   - `dalton_company_wiki`（`list`、`search`、`read`、`topic`）：`params.media` 支持 `"all"` | `"text"` | `"images"`；`params.indexed_since` 同时支持日期 `YYYY-MM-DD` 与 UTC ISO 时间戳（如 `2026-11-20T08:00:00Z`）。
   - `dalton_research_all`（`search`、`read`、`list`、`get_document`、`sales_mail`）：`read`（及别名 `get_document`）前缀分派覆盖 `wiki:` → `company-wiki`、`mail:`/`digest:` → `sales-notes`、`tmtb:` → `tmtb`、`funda:` → `funda-ai`、`image:` → 研究配图读取（核验所属来源能力开启并返回图片元数据与路径）。
2. **`dalton-alphaengine`**：包含 `search_library`、`get_document`、`get_document_info`、`list_attachments`、`list_recording_tasks`、`get_recording_status`、`get_recording_task`、`list_filters`、`auth_status` 及 `transcript`；其中 `list_filters` 支持 9 类 `filter_type`（`categories`、`upstream_categories`、`document_types`、`sources`、`industries`、`companies`〔必填 `params.query`〕、`regions`、`watchlist_groups`、`watchlist_stocks`〔必填 `params.group_id`〕）。
   - **底层 `alphaengine-mcp`（`:8950`）多账号轮换、排队与请求日志**（所有直连或经研究宿主的请求均生效）：
     - **账号轮换（检索 `search` / 读取 `read`）**：`alphaengine_accounts_state.json` 分别持久化当前账号 `active_search_user_id` 与 `active_read_user_id`，重启后保留（跨进程合并以磁盘为准，单侧推进不覆盖另一侧）。每次请求从当前账号出发，按状态文件账号登记顺序（与桌面端登录账号及令牌到期时间无关）固定循环依次尝试，每个有效账号最多试一次。仅真正换过账号且成功时推进当前账号（且仅在当前账号仍为本次起始账号、为空或已不可用时更新，避免晚到请求回拨）；全部因可换错误失败时抛出第一个错误且当前账号不变，轮换中途遇到不换账号的错误（如 500、超时、断开）直接抛出该错误。触发换账号的错误类型为 `quota`、`ambiguous_retry`（含「无查看权限」与「无查看权限或额度已达上限」）、`auth`（保留登录失效登记与提醒）；普通 403 `Forbidden`、参数错误、超时、网络错误直接抛出。检索与读取不再按 6 小时冷却跳过账号（`exhausted_at` 仅用于状态页展示，成功后清除）；状态接口字段不变，`active_search_user_id` / `active_read_user_id` 返回当前账号。写操作（预约录会，换账号的方式见下一条）及带 `preferredUserId` 的请求在底层 `apiRequest` 中只用指定账号，当前账号保持不变，写操作冷却规则保持不变；`getRecordingStatus` 成对请求共享同一套轮换，两条请求始终使用同一账号。
     - **会议预约的账号轮换**：`book_institution_meeting` 从当前检索账号开始，按同一顺序依次尝试未处于预约冷却期的账号。上游明确拒绝（`quota`、`ambiguous_retry`、`auth`）时换下一个账号，并用新账号重新取提交前快照；超时、断开等结果不明的情况停在原账号并返回 `status=unknown`。核对预约时用 `list_recording_tasks(query=会议主题)` 查整个机构的列表。
     - **上游排队与断开取消**：`fetchWithToken` 内置进程内先进先出（FIFO）队列，常量为最大并发 **2**、相邻两次发出最小间隔 **500 ms**。120 秒上游超时从真正发出时开始计时（排队等待时间不计入），成功、失败、超时均释放名额。HTTP 调用方提前断开时通过 `AsyncLocalStorage` 取消排队中尚未发出的请求（不占名额、不写日志，换账号与翻页自然停止）；已发出的请求与预约写操作不受断开影响，`fetchOptions.signal` 在排队期间同样生效。
     - **请求日志**：每次真正发给上游的请求在 `~/Library/Logs/alphaengine_requests/YYYY-MM-DD.jsonl`（香港时间日期，目录可用 `ALPHAENGINE_REQUEST_LOG_DIR` 覆盖；目录 `0700`、文件 `0600`；换日时清理超过 **30 天**的旧文件）写一行 JSON；字段含 `ts`、`request_id`、`attempt`、`account`（昵称加手机尾号，缺省用 `user_id`）、`quota_type`、`method`、`path`、`request`（写操作不记正文）、`queue_ms`、`duration_ms`、`http_status`、`ok`、失败时的 `error_kind` 与脱敏 `error`（上限 4000 字；网络错误附 `err.cause` 的 code / message；写操作先走 `sanitizeBookingErrorForLog`）以及成功时的 `result_count`（不记返回正文）。敏感信息复用 `redactSecrets` / `sanitizeErrorValue` 脱敏（含纯文本 `Cookie:` / `Set-Cookie:`，仅在序列化前脱敏字段值，保证每行可正常 `JSON.parse`）；写盘失败仅告警，不影响请求。
3. **公开插件 `plugins/dalton_sec/`**：提供全部 11 项 SEC EDGAR 操作——`list_filings`（支持 `forms` 列表与单值 `form` 过滤）、`get_company_facts`（多概念归一化）与 `get_concept_facts`（单值 `concept` 原始时间序列）、`get_financials`、`get_ratios`、`search_smart_facts`、`search_concepts`、`search_filing_text`、`read_filing_item`、`get_filing_attachments`、`list_eight_k_events`、`list_insider_transactions`。单条目解析告警且主体成功时返回 `"ok": true, "status": "partial", "warnings": [...]` 与 `_declared_sources`。

### 2.3 插件地址按形态装配、公开/私有边界与发布包白名单

1. **同一插件声明按部署形态装配地址**：`src/dalton/settings.py` 中的 `resolve_connector_env_defaults()`（内部调用 `src/dalton/profile.py:resolve_profile()`）在插件装配入口合并形态默认环境变量：
   - **独立核心形态（`DALTON_PROFILE=core`）**：`DALTON_RESEARCH_HOST_URL` 与 `DALTON_RESEARCH_HOST_BASE_URL` 默认为 `http://research-host:8951`，`DALTON_TRANSCRIPTION_SERVICE_URL` 默认为 `http://transcription:8965`，`DALTON_DISCORD_HISTORY_MCP_URL` 默认留空（按需显式配置后开启）。
   - **Everflow 形态（`DALTON_PROFILE=everflow`）**：在生产 `.env` 中显式配置 `DALTON_RESEARCH_HOST_URL`（如 `http://host.docker.internal:8951`）、`DALTON_TRANSCRIPTION_SERVICE_URL`（如 `http://host.docker.internal:8965`）与 `DALTON_HOST_RUNNER_URL`（如 `http://host.docker.internal:8952`）；`DALTON_DISCORD_HISTORY_MCP_URL` 默认留空，配置有效 `http(s)://` 地址并开启 `channel_discord` 能力时挂载 `plugins/dalton_discord_history/`。
   - 公开插件 `plugins/dalton_company_wiki/mcp.json`（`"url": "${DALTON_RESEARCH_HOST_BASE_URL}/mcp/company-wiki"`）与 `plugins/dalton_research_all/mcp.json`（`"url": "${DALTON_RESEARCH_HOST_BASE_URL}/mcp/federated"`）以同一份声明同时适配 Everflow 宿主机与核心容器栈。
2. **公开仓库与 `DALTON_EXTRA_PLUGINS_DIR` 边界**：
   - **公开仓库（纳入核心发布包）**：`plugins/dalton_sec/`、`plugins/dalton_macro/`、`plugins/dalton_company_wiki/`、`plugins/dalton_research_all/`、`plugins/dalton_discord_history/`、开源研究宿主 `src/dalton/research_host/`、后端嵌入模块 `src/dalton/embeddings/`、开源转写框架 `src/dalton/transcription_service/`（含通用 Whisper Worker）及共享传输适配模块 `plugins/dalton/skills/dalton-conventions/scripts/connector_transport.py`。
   - **扩展插件目录（经 `DALTON_EXTRA_PLUGINS_DIR` 装配）**：Everflow 生产将 `DALTON_EXTRA_PLUGINS_DIR` 指向 `/app/scripts/dalton/research_runtime/extra_plugins`，挂载商业连接器插件包（`dalton-alphaengine`、`dalton-guidepoint`、`dalton-sales-notes`、`dalton-tmtb`、`dalton-funda-ai`、`dalton-bbg`、`dalton-office`、`dalton-estimates`、`dalton-cnhk`、`dalton-market-regime`、`dalton-community`、`dalton-wechat-mp` 等）。这些插件均静态登记在 `src/dalton/capabilities.py` 的 `MCP_SERVER_CAPABILITY_MAP` 与 `BUNDLED_PLUGIN_CAPABILITY_MAP` 中，独立核心安装默认关闭。
3. **核心发布包白名单与镜像复用**：`scripts/standalone/package_release.sh` 将公开插件纳入发布包并排除 `plugins/dalton_data/`、`scripts/dalton/research_runtime/` 及宿主机运维脚本；核心安装中的 `research-host` 与 `transcription` 容器均复用 `scripts/dalton/Dockerfile.dalton` 构建的后端镜像，分别以 `python -m src.dalton.research_host` 与 `python -m src.dalton.transcription_service` 启动。

### 2.4 嵌入模块：分离库内标签与 API 模型名及客户端行为保真

1. **库内模型标签与上游 API 请求模型名分开记录**：`dalton_embedding_metadata` 表（迁移 `d052`）分开记录 `model_label`（库内卡片与索引元数据标签）与 `api_model_name`（实际向提供商发起 HTTP 请求的模型名），以及 `provider`、`dimensions`、`task_type_doc`、`task_type_query`（Everflow 默认锁定的标签、请求模型名、`dimensions=3072`、`task_type_doc='RETRIEVAL_DOCUMENT'` 与 `task_type_query='RETRIEVAL_QUERY'` 定义于 `src/dalton/embeddings/config.py`）。
2. **保留逐文本独立 `Content` 的批量行为**：针对上游嵌入接口将纯字符串数组折叠为单向量的特性，`src/dalton/embeddings/` 批量嵌入（每批上限 100 条）时为每段文本构造独立的 `Content(parts=[Part(text=t)])`，并校验返回向量条数等于输入文本条数。
3. **维度一致性与跨版本回退规则**：独立核心新装首次启用归档时按所选模型维度 `dim` 建表并建立 `halfvec(<dim>)` HNSW 索引，查询端按锁定维度构造距离表达式，配置与锁定元数据偏离时立即报错。已按 1536 维写入卡片数据的实例跨版本回退到只认 3072 维的旧版本前，须使用升级前数据库备份恢复。

---

## 3. 能力门控与前端同步

### 3.1 宿主平台配置、能力映射与前端枚举

1. **宿主平台配置 `DALTON_HOST_PLATFORM`**：`src/dalton/capabilities.py` 通过 `resolve_host_platform()` 读取 `DALTON_HOST_PLATFORM`（`macos` | `linux`），仅在 `macos` 下允许 `CapabilityId.ALPHAENGINE` 启用。
2. **单能力注册与聚合源逐项门控**：
   - 每个连接器绑定对应 `CapabilityId`（`alphaengine`、`guidepoint`、`company_wiki`、`sales_notes`、`tmtb`、`funda_ai`、`bbg`、`estimates`、`cn_hk`、`community_sources`、`fund_automations`、`data_jobs`、`transcription`、`conversation_archive`、`feishu_docs`、`channel_discord` 等）。
   - 聚合连接器 `dalton_research_all` 对应任一已启用内部研究源即挂载入口；在服务端执行器内按 `effective_capabilities()` 对当次请求涉及的每个具体来源逐一鉴权。
3. **前端首屏与运行时能力同步**：`web/src/hooks/useCapabilities.ts` 的 `CAPABILITY_IDS` 与后端 `src/dalton/capabilities.py` 的 `CapabilityId` 保持 1:1 一致；`CORE_DEFAULT_CAPABILITIES` 默认启用公开 `company_wiki`，并在加载 `/api/v1/dalton/capabilities` 后按实际部署配置动态渲染功能入口。

### 3.2 能力关闭时全栈各层的表现

当某连接器能力关闭时：① `is_bundled_plugin_enabled_by_capability` 与 `filter_mcp_servers_by_capability` 在装配期剔除该服务并跳过后台重连，宿主机服务端同步拒绝该源查询；② `src/dalton/tools/__init__.py` 省略关闭项对应的入库或自动化工具；③ `src/dalton/content_assembly.py` 通过条件能力注释裁剪技能 Markdown、JS 工作流与 JSON 契约；④ `src/dalton/data_map/builder.py` 从可用路由表隐去该源并呈现公开披露指引；⑤ 前端 `useCapabilities` 与帮助站隐藏对应设置与说明。

---

## 4. 运行、部署与健康校验

### 4.1 Everflow 生产与独立核心安装的网络及容器拓扑

1. **Everflow 生产（macOS 宿主 + Colima 容器栈，`docker-compose.yml` + `docker-compose.dalton.yml`）**：
   - 宿主机 `launchd` 运行核心常驻服务：`com.dalton.alphaengine-mcp`（`:8950`）、`com.dalton.research-host`（`:8951`）、`com.dalton.host-task-daemon`（`:8952`）、`com.dalton.channel-gateway`（`:8962`）、`com.dalton.transcription`（`:8965`）及 `com.dalton.ops-status-exporter`。
   - `backend` 容器通过挂载读取宿主机扩展插件目录 `/app/scripts/dalton/research_runtime/extra_plugins`（由 `DALTON_EXTRA_PLUGINS_DIR` 指定）；Everflow 沙箱配置 `ExtraHosts = ["host.docker.internal:host-gateway"]`，经 Streamable HTTP 访问 `http://host.docker.internal:8951/mcp/<connector>`，并由 `mcp_client_runtime.py` 自动附带逐请求签名的 `X-Dalton-Caller-Token`。
   - `com.dalton.research-host` 的 `.plist` 显式指向仓库根 `.env`（`DALTON_REPO_ENV_FILE`）与 `~/.config/dalton/research-host.env`，与 `backend` 容器通过 `src/dalton/capabilities.py` 共享同一份能力配置。

2. **独立核心安装（Linux / macOS Docker，`docker-compose.yml` + `docker-compose.core.yml`）**：
   - 沙箱运行在隔离网络 `sandbox-net`（`${COMPOSE_PROJECT_NAME:-dalton-core}_sandbox`），通过容器服务名解析访问后端与开源连接器。
   - `docker-compose.core.yml` 复用后端镜像运行两个连接器容器，均同时接入 `core_internal` 与 `sandbox-net`：
     - **`research-host` 服务（默认常驻启动）**：挂载持久化卷 `dalton-wiki-data:/var/lib/dalton/wiki`，仅加载公开的 `/mcp/company-wiki`、`/mcp/federated` 及 `/ingest/wiki`。沙箱通过 `http://research-host:8951/mcp/...` 访问，后端通过 `http://research-host:8951/ingest/wiki` 入库。
     - **`transcription` 服务（`profile: ["transcription"]`，按需启停）**：挂载 `dalton-asr-jobs:/var/lib/dalton/asr_jobs`，通过 `http://transcription:8965` 提供转写服务（同时需配置转写对象存储）。

### 4.2 容器环境更新与 Dalton 迁移执行规范

1. **修改 `.env` 后按部署形态强制重建容器**：Docker Compose 仅在创建容器时读取 `.env`。修改环境变量后，按 `src.dalton.profile.resolve_profile()` 对应形态重建容器：
   - **Everflow 生产**：`docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --force-recreate backend edge`；
   - **独立核心安装**：复用 `scripts/standalone/_compose_env.sh` 读取实例 `COMPOSE_PROJECT_NAME` 与 `COMPOSE_FILE` / `DALTON_TLS_MODE` 后执行 `docker compose -p "$PROJECT_NAME" "${COMPOSE_FILE_ARGS[@]}" --env-file .env up -d --no-deps --force-recreate backend edge`。
2. **Dalton 迁移显式指定配置文件**：仓库根目录 `alembic.ini` 对应上游表，Dalton 数据库迁移显式指定 `-c src/dalton/alembic.ini`（即 `uv run alembic -c src/dalton/alembic.ini upgrade head` 或 `downgrade <rev>`）。

### 4.3 Everflow 生产部署与端到端校验命令

1. **宿主机服务发布（`scripts/dalton/ops/prod/deploy_main.sh`）**：
   - 常规发布时，脚本按代码变更自动重启受影响的宿主机服务（`com.dalton.research-host`、`com.dalton.alphaengine-mcp`、`com.dalton.host-task-daemon`）。
   - `bash scripts/dalton/ops/prod/deploy_main.sh --bridge`：强制依次更新并校验三项宿主机服务——`com.dalton.research-host`（`:8951`：离线 `-B --self-test`、锁定 Guidepoint 归属、`:8951/admin/drain` 排空、`kickstart` 与新 PID 确认、`:8951/healthz` 核验）、`com.dalton.alphaengine-mcp`（`:8950`：`kickstart` + 只读 `/mcp` `tools/list` 检查，已加载时执行）与 `com.dalton.host-task-daemon`（`:8952`：离线 `-B --self-test`、`:8952/admin/drain` 排空、`kickstart`、`:8952/healthz` 核验，已加载时执行）。
   - `bash scripts/dalton/ops/prod/deploy_main.sh --research-host`：仅强制更新并校验 `com.dalton.research-host`（`:8951`）。
2. **端到端健康与连通性校验（`scripts/dalton/check_bridge.sh`）**：
   - 运行 `bash scripts/dalton/check_bridge.sh`（无额外模式参数），脚本读取仓库 `.env` 与 `~/.config/dalton/research-host.env`，依次校验：
     - `[0a-host]` `GET :8951/healthz`（`ok: true` 且 `draining` 为 `false`）；
     - `[0a-daemon]` 若 `com.dalton.host-task-daemon` 已加载，校验 `GET :8952/healthz`（`ok: true`、`owner_lock_held: true`、`draining: false`、`fence_lost: false`）；
     - `[1/7]`–`[5/7]` 研究宿主 5 项 MCP 实调探针：`dalton_company_wiki.search`、`/mcp/alphaengine` `search_library`、`/mcp/guidepoint` `search_library`、`/mcp/market-regime` `snapshot`、`/mcp/estimates` `consensus`；
     - `[6/7]`–`[7/7]` 携带 `DALTON_RESEARCH_ADMIN_TOKEN` 对 `/ingest/wiki` 及（当 `sales_notes` 能力开启时）`/ingest/sales-notes` 执行 `dry_run: true` 预览探针。

---

## 5. 演进历程简记（已收官）

原单进程旧数据桥拆分工作已全部收官，旧桥于 **2026-12-12** 正式退役（历史分批切换步骤、过渡状态机与回滚手册见 git 历史）：

1. **后端嵌入与运维状态文件化**：向量嵌入迁入 `src/dalton/embeddings/`（迁移 `d052`），运维任务状态改为由 `com.dalton.ops-status-exporter` 写 JSON 文件供后端读取。
2. **独立语音转写服务**：拆分 `com.dalton.transcription`（`:8965`）与开源转写容器，前置 `.owner.lock` 排他锁接管转写任务目录。
3. **开源研究宿主与公开插件**：上线 `src/dalton/research_host/`（`:8951`）及公开插件 `dalton_sec`、`dalton_macro`、`dalton_company_wiki`、`dalton_research_all`，在 Everflow 生产接管 Guidepoint 令牌刷新归属与首批研究连接器。
4. **全量研究连接器切流（历史里程碑）**：AlphaEngine、Office（`tmeet`；旧 `gcal` 与 `/internal/tracker-calendar/*` 已于 2026-12-18 随每人独立财报任务移除）、Estimates、CN/HK、Market Regime、Community 及 AI Finance 内部取数回调全部切至研究宿主 `:8951`。
5. **宿主任务守护与渠道网关收口**：宿主机数据任务剥离至 `com.dalton.host-task-daemon`（`:8952`），市场摘要/AI Finance 内部管理口迁入 `:8951`，飞书通知/文档与 `discord-history` 归口渠道网关 `:8962`。
6. **旧桥退役（2026-12-12）与残留清理（2026-12-21）**：生产卸载旧桥进程，仓库清理旧桥主程序、旧安装脚本、过渡切换状态机及运维脚本中的旧桥分支；2026-12-21 进一步移除旧 Guidepoint 代理（原 `8943` 端口）、两个连接器的归属交接记录、`acquire-lock` / `prepare-handoff` 管理路由与 `DALTON_BRIDGE_TOKEN`，Guidepoint 与 AlphaEngine 统一由研究宿主（`:8951`）提供，部署检查要求两项探针就绪且持锁。晨晚报、`funda-ai` 与图片入库固定从飞书个人与公共邮箱读取，Gmail / `gws` 邮件入库路径、影子对比、`DALTON_MAIL_INGEST_BACKEND` 与迁移探针已同步退役。
7. **插件声明与数据地图单一来源（2026-12-21）**：各插件在 `plugin.json`（`extensions["ai.dalton"]`）内自主声明 `research_connector`、`trusted_provenance_servers`、`data_map` 与体检 `probe`；提示词中的数据地图仅展示本轮对话实际可达的服务，并移除过期已保存路由表。

---

## 6. 测试与质量门禁

### 6.1 单元测试与静态门控（`uv run pytest tests/unit/`）

1. **宿主平台与能力门控（`tests/unit/dalton/test_core_capabilities_gate.py`）**：验证 `DALTON_HOST_PLATFORM=macos|linux` 决定 `alphaengine` 可用性、各连接器按独立 `CapabilityId` 裁剪以及关闭态零外连。
2. **研究宿主契约与鉴权隔离（`tests/unit/dalton/test_research_host_*.py`）**：覆盖返回信封、分页、部分失败状态、`_sources` 溯源、逐来源能力鉴权、外部账号可见性门控、Wiki 入库与三类凭据隔离（沙箱令牌请求 `/ingest/*` 或 `/internal/*` 返回 `401/403`）。
3. **无旧调用全仓守卫（`tests/unit/dalton/test_no_legacy_researchdata_calls.py`）**：扫描 `src/`、`plugins/`、`workflows/`、`web/src/`、`scripts/dalton/`、根配置与提示词模板，确保全仓零残留旧单进程桥调用。
4. **转写与宿主任务锁及部署脚本单测（`test_host_task_daemon.py`、`test_deploy_host_task_daemon.py`、`test_deploy_main_*.py`）**：验证排他锁前置竞争、`deploy_main.sh --bridge` 对三项宿主机服务的离线自检、排空、重启与回退流程。

### 6.2 独立核心安装端到端测试（`.github/workflows/standalone-core-e2e.yml`）

由 `scripts/standalone/` 在零密钥 Ubuntu Runner 上执行：验证 `package_release.sh` 导出的干净核心包包含 `dalton_sec`、`dalton_macro`、`dalton_company_wiki`、`dalton_research_all` 且剔除专有扩展；默认启动接入 `sandbox-net` 的 `research-host` 容器，验证沙箱经 `http://research-host:8951` 完成 `company_wiki` 读写与 `all` 检索；验证 1536 维 `pgvector` HNSW 检索、可选 `transcription` profile 转写及跨版本升级重建流程。

### 6.3 Everflow 生产实机校验

在生产 Mac 上执行 `bash scripts/dalton/check_bridge.sh` 核验 `:8951` 研究宿主（5 项 MCP 实调 + `/ingest/wiki` 及启用时的 `/ingest/sales-notes` 预览探针）与 `:8952` 宿主任务守护进程健康状态，结合 `bash scripts/dalton/check_public_edge.sh` 与 `curl -fsS http://127.0.0.1:8000/health` 完成全链路复核。

---

## 7. 运行风险控制

| 风险点 | 影响说明 | 应对措施 |
|---|---|---|
| 修改 `.env` 后误用 `docker restart` 导致容器沿用旧环境快照 | 后端沿用旧服务地址或旧能力开关 | 按 §4.2 对应形态使用 `docker compose ... up -d --no-deps --force-recreate backend edge` 强制重建容器，并核验启动日志中的服务地址 |
| 转写或宿主任务启动时并发恢复状态 | 多实例并发操作同一任务目录或进程组账本 | 将 `.owner.lock` 排他锁获取严格前置到进程入口（早于管理器实例化、状态恢复与 HTTP 监听），重启前先调用 `/admin/drain` 排空 |
| 核心安装写入 1536 维向量后原地降级旧代码 | 仅支持 `halfvec(3072)` 的旧代码查询报错 | `d052.downgrade()` 内置维度守卫，跨维度版本回退前须先使用升级前数据库备份恢复 |
| 联邦检索多源扇出越权 | 单一入口挂载开关仅控制连接器可见性，须进一步约束内部扇出 | 在 `dalton-research-host` 内部对每次请求的候选来源与文档前缀逐一核对 `effective_capabilities()` |
