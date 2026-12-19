# Dalton Supabase 认证部署指南 (`AUTH-DEPLOY.md`)

本文档说明在 `HOST_MODE=oss` 下启用 Dalton Supabase 登录时的公网部署要求、必配环境变量及安全边界。

---

## 1. 前后端必须同时设置的环境变量

前后端认证开关各自读取环境变量，部署时**必须同时启用并对齐配置**（只开一侧会导致前端免登录而后端 401，或前端登录而后端未校验）：

### 后端环境变量
| 变量名 | 必填要求 | 说明 |
|---|---|---|
| `DALTON_AUTH_MODE` | `supabase` | 开启 Dalton Supabase JWT 验签与数据库成员名册（默认 `oss` 免登录） |
| `SUPABASE_URL` | Supabase 项目 URL | 用于拉取 JWKS 验签公钥及 `/auth/v1/settings` 就绪检查（为空时 503） |
| `SUPABASE_PUBLISHABLE_KEY` | Supabase Publishable Key | 用于异步请求 `${SUPABASE_URL}/auth/v1/settings` 校验项目安全配置 |
| `INTERNAL_SERVICE_TOKEN` | 至少 32 个字符的高熵随机串 | 内部服务自派发与受控脚本通道令牌（为空或 `< 32` 字符时启动报错且所有服务令牌路径一律拒绝） |

管理员与成员在 **设置 → 团队管理 → 成员与权限** 里管理。全新部署指定首位管理员：在 Supabase 后台拿到用户 ID → 运行 `python -m src.dalton.auth.cli grant-admin --user-id <ID>` → 登录（首登后成为管理员，随后即可在 **设置 → 团队管理 → 模型与供应商** 中直接配置团队共享模型凭据）。

### 前端构建/运行环境变量
| 变量名 | 必填要求 | 说明 |
|---|---|---|
| `VITE_DALTON_AUTH` | `supabase` | 开启前端 Supabase 登录流、403 自动提示登出与禁止前端自助建号 |
| `VITE_SUPABASE_URL` | 与后端 `SUPABASE_URL` 一致 | 前端 Supabase 客户端地址 |
| `VITE_SUPABASE_PUBLISHABLE_KEY` | 与后端 `SUPABASE_PUBLISHABLE_KEY` 一致 | 前端 Supabase 客户端公钥 |

---

## 2. Supabase 项目侧安全基线（就绪检查强制核验）

后端在启动及运行期（成功缓存 TTL 300 秒、失败缓存 TTL 30 秒，单进程 `asyncio.Lock` 防并发拉取）通过 `${SUPABASE_URL}/auth/v1/settings` 强制校验以下三项，任一不满足即 fail-closed 返回 `503`：

1. `disable_signup == true`（禁止公开自助注册）
2. `mailer_autoconfirm == false`（禁止邮箱免确认）
3. `external.anonymous_users` 不为真（禁止匿名用户登录）

---

## 3. 服务令牌（`INTERNAL_SERVICE_TOKEN`）通道与本机调用约束

- **设计用途**：`X-Service-Token`（配合 `X-User-Id`）是有意保留的内部自派发（如后台回报 `notify_turn`、秘书派发）与受控运维脚本通道。
- **内部通道直通**：命中合法的 `INTERNAL_SERVICE_TOKEN`（长度 `>= 32`）时，请求按 `X-User-Id` 指定的身份执行（或在 `PUT /threads/{id}/external-id` 上执行无归属回填），跳过数据库成员名册与 Supabase 503 就绪检查。
- **公网部署强制要求**：
  1. `INTERNAL_SERVICE_TOKEN` 必须使用至少 32 字节（建议 64 字符 hex）的密码学随机高熵密钥，并定期轮换。
  2. **公网部署时服务令牌只能在本机或受控内网调用**：反向代理（Nginx / Caddy / Cloudflare / ALB）必须在公网入口剥离或拒绝外部客户端携带的 `X-Service-Token` 请求头，确保只有本机后端容器与本机运维脚本可使用该通道。

---

## 4. WebSocket `?token=` 网关日志脱敏

- 浏览器端行情 WebSocket（`/ws/v1/market-data/aggregates/{market}`，见 `src/server/app/market_data_ws.py`）在握手阶段通过查询参数 `?token=<access_token>` 传递 Supabase JWT。
- 公网部署时，**必须在反向代理 / 网关层对 `/ws/v1/market-data/aggregates/{market}`（建议覆盖整个 `/ws/` 握手路径）访问日志（access log）中的 `token` 查询参数做脱敏或关闭查询串记录**（例如在 Nginx `log_format` 中使用 `$uri` 替代 `$request_uri`，或用 `map` 将 `token=[^&]+` 替换为 `token=REDACTED`），防止 JWT 写入明文访问日志。

---

## 5. 团队共用凭据

- **生效条件**：在 **Dalton 多用户登录开启**（`DALTON_AUTH_MODE=supabase` 或 `local`）时自动生效，团队共享模型凭据固定存储在系统账号 `TEAM_CREDENTIAL_OWNER_ID`（`COMPANY_SYSTEM_USER_ID`）名下，无需指定任何人类成员作为持有人；关闭多用户登录时按单人本机账号隔离。
- **团队与个人分轨存储**：管理员在 **设置 → 团队管理 → 模型与供应商** 中通过 `/api/v1/dalton/team-credentials/*` 管理的团队模型 OAuth 与 BYOK API Key 写入 `TEAM_CREDENTIAL_OWNER_ID` 并对全队生效；各成员名下的个人凭据（含个人自定义端点与 Claude Code setup token）存储在本人 `user_id` 名下。OAuth 活跃缓存、BYOK 缓存与 Redis OAuth 刷新锁均按凭据属主隔离。
- **共享范围与隔离边界**：
  - **共享（仅限团队模型凭据）**：`TEAM_CREDENTIAL_OWNER_ID` 名下的 `user_oauth_tokens`（模型 OAuth：Codex / Claude / Antigravity / Grok / Muse 等）、`user_api_keys`（BYOK 密钥、`base_url`，含走 Coding Plan API 密钥订阅计费的智谱 GLM）以及 `users.byok_enabled`；非管理员读取模型可用性时仅返回是否已连接，不暴露邮箱、套餐、到期时间、掩码密钥或端点地址。
  - **按本人隔离**：
    1. **Claude Code setup token、个人模型凭据与自定义端点**按操作者本人 `user_id` 读写。
    2. **MCP 服务器、插件、Vault 密钥与出网授权（egress grants）**：保持按人隔离。
    3. **用户资料与审计**：用户资料、偏好（`user_preferences`）、工作区、线程、记忆、日预算、`dalton_provider_events` 日志与 `dalton_llm_journal.user_id` 均记实际调用者。
- **连接、更新与断开权限（仅管理员网页会话可写）**：团队共用凭据路由（`/api/v1/dalton/team-credentials/*`）仅接受通过交互式网页登录且在数据库 `dalton_user_roles` 中 `tier = 'admin'` 的管理员会话（服务令牌与 CLI 令牌返回 `403`），写入与断开时在写事务内通过 `FOR SHARE` 实时复核管理员身份。前端团队模型管理面板（**设置 → 团队管理 → 模型与供应商**）仅对 `admin` 显示。

## 6. 邀请注册

管理员与内部成员可在 **设置 → 团队管理 → 成员与权限**（`DaltonInvitesCard`）生成一次性邀请链接（`{DALTON_FRONTEND_URL}/invite#{token}`，前端地址按 `DALTON_FRONTEND_URL` → `PUBLIC_APP_URL` → `FRONTEND_URL` 依次回退，7 天有效，可随时撤销；token 放在 URL 片段中，永不发送至服务器访问日志，前端加载后立即清除 URL 片段并通过 JSON body 调用接口）。受邀人打开链接设置**用户名 + 密码**后，后端通过 Supabase Admin API 创建账户并写入数据库名册与角色表，自动完成首次登录。

### 环境变量

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `SUPABASE_SECRET_KEY` | 无（必填以启用邀请） | Supabase 服务端管理员密钥（`service_role` / Secret Key），仅后端持有，用于调用 `POST {SUPABASE_URL}/auth/v1/admin/users` 创建已确认邮箱的账户。缺失时生成邀请与兑换接口返回 `503`（`"邀请注册未配置"`）。 |
| `DALTON_INVITE_EMAIL_DOMAIN` | `team.dalton.local` | 邀请注册账户合成邮箱域名，受邀人设置的 `username` 映射为 `{username}@{DALTON_INVITE_EMAIL_DOMAIN}`。 |
| `VITE_DALTON_INVITE_EMAIL_DOMAIN` | `team.dalton.local` | 前端登录页用户名补全域名（须与后端 `DALTON_INVITE_EMAIL_DOMAIN` 一致）。当登录框输入不含 `@` 时，前端自动补全为 `{username}@{VITE_DALTON_INVITE_EMAIL_DOMAIN}` 再调用 Supabase 密码登录。 |
| `DALTON_TRUSTED_PROXIES` | `127.0.0.1,::1` | 可信反向代理 IP 或 CIDR 列表（逗号分隔，可加入 edge 容器所在 Docker 网段）。公开邀请接口限流默认取直连 `request.client.host`，仅当直连对端属于 `DALTON_TRUSTED_PROXIES` 时才从右往左取 `X-Forwarded-For` 中第一个非可信地址。 |

### Supabase 侧设置要求

- **保持关闭公开注册**：Supabase 控制台必须继续保持 `disable_signup=true`（关闭 Allow new users to sign up）、`mailer_autoconfirm=false`（开启 Confirm email）以及关闭匿名登录（`external.anonymous_users=false`）。
- 邀请注册通过服务端 `SUPABASE_SECRET_KEY` 调用 Admin API（`email_confirm: true`）创建用户，无需开放公开注册，后端启动与鉴权时的 `/auth/v1/settings` fail-closed 安全检查保持不变。
- 团队成员与档位由数据库表 `dalton_user_roles`、`dalton_roster_pending` 与 `dalton_members` 统一维护；管理员在 **设置 → 团队管理 → 成员与权限** 中调整成员档位。

---

## 7. 独立核心本地登录（`DALTON_AUTH_MODE=local`）同源部署约束

- **仅支持前端与 API 同源部署**：`DALTON_AUTH_MODE=local` 使用 `HttpOnly; SameSite=Lax; Path=/api/v1/dalton/auth` 刷新 Cookie 并在刷新/登出接口强制校验请求 `Origin`，前端与 `/api/*`、`/ws/*` 必须经由同一反向代理（如 `edge` Caddy 网关）在同一源下提供服务。
- **启动强校验**：后端启动执行 `validate_dalton_auth_config()` 时，若同时配置了前端地址（`DALTON_FRONTEND_URL` / `PUBLIC_APP_URL` / `FRONTEND_URL`）与 API 地址（`SERVER_BASE_URL` / `VITE_API_BASE_URL`）且二者协议、主机或有效端口不一致，将直接拒绝启动并报错。
- **浏览器 WebSocket 短期票据**：本地登录模式下，浏览器端不再在 WebSocket URL 中传递访问 JWT，而是先调用 `POST /api/v1/dalton/auth/local/ws-ticket` 换取 60 秒有效的 HMAC 签名票据并通过 `?ticket=<ws_ticket>` 完成握手；反向代理访问日志需同时脱敏 `token` 与 `ticket` 查询参数。
- **切换认证模式后必须重建 `edge`**：`VITE_DALTON_AUTH` 作为非机密构建参数（`ARG`）在镜像构建期编译进前端静态包并参与构建缓存计算。修改 `.env` 中的 `DALTON_AUTH_MODE` / `VITE_DALTON_AUTH`（如从 `oss` 切换至 `local`）后，必须重新构建并更新 `edge` 容器（例如 `docker compose -f docker-compose.yml -f docker-compose.core.yml up -d --build edge`，或显式传入与 `.env` 一致的 `--build-arg VITE_DALTON_AUTH=...`），否则旧前端静态包仍会沿用原认证模式。

