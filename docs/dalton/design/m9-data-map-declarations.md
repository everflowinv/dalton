# M8/M9 第 3 批设计（第 2 稿）：数据地图来源、生成器与体检改读插件声明

## 0. 目标与边界

在第 1、2 批（#1044）完成 `PluginIndex` 索引与 7 个内置插件、12 个外挂插件声明落盘的基础上，本批将**数据地图生成（`src/dalton/data_map/builder.py`）、数据源体检（`src/dalton/data_map/health.py`、`src/dalton/data_map/sources.yaml`）与声明式来源标注（`src/dalton/provenance/declared_sources.py`）**中残留的硬编码供应商名、路由名分支与重复映射表全面切换为读取 `PluginIndex` 声明，并将提示词发布摘要（`src/harness/agent/prompts/release.py`）补齐外挂插件清单覆盖。

切换后满足：
1. **本批迁移模块零供应商名**：`src/dalton/data_map/` 与 `src/dalton/provenance/` 的代码、注释、文档字符串及 `sources.yaml` 不再出现任何商业供应商名或商业专属路由分支，整体纳入 `scripts/dalton/ops/check_core_release_package.py` 的 `PUBLIC_MIGRATED_SOURCE_DIRS` 专有词门禁。
2. **新增字段最少**：复用已有 `PluginDataMapEntry` 与 `DataMapProbeSpec`，全仓仅新增 **4 个布尔字段**（`listed`、`alt_data_secondary`、`require_non_empty`、`expand_when_undated`），不新增顶层声明种类，不发明动态反射执行器。
3. **先截基线再切换**：第 1 步在零生产代码改动下从现有公开入口截取「挂载外挂插件」与「不挂外挂插件」双配置的完整数据地图、裁剪结果、探测调用与体检结果基线；除明确获批并单独标注的 2 处地图文案统一与 2 处体检聚合/返回修正外，其余输出逐字节一致。

> **范围界定**：`src/dalton/content_assembly.py` 中的技能/工作流契约装配（`topic-research`、`dalton-sector-delta`、`decide_topic_research_guidepoint` 等）及上游 `src/harness/agent/subagents/compiler.py` 的钩子收缩均不属于数据地图与来源标注范畴，移出本批，在后续工作流/技能批次独立处理，不在本批对 `content_assembly.py` 做半改。

---

## 1. 全量盘点与三类处置清单

对 `src/dalton/data_map/`、`src/dalton/provenance/`、`src/dalton/public_stdio_metrics.py` 及关联上游钩子逐行核查（含 `scripts/standalone/release_exclusions.py:181-196` `PROPRIETARY_SCAN_TERMS` 全文扫描），按「搬进插件声明」「核心自有数据留核心（内置插件同样走声明；直接工具与数据库巡检留精简代码调度）」「删除」三类归口如下。

### 1.1 搬进插件声明（迁出核心代码与 `sources.yaml`，由外挂 `plugin.json` 承载）

| 序号 | 现有硬编码位置（`文件:行号`） | 写死的路由 / 供应商名与当前用途 | 迁移去向 |
|---|---|---|---|
| 1 | `src/dalton/data_map/sources.yaml:19-21` | `handoff_filtered_routes` 中的 `guidepoint`、`alphaengine`（历史桥接 `catalog()` 交接过滤项） | 随 `sources.yaml` 旧目录一并移除；各商业连接器现已作为独立插件按 `PluginIndex` 声明与能力门控挂载 |
| 2 | `src/dalton/data_map/sources.yaml:26-59, 88-105, 121-155` | 15 条商业路由元数据：`alphaengine`、`guidepoint`、`transcript`、`sales-notes`、`tmtb`、`funda-ai`、`estimates`、`cn-hk`、`market-regime`、`bbg`、`xueqiu`、`employee`、`last30days`、`x-timeline`、`tmeet` | 已在 `scripts/dalton/research_runtime/extra_plugins/dalton-*/plugin.json` 的 `extensions["ai.dalton"].data_map` 声明；核心改由 `PluginIndex` 读取，从 `sources.yaml` 删除 |
| 3 | `src/dalton/data_map/sources.yaml:192-206` | `unavailable_sources` 中 `alt_data` 的 `note_sources` 硬编码 `alphaengine`、`funda-ai`、`guidepoint` | 在 `dalton-alphaengine`、`dalton-funda-ai`、`dalton-guidepoint` 的 `data_map` 条目声明 `"alt_data_secondary": true`；`builder.py` 动态收集当前已启用且未被 `excluded_sources` 排除的条目 `id` 填入 `note_template` |
| 4 | `src/dalton/data_map/health.py:91-98, 276-282, 1148-1153` | `WINDOWED_PROBE_ROUTE_IDS` 硬编码 `alphaengine`、`guidepoint`、`transcript`、`sales-notes`（初始窗口无日期时扩窗至 365 天重试） | 在这 4 条路由的 `data_map.probe` 声明 `"expand_when_undated": true`；与 `window_days`（初始时间窗）解耦，沿用核心常量 `PROBE_WINDOW_DAYS_EXPANDED = 365` |
| 5 | `src/dalton/data_map/health.py:284-322, 344-374, 987-1002` | `build_route_probe_spec` 按路由名硬编码商业路由探测参数及 `last30days` 跳过探测原因 | 已在对应外挂 `plugin.json` 的 `data_map.probe`（`operation`、`args`、`window_days`、`unprobed_reason`）完整声明；`health.py` 直接读取 `dm.probe` |
| 6 | `src/dalton/data_map/health.py:1072-1120` | `_execute_probes` 按 `r_id in ("xueqiu", "employee", "x-timeline")` 硬编码三条社区路由的空结果判定 | 在 `dalton-community/plugin.json` 的 `xueqiu`、`employee`、`x-timeline` 三条 `probe` 声明 `"require_non_empty": true`，由 `health.py` 统一校验真实数据载荷非空（详见 §2.3 与 §4.2） |
| 7 | `src/dalton/data_map/health.py:1121-1138, 1175-1188` | `_execute_probes` 按 `r_id == "bbg"` 读取 `as_of`、检查失效 `status` 并透传 `stale` / `stale_days` / `warnings` | `scripts/dalton/research_runtime/host_connectors/bbg.py:271` `_list_series_sync` 在保留 `as_of` 的同时输出标准 `"latest_date": snap["as_of"]`；`health.py` 对所有路由通用识别失效 `status` 枚举与 `stale` / `stale_days` / `warnings` 字段，删除 `r_id == "bbg"` 分支 |
| 8 | `src/dalton/provenance/declared_sources.py:13-31` | `_ALLOWED_SERVERS` 硬编码 11 个商业连接器名（`dalton_alphaengine`、`dalton_guidepoint`、`dalton_sales_notes`、`dalton_tmtb`、`dalton_funda_ai`、`dalton_bbg`、`dalton_office`、`dalton_estimates`、`dalton_cnhk`、`dalton_market_regime`、`dalton_community`） | 已在各外挂 `plugin.json` 的 `trusted_provenance_servers` 声明；核心改调统一的 `enabled_trusted_provenance_servers()` |

### 1.2 核心自有数据与开源内置插件（留核心：内置连接器统一走声明，平台直接工具与数据库巡检保留精简代码调度）

| 序号 | 位置（`文件:行号`） | 内容与归属 | 改造方式 |
|---|---|---|---|
| 1 | `src/dalton/data_map/sources.yaml:22-25`、`plugins/dalton_research_all/plugin.json:19-41` | `all`（跨库初筛，`dalton_research_all` 内置联邦连接器） | 在 `plugins/dalton_research_all/plugin.json` 补齐 `data_map` 条目（`id: "all"`, `order: 5`, `"probe": null`）；`builder.py` 与 `health.py` 均按当前已启用且 `include_in_all=True` 的条目动态合成文案与聚合健康状态 |
| 2 | `src/dalton/data_map/sources.yaml:60-65, 81-87, 106-120`、`plugins/dalton_{company_wiki,sec,macro}/plugin.json` | 4 条内置开源连接器路由：`company-wiki`、`sec`、`fred`、`treasury` | 已在内置 `plugin.json` 完整声明 `data_map` 与 `probe`（`target` 分别为 `research_host`、`dalton_sec`、`dalton_macro`）；与外挂路由走同一套 `PluginIndex` 读取与探测逻辑，从 `sources.yaml` 删除重复定义 |
| 3 | `plugins/dalton_discord_history/plugin.json:20-52`、`src/dalton/data_map/health.py:375-386, 1004-1018` | `discord-history`（内置可选渠道历史连接器，不在默认静态目录列出且跳过探测） | 在 `plugins/dalton_discord_history/plugin.json` 的 `data_map` 条目补 `"listed": false`（保留已有 `probe.unprobed_reason: "Discord 历史不探测"`），删除 `health.py` 按名特判 |
| 4 | `src/dalton/data_map/sources.yaml:157-186`、`src/dalton/data_map/health.py:561-664, 1196-1257` | Section 1 平台直接工具：`conversation_search`（对话归档）、`web_search`、`x_search`、`market_quotes`、`company_options_screener`、`sec_filings` | 属于核心内置 LangChain 直接工具（非插件连接器）：保留在 `sources.yaml` 的 `direct_tools` 段；`health.py` 保持直接 Python 可调用对象调度（不新增 `core_tool` 操作名或分发表），其中 `sec` 与 `sec_filings` 保留各自 `source_id` 与指标桶并共用同一个 `sec_filings_prober` 实现 |
| 5 | `src/dalton/data_map/sources.yaml:178-181`、`src/dalton/data_map/builder.py:224-255` | `unavailable_sources` 中的通用缺口项（`realtime_futures_commodities`、`institutional_13f_flow`、`credit_cds_curves`、`alt_data`） | 保留在 `sources.yaml`；其中 `institutional_13f_flow` 删除 `note_capability` / `dalton-13f-tracker` 分支，统一使用核心通用文案 `"未接通(期权链用get_options_chain)。"`（`dalton-13f-tracker` 在 `fund_automations` 启用时已通过 `<available_skills>` 暴露，记为第 2 处获批一次性文案差异） |
| 6 | `src/dalton/data_map/health.py:667-774, 1446-1461` | `data_tasks`（查 `dalton_data_task_defs` / `dalton_data_task_runs` 过去 36 小时失败定时任务） | 核心自有数据库巡检（仅写入 `dalton_data_source_health`，不渲染进 `<data_map>`）：保留在 `health.py` 直接调用 `check_data_task_runs_health`，不塞入 `sources.yaml` |
| 7 | `src/dalton/provenance/declared_sources.py:15-18, 29` | 内置开源 MCP 服务信任名单：`dalton_sec`、`dalton_macro`、`dalton_company_wiki`、`dalton_research_all`、`dalton_discord_history` | 已在对应 `plugins/*/plugin.json` 的 `trusted_provenance_servers` 声明，统一由 `enabled_trusted_provenance_servers()` 派生 |
| 8 | `src/dalton/public_stdio_metrics.py:19` | `PUBLIC_STDIO_SOURCES = frozenset({"dalton_sec", "dalton_macro"})` | 两个值均为核心自带开源内置包，保留用于宿主与沙箱真实调用指标过滤 |
| 9 | `src/harness/agent/prompts/release.py:27-71` | `DALTON-HOOK(prompt-release-sources)` 静态提示词发布摘要输入列表 | `bundle_folders()`（`src/harness/config/plugins.py:131-143`）仅含内置 `plugins/` 与 pack `plugins/`，不含 `DALTON_EXTRA_PLUGINS_DIR`。将现有钩子收敛为调用 `src/dalton/plugin_loader.py` 的 `dalton_prompt_release_sources(bundle_folders())`（上游不加新行），把外挂目录 `plugin.json` / `mcp.json`（及可选 `agents/*.md`）一并纳入 `source_digest()` |

### 1.3 直接删除（切换完成后零调用的旧表、特判、过渡前缀与含供应商名的注释）

| 序号 | 位置（`文件:行号`） | 删除对象 | 删除依据 |
|---|---|---|---|
| 1 | `src/dalton/data_map/builder.py:190-198` | `_ROUTE_ID_TO_SOURCE_ID`（7 条子路由到父 `route_id` 的手写表） | `PluginIndex.get_data_map_entry(rid)` 返回 `(decl, dm)`，`decl.research_connector.route_id` 已携带父源 ID |
| 2 | `src/dalton/data_map/builder.py:263-347` | `_format_all_route_copy` 中的 `full_all_pairs`、`four_libs`、`len(enabled_four) == 4 -> "四库"` 及 `"AE"` / `"GP"` / `",不含transcript"` 硬编码拼装 | 改由当前调用者可见、已启用且 `include_in_all=True` 的条目按 `(dm.order, dm.id)` 顺序用 `dm.title` 统一生成（记为第 1 处获批一次性文案差异） |
| 3 | `src/dalton/data_map/builder.py:689-712` | `_build_data_map_lines` 中的 `route_entry_map`（21 条路由到 MCP 服务名的手写表） | `decl.research_connector.server_name` 或单服务内置包的 `decl.mcp_server_names[0]` 已完整提供 |
| 4 | `src/dalton/data_map/builder.py:729` | `or health_lookup.get(f"researchdata:{rid}")` 已退役桥接前缀读回退 | 经核查数据库写入端（`src/dalton/database/data_map.py:116`、`health.py:920-1263`），每日体检对全部探测项与 `unprobed` 项均以裸 `rid` upsert 写入 `dalton_data_source_health`，生产无任何写入方产生 `researchdata:<id>`；全仓仅两处测试夹具（`tests/unit/dalton/_everflow_parity_capture.py:126-129`、`tests/unit/dalton/test_b3_skills_data_map_prompts_migration.py:880`）仍用旧键名。按清单 #18 删除旧兼容回退并同步将两处测试夹具改为裸 `rid` |
| 5 | `src/dalton/data_map/health.py:953-975` | `extra_research_connector_specs()` 二次追加循环与手工维护 `extra_plugin_route_ids` 集合 | 统一单次遍历 `PluginIndex` 已启用条目，第三方非声明外挂的 `publish_date` 提取直接从条目所属 `not decl.is_builtin and not decl.capability_declared` 判断，原样保留现有语义并消除二次循环 |
| 6 | `src/dalton/data_map/health.py:73-98, 405-430` | `BRIDGE_COMMUNITY_ROUTES`、`LOCAL_LIBRARY_SUBROUTES`、`WINDOWED_PROBE_ROUTE_IDS`、`RESEARCH_HOST_CONNECTOR_ROUTES`、`BATCH4_RESEARCH_HOST_CONNECTOR_ROUTES` | 全部由 `PluginIndex` 的 `dm.probe`、`dm.include_in_all` 及 `dm.probe.expand_when_undated` 替代 |
| 7 | `src/dalton/data_map/health.py:88, 176, 270, 1278` | 4 处含商业供应商名（`AlphaEngine` / `Guidepoint` / `alphaengine` / `guidepoint`）的注释与文档字符串 | `check_core_release_package.py` 对 `PUBLIC_MIGRATED_SOURCE_DIRS` 做大小写不敏感全文扫描，切换时改写为中性技术表述 |
| 8 | `src/dalton/data_map/health.py:777-782`、`src/dalton/public_stdio_metrics.py:21-26, 395` | `health.py` 的 `_PUBLIC_STDIO_SOURCE_BY_PROBE_ID` 与 `public_stdio_metrics.py` 中零调用的 `PUBLIC_STDIO_SOURCE_BY_PROBE_ID` | `health.py` 调度探测时已直接持有 `dm.probe.target`（以及 `sec_filings` 对应的 `"dalton_sec"`），直接作为参数传给 `_run_single_probe` -> `_record_public_stdio_probe_sample`，无需反查映射表，也不让 `public_stdio_metrics.py` 读取 `sources.yaml` |
| 9 | `src/dalton/data_map/health.py:944-949` | Core 形态写死的 5 个路由元组 `("company-wiki", "sales-notes", "tmtb", "funda-ai", "guidepoint")` 及 `catalog_routes = []` 分支 | Core 与 Everflow 统一遍历 `PluginIndex` 中已启用插件的 `data_map` 条目，并统一返回 `catalog_routes = None`（详见 §4.3） |
| 10 | `src/dalton/data_map/health.py:1156-1174` | `r_id == "market-regime"` 与 `r_id == "x-timeline"` 的日期提取特判分支 | 实查连接器载荷：`market-regime` `snapshot` 顶层含 `"date"` 且无嵌套干扰日期键（`market_regime.py:248`），`x-timeline` 的 `data.items[*].created_at`（探测 `count=3 <= 15`，`legacy_shared.py:864`）与 `extract_latest_date(res)` 的 `max(valid)` 结果完全一致 |
| 11 | `src/dalton/data_map/health.py:1281` | `_aggregate_all_route_row` 中的 `base_all_sources = (*LOCAL_LIBRARY_SUBROUTES, "alphaengine", "guidepoint")` | 改由 `PluginIndex` 中当前已启用且 `dm.include_in_all is True` 的条目动态派生 |
| 12 | `src/dalton/provenance/declared_sources.py:14` | `_ALLOWED_SERVERS` 中已退役的 `"researchdata"` | 桥接服务已下线，全仓无生产调用方 |
| 13 | `tests/unit/dalton/test_no_legacy_researchdata_6_routes.py:89-99` | `_PRE_CUTOVER_COMPAT_ALLOWLIST` 中针对 `src/dalton/data_map/health.py` 的 `"dict:guidepoint"` 豁免项 | `health.py` 删除硬编码 `guidepoint` 字典后豁免项不再需要，随 `health.py` 切换同步清空 |

---

## 2. 声明字段设计与校验规则

严格遵循「最小化新增字段、不新增顶层声明种类、字段随首个消费者步骤上线」原则，仅在现有 `PluginDataMapEntry` 与 `DataMapProbeSpec`（`src/dalton/plugin_loader.py:531-551`）上补充 **4 个布尔字段**。

### 2.1 现有字段复用与新增字段总览

1. **`PluginDataMapEntry`**（已有 `id`、`category`、`title`、`rules`、`description`、`order`、`include_in_all`、`core_section2`、`probe`）：
   - 新增 `listed: bool = True`：为 `True` 时在 `catalog_routes=None` 的默认目录构建与体检轮询中自动列出；为 `False` 时仅在外部传入的实时 `catalog_routes` 显式包含该 `id` 时参与合并渲染（仅 `plugins/dalton_discord_history/plugin.json` 设为 `false`）。
   - 新增 `alt_data_secondary: bool = False`：标记该数据源可作为另类数据（信用卡/卫星/客流/App 高频）二手引述的检索库（仅 `dalton-alphaengine`、`dalton-funda-ai`、`dalton-guidepoint` 的主条目设为 `true`）。
   - 能力开关直接复用插件级 `PluginDeclaration.capabilities`、`require_all_capabilities`（`any_capability` 对应 `require_all_capabilities: false`，已在 `plugins/dalton_research_all/plugin.json:21` 落地）、`enabled_env`、`everflow_default`、`core_default`，不在条目层重复造开关。

2. **`DataMapProbeSpec`**（已有 `target`、`operation`、`args`、`window_days`、`unprobed_reason`）：
   - 新增 `require_non_empty: bool = False`：为 `True` 时，探测响应除通过 `_validate_bridge_payload` 外，还须在真实数据容器中至少包含一条记录，否则判为 `RuntimeError("空结果")`（仅 `dalton-community/plugin.json` 的 `xueqiu`、`employee`、`x-timeline` 设为 `true`）。
   - 新增 `expand_when_undated: bool = False`：将「初始请求带 `window_days` 时间窗」与「未提取到日期时是否用 365 天窗口重试一次」解耦。仅在原 `WINDOWED_PROBE_ROUTE_IDS` 的 4 条路由（`alphaengine`、`guidepoint`、`transcript`、`sales-notes`）设为 `true`，使同样带 `window_days: 30` 的 `cn-hk`、`fred`、`treasury` 在无日期返回时不会每天多发一次 365 天请求。

### 2.2 显式 `"probe": null` 与收窄的 `probe.target` 非致命校验

1. **区分显式 `"probe": null` 与省略 `"probe"`**：
   - 现状（`src/dalton/plugin_loader.py:860-873, 954`）：`item.get("probe")` 把未写 `"probe"` 与显式写 `"probe": null` 混为 `None`，当插件带有 `research_connector` 时会自动合成 `DataMapProbeSpec(target="research_host", operation=..., args={"limit": 1})`。`plugins/dalton_research_all/plugin.json` 已声明 `research_connector`（`route_id: "federated"`），若省略 `probe` 会被误合成对 `federated` 发 `list` 的假探测。
   - 修正：`_parse_data_map_probe(raw_probe, rc_spec, *, probe_present: bool, is_builtin: bool, stdio_servers: frozenset[str])`：
     - 当 `probe_present and raw_probe is None`（显式 `"probe": null`，用于 `dalton_research_all` 的 `all` 条目）：直接返回 `(None, None)`，不合成探测。
     - 当 `not probe_present`（省略 `"probe"`，如第三方外挂插件）：若 `rc_spec is not None`，按 `op = rc_spec.probe_operation or "list"` 合成默认 `research_host` 探测（`op == "list"` 时 `args={"limit": 1}`；`op == "search"` 时 `args={"query": "NVDA", "limit": 1}`；其他操作 `args={}`，与原 `health.py:397-402` 完全一致）；否则返回 `(None, None)`。

2. **`probe.target` 收窄校验与故障隔离**：
   - 合法取值仅两类：
     1. `"research_host"`（缺省值；要求所属插件声明了 `research_connector`，或声明了非空 `unprobed_reason`）；
     2. **内置插件（`is_builtin=True`）且 `target` 属于本包 `mcp.json` 中 `transport` 为 `"stdio"`（或缺省 stdio）的服务名**（当前全仓仅 `dalton_sec` 与 `dalton_macro`）。外挂插件声明任何非 `"research_host"` 的 `target` 一律拒绝。
   - **不做反射解析**：不解析 `mcp.json` 的 `args`、不猜测 Python 模块导入路径、不对 `operation` 做动态反射调用。
   - **非致命降级（不禁用整包）**：若某条目的 `probe` 字段校验失败（类型错误、未知 `target`、缺少必填 `operation` 等），`plugin_loader` 记录 `logger.warning` 并将该条目的 `dm.probe` 置为 `DataMapProbeSpec(target="research_host", operation="", unprobed_reason="探测声明无效")`，**不写入整包 `validation_errors`、不禁用整个插件包的 MCP 工具与技能挂载**。

3. **新增布尔字段与指纹同步**：
   - `listed`、`alt_data_secondary`、`require_non_empty`、`expand_when_undated` 均须为 `bool`（非布尔类型按上述规则：条目级字段错误记入条目校验，探测级字段错误仅降级该条目探测）。
   - `src/dalton/database/data_map.py:37-68` 的 `_plugin_data_map_fingerprint_items` 纳入 `dm.listed` 与 `dm.alt_data_secondary`，保证影响地图渲染的声明变更自动切换 `dalton_data_map_scoped_cache` 指纹。

### 2.3 `require_non_empty` 各路由现有「非空」契约核查

逐一核对现有 4 条带非空判定的路由载荷结构：
1. **`sec`（`dalton_sec`）**：按 §4.1 与 `sec_filings` 共用同一个 `sec_filings_prober`（默认 `default_sec_filings_probe`，`health.py:639-654`），内部直接校验 `isinstance(res.get("data"), list) and len(res["data"]) > 0`，不走通用桥接载荷分支，无需在 `dalton_sec/plugin.json` 配 `require_non_empty`。
2. **`xueqiu`、`employee`、`x-timeline`（均属 `CommunityConnector`，`scripts/dalton/research_runtime/host_connectors/community.py:694-727`）**：
   - 关键事实：`CommunityConnector.call_tool` 在 `community.py:708-727` 无论子进程返回多少条记录，**都会固定附加顶层单元素合成溯源信封 `"_sources": [{"document_id": "community:<route>:<op>", ...}]`**。同时 `x-timeline` 经 `normalize_x_timeline_output`（`scripts/dalton/research_runtime/legacy_shared.py:920-965`）归一化为 `data: {"items": [...], "returned": len(items), ...}`（不含 `count` 键）；`xueqiu` 为 `data: {"items": [...], "returned": ...}`（测试夹具亦有用 `data: [...]` 或 `posts: [...]`）；`employee` `blind`（`employee_reviews_cli.py:219-233`）为 `data: {"count": len(out), "reviews": out, ...}`。
   - 结论：**只要将合成信封键 `_sources` / `_declared_sources` 排除在非空判定之外，三条社区路由即可安全统一为同一个 `_payload_has_records(res)` 谓词，且不会放宽 `x-timeline` 的空包判定**：
     - 若 `res.get("data")` 为非字符串/字节序列，要求 `len(raw_data) > 0`；
     - 若 `res.get("data")` 为 `Mapping`，要求 `("items", "posts", "reviews", "results", "rows")` 中至少有一个非空序列，或 `raw_data.get("count")` 为正整数（非布尔）；
     - 否则要求顶层 `res` 的 `("items", "posts", "reviews", "results", "rows")` 中至少有一个非空序列；
     - 均不满足时抛出 `RuntimeError("空结果")`。当 `x-timeline` 返回 `{"ok": True, "data": {"items": [], "returned": 0}, "_sources": [{"document_id": "..."}]}` 时，严格判为 `"空结果"`，与现行 `health.py:1112-1120` 行为完全一致。

---

## 3. `sources.yaml` 的去留、提示词发布摘要与 `builder.py` 改造

### 3.1 `sources.yaml` 条目去向与核心保留内容

1. **迁出的 20 条 `catalog_routes` 与 `handoff_filtered_routes`**：
   - 15 条商业路由已完整存在于 `scripts/dalton/research_runtime/extra_plugins/dalton-*/plugin.json`：
     - `dalton-alphaengine`（`alphaengine`、`transcript`；`alphaengine` 补 `alt_data_secondary: true`，两条均补 `expand_when_undated: true`）
     - `dalton-guidepoint`（`guidepoint`；补 `alt_data_secondary: true`、`expand_when_undated: true`）
     - `dalton-sales-notes`（`sales-notes`；补 `expand_when_undated: true`）
     - `dalton-tmtb`（`tmtb`）
     - `dalton-funda-ai`（`funda-ai`；补 `alt_data_secondary: true`）
     - `dalton-estimates`（`estimates`）
     - `dalton-cnhk`（`cn-hk`）
     - `dalton-market-regime`（`market-regime`）
     - `dalton-bbg`（`bbg`）
     - `dalton-community`（`xueqiu`、`employee`、`last30days`、`x-timeline`；其中 `xueqiu`、`employee`、`x-timeline` 补 `require_non_empty: true`）
     - `dalton-office`（`tmeet`）
   - 5 个内置开源插件（`plugins/*/plugin.json`）：
     - `plugins/dalton_company_wiki/plugin.json`（`company-wiki`，无需改动）
     - `plugins/dalton_sec/plugin.json`（`sec`，无需改动）
     - `plugins/dalton_macro/plugin.json`（`fred`、`treasury`，无需改动）
     - `plugins/dalton_discord_history/plugin.json`（`discord-history`，补 `"listed": false`）
     - `plugins/dalton_research_all/plugin.json`（补 `data_map: [{"id": "all", "category": "research", "title": "跨库初筛", "order": 5, "probe": null}]`）
   - `handoff_filtered_routes`（原 `agent-reach`、`web-news`、`guidepoint`、`alphaengine`）整段删除：`builder.py` 的 `merge_catalog_routes` 已有 `kind in ("agent_tool", "skill")` 通用过滤，且支持调用方显式传入 `handoff_routes` 参数覆盖。

2. **核心 `src/dalton/data_map/sources.yaml` 保留内容（约 50 行，零供应商名）**：
   - 仅保留核心平台自有的两段静态配置：
     - `direct_tools`（6 项：`conversation_search`、`web_search`、`x_search`、`market_quotes`、`company_options_screener`、`sec_filings`）；
     - `unavailable_sources`（4 项：`realtime_futures_commodities`、`institutional_13f_flow`、`credit_cds_curves`、`alt_data`）。
   - `unavailable_sources` 的两处去专有化处理：
     - `institutional_13f_flow`：删除 `note_capability` 与 `fallback_note`，统一使用 `note: "未接通(期权链用get_options_chain)。"`（获批文案差异 #2）；
     - `alt_data`：删除硬编码 `note_sources` 列表，仅保留 `id: alt_data`、`capability: null`、`title`、`note_template: "未接直连，仅从{sources}查二手引述。"` 与 `fallback_note: "未接直连，切勿以为已核查。"`，由 `builder.py` 从 `PluginIndex` 动态收集 `dm.alt_data_secondary is True` 的可见已启用条目 `id` 渲染。

### 3.2 提示词发布摘要（`release.py`）覆盖外挂插件清单

- **核查修正**：`src/harness/agent/prompts/release.py:67-70` 目前通过 `bundle_folders()` 收集 `*/agents/*.md`、`*/plugin.json`、`*/mcp.json`；而 `bundle_folders()`（`src/harness/config/plugins.py:131-143`）仅返回内置 `plugins/` 与各 pack 的 `plugins/`，**不包含 `DALTON_EXTRA_PLUGINS_DIR`**（外挂目录在 `_bundle_dirs()` 末尾经 `append_extra_bundle_dirs()` 追加，见 `plugins.py:198-201`）。商业路由从 `sources.yaml` 迁入 `extra_plugins/*/plugin.json` 后，若不补齐外挂清单哈希，修改商业插件的 `data_map` 说明或 `servers.*.instruction` 将不会改变 `release.source_digest()`，导致已固定提示词的线程不触发静态提示词重建。
- **方案**：在 `src/dalton/plugin_loader.py` 新增 `dalton_prompt_release_sources(folders: Sequence[Path]) -> list[Path]`，统一返回：
  1. `src/dalton/data_map/{__init__.py, builder.py, health.py, sources.yaml}`；
  2. `folders`（即 `bundle_folders()`）下的 `*/agents/*.md`、`*/plugin.json`、`*/mcp.json`；
  3. `iter_extra_plugin_dirs()` 下实际存在的 `agents/*.md`、`plugin.json`、`mcp.json`（按目录名排序）。
  上游 `src/harness/agent/prompts/release.py` 现有的两段 `DALTON-HOOK(prompt-release-sources)`（共 25 行）原地收敛为 2 行钩子调用（上游不加新行），并在 `tests/unit/dalton/test_prompt_release_sources.py` 补测外挂 `plugin.json` / `mcp.json` 内容变更触发 `source_digest()` 更新。

### 3.3 `builder.py` 改造与整图裁剪核算

1. **统一路由发现与顺序**：
   - `PluginIndex.all_data_map_entries()` 已按 `(dm.order, dm.id)` 排序（`all`=5、`alphaengine`=10、`guidepoint`=20、`transcript`=30、`company-wiki`=40、`sales-notes`=50、`tmtb`=60、`funda-ai`=70、`sec`=80、`estimates`=90、`cn-hk`=100、`fred`=110、`treasury`=120、`market-regime`=130、`bbg`=140、`xueqiu`=150、`employee`=160、`last30days`=170、`x-timeline`=180、`tmeet`=190、`discord-history`=210 [`listed=False`]、`wechat-mp`=1000）。
   - `catalog_routes=None` 时：直接遍历 `PluginIndex.all_data_map_entries()`，过滤 `dm.listed is True`、Core 形态下 `dm.core_section2 is True`、`is_research_source_enabled(dm.id, capabilities=active_caps)`（`all` 则要求存在至少 1 个可见已启用的 `include_in_all` 子条目）、且未被 `excluded_sources` 与 `handoff_routes` 排除。
   - `catalog_routes is not None` 时（传入缓存/动态目录列表）：对列表中的每个 `route_id` 查 `idx.get_data_map_entry(route_id)` 取元数据与服务名（未知动态路由仍保留 `"未写说明"` 兜底，但过滤 `kind in ("agent_tool", "skill")` 且未在 `PluginIndex` 声明 `data_map` 的项），再补齐 `catalog_routes` 未列出但当前已启用的非声明扩展插件（`not decl.capability_declared and dm.listed`，如 `wechat-mp` 或第三方自定义插件）。
   - `_is_route_excluded(route_id, excluded)` 改为查 `idx.get_data_map_entry(norm)`：命中时同时匹配 `norm in excluded` 与 `decl.research_connector.route_id.lower() in excluded`。
   - Section 2 每行末尾连接器标识直接取 `decl.research_connector.server_name`（无 `research_connector` 时取 `decl.mcp_server_names[0]`）。

2. **`all`（跨库初筛）统一文案生成与整图裁剪实测**：
   - 删除 `"四库"`、`"AE"`、`"GP"`、`",不含transcript"` 硬编码：收集当前渲染结果中除 `"all"` 外所有可见、已启用且 `dm.include_in_all is True` 的条目（按 `(dm.order, dm.id)` 原有顺序），取 `titles = [dm.title or dm.id for dm in visible_all_dms]`：
     - `rules`：`"+".join(titles)`（Everflow 默认 6 子源时为 `"卖方研报+专家访谈+公司资料库+销售邮件+TMT总结+FUNDA AI"`）；
     - `description`：`f"{'/'.join(titles)}联搜，不确定资料在哪时初筛。"`（Everflow 默认 6 子源时为 `"卖方研报/专家访谈/公司资料库/销售邮件/TMT总结/FUNDA AI联搜，不确定资料在哪时初筛。"`）；
     - 若无任何可见 `include_in_all` 子源，整条 `all` 路由从结果中剔除（保持现行孤儿 `all` 剔除语义）。
   - **整图 1500-token 预算裁剪实测（已用当前代码与两种分词口径逐行验算）**：
     - `all` 行说明增加 19 个字符，`institutional_13f_flow` 行去掉 `13F见dalton-13f-tracker;` 减少 15 个字符，净增仅 4 个字符。
     - **标准分词器口径（`x_search_enabled=True`，生产每日缓存口径）**：总行数保持 `35 -> 35` 行（**零路由被挤掉，不触发 Section 2 尾部截断**），token 数 `1493 -> 1497`（`<= 1500`），括号剥离边界停在同一行（`cn-hk`），整图仅 `all` 与 `暗池/期权异动流` 两行文字变化。
     - **标准分词器口径（`x_search_enabled=False`，静态回退无 `x_search` 口径）**：原图恰好卡在 `1500` token（括号剥离停在 `estimates` 行）；净增 4 字符后为 `1504` token，触发 Step 2 括号剥离向后多推进 1 行至 `cn-hk` 行（剥离后为 `1480` token，剥离后的 `cn-hk` 行与 `x_search_enabled=True` 时完全一致），总行数保持 `34 -> 34` 行，**同样零路由被挤掉**。
     - **离线字符折算口径（`len(md) // 2`，`test_everflow_profile_parity.py` 使用）**：`x_search_enabled=True` 时 `1498 -> 1500`，`x_search_enabled=False` 时 `1492 -> 1494`，括号剥离边界完全不变，12 份 Everflow 快照文件仅 `all` 与 `暗池/期权异动流` 两行差异。
     - **极端全故障 + 启用 `wechat-mp` 口径**：新旧均在同位置触发 Section 2 尾部截断（`34 -> 34` 行，`1484 -> 1499` token），保留路由集合完全一致。

---

## 4. 体检（`health.py`）完全由声明驱动

### 4.1 探测目标调度与 SEC / 直接工具单入口

| 类别 | 发现与配置来源 | 执行器与指标桶 |
|---|---|---|
| 研究宿主连接器（内置 `company-wiki` + 外挂商业/第三方插件） | `PluginIndex` 已启用条目，`dm.probe.target == "research_host"` 且 `unprobed_reason is None` | `conn_id = decl.research_connector.route_id`，`op_name = dm.probe.operation`，参数为 `dict(dm.probe.args)` 叠加时间窗（当 `dm.probe.window_days` 非空时计算 `start`/`end`）；调用注入的 `research_host_caller`（默认 `default_call_research_host_connector`） |
| 跳过探测项（`last30days`、`discord-history` 或探测声明无效项） | `PluginIndex` 已启用条目，`dm.listed is True` 且 `dm.probe.unprobed_reason` 非空 | 不发网络请求，直接生成 `status="unprobed"`、`error_type=unprobed_reason`、`detail={"reason": unprobed_reason}` |
| 联邦聚合项（`all`） | `PluginIndex` 已启用条目，`dm.id == "all"`（显式 `"probe": null`） | 所有子探测完成后调用 `_aggregate_all_route_row`，聚合当前已启用且 `dm.include_in_all is True` 的条目结果 |
| 内置 `dalton_macro`（`fred`、`treasury`） | `PluginIndex` 已启用条目，`dm.probe.target == "dalton_macro"` | 按已知内置操作白名单（`get_fred_series`、`get_treasury_data`）在线程中调用 `plugins.dalton_macro.dalton_macro_mcp_server` 对应函数；将 `stdio_source="dalton_macro"` 直接传入 `_run_single_probe` 记入 `public_stdio_metrics` 的 `probes.dalton_macro` 桶 |
| 内置 `dalton_sec`（Section 2 `sec` 与 Section 1 `sec_filings`） | `sec` 来自 `PluginIndex`（`dm.probe.target == "dalton_sec"`）；`sec_filings` 来自 `health.py` 直接工具调度 | **单一探测实现、双 `source_id` 与原有指标桶**：`sec` 与 `sec_filings` 共用同一个可调用对象 `probe_sec_filings`（外部传入 `sec_filings_prober` 时两者均调用该注入对象，未传时默认 `default_sec_filings_probe`，不写任何检测测试替身的分支）；两者均把 `stdio_source="dalton_sec"` 直接传入 `_run_single_probe`，保持 `probes.dalton_sec` 计数口径不变 |
| 平台其他直接工具与 36h 数据库巡检 | `web_search`、`x_search`、`market_quotes`、`conversation_search`、`data_tasks` | 保持 `health.py` 现有直接 Python 函数与注入参数调度（`web_search_prober`、`x_search_prober`、`market_quote_prober`、`conversation_prober`、`check_data_task_runs_health`），不在 `sources.yaml` 新增分发表 |

同时，`health.py` 中导出的辅助函数 `resolve_route_probe_target`、`build_route_probe_spec`（由 `src/dalton/data_map/__init__.py:28` 与 `scripts/dalton/data_source_health.py:22` 重导出）及 `resolve_research_host_probe_call` 全部改为直接查询 `PluginIndex.get_data_map_entry(route_id)` 的十几行无分支纯函数，既彻底清除供应商名，又保持 CLI 与外部导入契约不断裂。

### 4.2 扩窗重试、通用响应校验与 `_aggregate_all_route_row`

1. **初始窗口与缺日期扩窗解耦**：
   - 初始请求：凡 `dm.probe.window_days` 为正整数的条目（含 `alphaengine`=30、`guidepoint`=30、`sales-notes`=30、`cn-hk`=30、`fred`=30、`treasury`=30、`transcript`=120），首次探测按 `today - timedelta(days=dm.probe.window_days)` 至 `today`（美东日期 `_probe_today()`）生成 `start` / `end`。
   - 缺日期扩窗重试：**仅当 `dm.probe.expand_when_undated is True`（仅 `alphaengine`、`guidepoint`、`transcript`、`sales-notes` 4 条）**且首次调用未超时但 `extract_latest_date(res) is None` 时，才用 `PROBE_WINDOW_DAYS_EXPANDED = 365` 重试一次；若扩窗后提取到日期，结果 `detail` 记录 `window_days: 365`。`cn-hk`、`fred`、`treasury` 的 `expand_when_undated` 为 `False`，绝不触发 365 天二次请求。
2. **通用状态、非空与陈旧度提取**：
   - 通用失效状态：若返回 `Mapping` 的 `status`（小写）属于 `("source_missing", "invalid_source", "unavailable", "no_data")`（不含 `"empty"`，因 `dalton_macro.get_treasury_data` 在窗口无新记录时合法返回 `"status": "empty"`，见 `plugins/dalton_macro/dalton_macro_mcp_server.py:624`，而 `bbg.py:259-269` 只返回上述四类失效状态），取首条 `warnings` 或 `status` 抛出 `RuntimeError`。
   - 通用非空校验：当 `dm.probe.require_non_empty is True` 时调用 §2.3 的 `_payload_has_records(res)`，为空则抛出 `RuntimeError("空结果")`。
   - 通用日期与陈旧度提取：核心继续严格排除通用响应信封级的 `"as_of"` / `"fetched_at"` / `"retrieved_at"`（`bbg` 由生产者直接返回标准 `"latest_date"`）；第三方非声明外挂插件（`not decl.is_builtin and not decl.capability_declared`）原样保留 `extra_keys=("publish_date",)` 提取语义并由单测验证；若响应含 `stale is True`、`stale_days` 或非空 `warnings` 列表，原样透传进探测结果 `detail`。
3. **`_aggregate_all_route_row` 在未挂载外挂时的聚合差异（获批差异 #3）**：
   - 切换前 `base_all_sources` 硬编码了 `company-wiki`、`sales-notes`、`tmtb`、`funda-ai`、`alphaengine`、`guidepoint`；在不挂外挂目录但能力全开的配置（B3）下，未挂载的 5 个商业源会被记入 `all` 聚合行的 `detail.missing_sources`。
   - 切换后 `_aggregate_all_route_row` 仅聚合当前 `PluginIndex` 中已启用且 `dm.include_in_all is True` 的源（B3 下仅 `company-wiki`），不再把未挂载插件记入 `missing_sources`；在基线中单独标注并锁定该修正。

### 4.3 未挂载插件与 Core 形态 `catalog_routes` 行为说明

1. **未挂载外挂插件时**：`PluginIndex` 仅加载 `plugins/` 下 7 个内置包，商业连接器不在索引中，`health.py` 不调度任何商业探测，亦不产生假告警；Core 形态下仅当 `research_host_caller is not None` 或 `get_dalton_research_host_base_url()` 非空时探测 `target == "research_host"` 条目（保持离线 Core 环境不误报连接失败）。
2. **Core 形态 `_execute_probes` 的 `catalog_routes` 返回值（获批差异 #4）**：
   - 现状（`health.py:922, 936`）：Everflow 分支返回 `catalog_routes = None`，而 Core 分支写死了 `catalog_routes = []`。当 `run_all_health_checks(persist=True)` 调用 `refresh_daily_data_map(catalog_routes=catalog_routes)` 时，`catalog_routes=[]` 会走 `builder.py:397` 的 `catalog_routes is not None` 分支，导致内置的 `all` 与 `company-wiki` 被洗掉，Core 缓存地图丢失 Section 2。
   - 切换后：Step 1 基线如实记录切换前 Core 返回 `catalog_routes=[]` 的现状；Step 5 切换 `health.py` 时，Core 与 Everflow 统一返回 `catalog_routes = None`，修复 Core 每日缓存地图丢失 `company-wiki` 的问题，并在基线切换说明中显式标注。

---

## 5. 基线截取与逐字节对比方案（第 1 步只做基线）

第 1 步**不修改任何生产代码或插件声明**，仅新增 `tests/unit/dalton/test_m9_data_map_baseline.py`、`tests/unit/dalton/conftest.py`（注册 `--update-m9-data-map-baseline`）及两份规范化 JSON 基线夹具。

### 5.1 最小环境白名单与确定性隔离

每次截取前执行严格的进程内环境与缓存重置（对齐 `tests/unit/dalton/test_everflow_profile_parity.py:50-66` 隔离标准）：
1. **环境变量清理与白名单固定**：
   - 清空所有 `DALTON_*`、`APP_ENV`、`SEARCH_API`、`XAI_API_KEY`，以及 `src/tools/web/manifest.py` 与 `src/dalton/web_search_spec.py` 中注册的全部网页搜索供应商 `env_key`（防止宿主机开发密钥导致 `resolve_web_search_provider_for_agent()` 在不同机器上决定是否调度 `web_search` 探测）；
   - 显式固定 `DALTON_HOST_PLATFORM="linux"`（以及专门覆盖 `"macos"` 的能力用例）、`DALTON_TIMEZONE="Asia/Shanghai"`、`HOME` 与 `TMPDIR` 指向每个用例独立的空临时目录，禁用 `.env` 自动加载；
   - 显式固定 `src.config.tool_settings` 的 `search_api`（给单一定向虚拟搜索适配器配虚拟密钥以稳定覆盖 `web_search` 探测）与 `x_search.enabled`；
   - 每次切换配置后依次调用 `clear_plugin_index_cache()`、`clear_config_cache()`、`get_dalton_config.cache_clear()`、`web_manifest._load_base_web_providers.cache_clear()`。
2. **时间与 I/O 边界截获**：
   - 固定 `health._probe_today() -> date(2026, 11, 20)`、`builder.today_cache_date() -> date(2026, 11, 20)`；
   - 在 I/O 边界全部使用 `unittest.mock.create_autospec` 替身（`default_call_research_host_connector`、`default_web_search_probe`、`default_x_search_probe`、`default_market_quote_probe`、`default_sec_filings_probe`、`default_conversation_probe`、`check_data_task_runs_health`、`db_data_map` 读写接口及 `DALTON_PUBLIC_STDIO_METRICS_FILE` 临时文件），截获所有外发请求参数并彻底阻断真实网络与数据库连接。

### 5.2 双配置矩阵与覆盖场景

| 夹具文件 | 配置组 | 场景明细 |
|---|---|---|
| `tests/unit/dalton/snapshots/m9_data_map_baseline_with_extras.json` | **组 A：挂载外挂插件**（`DALTON_EXTRA_PLUGINS_DIR` 指向 `scripts/dalton/research_runtime/extra_plugins`；若目录不存在则 `pytest.skip`） | **A1** Everflow 全开（`APP_ENV="dalton"`, `DALTON_RESEARCH_HOST_URL="http://127.0.0.1:8951"`, `DALTON_DISCORD_HISTORY_MCP_URL="http://127.0.0.1:8952/mcp"`，`wechat-mp` 分别测开/关）；<br>**A2** Core 默认 + 挂载外挂目录（`APP_ENV="core"`，验证外挂默认不启用且不泄漏）；<br>**A3** Everflow 外部成员过滤与部分能力组合（`team_memory_enabled=False`, `x_search_enabled=False`, `excluded_sources={"alphaengine", "funda-ai", "community", "office"}` —— **显式排除 `alt_data` 三个候选中的 `alphaengine` 与 `funda-ai`，验证 `alt_data` 说明动态收窄为仅剩 `guidepoint`**） |
| `tests/unit/dalton/snapshots/m9_data_map_baseline_without_extras.json` | **组 B：不挂外挂插件**（`DALTON_EXTRA_PLUGINS_DIR` 指向空目录，模拟独立核心安装） | **B1** Core 默认（`APP_ENV="core"`）；<br>**B2** Core 关闭 `company_wiki`（`DALTON_CAP_COMPANY_WIKI="false"`，验证孤儿 `all` 消失与空 Section 2 退化）；<br>**B3** Everflow 形态但未挂载外挂目录（`APP_ENV="dalton"`, `DALTON_RESEARCH_HOST_URL="http://127.0.0.1:8951"`，验证 `all` 自动收窄为仅内置源且体检不崩） |

每个场景统一从现有公开入口截取并序列化三部分内容：
1. **地图渲染快照**：
   - 先用 `render_data_map_markdown(..., max_tokens=10000)` 锁定**未裁剪完整路由全集与原始括号规则**；
   - 再锁默认预算 `max_tokens=1500` 及紧缩预算 `max_tokens=1200` / `900` 的渐进裁剪结果；
   - 同时覆盖 `catalog_routes=None`、`catalog_routes=[]`、传入含 `discord-history` 与未知动态路由的 `catalog_routes=[...]`，以及通过 `get_or_build_data_map_markdown` 回放带内容的数据库缓存行（校验 `team_memory_enabled`、`x_search_enabled`、`excluded_sources` 二次过滤）。
2. **体检外发请求与执行结果快照**：
   - 通过 `run_all_health_checks(persist=False, ...)` 真实驱动 `_execute_probes`，用 `create_autospec` 替身覆盖 6 类响应：**① 正常带日期响应**、**② 首次无日期触发 365 天扩窗重试并采纳新窗口日期**（同时验证 `cn-hk`/`fred`/`treasury` 无日期时不扩窗）、**③ 超时异常（不触发扩窗）**、**④ `ok=True` 但数据为空包**（验证 `xueqiu`/`employee`/`x-timeline` 带合成 `_sources` 的空包判为 `unavailable` + `error_type="空结果"`，而普通路由保持 `available`）、**⑤ BBG 陈旧包**（`status="ok", stale=True, stale_days=9, warnings=[...]` -> `status="available"` 且 `detail` 保留 `stale`/`stale_days`/`warnings`）、**⑥ BBG 失效包**（`status="source_missing"` -> `status="unavailable"`）；
   - 将返回的 `results`（将非确定性的 `latency_ms > 0` 归一化为 `1`，`unprobed` 保持 `0`）按 `source_id` 排序，比对 `source_id`、`category`、`status`、`latest_date`、`error_type`、`detail`，并记录 `_execute_probes` 返回的 `catalog_routes` / `handoff_routes`；
   - 同时断言 `DALTON_PUBLIC_STDIO_METRICS_FILE` 中 `probes.dalton_sec`（`sec` + `sec_filings` 共 2 次）与 `probes.dalton_macro`（`fred` + `treasury` 共 2 次）写入 `probes` 桶，且 `sources` 桶为 0。

### 5.3 获批的预期差异清单（4 处设计时确定 + 2 处实施时确认；其余全量逐字节零差异）

1. **地图差异 #1（Step 3 生效）**：`all` 路由 `rules` 与 `description` 统一按可见已启用 `include_in_all` 条目的 `title` 生成（Everflow 默认下说明由 `"四库+卖方/专家联搜，不确定资料在哪时初筛。"` 变为 `"卖方研报/专家访谈/公司资料库/销售邮件/TMT总结/FUNDA AI联搜，不确定资料在哪时初筛。"`；无 `x_search` 静态回退下 `cn-hk` 行同步进入括号剥离）。
2. **地图差异 #2（Step 3 生效）**：`institutional_13f_flow` 说明统一为核心通用文案 `"未接通(期权链用get_options_chain)。"`。
2a. **地图差异 #2a（Step 3 生效，实施时确认）**：显式传入的 `catalog_routes` 含 `discord-history` 时，该行说明由 `"未写说明"` 改为 `plugins/dalton_discord_history/plugin.json` 声明的说明（`listed: false` 只影响无目录列表时的默认展示）。
2b. **地图差异 #2b（Step 3 生效，实施时确认）**：Everflow 形态未挂载外挂目录（B3）时，`alt_data` 由写死的 `"仅从alphaengine/funda-ai/guidepoint查二手引述"` 改为按 `alt_data_secondary` 实际启用情况渲染（无启用二级源时为 `"未接直连，切勿以为已核查。"`）。生产挂载外挂目录，文案不变。
2c. **紧缩预算的尾部截断位置随 #1 移动（Step 3 生效，实施时确认）**：只在测试用的 1200 / 900 预算下，`all` 说明变长使 Section 2 尾部截断多删一行（A1 的 `employee`、开启微信时 900 档的 `estimates`）。生产默认 1500 预算下路由集合不变。
3. **体检差异 #3（Step 5 生效）**：B3（不挂外挂目录）下 `all` 聚合行的 `detail.missing_sources` 不再列出未挂载的 5 个商业子源。
4. **体检差异 #4（Step 5 生效）**：Core 形态 `_execute_probes` 返回的 `catalog_routes` 由 `[]` 修正为 `None`。
4a. **体检差异 #4a（Step 5 生效，实施时确认）**：删除 `sources.yaml` 的 `handoff_filtered_routes` 后，体检返回的 `handoff_routes` 由 5 项变为 `[]`。这 5 个路由 id 没有任何插件声明，原本的排除不起作用，地图渲染与 Everflow 快照逐字节不变。
4b. **体检差异 #4b（Step 5 生效，实施时确认）**：Core 形态开启 `company-wiki` 时，体检按插件声明统一遍历后多出 `all` 聚合行（`checked_count` 4 → 5），与 Core 地图本来就渲染的 `all` 路由对应；关闭 `company-wiki` 时没有这一行。
4c. **体检行为 #4c（Step 5 生效，实施时确认，基线夹具不覆盖）**：社区 `xueqiu`、`employee` 成功但零条记录（只有研究宿主附带的合成 `_sources`）时由 `available` 改判 `unavailable`（原因「空结果」），与 `x-timeline` 一致；日期提取允许 `YYYY-MM-DDTHH:MM:SSZ` 这类紧跟时间的日期（`employee` 的 Blind 时间戳因此能取到日期）；陈旧度与告警按 §2 透传到 `detail`（`market-regime`、`alphaengine`、`transcript`、`sales-notes`、`treasury` 等可能多出 `stale` / `warnings`，状态不变）。

> 地图差异 #1、#2 在 Step 3 同步更新 `m9_data_map_baseline_*.json` 与 `tests/unit/dalton/snapshots/everflow/` 快照；体检差异 #3、#4 在 Step 5 同步更新 `m9_data_map_baseline_*.json`，`git diff` 逐行核验仅此 4 处变化。

---

## 6. 分离原则与上游钩子合规性

1. **上游文件钩子只减不增（1–3 行调用，标记仅置代码注释行）**：
   - `src/harness/agent/prompts/release.py`：现有 25 行 `DALTON-HOOK(prompt-release-sources)` 收敛为 1 行导入 + 1 行 `*dalton_prompt_release_sources(bundle_folders()),  # DALTON-HOOK(prompt-release-sources)`，返回值仍为 `list[Path]`。
   - `src/harness/agent/middleware/provenance/middleware.py`：
     - 后台命令 `_emit_commands`（`:519-537`）：将 16 行循环收敛为 `declared = expand_declared_sources_for_trace_batch(sources)  # DALTON-HOOK(provenance-declared)`，配合下一行原有的 `await self._emit([*sources, *declared], command_id)`，**严格保留后台命令「全部原始/中继记录在前、全部展开声明记录在后」的发出顺序**；
     - 实时 `ExecuteCode` / `Bash` `_extract_execute_code`（`:925-938`）：将内层 10 行拆解收敛为 `yield from expand_declared_sources_for_trace_entry(source)  # DALTON-HOOK(provenance-declared)`，**严格保留实时工具「每条原始记录后紧跟其展开记录」的逐条交错顺序**；
     - 辅助函数均放在 `src/dalton/provenance/declared_sources.py`，返回 `list[ProvenanceSource]`，与上游类型完全一致；当插件被停用后重放历史 trace 时，`enabled_trusted_provenance_servers()` 返回不含该服务的集合，只保留上游原始调用记录而不再展开其 `_sources`（失败闭合）。
   - `src/harness/agent/subagents/compiler.py` 本批不动（另立独立小项收缩）。
   - 全部钩子标记均在 Python `#` 注释行，不进入任何 SQL、提示词或 JSON 字符串字面量（清单 #30）；`./scripts/dalton/check_hooks.sh --strict --audit` 退出码为 0 且 `UNHOOKED_EDIT` 计数不增加（清单 #24）。
2. **形态与能力唯一入口**：形态仅调用 `src.dalton.profile.is_core_profile` / `resolve_profile`，能力仅调用 `src.dalton.capabilities`（清单 #20）。
3. **容器挂载核查（清单 #28）**：
   - 经全仓扫描 `plugins/dalton_data/` 与 `src/dalton/data_jobs/`，数据任务容器内脚本不导入 `src.dalton.data_map`、`plugin_loader` 或 `declared_sources`，且本批不在 `plugins/` 下新建任何文件，无需改动 `src/dalton/data_jobs/container_runner.py:128-137` 的 `docker_binds`；
   - 后端容器在 `scripts/dalton/Dockerfile.dalton:176-184` 构建时拷入 `src/`、`scripts/`、`plugins/` 并校验 `.build_files.sha256`（`:199-209`），同时在 `docker-compose.yml:143, 146` 挂载 `./plugins:/app/plugins` 与 `./scripts:/app/scripts`（覆盖外挂目录 `scripts/dalton/research_runtime/extra_plugins`）。

---

## 7. 拆步实施计划（每步 ≤ 1 小时、手改文件 ≤ 10 个、每步独立全绿）

按全仓实际受影响的测试文件重新核算后，共拆为 **6 个独立可合并的小步**（第 1 步只做基线；第 2 步来源标注与发布摘要；第 3 步数据地图生成；第 4–6 步体检切换、当天删除 `sources.yaml` 旧目录并开启发布门禁），每步手改源码/声明/测试文件均严格 **≤ 10 个**，字段随首个使用它的步骤上线，受影响的断言、豁免和测试均在同一步同步更新。

> **测试执行约定**：沙箱内禁网且不支持 `pytest-xdist` 本地套接字，沙箱内执行 `ruff`、`check_hooks.sh`、`check_core_release_package.py` 与 `-n 0` 单进程验证；lead 在沙箱外前台直接运行 `-n 2` 定向 `pytest`（**不接 `| tail`**，确保非零退出码原样暴露）。

### 第 1 步：截取双配置数据地图与体检基线（4 个文件，零生产代码改动）
- **改动文件（4 个）**：
  1. `tests/unit/dalton/conftest.py`（注册 `--update-m9-data-map-baseline` 选项）
  2. `tests/unit/dalton/test_m9_data_map_baseline.py`（按 §5 实现最小环境白名单、`create_autospec` I/O 截获、地图未裁剪全集与裁剪结果、缓存回放、6 类体检响应与公共 stdio 指标桶断言）
  3. `tests/unit/dalton/snapshots/m9_data_map_baseline_with_extras.json`
  4. `tests/unit/dalton/snapshots/m9_data_map_baseline_without_extras.json`
- **沙箱内验收命令**：
  - `.venv/bin/ruff check --select F821,F841,F811,F401 tests/unit/dalton/test_m9_data_map_baseline.py tests/unit/dalton/conftest.py`
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 0 tests/unit/dalton/test_m9_data_map_baseline.py`
- **Lead 沙箱外验收命令**：
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/unit/dalton/test_m9_data_map_baseline.py`

### 第 2 步：来源标注改读插件声明、收缩 provenance 钩子与补齐发布摘要外挂清单（10 个文件）
- **改动文件（10 个）**：
  1. `src/dalton/plugin_loader.py`（新增 `dalton_prompt_release_sources`）
  2. `src/harness/agent/prompts/release.py`（`DALTON-HOOK(prompt-release-sources)` 收敛为 2 行调用，上游不加新行）
  3. `src/dalton/capabilities.py`（新增 `enabled_trusted_provenance_servers`，统一内置与外挂信任归属与启用态校验）
  4. `src/dalton/provenance/declared_sources.py`（删除 `_ALLOWED_SERVERS`，改调 `enabled_trusted_provenance_servers`；新增 `expand_declared_sources_for_trace_entry` / `expand_declared_sources_for_trace_batch`）
  5. `src/harness/agent/middleware/provenance/middleware.py`（`:519-537` 与 `:925-938` 两处钩子收缩，保留批量与交错顺序）
  6. `tests/unit/dalton/test_declared_sources.py`（旧 `"researchdata"` 用例切至内置服务，补批量/交错顺序及插件停用后重放 trace 不展开 `_sources` 的测试）
  7. `tests/unit/dalton/test_prompt_release_sources.py`（补外挂目录 `plugin.json` / `mcp.json` 变更触发 `source_digest()` 更新测试）
  8. `tests/unit/dalton/test_m8_m9_declaration_parity.py`（`:62, 215` 移除对已删除 `_ALLOWED_SERVERS` 的导入，改测 `enabled_trusted_provenance_servers`）
  9. `tests/unit/dalton/test_bbg_connector.py`（`:240` provenance 用例显式注入外挂目录与研究宿主地址环境）
  10. `tests/unit/dalton/test_researchdata_connectors_b3.py`（`:1265` provenance 用例显式注入研究宿主地址环境）
- **沙箱内验收命令**：
  - `.venv/bin/ruff check --select F821,F841,F811,F401 src/dalton/plugin_loader.py src/dalton/capabilities.py src/dalton/provenance src/harness/agent/prompts/release.py src/harness/agent/middleware/provenance/middleware.py`
  - `./scripts/dalton/check_hooks.sh --strict --audit`（确认退出码为 0，且输出中 `UNHOOKED_EDIT` 行数不高于主分支）
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 0 tests/unit/dalton/test_declared_sources.py tests/unit/dalton/test_prompt_release_sources.py`
- **Lead 沙箱外验收命令**：
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/unit/dalton/test_declared_sources.py tests/unit/dalton/test_prompt_release_sources.py tests/unit/dalton/test_m8_m9_declaration_parity.py tests/unit/dalton/test_bbg_connector.py tests/unit/dalton/test_researchdata_connectors_b3.py tests/unit/dalton/test_m9_data_map_baseline.py tests/unit/harness/agent/middleware/test_prompt_due.py`

### 第 3 步：数据地图生成器切读 `PluginIndex`（`listed` / `alt_data_secondary` / 显式 `probe: null`）（10 个手改文件 + 自动刷新快照）
- **改动文件（10 个源码/声明/测试文件；另由 `--update-m9-data-map-baseline` 与 `--update-everflow-snapshots` 自动刷新获批差异 #1、#2 对应的 2 份基线 JSON 与 12 份 Everflow 地图/提示词 `.md` 快照）**：
  1. `src/dalton/plugin_loader.py`（`PluginDataMapEntry` 新增 `listed`、`alt_data_secondary`；`_parse_data_map_probe` 区分显式 `"probe": null` 与省略）
  2. `plugins/dalton_research_all/plugin.json`（新增 `all` 的 `data_map` 条目且 `"probe": null`）
  3. `plugins/dalton_discord_history/plugin.json`（补 `"listed": false`）
  4. `scripts/dalton/research_runtime/extra_plugins/dalton-alphaengine/plugin.json`（`alphaengine` 补 `"alt_data_secondary": true`）
  5. `scripts/dalton/research_runtime/extra_plugins/dalton-funda-ai/plugin.json`（`funda-ai` 补 `"alt_data_secondary": true`）
  6. `scripts/dalton/research_runtime/extra_plugins/dalton-guidepoint/plugin.json`（`guidepoint` 补 `"alt_data_secondary": true`）
  7. `src/dalton/data_map/builder.py`（切读 `PluginIndex`，删除 `_ROUTE_ID_TO_SOURCE_ID`、`route_entry_map`、`"四库"` 分支；`all` 按可见已启用条目的 `title` 统一合成；`alt_data` 按 `alt_data_secondary` 动态渲染）
  8. `src/dalton/data_map/sources.yaml`（清理 `unavailable_sources` 中的供应商名与 `13F` 分支；暂留 `catalog_routes` 供第 5 步切换前的 `health.py` 读取）
  9. `tests/unit/dalton/test_m8_m9_declaration_parity.py`（适配 `all` 进入 `PluginIndex`，移除对 `builder._ROUTE_ID_TO_SOURCE_ID` 与 `sources.yaml["catalog_routes"]` 的直接读取）
  10. `tests/unit/dalton/test_extra_research_plugin_mounts.py`（`:633, 648` 适配 `all` 的 `rules` 按 `title` 合成）
- **沙箱内验收命令**：
  - `.venv/bin/ruff check --select F821,F841,F811,F401 src/dalton/plugin_loader.py src/dalton/data_map/builder.py`
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 0 tests/unit/dalton/test_m9_data_map_baseline.py`
- **Lead 沙箱外验收命令**：
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/unit/dalton/test_m9_data_map_baseline.py tests/unit/dalton/test_m8_m9_declaration_parity.py tests/unit/dalton/test_extra_research_plugin_mounts.py tests/unit/dalton/test_data_map.py tests/unit/dalton/test_b3_skills_data_map_prompts_migration.py tests/unit/dalton/test_everflow_profile_parity.py`

### 第 4 步：BBG 标准日期字段、指纹同步、旧前缀清理与目录测试断言收口（9 个文件）
- **改动文件（9 个）**：
  1. `scripts/dalton/research_runtime/host_connectors/bbg.py`（`:271` `_list_series_sync` 新增 `"latest_date": snap["as_of"]`，保留 `as_of`）
  2. `src/dalton/capabilities.py`（`_serialize_plugin_declarations_for_fingerprint` 的 `data_map` 每项纳入 `listed`、`alt_data_secondary`）
  3. `src/dalton/public_stdio_metrics.py`（`:21, 395` 删除零调用的 `PUBLIC_STDIO_SOURCE_BY_PROBE_ID`）
  4. `src/dalton/data_map/builder.py`（`:729` 删除 `or health_lookup.get(f"researchdata:{rid}")` 旧前缀读回退）
  5. `tests/unit/dalton/_everflow_parity_capture.py`（`:126-129` `_FIXED_HEALTH_MAP` 改为裸键 `"alphaengine"`、`"guidepoint"`、`"sec"`，渲染快照逐字节不变）
  6. `tests/unit/dalton/test_bbg_connector.py`（断言 `list_series` 返回 `"latest_date"`）
  7. `tests/unit/dalton/test_market_regime.py`（`:328-336` 原读 `sources.yaml["catalog_routes"]` 改为断言 `PluginIndex.get_data_map_entry("market-regime")`）
  8. `tests/unit/dalton/test_b3_skills_data_map_prompts_migration.py`（`:686-700` `sources.yaml` 仅校验保留段，路由能力改校验 `PluginIndex`；`:880` `recent_health` 改为裸 `"alphaengine"`）
  9. `tests/unit/dalton/test_researchdata_connectors_b4_step2.py`（`:136-148` 原读 `sources.yaml["catalog_routes"]` 改为校验 `PluginIndex`）
- **沙箱内验收命令**：
  - `.venv/bin/ruff check --select F821,F841,F811,F401 scripts/dalton/research_runtime/host_connectors/bbg.py src/dalton/database/data_map.py src/dalton/public_stdio_metrics.py src/dalton/data_map/builder.py`
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 0 tests/unit/dalton/test_bbg_connector.py`
- **Lead 沙箱外验收命令**：
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/unit/dalton/test_bbg_connector.py tests/unit/dalton/test_market_regime.py tests/unit/dalton/test_b3_skills_data_map_prompts_migration.py tests/unit/dalton/test_researchdata_connectors_b4_step2.py tests/unit/dalton/test_everflow_profile_parity.py tests/unit/dalton/test_m9_data_map_baseline.py`

### 第 5 步（与第 4、6 步同日合入）：体检切读插件声明并当天删除 `sources.yaml` 旧目录（9 个手改文件 + 基线快照刷新）
- **改动文件（9 个源码/声明/测试文件；另由 `--update-m9-data-map-baseline` 更新获批差异 #3、#4 对应的基线 JSON）**：
  1. `src/dalton/plugin_loader.py`（`DataMapProbeSpec` 新增 `require_non_empty`、`expand_when_undated`；收窄 `probe.target` 非致命校验；省略 `probe` 时按 `probe_operation` 合成默认参数）
  2. `scripts/dalton/research_runtime/extra_plugins/dalton-community/plugin.json`（`xueqiu`、`employee`、`x-timeline` 补 `"require_non_empty": true`）
  3. `scripts/dalton/research_runtime/extra_plugins/dalton-alphaengine/plugin.json`（`alphaengine`、`transcript` 补 `"expand_when_undated": true`）
  4. `scripts/dalton/research_runtime/extra_plugins/dalton-guidepoint/plugin.json`（`guidepoint` 补 `"expand_when_undated": true`）
  5. `scripts/dalton/research_runtime/extra_plugins/dalton-sales-notes/plugin.json`（`sales-notes` 补 `"expand_when_undated": true`）
  6. `src/dalton/data_map/health.py`（全面改读 `PluginIndex` `dm.probe`；删除供应商分支、旧常量集与 `_PUBLIC_STDIO_SOURCE_BY_PROBE_ID`；清理 `:88, 176, 270, 1278` 专有词注释/文档字符串；`sec` 与 `sec_filings` 共用 `sec_filings_prober`；`probe.target` 直接传入 `_run_single_probe`；保留第三方外挂 `publish_date` 提取；Core 统一返回 `catalog_routes=None`）
  7. `src/dalton/data_map/sources.yaml`（当天删除 `catalog_routes` 与 `handoff_filtered_routes`，仅留 `direct_tools` 与无供应商名的 `unavailable_sources`）
  8. `tests/unit/dalton/test_data_map_health.py`（移除 `load_sources_spec` mock 与已删常量引用，新增 `probe.target` 非致命降级、社区合成 `_sources` 空包、`expand_when_undated` 单测）
  9. `tests/unit/dalton/test_data_map.py`（移除 3 处 `health_mod.load_sources_spec` mock 与 `handoff_filtered_routes` 旧断言）
- **沙箱内验收命令**：
  - `.venv/bin/ruff check --select F821,F841,F811,F401 src/dalton/plugin_loader.py src/dalton/data_map`
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 0 tests/unit/dalton/test_m9_data_map_baseline.py tests/unit/dalton/test_data_map_health.py`
- **Lead 沙箱外验收命令**：
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/unit/dalton/test_m9_data_map_baseline.py tests/unit/dalton/test_data_map.py tests/unit/dalton/test_data_map_health.py tests/unit/dalton/test_m8_m9_declaration_parity.py tests/unit/dalton/test_extra_research_plugin_mounts.py tests/unit/dalton/test_no_legacy_researchdata_6_routes.py tests/unit/dalton/test_everflow_profile_parity.py`

### 第 6 步（与第 5 步同日紧随合入）：开启核心包专有词发布门禁并清空旧路由扫描豁免（2 个文件）
- **改动文件（2 个）**：
  1. `scripts/dalton/ops/check_core_release_package.py`（`PUBLIC_MIGRATED_SOURCE_DIRS` 新增 `"src/dalton/data_map"` 与 `"src/dalton/provenance"`）
  2. `tests/unit/dalton/test_no_legacy_researchdata_6_routes.py`（`:89-99` 清空 `_PRE_CUTOVER_COMPAT_ALLOWLIST` 中针对 `src/dalton/data_map/health.py` 的 `"dict:guidepoint"` 豁免）
- **沙箱内验收命令**：
  - `.venv/bin/ruff check --select F821,F841,F811,F401 scripts/dalton/ops/check_core_release_package.py tests/unit/dalton/test_no_legacy_researchdata_6_routes.py`
  - `.venv/bin/python scripts/dalton/ops/check_core_release_package.py`
  - `./scripts/dalton/check_hooks.sh --strict --audit`
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 0 tests/unit/dalton/test_no_legacy_researchdata_6_routes.py`
- **Lead 沙箱外验收命令**：
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/unit/dalton/test_no_legacy_researchdata_6_routes.py tests/unit/dalton/test_core_capabilities_gate.py tests/unit/dalton/test_m9_data_map_baseline.py`

---

## 8. 对 Everflow 生产的影响、上线验收与回退方式

### 8.1 实际缓存、启动回填与每日体检行为

1. **数据库无新迁移**：`dalton_data_source_health` 与 `dalton_data_map_scoped_cache` 表结构及 `source_id` 主键完全不变。
2. **指纹变化后的冷缓存窗口与启动回填**：
   - 本批向 `_plugin_data_map_fingerprint_items` 加入 `listed`、`alt_data_secondary` 并在 `dalton_research_all` 补入 `all` 条目后，`data_map_cache_fingerprint()`（`src/dalton/database/data_map.py:71-82`）会生成新指纹。
   - **回填完成前的冷缓存窗口**：后端进程刚重启、后台 `run_startup_health_check_once`（`src/dalton/data_map/health.py:1600-1715`）尚未写完新指纹缓存行前，并发到达的用户回合读 `get_cached_data_map` 未命中，自动降级为 `render_static_data_map_markdown`（所有来源临时显示 `未体检`，且对话归档行显示 `归档统计：未统计…`，无卡片数量与 Top10）。
   - **存在 24 小时内健康行时的免重探回填**：`_has_recent_source_health_within_24h()`（`health.py:1497-1514, 1689`）只需 `dalton_data_source_health` 任一行 `checked_at` 在 24 小时内即触发回填分支。此时 `_load_saved_route_metadata()` 调用 `get_latest_cached_route_metadata()`（`database/data_map.py:359-429`）**按新指纹查询**，因新指纹尚无历史缓存行会返回 `(None, None)`；随后 `refresh_daily_data_map(catalog_routes=None, handoff_routes=None)` 直接从 `PluginIndex` 完整生成全部已启用路由并合并 `dalton_data_source_health` 现有健康状态与 `dalton_conversation_cards` 归档统计写入新缓存行，不触发外部探测。
   - **无 24 小时内健康行时的完整重探**：若部署前超过 24 小时未跑过体检（且 `dalton-data-health` 未被用户暂停），启动任务自动走 `run_all_health_checks(persist=True)` 完整探测并写库。
3. **每日正式体检调用链与镜像/挂载一致性**：
   - 生产每日定时体检由后端容器内的 `dalton-data-health` 自动化经 `src/dalton/autonomy/preflight.py:1851-1888`（`kind == "data_health"` -> `run_all_health_checks(persist=persist)`）执行。
   - `scripts/dalton/Dockerfile.dalton:176-209` 在构建后端镜像时打包 `src/`、`scripts/`、`plugins/` 并记录 `/app/.build_files.sha256`，运行时与宿主机挂载的 `./plugins`、`./scripts`（含 `DALTON_EXTRA_PLUGINS_DIR` 指向的 `scripts/dalton/research_runtime/extra_plugins`）一致。因此上线前须同时核对后端运行镜像内的内置 `plugins/*/plugin.json` 与实际挂载的外挂插件目录声明版本一致。

### 8.2 上线验收三步法

1. **冷缓存静态渲染核验**：在后端容器内调用 `render_static_data_map_markdown(x_search_enabled=True, team_memory_enabled=True)`，确认 21 条 Everflow 路由完整、仅 `all` 与 `暗池/期权异动流` 两行为预期新文案。
2. **启动回填核验**：后端重启后检查日志出现 `Backfilled today's scoped data map cache from existing health rows without re-probing`，查询 `dalton_data_map_scoped_cache` 当天新指纹行的 `rendered_markdown` 含各源真实 `可用`/`不可用` 状态与 `归档统计：覆盖 ...` 卡片统计。
3. **首次正式每日体检核验**：触发或等待下一次 `dalton-data-health` preflight 执行，核对 `preflight_log` 汇总 `可用 X/Y`、`dalton_data_source_health` 各 `source_id` 的 `checked_at` / `latest_date`（含 `bbg` 的 `latest_date` 与 `cn-hk`/`fred`/`treasury` 无额外 365 天请求）以及 `var/dalton/public_stdio_metrics.json` 的 `probes` 桶递增正常。

### 8.3 生产回退方式

- 本批无 Alembic 数据库迁移，按 `scripts/dalton/ops/prod/deploy_main.sh:1424-1445` 标准回退流程执行：将部署检出 `git reset --keep` 回退至上线前提交 `PRE_FF`，同时将后端镜像标签切回 `rollback-<PRE_FF[:12]>` 并 `docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --force-recreate backend crawler`，**使代码、后端镜像与内置/外挂 `plugin.json` 声明原子还原**。
- 回退后 `data_map_cache_fingerprint()` 恢复为旧指纹：
  - 若回退发生在同一缓存日且上线前当天已生成过旧指纹缓存行，`get_cached_data_map` 直接命中该行；
  - 若跨日或当天无旧指纹缓存行，后端启动时由 `run_startup_health_check_once` 基于共用的 `dalton_data_source_health` 表（保有最后一次写入的裸 `source_id` 健康状态）自动回填旧指纹缓存行，无需人工清表。

---

## 9. 不做清单（避免过度设计）

1. **不做** `all_rule_label`、`all_desc_label`、`all_exclude_note` 字段及核心 `len == 4 -> "四库"` 分支（改用可见已启用 `include_in_all` 条目的 `title` 统一合成）。
2. **不做** `unavailable_note_overrides` 顶层字段（不把内置技能提示跨包塞进腾讯会议外挂插件，`institutional_13f_flow` 直接用核心通用文案）。
3. **不做** `date_keys` 声明字段（`bbg.py` 直接补充标准 `latest_date`，Core 继续排除信封级通用 `as_of`）。
4. **不做** `mcp.json` `args` 脚本路径刮取、Python 模块路径猜测或 `getattr` 动态反射执行 `probe.operation`，也不因单个条目的 `probe` 配置错误禁用整个插件包。
5. **不做**「检测 `sec_filings_prober` 是否为非默认测试替身」的生产代码分支（清单 #17），也不为平台自有直接工具和 `data_tasks` 数据库巡检发明 `core_tool` / `core_db` 操作名与 YAML 分发表。
6. **不做** `public_stdio_metrics.py` 反读 `sources.yaml` 的逻辑（直接由 `health.py` 传入已持有的 `probe.target`）。
7. **不做** 在本批半改 `src/dalton/content_assembly.py` 的工作流契约或顺带改动上游 `src/harness/agent/subagents/compiler.py`（留给各自专职小项）。
