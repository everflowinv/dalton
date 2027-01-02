---
name: dalton-initial-coverage
description: "并行执行公司背景、行业竞争、三把财务镜头与估值历史四条支线，产出一份买方 12 问初筛报告并建立公司初始知识层。将新标的纳入覆盖、需要在深入建模前全面评估商业质量与多空焦点时使用；属于多支线并行深度研究，耗时较长。"
command: initial-coverage
depends_on_skills: [dalton-conventions, dalton-comps-analysis, run-workflow]
supersedes_upstream: [initiating-coverage]
---

# Dalton 买方初次覆盖（`dalton-initial-coverage`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

本 skill 是 Dalton 买方初次覆盖（初筛阶段）的启动与收尾控制器。目标是围绕一家新覆盖公司，一次运行产出 **内部 12 问底稿**（`research/<as_of>-ic/questions.md`）+ **面向 PM 阅读的初次覆盖报告**（`drafts/<as_of>-initial-coverage.md`，按章节展开，正文不逐题列 Q1–Q12、每件事只写一遍）+ **初始化的公司知识层**（`company`、`thesis`〔含 `underwriting` 赔率卡；机制或估值区间无法识别时按 `no_view` 规则将 `underwriting` 置 `null`〕、`debate`、`drivers`、`management`、`agenda` 与首条 `NEW_THESIS` 结论），回答买方初筛最核心的问题：主营靠什么赚钱、行业特性与周期、长短期驱动、竞争位置与壁垒（正在形成还是正在被破坏）、历史股价是 EPS 驱动还是倍数驱动、当前 bull/bear debate、股价位置、叙事演绎与预期差（知识层用 `stance`〔方向〕+ `conviction`〔确信度〕表达，正文用自然语言写清方向、确信度、行动分类与限制因素，改判条件与验证阈值只在「研究议程与跟踪」节完整列一次，并交付三情景赔率卡与三层保护；`no_view` 分支不编三情景，改写缺口、重启条件和复核日期）。

---

## 一、输入参数确认

启动前确认以下参数（若 `../Home/dalton/coverage.yaml` 或当前工作区已提供则直接读取，无需重复追问）：

- `ticker`：规范股票代码（如 `META`、`APP`）
- `company`：公司名称
- `market`：市场（支持 `US`、`HK`、`CN`；港股与 A 股<!-- DALTON_CAP:cn_hk -->通过 `dalton_cnhk`（`filings` / `ask`）获取法定公告与初值线索，未覆盖时用 `WebSearch` 查 `site:hkexnews.hk`<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 与公开网页读取检索港交所披露易 `site:hkexnews.hk`、巨潮资讯网及公司 IR 官网法定公告原文<!-- /DALTON_CAP -->；一手公告核实及复权/币种口径，取数与写作前先读 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §12 并按其执行）
- `workspace_dir`：当前公司工作区根目录（如 `.` 或工作区路径）
- `as_of`：基准日期（`YYYY-MM-DD`；可不传或传 `"latest"`，`RunWorkflow` 会自动取最近一个美股交易日，`resume` 续跑时自动沿用上一 run 的值）
- `peers`（可选）：可比同业代码列表；不提供时由行业支线与估值支线自行选定 5–8 家竞争对手及 ≥3 家一档可比公司，并写明选取理由
- `sector`（可选）：所属行业名称
- `pm_question`（可选）：PM 特别指定的关注问题或假设

开始前读 `research/<D>-ic/.progress.json`（及 `research/` 下其他日期的 `*/.progress.json`）：有本工作流未到终态（`completed`/`failed`/`cancelled`）的 run 时，用原参数加 `resume="<该 run_id>"` 续跑，不新开 run；审稿 `block` 停下的 run 补齐问题后同样续跑（规则见 `dalton-conventions` §9）。

---

## 二、执行流程（启动 `initial-coverage` workflow）

1. **加载 `run-workflow` 工具**
   - 用 Read 工具读 `.agents/skills/run-workflow/SKILL.md` 了解 workflow 规范（workflow 启用时，加载本 skill 会自动解锁 `RunWorkflow`）。
   - 读 `.agents/skills/dalton-conventions/SKILL.md` 确认买方初筛标准。

2. **调用 `RunWorkflow`**
   ```json
   {
     "workflow": "initial-coverage",
     "params": {
       "ticker": "<TICKER>",
       "company": "<公司名>",
       "market": "US",
       "workspace_dir": "<workspace_dir>",
       "as_of": "<YYYY-MM-DD 或 latest，可不传>",
       "peers": ["<可选同业>"],
       "sector": "<可选行业>",
       "pm_question": "<可选PM问题>",
       "progress_path": "research/<D>-ic/.progress.json"
     }
   }
   ```
   工作流依次自动执行：四条支线取证与核验 → 多空快速版 → 知识层草案（暂停点）→ 初次覆盖报告成稿 → 审稿、修订与语言审查。各阶段细节见 `references/workflow-stages.md`。主智能体只处理下面三种停下的情况：
   - **知识层草案写好后暂停（返回 `resume_hint`）**：工作流子智能体没有 `knowledge_update` 工具，由主智能体把 `research/<D>-ic/knowledge-proposal.json` 正式写入并锁定赔率卡版本，按以下顺序执行：
     1. **先正式写入依赖文档**：对 `knowledge-proposal.json` 中不依赖报告数字的 `agenda`、`debate`、`company`、`drivers`、`management` 先调用 `knowledge_update(..., dry_run=True)` 校验、通过后以 `dry_run=False` **正式写入**，确保 `thesis` 中 `trigger_refs`（如 `V-001`）与 `debate_ids` / `driver_ids` 等跨文档引用能通过数据库校验；
     2. **再对 `thesis` 先试写检查、通过后正式写入**：先调用 `knowledge_update(doc="thesis", ..., dry_run=True)` 校验（若第一行写着 `没有保存成功` 或 `不能写进正文`，必须先修正 `knowledge-proposal.json` 重试），通过后立即调用 `knowledge_update(doc="thesis", ..., dry_run=False)` **正式写入**数据库；
     3. **按固定格式写赔率摘要文件并续跑**：从 `knowledge_update(doc="thesis", ..., dry_run=False)` 返回中取出版本号 `N`，按固定格式写入 `research/<D>-ic/underwriting-summary.md`——第一行固定写 `已保存 thesis 版本 N`，摘要文件首行之后只贴正式保存后的赔率摘要，不要贴试写的返回；若 `house_view.stance == "no_view"` 且 `underwriting` 为空，第一行固定写 `已保存 thesis 版本 N；暂不表态，不计算赔率`。写完再用原参数加 `resume=<.progress.json 里的 run_id>` 续跑工作流。
   - **修订需要改赔率（`needs_reunderwrite=true`）**：按上述步骤正式保存新版 `thesis`、更新 `underwriting-summary.md`，再用原参数加 `resume` 续跑。
   - **出现 `research/<D>-ic/review-open-items.md`（`handoff_to_pm=true`）**：第 3 轮审稿仍未通过，**不要再续跑**，直接读取该文件向用户报告剩余问题。

3. **Workflow 不可用时的手动降级路径**
   - **`workflow.enabled` 已关闭**（工具列表本来就不会有 `RunWorkflow`）：主智能体按 `references/workflow-stages.md`「手动执行」一节完成各阶段。
   - **否则**（`workflow.enabled` 未关闭）：`RunWorkflow` 不在工具列表时，先用 **Read 工具**（不要用 Bash `cat`）读 `.agents/skills/run-workflow/SKILL.md` 后重试；仍没有就停下，告诉 PM「RunWorkflow 不可用」，不要自行手动派发 Task 子智能体代跑。

---

## 三、知识层核对与收尾（Workflow 结束后主智能体必做）

> 子智能体没有 `knowledge_update` 与 `knowledge_append_verdict` 工具。新结构运行中，`company`、`thesis`、`debate`、`drivers`、`management`、`agenda` 已在阶段 3 暂停点（及按需在修订阶段 `needs_reunderwrite=true` 暂停点）通过 `knowledge_update(..., dry_run=False)` 正式落库，`research/<D>-ic/underwriting-summary.md` 第一行已按固定格式记录 `已保存 thesis 版本 N`。Workflow 跑完后，主智能体核对数据库里的 `thesis` 最新有效版本与 `underwriting-summary.md` 第一行的版本号 `N` 一致（若修订阶段更新了其他非 `thesis` 文档，则按 `research/<D>-ic/knowledge-proposal.json` 补齐正式写入，但严禁在终稿审稿后再生成新的 `thesis` 版本以免与 `underwriting-summary.md` 版本号脱节）。

1. **知识层六个文档的字段与正式写入标准（阶段 3 暂停点及按需补齐时遵循，先 `dry_run=True` 确认，再 `dry_run=False` 正式提交）**
   - 对 `knowledge-proposal.json` 里的每个文档，先调用 `knowledge_update(..., dry_run=True)` 校验并预览 diff 与期望结构，全部通过后再以 `dry_run=False` 正式写入；新工作区文档尚不存在时传 `base_version=null` 并使用 `create` 操作；已有文档时使用 `insert` / `append` / `set`；报告与知识层数字按实际来源标注（见 `.agents/skills/dalton-conventions/references/model-standards.md`「本方数字与来源标注」）：
     - **`company`**：写入一句话业务判断、所属行业、是否周期股，并将 `coverage_stage` 设为 `"initial"`（自动同步工作区描述）。
     - **`thesis`**：写入 3–5 条初始投资支柱（与报告「核心投资逻辑与主要分歧」节一致，每条含主张、当前证据，以及 `confirm` / `warn` / `break` 可观测阈值）；写入 `underwriting` 三情景赔率卡与三层保护（机制或估值区间无法识别时按现有规则设 `house_view.stance="no_view"`、`underwriting` 置 `null`，不编三情景；字段结构与写法照 `src/dalton/knowledge/schemas/thesis.schema.json` 与 `plugins/dalton/skills/dalton-knowledge/references/structured-write-example.md`，正式写入后将其返回的赔率摘要存入 `research/<D>-ic/underwriting-summary.md`）；写入首批 `evidence` 台账条目，每条 `evidence` 必填 `figures` 数组，`source.ref` 指向一手文件或 `prov`（不指向本次草稿）；字段、单位与标签枚举照 `.agents/skills/dalton-knowledge/SKILL.md` §3 第 4 条与 §6；写入 `house_view` 初值（`reason` ≥30 字）。`dalton_check_done` 完成检查对 `thesis` 只核对版本号，不比较任何时间或来源：读取 `underwriting-summary.md` 第一行的 `已保存 thesis 版本 N`，核对数据库里该工作区 `thesis` 最新的有效版本必须等于 `N`，且新结构下这个版本必须有 `underwriting`，或者 `house_view.stance="no_view"` 且 `underwriting` 为空（按数据库判断）。
     - **`debate`**：写入阶段 2 收敛并与报告「核心投资逻辑与主要分歧」节一致的 2–4 个核心多空分歧（分歧变量、Bull、Bear、最强反驳、我的判断、改判条件、来源）。
     - **`drivers`**：写入行业支线识别的长短期驱动变量、2–3 个可跟踪高频指标、宏观敏感度，以及估值支线的“历史上是 EPS 驱动还是倍数驱动”分解结论。
     - **`management`**：写入管理层背景、资本配置与指引风格的初步记录（显式标注“初筛记录，待后续深入研究核实过去 12 个季度的指引兑现记录”）。
     - **`agenda`**：写入与报告「研究议程与跟踪」节一致的研究议程——后续深入研究需要回答的 3–5 个关键问题、下一项验证事项与日期（`next_validations`）、待观察催化剂事件与日期（`watch.events`）；是否写入「【模型】建立本方模型」待办，以及已有同类待办时如何沿用，统一按 `.agents/skills/dalton-conventions/references/analyst-levels.md` §3「默认建模规则」执行。

2. **写入首条结论 `knowledge_append_verdict`**
   - 调用 `knowledge_append_verdict` 记录一条 `NEW_THESIS`（新论点）：
     - `trigger.kind`：PM 指派填 `"manual"`，研究总监排程填 `"director"`；
     - 附上 `next_validation`（what + due）与 `progress`。

3. **开启公司自动跟踪 `dalton_coverage_tracking`**
   - 知识层与首条结论落库后，必须调用 `dalton_coverage_tracking(action="enable", source="coverage_finish")` 开启该公司的四项标准自动跟踪任务（`watch`、`delta`、`move-up`、`move-down`）。
   - 若用户之前曾手动关闭过跟踪（任务元数据含 `paused_by_user`），传入 `"coverage_finish"` 会自动跳过重新开启并保持关闭状态，不要强制覆盖用户选择。

4. **汇报完成前必须过完成契约（`dalton_check_done`）**
   - 向 PM 汇报"完成"前，必须调用 `dalton_check_done(workflow="initial-coverage", run_id=<`research/<D>-ic/.progress.json` 里的 run_id>, params={"ticker": "<TICKER>", "workspace_dir": "<当前工作区路径>", "as_of": "<D>"})`（与启动 `RunWorkflow` 时的参数一致）。
   - 走手动降级路径（`workflow.enabled` 已关闭、没有 run）时不传 `run_id`，调用 `dalton_check_done(workflow="initial-coverage", params={"ticker": "<TICKER>", "workspace_dir": "<当前工作区路径>", "as_of": "<D>", "manual": true})`，审稿结论按 `research/<D>-ic/review.json` 核对。
   - `done=false` 时按 `missing` 逐条补齐（缺文件补文件、校验未过修到过、知识层缺 source=tool 新版本或 `thesis.underwriting` 未落库就调用 `knowledge_update`、`check_draft` 用了旧草稿就对最终稿重跑 `check_draft`），补完再查一次。
   - 补不了的缺项只能汇报"未完成"，列出缺项与原因；没有 `dalton_check_done` 通过，不得汇报"完成"。

5. **完成判定（必查清单）**
   - `research/<D>-ic/questions.md`（内部 12 问底稿）与 `drafts/<D>-initial-coverage.md`（初次覆盖报告正文）已完成语言审查、独立审稿与一轮修订；`research/<D>-ic/underwriting-summary.md`（正式落库的赔率卡摘要，免语言审查）首行固定为 `已保存 thesis 版本 N` 且与服务端数据库 `thesis` 最新有效版本一致；
   - `## 引用` 表存在且每个 `[引用N]` 都能在表里找到（每行同时含 `evidence:` / `model:` / `prov:` / `f:` 核验前缀与括号内来源说明）；
   - `company`、`thesis`（含 `underwriting` 赔率卡〔`no_view` 时可为空〕及带完整 `figures` 且 `source.ref` 指向一手文件或 `prov` 的 `evidence` 台账）、`debate`、`drivers`、`management`、`agenda` 均已通过 `knowledge_update` 写入，且已记录首条 `NEW_THESIS` `knowledge_append_verdict`；
   - 已调用 `dalton_coverage_tracking(action="enable", source="coverage_finish")` 并检查确认自动跟踪已开启（返回状态为 `"enabled"`，或因 `paused_by_user=true` 保持用户手动关闭状态）。

6. **汇报与可选发布**
   - 按 `.agents/skills/dalton-conventions/references/writing.md` §6 核对报告末尾已合并为单一 `## 引用` 节且每个 `[引用N]` 都能在表里找到，并确认终稿已完成 `check_draft(draft_path="drafts/<D>-initial-coverage.md")` 数字核验。
   - 向 PM 汇报核心判断（≤3 句）、三情景赔率卡要点（`no_view` 时改报缺口、重启条件与复核日期）、主要多空分歧与估值分解结论、初始建议、研究议程及自动跟踪状态。
   - 初次覆盖默认保留为草稿（初筛稿按原流程正常完成与提交，不受 `review-ready` 门槛限制）；若 PM 明确要求正式发布，直接走原有 `publish_report` 规则调用 `publish_report(draft_path="drafts/<D>-initial-coverage.md", title="...", kind="initial_coverage", slug="...")`（正文写明初筛边界与缺口）。

---

## 四、本 Skill 目录文件

- `references/workflow-stages.md`：工作流各阶段细节，以及工作流关闭时的手动执行步骤。
- `references/branch-industry.md`：阶段 1B 行业与竞争支线的 8 条取证与分析规则。
- `references/branch-valuation-history.md`：阶段 1D 估值历史分解（`ln(P1/P0) = ln(EPS1/EPS0) + ln(PE1/PE0)`）与可比表规则。
- `references/screen-12q.md`：初次覆盖内部 12 问底稿（Q1–Q12）答题标准与报告正文写作规则。
- `templates/questions.md`：内部 12 问底稿（`research/<D>-ic/questions.md`）输出模板。
- `templates/initial-coverage.md`：初次覆盖报告（`drafts/<D>-initial-coverage.md`）中文输出模板。
