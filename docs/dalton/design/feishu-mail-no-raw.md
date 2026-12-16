# 晨晚报飞书邮件结构化读取改造设计

> **状态**：设计定稿 r3（2026-12-16）  
> **前置实测结论**：飞书 `POST .../messages/batch_get`（`format=full` 或省略）及 `GET .../messages/{id}` 均返回 17 个结构化字段：`attachments`、`body_calendar`、`body_html`、`body_plain_text`、`folder_id`、`head_from{mail_address,name}`、`internal_date`、`label_ids`、`message_id`、`message_state`、`references`、`reply_to`、`security_level`、`smtp_message_id`、`subject`、`thread_id`、`to`；`format=raw` 返回 400（code `99992402`）。本设计将采集链路切换为直接消费上述结构化字段与附件下载接口（`body_calendar` 跳过）。

---

## 1. 现有依赖与飞书结构化字段对照

| 依赖项 | 代码位置 | 飞书等价字段 | 缺口与受影响范围 |
|---|---|---|---|
| **去重键 `Message-ID`** | `feishu_mail_ingest.py:262-270, 1815-1816`<br>`funda_ai.py:173, 185`<br>`market_digest_cli.py:758-763` | `smtp_message_id` | 等价覆盖；写入载荷时统一为 `<id>` 形式，与存量 `message:` 别名一致。缺失时沿用 `sha256:` 兜底。 |
| **白名单与发件人：`From` / `Reply-To` / `X-Original-From` / `Date`** | `feishu_mail_ingest.py:1793-1810, 1891-1935`<br>`funda_ai.py:50-56, 167-170`<br>`market_digest_cli.py:1910-1911` | `From` → `head_from`<br>`Reply-To` → `reply_to`<br>`Date` → `internal_date` | 直投个人/公共飞书邮箱的卖方邮件与 FUNDA 均命中 `head_from`；保留 `Reply-To` 的转发命中 `reply_to`；FUNDA 另有正文前 8192 字符转发头正则。仅同时改写 `From` 且清空 `Reply-To` 的少数转发链受缺 `X-Original-From` 影响。日期改用 `internal_date`（UTC）：跨 UTC 零点的延迟转发邮件，其 `documents.date` 可能差 1 天，按此接受。 |
| **FUNDA `X-Mailgun-Variables` 与 `article_url`** | `funda_ai.py:89-111, 157-216` | `article_url` → `body_html` / `body_plain_text`<br>`X-Mailgun-Variables` → 走标题回退 | 仅涉及 `fundaai@substack.com`。`article_url` 继续从 `body_html` 与正文抽取，抽不到沿用 `url=None`。事务邮件沿用 `mail_category()` 既有标题回退，切流后首个班次人工抽查 1 封事务邮件的分类结果。 |
| **MIME 树、正文与图片** | `feishu_mail_ingest.py:1732-1751, 1811-1831`<br>`research_image_ingest.py:233-252, 390-465`<br>`funda_ai.py:218-276` | `body_plain_text`、`body_html`、`attachments[]` + `attachments/download_url` | 附件直接映射为 `_mime_payload` 图片部件，复用 `gmail_items()` 的 CID、宽高与 `alt` 绑定及 `decoration()` 过滤。 |
| **`funda_ai.Store.capture` 归档** | `funda_ai.py:157-216`<br>`market_digest_cli.py:1723-1744` | 重建 `_mime_payload` JSON | `Store.capture` 原生支持 `raw=None` 存 `.json`（与实时 Gmail 路径一致）；修正飞书回执前缀与 `.json` 入队类型。 |

---

## 2. 改造方案

### 2.1 单一数据源的共用编解码模块

飞书正文 Base64URL 解码与地址格式化只保留一份纯标准库源文件 **`src/dalton/integrations/feishu_mail_codec.py`**（零第三方依赖），供后端与宿主机脚本共用：
- 导出函数：
  - `pad_b64url(raw_b64url) -> str`：去除空白并补齐 Base64URL 尾部 `=`，供 `base64.urlsafe_b64decode` 直接解码。
  - `decode_feishu_b64_text(raw_text, *, is_html=False) -> str`：解码飞书 `body_plain_text` / `body_html`（兼容明文 HTML/文本）。
  - `format_feishu_address(entry) -> tuple[str, str]`：用标准库 `email.headerregistry.Address` 拼成 `显示名 <地址>`（含逗号等特殊字符时自动加引号，非 ASCII 显示名保持原字符，确保 `priority_senders` 匹配生效；仅地址或地址无法解析时返回 `addr`），返回 `(display_header, lower_addr)`。
  - `format_feishu_address_list(raw) -> str`：兼容单对象或列表，输出逗号分隔的地址串。
- 两侧加载方式：
  - **后端（`src/dalton/integrations/google_mail.py`）**：直接 `from src.dalton.integrations.feishu_mail_codec import ...`。
  - **宿主机脚本（`scripts/dalton/research_runtime/scripts/feishu_mail_ingest.py`）**：按仓库既有模式（同 `feishu_mail_uds_proxy.py:67-71`、`redaction.py:23-32`），经 `importlib.util.spec_from_file_location` 加载 `Path(__file__).resolve().parents[4] / "src" / "dalton" / "integrations" / "feishu_mail_codec.py"`（`PYTHONPATH` 含仓库根时直接导入）。

### 2.2 重建 `mail` 字典与同构 `_mime_payload`

`feishu_mail_ingest.py` 实现 `parse_feishu_message(detail, *, mailbox_key, feishu_message_id)` 替换 `parse_feishu_raw_message`，直接消费飞书实测 17 字段中的有效项：
- **必填校验**：保留 `missing_internal_date`（`internal_date` 缺失或非正整数）与 `empty_body`（正文提取结果为空）；移除已停用的原件错误码（`missing_raw_eml`、`invalid_raw_base64url`、`empty_raw_eml`、`eml_parse_failed`）与 `_raw_eml_bytes` 暂存编解码。
- **头映射（仅使用实测字段）**：
  - `From`：`format_feishu_address(detail.get("head_from"))[0]`，例如 `Analyst A <analyst@broker.com>`。
  - `To` / `Reply-To`：`format_feishu_address_list(detail.get("to"))`、`format_feishu_address_list(detail.get("reply_to"))`。
  - `Subject`：`str(detail.get("subject") or "").strip()`。
  - `Date`：`email.utils.format_datetime(datetime.fromtimestamp(internal_date_ms / 1000.0, tz=timezone.utc))`（带 `+0000` 时区）。
  - `Message-ID`：读取 `smtp_message_id` 后统一包装为 `<id>`（缺尖括号时补上），供 `funda_ai.Store.capture` 生成与存量一致的 `message:<id>` 别名；同时经 `compute_mail_dedupe_key()` 产出 `rfc:<norm_id>` 去重键。
- **正文提取**：调用 `decode_feishu_b64_text` 解码 `body_plain_text` 与 `body_html`；沿用现有优先级（`plain` 非空取 `plain`，否则走 `html_to_text_canonical(html)`）；`canonicalize_body_for_hash` 与 `canonical_body_sha256` 保持原样。
- **附件只放一处（复用 `gmail_items()`）**：
  - 凡附件文件名后缀为 `.png/.jpg/.jpeg/.webp/.gif`、`mime_type` 以 `image/` 开头，或带 `cid` 且文件名无后缀，作为 `image/*` 节点写入 `_mime_payload.payload.parts`（有 `cid` 时附 `Content-ID: <cid>`）：
    - 附件 `body` 非空时：只写入 `body: {"data": pad_b64url(att["body"])}`，由现有读取器直接 `urlsafe_b64decode`。
    - 附件 `body` 为空时：只写入 `body: {"attachmentId": att_id}`，由现有 `feishu_items()` 转为下载代理项，经 UDS 代理调 `get_attachment_download_url` 取字节。
  - 外层 `_feishu_attachments` 跳过已写入 `_mime_payload` 的附件。`research_image_ingest.py` 沿用既有 `gmail_items()` 自动完成 CID、宽高、`alt` 绑定与 `decoration()` 过滤，同时保持存量 `kind='gmail'` / `kind='feishu'` / `kind='file'` 队列读取不变。

```python
{
    "id": f"feishu:{mailbox_key}:{feishu_message_id}",
    "from": from_addr,            # "Analyst A <analyst@broker.com>"
    "subject": subject,
    "date": date_header,          # UTC RFC 2822
    "body": body,
    "rfc_message_id": norm_rfc,
    "dedupe_key": dedupe_key,
    "body_sha256": body_sha,
    "internal_date_ms": internal_date_ms,
    "_mime_payload": {
        "id": f"feishu:{mailbox_key}:{feishu_message_id}",
        "internalDate": str(internal_date_ms),
        "payload": {
            "mimeType": "multipart/mixed",
            "filename": "",
            "headers": [          # 仅保留非空项；Message-ID 统一带尖括号 <id>
                {"name": "From", "value": from_addr},
                {"name": "To", "value": to_header},
                {"name": "Reply-To", "value": reply_to_header},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": date_header},
                {"name": "Message-ID", "value": bracketed_mid},
            ],
            "body": {},
            "parts": [
                # plain 非空 -> text/plain (body.data 为补齐 = 的 Base64URL)
                # html  非空 -> text/html  (body.data 为补齐 = 的 Base64URL)
                # 图片附件   -> image/*    (有字节写 body.data；无字节写 body.attachmentId)
            ],
        },
    },
    "_feishu_mailbox_key": mailbox_key,
    "_feishu_message_id": feishu_message_id,
    "_feishu_attachments": remaining_attachments,  # 仅含未写入 mime parts 的附件
    "_x_original_from": "",
    "_reply_to": reply_to_header,
}
```

### 2.3 下游归档与个人邮件清理

- **FUNDA 归档（`scripts/dalton/research_runtime/scripts/funda_ai.py`）**：
  - `Store.capture()` 沿用 `raw=None` 保存 `originals/<sha>.json`（mbox 导入的 `.eml` 路径保持原样）；回执键对 `feishu:` 前缀直接使用 `mail['id']`（`feishu:<mb>:<id>`）。
  - `enqueue_images_for_doc()` 在 `original_file` 后缀为 `.json`（非 `.eml`）时统一以 `kind='feishu'` 入队，确保纯 HTTPS 外链图与飞书附件图均可由图片 worker 抓取。
- **个人邮件搜索（`src/dalton/integrations/google_mail.py`、`feishu_mail.py`）**：
  - 删除 `parse_feishu_mail_message()` 中优先读取 `raw` 的分支，改调共用模块 `feishu_mail_codec`，保持个人搜索发件人候选仅使用 `head_from`（语义不变）。
  - 删除 `feishu_mail.py` 中仅服务该分支的 `decode_feishu_raw_eml` 并更新 `_batch_get_single_message` 文档字符串。

---

## 3. 缺失原件信息的处理决策

| 信息项 | 推荐做法 | 备选方案及取舍 |
|---|---|---|
| **FUNDA `article_url`** | **方案 A（推荐）**：直接由 `body_html` / `body_plain_text` 抽取原链接，抽不到时沿用 `url=None`（去重由 `message:<id>` 与 `body:<sha>` 保障）。 | 方案 B（Substack RSS 按标题反查，引入外网与误配风险）；方案 C（另接 IMAP，凭据与审计代价高）。 |
| **FUNDA `X-Mailgun-Variables`** | **方案 A（推荐）**：沿用 `funda_ai.mail_category()` 既有标题回退，切流后首个班次人工抽查 1 封事务邮件的分类结果。 | 方案 B（另接 IMAP 取原件，为单个私有头引入第二套协议代价过高）。 |
| **转发头 `X-Original-From`** | **方案 A（推荐）**：使用 `head_from` + `reply_to` 匹配白名单（FUNDA 保留正文前 8192 字符转发头正则）；抽查发现改写 `From` 且清空 `Reply-To` 的卖方时直接改为飞书直收。 | 方案 B（正文扫 `From:` 域名，易将内部引用误入库）；方案 C（IMAP）。 |

---

## 4. 切流标准与操作手册对齐

生产当前运行 `DALTON_MAIL_INGEST_BACKEND=shadow_compare`（个人与公共双邮箱均已连通），切流目标为双邮箱生产模式 **`feishu_mail`**（异常回退至 `shadow_compare`、`legacy_gws` 或 `legacy_gws_plus_feishu_public`）。现有影子对账代码与探针（`gws_migration_probe.py`）原样保留。

- **切流条件（2027 年 1 月无论如何完成切换）**：
  1. 连续 **2 个班次**（含早、晚两条定时日程各至少 1 次），飞书个人邮箱（`user`）与公共邮箱（`public`）均完整扫描；
  2. 两个班次失败读取均为 `0`（零 `empty_body`、`missing_internal_date` 或接口报错），每封邮件正文非空、附件均可正常读取；
  3. lead 查看两班报告后，手动切换 `.env` 为 `DALTON_MAIL_INGEST_BACKEND=feishu_mail` 并按 `OPERATIONS.md §9.3` 重建后端；影子模式下飞书邮件不归档，切流后首个班次由 lead 人工抽查飞书读到并保存的邮件（归档结构化 `.json` 与正文，含 1 封 FUNDA 事务邮件分类），有缺失即回退到 `shadow_compare`。
- **操作手册（`docs/dalton/OPERATIONS.md` §9）**：更新主路线为 `shadow_compare` → `feishu_mail`，§9.1–§9.2 同步上述连续 2 班验收，人工抽查写在 §9.4 第 3 项，§9.3–§9.5 切换与核对目标更新为 `feishu_mail`，回退更新为 `shadow_compare` / `legacy_gws`。

---

## 5. 分步开发计划与验收命令

共 3 步，每步约 1 小时、7 个文件以内，按 1 → 2 → 3 顺序独立合并。

### 步骤 1：归档、图片消费者与后端个人邮件清理（7 个文件）

- **改动文件**：
  1. `src/dalton/integrations/feishu_mail_codec.py`（新增纯标准库共用解码与地址格式化）
  2. `src/dalton/integrations/feishu_mail.py`（删 `decode_feishu_raw_eml`、更新 `_batch_get_single_message` 文档字符串）
  3. `src/dalton/integrations/google_mail.py`（删 `parse_feishu_mail_message` 优先 `raw` 分支，改调 `feishu_mail_codec`；发件人候选语义保持不变）
  4. `scripts/dalton/research_runtime/scripts/funda_ai.py`（飞书回执前缀 `feishu:<mb>:<id>`、`.json` 原件以 `kind='feishu'` 入队）
  5. `tests/unit/dalton/test_feishu_mail_and_batch2_s1.py`
  6. `tests/unit/dalton/test_personal_mail_tools.py`
  7. `tests/unit/dalton/test_research_image_ingest.py`（覆盖 FUNDA `.json` 入队与存量队列读取回归）
- **验收命令**：
  ```bash
  .venv/bin/ruff check --select F821,F841,F811,F401 \
    src/dalton/integrations/ scripts/dalton/research_runtime/scripts/funda_ai.py
  .venv/bin/python -m pytest -q -p no:cacheprovider -n 2 \
    tests/unit/dalton/test_feishu_mail_and_batch2_s1.py \
    tests/unit/dalton/test_personal_mail_tools.py \
    tests/unit/dalton/test_research_image_ingest.py
  ```

### 步骤 2：结构化解析切换及 4 处调用点（7 个文件，步骤 1 之后）

- **改动文件**：
  1. `scripts/dalton/research_runtime/scripts/feishu_mail_ingest.py`（加载 `feishu_mail_codec.py`，实现 `parse_feishu_message`，附件单放一处、`<id>` 规范化 `Message-ID`、清理原件错误码与 `_raw_eml_bytes` 暂存逻辑；影子对账主逻辑与 `SHADOW_COMPARE_RULES_VERSION` 保持原样）
  2. `scripts/dalton/research_runtime/skills/market-digest/scripts/market_digest_cli.py`（4 处解析调用改用 `parse_feishu_message`，FUNDA 归档与入队传 `raw=None`）
  3. `scripts/dalton/feishu_mail_uds_proxy.py`（更新第 607 行注释）
  4. `tests/unit/dalton/test_market_digest_feishu_mail_s2.py`（切为结构化样本，**附 1 条旧 `in_progress` 暂存恢复样本测试**）
  5. `tests/unit/dalton/test_market_digest_pre_cutover_r1.py`
  6. `tests/unit/dalton/test_market_digest_shadow_read_failures.py`
  7. `tests/unit/dalton/test_market_digest_shadow_reason_codes.py`
- **验收命令**：
  ```bash
  .venv/bin/ruff check --select F821,F841,F811,F401 \
    scripts/dalton/feishu_mail_uds_proxy.py \
    scripts/dalton/research_runtime/scripts/feishu_mail_ingest.py \
    scripts/dalton/research_runtime/skills/market-digest/scripts/market_digest_cli.py
  .venv/bin/python -m pytest -q -p no:cacheprovider -n 2 \
    tests/unit/dalton/test_market_digest_feishu_mail_s2.py \
    tests/unit/dalton/test_market_digest_pre_cutover_r1.py \
    tests/unit/dalton/test_market_digest_shadow_read_failures.py \
    tests/unit/dalton/test_market_digest_shadow_reason_codes.py
  ```

### 步骤 3：只更新操作手册（1 个文件）

- **改动文件**：
  1. `docs/dalton/OPERATIONS.md`（§9 更新为 `shadow_compare` → `feishu_mail` 与连续 2 班 + 人工抽查切流步骤）
- **验收命令**：核对 §9 步骤与命令可复制执行，确认 `git diff --stat` 仅含 `docs/dalton/OPERATIONS.md`。

---

## 6. 分离与约束核对

- **形态与能力分离**：形态判断沿用 `src.dalton.profile`，能力门控沿用 `src.dalton.capabilities`；核心集成层（`src/dalton/integrations/`）仅含通用飞书编解码与客户端，卖方域名白名单留在宿主机 `config.json`，FUNDA 归档规则留在 `scripts/dalton/research_runtime/scripts/funda_ai.py`，核心代码中零硬编码任务名、人名或部署地址。
- **单一开关与单一实现**：沿用既有 `DALTON_MAIL_INGEST_BACKEND`；飞书编解码与地址格式化全仓仅 `src/dalton/integrations/feishu_mail_codec.py` 一份源文件。
