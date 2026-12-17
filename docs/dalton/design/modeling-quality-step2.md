# 建模质量检查第 2 步 · 设计

> 范围：手动建模补独立审查、审查材料加「近 4 季实际 / 预测」对照表、C11 扩至全部历史期分部合计。不新增工作流阶段、不改上游 `Task` 工具与编排设计、不加新配置项。

## 1. 手动建模独立审查（`dalton-model-reviewer`）

### 现状核实
- **可用性（个人工作区可用）**：`plugins/dalton/agents/dalton-model-reviewer.md:4-6` 声明 `tools: []`、`toolless: true`、`cross_family_of: general-purpose`、`available_to: [analyst]`。个人工作区经 `read_user_subagents`（`src/server/services/llm/subagents.py:42-58`）→ `plugin_bases`（`src/server/services/subagents/plugin_bases.py:24-42`）加载为 analyst 可用子代理，`resolve_cross_family_model_reviewer`（`src/server/services/llm/config.py:1102-1112`、`subagents.py:425-487`）在回合构建时自动解析异族模型。
- **共享工作区限制（待确认）**：`src/server/services/llm/config.py:879-885` 与 `subagents.py:61-69` 中 `builtin_subagent_reads()` 传 `()` 给 `add_plugin_bases`，不加载随镜像分发的 bundled plugin subagents，因此共享工作区中 `Task` 列表不含 `dalton-model-reviewer`。本步不改上游，手动路径遇子代理不可用时按提示跳过、不阻断交付。
- **跨族基准细节（待确认）**：`subagents.py:455-460` 按 `general-purpose`（默认 Inherit 即 `turn_model`）选异族模型；若用户把 `general-purpose` 显式固定为与主对话不同的模型家族，手动建模时审查模型可能与主对话同族。是否改按 `turn_model` 比较留待确认。
- **传材方式**：`Task` 工具（`src/harness/agent/middleware/background_subagent/subagent.py:838-847`）无 `attachFiles` 参数（仅 `RunWorkflow` 的 `workflow/driver.py:499` 支持服务端注入）。因审查员零工具读不到文件，最简可行方式是由脚本确定性拼好一份**定长材料包**，主智能体读后直接放进 `Task(subagent_type="dalton-model-reviewer", description=..., prompt=...)`。

### 具体改法
1. **`plugins/dalton/skills/dalton-model/scripts/model_check.py`**（约 `7437` 行 CLI 子命令区新增 `review-bundle`）：
   - 命令：`model_check.py review-bundle --research-dir <R> --candidate <候选.xlsx> [--out <R>/model_dump/model-review-bundle.md]`。
   - 读取 `<R>/model_dump/` 下 4 份文件（`model-review-pack.md`、`model-check.md`、`consensus-diff.md`、有则 `model-audit.md`），先用与 `workflow/driver.py:550` 相同的 `model_sha256` 校验，缺失或旧哈希文件输出一行「缺证据」占位；对 `model-audit.md` 仅提取头部计数 + `## 待核对差异明细（POSSIBLE_MISMATCH）`，丢弃 `MISSING_EVIDENCE` 逐行表。
   - **硬上限（总长 ≤ 16,000 字符，避免主智能体单次写入过长）**：
     - `model-review-pack.md` ≤ 8,000 字符（优先完整保留，含新增对照表）；
     - `model-check.md` ≤ 4,000 字符（已由第 1 步按每码 30 条限长，超长则保留四类统计 + 头部明细 + 截断注记）；
     - `consensus-diff.md` ≤ 2,500 字符；
     - `model-audit.md` ≤ 1,500 字符（仅汇总与 `POSSIBLE_MISMATCH`）。
2. **`plugins/dalton/skills/dalton-model/SKILL.md:97-100`（「纯手动路径」）**：
   - 在最后一次 `model_check.py check --manual` 后、登记与 `dalton_check_done` 前，要求运行 `model_check.py review-bundle` 并读取 `model-review-bundle.md`，调用 `Task(subagent_type="dalton-model-reviewer", description="独立审查 <TICKER> 财务模型", prompt=<材料包全文 + 要求返回严格 JSON>)`。
   - 若 `verdict == "revise"` 且 `must_fix` 非空：按第 4 步原地增量修改最多 1 轮并复跑检查；若子代理不可用/超时/失败，在回复中注明「独立审查跳过（原因）」后正常交付。保持 `dalton_check_done` 手动契约不变（`verify-done:7292-7315` 的 `injected_sha256` 仅用于工作流驱动注入，手动路径不强拦）。
3. **`plugins/dalton/agents/dalton-model-reviewer.md:13,18-24`**：
   - 输入说明 #1 补充「近 4 季实际 / 预测对照表」；审查重点 #1 后补 3 条核对：预测增速/利润率相对近 4 季实际与指引偏离需有理由、集团与分部 OP 差额、利息随现金/债务与股数随回购/SBC 联动及 Summary 全年口径。
4. **`src/dalton/tools/model_audit_tools.py:4441-4463`（待确认是否本步同步瘦身）**：
   - `_render_audit_md` 当前把全部 `MISSING_EVIDENCE` 行写入 `## 完整核验明细`（LEN 约 38 万字）。建议该表仅输出 `POSSIBLE_MISMATCH` + 至多 30 条 `MATCH` 抽样，省略 `MISSING_EVIDENCE` 行（全量仍保留在 `model-audit.json`），同时惠及工作流第 5 阶段；待确认无外部脚本依赖 Markdown 里的 `MISSING_EVIDENCE` 逐行表。

---

## 2. 审查材料加「近 4 季实际 / 预测」对照表

### 具体改法
- **`plugins/dalton/skills/dalton-model/scripts/model_check.py:5477-5703`**（`_extract_review_pack_details` 与 `_render_review_pack_md`）：
  1. **主利润表定位修正（5541 行）**：现代码 `if low_sh.startswith("model") and forecast_cols:` 会漏掉 `IS`、`Income Statement`、`<TICKER> - Model`。改为复用 `model_basis._select_target_model_sheet(cand_fp, ticker)`，未命中时回退至首个带 `period_axis` 且含 `total_revenue_row` 或 `operating_income_row` 的目标表（同步修复 `key_forecast_formulas`）。
  2. **确定性生成对照表**：新增 `_extract_trend_table(cand_fp, ticker)`，在 `_render_review_pack_md` 的 `## 1.` 后插入 `## 1.5 近 4 季实际 / 预测对照`。

### 数据结构与上限
| 维度 | 规范 |
|---|---|
| 列结构（固定 ≤ 8 数据列） | `指标` \| 最近 4 个实际季（`act_q[-4:]`，按财年财季排序）\| 紧接 4 个预测季（`fc_q[:4]`）；没有季度列时改为近 3 个实际年 + 下 3 个预测年。不出指引列（见 §6 第 7 条） |
| 无季度轴回退 | 若主表仅年度列，改为最近 3 实际年 + 下 3 预测年（≤ 6 数据列） |
| 单元格格式 | 收入/分部收入/EPS 填 `值 (YoY%)`（同季去年列存在时算 YoY，否则 `-`）；毛利/营业利润/净利润填 `值 (利润率%)`；集团-分部差额填 `差额`；数值统一保留 1–2 位小数 |
| 行项（硬上限 ≤ 12 行） | `total_revenue_row`（总收入）、`segment_rev_rows[:4]`（至多 4 个主要分部收入）、`gross_profit_row`（毛利）、`operating_income_row`（营业利润）、集团 OP − 分部 OP 合计差额（1 行，有 `segment_op_rows` 时输出）、`net_income_row`（净利润）、`eps_row`（稀释 EPS） |
| 指引 | 不进对照表；审查员看摘录里已有的管理层指引区（见 §6 第 7 条） |
| 体积硬上限 | 表总计 ≤ 15 行、≤ 2,500 字符；所有锚点缺失时输出 1 行「未定位到标准收入/利润/EPS 锚点」，不报错 |

---

## 3. 全部历史期「分部之和 = 合计」检查（C11）

### 现状核实
- `model_check.py:3442-3510` 的 C11 **已在遍历 `c_cols` 全部 `annual` 和 `quarter` 列（含历史实际列），并非只查本轮改动列**。
- 实际漏检与过严的根因有两处：
  1. **表名过滤（`3152` 行）**：整个 C09–C12 外层写了 `if not sh_name.lower().startswith("model"): continue`，导致 `IS`（腾讯）、`<TICKER> - Model`、`Segments` 等非 `Model` 开头工作表完全跳过 C11。
  2. **仅覆盖顶层集团分部（`model_fingerprint.py:1798-1808`）**：只认 `segment_reporting` 分节下的 `segment_op_rows` / `segment_rev_rows`，不覆盖子分部小计（如 `VAS = 社交网络 + 国内游戏 + 国际游戏`）。
  3. **历史期归类（`3135-3150` 行 `_classify_discrepancy`）**：无基线对照或表名变化导致 `base_diff is None` 时，即便本轮从未改动该历史列，也会判为 `actionable`。

### 具体改法
1. **扩大 C11 作用表范围（`model_check.py:3151-3153, 3427-3511`）**：
   - 将 C11 拆出 `startswith("model")` 门禁，对 `ordered_target_sheets` 中**所有带期间轴（`has_period_axis`）的目标表**执行（C09/C10/C12 门禁不变，控制改动范围）。
2. **补子分部垂直求和恒等式（`model_check.py` C11 末尾新增辅助函数 `_check_historical_vertical_subtotals`）**：
   - 仅从本表预测期已有同列 `SUM(X<r1>:X<r2>)` 或 `X<r1>+X<r2>+...` 公式推断「合计行 ← 明细行组」（排除比率行、要求明细 ≥ 2 行且全在同列），避免按标签硬猜误报；用该映射核对全部历史实际列（`not is_forecast`），容差沿用 `_unit_tolerance(unit_scale, total_val)`，且尊重 `_has_reconcile_note(_row_note(total_r))`。
3. **非本轮造成的历史期不一致按「基线遗留 / 提示」处理（不过于死板）**：
   - 对历史实际列（`not cinfo.get("is_forecast")`）的 C11 偏差，先判定是否本轮造成：`caused_by_round = (mode == "build" and not has_distinct_baseline) or any(crd in touched_cells[sh_name] for _, crd in parts) or (col_l in rollover_cols)`。
   - 若 `not caused_by_round`，或 `_classify_discrepancy` 判为基线已有且未恶化：**强制归类为 `baseline_legacy`**（不进修改回路），并按工作表聚合写入 1 条 `summary_notices`（例：`` `IS` 历史期分部合计不一致 12 处（基线遗留，不进修改回路，例：...） ``，受 `_SUMMARY_MAX_NOTICES = 8` 限长）。仅本轮新增/改动/恶化的历史偏差才记为 `actionable`。

---

## 4. 验收方法与改动文件清单

### 验收单测
- 新增 `tests/unit/dalton/test_model_quality_step2.py`：
  1. `review-bundle`：4 文件正常打包、总长 ≤ 16,000 字符、旧 SHA 文件自动标缺证据、`model-audit.md` 过滤 `MISSING_EVIDENCE` 行保留 `POSSIBLE_MISMATCH`；
  2. 对照表：4 季实际 + 4 季预测正常渲染、`IS` 等非 `Model` 开头主表命中、行数 ≤ 12 且字符 ≤ 2,500、仅年度列/缺锚点均优雅降级；
  3. C11 全部历史期：`IS` 表顶层分部与子分部（预测公式推断）在历史列被检出；非本轮改动历史列（含无基线映射场景）归为 `baseline_legacy` + `summary_notices`，本轮改错的历史列归为 `actionable`。
- 定向回归：
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/unit/dalton/test_model_quality_step2.py tests/unit/dalton/test_modeling_v2_p1.py tests/unit/dalton/test_model_audit_and_p1_ledger.py tests/unit/dalton/test_model_view_and_section_fill.py tests/unit/dalton/test_model_c10_c08_precision.py tests/unit/dalton/test_everflow_profile_parity.py`

### 改动文件清单（实施时，共 6 个，≤ 10）
1. `plugins/dalton/skills/dalton-model/scripts/model_check.py`
2. `plugins/dalton/skills/dalton-model/SKILL.md`
3. `plugins/dalton/agents/dalton-model-reviewer.md`
4. `src/dalton/tools/model_audit_tools.py`（待确认后决定是否同步瘦身）
5. `tests/unit/dalton/snapshots/everflow/skills_51_assembled.txt`（随 `SKILL.md` 刷新快照）
6. `tests/unit/dalton/test_model_quality_step2.py`（新增单测）

> **分离与插件化核对**：全部改动位于 `plugins/dalton/` 与 `src/dalton/`，不改上游文件（0 处新增 `DALTON-HOOK`）、不新增形态判断/配置键/写死名单或跨脚本代码复制。

---

## 5. 美股 XBRL 关键科目自动对数评估（本步不做）

仓库已有现成 XBRL 读取链路：`plugins/dalton_sec/dalton_sec_mcp_server.py`（`fetch_company_facts` / `get_company_facts`）及 `src/dalton/tools/model_audit_tools.py:206-244,2219-2333`（已含 9 个核心 US-GAAP/IFRS 科目映射 `_XBRL_TAG_MAP` 与期间归一化），单家美股/20-F 成本约 1 次 SEC API 调用、30–60 秒、0 LLM token，但依赖外网且需稳妥处理 Q2/Q3 累计口径差分与非美股覆盖空白，建议留待第 3 步独立落地。

---

## 6. lead 定稿决定（12-17）

1. **材料包总长 ≤ 8,000 字符**（不是 16,000）：手动路径由主智能体把材料包原文放进 `Task` 的 `prompt`，过长会重现「一次写入过多卡死」。分配：`model-review-pack.md` ≤ 4,000（对照表优先保留）、`model-check.md` ≤ 2,000、`consensus-diff.md` ≤ 1,200、`model-audit.md` ≤ 800；超出时截断并写一行「已截断，全文见 <文件>」。
2. 共享工作区没有 `dalton-model-reviewer` 时按提示跳过、不阻断交付；跨族基准按现状，不改。
3. **§1.4 `model-audit.md` 瘦身：做。** 明细表只留 `POSSIBLE_MISMATCH` + 至多 30 条 `MATCH` 抽样，`MISSING_EVIDENCE` 只给计数（全量仍在 `model-audit.json`）。实施前 `rg "MISSING_EVIDENCE" workflows plugins src tests` 确认没有依赖 Markdown 逐行表的地方；有依赖的照改或在交回里写明。
4. **§3.2 子分部按公式推断：本步不做**（规则复杂、易误报），只做 §3.1 扩表范围与 §3.3 历史期归类。§3.3 简化为：历史实际列（非预测列）的偏差，单元格不在本轮改动范围内即归 `baseline_legacy`，每张表聚合成 1 条 `summary_notices`；本轮改动过的单元格照旧按 `_classify_discrepancy`。
5. §2 指引列：已由第 7 条取消。
6. 改动文件按 §4 清单（`model_audit_tools.py` 纳入），≤ 10 个。
7. 12-17 lead 决定：对照表不出指引列，指引看摘录里已有的管理层指引区。
