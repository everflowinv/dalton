# 定时数据任务取飞书邮件附件（高盛 PB 周报 T58 改走飞书）

状态：已定稿（12-19，Opus 与 codex 两轮设计评审意见已并入），实施中。

## 背景

- T58 `gs-pb-weekly-rundown`（`scripts/dalton/data_assets/scripts/gs_pb_weekly.py`，宿主机数据任务，每周六 09:00 美东）现在用 `gws` 搜 Gmail（标题含 "US Equities Weekly Rundown"、带 PDF 附件），下载 PDF 后解析入库。`gws` 计划 01-31 前退役。
- 这封周报本来就发到用户本人的飞书个人邮箱。
- 数据任务链路（`scheduler.py` → `host_task_daemon.py` → 宿主机子进程）现在没有飞书读信能力。已有的飞书读信：
  - 研究宿主晨晚报：`mail_bundle` 加只读 UDS 代理，和会话执行记录、`AM/PM` 班次绑定；
  - 后端 `src/dalton/integrations/feishu_mail.py`（`FeishuPersonalMailClient`）。

## 比较过的方案

- **A：宿主机守护进程起只读 UDS 代理**。改动涉及调度器、宿主机协议、守护进程、代理、T58 共 6 处。晨晚报的授权链路绑定会话执行记录，要拆开重做，T58 还得再写一份 UDS 客户端。为每周一次、10 分钟的任务搬一整套机制，不采用。
- **B：后端加只读内部路由，用 `INTERNAL_SERVICE_TOKEN` 鉴权**。持有服务令牌的任何数据任务都能读到个人邮箱，和保险库「服务令牌拿不到个人机密」（`refuse_service_token`）的立场相反，不采用。
- **E（采用）：调度器在后端代取附件，存成文件交给任务**。令牌不出后端。

## 设计（方案 E）

1. **任务清单加通用声明**（Everflow 插件的 `manifest.yaml`，`DataTaskManifestEntry` 加一个可选字段）：
   ```yaml
   mail_attachments:
     subject_contains: "US Equities Weekly Rundown"
     filename_suffix: ".pdf"
     since_days: 8
   ```
   标题只写在清单里，核心代码不写任务名或标题。飞书规范化后的附件对象没有 MIME 字段，所以按文件名后缀识别。
2. **调度器**在派发宿主机任务之前，对声明了 `mail_attachments` 的任务调用飞书模块里的一个预取函数（挂在 `CapabilityId.FEISHU_MAIL` 后面）：
   - 身份：数据任务现有的身份（主管理员，`get_primary_admin_user_id_strict`）；令牌用已有的 `get_personal_feishu_mail_token`（`min_remaining_seconds=1800`），不直接调 `ensure_fresh_access_token`。
   - 扫描：`list_folders` 列出全部文件夹；每个文件夹沿 `page_token` 翻页，每页最多 20 个编号合成一次 `messages/batch_get` 批量取信，整页全部处理完后如本页出现过早于 `since_days` 的邮件就不再翻该文件夹的下一页。整个预取（含主管理员查询、取令牌、扫描与附件下载）共用 120 秒总时限；超时算失败，不当作「没有匹配邮件」。附件下载沿用共享的 20 MiB 有界上限（`feishu_mail_codec.py`）。
   - 落盘：每封匹配邮件通过 `src/dalton/data_jobs/safe_fs.py`（`safe_atomic_write_bytes`，权限 `0o600`）安全写到本次运行目录 `$DALTON_RUN_DIR/mail/<message_id>/`，内含 `meta.json`（邮件编号、标题、收件时间、附件原文件名字符串列表）和按原文件名保存的、后缀匹配的附件。宿主运行器已经给任务注入 `DALTON_RUN_DIR`，不新增环境变量，宿主机协议不动。
   - 失败：能力未开、授权缺失（失败码用下划线 `feishu_mail_auth_failed_<code>`）、超时、下载出错都通过已有的 `finalize_task_run` 写明原因并走已有的数据任务失败提醒，不让异常从派发前的插入点上抛。
   - 清理：由调度器单一路径（`_cleanup_run_mail_dir`，锚定受校验的运行目录根）覆盖派发前失败、取消、收尾与接管恢复，统一删除整个 `$DALTON_RUN_DIR/mail/`。个人邮件附件不留在数据卷上。
3. **T58** 删掉 `gws()`、`GMAIL_QUERY`、`pdf_parts`。`fetch_new()` 改为遍历 `$DALTON_RUN_DIR/mail/*/meta.json`（仅认唯一的 `message_id` + 文件名字符串列表格式；列出的 PDF 缺失时明确报错、不写入 `processed` 以便下次重试），用现有的 `state["processed"]` 按飞书邮件编号去重；附件选择（优先文件名含 `rundown` 的 PDF）和用标题补日期的规则沿用现有代码，数据来自 `meta.json`。`secret_names` 保持为空。
4. **没有这项能力时**（独立核心安装没开 `FEISHU_MAIL`，或主管理员没授权飞书邮箱）：任务以清楚的原因失败，走已有失败提醒，不另加开关或降级分支。

## 已知取舍

- 读的是主管理员本人的飞书邮箱。主管理员换人时，T58 会改读新管理员的邮箱；这种交接很少，届时由新管理员授权或调整订阅，不为此加绑定机制。

## 不做

- 不加令牌续期、授权批次复核、附件限速、去重数据库。
- 不复用研究宿主的 `feishu_mail.user_folders`（后端读不到），扫全部文件夹。
- 不为多个邮箱、公共邮箱预留分支。

## 实施前确认

- 在生产只读确认主管理员已授权飞书邮箱只读。

## 涉及文件

调度器（`src/dalton/data_jobs/scheduler.py`）、飞书模块（`src/dalton/integrations/feishu_mail.py`、`feishu_mail_codec.py`、`feishu_mail_prefetch.py` 与 `scripts/dalton/feishu_mail_uds_proxy.py`）、清单模型与 `manifest.yaml`、`gs_pb_weekly.py` 及测试、数据任务 README。宿主机守护进程和协议不动。
