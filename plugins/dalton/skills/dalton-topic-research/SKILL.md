---
name: dalton-topic-research
description: "围绕跨公司产业趋势、竞争格局、监管或技术专题，按多信息集群并行搜集一手披露、卖方研报与专家访谈证据，经盲区检查与独立审稿产出深度专题报告并回写相关公司知识层。用户想深挖某个行业或技术关键问题时使用；属于完整深度研究工作流。"
command: topic-research
depends_on_skills: [dalton-conventions, run-workflow]
---

# 专题研究（Topic Research）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

## 0. 启动工作流（第一步必读）

> **运行工作区约束**：本工作流固定在具体的**公司工作区或行业工作区**内由该工作区的分析师（`analyst`）执行（完成契约要求更新所在工作区的知识层并由仅对 `analyst` 开放的 `dalton-reviewer` 审稿）。若当前在 **Home** 工作区（研究总监 `chief_of_staff`）：公司专题选定最相关的核心覆盖公司工作区，行业/主题/产业链专题选定绑定了 sector 覆盖单元的行业工作区（没有则先登记并初始化），调用 `delegate_to_analyst(question=..., workspace_id=..., report_back=True)` 交由该分析师在工作区执行本技能。
>
> **`subject_kind` 由工作区覆盖身份决定，不信任调用方**：启动时 RunWorkflow 按 P0 覆盖身份自动补齐（行业工作区=sector，公司工作区=company），与身份冲突的取值会被直接拒绝（不会静默纠正）。行业工作区**可以不传** `subject_kind`；完成检查 `dalton_check_done` 同样按工作区身份核对行业产物（行业分支加查 thesis/agenda/drivers），不读参数里的 `subject_kind`。

开始前读 `research/<D>-topic-<slug>/.progress.json`（及同一 `<slug>` 在其他日期的目录；`<D>` 未定时目录用 `latest`）：有本工作流未到终态（`completed`/`failed`/`cancelled`）的 run 时，用原参数加 `resume="<该 run_id>"` 续跑，不新开 run；审稿 `block` 停下的 run 补齐问题后同样续跑（规则见 `dalton-conventions` §9）。

1. **先用 Read 工具读 `.agents/skills/run-workflow/SKILL.md`**，了解 workflow 规范（workflow 启用时，加载本 skill 会自动解锁 `RunWorkflow`）。
2. **范围确认与锁定**：
   - 在与 PM 对话时，先用 **≤3 个问题**确认并锁定 5 项范围：
     1. **研究问题与边界**（核心要回答什么、不回答什么）
     2. **时间窗口**（默认优先近 30 天；若指定区间如 `2026Q1–2026Q3`，所有查询必须带时间范围并在标题注明）
     3. **分析维度 / 集群**（默认采用 [references/clusters-investment.md](references/clusters-investment.md) 的 5 个投资研究集群 C1–C5，或按专题定制 3–6 个集群）
     4. **输出粒度与涉猎公司**（涉及哪些覆盖公司或可比公司 `related_tickers`）
     5. **对比基准**（当前市场主流叙事 vs 我们的假设）
   - 若 PM 不在场（如由 `agenda.md` 自主研究议程触发），从 `agenda.md` 对应条目直接锁定范围，并在报告头部注明假设。
3. **调用 `RunWorkflow`**（`as_of` 可不传或传 `"latest"`，`RunWorkflow` 会自动取最近一个美股交易日，`resume` 续跑时自动沿用上一 run 的值）：
   ```python
   RunWorkflow(
       workflow="topic-research",
       params={
           "topic": "<专题名称>",
           "slug": "<kebab-case-slug>",
           "as_of": "<YYYY-MM-DD 或 latest，可不传>",
           "horizon": "<时间范围，如 2026Q1-2026Q3 或 近30天>",
           "workspace_dir": "<当前工作区路径>",
           "related_tickers": ["<TICKER1>", "<TICKER2>"],
           "core_questions": ["<Q1>", "<Q2>", "..."],
           "subject_kind": "<可省略：RunWorkflow 按工作区覆盖身份自动补齐 sector/company；传了就必须与身份一致，冲突会被拒绝>",
           "progress_path": "research/<D>-topic-<slug>/.progress.json"
       }
   )
   ```
   Workflow 不可用时：
   - **`workflow.enabled` 已关闭**（工具列表本来就不会有 `RunWorkflow`）：主智能体按 `references/workflow-stages.md` 完成各阶段。
   - **否则**（`workflow.enabled` 未关闭）：`RunWorkflow` 不在工具列表时，先用 **Read 工具**（不要用 Bash `cat`）读 `.agents/skills/run-workflow/SKILL.md` 后重试；仍没有就停下，告诉 PM「RunWorkflow 不可用」，不要自行手动派发 Task 子智能体代跑。

---

## 1. 工作流各阶段

工作流依次自动执行：研究规划 → 一手锚点采集 → 多集群并行取证 → 交叉验证与盲区检查 → 撰写报告 → 数字核验与独立审稿，并生成 `research/<D>-topic-<slug>/knowledge-revision.json`。各阶段细节见 `references/workflow-stages.md`。出现 `research/<D>-topic-<slug>/review-open-items.md` 时说明第 3 轮审稿仍未通过，主智能体**不要再续跑**，向用户报告剩余问题；审稿结论为 `block` 时停下并向 PM 汇报原因与缺口。

---

## 2. 知识层回写与收盘三步（Knowledge Layer Update & Handoff，workflow 结束后主智能体必做）

1. **更新当前工作区知识层**：
   - 公司工作区：读取 `research/<D>-topic-<slug>/knowledge-revision.json`，将专题沉淀的结构性变化通过 `knowledge_update` 写入当前公司工作区的 `drivers` 或 `debate`。
   - 行业工作区（`subject_kind=sector`）：将行业论点（支柱/阈值/证据，`thesis`，不写公司目标价）、行业指标（`drivers`）、行业问题与验证点（`agenda`）写入本工作区；可一并修订 `sector`（成员、边界）与 `debate`/`lessons`。完成契约会加查 `thesis` 与 `agenda` 的 source=tool 新版本，缺了会被 `dalton_check_done` 拦下。
   - 若专题揭示了可复用的研究规律或踩坑教训，写入 `lessons`（必须带 `applies_when` 与 `scope`：单公司或行业级）。
   - 调用 `knowledge_append_verdict`（`trigger.kind="agenda"`）记录本次专题对 thesis 的结论（行业工作区同样沿用五词结论），并通过 `agenda_ops` 关闭已完成的议程项、登记新发现的跟踪项。
2. **跨工作区更新走提案机制**：
   - 若专题结论涉及其他覆盖公司或行业工作区的成员公司，**不直接跨目录修改其他工作区的 `data/*.json`**，在 `knowledge-revision.json` 中列出跨公司修改提案，并通过 `agenda_ops` 写入 `pm_handoffs`（或由 Home 研究总监通过 `delegate_to_analyst` / `dalton_agenda_note` 分发给对应公司分析师）。行业观点只把成员公司标"待复核"，不自动改公司论点。
<!-- DALTON_CAP:company_wiki -->3. **公司 Wiki 默认只读，按需两步入库**：`dalton_company_wiki` 默认只读，仅在用户明确要求入库（"入库/存一下/加到 wiki"）时，按两步入库流程调用 `ingest_company_wiki`（先 `confirm=False` 预览并由用户确认，再 `confirm=True` 正式写入；仅收录非卖方材料）。
4. <!-- DALTON_CAP_ELSE -->3. <!-- /DALTON_CAP -->**汇报完成前必须过完成契约（`dalton_check_done`）**：
   - 调用 `dalton_check_done(workflow="topic-research", run_id=<`research/<D>-topic-<slug>/.progress.json` 里的 run_id>, params={"topic": "<专题名称>", "slug": "<kebab-case-slug>", "workspace_dir": "<当前工作区路径>", "as_of": "<D>"})`（与启动时的参数一致；行业产物按**工作区覆盖身份**核对——行业工作区加查 thesis/agenda/drivers 的本轮 source=tool 新版本，与 params 里是否带 subject_kind 无关，带了冲突值会被拒绝；未传 `as_of` 时用 `as_of="latest"`）；
   - 走手动降级路径（`workflow.enabled` 已关闭、没有 run）时不传 `run_id`，调用 `dalton_check_done(workflow="topic-research", params={"topic": "<专题名称>", "slug": "<kebab-case-slug>", "workspace_dir": "<当前工作区路径>", "as_of": "<D>", "manual": true})`，审稿结论按 `research/<D>-topic-<slug>/review.json` 核对；
   - `done=false` 时按 `missing` 先补齐再查（缺文件补文件、`validate_topic.py` 修到通过、知识层缺 source=tool 新版本就 `knowledge_update`），补不了的缺项只能汇报"未完成"并列出缺项与原因，不得汇报"完成"。
<!-- DALTON_CAP:company_wiki -->5. <!-- DALTON_CAP_ELSE -->4. <!-- /DALTON_CAP -->**发布归档**（完成契约通过后）：当 `dalton-reviewer` 返回 `pass` 且 PM 要求正式发布时，先运行 `check_draft(draft_path="drafts/<D>-topic-<slug>.md")`，再调用 `publish_report(draft_path="drafts/<D>-topic-<slug>.md", title="<专题名称>", kind="topic", slug="<slug>", updates_thesis=False)`。
