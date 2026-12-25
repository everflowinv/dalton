# 日报拆分与《AI 应用周报》并入设计

## 一、定稿结论

不新建周报，原设计中的「AI 信号周报」全部并入现有 **《AI 应用周报》**，只拆成两张飞书卡片：

- **《AI 新闻日报》（每日 20:00 港时）**：只保留 24 小时要闻（5–8 条），重磅业绩信号当天仍作新闻进日报；开源增星与业绩会汇总不再附在日报里。
- **《AI 应用周报》（每周五 15:00 港时）**：统一承接行业变化、经营层预测追踪、AI 收入贡献榜，以及有数据才展示的折叠输入栏。
- **一条渲染路径**：卡片渲染统一走 `render-card`（底层复用 `plugins/dalton/skills/dalton-conventions/scripts/render_card.py`，Card Schema 2.0，单卡上限 `30,720` B / `200` 元素 / `5` 表，输出 `temp/ai-app-weekly/<friday>-card.json` 支持改稿重渲染）。

## 二、周报卡片与全文顺序

标题与窗口行紧邻（不留空行），由 `render_card.py` 提取副标题；末尾带 `（折叠）` 的标题转为折叠面板。**有数据才显示对应栏；未接入或读不到的来源整栏省略，统一在 `## 口径与来源（折叠）` 合写一行。**

1. **`## 本周变化`**：0–3 条，可为空。选题、深挖、写法按共用写作规范 `writing.md` §7；标题末尾标证据类型（`有人用` / `有人买` / `已进收入`），不标阶段；受益与受损同门槛（直接影响计费单位且收入占比看得见，不写二阶联想）。需要判断市场是否已反映时调用共享 `market_reads.py` 的 `priced-in`。
2. **`## 本周到期的预测及结果`**：无到期与结案预测时可省略。流程先结案（到期与逾期）再汇总再写稿，确认送达后再登记新预测（幂等）。无全池样本时不列基准，只写经营层命中数；股价结果只记录。
3. **`## AI 收入贡献榜`**：原表一与表二合并，仅公司总 AI 收入适用（先过口径变更与上下限可比性检查）：优先 `上年同期同口径 AI 占比 × AI 同比增速`（pp），其次 `AI 净新增收入 ÷ 公司净新增收入`（%，分母为负或过小写「不适用」）。只披露占比无增速的公司列末尾写「占比 X%，未披露增速」。`--only-updated` 按与上期快照的内容差异筛选。原表三仅后台计算（`headline-monetization`），复用既有档位（`accelerating` / `native_accel` / `eroding`）与归因门槛，叠加同期、方向一致的硬证据才上首页。
4. **`## 业绩会 AI 信号（折叠）`**：本期用 `dalton_alphaengine.search_library` 检索汇总窗口内业绩会信号，正负面同等对待；未挂载或限流写进 `## 口径与来源（折叠）` 那一行。
5. **`## FDE 招聘（折叠）`**：仅写变化。
6. **`## 开发者生态（折叠）`**：GitHub、npm/PyPI 下载比值、VS Code、Homebrew，仅写变化。
7. **`## 域名新厂商（折叠）`**：滚动 3 个月，同一不常见厂商新增 ≥ 3 家不同公司进首页候选，2 家放折叠栏，1 家只入库；同公司多域名算一家；常见厂商排除；首次扫描只作基准。
8. **`## Stripe 与 Ramp 高频读数（折叠）`**：调用工作区脚本 `scripts/stripe_index_tracker.py`。
9. **`## 下周催化（折叠）`**：财报、发布会与验证节点。
10. **`## 口径与来源（折叠）`**：证据类型、门槛、A/H 与 AI for Science 只做事件驱动、未接入来源合写一行、对账结果。

## 三、既有信源观察视角（不另加采集）

- **捆绑提价类公司**：AI 产品名是否出现在客户招聘或别家业绩会、定价页与套餐变化、披露口径升降级。
- **消费与广告类公司**：应用榜排名、广告主提到预算转向。

## 四、日报拆分与每日扫描补扫

- **《AI 新闻日报》（`.agents/skills/dalton-ai-finance-daily/`）**：
  - `SKILL.md` 删 `github` 读取与 `github_decisions`；`earnings` 完成入库（重磅业绩进要闻并入 `news_events`），限流写说明后照发。
  - `ai_finance_daily_validate.py` 的 `HEADINGS` 缩为 `("### 今日要闻", "### 来源说明")`，查顺序、禁表与要闻 `<= 8` 条，`decisions_path` 改可选。
  - `references/report.md` 只留标题、`### 今日要闻`、`### 来源说明`；`ai_finance_reports.py` 缩 `HEADINGS`、`save` 免传 `github_decisions`、限流允存纯新闻；`prepare.py` 只跑 `earnings`。
- **每日扫描与限流日补扫**：后台每日扫 24h（近 28 天 476 次检索 / 800 次请求，日均 28 次）。`alphaengine_earnings_ai_scan.py` 捕获异常入 `search_errors`；12-02、12-15、12-18、12-23 等限流日 `stages.earnings` 虽为 `complete`，但 `coverage.search_query_errors == coverage.search_query_count`（13/13 全败）。补扫逻辑在研究宿主侧执行（补扫批次独立存放，不改原批，保 `manifest_sha256`），周报工作区不直接读取宿主内部目录或库文件。

## 五、数据流与插件桥接清单

| 板块 | 来源与频率 | 存储 / 插件 |
|---|---|---|
| 业绩会 AI 信号 | 本期 `dalton_alphaengine.search_library` 检索汇总；每日扫描读入工具待落地 | 未挂载或限流写进 `## 口径与来源（折叠）` |
| 开发者生态 | GitHub、npm/PyPI、VS Code、Homebrew；每周 1 次 | 「开发者生态」插件清洗，存 `state/dev_ecosystem/weekly_snapshots/{YYYY-WW}.json` |
| FDE 招聘 | 多 ATS；每日采集（`T88` / `T89`），周五读周度变化 | 「企业信号」插件（未挂载时省略该栏并在口径栏注明） |
| 域名新厂商 | 域名 DNS / 厂商记录；滚动 3 个月窗口 | 「企业信号」插件（未挂载时省略该栏并在口径栏注明） |
| Stripe / Ramp | 工作区脚本 `scripts/stripe_index_tracker.py`；每周 1 次 | 并入《AI 应用周报》折叠栏 |

**现有代码处置（不重写、不并存两套逻辑）**：

- **直接复用**：`plugins/dalton/skills/dalton-conventions/scripts/{render_card,card_io,market_reads}.py`、`src/dalton/tools/automation_report_tools.py`、`scripts/dalton/ai_finance/` 下 `alphaengine_earnings_ai_scan.py`、`batch_retrieval.py`（加 24h 补扫入口）、`ai_finance_signal_memory.py`（加只读 `--since/--until`）；工作区脚本 `scripts/stripe_index_tracker.py`。
- **搬去插件**：`scripts/dalton/ai_finance/ai_finance_github_{momentum,trending}.py` 迁「开发者生态」插件；`skills/fde-hiring-tracker/` 迁「企业信号」插件（旧 `T9` 已删除）。
- **改薄层**：并行期 GitHub 两脚本改调插件薄层；日报切流收敛 `prepare.py`、`ai_finance_daily_validate.py`、`ai_finance_{access,signals,reports}.py`、`ai_finance_{inputs,signals,report}_tools.py`、`ai_finance_internal.py`。
- **切换后删除（删前查零生产调用）**：`plugins/dalton_data/data_jobs/manifest.yaml` 的 `T73`、`scripts/dalton/data_assets/scripts/{fde_hiring_weekly_report.sh,fde_hiring_discord_digest.py}` 及 `everflow_only.txt` 对应行、`builders.py` 的 `_build_fde_weekly`、`fde_weekly_failure_text`、`"fde_weekly"`（**以上已删除**）；日报 `references/github.md`、`validate_github_tracking`、`_github_broadcast`、`_merge_github`、`CROSS_TITLE` 及切流后 GitHub 薄层。

## 六、边界与投递

- **通用插件纯参数化**：包单、版本过滤、依赖扣减对、仓库由调用方传，插件内零预设包单、公司池、群 ID、门槛与文案。
- **Everflow 专属配置**：技能 `dalton-ai-app-weekly-monitor` 标 `release: everflow_only`；接收方与失败目标走 `metadata.report_profile`（`ai-app-weekly`）及 `plugins/dalton_data/data_jobs/everflow_defaults.yaml`，不写进技能正文。
- **投递顺序**：每周五 `15:00 Asia/Hong_Kong` 出《AI 应用周报》；有内容时先写草稿并 `validate` 通过，再建全文文档拿到链接写回草稿（重跑沿用已有草稿），最后 `render-card`、`automation_report(..., cards=<数组>)`，确认送达后登记新预测、归档并写快照。所有栏目均无内容时才走短卡片路径（可带「口径与来源」一行）。

## 七、落地顺序

1. **改版技能与验证**：完成 `dalton-ai-app-weekly-monitor` 改版（接入 `market_reads.py`、预测结案与回放、贡献榜可比性检查、后台拐点同向硬证据、骨架校验、`render-card` 与看板更新），用替身数据通过全部单测与卡片检查。
2. **补扫与插件桥接**：补齐限流日补扫入口及供周报读取每日扫描结果的宿主工具（面向 `ai-app-weekly` profile），挂载开发者生态 / FDE 招聘 / 域名新厂商连接器；核对 `docker_binds` 挂载路径。
3. **切日报 + 停 `T73`**：日报改名《AI 新闻日报》且只发要闻，`earnings` 每日入库不停；周五正式发新版《AI 应用周报》，停 `T73`。
4. **清理旧代码**：查零调用后删 §五「切换后删除」清单文件与符号，跑定向单测与核心包扫描。
