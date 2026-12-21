---
name: "model-usage-cost"
description: "核对本机模型用量、Token 周报、跨来源重复及覆盖缺口，输出可复算的当前 catalog 成本估算。"
---

# model-usage-cost

## 1. 固定窗口并采集

使用本 skill 的 `scripts/run.sh`：

```bash
bash scripts/run.sh summary --days 7 --by-model --json
bash scripts/run.sh summary --windows 1,7,30 --json
bash scripts/run.sh summary --days 7 --as-of 2026-10-10T04:00:00Z --audit-records /absolute/private/records.json --json
bash scripts/run.sh prices --json
bash scripts/run.sh self-test --json
```

以输出的 `from` / `to` 为准，区间为 `[from,to)`。修订旧报告时固定原截止点；重新触发 cron 时按该次执行时点统计。`--top` 只裁剪展示行，totals 保持全量；生成周报用未裁剪 JSON。

读取成功且 `ok:true` 后继续。失败时报告具体来源错误，不生成成功的零用量报告。

## 2. 核查来源与关联

读取 `coverage.inventory`、`issues`、`stats` 和 `unresolved_aggregate_records`，按以下计量规则解释结果：

- Codex：读取 OpenClaw/acpx codex-home 及手动 `~/.codex` 的 rollout。累计计数未变的状态事件不重复入账；保留真实同大小响应、模型切换和计数重置。另读取 `compacted.latest_token_usage_record`，要求 response ID 与 compaction response ID 一致；复制历史按 response ID 去重，与普通 token 事件的重叠单列。dev-loop 的 `review_codex.sh` 带 `--ephemeral` 不写 rollout，改读 `~/.claude/dev-loop/logs/codex_*.log`（及 `~/Projects/*/logs/`）里的 `--json` 事件：`devloop.meta` 给模型，每个 `turn.completed` 按整次运行入账（input 含缓存与缓存写入，output 含 reasoning）；同一 thread 已有 rollout 时以 rollout 为准。只有 `tokens used` 的旧日志不含缓存读取，不进总量，用 `codex_devloop_legacy_*` 披露。
- Claude Code：递归扫描主会话与子代理；按 message ID 去重，单调增长 partial→final 取完整值。Claude gateway 的完成汇总替代其逐响应记录；失败请求保留已完成响应。完整逐响应拆分可用于分档计价。
- OpenClaw：读取 SQLite/WAL、导入归档与旧 trajectory；同时解压 `transcript_events.event_zstd` 以恢复 response ID 关联。Codex thread/turn 与 rollout 对齐后不再累加运行汇总；原生 transport 保留。
- Antigravity：读取会话 DB 的 ModelUsageStats，output 已含 thinking。优先用 `gen_metadata` 中模型名与 enum 的对应关系，保留接入渠道；不要把 Antigravity 渠道下的 Claude 归为 Google。若 `gen_metadata` 与网关仍无法还原 `agy-enum-<编号>`，则查询 `references/agy_enum_names.json`；仍未命中则保持待识别。同一枚举下带 `-b` 后缀的名称归并到基础模型名和价格，次数见 `agy_variant_label_merged`。按会话、请求时间和完整用量与网关对齐。
- Muse：读取 `~/.local/share/muse/sessions/**/session.jsonl` 和 Muse gateway 的完整 `modelCalls`。按 run ID + source record ID 去重，包含主调用、子代理和后台模型；完整模型响应替代 request/trajectory 的上下文投影。各后台模型保留自己的名称和价格。
- Dalton 生产（`dalton-prod`）：调用只读内部接口 `/api/v1/dalton/internal/usage/by-model`（`DALTON_BACKEND_URL`、`INTERNAL_SERVICE_TOKEN`），每个模型返回一条聚合记录（`unit="model-invocation"`，`channel="Dalton 生产（订阅）"`）。Dalton 直连供应商且不经过本机命令行网关，不与本机来源去重。接口不可用或失败时照常输出本机部分并在报告中明确披露失败原因，不计为 0。
- ZCode：只读 `builtin:` 和账号登录 `account:` provider 的数据库与 rollout，主对话、子代理、标题、压缩和工具内部请求按现存 usage 计量；`turn_usage` 不另加。`custom:` provider 可能指向别处已计量的网关，跳过并计入 `zcode_custom_provider_skipped`；这个数明显增长时先查是不是 ZCode 改了 provider 前缀。智谱 bigmodel provider 按同一 Coding Plan 端点的 `zai/<模型小写>` catalog 价估算，其他没有同渠道价格的保持未定价。
- Grok CLI：headless 结果 JSON（`~/.claude/dev-loop/logs/grok_*.json`、`~/Projects/*/logs/grok_*.json`）按整次运行入账，`input_tokens` 只含未缓存部分，output 含 reasoning；catalog 没有该模型时用结果里的 `total_cost_usd_ticks`，`cost_is_partial` 时保持未定价。`~/.grok/logs/unified.jsonl` 的 `shell.turn.inference_done` 是逐次调用：落在同会话某次 headless 运行时段内的被该运行替代，其余（交互会话、没写出结果的运行）单独计入，模型取会话 `chat_history.jsonl` 里 assistant 的 `model_id`。这份日志几小时就轮转，只能靠每分钟采集器入账。

核对每条用量由 fresh、cache_write、cache_read、output 四个不重叠部分构成；output 含 reasoning/thinking。`records`/兼容字段 `calls` 是计量记录数，units 区分 model-response、gateway-request、agent-run、model-invocation，报告统一称“条计量记录”。

## 3. 保留覆盖和价格边界

`coverage.complete` 始终为 false。本机留存无法证明云端所有调用完整。失败/取消未返回 usage、已删除且未入账、非 provider-reported 计量以及未对齐汇总须随周报披露。诊断计数包含相邻对账窗口，不能当作七天内独立失败请求数。

关联到网关后使用完成时间；历史只有请求开始时间的记录保留并以 `request_start_time_records` 单列。跨窗口扫描保留相邻一天证据，只在最终输出按目标时间窗筛选。

价格按来源分层独立匹配（不做跨层合并）：
- **Dalton 生产记录（`dalton-prod`）**：
  1. **参数覆盖层**（`config/overrides/skills/model-usage-cost/references/prices.json`）：管理员按条目维护的覆盖价，命中后优先于应用已记成本、后端价格目录与补充表。
  2. **应用已记成本**：采用内部用量接口按逐次调用汇总返回的原始未舍入金额（`app_cost_usd`，含价格卡为 0 的有效 `$0` 调用）；仅记账标记为查价失败或未定价的调用把 token 经 `app_unpriced_tokens` 记入未定价统计。
  3. **后端价格目录 + 补充表**：优先拉取 `GET /api/v1/dalton/internal/model-pricing`（复用 `DALTON_BACKEND_URL`、`INTERNAL_SERVICE_TOKEN`）并转换为条目格式；`references/prices.json` 作为补充表仅补后端目录中缺少的条目，允许为空。模型名先去掉 `-oauth` 后缀，再尝试去掉思考档位后缀匹配。
  4. **未定价**：仍未命中或命中显式阻断条目时记入 `unpriced_tokens`，保留总用量并单列；若带 `reference_only`，附带「参考价估算」并注明仅供参考。
- **本机来源**：参数覆盖层 → 后端价格目录 + 补充表 → 服务端回报费用 → 未定价。

后端价格规则与降级披露：
- 后端条目优先于补充表；按输入阈值整单分档的卡（输入与输出边界一致）自动转换，双档缓存写入按 1h 档估算，峰谷分时卡按峰价估算并在页脚说明，订阅卡与带引用/估算标记的卡标「估算」。
- 渐进分段、输出独立分档、二维矩阵或未知计价模式的卡片列为未定价，写入 `coverage.issues`（`backend_pricing_unsupported_card`），同时阻断补充表中的同名及带后缀旧价。
- 显式传入 `--prices` 时直接读取指定文件用于历史复算，跳过在线后端价格查询。
- 缺凭据或拉取失败时记录 `dalton_pricing_unavailable` 或 `dalton_pricing_fetch_failed`，保留应用已记成本与有效覆盖，仅用补充表估价；`price_catalog.backend_ok` 为 `false`，周报卡片顶部提示「未能读取后端价格，目录估价取自补充表」，未定价用量单列并标为「因后端价格不可达暂未定价」。

CLI JSON 与统计合计保留原始未舍入金额，舍入只在最终卡片与文本渲染时做；周报页脚按 `price_catalog` 写明后端修订版号、导出时间、补充表条数以及覆盖层 / 应用已记成本命中清单。

新鲜输入已扣除缓存读取与缓存写入，缓存写入单独按价格条目的 `cacheWrite` 费率计价（分档条目未单写 `cacheWrite` 时沿用基础条目的 `cacheWrite`，顶层条目未提供时按 `0.0` 处理）。手动客户端可使用同渠道网关对照价；单响应按输入上下文选择分档计价（支持 `from` / `min_prompt_tokens`），缺拆分的上层汇总按基础档估算。

金额称“当前 catalog 参考成本”，订阅实付以账单为准。缺公开价的 Tokens 保留在总量并单列；不要为补历史价格将退役模型重新加入可选目录。缓存指标称“Prompt 缓存读取占比（按 Token 加权）”，不推断成调用命中率或成本节省率。

## 4. 保护易淘汰证据并复算

状态目录按 `DALTON_USAGE_STATE_DIR` 环境变量 → 指针文件 `~/.config/dalton/usage-state-dir` → 旧目录 `~/.openclaw/usage-accounting` 的顺序解析；账本 `<state_dir>/evidence.sqlite` 权限 0600，只存本机技术计量字段；`dalton-prod` 实时聚合不落本地账本。观察先入账再对账，补采权威来源可替代 fallback；重新扫描不累加历史总数。

```bash
bash scripts/run.sh collect-broker --days 2 --json
bash scripts/run.sh summary --days 7 --no-cache --ledger /absolute/private/staging.sqlite --json
bash scripts/run.sh summary --days 7 --no-ledger --json
```

`collect-broker` 采集 Antigravity 会话及网关、Claude gateway、Muse 原生与网关、Grok CLI 结果与调用日志等易轮转本地证据；由 Dalton `launchd` 服务 `com.dalton.usage-collector` 每分钟调用一次，用 `collector-status.json` 验证周期采集成功。

`--no-cache` 重扫但保留账本；`--no-ledger` 不读写账本/扫描缓存。源数据已轮转时两者可不同，不把差额直接当作重复或漏记。用隔离账本固定时间复算，确认 totals、模型行和证据关联幂等。

## 5. 验证并发布修复

先在 staging 改代码，运行 `self-test`、固定窗口实数复算及账本重复扫描检查；保留 run.sh 自动环境准备、requirements、JSON CLI、错误提示和既有测试。通过 Workshop 发布 support files 与 SKILL.md，再验证生产入口。周报还需验证模型合并、完整四项构成、coverage、价格合计及保存的计量/卡片快照。

用户要求重发时，优先触发既有周报 cron，检查该轮执行结果、保存的 delivery 回执和飞书消息读回；避免再从另一路手动发送相同报告。
