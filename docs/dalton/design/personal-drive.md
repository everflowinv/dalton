# 个人云盘（Drive）开放设计稿

状态：已定稿（2026-12-23，两位审查者三轮意见已处理，按上游第 33 次同步 `d1b78f3a6` 合入后的基线编写）

## 1. 现状与删减清单

### 1.1 现状
1. **开关与启动守卫**：Everflow 覆盖层配置（Overlay，`config.dalton.yaml:94-95`）与独立核心（Standalone Core，`config.core.yaml:36-37`）均设 `features.drive.enabled: false`。`src/dalton/capability_parts/guards.py:251-314`（由 `src/dalton/capabilities.py:39-43` 导出）在 `colleague_sharing`（同事工作区共享）、`colleague_dispatch`（同事工作区派发，`guards.py:267-268`）或 `computer_cli_tokens`（电脑命令行令牌，`:269-270`）开启时，经 `src/config/features.py:697-706` 与 `src/server/app/lifespan.py:1058-1064` 强制关闭 Drive（个人云盘）。
2. **已有隔离与基线**：跨人回合在 `src/harness/agent/agent.py:590-622` 与 `src/harness/agent/filesystem_routes.py:246-274` 已关闭 `gates.drive` 并走 `NothingHere`（`src/server/agent_files/routes.py:90`）。`docs/dalton/design/member-removal.md:451-458` 要求开云盘前补齐 `transfer_to_admin` 过户；第 33 次同步新增迁移 `migrations/versions/183_drive_links.py:15-53`（`share_links.kind='drive_link'`、`workspace_id IS NULL`、`audience_team_id`）。
3. **分离与插件化边界**：部署形态（Profile）只用 `src.dalton.profile`（`src/dalton/profile.py:1-90`），能力（Capability）只用 `src.dalton.capabilities`（`src/dalton/capabilities.py:34,176`，新增命令行令牌判断统一调 `runtime_switch_enabled("computer_cli_tokens")`；前端用 `web/src/hooks/useCapabilities.ts:1-60`）；上游文件只留 1–3 行 `DALTON-HOOK(<名>)` 代码注释调用，逻辑放在 `src/dalton/` 或 `web/src/lib/dalton/`。

### 1.2 删掉与保留的代码
- **删掉（6 处）**：
  1. `src/dalton/capability_parts/guards.py:267-268` 的 `colleague_sharing` / `colleague_dispatch` 阻断分支。
  2. `src/server/services/computer_manager/_lifecycle.py:400-420` 失效的温路径卸载分支。
  3. `src/server/services/livefs/drive_mount.py:187-208,235,267,483,523,539` 的跨人挂载收敛钩子与 `caller_user_id` 参数。
  4. `src/server/app/drive_mount.py:100-123` 的 `_refuse_if_cross_user` 及文件内 15 处调用（`:226–850`，挂载接口整体关闭后已无入口可达）。
  5. `src/dalton/content_assembly.py:392-436` 对 `drive.md` 的 8 处 `.replace()`，以及 `plugins/langalpha_service/skills/langalpha-doc/references/drive.md:3-10` 的旧 `DALTON-HOOK(drive-guidance)` 说明块（上游 `drive.md` 恢复原样）。
  6. `src/dalton/database/member_transfer_sql.py:960` 的 `"drive_spaces": "skipped_until_drive_on"` 占位。
- **保留（原因）**：
  - `src/dalton/capability_parts/guards.py:269-270` 的 `computer_cli_tokens` 启动阻断（防误开静态电脑令牌）。
  - `src/server/app/drive.py:83-103`、`src/server/app/drive_memo.py:50`、`src/server/app/drive_mount.py:57-78` 的 `_DriveGateRoute` / `_DriveMountGateRoute`（应急关盘统一回 404，`_DriveGateRoute` 同步挂到 `src/server/app/artifacts/drive_links.py:27`）。
  - `src/config/models.py:619-628` 与 `src/config/features.py:286` 的 `DALTON-HOOK(drive-long-history)`（普通文件保留 30 天、最多 10 个旧二进制版本）。

---

## 2. 方案与理由

### 2.1 第一版不挂载：服务端文件工具直连 + 关闭挂载接口
1. **不挂载原因**：服务端 `DriveRoute` 直连模式（与上游 SSH〔安全外壳远程连接〕电脑相同）不在沙箱容器磁盘落任何云盘字节，跨人同机执行天然隔离、无启停竞态且不打断主人命令。
2. **单入口无挂载句柄与挂载接口整体关闭**：
   - `src/dalton/` 定义常量 `DRIVE_COMPUTER_MOUNT_ENABLED = False` 与子类 `UnmountedDriveMount(DriveMount)`；`LivefsMixin._hand_drive`（`src/server/services/computer_manager/_livefs.py:54-69`）加 1 行 `DALTON-HOOK(drive-no-mount)`，按精确句柄类型缓存并写入 `sandbox.drive`，一处覆盖预热与 LiveFS（实时文件挂载守护进程）启动（`src/server/app/workspaces.py:678,802,832`、`src/server/app/computers.py:1181`、`_machines.py:1626`、`_livefs.py:115`）、`_keep_drive`（`_livefs.py:146`、`_provisioning.py:1386`）、`converge_soon`（空返回）、`on_disk`（按 `src/server/services/livefs/drive_mount.py:580-587` 零等待返回 `DriveDisk.UNAVAILABLE` 或 `DriveDisk.OFF`）及 `push_saves`/`after`（`src/harness/core/sandbox/livefs_mount.py:301,310`）。这避免了在 Docker（容器沙箱，`mounts_livefs == True`，`src/harness/core/sandbox/runtime.py:821`）上只改 `due()`/`wanted()` 导致 `_converge`（`livefs/drive_mount.py:283-307`）抢锁跑 `drive-stop`、阻塞等待 `DRIVE_WAIT_S = 8.0` 秒（`src/harness/agent/tools/mount_guard.py:17,87`）并误报 `DRIVE_NOT_HERE`。
   - `src/server/app/drive_mount.py:57-78` 的 `_DriveMountGateRoute` 读取同一个 `DRIVE_COMPUTER_MOUNT_ENABLED` 常量，在鉴权前统一拒绝全部 `/api/v1/livefs/drive/*` 请求（回 404），防止持有效 LiveFS 令牌的容器进程在回合内外直调云盘挂载接口；普通 LiveFS 接口（`src/server/app/livefs.py`）独立运行不受影响。
3. **Docker 电脑工具可用性与 `drive.md.j2` 分支**：
   - `DriveRoute`（`src/server/agent_files/routes.py:69-79`、`src/server/agent_files/drive.py:4-8,561-920`）在后端进程内直连 `drive.service`（整读/编辑上限 16 MB `:100`，单次写入上限 50 MB `src/config/models.py:678`），独立于 `mounts_livefs`；`FileMountNoticeMiddleware`（`src/harness/agent/middleware/file_mount_notice.py:64-98`）仅观察 `sandbox.livefs` 保持静默。
   - `src/harness/agent/prompts/templates/components/drive.md.j2:1-22` 用 3 行 `{# DALTON-HOOK(computer-cli-tokens-off) #}` 在 `not computer_cli_tokens_enabled`（`src/harness/agent/prompts/loader.py:255` 已注入）时输出 `src/dalton/` 渲染的服务端工具分支。
4. **跨人隔离与使用边界**：
   - `is_cross_user_turn` 已覆盖主代理提示词（`src/harness/agent/agent.py:590-622`）、文件工具路由（`src/harness/agent/filesystem_routes.py:246-274` 切为 `NothingHere`）、子代理（`src/harness/agent/subagents/assembly.py:93-123`）与跨电脑工具（`agent.py:1342-1365` 保留调用者身份）；`src/server/agent_files/drive.py` 的跨人拦截（`:336-347`）**不用改**，仅在 `:179-182,423-460,926-929` 与 `src/harness/core/sandbox/drive_mount.py:135-139` 加薄钩子在令牌关闭时提示用文件工具或网页搬运。
   - 大表（Parquet、Excel、>16 MB CSV）先放进工作区用代码分析，产出可在文件面板点「存到云盘」；现成工具（`CopyFile` `src/harness/agent/tools/copy_file.py:1-18,47-48`、`colleague_workspace` `src/dalton/tools/colleague_workspace_tools.py:223-325`）没有「从云盘复制到工作区」能力，保持现有工具集不新增工具。重命名、移动、删除与备忘录（Memo）打标在网页 `/drive` 完成；已标备忘录的正文由智能体直接 `Write`/`Edit` 更新。

### 2.2 成员删除过户与三种模式
1. **采用原地改绑（落入 `transfer_db` 事务 `src/dalton/database/member_transfer_sql.py:521-525`）**：上游 `move_between`（`src/server/database/drive/copies.py:136-143,224,279`）会截断版本与备忘录记录、受 5 GiB 配额阻断并重铸 `entry_id`，原地改绑可完整保留。
2. **`transfer_to_admin` 步骤**：
   - **先锁源空间并撤在途上传租约**：只要源个人 `drive_spaces` 存在（盘里无存活条目也执行），先锁定源空间并撤销 `state IN ('uploading', 'verifying')` 的上传租约（清空 `lease_token`/`lease_until` 并置 `aborted`，借上游 `mark_done` `src/server/database/drive/uploads.py:249-258` 提交围栏阻止后台上传事后落版本；中止的记录改绑到目标空间，临时对象由目标空间的上传清理继续回收，没有存活条目时也一样），再读取存活条目（`deleted_at IS NULL`）确定迁入集合。
   - **复用上游初始化目标空间**：有存活条目时，调用 `get_or_create_home_workspace(actor, conn=c)`（`src/server/database/workspace.py:161`，保留首次建 `Home` 的默认连接器初始化），管理员没有个人盘时在 Dalton 模块里建一条，按 UUID（通用唯一识别码）字典序 `FOR UPDATE` 锁两侧 `drive_spaces`。
   - **路径重算、内容归零与 `retention.reconcile(tx)` 校平**：把成员显示名按 `keys.check`（`src/server/database/drive/keys.py:53-77`）清洗成单个合法路径段生成 `来自 <成员>`（冲突顺延 `(2)`）；将存活版本引用的 `drive_contents` 以 `live_refs = 0, gone_refs = 0, released_at = NULL` 插入目标空间（摘要冲突时沿用上游 `_CONTENTS_SQL` `src/server/database/drive/copies.py:99-114` 的合并规则：数据库里的文本优先，源有而目标没有的文本补入，这样迁入文件仍能搜到；新插入的行保留原 `blob_user_id`，由 `REFERENCED_SQL` `src/server/database/drive/blob_keys.py:174-175` 与 `KEEP_DRIVE_BLOBS` `migrations/versions/150_drive.py:443-461` 保护二进制块〔Blob〕）；拼前缀后超 `MAX_DEPTH = 32` 或 `MAX_PATH_BYTES = 1024`（`keys.py:19-21`）的存活文件放到 `来自 <成员>` 下合法且不冲突的位置；全部新目录与迁入条目的 `path`、`path_key`、`parent`、`name` 统一用 `keys.normalize`、`keys.path_key`、`keys.split_path`（`keys.py:24,42,87`）重算，`changed_seq` 统一设为目标空间的 `writes.Tx.seq()`（`src/server/database/drive/writes.py:101,123`）；仅对迁入存活条目更新 `drive_versions`、`drive_memos`（清空 `aside_*`）、`drive_memo_events`、`drive_memo_changes`（封口 `ended_at`）的 `space_id`，再调 `retention.reconcile(dst_tx)`（`src/server/database/drive/retention.py:165-189`）校平计数并推进 `change_seq`，提交后调 `feed.announce(dst_space_id)`。超配额后可以读取和删除，任何会增加计费字节的保存被拒（`retention.py:44-57`）。
   - **同一事务内删掉源空间，作为「搬完」的唯一标记**：迁入完成后在同一事务里删除源 `drive_spaces` 行（回收站条目与未迁版本随之级联清理）。普通网页保存与过户都要先锁这一行：先提交的保存会被一起搬走，后到的保存找不到空间而明确失败。整段搬迁做成一个可重复执行的函数，`transfer_db` 与 `retire_source_user` 删号前各调一次；源空间还在就先搬，不在就直接返回。旧版本留下的在途删人任务从任何一步续跑都会先补搬。
   - **评论归属、分享链接延续与直链时效**：存活条目的评论记录 `share_links`（`kind = 'drive'`）迁至管理员 `Home`（`src/server/database/artifacts/comments.py:936`），该批 `artifact_comments.user_id` 与 `artifact_comment_reads.user_id` 改为管理员（冲突取较大 `read_through`，评论作者字段不变，`migrations/versions/101_artifacts.py:193,294`）。迁入文件的 `drive_link` 短码、受众与 `revision` 保持不变，属主经 `OWNER_SQL`（`src/server/database/artifacts/records.py:48-55`）变为管理员，分享链接继续有效；云盘内容按当前身份鉴权，`drive_link` 沿用现有 `s1`/`f1` 与 `revision`。二进制文件经 `/api/v1/drive/{space}/content/link`（`src/server/app/drive.py:658-684`）已发出的对象存储直链有效期最长 `LINK_TTL_S = 300` 秒（`src/server/services/drive/service.py:446`），到期前自然有效。
3. **`trash_30d` 与 `seal_external`**：`trash_30d` 期内 `admit_caller`（`src/server/utils/api.py:186`）与账本门控使云盘接口与 `drive_link` 均回 404，期内可恢复；到期删除 `drive_spaces`（`src/dalton/database/member_purge_sql.py:525`）时，外键 `share_links_drive_entry_id_fkey`（`migrations/versions/155_drive_comment_records.py:118-123`）自动级联删除 `drive_link` 与评论记录，底层块由 `WorkspaceFileGCService`（`src/server/services/workspace_file_gc.py:23`）回收。`seal_external` 原位保留并由 `admit_caller` 拦截。

### 2.3 存储、内存、配额与备份

| 项目 | Everflow 生产形态（`everflow`） | 独立核心形态（`core`） | 代码依据 |
|---|---|---|---|
| 未完成分片清理（Multipart Upload） | `docker-compose.dalton.yml:196` `MINIO_API_STALE_UPLOADS_EXPIRY` 设为 **`168h`** | `docker-compose.core.yml:109` 设为 **`168h`**；外部 S3 为 `uploads/` 配至少 7 天「终止未完成的分片上传」（`AbortIncompleteMultipartUpload`） | 上传最长保持 6 天（`src/server/database/drive/uploads.py:27`），启动检查 `min_days=7`（`src/server/app/lifespan.py:1105`） |
| MinIO 内存上限 | `docker-compose.dalton.yml:187-188` 默认升至 **`1g`** | `docker-compose.core.yml:106-107` 保持 **`1g`** | 对齐两套形态默认上限 |
| 每人容量与版本默认 | **5 GiB**（无对象存储 `512 MiB`）、10 万条目、回收站 14 天、普通文件 30 天 / 10 个旧二进制版本（`<100 MB`） | 与 Everflow 相同，复用代码常量 | `src/config/models.py:620-628,669-705` |
| 备份覆盖 | `<=1 MiB` 文本（`src/server/services/drive/content_bytes.py:35`）存 PostgreSQL；二进制存主桶 `blobs/`，现有加密备份已覆盖 | PostgreSQL 转储 + `scripts/standalone/backup.sh:2075,2438` 已归档主桶 `blobs/` | `src/dalton/storage_refs.py:3403-3439`、`src/dalton/consistent_backup.py:3112` |

### 2.4 界面、外部成员与分享链接
1. **导航与同事模式收口**：`/drive`（`web/src/components/nav/navItems.ts:41`、`Main.tsx:185`）在桌面侧栏直接展示，手机底栏由 `web/src/lib/dalton/mobileBottomNav.ts:51-57` 收入「更多」；`SaveToDrive` 已懒加载（`web/src/pages/ChatAgent/components/FilePanel.tsx:40`）。同事判断统一收进 `web/src/lib/dalton/` 辅助函数：① `FilePanel.tsx:691`（含 `:1355` `canSaveToDrive`）与 `web/src/pages/ChatAgent/components/filePanel/useWorkspacePanel.tsx:49` 读布尔 `panelAccess.teamReadOnly`（即 `isColleague`，`usePanelFiles.ts:77,84`）；② `web/src/pages/ChatAgent/components/ChatView.tsx:279,1572-1575` 读对象属性 `teamReadOnly.isColleague`；③ `web/src/pages/ChatAgent/components/filePanel/usePanelTarget.ts:148-151` `case 'memory'` 拦截时同步调 `onTargetMemoryHandled`。
2. **外部成员与分享规则**：外部成员拥有个人云盘（`src/server/app/drive.py:107-108`），`src/server/app/artifacts/drive_links.py:27,81` 挂 `_DriveGateRoute` 与 `_require_non_external_for_publish`，前端 `web/src/pages/Drive/components/DriveShareDialog.tsx:25` 按 `useCallerIdentity`（`web/src/hooks/useCallerIdentity.ts:315`）隐藏分享按钮、受众读服务端 `audiences`。`src/server/app/artifacts/records.py:878` `unshare_artifact` 对 `workspace_id IS NULL` 走上游 `unshare`；`web/src/lib/dalton/useSharedMarkdownView.tsx:45-52` 按 `folders_dropped` 解析相对链接；分享受众归属组织身份设计（838 线）直接引用。自动更新判断放在保存回调与 `DriveLinkSweeper` 共用的 `following.keep_one`（`src/server/services/artifacts/drive_links.py:116-130` -> `src/server/services/artifacts/following.py:173` -> `src/dalton/artifact_following.py`）：`workspace_id is None` 的 `drive_link` 不查工作区待确认状态，只看发布总开关与发布资格。

### 2.5 命令行令牌关闭下的备忘录、提示词与技能
新增判断统一调 `src.dalton.capabilities.runtime_switch_enabled("computer_cli_tokens")`（`src/dalton/capabilities.py:34`），模板继续读已注入的 `computer_cli_tokens_enabled`（`loader.py:255`）：`src/harness/core/sandbox/execution.py:317-325` 令牌关闭时把 `LANGALPHA_DRIVE_*` 写成 `0`（不省略变量，否则命令行会当作可显示）；`src/server/database/drive/policy.py:244` `under` 在令牌关闭时让 `actor.via == "tool"` 返回 `Unreasoned()` 直接保存备忘录；`src/dalton/` 集中维护服务端工具版 `<drive_system>` 提示词与整篇 `langalpha-doc/references/drive.md`（写明文件工具路径、大表先进工作区、网页管理目录/回收站/备忘录标记，以及普通文件文本全留、100 MB 以下非文本留最近 10 个旧版本与 30 天），由 `src/dalton/content_assembly.py:383-436` 整篇返回。

---

## 3. 否决的替代方案（各一句）

1. **第一版把云盘挂载进沙箱并动态 `drive-stop`**：高频跨人回合下存在启停竞态并打断主人命令，服务端直连更简单且零容器暴露。
2. **仅在 `due()` 或 `wanted()` 返回 `NotDue.OFF`**：Docker 电脑仍会触发 `_converge` 抢锁跑 `drive-stop`、等待 8 秒并误报 `DRIVE_NOT_HERE`。
3. **另造 `v2` 属主预览票据或放宽 `get_version_file` 为 `LEFT JOIN`**：云盘本身走当前身份鉴权，另造票据既偏离同步 33 工作区出票边界又影响已删工作区旧票隔离。
4. **成员删除直接调上游 `move_between` 或用 `.replace()` 裁剪技能文档**：前者丢版本与备忘录记录并受 5 GiB 阻断，后者随上游文案变化反复漏词。

---

## 4. 数据、配置、迁移与回退

- **迁移与配置**：零新增数据库迁移；Everflow 改 `config.dalton.yaml:94-95` 与 `docker-compose.dalton.yml:187-188,196`，独立核心改 `config.core.yaml:36-37` 与 `docker-compose.core.yml:109`。
- **一键回退**：将覆盖层 `features.drive.enabled` 设回 `false` 并重启后端，全部云盘接口立即回 404，提示词停发 `<drive_system>`，数据库与对象存储数据原位保留（关盘、封存或过户前已签发的二进制对象存储直链最长 300 秒自然过期）。

---

## 5. 分步计划与验收方法

| 步骤 | 依赖 | 独立上线可见变化 | 验收方法 | 文件清单（均 ≤10 个） |
|---|---|---|---|---|
| **1. 无挂载句柄与关闭挂载接口** | 无 | 云盘仍关闭，界面无变化 | `tests/unit/dalton/` 单测验证：Docker 沙箱零挂载命令、`on_disk(wait_s=8.0)` 零等待回 `DriveDisk.UNAVAILABLE`；云盘开启时持有效 LiveFS 令牌在回合内外调 `/api/v1/livefs/drive/*` 均回 404 | `src/dalton/drive_support.py`（新）、`src/server/services/computer_manager/_livefs.py`、`src/server/services/computer_manager/_lifecycle.py`、`src/server/services/livefs/drive_mount.py`、`src/server/app/drive_mount.py`、`tests/unit/dalton/test_drive_colleague_guard.py`（Dalton 验收单测放 `tests/unit/dalton/`，上游原生挂载单测按需维持测原生类，≤9 个） |
| **2. 备忘录免检出与提示词 / 技能替换** | 第 1 步 | 云盘仍关闭，界面无变化 | 单测验证 `LANGALPHA_DRIVE_*=0`、`Write`/`Edit` 改备忘录生成 `Unreasoned` 版本、二进制/超长行错误提示立即返回、提示词与组装后 `drive.md` 含 30 天/10 版本且零 `la drive` | `src/dalton/drive_support.py`、`src/dalton/content_assembly.py`、`src/harness/core/sandbox/execution.py`、`src/server/database/drive/policy.py`、`src/harness/agent/prompts/loader.py`、`src/harness/agent/prompts/templates/components/drive.md.j2`、`src/server/agent_files/drive.py`、`src/harness/core/sandbox/drive_mount.py`、`tests/unit/dalton/test_drive_cli_env.py`（9 个） |
| **3. 成员删除云盘过户与级联验证** | 第 33 次同步 | 云盘仍关闭，成员删除兼容云盘 | 真实库测试验证：无存活条目也先撤在途上传租约且记录改绑到目标空间；过户与一次并发保存交错时，文件要么一起迁入要么保存明确失败；从 `transfer_store`、`retire_source_user` 续跑的旧任务先补搬；与管理员同内容的文本文件迁入后仍能搜到；管理员预先打开云盘页，过户后不刷新即可看到并打开迁入文件，版本/备忘录/评论/分享链接保留；`trash_30d` 外键级联清净 `drive_link` | `src/dalton/database/member_transfer_sql.py`、`src/server/database/drive/spaces.py`、`tests/integration/dalton/test_member_transfer_db.py`、`tests/integration/dalton/test_member_purge_db.py`（4 个） |
| **4. 同事界面收口与分享自动更新** | 第 33 次同步、838 线 | 同事面板补齐 `memory` 目标拦截 | 前后端测试验证：同事工作区隐藏云盘启动器与「存到云盘」，本人 `ChatView` 云盘链接正常；外部成员分享 403；`drive_link` 停止分享生效；可自动更新文件改后出新版本，关发布后保存回调与扫尾均不更新 | 前端：`web/src/lib/dalton/` 辅助函数、`FilePanel.tsx`、`usePanelTarget.ts`、`useWorkspacePanel.tsx`、`ChatView.tsx`、`DriveShareDialog.tsx`、`useSharedMarkdownView.tsx`；后端：`src/dalton/artifact_following.py`、`src/server/app/artifacts/drive_links.py`、`src/server/app/artifacts/records.py`、`src/server/services/artifacts/following.py`（前后端分两次独立提交，每次含测试 ≤8 个） |
| **5. 存储生效、恢复上游 `drive.md` 并开盘** | 第 1–4 步、§5.1 通过 | 侧栏与手机「更多」出现云盘，全员可用 | MinIO 配置可先随任意部署上线（Everflow 重建：`docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --force-recreate minio`），验收查容器实际生效值 `1g`/`168h`；开盘前确认存量电脑无遗留云盘挂载与未走新过户的在途删人任务 | `docker-compose.dalton.yml`、`docker-compose.core.yml`、`src/dalton/capability_parts/guards.py`、`config.dalton.yaml`、`config.core.yaml`、`plugins/langalpha_service/skills/langalpha-doc/references/drive.md`、`docs/dalton/OPERATIONS.md` + 守卫单测与提示词快照（≤10 个） |

### 5.1 隔离环境实测清单
准备主人 A（含可读写共享工作区 W）、内部同事 B、外部成员 E、管理员 M：
1. **主人读写与挂载全关验证**：A 用 `Write`/`Edit`/`Read`/`Glob`/`Grep` 读写 `.agents/drive/personal/` 普通文件与备忘录，确认容器内无 `/mnt/drive` 与 `.agents/drive` 链接；持有效 LiveFS 令牌在回合内外请求 `/api/v1/livefs/drive/spaces` 均回 404。
2. **同事回合隔离验证**：B 在 W 发回合（含子代理），验证系统与子代理提示词无 `<drive_system>`，文件工具与命令访问 `.agents/drive` 均被拒，网页直调 `/api/v1/drive/*` 仅见 B 自己的云盘。
3. **分享与成员删除闭环**：E 可用本人云盘，分享按钮隐藏且直调分享接口回 403；B 创建并公开/内部分享云盘链接后，M 预先打开自己的 `/drive` 页并执行删除 B「转交管理员」，验证 M 不刷新页面即可看到并打开 `来自 B` 下的迁入文件（含历史版本、备忘录与评论），B 原登录态访问全部被拒（已签发的二进制直链最长 300 秒过期），而此前分享出去的链接照常可用。

---

## 6. 用户已定（2026-12-23）

1. 独立核心安装与 Everflow 一起默认打开个人云盘。
2. 同事打开别人的工作区时不显示「存到云盘」。
