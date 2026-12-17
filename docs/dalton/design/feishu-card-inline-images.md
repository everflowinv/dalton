# 飞书卡片里的站内图片设计（第 5 稿·定稿）

## 结论

采用**渠道网关飞书出口统一上传飞书图片资源（`img_key`）+ 全出口无条件剥离票据 + 统一 64 字节体积探针与单图失败保整卡**方案：

1. **统一上传时机与凭据边界**：在飞书渠道模块两处发卡出口汇合处理——`FeishuChannelAdapter.sendCard` 在既有 `SendCardOptions.images` 占位符上传之后、`verifyRecipientBeforeSend` 复核与 `sendCardFeishu` 发送之前执行；`FeishuChannelAdapter.sendTextChunk` 在 `shouldUseFeishuCard(text)` 命中之后、`buildStructuredCard` 转义与发卡之前执行。`deliveryKey` 只决定是否允许向后端取站内图（缺失 `deliveryKey` 时如图表快照跳过取图）；**所有飞书卡片（含兜底卡、最小卡与图表快照）、`post` 富文本与纯文本出口一律先经同一函数剥离票据再发送**。
2. **收紧并简化内网取流授权**：后端 `GET /api/v1/dalton/channels/internal/card-media` 只使用现有的 `delivery_key` + `delivery_attempt` 校验认领行当前处于 `in_flight` 状态（链路 A/B 每条 `INSERT` 写 `delivery_attempt = 1`，重认领在 Python 用既有 `_delivery_attempt(existing) + 1` 算出下一个次数作为绑定参数写库并返回同一个数，不写新列，不改现有进度回写校验），并只从引用中解析纯路径、丢弃查询串与锚点；`dl_token`、`share_token`、`media_token` 只剥离，不代验也不取流。绑定工作区与绑定会话只从数据库中的报告、任务或会话记录读取，拒绝调用方传入的 `workspace_id` 与跨工作区文件；图片扩展名在 `card_media` 读取入口判定，仅允许 `.png`、`.jpg`、`.jpeg`、`.gif`、`.webp`。
3. **体积只用一把 64 字节尺，发送时不再拆片**：统一用同一个 64 字节占位探针（复用 `src/dalton/channels/feishu/cards.py:17-18` 的 `_GATEWAY_IMG_KEY_PROBE`，网关侧对应同构 64 字节 TS 探针）替换站内图片目标后量体积，覆盖链路 A（`card_validate.py` 与 `prepare_card_batch`）、链路 B（`dispatch.py` 保存单张摘要卡）与链路 C（`chunkFeishuOutboundText`）；图片降级短文本不超过 64 字节，确保替换后无论上传成功还是降级都不会超过量过的体积。网关 `sendCard`、`sendTextChunk` 一次只发一张卡，不再分片，既有 `assertFeishuCardWithinEnvelope` 只作兜底保留。
4. **`200570` 按实际发出的卡片是否含图片统一处理**：实际发出的卡片里只要有图片组件（含 `markdown` 图片、`tag: "img"` 及 `SendCardOptions.images` 展开的图片），`sendCardFeishu` 遇 `200570` 时交回 `sendCard` / `sendTextChunk` 层：清掉本卡用到的缓存键（未用缓存则跳过），将卡里所有图片换成短文本再发一次完整卡片（当次不做重新上传；下次投递因缓存已清自动重新上传）。卡里没有图片时，以及遇到 `200621`、`200861` 等与图片无关的拒收码时，保持既有最小卡片兜底。
5. **同图进程内缓存与限额从简**：`FeishuChannelAdapter` 使用进程内 `Map` 按 `(feishuAppId, contentSha256)` 复用 `img_key` 并合并同一次扇出正在进行的上传（上传失败时清除对应的在途项）；单张上限沿用 `FEISHU_MAX_IMAGE_UPLOAD_BYTES`（`10 MiB`），整卡限额沿用 `FEISHU_CARD_MAX_BYTES`（`30_720` 字节），零新增调参与开关。
6. **放弃按访问者鉴权外部入口的原因**：飞书 Card Schema 2.0 的 `markdown` 与 `img` 组件只接受 `img_key`，遇到任何 `http(s)://` 或路径都会按非法 `img_key` 拒收（外层 `230099`、内层 `200570`），外部鉴权地址依然需要在发卡出口上传为 `img_key` 才能在卡片内显示。

---

## 一、现状与票据外发路径

### 1.1 三条飞书发卡链路

当前智能体内容进入飞书卡片共走三条链路，最终汇入 `sendCardFeishu`（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:943-1048`）：

- **链路 A（定时报告卡片与对话推卡）**：
  - **定时报告**：`submit_automation_report`（`src/dalton/database/automation_reports.py:1170-1195`）调用 `_rewrite_automation_report_inputs`（`src/dalton/database/automation_reports.py:833-878`）→ `FeishuCardSender.prepare_cards`（`src/dalton/channels/feishu/__init__.py:37-43`）与 `_validate_card` / `_scan_string`（`src/dalton/database/automation_reports.py:1687-1727`）→ 落库 `dalton_notify_deliveries`。
  - **对话推卡**：`check_card_push`（`src/dalton/services/card_push.py:201-235`）先调用 `_rewrite_automation_report_inputs`（`:201-207`）→ `FeishuCardSender.prepare_cards`（`:208`）与 `prepare_card_batch` / `_validate_card`（`:215`），**随后**调用 `check_target_for_sender`（`src/dalton/services/card_push.py:229-231`、`src/dalton/services/report_delivery.py:2423-2447`）校验目标后经 `save_card_push` 落库。
  - **网关外发**：两者落库后均由网关 `DataTaskNotificationService.deliverAuthorizedPlan`（`integrations/dalton-channel-gateway/src/data-task-notifications.ts:1778-1893`）→ `rewriteFeishuCardLinksWithinBudget`（`integrations/dalton-channel-gateway/src/data-task-notifications.ts:161-190, 1878-1883`）→ `FeishuChannelAdapter.sendCard`（`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:1526-1637`）→ `sendCardFeishu`。
- **链路 B（自动任务完成摘要卡片）**：`automation_excerpt` 将沙箱图片改写为 `private-media/response-images/...`（`src/server/services/automation_excerpt.py:155-176`）→ `on_automation_settled` 调用 `build_feishu_notify_card` 与 `extract_card_sections`（`src/dalton/notify/dispatch.py:2261-2348, 2357-2480, 7294-7330`）→ 网关 `AutomationNotificationService.handle`（`integrations/dalton-channel-gateway/src/automation-notifications.ts:111-127`）调用 `deliverAuthorizedPlan` → `FeishuChannelAdapter.sendCard` → `sendCardFeishu`。
- **链路 C（对话流式回复 / 断流重放 / `:imgfix` 补发自动升级结构化卡片）**：实时 SSE（`wrap_owner_live_sse_media` `src/server/app/threads/messaging.py:1324-1326, 1666-1671` → `rewrite_live_run_end_sse_frame` `src/dalton/share_media.py:2830-2928`）或 `/messages/replay`（`prepare_owner_replay_media` `src/server/app/threads/messaging.py:1873-1875` → `rewrite_lines_for_owner_media` `src/dalton/share_media.py:2699-2827`）把捕获到的沙箱图片映射为 `/api/v1/threads/{tid}/media/{media_token}` → 网关 `DeliverableTextAccumulator`（`integrations/dalton-channel-gateway/src/shared/deliverable-text.ts:82-94, 796-865`）或 `:imgfix` `buildImageCorrectionText`（`integrations/dalton-channel-gateway/src/shared/deliverable-text.ts:219-240`、`integrations/dalton-channel-gateway/src/orchestrator.ts:13720-13751`）→ `DeliveryService.executeDeliveryCore` 执行 `rewriteSandboxLinks`（`integrations/dalton-channel-gateway/src/delivery-service.ts:686-694`）→ 正文含 GFM 表格或围栏代码块时命中 `shouldUseFeishuCard`（`integrations/dalton-channel-gateway/src/channels/feishu/format.ts:145-153`）→ `FeishuChannelAdapter.sendTextChunk`（`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:1386-1397`）→ `sendStructuredCardFeishu`（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:1050-1079`）→ `buildStructuredCard`（`integrations/dalton-channel-gateway/src/channels/feishu/format.ts:337-385`）→ `sendCardFeishu`。

### 1.2 四种图片相关写法现状对照表

| 写法类别 | 站内工作区路径（如 `charts/a.png`、`/home/workspace/a.png`） | 站内接口 / 票据地址（`/api/v1/threads/{tid}/media/{token}`、`?dl_token=`、`/public/shared/{token}` 等） | 最终飞书卡片呈现 | 是否向飞书外发票据 |
|---|---|---|---|---|
| **1. 行内图片** `![alt](dest)` | 共享改写器剥掉 `!`，改写为普通网页深链 `[alt](https://<webBase>/chat/t/<tid>?file=...)`（`src/dalton/notify/dispatch.py:921-949, 1596-1620`；`integrations/dalton-channel-gateway/src/shared/sandbox-links.ts:493-515, 1570-1620`）。链路 B 中 `private-media/...` 被判成工作区相对文件（`src/dalton/notify/dispatch.py:873-888`），若已是 `![alt](https://...)` 则在 `_strip_non_http_markdown_links` 中因 `bang == "!"` 落入 `return label` 被剥成纯文本 `alt`（`src/dalton/notify/dispatch.py:1841-1856`）。 | 两个改写器均返回 `keep`（`http(s)://` 位于 `src/dalton/notify/dispatch.py:798-799` 与 `integrations/dalton-channel-gateway/src/shared/sandbox-links.ts:427-429`；相对 `/api/v1/...` 因 43 位签名尾段超过 8 字符扩展名阈值在 `src/dalton/notify/dispatch.py:846-851` 与 `integrations/dalton-channel-gateway/src/shared/sandbox-links.ts:69, 319-322, 403-419` 返回 `keep`）；`_scan_string` 放行全部 `http(s)://`（`src/dalton/database/automation_reports.py:1719-1722`）。首次 `sendCardFeishu` 原样发给飞书（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:982-995`），触发 `230099 / 200570` 后降级重发最小单块卡片并剥为 `alt` 或 `（图片）`（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:998-1046`、`integrations/dalton-channel-gateway/src/channels/feishu/card-normalize.ts:608-622`）。 | 工作区路径变成需登录的普通文字链接；站内接口/票据地址触发整卡扁平降级，表格与折叠面板排版丢失。 | **是**（首次请求已将完整票据 URL 发至飞书服务端） |
| **2. 引用式图片定义** `![alt][ref]` + `[ref]: dest` | `ImageCapture`（`src/harness/agent/middleware/image_capture.py:37`）与 `integrations/dalton-channel-gateway/src/shared/deliverable-text.ts:30-31` 只匹配行内 `![](...)`。共享改写器解析定义行后展开成普通链接 `[alt](https://.../chat/t/...?file=...)` 并移除定义行（`src/dalton/notify/dispatch.py:1295-1489, 1622-1650, 1750-1787`；`integrations/dalton-channel-gateway/src/shared/sandbox-links.ts:1234-1292, 1342-1385, 1412-1476`）。 | 两个改写器均判定 `keep` 原样保留；`_scan_string`（`src/dalton/database/automation_reports.py:227, 1719-1724`）只扫描行内 `_MD_IMAGE_RE` 与本地路径 `_LOCAL_REF_RE`，相对 `/api/v1/...` 和完整 `https://...?dl_token=...` 定义行原样通过。首次发卡将 `[ref]: <票据URL>` 发给飞书，触发 `200570` 后降级为最小卡片。 | 工作区路径变成普通链接；站内/票据地址首次被拒后整卡扁平降级为纯文本。 | **是**（首次请求将 `[ref]: <票据URL>` 发至飞书服务端） |
| **3. HTML `<img ...>`** | `ImageCapture`、`src/dalton/notify/dispatch.py`、`integrations/dalton-channel-gateway/src/shared/sandbox-links.ts` 与 `_scan_string` 只解析 Markdown 语法，HTML `<img>` 原样穿透。 | 链路 C 的 `buildStructuredCard` 调用 `escapeFeishuCardMarkdownText`（`integrations/dalton-channel-gateway/src/channels/feishu/format.ts:260-309, 348-360`），将 `<` 转成 `&lt;img src="..."&gt;`，飞书**首次请求直接返回 `200 OK`**；链路 A/B 预构建卡片原样把 `<img src="...">` 发给飞书（`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:1595-1626`、`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:982-995`）。 | 链路 C 在飞书气泡里直接露出 `&lt;img src="...?dl_token=..."&gt;` 源码乱码；链路 A/B 露出原始标签或残留属性文本。 | **是**（首次请求即发往飞书，且链路 C 作为成功消息永久留在飞书会话中） |
| **4. 共享改写器转成的站内链接** `[alt](https://<webBase>/chat/t/<handle\|tid>?file=...)`（或 `/chat/<wsId>?file=...`） | 原本由智能体写下的 `![alt](charts/a.png)` 或 `![alt][ref]`，在保存报告（`src/dalton/database/automation_reports.py:755-760, 833-878`）或渠道出站（`integrations/dalton-channel-gateway/src/delivery-service.ts:686-694`）时已被通用改写器消掉 `!` 转成普通文字链接。 | 链接只带工作区相对路径参数 `?file=`，访问者需登录网页并具备会话/工作区读权限。 | 飞书卡片里只显示普通蓝色文字链接；群聊内无该工作区读权限的成员点击后收到 403。 | **否**（链接无下载票据，根源在于图片前缀 `!` 在抵达飞书出口前已被通用改写器剥除） |

*(注：独立 `{"tag": "img"}` 组件在 `src/dalton/notify/card_validate.py:186-194` 已强制要求 `img_key` 并拒绝 `url`/`src` 字段；数据任务预设产物图与图表快照卡片 `integrations/dalton-channel-gateway/src/chart-snapshots.ts:1315-1326` 走 `SendCardOptions.images` 占位符替换路径 `src/dalton/channels/feishu/cards.py:451-476`、`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:547-611, 1546-1589`。）*

### 1.3 当前会把带票据或凭据地址发给飞书的具体位置

以下凭据地址在现有代码下会随 `sendCardFeishu`（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:982-995`）、`sendMessageFeishu` 富文本 `post` 以及 `sendTextMessageFeishu` 纯文本（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:929-938`）发往飞书服务器（代码块、行内代码与 `fallbackSourceCard` 同样原样携带）：

1. **工作区文件短期免登下载票据 `dl_token`**（签发与校验位于 `src/dalton/download_ticket.py:86-256`、`src/dalton/app/workspace_file_download.py:24-49`）：经 `src/dalton/notify/dispatch.py:798-799`、`integrations/dalton-channel-gateway/src/shared/sandbox-links.ts:427-429`、`src/dalton/database/automation_reports.py:1719-1722` 放行；链路 C 中 `<img src="...?dl_token=...">` 经 `integrations/dalton-channel-gateway/src/channels/feishu/format.ts:260-309` 转义后更会以 `200 OK` 留在飞书卡片正文里。
2. **公开分享链接票据 `share_token` 与 `media_ref`**（路由位于 `src/dalton/share_media.py:3436`）：出现在 `/api/v1/public/shared/{share_token}/media/{media_ref}` 或 `/files/...` 时穿透上述改写与校验直达飞书。
3. **会话媒体签名令牌 `media_token`**（`mint_owner_media_token` `src/dalton/share_media.py:1187-1227`，由 `src/server/app/threads/messaging.py:1324-1326, 1666-1671, 1873-1875` 与 `integrations/dalton-channel-gateway/src/shared/deliverable-text.ts:138-211, 219-240` 注入 `/api/v1/threads/{tid}/media/{media_token}`）：链路 C 回复同时含表格或代码块时在首次发卡原样发给飞书并触发 `230099 / 200570`。
4. **带凭据查询参数的对象存储预签名或鉴权地址**（命中后端 `is_credential_param` `src/utils/error_text.py:64-67` 的查询串）：经 `src/dalton/notify/dispatch.py:798-799`、`src/dalton/database/automation_reports.py:1719-1722`、`integrations/dalton-channel-gateway/src/shared/sandbox-links.ts:427-429` 原样外发。

---

## 二、推荐方案：飞书出口上传 `img_key` 与严格取流授权

### 2.1 上传时机、凭据传参、图片识别、入库校验与渠道隔离

图片解析、票据剥离与上传收口在**飞书渠道模块** `integrations/dalton-channel-gateway/src/channels/feishu/card-images.ts`，复用 `FeishuChannelAdapter` 已注入的 `this.backendClient`（`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:716-718`）与 `uploadImageFeishu`（`integrations/dalton-channel-gateway/src/channels/feishu/media.ts:633-682`），覆盖飞书全部出站出口：

1. **预构建 Card 2.0 出口 `FeishuChannelAdapter.sendCard`**（`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:1526-1637`）：在既有 `SendCardOptions.images` 占位符上传完成之后、`verifyRecipientBeforeSend` 复核与 `sendCardFeishu` 之前执行。`SendCardOptions`（`integrations/dalton-channel-gateway/src/channels/adapter.ts:176-192`）增加 `deliveryKey?: string | null` 与 `deliveryAttempt?: number`，由 `DataTaskNotificationService.deliverAuthorizedPlan`（`integrations/dalton-channel-gateway/src/data-task-notifications.ts:341-346, 1884-1893`）传入 `item.delivery_key` 与 `I-6` 认领返回的 `deliveryAttempt`。**`deliveryKey` 只控制是否向后端取站内图**：当 `deliveryKey` 缺失时（如图表快照 `integrations/dalton-channel-gateway/src/chart-snapshots.ts:1315-1326` 不传 `deliveryKey`），跳过站内取图，卡片（含标题、正文、兜底卡与最小卡）仍经过同一票据剥离函数后再发出。
2. **Markdown 自动升级结构化卡片与 `post` 出口 `FeishuChannelAdapter.sendTextChunk`**（`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:1368-1405`）：
   - **链路 C 取流凭据传参链路**：`DeliveryService.executeDeliveryCore` 调 `I-6` `authorizeAndClaimDelivery`（`integrations/dalton-channel-gateway/src/backend-client.ts:2601-2654`），后端 `authorize_and_claim_channel_delivery`（`src/dalton/database/channel_gateway.py:14064-14073`）返回 `claim.delivery_attempt`；`executeDeliveryCore`（`integrations/dalton-channel-gateway/src/delivery-service.ts:871-872, 1484-1487, 1635-1660`）保持现有 `integrations/dalton-channel-gateway/src/delivery-service.ts:1659` 的 `effectiveWeixinAttempt` 不动，连同 `deliveryKey` 通过已存在的 `SendTextChunkOptions.deliveryKey` 与 `SendTextChunkOptions.deliveryAttempt`（`integrations/dalton-channel-gateway/src/channels/adapter.ts:89, 103`）传入 `adapter.sendTextChunk`；`FeishuChannelAdapter.sendTextChunk` 在 `shouldUseFeishuCard(options.text)` 分支直接读取 `options.deliveryKey` 与 `options.deliveryAttempt` 完成站内图片替换与全文票据剥离后单卡发出（分片已在出站前由 `chunkFeishuOutboundText` 经 64 字节探针完成）。
   - **普通 `post` 分支**：未命中 `shouldUseFeishuCard` 时，先执行同一全文票据剥离函数，再将保留的图片语法还原为文字链接后交 `sendMessageFeishu` 发送。
3. **飞书纯文本出口 `sendTextMessage` / `sendPlainText`**：同一个全文票据剥离函数同时接入 `FeishuChannelAdapter.sendTextMessage`（`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:1468-1492`）→ `sendTextMessageFeishu`（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:911-941`，在 `:929-938` 序列化 `content: JSON.stringify({ text })` 之前剥离）以及 `FeishuChannelAdapter.sendPlainText`（`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:1442-1466`），确保纯文本与运维告警消息同样零票据外发。

**明确图片语法与解析器复用（零猜测）**：

- **只处理三种明确图片语法**：行内图片 `![alt](dest)`、引用式图片定义 `![alt][ref]` / `![alt][]` + `[ref]: dest`、HTML `<img ...>`。普通文字链接（无论是否独占一行、是否带 `📎`）一律保持文字链接原样。
- **复用已有 Markdown AST**：直接复用 `parseChannelMarkdown`（`integrations/dalton-channel-gateway/src/shared/text.ts:37`）以及 `integrations/dalton-channel-gateway/src/shared/sandbox-links.ts:669, 1221-1292` 的 `collectAstCodeRanges` 与引用定义收集逻辑，识别非代码区的 `image`、`imageReference`、`definition` 节点，并在非代码区间用引号感知扫描 `/<img\b(?:[^>"']|"[^"]*"|'[^']*')*>/gi` 提取 HTML `<img>` 的 `src` 与 `alt`。`div` 的 `lark_md` 节点剥离票据后直接转为短说明或免票据短链接。
- **已知限制（链路 B 引用式图片跨分区）**：链路 B 的 `extract_card_sections`（`src/dalton/notify/dispatch.py:2261-2348`）按标题拆成多个独立 `markdown` 节点；当引用式图片的 `![alt][ref]` 引用与 `[ref]: dest` 定义分属不同分区（不在同一个 `markdown` 节点内）时，该图直接按纯文本降级，不额外增加跨节点展开逻辑。

**对话推卡与报告的入库校验（仅飞书卡片 Markdown 开启会话图放行）**：

- 现有规则对工作区相对路径图片（如 `![图](charts/a.png)`）的放行路径为：`_rewrite_automation_report_inputs`（`src/dalton/database/automation_reports.py:833-878`）先将 `charts/a.png` 改写为 `https://<publicWebBase>/chat/t/<tid>?file=charts%2Fa.png`，随后 `_scan_string`（`src/dalton/database/automation_reports.py:1715-1727`）在 `:1719-1722` 检查 `_MD_IMAGE_RE` 目标是否以 `("https://", "http://")` 开头并放行（`_LOCAL_REF_RE` `:228-237` 仅拦截 `file://`、`/home/`、`/Users/`、`/tmp/`、`./`、`../` 等本地路径）。
- `_scan_string` 的默认行为保持不变，纯文本报告（`text`）和 `failure_text` 以及卡片的非 `markdown` 字段仍拒绝非 `http(s)://` 图片。仅在飞书卡片（报告卡片与对话推卡）的 `markdown` 节点保存校验时开启会话图放行；会话图路径识别直接复用 `src/dalton/storage_refs.py:2352-2389` 现有的 `extract_response_image_object_key`，不另写前缀判断。

**图片保留开关只在飞书卡片路径打开，其他渠道零变化**：

- 共享改写器 `rewrite_workspace_links_for_external`（`src/dalton/notify/dispatch.py:1791-1809`）与 `rewriteSandboxLinks`（`integrations/dalton-channel-gateway/src/shared/sandbox-links.ts:1201-1207`）增加默认关闭的可选开关 `preserve_image_syntax=False` / `preserveImageSyntax?: boolean`；`private-media/response-images/` 归为 `keep` **仅在该开关打开时生效**。
- **后端打开范围**：仅飞书卡片 `markdown` 节点改写（`FeishuCardSender` 驱动的报告/推卡卡片 `markdown` 节点）与飞书完成摘要卡片 `build_feishu_notify_card` → `extract_card_sections`（`src/dalton/notify/dispatch.py:2261-2348`）开启；同时给 `_strip_non_http_markdown_links`（`src/dalton/notify/dispatch.py:1835-1856`）增加 `preserve_images: bool = False`（仅 `extract_card_sections` `:2291` 传 `True`，保留 `bang == "!"` 且目标为 `http(s)://` 或 `private-media/response-images/` 的图片语法）。Discord 摘要（`format_notify_message` → `extract_summary_lines` `src/dalton/notify/dispatch.py:2098-2151, 2185-2232`）、纯文本报告（`text` `src/dalton/database/automation_reports.py:849-858`）、失败通知（`failure_text` `src/dalton/database/automation_reports.py:859-868`）全部保持默认关闭，行为与今天完全一致。
- **网关打开范围**：仅当 `ChannelAdapter.preservesOutboundImageSyntax === true`（仅 `FeishuChannelAdapter` 置为 `true`）时开启：一方面 `DeliveryService` 与 `rewriteFeishuCardLinksWithinBudget` 传入 `preserveImageSyntax: true` 使 `![alt](charts/a.png)` 改写后保留 `!`；另一方面在链路 C 实时、断流重放与 `:imgfix` 路径中，`get_inbound_run_delivery_progress`（`src/dalton/database/channel_gateway.py:17401-17453`）对所有带 `effective_run_id` 的回合返回 `conversation_responses.replay_facts` 中的无票据 `resolved_run_images` / `resolved_run_images_by_message`（`private-media/response-images/{tid}/{sha16}/{basename}`），`orchestrator.ts` 仅在目标适配器 `preservesOutboundImageSyntax === true` 时以该无票据映射优先覆盖 SSE/重放里的 `/api/v1/threads/{tid}/media/{media_token}`，使 Discord 与 Weixin 出站文字一字不变。

### 2.2 取流授权模型与三条链路可信来源

后端 `GET /api/v1/dalton/channels/internal/card-media`（挂载于 `src/dalton/app/channels_router.py`，依赖 `require_channel_service_token`）只接收 `(delivery_key, delivery_attempt, path)`，**不往认领行写新列，不改现有进度回写校验，也不接收 `workspace_id` 或 `thread_id` 参数**：

1. **只解析纯路径，票据一律不代验、不取流**：
   - 网关从图片目标提取路径时即丢弃查询串与 `#` 锚点（对共享改写器生成的本站 `?file=<encoded_path>` 深链，只取出解码后的工作区相对路径，若深链显式指向其他工作区/会话 ID 则直接判失败）；后端入口再次强制剥除 `path` 中一切 `?.*` 与 `#.*`。
   - 含 `dl_token`（`/api/v1/dalton/workspace-files/download`）、`share_token`（`/api/v1/public/shared/...`）、`media_token`（`/api/v1/threads/.../media/...`）及第三方域名的地址一律不调用取流接口；即使传入后端，剥掉查询串后也不属于合法工作区图片相对路径或 `private-media/response-images/{thread_id}/{sha16}/{basename}`，直接返回 `403` 拒绝。
2. **复用现有 `delivery_key` + `delivery_attempt` 认领凭据（单一算法）**：
   - 链路 A（`src/dalton/database/data_task_notifications.py:1851-1934`）与链路 B（`src/dalton/database/automation_notifications.py:1024-1116`）的每一条 `INSERT`（微信和非微信各一条）都显式写入 `delivery_attempt = 1`；重认领时，在 Python 中统一复用现有的 `_delivery_attempt(existing) + 1`（`src/dalton/database/channel_gateway.py:9814-9824`）算出 `next_attempt`，作为绑定参数写进 `ON CONFLICT (delivery_key) DO UPDATE SET delivery_attempt = %s`，并把同一个 `next_attempt` 放进认领响应 `"delivery_attempt": next_attempt`（不写 `or 1`，也不用 SQL 列上的 `+ 1`）。网关继续按现有 `validateDataTaskClaimResponse`（`integrations/dalton-channel-gateway/src/data-task-notifications.ts:341-346`）解析，不改解析规则，也不改 `I-7` 进度回写校验。
   - 链路 C 保持既有 `authorize_and_claim_channel_delivery`（`src/dalton/database/channel_gateway.py:13779, 13979-14090`）的认领与响应逻辑不变。
   - 取流时校验：① `dalton_channel_deliveries` 行存在且当前 `status == 'in_flight'`；② 请求 `delivery_attempt` 精确等于当前行上的 `delivery_attempt`（旧 `attempt` 返回 `409`）；③ `X-Gateway-Epoch` 复用 `verify_gateway_epoch_in_tx(..., required=False, platform=row["platform"], enforce_post_lease_for_non_weixin=False)`（`src/dalton/database/weixin_multi_account.py:564-595`）——显式携带时必须匹配活跃租约，飞书 `outgoing` 网关无租约不带该头时正常放行。
3. **三条链路各自的可信来源、归属校验与重试语义**：

| 链路 | `dalton_channel_deliveries` 认领键与 `kind` | 绑定工作区与绑定会话的唯一可信来源（表.字段） | 文件归属与版本校验 | 认领凭据与重试语义 |
|---|---|---|---|---|
| **链路 A**<br>定时报告（`automation_report`）与对话推卡（`card_push`） | `kind = 'data_task'`<br>`data_task:{run_id}:{platform}:{recipient_id}:item:{item_index}`（`src/dalton/database/data_task_notifications.py:103-122`）；认领行 `thread_id` 为 `NULL`，`execution_id` 存报告 `first_execution_id` 或推卡 `push_id` | 由认领行 `execution_id` 反查 `dalton_notify_deliveries`（校验 `payload_json -> 'reconcile_delivery_keys'` 含本 `delivery_key`）：<br>• **定时报告**：按 `automation_id` 读 **`automations.workspace_id`**；按 `execution_id` 读 **`automation_executions.conversation_thread_id`**（对不上或缺失即拒绝会话图）。<br>• **对话推卡**：读该行冻结的 **`payload_json ->> 'thread_id'`**（`src/dalton/services/card_push.py:159-160, 312`），再由 **`conversation_threads.workspace_id`** 取工作区（Home 会话为空时取 `get_home_workspace_id(user_id)`；恢复报告推卡含 `origin_automation_id` 时取 **`automations.workspace_id`**）。同时校验 `outbound_refusal(None, thread_id)`。 | 工作区文件必须位于上述绑定工作区内，且请求 `path` 存在于该行持久化卡片 `dalton_notify_deliveries.payload_json -> 'cards' -> item_index` 解析出的图片路径集合中；会话图 `{thread_id}` 必须等于上述绑定会话且存在于 `conversation_responses.replay_facts`。 | `authorize_and_claim_data_task_delivery`（`src/dalton/database/data_task_notifications.py:1465-1934`）：微信与非微信 `INSERT` 均写 `delivery_attempt = 1`，可重试 `failed` 行重入时用 `_delivery_attempt(existing) + 1` 绑定参数写库并返回同一个数；`in_flight` / `unknown` 返回 `in_flight_or_unknown` 拒绝重入，`sent` / `partial` 返回 `already_completed`。 |
| **链路 B**<br>自动任务完成摘要（`automation_completion`） | `kind = 'automation_notify'`<br>`automation_notify:{delivery_id}:item:0`（`src/dalton/database/automation_notifications.py:61-64`）；认领行 `thread_id` 为 `NULL`，`execution_id` 存通知行 `delivery_id` | 先按 **`dalton_notify_deliveries.delivery_id = 认领行.execution_id`** 找到通知行 `d`（校验 `payload_json ->> 'source' = 'automation_completion'` 且非 `personal_private_group_notice`），按 `d.automation_id` 关联 **`automations.workspace_id`** 取唯一工作区；再用**通知行的 `d.execution_id`** 关联 **`automation_executions.automation_execution_id`** 取 **`conversation_thread_id`**（`src/dalton/database/automation_notifications.py:184-215`）作为唯一会话，为空或与会话图 `{thread_id}` 不符即拒绝，并校验 `outbound_refusal(None, thread_id)`。 | 工作区文件必须位于上述绑定工作区内，且请求 `path` 存在于持久化 `d.payload_json -> 'card'` 解析出的图片路径集合中；会话图同时须存在于该回合 `conversation_responses.replay_facts`。 | `authorize_and_claim_automation_notify_delivery`（`src/dalton/database/automation_notifications.py:742-1116`）：微信与非微信 `INSERT` 均写 `delivery_attempt = 1`，外层 `d.status = 'pending'` 且内层为可重试 `failed` 时用 `_delivery_attempt(existing) + 1` 绑定参数写库并返回同一个数；`in_flight` / `unknown` 拒绝重入。 |
| **链路 C**<br>对话流式回复、断流重放、`:imgfix` | `kind IN ('agent_send', 'fallback')`<br>`{run_id}:{tc_id}`、`fallback:{run_id}`、`fallback:{run_id}:imgfix[:{idx}]`；认领行 `thread_id`、`run_id`、`user_id` 均非空 | 会话直接取 **`dalton_channel_deliveries.thread_id`**，并核对 **`conversation_responses.conversation_thread_id == d.thread_id`**（`conversation_response_id = d.run_id::uuid`）及 `not is_run_row_outbound_blocked`（`src/dalton/channel_deliverables.py:857-880`）；工作区由 `d.thread_id` 查 **`conversation_threads.workspace_id`**（Home 会话为空时取 `get_home_workspace_id(d.user_id)`，`src/dalton/database/channel_gateway.py:12581-12596`）。 | **不要求图片在 `turn_deliverables` 里登记过**：工作区图片只校验绑定工作区归属与路径安全，当该文件在 `conversation_responses.metadata -> 'turn_deliverables'` 中已有 `FileStamp` / `sha256` 记录时，复用现有的版本核验；会话图 `{thread_id}` 必须等于 `d.thread_id` 且存在于当轮 `conversation_responses.replay_facts`。 | `authorize_and_claim_channel_delivery`（`src/dalton/database/channel_gateway.py:13779-14090`）：保持现有认领与 `delivery_attempt` 返回逻辑；`in_flight` / `unknown` 拒绝重入。 |

4. **复用 `/internal/deliverables/download` 底层读取、限长与版本校验（不改共享白名单）**：
   - 保持 `is_deliverable_path_allowed`（`src/dalton/channel_deliverables.py:259-285`）原样不修改；图片扩展名判断放在 `src/dalton/card_media.py` 读取入口，对请求路径与解析后真实路径**只允许 `.png`、`.jpg`、`.jpeg`、`.gif`、`.webp`**（`.tiff`、`.tif`、`.ico`、`.bmp`、`.svg` 一律不上传）。
   - 直接复用 `src/dalton/channel_deliverables.py` 的底层能力：`normalize_deliverable_rel_path`（`:202-239`）、在线沙箱受控读取 `get_live_sandbox` + `contained_absolute_path` + `read_contained_sandbox_file_versioned`（`:538-645, 945-990`）、仅在工作区确认 `stopped` 时读取离线备份 `_default_read_offline_backup`（`:648-672, 1014-1026`）、单图 `10 MiB` 限长（超限抛 `FileTooLargeToServe` 即刻拒绝）、二进制魔数校验 `validate_deliverable_magic_bytes`（`:288-306`），以及文件已有 `FileStamp` / `sha256` 记录时的版本核验（`_stamps_match` / `_mtime_str_to_micros` `:327-349, 991-1060`）。
   - 会话图 `private-media/response-images/{thread_id}/{sha16}/{basename}` 校验 `{thread_id}` 等于可信绑定会话、扩展名属于上述 5 种格式且存在于该会话 `replay_facts` 后，从私有媒体存储读取字节，同样执行 `10 MiB` 限长与魔数校验。

### 2.3 全出口无条件剥离票据、保存时预留字节预算与 `200570` 单一规则

1. **凭据判定同构与全出口无条件前置剥离**：
   - 经全仓核查，网关现有的 `redactCredentialString`（`integrations/dalton-channel-gateway/src/shared/logger.ts:229-266`）用于日志截断且仅覆盖固定机器密钥名，`sanitizeImageRefForOutput`（`integrations/dalton-channel-gateway/src/feishu-openapi/image-bind.ts:90-104`）会直接抹掉包括 `?file=` 在内的全部查询串，均不具备按参数名识别 URL 凭据的通用判定函数。
   - 因此在飞书出口脱敏工具中只新增一个 TypeScript 函数 `isCredentialParam(name)`，判定规则与后端 `src/utils/error_text.py:38-44, 64-67` 的 `is_credential_param`（含 `src/dalton/log_redaction.py:25-27` 合并项：解码转小写并将 `-` 换为 `_` 后，命中凭据名集合或包含 `token`、`signature`、`secret`、`password` 等凭据子串即视为凭据）完全一致，在代码注释中注明对应 `src/utils/error_text.py:64-67`，并用单测同一组样例锁住两边输出一致。
   - 同时剥离路径内嵌票据，包括 `/api/v1/threads/{tid}/media/{media_token}`、`/api/v1/dalton/workspace-files/download` 以及后端 `CAPABILITY_PATH_RE`（`src/utils/error_text.py:26-28`，含 `/api/v1/public/shared/{share_token}/...` 等）。
   - **不依赖 `deliveryKey`，全文全出口必经**：票据剥离覆盖全文（含围栏代码块、缩进代码块与行内反引号），无条件接入 ① 全部预构建卡片与结构化卡片的首次请求及降级重发请求、② 传给 `sendCardFeishu` 用于 `200621` / `200861` 最小卡片兜底的 `fallbackSourceCard` 与生成后的最小卡、③ 无 `deliveryKey` 的图表快照卡片（标题与正文中的票据同样剥离）、④ 普通 `post` 富文本分支、⑤ 纯文本出口 `sendTextMessageFeishu`（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:911-941`）与 `sendPlainText`，以及 ⑥ 图片解析抛错时的 `catch` 兜底输出。
2. **体积只用一把 64 字节探针尺，发送时不再拆片**：
   - **统一 64 字节体积探针**：扩展既有探针 `_replace_card_img_placeholders_for_size`（`src/dalton/channels/feishu/cards.py:451-476`），除展开 `tag == "__img__"` 外，同步将 `markdown` 节点内每个站内图片引用的目标替换为固定 64 字节占位串 **`_GATEWAY_IMG_KEY_PROBE = "img_v3_" + ("x" * 57)`**（`src/dalton/channels/feishu/cards.py:17-18`；依据：飞书 `im.image.create` 实际返回的 `img_v3_...` 长度约 44–52 字符，现有占位符体积探针已用 64 字节作保守上限）。
   - **所有量卡片体积的位置统一改用该探针**：
     - **链路 A**：`validate_feishu_card` 的原始 JSON 体积校验（`src/dalton/notify/card_validate.py:936-965`）改调 `feishu_card_gateway_utf8_bytes`（`src/dalton/channels/feishu/cards.py:484-487`），以及 `prepare_card_batch`（`src/dalton/database/automation_reports.py:977-1019`）调用的 `fits_one_message` / `split_feishu_card_to_chunks`（`src/dalton/channels/feishu/cards.py:490-515, 958`）统一使用该探针核算体积。
     - **链路 B**：保存单张自动任务完成摘要卡的位置（`src/dalton/notify/dispatch.py:7294-7340`，组装 `base_payload_record["card"]` `:7334` 落库前）改用该探针量体积。
     - **链路 C**：现有的 `chunkFeishuOutboundText`（`integrations/dalton-channel-gateway/src/channels/feishu/format.ts:706-760`，含其内部 `chunkFeishuCardMarkdown` `:663-697`）在测量卡片序列化体积前，先过一个与 Python `_GATEWAY_IMG_KEY_PROBE` 等长（64 字节）的 TS 探针函数。
   - **单图降级短文本不超过 64 字节**：单张图片取流被拒、文件缺失、格式不在 `{png, jpg, jpeg, gif, webp}` 内、超 `10 MiB`、为第三方 URL 或飞书 `im.image.create` 失败时，其余图片与整卡表格、代码块、折叠面板保持不变，仅将该图原位替换为不超过 64 字节的短文本（例如 `（图片未加载）`，21 UTF-8 字节；或总长 `<= 64` 字节的免票据短链；超 64 字节时退回 `（图片未加载）`）。由此保证替换后无论上传成功还是降级，都不会超过量过的体积。
   - **网关发送时不再拆片**：`FeishuChannelAdapter.sendCard` 与 `FeishuChannelAdapter.sendTextChunk` 一次只发一张卡，不再分片；既有 `assertFeishuCardWithinEnvelope`（`integrations/dalton-channel-gateway/src/channels/feishu/format.ts:442-461`、`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:1603-1610`）只作为兜底保留，万一超限把本卡图片全部换成短文本再发一次，不另写拆卡逻辑。
3. **`200570` 按实际发出卡片是否含图片统一处理**：
   - 错误码仍由现有的飞书错误解析入口 `getFeishuCardFallbackErrorCode`（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:269-286`）识别。
   - **判断依据为实际发出的卡片里有没有图片组件**（包含 `markdown` 中的图片、卡片内已有的 `{"tag": "img"}` 组件，以及由 `SendCardOptions.images` 展开出来的图片）：
     - **有图片组件**：`sendCardFeishu`（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:998-1001`）遇到 `200570` 直接将错误交回给 `FeishuChannelAdapter.sendCard` / `FeishuChannelAdapter.sendTextChunk` 层，不收成最小卡；出口层清掉本卡用到的缓存键（未用缓存则跳过这一步），然后把卡里**所有图片**（包括 `markdown` 图片、已有 `tag: "img"` 组件与 `SendCardOptions.images` 展开的图片）换成不超过 64 字节的短文本，再发一次完整结构化卡片（当次不做重新上传；下一次投递因对应缓存键已清除会自动重新上传）。
     - **没有图片组件**，或遇到 `200621`、`200861` 等与图片无关的拒收码：保持现有的最小卡片兜底（`buildMinimalMarkdownFallbackCardWithMeta` `integrations/dalton-channel-gateway/src/channels/feishu/card-normalize.ts:630-686`、`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:998-1046`）。

### 2.4 `img_key` 缓存、大小格式限制与接口调用次数

- **进程内缓存与在途合并**：`FeishuChannelAdapter` 使用进程内 `Map` 按 `${feishuAppId}:${sha256Hex(imageBytes)}` 复用 `img_key`（`feishuAppId` 取自 `getActiveAppId()` `integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts:693-696`），再用一个进程内 `Map` 合并同一次扇出正在进行的上传 `Promise`；**上传失败时清除对应的在途项**。
- **大小与格式限制**：
  - 允许上传的格式限定为 `.png`、`.jpg`、`.jpeg`、`.gif`、`.webp`（5 种，结合二进制魔数校验；`.tiff`、`.tif`、`.ico`、`.bmp`、`.svg` 不上传，直接走单图短文本降级）。
  - 单张大小沿用 `FEISHU_MAX_IMAGE_UPLOAD_BYTES = 10 * 1024 * 1024`（`integrations/dalton-channel-gateway/src/channels/feishu/media.ts:35-36`）；整卡限额沿用 `FEISHU_CARD_MAX_BYTES = 30_720`（`src/dalton/channels/feishu/cards.py:14`、`integrations/dalton-channel-gateway/src/channels/feishu/format.ts:30`）。
- **调用次数与耗时（按每次认领分别计算）**：
  - 对单次认领（一对 `delivery_key + delivery_attempt`），设该次投递卡片内去重后有 `U` 张合法站内图片、进程内 `Map` 已命中 `H` 张：
    - 后端内网取流调用：**该次认领 `U` 次**（按每次认领分别计算并取流核算字节 SHA-256）。
    - 飞书 `POST /open-apis/im/v1/images` 上传调用：**`U - H` 次**（命中缓存或共享同批在途上传时免去重复上传；遇 `200570` 时当次清缓存并直接以短文本重发完整卡片，不增加本次上传次数）。
    - 飞书发卡 `im.message.create` / `im.message.reply`：正常情况下每卡 **1 次**。
  - 单张 200 KB ~ 1 MB 图表 PNG 的内网取流加 SHA-256 计算约 `5 ~ 25 ms`，未命中缓存时飞书 `im.image.create` 上传约 `150 ~ 400 ms`；命中缓存时省去飞书公网上传往返，仍保留内网取流与哈希计算耗时。

---

## 三、620 线第 4 轮 6 条边角逐条评估

| 序号 | 620 线遗留边角 | 新方案下结论 | 判断依据与代码位置 |
|---|---|---|---|
| **③** | `<img alt>` 含 `>` | **仍需处理（本方案一并根治）** | `stripMarkdownImagesForMinimalCard` 现用 `/<img\b[^>]*>/gi`（`integrations/dalton-channel-gateway/src/channels/feishu/card-normalize.ts:619`）。遇到 `<img alt="毛利率 > 50%" src="https://...?dl_token=xxx">` 时会在引号内 `>` 提前截断，残留 ` src="...">` 并漏出票据。新方案在 `card-images.ts` 与 `stripMarkdownImagesForMinimalCard` 共用引号感知扫描 `/<img\b(?:[^>"']\|"[^"]*"\|'[^']*')*>/gi`，配合前置票据剥离彻底消除。 |
| **④** | 最小卡片图片地址含 `)` 时尾部残留 | **仍需处理（复用 AST 解析一并根治）** | `stripMarkdownImagesForMinimalCard` 现用 `/!\[([^\]]*)\]\([^)\n]*\)/g`（`integrations/dalton-channel-gateway/src/channels/feishu/card-normalize.ts:611`），遇到 `![图](charts/营收_(Q3).png)` 或 `https://.../fig_(1).png?dl_token=xxx` 会在首个 `)` 截断残留尾部。新方案统一复用 `parseChannelMarkdown`（`integrations/dalton-channel-gateway/src/shared/text.ts:37`）与 `integrations/dalton-channel-gateway/src/shared/sandbox-links.ts:1221-1292` 的 AST 节点区间识别图片与引用定义，同步供 `stripMarkdownImagesForMinimalCard` 调用。 |
| **①** | 重放 / 流中断路径被拒时的失败表情 | **不处理** | 图片诱发的 `200570` 已在发卡出口消化或整卡图片转短文本重发，自然消失；剩余场景需 `deliverReplayFallback`（`integrations/dalton-channel-gateway/src/orchestrator.ts:8747-8775`）在断流重放时同时撞上纯文本最小降级卡被飞书 `200861` 拒收，此时 `fallback_pending` 已结清且 `Typing` 表情已移除，归入不处理。 |
| **②** | 报告 `pending/delivery_uncertain` 路径的失败提醒 | **不处理** | 图片诱发的 `200570` 自然消失；剩余场景需纯文本最小降级卡被 `200861` 拒收且同一时刻网关回传后端的内网 HTTP 断开落入 `delivery_uncertain`（`src/dalton/notify/dispatch.py:6547-6563`、`src/dalton/database/data_task_notifications.py:2365-2369, 2478-2481`），生产触发不到，归入不处理。 |
| **⑤** | HTTP 5xx 兼带卡片内容拒绝码仍降级重发一次 | **不处理** | 飞书开放平台对卡片解析或内容拒绝（`200621`、`230099/200570`、`230099/200861`）固定返回 HTTP `200` 或 `400`，生产环境触发不到 HTTP `5xx` 同时携带卡片拒绝码的响应（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:273-284, 596-605, 998`），归入不处理。 |
| **⑥** | 飞书响应顶层 `err_code` 的优先级 | **不处理** | 飞书 `im/v1/messages` 与 `im/v1/images` 顶层信封恒为 `{ code, msg, error }`（`integrations/dalton-channel-gateway/src/channels/feishu/send.ts:127-132, 229-248`），顶层 `err_code` 在生产中触发不到，归入不处理。 |

---

## 四、分离与插件化边界

1. **通用取流与认领校验留在 `src/dalton`**：
   - `src/dalton/card_media.py`、`src/dalton/app/channels_router.py` 以及认领模块（`src/dalton/database/data_task_notifications.py`、`src/dalton/database/automation_notifications.py`）只处理渠道无关的 `in_flight` + `(delivery_key, delivery_attempt)` 校验、绑定工作区/会话查表与受控字节读取，不出现任何 `"feishu"` 分支、形态判断（`src.dalton.profile`）或写死名称。
2. **卡片解析、上传、票据剥离、体积探针与降级全部放在飞书模块**：
   - 保存时 64 字节 `_GATEWAY_IMG_KEY_PROBE` 站内图片体积探针位于 `src/dalton/channels/feishu/cards.py`；网关侧 Card 2.0 节点遍历、三种图片语法解析、`im.image.create` 上传、进程内 `Map` 缓存、全出口（预构建卡片、结构化卡片、最小卡、图表快照、`post`、纯文本 `sendTextMessageFeishu`）无条件票据剥离、单图短文本降级以及 `sendCard` / `sendTextChunk` 层的 `200570` 单一处理规则，全部位于 `integrations/dalton-channel-gateway/src/channels/feishu/`（`card-images.ts`、`monitor.ts`、`send.ts`、`card-normalize.ts`、`format.ts`）与 `src/dalton/channels/feishu/`。
   - 网关核心层只通过 `ChannelAdapter.preservesOutboundImageSyntax?: boolean`（`integrations/dalton-channel-gateway/src/channels/adapter.ts:455`）、既有 `SendTextChunkOptions.deliveryKey` / `deliveryAttempt`（`integrations/dalton-channel-gateway/src/channels/adapter.ts:89, 103`）及 `SendCardOptions.deliveryKey` / `deliveryAttempt`（`integrations/dalton-channel-gateway/src/channels/adapter.ts:176-192`）传参；Python 报告侧继续通过 `ChannelCardSender`（`src/dalton/channels/card_sender.py:52-112`）分发。
3. **上游文件零改动**：
   - 两步涉及的文件全部在 `src/dalton/` 与 `integrations/dalton-channel-gateway/` 下，`src/harness/`、`src/server/`、`src/utils/`、`web/src/` 非 dalton 目录及受保护配置文件全部零改动。

---

## 五、两步实施拆分、测试点与手工验收

两步均可独立合入：第 1 步合入后出站行为与今天完全一致；第 2 步合入后完整启用飞书卡片内嵌图片、全出口无条件票据剥离、保存时体积预留与单图降级。

### 第 1 步：严格的内部卡片媒体取流接口（不写新列，出站行为不变）

- **改动文件**：
  - `src/dalton/database/data_task_notifications.py`、`src/dalton/database/automation_notifications.py`：微信与非微信每条 `INSERT` 均显式写 `delivery_attempt = 1`，重认领时用现有的 `_delivery_attempt(existing) + 1`（`src/dalton/database/channel_gateway.py:9814-9824`）算出 `next_attempt` 作为绑定参数写进认领行并放进认领响应（不写 `or 1`、不用 SQL 列上的 `+ 1`、不写新列、不改 `I-7` 进度回写校验，网关 `integrations/dalton-channel-gateway/src/data-task-notifications.ts:341` 解析保持不变）。
  - `src/dalton/channel_deliverables.py`：保持 `is_deliverable_path_allowed` 原样不改，导出底层在线沙箱 / 已确认 `stopped` 离线备份文件读取与 `FileStamp` 版本比对辅助函数供 `card_media` 复用。
  - `src/dalton/card_media.py`（新增）：实现纯路径解析（丢弃查询串与票据）、`{png, jpg, jpeg, gif, webp}` 扩展名入口校验、`status == 'in_flight'` + `(delivery_key, delivery_attempt)` 与 `outgoing` 兼容的 `X-Gateway-Epoch` 校验、A/B/C 三条链路可信工作区与可信会话查表（链路 B 先按 `dalton_notify_deliveries.delivery_id = 认领行.execution_id` 查通知行再用通知行 `execution_id` 查执行记录；链路 C 只验绑定工作区归属并在已有 `FileStamp` 时复用版本核验）以及 `10 MiB` 限长和魔数校验。
  - `src/dalton/app/channels_router.py`：挂载 `GET /api/v1/dalton/channels/internal/card-media`。
- **定向测试点**（`tests/unit/dalton/`）：
  - 三条链路正向取流与首次/重认领 `delivery_attempt`：链路 A（`automation_report` 与 `card_push`，含普通会话、Home 会话与 `origin_automation_id` 推卡）、链路 B（`automation_completion`）、链路 C（`agent_send` 与 `fallback`，含未在 `turn_deliverables` 登记的工作区图表以及已有 `FileStamp` 时的版本一致/篡改拦截）在 `in_flight` + 匹配 `delivery_attempt`（首次为 `1`，重认领递增为 `2`）下准确读取。
  - 越权与拒绝矩阵：① **替换有效的 `delivery_key`**（换成另一条 `in_flight` 投递的 `delivery_key` 读取原投递的工作区或会话图片因归属不符被拒；换成已完成/非 `in_flight` 的 `delivery_key` → 403）；② **链路 A/B 同工作区内未在持久化卡片引用的文件** → 404；③ **旧的 `attempt`**（重认领递增后的旧 `delivery_attempt` → 409）；④ **`outgoing` 网关**（不带 `X-Gateway-Epoch` 正常放行，显式带过期 `X-Gateway-Epoch` → 409）；⑤ 跨工作区路径、会话不匹配的 `private-media`、`dl_token` / `share_token` / `media_token`、`.tiff` / `.ico` / `.svg`、`>10 MiB` 全部拒绝。
- **手工验收方法**：
  - 合入第 1 步后，验证现有飞书/Discord 报告、摘要与对话消息出站结果与改动前完全一致；用渠道服务令牌请求 `/api/v1/dalton/channels/internal/card-media` 逐项验证正向读取与上述越权拒绝响应。

### 第 2 步：飞书卡片保留 `!`、体积探针、上传 `img_key`、全出口剥离票据与 `200570` 降级

> 范围收窄（第 2 轮定稿）：**只有行内图片 `![说明](路径)`（及内联 `<img ...>`）换成飞书图片；引用式图片保持原文本**（后端保存体积探针与网关发卡替换均不处理引用式图片 `![说明][ref]`）。

- **改动文件**：
  - `src/dalton/notify/dispatch.py`：`classify_external_workspace_destination` 与 `rewrite_workspace_links_for_external` 增加默认关闭的 `preserve_image_syntax: bool = False`（仅开启时将 `private-media/response-images/` 判为 `keep` 并保留 `!`）；`_strip_non_http_markdown_links` 增加 `preserve_images: bool = False`；仅 `extract_card_sections` 开启这两个参数；保存单张摘要卡（`:7294-7340`，`:7334` 落库前）改用统一 64 字节体积探针量体积。
  - `src/dalton/channels/feishu/cards.py`、`src/dalton/notify/card_validate.py`：在 `_replace_card_img_placeholders_for_size`（`src/dalton/channels/feishu/cards.py:451-476`）中将 `markdown` 节点内每个站内图片引用的目标按既有 64 字节探针 `_GATEWAY_IMG_KEY_PROBE`（`:17-18`）核算体积；`validate_feishu_card`（`src/dalton/notify/card_validate.py:936-965`）与 `prepare_card_batch`（`src/dalton/database/automation_reports.py:977-1019`）统一使用该探针量体积。
  - `src/dalton/channels/card_sender.py`、`src/dalton/channels/feishu/__init__.py`、`src/dalton/database/automation_reports.py`、`src/dalton/services/card_push.py`：通过 `ChannelCardSender` 让飞书卡片 `markdown` 节点在保存改写时开启 `preserve_image_syntax=True`（纯文本报告与 `failure_text` 保持关闭）；`_scan_string`（`src/dalton/database/automation_reports.py:1715-1727`）默认行为不变，仅飞书卡片（报告卡片与对话推卡）的 `markdown` 节点保存校验开启会话图放行并复用 `src/dalton/storage_refs.py:2352-2389` 的 `extract_response_image_object_key`。
  - `src/dalton/database/channel_gateway.py`：`get_inbound_run_delivery_progress` 对所有带 `effective_run_id` 的回合返回无票据 `resolved_run_images` 与 `resolved_run_images_by_message`。
  - `integrations/dalton-channel-gateway/src/backend-client.ts`：新增 `downloadCardMedia({ deliveryKey, deliveryAttempt, path })`。
  - `integrations/dalton-channel-gateway/src/channels/adapter.ts`、`integrations/dalton-channel-gateway/src/shared/sandbox-links.ts`、`integrations/dalton-channel-gateway/src/delivery-service.ts`、`integrations/dalton-channel-gateway/src/data-task-notifications.ts`、`integrations/dalton-channel-gateway/src/orchestrator.ts`：`ChannelAdapter` 增加 `preservesOutboundImageSyntax?: boolean`；`SendCardOptions` 增加 `deliveryKey` / `deliveryAttempt`（`SendTextChunkOptions.deliveryAttempt` 与 `integrations/dalton-channel-gateway/src/delivery-service.ts:1659` `effectiveWeixinAttempt` 保持现有字段与传递方式不变，由飞书适配器直接读取）；`sandbox-links.ts` 支持 `preserveImageSyntax?: boolean` 并导出 `collectAstCodeRanges` 与引用定义辅助函数配合 `integrations/dalton-channel-gateway/src/shared/text.ts` 的 `parseChannelMarkdown` 复用；`orchestrator.ts` 仅在 `adapter.preservesOutboundImageSyntax === true` 时以无票据 `resolved_run_images` 优先覆盖实时、断流重放与 `:imgfix` 映射。
  - `integrations/dalton-channel-gateway/src/channels/feishu/card-images.ts`（新增）、`integrations/dalton-channel-gateway/src/channels/feishu/format.ts`、`integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts`、`integrations/dalton-channel-gateway/src/channels/feishu/send.ts`、`integrations/dalton-channel-gateway/src/channels/feishu/card-normalize.ts`：在 `format.ts` 的 `chunkFeishuOutboundText`（`:706-760`）接入与 Python `_GATEWAY_IMG_KEY_PROBE` 等长（64 字节）的 TS 体积探针；在 `card-images.ts` 与发卡出口实现与后端 `src/utils/error_text.py:64-67` 同构的 `isCredentialParam` 与路径票据剥离（不依赖 `deliveryKey`，无条件接入全部卡片、图表快照、最小卡 `fallbackSourceCard`、`post`、`sendTextMessageFeishu` 纯文本与异常兜底）、三种图片语法解析、内网取流与 `uploadImageFeishu` 上传、进程内 `Map` 缓存与失败清理在途项、不超过 64 字节的短文本降级（`sendCard` / `sendTextChunk` 一次只发一张卡不再分片，`assertFeishuCardWithinEnvelope` 仅作兜底）、按实际发出卡片是否含图片组件（含 `markdown` 图片、已有 `tag: "img"` 与 `SendCardOptions.images` 展开图）处理 `200570`（有图则清本卡缓存键并全图换短文本再发完整卡片，无图保持最小卡兜底），以及 `stripMarkdownImagesForMinimalCard` 复用同一解析器收口边角 ③④。
- **定向测试点**（`tests/unit/dalton/` 与 `integrations/dalton-channel-gateway/test/`）：
  - 真实认领与适配器调用全链路：链路 A（定时报告；**从真实推卡入口 `card_push.py` 发起**，覆盖普通工作区会话、Home 会话、`origin_automation_id` 恢复会话，同时含 `![图](private-media/response-images/...)` 与工作区图片走通入库校验到取流与发卡）、链路 B（自动任务完成摘要，含跨分区引用式图片按纯文本降级）、链路 C（**走真实 `I-6` 认领与 `DeliveryService` → `FeishuChannelAdapter.sendTextChunk` 适配器调用**，覆盖实时、断流重放、`:imgfix`，以及未登记在 `turn_deliverables` 的工作区 PNG）下的行内图片、引用式图片、`<img alt="同比 > 20%" src="...">` 全部正常上传；`.tiff` / `.ico` / `.svg` 直接短文本降级。
  - 凭据一致性与全出口无条件零票据：用同一组样例锁住 TS `isCredentialParam` 与 Python `src/utils/error_text.py:64-67` `is_credential_param` 结果一致；验证首次卡片请求体、降级重试请求体、`200621` `fallbackSourceCard`、**无 `deliveryKey` 的图表快照卡片（不取站内图，且标题/正文含票据链接时请求体中不含票据）**、普通 `post` 请求体、**纯文本 `sendTextMessage`（`msg_type: "text"`）请求体**，以及代码块与行内代码内的查询凭据和 `/api/v1/threads/{tid}/media/{media_token}` 等路径票据全部剥净；上传或解析函数抛错时仍发出剥离后的卡片。
  - 体积预算、`200570` 按实发图片判断与渠道隔离：覆盖**「接近上限、含多张图片的卡片经 64 字节探针在 `card_validate.py` / `prepare_card_batch` / `dispatch.py` / `chunkFeishuOutboundText` 预留后，无论替换真实 `img_key` 还是降级为 `<= 64` 字节短文本，均在 `FEISHU_CARD_MAX_BYTES` 预算内单卡发出（发送时不再分片）」**、`assertFeishuCardWithinEnvelope` 超限全图换短文本兜底；验证实际发出卡片含图片组件（分别覆盖 `markdown` 图片、已有 `tag: "img"` 组件与 `SendCardOptions.images` 展开图）收到 `200570` 时交回 `sendCard` / `sendTextChunk` 层清缓存键（未用缓存则跳过）并将所有图片换短文本再发完整卡片，无图片组件收到 `200570` 或收到 `200621` / `200861` 时保持最小卡兜底；验证 `_scan_string` 对纯文本报告与 `failure_text` 仍拒绝会话图，仅飞书卡片 `markdown` 节点放行；验证 Discord、Weixin、纯文本报告、`failure_text`、`extract_summary_lines` 文字零变化。
- **手工验收方法**：
  1. **链路 A（定时报告 + 对话推卡）**：① 真跑一条带 `report_profile` 的定时报告任务（含表格、折叠面板、三种图片写法）推送飞书（含 `outgoing` 网关模式）；② 从真实推卡入口 `card_push.py` 发起对话推卡（含 `![图](private-media/response-images/...)` 与工作区图片），分别在普通工作区会话、**Home 会话**、**带 `origin_automation_id` 的恢复报告会话**各验一次，确认均通过入库校验、取流并在卡片内渲染图片。
  2. **链路 B（自动任务完成摘要）**：真跑一次开启飞书完成通知的自动任务并生成沙箱图表，确认飞书完成摘要卡片直接显示图表。
  3. **链路 C（真实认领 + 实时、断流重放、`:imgfix`）**：在飞书会话中走真实 `I-6` 认领与适配器调用，分别触发实时流式回复、SSE 断流重放、`:imgfix` 补发（含 `ExecuteCode` 直接写出未进 `turn_deliverables` 的图表），确认三条子路径均收到带表格与内嵌图片的完整卡片。
  4. **体积预算、图表快照/纯文本零票据、非飞书回归与报文核对**：① 构造接近 `30_720` 字节且含多张图片的卡片（覆盖预构建卡与链路 C Markdown），验证经统一 64 字节探针预留后，无论替换 `img_key` 还是单图降级短文本均在预算内单卡发出；② 触发标题含票据链接的图表快照卡片及飞书纯文本发送（`sendTextMessage`），核对请求体中均不含票据；③ 核对 Discord / 纯文本报告输出文字不变、上传函数抛错时卡片照常发出；④ 记录**首次飞书请求与 `200570` 降级重发请求的完整卡片 JSON 内容**，逐项核对票据已彻底清理、表格与折叠面板完整保留。
