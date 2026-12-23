# 个人云盘（Drive）开放设计稿

状态：已开放（第 5 步已落地，待 lead 完成真实环境隔离实测），与 `docs/dalton/design/computer-cli.md` 同步

## 1. 现状与删减清单

### 1.1 现状
1. **开关与默认开放**：Everflow 覆盖层配置 `config.dalton.yaml` 与独立核心配置 `config.core.yaml` 均默认设 `features.drive.enabled: true`、`gate: none`（`finder_sync` 保持 `enabled: false`）；旧启动硬阻断 `drive_disabled_reasons` / `is_drive_blocked_by_dalton` / `check_drive_startup_guard` 已移除。应急关盘仅通过 `features.drive.enabled: false` 控制。
2. **已落地基线**：① 无挂载句柄 `UnmountedDriveMount` 与 `/api/v1/livefs/drive/*` 的 404 门控已在 `src/dalton/drive_support.py` 合入；② 成员删除「转交管理员」的个人云盘原地改绑已由 `#1144` 在 `src/dalton/database/member_drive_transfer.py` 合入；③ 跨人回合在 `src/harness/agent/agent.py` 与 `src/harness/agent/filesystem_routes.py` 已关闭 `gates.drive` 并切为 `NothingHere`，见 `src/server/agent_files/routes.py`；④ 分享链接表结构已在 `migrations/versions/183_drive_links.py` 就位；⑤ `langalpha-doc/references/drive.md` 已恢复上游原文，Dalton 差异（无电脑挂载、普通文件 30 天 / 10 个旧版本）集中在 `src/dalton/content_assembly.py` 覆盖层。
3. **分离与插件化边界**：部署形态（Profile）只用 `src.dalton.profile`，能力开关（Capability）只用 `src.dalton.capabilities` 与前端 `web/src/hooks/useCapabilities.ts`；上游文件只留 1–3 行 `DALTON-HOOK(<名>)` 注释调用，逻辑放在 `src/dalton/` 或 `web/src/lib/dalton/`。

### 1.2 删掉与保留的代码
- **已删掉**：
  1. `src/dalton/capability_parts/guards.py` 中的 `drive_disabled_reasons`、`is_drive_blocked_by_dalton`、`check_drive_startup_guard`，以及 `src/dalton/capabilities.py`、`src/config/features.py`、`src/server/app/lifespan.py` 里的对应引用。
  2. `src/dalton/content_assembly.py` 中对 `langalpha-doc` 的云盘开关裁剪，以及 `plugins/langalpha_service/skills/langalpha-doc/references/drive.md` 顶部的 `DALTON-HOOK(drive-guidance)` 管理员启用说明块，已恢复上游 `drive.md` 原文。
- **保留及原因**：
  1. `src/server/app/drive.py:85-103` 与 `src/server/app/drive_memo.py:50` 的 `_DriveGateRoute`，以及 `src/server/app/drive_mount.py:60-79` 的 `_DriveMountGateRoute`，用于应急关盘与永久关闭沙箱磁盘挂载；`src/server/app/artifacts/drive_links.py` 已由 `drive.open` 内部特性校验拦截，无需再挂 `_DriveGateRoute`。
  2. `src/config/models.py:619-628` 与 `src/config/features.py:286` 的 `DALTON-HOOK(drive-long-history)`，保留普通文件 30 天与最多 10 个旧二进制版本的窗口。

## 2. 方案与已落地实现

### 2.1 不挂载磁盘：文件工具直连与 `la drive` 命令行
1. **无挂载句柄与挂载接口全关**：服务端直连模式不在沙箱（Sandbox）磁盘落任何云盘文件，避免同机跨人启停竞态。`src/dalton/drive_support.py:31` 定义 `DRIVE_COMPUTER_MOUNT_ENABLED = False` 与 `UnmountedDriveMount(DriveMount)`，由 `LivefsMixin._hand_drive` 单点注入，零等待返回 `DriveDisk.UNAVAILABLE` 或 `DriveDisk.OFF`，避免 Docker 容器抢锁跑 `drive-stop` 阻塞 8 秒，见 `src/server/services/computer_manager/_livefs.py:54-69`、`src/harness/agent/tools/mount_guard.py:17,87`。`_DriveMountGateRoute` 在鉴权前拒绝全部 `/api/v1/livefs/drive/*` 请求并返回 404，见 `src/server/app/drive_mount.py:60-79`。
2. **复用上游提示词、参考页与备忘录检出**：电脑命令行工具（CLI，Command-Line Interface）开启后，原样使用上游 `src/harness/agent/prompts/templates/components/drive.md.j2:1-22` 与 `references/drive.md:11-98`。文本读写走 `Read / Write / Edit / Glob / Grep`，整读与编辑上限 16 MB，单次写入上限 50 MB，见 `src/server/agent_files/drive.py:100`、`src/config/models.py:678`；列目录、移动删除、二进制导入导出 `la drive get / put` 及备忘录（Memo）修改前的 `la drive checkout` 检出统一走 `la drive`，与挂载守卫 `DRIVE_UNAVAILABLE` 的原生提示完全一致，见 `src/harness/core/sandbox/drive_mount.py:137-140`。
3. **跨人隔离机制**：文件工具侧在跨人回合已走 `NothingHere` 且不发 `<drive_system>`。命令行侧不在云盘路由逐请求查库，而是在跨人回合以及跨人子代理启动与恢复的运行记录落库后、进入沙箱前，调用 `computer_token_core.revoke` 严格原地过期该电脑的当前与上一枚 `lac1.*` 令牌并清除 Redis 镜像，作废失败就不进沙箱；同时在 `cli_tokens.keep()` 铸出后、写沙箱前核查该电脑是否存在活跃跨人回合、子代理或后台命令 `command_runs`，为真或查库失败即作废不写，同事任务在沙箱内调 `la drive` 直接收到 `401`，详见 `docs/dalton/design/computer-cli.md` §3.2。

### 2.2 成员删除过户与三种模式现状（`#1144` 已合入）
1. **`transfer_to_admin` 原地改绑现状**：`src/dalton/database/member_drive_transfer.py:215` 的 `transfer_member_drive` 已在 `src/dalton/database/member_transfer_sql.py:781,1066` 的 `transfer_db` 与 `retire_source_user` 两处同事务幂等调用，搬完后同事务删除源 `drive_spaces` 行作为唯一完成标记，旧 `"skipped_until_drive_on"` 占位已移除。只要源个人空间存在，即使没有存活条目也会先锁定并撤销 `uploading / verifying` 上传租约，将其置为 `aborted` 并改绑目标空间，配合 `src/server/database/drive/uploads.py:249-258` 提交围栏防止事后落出新版本。若存在存活条目，则调用 `get_or_create_home_workspace(actor, conn=c)` 与支持传入事务连接的 `spaces.personal_space(actor, conn=c)`，按通用唯一识别码（UUID）升序 `FOR UPDATE` 锁定源与目标 `drive_spaces`，把存活条目迁入清洗后的 `来自 <成员>` 目录，按 `copies._CONTENTS_SQL` 合并文本检索索引并保留原 `blob_user_id`，重算路径与版本序号，更新版本与备忘录记录后调 `retention.reconcile` 校平计数且不受目标 5 GiB 配额阻断，事务提交后调 `drive_feed.announce` 推送实时刷新，见 `src/server/database/workspace.py:161`、`src/server/database/drive/spaces.py:130`、`copies.py:99-114`、`retention.py:165-189`。存活条目的评论迁至管理员 `Home`，`drive_link` 短码与受众保留，属主经 `OWNER_SQL` 自动转为管理员后继续有效，见 `src/server/database/artifacts/comments.py:936`、`records.py:48-55`。
2. **`trash_30d` 与 `seal_external` 现状**：`trash_30d` 期内由 `admit_caller` 拦截访问，到期删除 `drive_spaces` 时经外键 `share_links_drive_entry_id_fkey` 级联删除 `drive_link` 与评论，底层块由 `WorkspaceFileGCService` 回收；`seal_external` 原位保留数据并拦截访问，见 `src/server/utils/api.py:186`、`src/dalton/database/member_purge_sql.py:525`。

### 2.3 存储、配额与界面分享
- **存储与备份**：`docker-compose.dalton.yml:187-188,196` 与 `docker-compose.core.yml:106-109` 统一配置 MinIO 内存上限 `1g` 与 `MINIO_API_STALE_UPLOADS_EXPIRY=168h`，外部对象存储为 `uploads/` 配置至少 7 天未完成分片清理，见 `src/server/app/lifespan.py:1105`。每人默认 5 GiB，无对象存储时为 512 MiB，保留 30 天与 10 个旧二进制版本，见 `src/config/models.py:620-628,669-705`；主库与对象存储 `blobs/` 均已被两套形态现有备份覆盖，见 `scripts/standalone/backup.sh:2075,2438`。
- **界面与分享**：桌面侧栏展示 `/drive`，手机底栏收入「更多」，见 `web/src/components/nav/navItems.ts:41`、`web/src/lib/dalton/mobileBottomNav.ts:51-57`；`web/src/lib/dalton/` 辅助函数统一在同事工作区隐藏云盘入口与「存到云盘」，覆盖 `FilePanel.tsx:691,1355`、`useWorkspacePanel.tsx:49`、`ChatView.tsx:279,1572-1575`、`usePanelTarget.ts:148-151`。外部成员可用本人云盘但创建分享链接返回 403，见 `src/server/app/artifacts/drive_links.py:81`、`DriveShareDialog.tsx:25`；`src/server/app/artifacts/records.py:878` 取消分享与 `src/dalton/artifact_following.py` 自动更新均兼容 `workspace_id IS NULL`。

## 3. 否决的替代方案

1. **把云盘挂载进沙箱并动态启停**：同机跨人回合高频切换存在启停竞态并打断主人命令，不挂载加 `la drive` 更简单且沙箱磁盘零残留。
2. **仅在 `due()` 或 `wanted()` 返回关闭**：Docker 电脑仍会跑 `drive-stop` 阻塞等待 8 秒并误报 `DRIVE_NOT_HERE`。
3. **另写令牌关闭态免检出备忘录与裁剪版 `drive.md`**：直接开启电脑命令行即可原样复用上游，少维护一整套分支。

## 4. 配置与应急关盘真实门控

零新增数据库迁移。应急关盘时，将覆盖层 `features.drive.enabled` 设回 `false` 并重启或重建后端，数据原位保留，各入口按现有真实门控关闭：
1. **云盘与备忘录接口**：`/api/v1/drive/*` 与 `/api/v1/drive/*/memos*` 经 `_DriveGateRoute` 查 `is_feature_enabled_system("drive")` 直接返回 404，见 `drive.py:85-103`、`drive_memo.py:50`；`/api/v1/livefs/drive/*` 经 `_DriveMountGateRoute` 恒回 404，见 `drive_mount.py:60-79`。
2. **云盘分享管理与外链访问**：`/api/v1/drive/{space}/links` 与 `/api/v1/artifacts/{id}*` 中的云盘条目经 `drive.open` 与 `drive.enabled` 查用户 `drive` 特性返回 404，见 `drive_links.py:51,74`、`records.py:181,206`、`src/server/services/drive/service.py:134,148`；已发出的分享页 `/s/{code}` 与预览代理经 `drive_links.drive_on` 关闭访问，评论投递经 `drive.sends_comments` 与 `SENDABLE_SQL` 暂停，见 `src/server/app/share_access.py:453`、`src/server/preview_proxy/artifacts.py:302`、`src/server/services/artifacts/drive_links.py:89`、`service.py:139`、`src/server/database/artifacts/records.py:82`。
3. **智能体与后台任务**：提示词停发 `<drive_system>` 且文件工具 `DriveRoute` 关闭，旧备忘录归档 `former_memos.settle` 与回收站清理 `DriveTrashSweep` 停止，仅关盘前已签发的二进制对象存储直链在最长 `LINK_TTL_S = 300` 秒内自然过期，见 `agent.py:610`、`filesystem_routes.py:246`、`src/server/handlers/chat/agent_run.py:1299`、`lifespan.py:1064`、`service.py:446`。

## 5. 分步计划与实测清单（第 5 步已开盘）

第 1–4 步均保持 `features.drive.enabled: false`，第 5 步已完成默认开盘：

| 步骤 | 状态与依赖 | 上线可见变化 | 验收方法与范围 |
|---|---|---|---|
| **1. 无挂载句柄与关挂载接口** | 已合入 `d8956a4e9` | 云盘仍关 | `src/dalton/drive_support.py`、`_livefs.py`、`app/drive_mount.py`、`test_drive_colleague_guard.py` 已上线 |
| **2. 依赖电脑命令行打开** | 已合入（`COMPUTER_CLI` 默认开启） | 电脑内 `la` 可用，云盘仍关 | 按 `docs/dalton/design/computer-cli.md` §6 验收跨人启动作废令牌 |
| **3. 成员删除云盘过户** | 已合入 `#1144` | 云盘仍关，删人兼容云盘 | `src/dalton/database/member_drive_transfer.py`、`member_transfer_sql.py`、`drive/spaces.py`、`test_member_drive_transfer_db.py` 已覆盖 |
| **4. 同事界面与分享自动更新** | 已合入 | 同事面板隐藏云盘与「存到云盘」，云盘仍关 | 前后端验证同事工作区隐藏云盘与「存到云盘」、外部成员分享 403、停止分享与 `artifact_following.py` 自动更新 |
| **5. 存储生效、去共享阻断并开盘** | **已落地（857 线；待 lead 执行真实环境隔离实测）** | **个人云盘与公司共用云盘全员默认开放（仅核心无团队登录时仅个人空间）** | 已移除 `drive_disabled_reasons` / `is_drive_blocked_by_dalton` / `check_drive_startup_guard`，已删除 `content_assembly.py` 云盘开关裁剪与 `references/drive.md` 管理员启用说明（恢复上游原文，Dalton 差异写在 `content_assembly.py` 覆盖层），`config.dalton.yaml` 与 `config.core.yaml` 均设 `features.drive.enabled: true`，已核对备份与清理覆盖全部 12 张 `drive_*` 表与 `blobs/` 前缀并更新 `OPERATIONS.md`；隔离实测项目见表下 |

**隔离环境实测**：① 主人 A 用文件工具读写文本、用 `la drive put / get` 传二进制、`la drive checkout` 加 `Edit` 更新备忘录，调 `/api/v1/livefs/drive/spaces` 回 404；② 同事 B 在共享工作区发回合（含子代理与后台命令），无 `<drive_system>` 与 `la`，期间容器内 `la drive ls` 回 401，任务前或期间复制出的令牌在任务结束后再用仍回 401，读不到主人云盘；③ 外部成员 E 分享回 403，删除 B 转交管理员 M 后不刷新可见 `来自 B` 且原分享链接继续有效。
