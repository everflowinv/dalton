# 大文件与音频直传存储指南（MinIO / S3 兼容）

本文档说明 Dalton 大文件（含长录音音频）存储与分片直传的架构：第 0 节是生产实际采用的转写独立存储方案；第 1–6 节是上游全局存储（生产未启用）与浏览器直传的机制说明、环境变量与 YAML 配置优先级、Caddy 反代签名约束、MinIO 幂等初始化及磁盘容量估算。

---

## 0. 生产方案：转写独立存储与聊天大文件附件存储

录音转写（A1）使用独立存储配置 `DALTON_ASR_STORAGE_*`（Everflow 对应 `configure_minio.sh --role secondary`），与上游全局主存储（`STORAGE_*`，对应 `configure_minio.sh --role main`）相互隔离、按需分别启停。聊天输入框大文件附件的存储与沙箱取件路径按部署形态区分：
- **独立核心安装（Standalone Core）**：默认给聊天附件配置专用辅桶与 `DALTON_CHAT_UPLOAD_STORAGE_*` 环境变量（见 `src/dalton/chat_upload_storage.py:_has_dedicated_env`）；沙箱位于隔离网络 `sandbox-net`，落盘时经后端受短期 HMAC 令牌保护的流式中继接口 `GET /api/v1/dalton/chat-uploads/sandbox-object`（请求头 `X-Dalton-Relay-Token`，见 `src/dalton/services/chat_uploads.py:build_sandbox_object_relay_request`）拉取并双端校验 SHA-256。
- **Everflow 生产**：四项主变量 `DALTON_CHAT_UPLOAD_STORAGE_{ENDPOINT_URL,BUCKET_NAME,ACCESS_KEY_ID,SECRET_ACCESS_KEY}` 全部配齐时优先使用聊天专用存储，未配齐时整组回退复用 `DALTON_ASR_STORAGE_*`；沙箱落盘时由 `src/dalton/chat_upload_storage.py:signing_endpoint_url` 签发短期预签名 GET URL（专用配置优先读 `DALTON_CHAT_UPLOAD_STORAGE_SIGNING_ENDPOINT_URL`，回退模式读 `DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT`），直拉校验字节数与 SHA-256（直连受限时按 4 MiB `_FALLBACK_CHUNK_BYTES` 流式分块回退）。

三个角色经不同地址访问同一个 MinIO（MinIO 仅绑定宿主机 `127.0.0.1:9000`，见 `docker-compose.dalton.yml`；全链路走本机回环或 Docker 网桥直连，沙箱保持与 Compose 网络隔离）：

| 角色 | 访问地址 | 配置 |
|---|---|---|
| 后端容器（上传 / 组装 / 校验） | `http://host.docker.internal:9000` | `DALTON_ASR_STORAGE_ENDPOINT_URL=http://host.docker.internal:9000` |
| 沙箱（分片 PUT 的目标；`dalton_asr.py`） | Everflow：`http://host.docker.internal:9000`；核心安装：`http://minio-s3:9000` | `DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT` —— 预签名分片 URL 按此地址签名；未设置时沿用 `DALTON_ASR_STORAGE_ENDPOINT_URL` |
| 独立转写服务（流式下载音频；`dalton-transcription`，`src/dalton/transcription_service/worker_base.py:SourceObjectStore`） | Everflow 宿主机：`http://127.0.0.1:9000`；核心容器：`http://minio:9000` | Everflow 在 `~/.config/dalton/transcription.env` 独立配置 `DALTON_ASR_STORAGE_ENDPOINT_URL=http://127.0.0.1:9000`；核心安装由 `docker-compose.core.yml` 注入 `transcription` 容器 |

其余变量：`DALTON_ASR_STORAGE_BUCKET_NAME`、`DALTON_ASR_STORAGE_ACCESS_KEY_ID`、`DALTON_ASR_STORAGE_SECRET_ACCESS_KEY` 必填（这四项——含端点——齐备时 `is_transcription_storage_configured()` 为真，能力开关 `DALTON_CAP_TRANSCRIPTION` 开启以此为前置条件）；`DALTON_ASR_STORAGE_REGION` 默认 `us-east-1`；`DALTON_ASR_STORAGE_ADDRESSING_STYLE` 默认 `path`（MinIO 统一使用 path 寻址）；`DALTON_ASR_STORAGE_KEY_PREFIX` 为可选的对象键前缀。

实现与一致性约束：

- 后端实现位于 `src/dalton/transcription_storage.py`（与全局 `src/utils/storage/` 相互独立）；转写服务侧由 `src/dalton/transcription_service/worker_base.py` 的 `SourceObjectStore` 读取同一组变量（Everflow 宿主机通过 `scripts/dalton/seed_asr_worker.py` 的 `RealAsrWorker` 接入火山 Seed-ASR 2.0，独立核心通过 `src/dalton/transcription_service/whisper_worker.py` 的 `OpenAICompatibleWhisperWorker` 接入 Whisper 兼容接口）。
- 对象键前缀规则两侧保持字节级一致（后端 `resolve_full_key` 与转写服务 `SourceObjectStore.resolve_full_key`），由 `tests/unit/dalton/test_transcription_storage.py` 的 `test_resolve_full_key_matches_worker_source_object_store` 回归锁定。
- 分片上传的行为与全局实现一致：每个分片的字节长度签入预签名 URL（`sign_upload_part` 的 `ContentLength` 绑定），`list_uploaded_parts` 返回 `{"part_number", "size", "etag"}` 且以存储侧清单为准。
- 沙箱向 `host.docker.internal` 的分片 PUT 走沙箱普通出网；部署时确认 Docker 沙箱内能解析 `host.docker.internal`（Docker Desktop 内建；原生 Linux 由本仓库 Compose 与 Docker 沙箱 provider 添加的 `host.docker.internal:host-gateway` 映射提供，Docker Engine 需 20.10+）。
- `VOLC_TOS_ENDPOINT`（Seed-ASR 工作器经 `boto3` 将音频分片上传到火山 TOS 临时对象、预签名与删除，见 `scripts/dalton/seed_asr_client.py` 的 `VolcTosClient`）支持填写火山原生端点（`tos-<region>.volces.com` / `tos-<region>.ivolces.com`）或 S3 兼容端点（`tos-s3-<region>.volces.com` / `tos-s3-<region>.ivolces.com`），代码会自动把原生端点映射为 S3 兼容端点使用（默认 `DEFAULT_TOS_ENDPOINT = "tos-s3-cn-beijing.volces.com"`）。
- **聊天输入框大文件附件（按形态区分专用辅桶与拉取路径）**：
  - 聊天输入框对小于等于 30 MiB（整条消息内联总计 60 MiB）的图片/PDF 等小文件保持既有内联行为；超出内联预算、单文件上限 200 MiB（整条消息上限 600 MiB，最多 10 个附件，`src/dalton/services/chat_uploads.py` 的 `MAX_CHAT_UPLOAD_BYTES` / `MAX_TOTAL_MESSAGE_UPLOAD_BYTES` / `MAX_MESSAGE_ATTACHMENTS`）的大文件走 `/api/v1/dalton/chat-uploads*` 鉴权分片中继（默认每片 8 MiB `CHAT_UPLOAD_PART_SIZE`，浏览器最多 2 片并发，后端信号量限流至 MinIO 并对分片请求体施加分块空闲超时与整片总时长截止保护），私有 MinIO（`127.0.0.1:9000`）仅留在内网与回环。每用户未采纳上传（含上传中、合并中及未发送的 `ready` 状态）统一受 20 个文件（`MAX_ACTIVE_USER_UPLOADS = 2 * MAX_MESSAGE_ATTACHMENTS`）/ 1000 MiB（`MAX_ACTIVE_USER_UPLOAD_BYTES`）配额保护。
  - 对象存储解析优先读取完整的四项主变量 `DALTON_CHAT_UPLOAD_STORAGE_{ENDPOINT_URL,BUCKET_NAME,ACCESS_KEY_ID,SECRET_ACCESS_KEY}`（`src/dalton/chat_upload_storage.py:_has_dedicated_env`，独立核心默认配置专用辅桶），四项未配齐时整组回退至 `DALTON_ASR_STORAGE_*`（Everflow 默认复用转写桶）。对象键固定落在 `<对应 KEY_PREFIX>chat-uploads/<workspace_id>/<upload_id>/<safe_name>`（以及私有路径前缀 `private-media/chat-uploads/`），与录音转写的 `transcriptions/` 前缀严格隔离，聊天附件存储封装仅接受 `chat-uploads/` 键。
  - 发送或插话（steer）时先对整批内联与 `chat_upload` 附件做全量校验并登记有界临时请求租约（`pending_claims`），在轮次准入（`start_run`）或插话持久化（`admit_steer`）事务提交时将 `used_at` 置位、`expires_at` 置为 `NULL`（被拒绝或冲突的请求自动释放临时租约并保持可取消、可过期）；轮次与插话落盘阶段在 `path_write_lock` 内核验所属工作区文件夹（含 Chief of Staff 的 `Home`），并按形态拉取落盘至 `work/uploads/`：独立核心经后端流式中继 `GET /api/v1/dalton/chat-uploads/sandbox-object`（`X-Dalton-Relay-Token`）拉取，Everflow 经 `signing_endpoint_url()` 签发的短期预签名 GET URL 直接拉取（`pull_direct`，校验字节数与 SHA-256；直连受限时按 4 MiB `_FALLBACK_CHUNK_BYTES` 流式分块回退），随后仅向模型上下文注入 `<system-reminder>` 路径提示，用户可见历史保持原始文本与附件卡片。
  - 跨 worker 状态保存在 Postgres `dalton_chat_file_uploads` 表（迁移 `d033_chat_file_uploads.py`），每次合并完成与清理批次均绑定独立 `claim_token` 做 CAS 校验（数据库检查约束限定仅 `aborted` / `failed` 终态记录 `cleaned_at`），租约超时回收后迟到的旧 worker 会被 CAS 拦截以保持已生效对象完整。当全局 `STORAGE_PROVIDER` 为 `none` 时，工作区数据库文件备份收纳上限为 `INLINE_MAX_BYTES`（100 MiB），已被对话持久采纳的附件源对象（`used_at IS NOT NULL`）作为工作区持久内容保留（共享工作区协作者权限变更后，工作区所有者冷恢复仍可重放，仅保有写权限的成员可继续上传或发送）：沙箱停止回收后冷重建（`persistence/restore.py`）及后续轮次引用现有附件路径时自动从 `chat-uploads/` 重新拉取落盘。显式删除文件（`DELETE /api/v1/workspaces/{id}/files`）、删除工作区（`WorkspaceManager.delete_workspace`），或取消、失败、超时未采纳的上传（上传中 6 小时 `UPLOADING_TTL`、已完成未发送 24 小时 `READY_UNUSED_TTL`）会回收 `chat-uploads/` 前缀下的分片与对象（后台清理循环按 `FOR UPDATE SKIP LOCKED` 兜底），`transcriptions/` 下的 ASR 数据保持隔离。

---

> **以下第 1–6 节为上游全局存储（生产未启用）的既有说明**，保留供非生产部署与浏览器 / 工作区直传参考。生产按第 0 节配置，`STORAGE_*` 全部保持未配置；文中 A1 转写使用 `STORAGE_BROWSER_ENDPOINT_URL` 的历史方案已由第 0 节取代。

---

## 1. 三种网络视角与 Endpoint 职责

在 `docker-compose.dalton.yml` 中，`minio` 服务仅绑定在宿主机回环地址 `127.0.0.1:9000`。**在 Linux 宿主机上，容器内的 `host.docker.internal` 解析为 Docker 网桥网关 IP（如 `172.17.0.1`），与宿主机 `127.0.0.1:9000` 隔离**。因此后端必须通过 Docker Compose 网络以服务名 `http://minio:9000` 通信，浏览器通过 HTTPS 反向代理域名访问（实现见 `src/utils/storage/s3_client.py` 的 `StorageConfig`）。沙箱分两条路径：**录音转写（A1）的分片上传已改用独立的 `DALTON_ASR_STORAGE_*` 存储并经 `host.docker.internal` 访问 MinIO（生产方案见第 0 节；本节的历史方案曾与浏览器 2 GiB 直传共用 `STORAGE_BROWSER_ENDPOINT_URL` 公网 HTTPS 反代），沙箱保持脱离 Compose 网络**（避免沙箱内的代理代码直连后端的 Postgres / Redis）；仅工作区直传拉取（`workspace_upload_pull.py`）在 `STORAGE_BLOB_TRANSFER=direct` 时才需要加入同一 Compose 网络，该项在生产保持关闭：

| 网络视角 | 使用的环境变量 | 调用阶段与职责 | 必须配置的值 |
|---|---|---|---|
| **后端容器**（`backend`） | `STORAGE_ENDPOINT_URL` | `create_multipart_upload`、`complete_multipart_upload`、`abort_multipart_upload`、`head_object`、`delete_object`，以及生成供沙箱拉取的预签名 GET URL（`sign_get_url`） | `http://minio:9000`（Compose 容器内网直连） |
| **沙箱容器**（录音转写 A1 分片上传，`dalton_asr.py`） | `DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT`（转写独立存储） | 后端 `sign_transcription_upload_part` 用转写独立存储的签名客户端（`src/dalton/transcription_storage.py`）签发预签名 PUT URL，分片字节长度签入 URL；沙箱内的 `dalton_asr.py` 直接向该地址 `PUT` 音频分片，保持与 Compose 网络隔离（未设置该地址时按 `DALTON_ASR_STORAGE_ENDPOINT_URL` 签名） | 生产：`http://host.docker.internal:9000`（见第 0 节） |
| **沙箱容器**（工作区直传拉取，`workspace_upload_pull.py`；仅 `STORAGE_BLOB_TRANSFER=direct` 时，生产保持关闭） | `STORAGE_ENDPOINT_URL`（使用后端签发的 `get_url`） | `sandbox.pull_direct(url=get_url, ...)`，在沙箱内流式 `GET` 临时对象到 `.wsfiles-upload-<upload_id>` 并原子重命名到目标路径；此路径需要沙箱加入同一 Compose 网络（在 `agent_config.yaml` / `agent_config.dalton.yaml` 中配置 `sandbox.docker.network_mode`） | `http://minio:9000`（Compose 容器内网直连） |
| **浏览器前端** | `STORAGE_BROWSER_ENDPOINT_URL` | 后端用 `_get_browser_client()` 为每个分片签发预签名 PUT URL（`sign_upload_part(..., for_browser=True)`）；浏览器直接 `PUT` 分片并读取响应头 `ETag` | 生产：`https://storage.<domain>`（经 Caddy HTTPS 反代到 `127.0.0.1:9000`）；仅本机同机调试可用 `http://127.0.0.1:9000` |

### 关键网络与反代注意事项

1. **Caddy 2.9 反代必须显式保留 `Host` 头（防止 `SignatureDoesNotMatch`）**：
   - S3 Signature V4 将 `Host` 签入 `X-Amz-SignedHeaders=host`。后端 `_get_browser_client()` 使用 `STORAGE_BROWSER_ENDPOINT_URL` 的 host:port 计算签名。
   - **Caddy 2.9 在反代时若改写上游 `Host` 头，会导致 MinIO 校验签名与请求 `Host` 不一致而返回 `403 SignatureDoesNotMatch`**。
   - 在 `deploy/dalton/Caddyfile`（或宿主 Caddy 配置）反代 MinIO 时，**必须显式配置 `header_up Host {http.request.host}`**：
     ```caddyfile
     storage.example.com {
         reverse_proxy 127.0.0.1:9000 {
             header_up Host {http.request.host}
         }
     }
     ```
2. **HTTPS 页面 Mixed Content 限制**：
   若前端通过 `https://` 访问，`STORAGE_BROWSER_ENDPOINT_URL` 必须同样为 `https://`，否则浏览器会拦截向 `http://` 发起的分片 `PUT`。
3. **Docker 沙箱网络配置（`sandbox.docker.network_mode`）**：
   - 仅工作区直传拉取（`workspace_upload_pull.py`）在 `STORAGE_BLOB_TRANSFER=direct` 时需要沙箱加入 Compose 网络：因为后端 `sign_get_url` 使用 `STORAGE_ENDPOINT_URL=http://minio:9000` 签名，Docker 沙箱容器必须与 `backend`、`minio` 处于同一 Compose 网络，才能解析 `minio` 并通过签名校验；该项在生产保持关闭。
   - 录音转写（A1）的沙箱分片上传使用独立的 `DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT`（见第 0 节生产方案），沙箱保持默认桥接网络即可。
   - 实际配置字段位于 `agent_config.yaml` / `agent_config.dalton.yaml` 的 `sandbox.docker.network_mode`（见 `src/harness/config/core.py:DockerConfig.network_mode`、`src/harness/core/sandbox/providers/docker.py:DockerProvider`；默认值为 `"bridge"`，见 `agent_config.yaml`）。
   - **仅非生产方案使用**：工作区直传拉取（`STORAGE_BLOB_TRANSFER=direct` + 沙箱接入 Compose 网络）是非生产方案，生产保持关闭（`STORAGE_BLOB_TRANSFER` 不设置或保持默认，`network_mode` 维持默认 `"bridge"`，沙箱不接入 Compose 网络）；只有启用该方案时，才在 `agent_config.dalton.yaml`（或 `agent_config.yaml`）中将其设为 Compose 网络名（可通过 `docker network ls` 查看，通常为 `<project>_default`，如 `repo_default`）：
     ```yaml
     sandbox:
       docker:
         network_mode: "repo_default" # 替换为实际的 docker compose 网络名（仅上述非生产方案使用；生产保持默认 "bridge"）
     ```
4. **沙箱访问存储地址走普通出网**：`dalton_asr.py` 向 `DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT`（生产 `http://host.docker.internal:9000`）发出的分片 `PUT` 走沙箱普通出网；部署时确认沙箱能解析 `host.docker.internal` 并连通宿主机的 `127.0.0.1:9000`。

---

## 2. 全部环境变量清单

以下变量用于启用 MinIO / S3 分片直传（实现见 `src/utils/storage/__init__.py`、`src/utils/storage/s3_client.py`）：

| 变量名 | 代码默认值 | 直传推荐值 / 示例 | 说明 |
|---|---|---|---|
| `STORAGE_PROVIDER` | `"s3"`（`agent_config.yaml` 基准值；`agent_config.core.yaml` 留空交由 `.env` 控制） | `s3` | S3 兼容存储；由 `src/dalton/storage_config.py:resolve_storage_provider` 解析（显式 `STORAGE_PROVIDER=none` 最高优先关闭主存储；若未配置 `STORAGE_BUCKET_NAME` 则在 `src/utils/storage/__init__.py` 自动降级为 `"none"`） |
| `STORAGE_BUCKET_NAME` | 无（必填） | `langalpha-uploads` | S3 / MinIO 桶名（桶必须为私有） |
| `STORAGE_ACCESS_KEY_ID` / `MINIO_ROOT_USER` | 无（必填，**无默认凭据**） | `<随机高强度用户名>` | MinIO 启动必填凭据，未设置时 `minio` 容器拒绝启动 |
| `STORAGE_SECRET_ACCESS_KEY` / `MINIO_ROOT_PASSWORD` | 无（必填，**无默认凭据**） | `<随机高强度密钥>` | MinIO 启动必填密钥，未设置时 `minio` 容器拒绝启动 |
| `STORAGE_REGION` | `us-east-1` | `us-east-1` | MinIO 默认区域 |
| `STORAGE_ADDRESSING_STYLE` | `virtual`（`s3_client.py`） | **`path`**（必填） | MinIO 必须显式设为 `path`，否则默认 `virtual` 会拼接 `<bucket>.minio:9000` 导致 DNS 失败 |
| `STORAGE_ENDPOINT_URL` | 无（必填） | `http://minio:9000` | 后端容器在 Compose 网络内访问 MinIO 的地址；沙箱仅在非生产的工作区直传拉取方案（`STORAGE_BLOB_TRANSFER=direct`，生产保持关闭）下使用它，A1 转写与浏览器直传都不经过该地址 |
| `STORAGE_BROWSER_ENDPOINT_URL` | 回退到 `STORAGE_ENDPOINT_URL` | `https://storage.example.com` | 浏览器直传 `PUT` 分片的公网 HTTPS 反代地址 |
| `STORAGE_BLOB_TRANSFER` | **`auto`**（`__init__.py`） | **生产：不设置（保持默认 `auto`）** | 工作区直传拉取的路径开关：`direct` 要求 Docker 沙箱接入 Compose 网络（见第 1 节），是**非生产方案**，生产不设置或保持默认——`auto` 仅对远程沙箱（Daytona/E2B）启用 `direct`，对 Docker 沙箱回退为 `relay`。生产不开 `direct` 时，文件面板 / 工作区上传全部走后端内存中继（`POST /{workspace_id}/files/upload`），单文件上限即中继上限：`RELAY_MAX_BYTES` = 256 MiB（`src/server/database/blob_keys.py`；生效值为 `min(RELAY_MAX_BYTES, scan_cap)`），超过直接返回 `413`（见第 6 节）。**只有 A1 转写的沙箱分片上传**不依赖本变量也不依赖全局存储——它使用独立的 `DALTON_ASR_STORAGE_*` 存储（第 0 节），由沙箱直接 `PUT` 到 `DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT`（不检查传输模式与 `browser_uploads_enabled`）；但录音需先放进工作区，单个录音文件因此也受中继上限约束（常见 2 小时 mp3 约 115 MB，在 256 MiB 上限内；超大的无损 WAV 需先转码或压缩） |
| `STORAGE_BROWSER_UPLOADS` | **`false`**（`src/utils/storage/__init__.py:BROWSER_UPLOADS`） | 仅与非生产的 `direct` 方案一起设为 `true` | 浏览器分片直传开关，须同时配合 `direct` 传输模式生效：`direct_available()`（`src/server/app/workspace_files/uploads.py`）要求传输模式已解析为 `direct`（即 `scan_cap_bytes` 返回 `None`，`src/server/services/persistence/transfer.py`）且沙箱非 SSH；`relay` 模式下上传统一走后端中继单请求路径。A1 转写的沙箱分片上传独立使用第 0 节配置 |
| `STORAGE_KEY_PREFIX` | 空字符串 `""` | `dalton/`（或保持空） | 对象键全局前缀；**一旦上线切勿修改**（见第 4 节） |
| `DALTON_CORS_ALLOWED_ORIGINS` | 无（必填） | `https://dalton.example.com` | 逗号分隔的允许浏览器源（禁止 `*`）；在 `docker-compose.dalton.yml` 中注入为 `MINIO_API_CORS_ALLOW_ORIGIN` |
| `DALTON_UPLOADS_EXPIRE_DAYS` | `2` | `2`（仅允许 `1` 或 `2`） | `configure_minio.sh` 为 `<STORAGE_KEY_PREFIX>uploads/` 配置的对象过期天数 |
| `MINIO_API_STALE_UPLOADS_EXPIRY` | `24h` | `24h` | MinIO 自动清理未完成分片上传（Incomplete Multipart Uploads）的过期时间 |
| `MINIO_API_STALE_UPLOADS_CLEANUP_INTERVAL` | `6h` | `6h` | MinIO 扫描并清理未完成分片上传的周期 |
| `STORAGE_PUBLIC_URL_BASE` | 无 | **留空 / 不设置** | 桶为私有，所有拉取均走短期预签名 URL |
| `STORAGE_MAX_UPLOAD_SIZE` | `10485760`（代码默认 10 MiB，`.env.example` 30 MiB） | **保持现有值不改** | 仅控制后端内存中转接口与聊天附件上限；工作区直传有独立的 2 GiB 上限（`MAX_DIRECT_UPLOAD_BYTES`），**切勿调大 `STORAGE_MAX_UPLOAD_SIZE`** |
| `DALTON_CAP_TRANSCRIPTION` | 未设置（默认关闭） | `true`（或 `1`/`yes`/`on`，大小写不敏感） | 录音转写能力开关（A1）：开启时注册 `prepare_transcription` 工具、显示 `dalton-transcript-polish` 技能、开放 `/api/v1/dalton/transcriptions*` 路由并运行后台对账循环。开启前先完成第 0 节独立存储（`DALTON_ASR_STORAGE_*`，要求 `is_transcription_storage_configured()` 为真，见 `src/dalton/transcription_storage.py`）与转写工作器凭据（Everflow 为火山 Seed-ASR / TOS，核心安装为 Whisper）的端到端验证；Everflow 宿主机服务 `com.dalton.transcription` 运行在仓库虚拟环境 `<repo>/.venv/bin/python`（预装 `fastapi`、`uvicorn`、`boto3`、`httpx`，见 `scripts/dalton/launchd/com.dalton.transcription.plist.template`） |
| `DALTON_TRANSCRIPTION_RECONCILE_ENABLED` | `1`（默认开启） | `1` | 5 分钟后台对账循环的独立关闭开关；受 `DALTON_CAP_TRANSCRIPTION` 能力开关约束 |

---

## 3. 配置来源：`agent_config.yaml` 与环境变量的分工

对照 `src/dalton/storage_config.py`、`src/utils/storage/__init__.py` 与 `src/utils/storage/s3_client.py`（`StorageConfig`），主存储配置分三类来源，随时可运行 `python -m src.dalton.storage_config show` 只读查看生效结果：

1. **主存储提供商（`resolve_storage_provider`，`src/dalton/storage_config.py`）**：
   - ① 显式环境变量 `STORAGE_PROVIDER=none` 最高优先并直接关闭主存储；
   - ② 合并后 `agent_config.yaml`（含形态叠加文件）中的非空 `storage.provider`（`agent_config.core.yaml` 将其留空以交由 `.env` 控制）；
   - ③ 环境变量 `STORAGE_PROVIDER`（默认 `"none"`）。独立核心安装由 `validate_core_storage_provider` 限定仅支持 `s3` 与 `none`。
2. **由 `_load_storage_setting` 读取的传输与直传开关（`src/utils/storage/__init__.py`，YAML 优先于环境变量）**：
   - `storage.blob_transfer` → `STORAGE_BLOB_TRANSFER`（默认 `auto`，Docker 沙箱解析为 `relay`）
   - `storage.browser_uploads` → `STORAGE_BROWSER_UPLOADS`（默认 `false`；YAML 显式填写的布尔值覆盖同名环境变量）
3. **仅从环境变量读取的 S3 连接与桶参数**：
   - `StorageConfig`（`src/utils/storage/s3_client.py`）、`resolve_storage_bucket`（`src/dalton/storage_config.py`）与 `src/utils/storage/key_prefix.py` 从环境变量读取 `STORAGE_BUCKET_NAME`（回退 `S3_BUCKET_NAME`）、`STORAGE_ACCESS_KEY_ID`、`STORAGE_SECRET_ACCESS_KEY`、`STORAGE_REGION`、`STORAGE_ENDPOINT_URL`（回退 `S3_ENDPOINT_URL`）、`STORAGE_BROWSER_ENDPOINT_URL`、`STORAGE_ADDRESSING_STYLE`、`STORAGE_KEY_PREFIX`、`STORAGE_MAX_UPLOAD_SIZE`。

---

## 4. `STORAGE_KEY_PREFIX` 上线后保持固定

如 `.env.example` 与 `src/utils/storage/key_prefix.py` 所示：

- 数据库（如 `workspace_file_uploads.object_key`、工作区文件归档、笔记附件等）持久化的是**相对 key**（例如 `uploads/<user_id>/<upload_id>`）。
- 每次调用 `head_object`、`sign_get_url`、`delete_object` 时，后端通过 `full_key()` 动态拼接当前的 `STORAGE_KEY_PREFIX`。
- 上线产生数据前确定 `STORAGE_KEY_PREFIX` 并保持固定，以确保全部已入库对象的路径解析保持一致。

---

## 5. 桶安全、CORS 与生命周期清理（`configure_minio.sh` 与 `scripts/standalone/minio_init.py`）

> **脚本分工**：Everflow 生产使用 `scripts/dalton/configure_minio.sh`（按 `--role main|secondary` 管理双桶策略、版本控制、生命周期与 CORS）；独立核心安装通过 `docker-compose.core.yml` 的一次性 `minio-init` 服务运行 `scripts/standalone/minio_init.py`，经 `src.dalton.storage_bucket_rules.apply_bucket_rules` 初始化内置 MinIO 桶：内置主桶（默认 `dalton-storage`，`ROLE_MAIN`）允许匿名读取当前版本头像（`<prefix>avatars/*` 的 `s3:GetObject`）并启用版本控制、`uploads/` 过期规则（默认保留 2 天，可通过 `DALTON_UPLOADS_EXPIRE_DAYS` 设为 1 天）与 30 天历史版本过期规则；内置辅桶（`chat-uploads` 及可选转写桶，`ROLE_SECONDARY`）保持严格私有并启用版本控制与 7 天 `transcriptions/` / 30 天历史版本过期规则；外部 S3 主桶跳过内置初始化，由外部服务自行管理。

### 桶安全策略、显式凭据与镜像说明
- 存储桶包含用户的原始录音、工作区文件与内部资料，统一经 `mc anonymous set none` 关闭桶级匿名访问；`secondary` 桶保持严格私有（零桶策略），`main` 桶仅由 `src/dalton/storage_bucket_rules.py` 开放 `<STORAGE_KEY_PREFIX>avatars/*` 的当前版本只读 `s3:GetObject`。
- `docker-compose.dalton.yml` 中的 `minio` 服务在启动入口检查 `MINIO_ROOT_USER` 与 `MINIO_ROOT_PASSWORD`（默认从 `STORAGE_ACCESS_KEY_ID` / `STORAGE_SECRET_ACCESS_KEY` 回退）非空后才启动；CORS 允许源由 `scripts/dalton/configure_minio.sh` 按角色检查（读取 `DALTON_CORS_ALLOWED_ORIGINS`，支持回退别名 `MINIO_API_CORS_ALLOW_ORIGIN`、`CORS_ALLOWED_ORIGINS`）。
- `docker-compose.dalton.yml` 使用按 digest 固定的 Chainguard MinIO 镜像（`cgr.dev/chainguard/minio@sha256:e70b2b1e74d79457f808710483bd726ff364529ca30736eaa15a6ab547d3a5a7`），离线镜像备份见 `~/Backups/dalton/images/`。

### 启动与一键初始化校验（Everflow 生产）
1. 启动 `minio` 容器（CORS 与未完成分片清理参数在容器启动时经环境变量生效）：
   ```bash
   export STORAGE_BUCKET_NAME="langalpha-uploads"
   export STORAGE_ACCESS_KEY_ID="<your-access-key>"
   export STORAGE_SECRET_ACCESS_KEY="<your-secret-key>"
   export DALTON_CORS_ALLOWED_ORIGINS="https://dalton.example.com"
   export DALTON_UPLOADS_EXPIRE_DAYS=2

   docker compose -f docker-compose.yml -f docker-compose.dalton.yml --profile storage up -d minio
   ```
2. 运行幂等配置与校验脚本（需安装 MinIO Client `mc`；按桶角色分别执行）：
   ```bash
   export STORAGE_ENDPOINT_URL="http://127.0.0.1:9000"
   # 主桶（默认 --role main，桶名默认取 STORAGE_BUCKET_NAME / S3_BUCKET_NAME）
   bash scripts/dalton/configure_minio.sh --role main
   # 转写与聊天大文件独立桶（--role secondary 必传 --bucket）
   bash scripts/dalton/configure_minio.sh --role secondary --bucket <asr-bucket-name>
   ```
   该脚本幂等地完成以下配置与读回校验（任一步失败均以非零退出；全程保持 MinIO 在线运行，避免中断进行中的分片上传）：
   - **创建 Bucket 与按角色收紧策略**：执行 `mc mb --ignore-existing` 与 `mc anonymous set none`，经 `src/dalton/storage_bucket_rules.py` 写入并读回校验策略（`main` 仅允许 `avatars/*` `s3:GetObject`，`secondary` 清空桶策略保持严格私有）。
   - **开启并校验版本控制（Bucket Versioning）**：对两种角色统一开启 `Status=Enabled` 并读回确认（版本控制开启后仅支持 `Suspended` 挂起）。
   - **按角色配置并校验生命周期规则**（合并保留未托管规则 ID）：
     - `main`：`dalton-uploads-expire`（`<prefix>uploads/` 1–2 天过期）、`dalton-noncurrent-expire`（历史版本 30 天过期）、`dalton-expired-delete-marker`；
     - `secondary`：`dalton-transcription-audio-expire`（`<prefix>transcriptions/` 7 天过期）、`dalton-noncurrent-expire`（30 天）、`dalton-expired-delete-marker`，并移除 `dalton-uploads-expire` 以永久保留聊天附件对象。
   - **核对未完成分片清理配置键**：通过 `mc admin config get dalton api` 确认输出包含 `stale_uploads_expiry`（默认 `24h`，经 `MINIO_API_STALE_UPLOADS_EXPIRY` 注入）与 `stale_uploads_cleanup_interval`（默认 `6h`，经 `MINIO_API_STALE_UPLOADS_CLEANUP_INTERVAL` 注入）两个配置键。
   - **校验 CORS 生效**：`secondary` 角色必填允许源，`main` 角色在 `STORAGE_BROWSER_UPLOADS` 为真时必填允许源（依次读取 `DALTON_CORS_ALLOWED_ORIGINS` → `MINIO_API_CORS_ALLOW_ORIGIN` → `CORS_ALLOWED_ORIGINS`），对其中每个源发起 HTTP `OPTIONS` 预检请求（`Access-Control-Request-Method: PUT`），校验允许源与方法并确认拒绝未授权源。
   - 调整 `.env` 存储变量后须重建 `backend` 容器使 Compose 重新加载 `env_file`；关闭主桶前先运行 `python -m src.dalton.storage_refs check --strict` 确认退出码为 `0`。

---

## 6. 磁盘容量与资源估算

在规划宿主机磁盘与工作区可用空间时，请按**"原音频 3–5 份 + 分段"**估算峰值占用：

1. **流转过程中的多份副本（原音频 3–5 份 + 分段）**：
   - **第 1 份（MinIO 临时对象）**：浏览器分片直传合并前的各分片，以及合并完成至沙箱拉取删除前的完整对象（位于 `dalton-minio-data` 卷）。
   - **第 2 份（沙箱 Staging 临时文件）**：`workspace_upload_pull.py` 拉取期间写入工作区根目录 `.wsfiles-upload-<upload_id>`，校验通过后原子重命名为工作区目标文件。
   - **第 3 份（工作区原音频文件）**：落盘后的原始音频文件（如 `recordings/interview.wav`）。
   - **第 4–5 份及分段文件（后续转写流水线与归档）**：后续录音转文字（A1b）进行切分生成的音频分段（chunks）、重采样中间文件以及沙箱工作区备份归档。
   - **容量公式建议**：若单次长录音为 `500 MB`，单任务峰值磁盘消耗按 `500 MB × (3 ~ 5) ≈ 1.5 GB ~ 2.5 GB` 预留；支持并发上传时按同一电脑上所有上传者的预留总和叠加，并保留至少 `50 MiB`（`CRITICAL_FREE_BYTES`，见 `src/server/services/computer_disk.py`）的电脑级安全余量。
2. **内存边界保护**：
   - `backend` 容器内存限制为 `6g`（见 `docker-compose.dalton.yml` 中的 `mem_limit: 6g`、`memswap_limit: 6g`）。
   - 当 `direct_available()` 为假（对象存储未启用或沙箱未开直拉）时，超过内存中转上限（`relay_cap` = `min(RELAY_MAX_BYTES, scan_cap)`：对象存储启用、走中继时为 `RELAY_MAX_BYTES` 256 MiB，对象存储未启用时收紧为 `INLINE_MAX_BYTES` 100 MiB，均见 `src/server/database/blob_keys.py`）的大文件会直接返回 `413 Payload Too Large`（提示*"大文件需要对象存储直传，当前未启用"*），保护后端内存边界。
