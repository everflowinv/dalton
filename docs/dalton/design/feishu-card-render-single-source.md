# 飞书卡片渲染收拢为单一源文件设计

> **状态**：设计定稿 r3（2026-12-17）  
> **目标**：将当前分散在后端进程（`src/dalton/channels/feishu/cards.py`）、技能共享脚本（`plugins/dalton/skills/dalton-conventions/scripts/render_card.py`）和宿主机数据任务（`scripts/dalton/data_assets/scripts/feishu_send_card.py`）中的 3 份飞书 Card Schema 2.0 渲染与拆卡实现收拢为唯一纯标准库源文件，消除规则变更时三处同步与漏改漂移（对应不要重犯清单第 16、27 条）。

---

## 1. 三份实现逐项对比与准绳裁决

三份文件最初同源拆出，后续各自演进产生了规则分叉。记：
- **后端（A）**：`src/dalton/channels/feishu/cards.py`（1,350 行）
- **技能共享脚本（B）**：`plugins/dalton/skills/dalton-conventions/scripts/render_card.py`（989 行）
- **宿主机数据任务（C）**：`scripts/dalton/data_assets/scripts/feishu_send_card.py`（1,319 行；第 28–428、507–530、560–1020 行为渲染与拆卡副本，其余为飞书直发、图片上传、Discord 镜像与 outbox 暂存 I/O）

### 1.1 三处完全相同的规则

| 规则项 | 代码位置 | 现有行为 |
|---|---|---|
| **网关包络硬上限与图片占位探针** | `src/dalton/channels/feishu/cards.py:14-21`<br>`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:13-19`<br>`scripts/dalton/data_assets/scripts/feishu_send_card.py:28-32` | `FEISHU_CARD_MAX_BYTES = 30_720`、`FEISHU_CARD_MAX_ELEMENTS = 200`、`FEISHU_CARD_TABLE_LIMIT = 5`（与网关 `integrations/dalton-channel-gateway/src/channels/feishu/format.ts:30-38` 对齐）、`CARD_MARKDOWN_MAX_CHARS = 2000`、`_GATEWAY_IMG_KEY_PROBE = "img_v3_" + ("x" * 57)`。 |
| **GFM 表格识别与分段解析** | `src/dalton/channels/feishu/cards.py:105-259`<br>`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:37-186`<br>`scripts/dalton/data_assets/scripts/feishu_send_card.py:42-194` | 跳过围栏代码块（`` ``` `` / `~~~`），剥离引用前缀 `>` 与列表缩进识别 GFM 表格（含无管道符但带对齐冒号 `:---` 的单列表格），`_count_card_tables` 递归进折叠面板统计卡片内全部 `content` 字符串中的表格总数。 |
| **2,000 字单块切分与 `IMG:` 占位转换** | `src/dalton/channels/feishu/cards.py:271-315, 383-448`<br>`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:189-233, 396-461`<br>`scripts/dalton/data_assets/scripts/feishu_send_card.py:206-250, 318-358, 510-530` | `split_markdown_blocks` 按段落/行/字符切分并在表格跨块时重复表头；`content_to_elements`（C 位于 `scripts/dalton/data_assets/scripts/feishu_send_card.py:510`）将独占一行的 `IMG:<path>` 转为 `{"tag": "__img__", "path": ...}`，其余转为 `markdown` 元素。 |
| **Schema 2.0 信封、副标题提取与业务标签推断** | `src/dalton/channels/feishu/cards.py:23-26, 58-83, 518-601, 690-706`<br>`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:464-497, 560-643, 732-745`<br>`scripts/dalton/data_assets/scripts/feishu_send_card.py:560-689, 761-773` | 顶层 `schema: "2.0"` + `wide_screen_mode` / `update_multi`；未传 `subtitle` 时自动从 `# 标题` 紧邻下一行 `> ...` 提取副标题；`#{2,4}` 开启新章节；剔除与卡片主标题重复的空章节；`auto_infer_tag` 的 11 条业务关键词与配色、`NOTATION_SECTION_RE` 灰色小字脚注与 `COLLAPSIBLE_SUFFIX_RE` / `("例行披露", "长尾")` 默认收起的折叠面板结构完全一致。 |
| **网关 UTF-8 字节估算** | `src/dalton/channels/feishu/cards.py:451-488`<br>`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:500-532`<br>`scripts/dalton/data_assets/scripts/feishu_send_card.py:360-396` | 将 `__img__` 克隆替换为 64 字符探针 `img` 组件后，按紧凑 JSON（`separators=(",", ":")`）计量 UTF-8 字节数。 |

### 1.2 三处存在差异的规则与裁决

| 序号 | 差异项 | 三份实现现状 | 以哪份为准 | 裁决理由 |
|---|---|---|---|---|
| 1 | **首个 `##` 之前的无标题导语段（Preamble）** | **A**（`src/dalton/channels/feishu/cards.py:623-626, 881-907`）与 **C**（`scripts/dalton/data_assets/scripts/feishu_send_card.py:698-701`）：当文中有 `##`～`####` 章节时，直接跳过 `sec_title == ""` 的首节导语，导致 `# 标题` 后、首个 `##` 前的导语被静默丢弃。<br>**B**（`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:665-673, 912-941`）：保留非空导语段并补 `hr`，单卡与多卡分片均不丢内容。 | **以 B 为准** | 无导语时三者输出完全一致；有导语时静默丢弃正文属数据丢失缺陷（`scripts/dalton/data_assets/scripts/semi_rescue_alert.py:2401` 曾专门写注释规避该坑），且技能侧单测 `tests/unit/dalton/test_md_to_report_cards.py:460-481` 已锁死导语保留契约。 |
| 2 | **超长折叠章节拆分后的续段折叠状态** | **A**（`src/dalton/channels/feishu/cards.py:720-725`）：直接拼 `f"{sec_title}（续）"`，使 `长期风险（折叠）` 变为 `长期风险（折叠）（续）`，不再匹配末尾锚定的 `COLLAPSIBLE_SUFFIX_RE`，导致续段退化为默认展开的普通章节。<br>**B**（`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:758-767`，#600 修复）：将 `（续）` 插在折叠后缀之前（`长期风险（续）（折叠）`），清理后缀后面板标题为 `**长期风险（续）**` 并保持折叠。<br>**C**（`scripts/dalton/data_assets/scripts/feishu_send_card.py:926-958, 1007-1020`）：走元素级 `collapsible_panel` 拆分，续段保持折叠。 | **Markdown 章节拆分以 B 为准；元素级拆分保留 A/C 的面板拆分** | 两条路径均保证折叠章节跨卡后续段依然收起且标题带 `（续）`；`extract_feishu_cards_body_fingerprint`（`src/dalton/channels/feishu/cards.py:1166, 1282`）的 `_PANEL_CONT_SUFFIX_RE` 已同时兼容 `**标题（续）**` 与 `**标题**（续）`。 |
| 3 | **脚注章节（`NOTATION_SECTION_RE`）续段样式** | **A**（`src/dalton/channels/feishu/cards.py:630, 1168`）与 **B**（`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:25, 675`）：先用 `_SECTION_CONT_SUFFIX_RE` 剥离末尾 `（续）` 再匹配 `NOTATION_SECTION_RE`，使 `来源（续）` 保持 `text_size: "notation"` 灰色小字。<br>**C**（`scripts/dalton/data_assets/scripts/feishu_send_card.py:706`）：未剥离 `（续）`，直传 `## 来源（续）` 时退化为普通正文字号（见 `tests/unit/dalton/test_feishu_card_renderer_parity.py:221-233`）。 | **以 A / B 为准** | 超长信源或免责声明跨卡后属于同一脚注栏目的延续，应保持灰色 `notation` 次要字号，且与正文指纹的续段标题归一化对称。 |
| 4 | **单行超 30 KB 的超长 GFM 表格行处理** | **A**（`src/dalton/channels/feishu/cards.py:318-380`）与 **C**（`scripts/dalton/data_assets/scripts/feishu_send_card.py:253-315`）：调用 `_truncate_table_row_to_fit` 二分截断并追加 `（本行过长已截断）`。<br>**B**（`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:265-393`，#516 升级）：调用 `_split_oversized_table_row_to_fit` 按列切分跨多张卡片续表、每卡重复表头且**不丢失任何字符**；仅当 `max_bytes` 小到连「表头 + 1 个字符」都无法容纳时显式抛 `table_unfit`（B 中第 26、236–263 行的旧截断函数已成零调用死代码）。 | **以 B 为准，并删去死代码 `_truncate_table_row_to_fit`** | ① 跨卡续表不丢数据优于有损截断（宽表长分析单元格不会丢失尾部止损位或风控说明，由 `tests/unit/dalton/test_md_to_report_cards.py:482-536` 锁死）；② 极小 `max_bytes` 连表头都放不下时，A/C 产出的 `prefix + marker` 依然超限并在终检失败，B 直接以 `table_unfit` 拒绝更明确。 |
| 5 | **`markdown_to_card_chunks` 分桶方式与返回前终检** | **A**（`src/dalton/channels/feishu/cards.py:824-955`）：按 `sections` 分桶，跨卡章节自动加 `（续）`，且在返回前（第 943–954 行）逐卡执行 `is_feishu_card_within_envelope` 终检。<br>**B**（`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:860-978`）：同样按 `sections` 分桶，但缺少返回前终检。<br>**C**（`scripts/dalton/data_assets/scripts/feishu_send_card.py:994-1020`）：先转单卡再调 `split_feishu_card_to_chunks`，导致普通超长章节拆卡后第二张卡丢失 `**章节名（续）**` 标题。 | **以 A + B 合并为准（章节级分桶 + B 导语保留 + A 返回前终检）** | 既保留普通章节、脚注章节、折叠章节跨卡时的 `（续）` 标题语义，又以返回前包络终检兜住一切极端边界输入。 |
| 6 | **`is_feishu_card_within_envelope` 的元素计数与 `feishu_card_within_table_limit` 导出** | **A**（`src/dalton/channels/feishu/cards.py:262-268, 490-515`）：导出 `feishu_card_within_table_limit`；元素数计顶层 `elements` + `action.actions`。<br>**B**（`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:535-557`）：未单独导出 `feishu_card_within_table_limit`；元素计数同 A。<br>**C**（`scripts/dalton/data_assets/scripts/feishu_send_card.py:197-203, 398-427`）：导出 `feishu_card_within_table_limit`；元素计数额外把 `collapsible_panel.elements` 也计入（第 419–424 行）。 | **元素计数维持 A / B 口径（去掉 C 的 `collapsible_panel.elements` 累加）；保留导出 `feishu_card_within_table_limit`；表格计数维持三处原有的递归进折叠面板** | 与渠道网关 `integrations/dalton-channel-gateway/src/channels/feishu/format.ts:387-403` 及后端校验器 `src/dalton/notify/card_validate.py:836-846` 的顶层 `elements` + `action.actions` 口径严格对齐，避免渲染拆卡与网关校验尺度不一致。同时技能 CLI `plugins/dalton/skills/dalton-bullbear-tracker/scripts/md_to_report_cards.py:27-29` 去掉本地硬编码上限，直接读取共享渲染模块的 `FEISHU_CARD_MAX_BYTES`、`FEISHU_CARD_MAX_ELEMENTS`、`FEISHU_CARD_TABLE_LIMIT`。 |
| 7 | **预构建卡片拆卡、1.0 信封升级、H1 提取、正文指纹与 `card_markdown` 辅助函数** | **A** 独有或与 C 共有：`_upgrade_card_envelope_if_needed`（A 第 39 行带 `"body" not in card` 守卫，比 C 第 778 行更严谨）、`extract_markdown_h1_title`（第 86–94 行）、`split_feishu_card_to_chunks`（第 958–1162 行）、`extract_feishu_cards_body_fingerprint`（第 1172–1324 行）。<br>**B** 独有：`card_markdown`（第 981–985 行，处理 `<url>` 与数字区间 `1 ~ 2 → 1至2`）、`dump_card`（第 988–989 行）。 | **全部合入唯一源文件；`card_markdown` 仍仅由现有调用方显式调用** | 全部为纯标准库函数。`extract_feishu_cards_body_fingerprint` 与拆卡续段标记强耦合，同处一文件防止失步；`split_feishu_card_to_chunks` 同时服务后端与宿主机 `--card-json`；**`markdown_to_card_elements` 与 `markdown_to_card_chunks` 内部不隐式调用 `card_markdown`**，仅现有技能侧调用方显式调用，后端和数据任务的普通正文不会因此改写数字区间。 |
| 8 | **异常类型与 `_build_feishu_card_header` 参数签名** | **A**（`src/dalton/channels/feishu/cards.py:29-35`）定义 `FeishuCardError(message, *, code="card_limit_exceeded")`；**B**（`plugins/dalton/skills/dalton-conventions/scripts/render_card.py:29-35`）定义 `RenderError(status, message, **extra)`；**C** 抛 `ValueError`；`_build_feishu_card_header` 在 A 中允许位置/关键字传参，在 B 第 612 行强制关键字 `*`。 | **`FeishuCardError(message, *, code="card_limit_exceeded")` 签名不变；`RenderError` 继承 `FeishuCardError(ValueError)`；共享渲染失败统一抛 `RenderError(status, message, **extra)`；`_build_feishu_card_header` 允许位置或关键字传参** | `RenderError` 保留 `.status`、`.message`、`.extra` 供技能侧（`plugins/dalton/skills/dalton-bullbear-tracker/scripts/tracker_card.py:255-258`、`tests/unit/dalton/test_md_to_report_cards.py:522-524`）读取 `"table_unfit"` 等细分原因；同时对凡属尺寸或限额类失败（含 `table_unfit` 与返回前包络终检失败）统一设 `.code = "card_limit_exceeded"`，使后端 `src/dalton/channels/feishu/__init__.py:73` 与 `src/dalton/notify/channel_transport.py:59-68` 的现有不可重试终止判定保持不变，且 `except ValueError` 原样兼容。 |
| 9 | **网络发卡、图片上传、Discord 镜像与 Outbox 暂存** | 仅 **C**（`scripts/dalton/data_assets/scripts/feishu_send_card.py:430-505, 533-558, 1023-1319`）包含 `get_tenant_token`、`upload_image`、`resolve_image_placeholders`、`send_card`、`_mirror_to_discord`、`_dalton_stage_card_to_outbox` 与 CLI `main()`。 | **留在 `feishu_send_card.py`，不进唯一渲染源** | 这些属于宿主机/数据任务容器的凭据读取、文件暂存与外部 HTTP I/O；唯一渲染源必须保持纯函数、零网络、零凭据，才可安全进入技能沙箱与独立核心安装包。 |

---

## 2. 唯一源文件与各运行环境取用方案

### 2.1 方案选型：选方案 (a)（纯标准库唯一源文件 + 门面与种子同步）

- **唯一源文件路径**：`plugins/dalton/skills/dalton-conventions/scripts/render_card.py`（真实普通文件，纯 Python 标准库，零网络、零凭据、不导入 `src.*`）。
- **三个运行环境的取用方式（不做多级猜测回退）**：
  1. **技能沙箱**：无需改动。全部 Dalton 技能已在 `SKILL.md` 声明 `depends_on_skills: [dalton-conventions]`（由 `src/harness/agent/middleware/skills/dalton_registry.py:10, 360` 自动同步至沙箱 `.agents/skills/dalton-conventions/scripts/render_card.py`），`card_io.py`、`md_to_report_cards.py`、`ai_chain_cli.py` 沿用现有相对路径加载。
  2. **后端进程**：与交易日判断 PR #975（`src/dalton/market_calendar.py:18-21`）一致，`src/dalton/channels/feishu/cards.py` 保留为约 55 行薄门面，调用 `src.dalton.report_skills.load_skill_module("scripts/render_card.py", skill_dir=_CONVENTIONS_SKILL_DIR)` 加载唯一源文件并重导出 `__all__`。后端与 `dalton_data` 插件既有 `from src.dalton.channels.feishu.cards import ...` 调用点一行不改。
  3. **宿主机数据任务与数据任务容器（严格区分仓库直跑与工作区运行，缺文件直接报错不回退）**：
     - **仓库内直接运行判定**：仅当脚本所在目录满足仓库内固定目录后缀（`Path(__file__).resolve().parent.parts[-4:] == ("scripts", "dalton", "data_assets", "scripts")`）时，才算「在仓库里直接运行」，此时按固定相对路径 `Path(__file__).resolve().parents[4] / "plugins" / "dalton" / "skills" / "dalton-conventions" / "scripts" / "render_card.py"` 读取仓库唯一源文件。
     - **工作区及所有其他路径运行**：除上述固定仓库目录结构外，一律视为非仓库路径（包括工作区 `var/dalton/openclaw-data/scripts/feishu_send_card.py`、容器内 `<container_workspace_dir>/scripts/feishu_send_card.py`，其中 `container_workspace_dir` 由 `src/dalton/data_jobs/task_config.py:94-103` 读取，Everflow 取值见 `plugins/dalton_data/data_jobs/workspace.dalton.yaml:6`），只加载**同目录**的 `render_card.py`（`Path(__file__).resolve().with_name("render_card.py")`）；同目录缺少该文件时直接报明确错误，**绝不回退到仓库或试探 `/app/plugins/...` / 遍历上级目录**。数据任务容器（`src/dalton/data_jobs/container_runner.py:50, 130`）与宿主机守护进程（`scripts/dalton/ops/prod/host_task_daemon.py:111`）跑的都是工作区这一份，因此两边读到的是同一个文件；#984 的容器挂载 `/app/plugins/dalton/skills/dalton-conventions/scripts:ro`（`src/dalton/data_jobs/container_runner.py:102-110, 135`）继续只给 `/app/src` 下的 `src/dalton/market_calendar.py` 使用。
     - **安装顺序与回退单位**：
       - **安装顺序**：`scripts/dalton/seed_openclaw_data.sh` 在 `--apply` 时**先原子安装 `scripts/render_card.py`，再安装 `scripts/feishu_send_card.py`**。这样新版 `feishu_send_card.py` 落盘瞬间一定能找到同目录渲染器；正在跑或尚未更新的旧版 `feishu_send_card.py` 本来就不加载 `render_card.py`，不受影响。
       - **回退单位**：回退时**从回退后的仓库重新执行一次 `bash scripts/dalton/seed_openclaw_data.sh --apply`**。回退后的旧版 `feishu_send_card.py` 不加载 `render_card.py`，工作区里残留的 `scripts/render_card.py` 不影响运行。
     - **宿主机 AI 金融日报模块**：`scripts/dalton/ai_finance_reports.py:66` 在仓库树内运行，将 `_OVERLAY_CARD` 按固定相对路径改为指向 `Path(__file__).resolve().parents[2] / "plugins" / "dalton" / "skills" / "dalton-conventions" / "scripts" / "render_card.py"`。

### 2.2 为什么不选方案 (b)（「数据任务和技能改走后端发送入口，自己不再渲染」）

1. **现有本地契约与改动成本**：
   - 12 个技能脚本在沙箱内运行离线 CLI 子命令落盘 `*-card.json`，在调用 `automation_report`（`src/dalton/tools/automation_report_tools.py:46-80`）或 `dalton_card_push` 提交前完成本地同 `run_id` 幂等比对（`card_conflict`）、禁词/路径泄露扫描（`card_io._scan`）及术语增补（如 `tracker_card.gloss_debates`）。沙箱 CLI 进程不持有后端 HTTP 会话；若改为传原始 Markdown 由后端渲染，还需改动工具参数契约与 docstring（影响全量回合提示词缓存），并重写 12 个技能脚本、`SKILL.md` 及对应单测。
   - 数据任务容器在 `DALTON_NO_DIRECT_SEND=1` 无凭据隔离下运行（`src/dalton/data_jobs/container_runner.py:224`），只能把卡片 JSON 与提取的图片写入 tmpfs `outbox.json`；且 `token_weekly_usage_tracker.py`、`cron_command_tasks.py` 等任务原本就自建 Schema 2.0 卡片对象只调 `split_feishu_card_to_chunks` 拆卡，`eve_tracking_mirror.py` 也在本地将 Markdown 渲染为卡片结构后转译为 Discord 镜像消息。若选 (b)，还需重写 outbox 协议与 `notification_payloads.py`，总改动超过 40 个文件。
2. **为什么不用符号链接**：
   - 技能目录内不能放软链：`src/harness/core/sandbox/skill_sync.py:226-230` 拒绝同步符号链接（`stat.S_ISLNK`）或硬链接，且 `plugins/dalton/skills/dalton-conventions/scripts/card_io.py:55` 与 `plugins/dalton/skills/dalton-bullbear-tracker/scripts/md_to_report_cards.py:113` 均显式校验 `not candidate.is_symlink()`。
   - `src/dalton/channels/feishu/cards.py` 用薄门面保持普通 `.py` 文件，兼容 `scripts/dalton/Dockerfile.dalton:206-209` 的 `find ... -type f` 构建校验清单，与 #975 的 `src/dalton/market_calendar.py` 一致。
   - `scripts/dalton/data_assets/scripts/` 用 `seed_openclaw_data.sh` 原子安装普通文件，与 `scripts/dalton/seed_openclaw_data.sh:606`（`find . -type f`）和 `scripts/dalton/ops/prod/check_data_assets_drift.py:111-121` 的常规文件 SHA-256 巡检直接契合。

---

## 3. 全仓调用方清单与改动方式

以下为在 `src/`、`scripts/`、`plugins/`、`integrations/`、`web/src/`、`workflows/`、`tests/`、`docs/` 全仓检索得到的完整调用方清单。

### 3.1 唯一源文件、门面、技能 CLI 与同步脚本（需修改，共 7 个生产/运维文件 + 1 处运维文档）

| 文件路径与行号 | 当前角色 | 改动方式 |
|---|---|---|
| `plugins/dalton/skills/dalton-conventions/scripts/render_card.py:1-989` | 技能侧渲染脚本 | **作为唯一源文件**：保持 `FeishuCardError(message, *, code="card_limit_exceeded")` 签名，令 `RenderError(status, message, **extra)` 继承 `FeishuCardError(ValueError)` 并对尺寸/限额类失败统一设 `.code = "card_limit_exceeded"`；共享渲染失败统一抛 `RenderError`；合入 `_upgrade_card_envelope_if_needed`、`extract_markdown_h1_title`、`feishu_card_within_table_limit`、`split_feishu_card_to_chunks`、`extract_feishu_cards_body_fingerprint`、`markdown_to_card_chunks` 返回前包络终检及 `__all__`；元素计数维持顶层 `elements` + `action.actions` 不变；放宽 `_build_feishu_card_header` 为位置/关键字均可传参；删除零调用的 `_truncate_table_row_to_fit` 与 `_TABLE_ROW_TRUNCATED_SUFFIX`（第 26、236–263 行）；`card_markdown` 不被渲染函数隐式调用。 |
| `src/dalton/channels/feishu/cards.py:1-1350` | 后端飞书卡片渲染实现 | **改为 ~55 行薄门面**：删除本地重复实现，按 `Path(__file__).resolve().parents[4] / "plugins" / "dalton" / "skills" / "dalton-conventions"` 经 `src.dalton.report_skills.load_skill_module("scripts/render_card.py", ...)` 加载唯一源文件并重导出原 `__all__` 全部符号（含 `RenderError`、`card_markdown`、`dump_card`）。 |
| `plugins/dalton/skills/dalton-bullbear-tracker/scripts/md_to_report_cards.py:27-29, 321-380, 558-574` | 技能侧 Markdown 转报告卡片 CLI | 删除本地硬编码字面量 `FEISHU_HARD_MAX_BYTES = 30_720`、`FEISHU_HARD_MAX_ELEMENTS = 200`、`FEISHU_HARD_MAX_TABLES = 5`，直接从 `load_renderer_module()` 读取共享常量 `FEISHU_CARD_MAX_BYTES`、`FEISHU_CARD_MAX_ELEMENTS`、`FEISHU_CARD_TABLE_LIMIT`。 |
| `scripts/dalton/data_assets/scripts/feishu_send_card.py:28-428, 507-530, 560-1020, 1214-1225` | 宿主机/数据任务容器发卡脚本 | **删去约 940 行渲染与拆卡副本**及 `main()` 第 1214–1224 行重复的 1.0 卡片升级字典；仅当脚本目录末四级匹配 `("scripts", "dalton", "data_assets", "scripts")` 时按固定相对路径 `parents[4] / "plugins/dalton/skills/dalton-conventions/scripts/render_card.py"` 加载仓库源文件，其余情况一律只加载同目录 `render_card.py`（缺文件时直接报错、不回退到仓库）并重导出渲染/拆卡符号；保留 token 获取、图片上传、HTTP 发卡、Discord 镜像、tmpfs outbox 暂存与 CLI。 |
| `scripts/dalton/ai_finance_reports.py:66, 127-177` | AI 金融日报宿主机报告模块 | 将第 66 行 `_OVERLAY_CARD` 从 `data_assets/scripts/feishu_send_card.py` 改为固定相对路径 `Path(__file__).resolve().parents[2] / "plugins" / "dalton" / "skills" / "dalton-conventions" / "scripts" / "render_card.py"`，继续满足中立 `cwd` 下零 `src.*` 导入（`tests/unit/dalton/test_ai_finance_reports.py:584-609`）。 |
| `scripts/dalton/seed_openclaw_data.sh:125-128, 610-613, 688-703` | 数据任务工作区种子部署脚本 | 当 `DEPLOYMENT_PROFILE != "core"`（由 `src.dalton.profile.resolve_profile` 解析）且唯一源文件与 `feishu_send_card.py` 存在时，在 `--apply` 复制 `scripts/feishu_send_card.py` **之前**先将唯一源文件原子安装到 `${TARGET_DIR}/scripts/render_card.py`（`--dry-run` 同步预览，`core` 形态跳过）。 |
| `scripts/dalton/ops/prod/check_data_assets_drift.py:39-41, 134-198` | Everflow 生产部署后数据工作区漂移巡检（与 `scripts/standalone/` 分离） | 在 `_collect_seed_generated_signatures` 中，先初始化 `expected: dict[str, tuple[str, str]] = {}` 并用现有的 `root = repo_root or _infer_repo_root(repo_dir)` 拼出唯一源文件路径；当 `"scripts" in subdirs` 且 `(repo_dir / "scripts" / "feishu_send_card.py").is_file()` 且唯一源文件存在时，将 `expected["scripts/render_card.py"] = _file_signature(...)` 写入最终返回字典；第 147–148 行（`"skills" not in subdirs`）及后续三处提前返回（第 150–151、153–154、156–157 行）一律改为 `return expected` 而非 `return {}`；第 159 行改为往同一个 `expected` 里填 Antigravity 条目，不重新赋值。 |
| `docs/dalton/OPERATIONS.md:117` | 运维手册 | 在数据任务运行副本同步条目中补充 `scripts/render_card.py` 由 `seed_openclaw_data.sh` 先于 `feishu_send_card.py` 自动安装、回退时从回退后的仓库重跑一次 `seed_openclaw_data.sh --apply` 的说明。 |

### 3.2 后端与插件调用方（全部经 `src.dalton.channels.feishu.cards` 导入，共 5 个文件，零代码改动）

- `src/dalton/channels/feishu/__init__.py:57-81`：`FeishuCardSender`（挂载在 `CapabilityId.CHANNEL_FEISHU` 上）延迟导入 `is_feishu_card_within_envelope`、`FeishuCardError`、`split_feishu_card_to_chunks`、`extract_feishu_cards_body_fingerprint` —— **不改**。
- `src/dalton/notify/card_validate.py:22-25`：导入 `FEISHU_CARD_MAX_BYTES`、`FEISHU_CARD_MAX_ELEMENTS` —— **不改**。
- `src/dalton/data_jobs/notification_payloads.py:22`：导入 `_upgrade_card_envelope_if_needed` —— **不改**。
- `plugins/dalton_data/backend/tools/market_digest_output_tools.py:28-33`：导入 `extract_feishu_cards_body_fingerprint`、`is_feishu_card_within_envelope`、`markdown_to_card_chunks`、`markdown_to_card_elements` —— **不改**。
- `plugins/dalton_data/data_jobs/builders.py:22-28`：导入 `FeishuCardError`、`extract_markdown_h1_title`、`is_feishu_card_within_envelope`、`markdown_to_card_chunks`、`markdown_to_card_elements` —— **不改**。

### 3.3 其余技能沙箱调用方（全部直接或经 `card_io.py` 加载 `render_card.py`，共 11 个文件，零代码改动）

- `plugins/dalton/skills/dalton-conventions/scripts/card_io.py:40-72, 216-270`（`find_renderer`、`load_renderer_module`、`render_markdown`）—— **不改**。
- `plugins/dalton/skills/dalton-ai-chain-daily/scripts/ai_chain_cli.py:204-212, 632-633` —— **不改**。
- `plugins/dalton/skills/dalton-bullbear-tracker/scripts/tracker_card.py:41-49, 255-258` —— **不改**。
- `plugins/dalton/skills/dalton-china-consumer-weekly/scripts/china_consumer_weekly.py:1283, 1328` —— **不改**。
- `plugins/dalton/skills/dalton-global-consumer-weekly/scripts/global_consumer_weekly.py:1280, 1374` —— **不改**。
- `plugins/dalton/skills/dalton-tob-industry-weekly/scripts/tob_industry_weekly.py:428, 781` —— **不改**。
- `plugins/dalton/skills/dalton-humanoid-robot-weekly/scripts/humanoid_robot_weekly.py:256, 457` —— **不改**。
- `plugins/dalton/skills/dalton-us-weekly-movers/scripts/us_weekly_movers_cli.py:691` —— **不改**。
- `plugins/dalton/skills/dalton-vip-news-alert/scripts/vip_news_alert.py:1526, 1571` —— **不改**。
- `plugins/dalton/skills/dalton-x-accounts-daily/scripts/x_accounts_daily.py:606` —— **不改**。
- `plugins/dalton/skills/dalton-daily-filing-alert/scripts/daily_filing_alert.py:1043-1045` —— **不改**。

### 3.4 其余宿主机数据任务调用方（全部经 `feishu_send_card.py` CLI 或重导出符号调用，共 7 个文件，零代码改动）

- `scripts/dalton/data_assets/scripts/cron_command_tasks.py:555-573`：动态加载 `feishu_send_card.split_feishu_card_to_chunks` —— **不改**。
- `scripts/dalton/data_assets/scripts/token_weekly_usage_tracker.py:1386-1400`：动态加载 `feishu_send_card.split_feishu_card_to_chunks` —— **不改**。
- `scripts/dalton/data_assets/scripts/eve_tracking_mirror.py:300-306`：导入 `feishu_send_card.markdown_to_card_elements` —— **不改**。
- `scripts/dalton/data_assets/scripts/semi_rescue_alert.py:54`：子进程调用 `scripts/feishu_send_card.py` —— **不改**。
- `scripts/dalton/data_assets/scripts/sentiment_dashboard_digest.sh:66-69`：CLI 调用 `scripts/feishu_send_card.py` —— **不改**。
- `scripts/dalton/data_assets/scripts/softbank_nav_monitor.py:437`：CLI 调用 `scripts/feishu_send_card.py` —— **不改**。
- `scripts/dalton/data_assets/scripts/tsmc_adr_premium.py:297`：CLI 调用 `scripts/feishu_send_card.py` —— **不改**。
- （附注：`src/dalton/settings.py:2096` 与 `web/src/pages/Settings/panels/dalton/DaltonDeploymentCredentialsPanel.tsx:230` 中的 `feishu_send_card_timeout` 为通道发卡超时配置键命名，与卡片渲染实现无关，不涉及改动。）

### 3.5 测试调用方（需配合调整 6 个文件，其余全部原样回归）

- `integrations/dalton-channel-gateway/test/feishu.test.ts:6234-6244`：正则读取常量源文件的路径从 `../../src/dalton/channels/feishu/cards.py` 改为 `../../plugins/dalton/skills/dalton-conventions/scripts/render_card.py`。
- `tests/unit/dalton/test_feishu_card_renderer_parity.py:30-233`：删去测试文件内第 30–188 行的历史内联拷贝 `_old_markdown_to_card_elements`；步骤 1 显式断言统一后的 4 项预期变化（首节前导语保留、折叠续段保持收起、脚注续段保持灰色小字、超长表格行改为跨卡续表）及后端门面与技能源同源；步骤 2 再加入宿主机入口（仓库固定路径与工作区同目录路径，以及工作区缺同目录 `render_card.py` 时直接报错不回退）的等价与失败断言。
- `tests/unit/dalton/test_data_task_notifications.py:5412-5428, 5647-5663`：将后端与 `feishu_send_card.py` 的 >30 KB 单行表格断言从「截断并带 `（本行过长已截断）`」更新为「跨多张卡无损续表、每卡重复表头且满足包络上限」。
- `tests/unit/dalton/test_md_to_report_cards.py:455-536`：补充 `RenderError` 同时满足 `.status == "table_unfit"` 与 `.code == "card_limit_exceeded"` 断言，以及 `md_to_report_cards` 三项硬上限与共享渲染模块常量一致的断言。
- `tests/unit/dalton/test_feishu_card_sender_plugin.py:67`：核对 `FeishuCardSender.split_card` 捕获 `RenderError` 时返回 `"card_limit_exceeded"` 行为不变。
- `tests/unit/dalton/test_data_assets_versioned.py:865-870, 1086-1106`：断言 Everflow 种子同步按「先 `render_card.py` 后 `feishu_send_card.py`」安装后 `scripts/render_card.py` 存在且漂移检查（含 `--subdirs scripts`）为 `matched`、`var_only == []` 仍然成立，`core` 形态下不生成 `scripts/render_card.py`。

---

## 4. 分步实施计划

按「后端/技能收拢」与「宿主机数据任务收拢」两段职责边界拆为 2 步，按步骤 1 → 步骤 2 顺序各自独立过测并单独合并。

### 步骤 1：定稿唯一源 `render_card.py`、切换后端 `cards.py` 薄门面并更新等价测试

- **改动文件**：
  1. `plugins/dalton/skills/dalton-conventions/scripts/render_card.py`（合入 §1.2 全部选定规则与 `RenderError(FeishuCardError)` 异常规格，维持顶层 + `action.actions` 元素计数，`card_markdown` 不隐式调用，删除死代码 `_truncate_table_row_to_fit`）
  2. `src/dalton/channels/feishu/cards.py`（改为 `load_skill_module` 薄门面）
  3. `plugins/dalton/skills/dalton-bullbear-tracker/scripts/md_to_report_cards.py`（三项硬上限改为直接读共享渲染模块常量）
  4. `integrations/dalton-channel-gateway/test/feishu.test.ts`（更新第 6242 行常量核对路径至 `render_card.py`）
  5. `tests/unit/dalton/test_feishu_card_renderer_parity.py`（清理内联旧拷贝，显式断言导语保留、折叠续段收起、脚注续段灰色小字、超长表格行改为续表 4 项预期变化，以及后端与技能入口等价）
  6. `tests/unit/dalton/test_data_task_notifications.py`（更新第 5412–5428 行后端超长单行表格断言为无损续表）
  7. `tests/unit/dalton/test_md_to_report_cards.py`（补充 `RenderError` 同时满足 `.status == "table_unfit"` 与 `.code == "card_limit_exceeded"` 断言）
  8. `tests/unit/dalton/test_feishu_card_sender_plugin.py`（核对 `FeishuCardSender.split_card` 捕获 `RenderError` 时返回 `"card_limit_exceeded"` 行为不变）

### 步骤 2：收拢宿主机 `feishu_send_card.py`、`ai_finance_reports.py` 与工作区种子同步

- **改动文件**：
  1. `scripts/dalton/data_assets/scripts/feishu_send_card.py`（删除纯渲染/拆卡副本及 `main()` 重复的 1.0 升级字典；仅当脚本目录末四级为 `("scripts", "dalton", "data_assets", "scripts")` 时按固定相对路径读仓库 `render_card.py`，其余一律只读同目录 `render_card.py`、缺文件直接报错不回退）
  2. `scripts/dalton/ai_finance_reports.py`（`_OVERLAY_CARD` 按固定相对路径直连 `render_card.py`）
  3. `scripts/dalton/seed_openclaw_data.sh`（非 `core` 形态下先装 `scripts/render_card.py`、再装 `scripts/feishu_send_card.py`）
  4. `scripts/dalton/ops/prod/check_data_assets_drift.py`（用现有 `repo_root` / `_infer_repo_root` 拼出源路径将 `scripts/render_card.py` 签名写入 `expected`，第 147–148、150–151、153–154、156–157 行提前返回均改为 `return expected`）
  5. `docs/dalton/OPERATIONS.md`（同步第 117 行安装顺序与回退重跑 `seed_openclaw_data.sh --apply` 说明）
  6. `tests/unit/dalton/test_feishu_card_renderer_parity.py`（加入宿主机仓库入口、工作区同目录入口、工作区缺渲染器直接报错及 `ai_finance_reports` 的测试）
  7. `tests/unit/dalton/test_data_task_notifications.py`（更新第 5647–5663 行脚本侧超长单行表格断言为无损续表）
  8. `tests/unit/dalton/test_data_assets_versioned.py`（补充安装顺序、`--subdirs scripts` 漂移检查匹配、`var_only == []` 成立与 Core 跳过断言）

---

## 5. 验收方法与测试命令

### 5.1 三个运行环境卡片数组等价、真实运行器挂载验收与真卡对比

准备同一份覆盖全部曾分叉规则的验收稿 `/tmp/verify_feishu_card_single_source.md`（含 `# 市场晨报验收` + `> 窗口与口径副标题`、**首个 `##` 之前的无标题导语段**、单列表格与超长表格行、`## 长尾明细（折叠）` 折叠节、`## 📝 来源` 灰色小字脚注节）：

1. **三端解析出的整组分片（全部卡片数组）结构等价校验**：
   - 使用同一份**已经预处理过的 Markdown 字符串**与相同参数（`title` / `subtitle` / `header_template`），分别从三端拿到整组分片并统一归一化为 Python `list[dict]` 卡片数组（比较全部卡片分片，不做单卡文本 `diff`，不把 `md_to_report_cards.py` 的额外预处理算进比较）：
     - **后端进程**：直接调用 `src.dalton.channels.feishu.cards.markdown_to_card_chunks(...)`；
     - **技能沙箱**：在沙箱内直接调用 `.agents/skills/dalton-conventions/scripts/render_card.py` 的 `markdown_to_card_chunks(...)`；
     - **数据任务容器（真实运行器挂载验收）**：先在宿主机执行 `bash scripts/dalton/seed_openclaw_data.sh --apply` 将 `scripts/render_card.py` 与 `scripts/feishu_send_card.py` 安装到 `var/dalton/openclaw-data/`，把同一份已预处理字符串写入宿主机挂载目录 `var/dalton/openclaw-data/tmp/verify_sample.md`（容器内即 `<container_workspace_dir>/tmp/verify_sample.md`），再通过真实数据任务容器运行器（按 `src/dalton/data_jobs/task_config.py:94-103` 读取实际 `container_workspace_dir`，Everflow 取值见 `plugins/dalton_data/data_jobs/workspace.dalton.yaml:6`，挂载 `host_data_root` 至 `<container_workspace_dir>:rw`）执行 `command_argv = ["sh", "-c", "python3 <container_workspace_dir>/scripts/feishu_send_card.py --title 市场晨报验收 --file <container_workspace_dir>/tmp/verify_sample.md --dry-run > <container_workspace_dir>/tmp/out_datatask.json"]`（运行器用 `create_subprocess_exec` 不经过 shell，重定向必须由 `sh -c` 完成）。因运行器只保留最后 16 KiB 日志（`src/dalton/data_jobs/container_runner.py:40`），必须将 `--dry-run` 完整输出写入挂载目录内的文件，再从宿主机 `var/dalton/openclaw-data/tmp/out_datatask.json` `json.loads` 读出整组分片数组（单卡结果包成 `[card]`）。
   - 断言三端解析出的整组分片数组 `cards_backend == cards_sandbox == cards_datatask` 完全相等。
2. **三环境各发一张真实飞书卡片对比客户端渲染结果**（投递至验收人飞书私聊 `feishu:user:ou_xxx` 或指定测试群 `feishu:chat:oc_xxx`）：
   - **后端**：将后端生成的卡片数组传入 `dalton_card_push` 经渠道网关发出（标题注 `【后端验收】市场晨报验收`）。
   - **技能沙箱**：在沙箱所属回合运行技能渲染脚本生成卡片数组后，调用 `dalton_card_push`（或测试自动化回合调用 `automation_report(action="submit", material="yes", cards=...)`）发出（标题注 `【技能沙箱验收】市场晨报验收`），确认 `delivery_confirmed=true`。
   - **数据任务容器**：通过真实数据任务运行器触发一次走工作区 `<container_workspace_dir>/scripts/feishu_send_card.py` outbox 链路的任务运行（或执行宿主机工作区 `var/dalton/openclaw-data/scripts/feishu_send_card.py --chat-id <测试目标> --title "【数据任务验收】市场晨报验收" --file /tmp/verify_feishu_card_single_source.md --json`）发出。
   - **飞书客户端逐项核对**：三张卡片均正常展示 `indigo` 标题栏、「市场晨报」蓝色标签、副标题、首节前导语不丢失、表格对齐正常、`长尾明细` 面板（含续段）默认收起可展开、底部 `来源`（含续段）为灰色小字 `notation` 且末尾无多余分割线。

### 5.2 定向测试与静态检查命令（逐条前台运行）

```bash
# 1. Ruff 静态检查
.venv/bin/ruff check --select F821,F841,F811,F401 \
  plugins/dalton/skills/dalton-conventions/scripts/render_card.py \
  plugins/dalton/skills/dalton-bullbear-tracker/scripts/md_to_report_cards.py \
  src/dalton/channels/feishu/ \
  scripts/dalton/ai_finance_reports.py \
  scripts/dalton/data_assets/scripts/feishu_send_card.py \
  scripts/dalton/ops/prod/check_data_assets_drift.py

# 2. 渲染器等价、技能拆卡与渠道卡片发送器单测
.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 \
  tests/unit/dalton/test_feishu_card_renderer_parity.py \
  tests/unit/dalton/test_md_to_report_cards.py \
  tests/unit/dalton/test_feishu_card_sender_plugin.py \
  tests/unit/dalton/test_card_validate.py

# 3. 晨晚报恢复、数据任务通知拆卡、AI 金融日报与 Token 周报拆卡回归
.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 \
  tests/unit/dalton/test_market_digest_output_tools.py \
  tests/unit/dalton/test_data_task_notifications.py \
  tests/unit/dalton/test_ai_finance_reports.py \
  tests/unit/dalton/test_weekly_token_usage.py

# 4. Bull/Bear 卡片快照、VIP 新闻、每日申报与各报告技能卡片回归
.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 \
  tests/unit/dalton/test_bullbear_tracker_skill.py \
  tests/unit/dalton/test_agentturn_vip_news.py \
  tests/unit/dalton/test_agentturn_daily_filing.py \
  tests/unit/dalton/test_agentturn_family1.py \
  tests/unit/dalton/test_agentturn_family2b.py \
  tests/unit/dalton/test_agentturn_tob.py

# 5. 数据资产安装顺序、漂移检查与独立核心打包门禁单测
.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 \
  tests/unit/dalton/test_data_assets_versioned.py

# 6. 渠道网关包络常量同步锁单测
cd integrations/dalton-channel-gateway && pnpm exec vitest run test/feishu.test.ts -t "Feishu card envelope constants parity"
```

---

## 6. 风险与应对

1. **晨晚报批次在部署切换点的一次性 `report_conflict`**：
   - **风险**：`market_digest_output`（`plugins/dalton_data/backend/tools/market_digest_output_tools.py:747-771`）在收尾恢复时会用当前渲染器重算已保存 Markdown 的卡片哈希与正文指纹并与已提交批次核对，冲突只会出现在「改版前已提交、改版后才收尾」的同一次执行里。
   - **应对**：生产部署脚本（`scripts/dalton/ops/prod/deploy_main.sh` 的 `_wait_running_automations_before_host_restart`，第 9257 行定义、第 10375 行调用，等待有上限）在重启前会先等待运行中的定时任务结束，按正常部署脚本执行不会遇到该冲突，不另设固定禁发时段。万一出现异常中断后跨部署收尾报 `report_conflict`，此时卡片已经送达、仅归档步骤报冲突，由 lead 手动处理，按不要重犯清单第 18 条不为它写兼容逻辑。
2. **数据任务容器与宿主机工作区脚本同步及回退一致性**：
   - **风险**：数据任务容器将 `var/dalton/openclaw-data` 挂载到运行器实际的 `container_workspace_dir`（由 `src/dalton/data_jobs/task_config.py:94-103` 解析，Everflow 取值见 `plugins/dalton_data/data_jobs/workspace.dalton.yaml:6`，绑定逻辑见 `src/dalton/data_jobs/container_runner.py:50, 130`），宿主机守护进程也直接执行 `var/dalton/openclaw-data/scripts/`（`scripts/dalton/ops/prod/host_task_daemon.py:111`）。若先更新了工作区 `feishu_send_card.py` 而同目录 `render_card.py` 尚未写入，运行中的任务会因缺渲染器直接报错。
   - **应对**：工作区 `feishu_send_card.py` 只读同目录 `render_card.py`、缺文件时直接报明确错误且不回退到仓库（#984 在 `src/dalton/data_jobs/container_runner.py:135` 的挂载继续专供 `/app/src` 下的 `market_calendar`）；`seed_openclaw_data.sh` 严格按**先装 `render_card.py`、再装 `feishu_send_card.py`** 顺序原子落盘，并由 `check_data_assets_drift.py` 巡检；回退时只需从回退后的仓库重跑一次 `seed_openclaw_data.sh --apply`（旧脚本不加载残留的 `render_card.py`）。
3. **技能沙箱里的相对路径加载与符号链接拦截**：
   - **风险**：① 沙箱同步器 `src/harness/core/sandbox/skill_sync.py:226-230` 与 `plugins/dalton/skills/dalton-conventions/scripts/card_io.py:55` 均拒绝符号链接；② 沙箱内仅同步当前激活技能及其 `SKILL.md` 中 `depends_on_skills` 声明的依赖技能。
   - **应对**：`plugins/dalton/skills/dalton-conventions/scripts/render_card.py` 保持真实普通文件且纯标准库；已核实全部 50 个 Dalton 技能的 `SKILL.md` 均声明了 `depends_on_skills: [..., dalton-conventions, ...]`。
4. **独立核心安装（Standalone Core）兼容性与零专有信息泄露门禁**：
   - **风险**：独立核心发布包通过 `scripts/standalone/package_release.sh:202` 打包 `plugins/dalton`，按 `scripts/standalone/release_exclusions.py:155-224` 剔除 `plugins/dalton_data`、`everflow_only` 技能及 `scripts/dalton/data_assets/everflow_only.txt:15`（含 `feishu_send_card.py`），并扫描全包专有词与被裁剪技能名；且 `docker-compose.core.yml:239-244` 不挂载宿主机 `./plugins`，后端容器读取镜像内 `/app/plugins/`。
   - **应对**：`render_card.py` 零专有词、零被裁剪技能名、零宿主机路径；`scripts/dalton/Dockerfile.dalton:179` 与 `deploy/Dockerfile.backend:144` 均已 `COPY plugins/ plugins/`；`seed_openclaw_data.sh` 仅在 `src.dalton.profile` 非 `core` 时安装 `scripts/render_card.py`，由 `tests/unit/dalton/test_data_assets_versioned.py:884` 端到端把关。
