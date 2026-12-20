# 独立核心版可选消息网关设计方案

> **文档轮次**：第 3 轮最终定案版（已合入两位审查者与 lead 的全部决定与 8 处细节修订）  
> **目标**：把消息网关 `integrations/dalton-channel-gateway/`（Node，默认监听 `8962`，支持微信、飞书、Discord 收发与自动任务推送）作为独立核心安装（`DALTON_PROFILE=core`）的**可选 Compose 组件**（`--profile channel-gateway`），让核心用户也能把自动任务与通知推送到微信、飞书和 Discord。  
> **边界**：Everflow 生产继续使用宿主机 `launchd` 运行的 `com.dalton.channel-gateway`，监听地址、凭据来源与部署脚本均保持不变。默认未启用该组件时，独立核心安装的行为与现状完全一致。  
> **起点文档**：`docs/dalton/features/weixin-multi-account.md:568-575`（§6.2 入包改动清单 ①–④）与 `:590-605`（§6.3(2) 核心安装升级流程）。  
> **文档状态**：纯设计文档（不修改代码）；文中所有 `文件:行号` 均已按当前工作树核对。  
> **注（与旧文档的现状差异）**：相较 `docs/dalton/features/weixin-multi-account.md:570-575` 与 `integrations/dalton-channel-gateway/README.md:30-31`，当前代码已经演进了 4 处，本文直接以当前源码为准：
> 1. `server.ts` 的 `127.0.0.1` 校验与监听现位于 `integrations/dalton-channel-gateway/src/server.ts:487-490,1542`（而非旧文所写 `:512`）。
> 2. 飞书与 Discord 部署级凭据已迁入部署设置表 `deployment_settings`（`src/dalton/deployment_credentials/catalog.py:339-344,436-444`），网关已支持 `DALTON_FEISHU_CREDENTIAL_SOURCE=deployment` 启动拉取 `POST /api/v1/dalton/channels/internal/runtime-credentials`（`src/dalton/app/channels_router.py:2848`、`integrations/dalton-channel-gateway/src/vault-credentials.ts:686-715`）。
> 3. `scripts/standalone/upgrade.sh` 已包含升级前停 `channel-gateway`（`:2686`）与 `channel-gateway` `/health` 就绪探测（`:2012-2022,2832-2834`）。
> 4. `scripts/standalone/package_release.sh` 中排除渠道网关的注释现位于 `:175`，`ALLOWLIST_REQUIRED` 为 `:178-226`，`ALLOWLIST_OPTIONAL` 为 `:231-248`。

---

## 1. 镜像

### 1.1 生产多阶段 `Dockerfile` 与 `packageManager`

新增 `integrations/dalton-channel-gateway/Dockerfile` 与 `integrations/dalton-channel-gateway/.dockerignore`，并在 `integrations/dalton-channel-gateway/package.json` 补齐 `packageManager` 字段，采用两阶段构建：

1. **基础镜像与 Node / pnpm 版本**
   - `integrations/dalton-channel-gateway/package.json:10-12` 要求 `"engines": { "node": ">=22.19.0" }`，`build.mjs:16,33` 的 esbuild 构建目标为 `target: "node22"`。
   - 仓库内核心前端镜像 `deploy/standalone/Dockerfile.edge:6,47` 已固定 digest：`node:24-alpine@sha256:8a32c8cf649a49915a66e81e7a609223c708d0adabf288ee3f4077d765542f85`（`scripts/dalton/Dockerfile.dalton:7` 同样使用 `node:24-alpine`）。生产网关 Dockerfile **复用同一 `node:24-alpine` digest**。
   - 在 `integrations/dalton-channel-gateway/package.json` 中新增 **`"packageManager": "pnpm@12.6.0"`**，与 `web/package.json:6` 完全一致；已核对两者 `pnpm-lock.yaml` 头部均为 `lockfileVersion: '9.0'`，版本兼容。Dockerfile 构建阶段沿用 `deploy/standalone/Dockerfile.edge:11` 的写法：`RUN npm install -g "$(node -p 'require("./package.json").packageManager')"`。
2. **构建阶段（`builder`）**
   - `COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./`（与 `Dockerfile.edge:9` 风格一致）。
   - 执行 `pnpm install --frozen-lockfile`。
   - `COPY build.mjs tsconfig.json ./` 与 `COPY src/ src/`，执行 `pnpm run build`（生成 `dist/index.mjs` 与 `dist/native-commands.mjs`，见 `package.json:6-8,14`、`build.mjs:7-42`）。
   - 单独准备仅含运行依赖的生产 `node_modules/`（如 `pnpm install --prod --frozen-lockfile --ignore-scripts` 或 `pnpm prune --prod --ignore-scripts`）。
3. **运行阶段（最小化、非 root）**
   - **关键约束（不可只复制 `dist/`）**：`integrations/dalton-channel-gateway/build.mjs:14` 显式配置 `external: ["@larksuiteoapi/node-sdk", "undici"]`，打包产物 `dist/index.mjs` 运行期仍需解析这两个包（依赖声明见 `package.json:19-26`）。因此运行阶段只带：
     - `dist/`（含 `index.mjs` 与 `native-commands.mjs`）；
     - `package.json`（保留 `"type": "module"` 与入口元数据）；
     - **仅生产依赖的 `node_modules/`**（不含 `devDependencies` 中的 `esbuild`、`typescript`、`vitest`）；
     - `THIRD_PARTY_NOTICES.md`（开源归属声明）。
   - 不包含 `src/`、`test/`、`.env*`、`.deploy-releases/`、`.deploy-current/`。
   - 使用官方 Alpine 镜像内置的非 root 用户 **`USER node`**（`UID/GID 1000`），工作目录 `/app`，文件属主 `node:node`。
   - 入口固定携带容器监听命令行参数（详见 §2.1）：
     ```dockerfile
     ENTRYPOINT ["node", "/app/dist/index.mjs", "--listen-all-interfaces"]
     ```
   - 仅声明 `EXPOSE 8962`，不做宿主机端口映射。
4. **构建上下文与 `.dockerignore`**
   - Compose 构建上下文设为 `./integrations/dalton-channel-gateway`（网关不依赖仓库根目录 Python 或 `web/` 文件）。
   - `integrations/dalton-channel-gateway/.dockerignore` 排除 `node_modules`、`dist`、`test`、`.deploy-*`、`.env*`，确保不会把宿主机本地产物或测试文件拷入镜像。

### 1.2 核心安装取得镜像的方式

对照 `docker-compose.core.yml:169-177`（`backend`）与 `:373-386`（`edge`）的现有做法，核心安装采用**本地 Compose 构建 + 环境变量可覆写镜像名**：

```yaml
channel-gateway:
  profiles: ["channel-gateway"]
  build:
    context: ./integrations/dalton-channel-gateway
    dockerfile: Dockerfile
  image: ${DALTON_CHANNEL_GATEWAY_IMAGE:-dalton-core-channel-gateway:local}
```

- 默认跟随核心发行包源码本地 `docker compose build` 构建，无需引入外部镜像仓库凭据。
- 与 `DALTON_BACKEND_IMAGE`、`DALTON_EDGE_IMAGE`（`docker-compose.core.yml:124,177,386`）一致，支持客户通过 `DALTON_CHANNEL_GATEWAY_IMAGE` 指向私有镜像仓库预构建镜像。
- `scripts/dalton/Dockerfile.dalton` 当前不复制 `integrations/`（已核对全部 `COPY` 行），不影响 `backend` 镜像体积。

---

## 2. 网络与监听

### 2.1 容器内监听只认命令行参数（不新增环境变量）

**为何不新增环境变量**：`loadConfig()` 在 `integrations/dalton-channel-gateway/src/config.ts:116-126` 会读取 `DALTON_CHANNEL_GATEWAY_ENV_FILE` 并合并为 `mergedEnv = { ...fileValues, ...env }`。如果用环境变量控制绑定地址，Everflow 宿主机环境文件一旦误配就会让宿主机网关监听所有网卡。

因此**不新增 `DALTON_GATEWAY_BIND_HOST`**，改为仅在镜像 `ENTRYPOINT` 显式传入命令行参数 **`--listen-all-interfaces`** 时才允许监听 `0.0.0.0`：

1. **现有保护原样保留**：
   - `integrations/dalton-channel-gateway/src/config.ts:159-163` 对 `GATEWAY_HOST !== "127.0.0.1"` 的强校验**一行不改**（`GATEWAY_HOST` 永远只能是 `"127.0.0.1"`）；
   - `integrations/dalton-channel-gateway/test/protocol-contract.test.ts:39-45` 原有用例（`GATEWAY_HOST: "0.0.0.0"` 抛错）原样保留且继续通过；
   - Everflow 的 `launchd` 模板 `scripts/dalton/launchd/com.dalton.channel-gateway.plist.template:26-30` **不传** `--listen-all-interfaces`。
2. **绑定地址在一处解析**：
   - 在 `integrations/dalton-channel-gateway/src/main.ts`（现有 `resolveCliModeOverride` 旁）解析 `argv` 中的 `--listen-all-interfaces` 布尔标记，通过 `prepareGatewayRuntime` / `loadConfig(env, logger, { listenAllInterfaces })` 传入，**不写入 `env`、不读 env 文件**。
   - 在 `src/config.ts` 的唯一解析点决定 `host`：
     - `GatewayConfig.host` 类型改为 `"127.0.0.1" | "0.0.0.0"`（`:31`）；
     - 仍先执行 `GATEWAY_HOST === "127.0.0.1"` 校验（`:159-163`）；
     - `host = options?.listenAllInterfaces ? "0.0.0.0" : "127.0.0.1"`（替换 `:299` 写死的 `"127.0.0.1"`）。
3. **`server.ts` 校验与实际监听**：
   - `integrations/dalton-channel-gateway/src/server.ts:487-490` 改为允许 `"127.0.0.1"` 或 `"0.0.0.0"`（继续强制 `X-Service-Token` 常量时间校验，见 `:959-962`）；
   - `integrations/dalton-channel-gateway/src/server.ts:1542` 改为 `server.listen(config.port, config.host, ...)`。
4. **验收覆盖实际监听地址（不止配置解析）**：
   - 单测通过 `app.start()` 返回值（`server.address()`）断言：未传参数时实际监听 `127.0.0.1`，传入 `--listen-all-interfaces` 时实际监听 `0.0.0.0`，且单独设 `GATEWAY_HOST=0.0.0.0` 仍抛错；
   - 容器内实测监听套接字（如 `node` 读取 `/proc/net/tcp` 或跨容器访问 `http://channel-gateway:8962/health`）。
5. **保留 `/internal/ops-alerts` 回环限制**：
   - `integrations/dalton-channel-gateway/src/ops-alerts.ts:15,115,634` 对 `POST /internal/ops-alerts` 强制要求 `remoteAddress` 为回环地址（`127.0.0.1` / `::1` / `::ffff:127.0.0.1`），本次保持不变。
   - `POST /internal/ops-alerts/test`（`server.ts:1027`、`src/dalton/ops_notify_targets.py:644`）仅校验 `X-Service-Token`，核心版跨容器调用保持可用。

### 2.2 Compose 网络与真实信任边界

- **`channel-gateway` 服务配置**：
  - `env_file: .env`（与其他容器保持一致）；
  - `environment:` **只锁 3 个运行期部署拓扑键**（不写 `DALTON_GATEWAY_MODE`，以便用户可在 `.env` 覆盖）：
    ```yaml
    environment:
      DALTON_BACKEND_URL: http://backend:8000
      DALTON_FEISHU_CREDENTIAL_SOURCE: deployment
      GATEWAY_PORT: "8962"
    ```
  - `networks: [core_internal]`：**不接 `sandbox-net`**，**不声明 `ports:` 映射**。
- **真实网络与信任边界**：
  - 未映射宿主机端口时，**外网**和 **`sandbox-net` 内的代码沙箱**无法访问网关 `8962` 端口。
  - **Linux Docker 宿主机上的进程**以及接入 **`core_internal` 网络的其他容器**仍可直连网关容器的 TCP `8962` 端口（经 Docker bridge 路由）。
  - 这些连接仍必须通过 `X-Service-Token` 常量时间鉴权（`server.ts:959-962`）；Discord 历史 MCP 端点（`POST /mcp/discord-history`）走其独立的 Bearer 令牌校验（`config.ts:40-41,170-185`）；`POST /internal/ops-alerts` 仍只接受回环来源（`ops-alerts.ts:15,115,634`）。
  - 本次把 **Docker 宿主机**和 **`core_internal` 同网容器**显式纳入信任边界，不额外添加 iptables/防火墙等新防护措施。
- **后端地址解析**：
  - `src/dalton/settings.py:2040-2058` 读取 `CHANNEL_GATEWAY_URL`，仅当主机名为 `127.0.0.1` / `localhost` / `::1` 时才重写为 `host.docker.internal`（`:2047-2048`），因此 `http://channel-gateway:8962` 原样保留。
  - `src/dalton/settings.py:2062-2078` 的 `sync_upstream_channel_gateway_env()` 在启动时（`src/server/app/lifespan.py:158-160`）把解析结果同步进 `env.CHANNEL_GATEWAY_URL`，上游发消息工具（`src/tools/messaging/tools.py:78,362`）共用同一入口。

---

## 3. 开启方式与能力开关关系

### 3.1 只留两项 `.env` 配置（不加 `DALTON_CAP_CHANNEL_GATEWAY=true`，不加 `init.sh` 参数）

对齐现有可选服务 `transcription`（`docker-compose.core.yml:279`、`.env.core.example:192-215`）的做法：

- 在 `docker-compose.core.yml` 新增服务 `channel-gateway`，挂在 `profiles: ["channel-gateway"]` 下，**默认不启动**。
- **`.env.core.example` 中以下两项保持注释状态**（绝不默认填入非空 `CHANNEL_GATEWAY_URL`）：
  ```dotenv
  # COMPOSE_PROFILES=channel-gateway
  # CHANNEL_GATEWAY_URL=http://channel-gateway:8962
  ```
- **开启方式只有这两项**（如同时启用转写等其他 profile，用逗号分隔，例如 `COMPOSE_PROFILES=transcription,channel-gateway`）。
- **为何不写 `DALTON_CAP_CHANNEL_GATEWAY=true`**：`DALTON_CAP_CHANNEL_GATEWAY` 一旦出现在 `.env`，就会把网页「设置 → 团队管理 → 集成凭据」里的渠道网关总开关锁定为环境变量只读；只写 `CHANNEL_GATEWAY_URL=http://channel-gateway:8962` 时，`src/dalton/deployment_credentials/catalog.py:2245-2265` 的 `_has_channel_gateway_topology` 与 `src/dalton/capabilities.py:394-396` 会识别出网关拓扑并使总开关默认开启，同时保持网页可编辑（管理员仍可在网页自由开关）。
- **不修改 `scripts/standalone/init.sh`**：不新增 `--with-channel-gateway` 等参数。

### 3.2 与 `src.dalton.capabilities` 的关系

- `src/dalton/capabilities.py:234-259` 中 4 个能力的默认值**全部保持不变**：
  - `channel_gateway`：`everflow_default=True`、`core_default=False`（`:234-237`）；
  - `channel_feishu`：`depends_on=(CHANNEL_GATEWAY,)`、`everflow_default=True`、`core_default=False`（`:240-245`）；
  - `channel_discord`：`depends_on=(CHANNEL_GATEWAY,)`、`everflow_default=True`、`core_default=False`（`:248-252`）；
  - `channel_weixin`：`depends_on=(CHANNEL_GATEWAY,)`、`everflow_default=True`、`core_default=False`（`:255-259`）。
- 优先级（`src/dalton/capabilities.py:409-461`）：① `DALTON_CAP_*` 显式覆盖 → ② `CHANNEL_GATEWAY_URL` 非空（仅对 `channel_gateway`） → ③ YAML 配置 → ④ 形态默认值 → ⑤ 依赖闭包（`channel_gateway` 关闭时强制关闭 `channel_feishu`、`channel_discord`、`channel_weixin` 与 `feishu_docs`）。
- 全部路由、工具、前端卡片、设置搜索索引继续**只通过 `src.dalton.capabilities`（前端 `useCapabilities()`）判断**，不在核心代码里按 `profile == "core"` 写分支。
- 未配置上述两项时：`get_dalton_channel_gateway_url()` 返回 `""`（`src/dalton/settings.py:2036-2037`），全部渠道路由返回 `404`，容器不启动，前端零暴露，一切照旧。
- 附带说明：`src/dalton/deployment_credentials/store.py:1278-1299` 在网页开启 `DALTON_CAP_CHANNEL_FEISHU` / `DALTON_CAP_CHANNEL_DISCORD` 时校验父能力 `CHANNEL_GATEWAY`，未同步校验 `DALTON_CAP_CHANNEL_WEIXIN`（`capabilities.py:456-462` 依赖闭包仍会在求值期把微信强制关闭，无越权）；本次不顺手改动。

---

## 4. 凭据与首次配置顺序

### 4.1 `INTERNAL_SERVICE_TOKEN`

- 核心 `.env` 已有该字段：`scripts/standalone/init.sh:1400` 通过 `ensure_env_tokens` 自动生成；`docker-compose.core.yml:16` 约定只经 `env_file: .env` 注入各容器。
- `channel-gateway` 服务直接声明 `env_file: .env`，复用同一 `INTERNAL_SERVICE_TOKEN`（`src/config.ts:169` 读取；`src/main.ts:212-216` 要求长度 `>= 32`，缺失或过短启动直接失败退出）。
- 容器内**不设** `DALTON_CHANNEL_GATEWAY_ENV_FILE`（该变量仅用于 Everflow 宿主机 `0600` 文件 `plist.template:48-49`）。

### 4.2 飞书、Discord、微信凭据来源（`deployment_settings`）

> **现状核对**：与旧文档 `integrations/dalton-channel-gateway/README.md:30-31` 所述「主管理员 Vault（`user_vault_secrets`）」不同，当前代码里飞书与 Discord 部署级凭据**已迁入 PostgreSQL 部署设置表 `deployment_settings`**，`vault_fallback` 均为 `False`（`src/dalton/deployment_credentials/catalog.py:339-344,436-444`；读取入口 `src/dalton/deployment_credentials/snapshot.py:708-710,801-904`）。

| 渠道 | 凭据项 | 存储位置与属主 | 网页入口 | 网关读取方式 |
|---|---|---|---|---|
| **飞书** | `DALTON_FEISHU_APP_ID`、`DALTON_FEISHU_APP_SECRET`（成对必填） | `deployment_settings`（部署级，加密落库） | **「设置 → 团队管理 → 集成凭据」**（`/settings?tab=deploymentCredentials`，`catalog.py:556-583`） | `DALTON_FEISHU_CREDENTIAL_SOURCE=deployment`，启动调用 `POST /api/v1/dalton/channels/internal/runtime-credentials`（`channels_router.py:2848`、`vault-credentials.ts:686-715`） |
| **Discord** | `DALTON_DISCORD_BOT_TOKEN`（必填）、`DALTON_DISCORD_APPLICATION_ID`（选填） | 同上（`catalog.py:436-444,1170-1198`） | 同上 | 同上（`snapshot.py:876-890`） |
| **微信（个人）** | 各成员 `ilink_bot_id`、加密 `bot_token`、`context_token` | `dalton_channel_weixin_accounts` 与 `dalton_channel_weixin_account_tokens`（个人归属） | 管理员开关在「集成凭据」；团队卡在「团队管理 → 团队渠道与运维」（`sections.ts:456`）；成员扫码在「个人设置 → 消息与渠道 → 我的微信」（`:427`） | 网关获租后经 `/internal/weixin/accounts/*` 同步账号快照（`server.ts:1560-1563`） |

### 4.3 网页上的首次配置顺序（已核对前端代码与启动逻辑）

> **关键约束**：网关在启动时按 `runtime-credentials` 决定创建哪些适配器（`main.ts:95-133`）；若微信渠道能力在网关启动时仍处于关闭状态，网关不会创建 `WeixinChannelAdapter`，此时扫码接口会返回 `503`。因此**必须先保存开关并重启一次网关，成员再扫码**。

启用 `.env` 两项并拉起 `channel-gateway` 容器后，按以下顺序配置（均从 **「设置 → 团队管理 → 集成凭据」** 起步）：

1. **Discord**（`web/src/pages/Settings/panels/dalton/DaltonDeploymentCredentialsPanel.tsx:1728-1732,1757,2300-2313,4454`）：
   - 先拨开 **「Discord 渠道」开关**（草稿态，开关行下方提示待保存）→ 此时下方才展开 **`discord_bot` 凭据区**；
   - 填入 `DALTON_DISCORD_BOT_TOKEN` 与可选 `DALTON_DISCORD_APPLICATION_ID`，点击「测试连通性」；
   - 点击凭据区「保存」（`handleSaveDiscordBot` 会把 `DALTON_CAP_CHANNEL_DISCORD="true"` 与凭据同一请求提交，满足后端 `store.py:1565-1588` 校验）。
2. **飞书**（`DaltonDeploymentCredentialsPanel.tsx:1758-1760,4343-4345`）：
   - 未配齐应用凭据时「飞书渠道」开关被禁用（`feishuPrereqBlocked`）；
   - 先在 **飞书应用凭据区** 成对填入 `DALTON_FEISHU_APP_ID` 与 `DALTON_FEISHU_APP_SECRET`，点击「测试连通性」并**保存**；
   - 凭据就绪后，「飞书渠道」开关解除禁用，拨开并**保存**。
3. **微信（先开开关）**（`DaltonDeploymentCredentialsPanel.tsx:1740-1750`、`web/src/pages/Settings/sections.ts:427,456`）：
   - 在「集成凭据」拨开并**保存「微信渠道」开关**（此时团队管理卡片 `#dalton-weixin-bot` 与成员个人扫码入口 `#dalton-weixin-bind` 会出现，但暂不扫码）。
4. **统一重启一次网关**：所选渠道的开关与凭据全部保存后，统一执行一次重启，加载全部适配器与凭据（`catalog.py:565,581,1180,1196` 标注 `requires_restart="gateway_hint"`）：
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.core.yml --env-file .env restart channel-gateway
   ```
5. **成员再扫码激活微信**：网关重启健康后，各成员前往 **「设置 → 个人设置 → 消息与渠道 → 我的微信」** 扫码绑定，并向机器人发送第一条消息（携带 `context_token`）激活主动推送。

### 4.4 网关启动时缺凭据的行为

复用 `deployment` 模式现有容错语义：
- **某渠道未配凭据 → 只跳过该渠道，网关整体正常启动**：`snapshot.py:867-895` 返回空字符串 `""`；`main.ts:95-110` 与 `:123-133` 分别跳过构造缺凭据的飞书/Discord 适配器；微信无绑定账号时完成空快照同步后 `hasAppliedStartupSnapshot()` 返回 `true`（`server.ts:974-981`、`channels/weixin/index.ts:524,779`）。
- **基础设施前提缺失 → Fail-Closed 启动退出**：`INTERNAL_SERVICE_TOKEN` 缺失或 `< 32` 字符（`main.ts:212-216`）；或 `backend` 不可达、`runtime-credentials` 鉴权失败/超时/响应非法（`main.ts:224-265`，内含 3 次退避重试 `main.ts:36-40`）。

---

## 5. 单实例与模式

### 5.1 租约表与单副本保证

- 租约表 `dalton_channel_gateway_lease`（`singleton_id = 1` + `epoch` 单调递增）由迁移 `src/dalton/migrations/versions/d049_weixin_multi_account.py:41-50` 创建，核心库升级后自动存在。
- 租约逻辑在 `src/dalton/database/weixin_multi_account.py:315-359`（默认 `TTL = 45s`、心跳 `15s`、安全边际 `5s`、抢租重试 `3s`，见 `integrations/dalton-channel-gateway/src/gateway-lease.ts:8-11`）。
- 核心 `docker-compose.core.yml` 中 `channel-gateway` 固定 1 个副本（不设 `deploy.replicas`，`restart: unless-stopped`）；即使误启第二个进程，旧进程收到 HTTP `409 stale_gateway_epoch` 自动退出（`server.ts:873-890`）。

### 5.2 默认启动模式：`incoming`

- **核心版默认值**：`incoming`（即代码默认值，`integrations/dalton-channel-gateway/src/config.ts:223`；Compose 的 `environment:` **不写** `DALTON_GATEWAY_MODE`，让用户可在 `.env` 中按需覆盖）。
- **理由**：`outgoing` 模式（`config.ts:34,255-261,328,460`、`server.ts:624,1546`）会强制关闭微信、不获取租约、不执行 `mode=startup` 恢复并拒绝飞书写入路由，无法让微信收到首条带 `context_token` 消息激活主动推送，也无法支持双向收发。

---

## 6. 告警码收敛（替换 3 个 `alphaengine_*` 为 1 个通用码）

### 6.1 唯一通用带详情告警码：`host_monitor_alert`

不做「配置文件声明自定义告警码」，改为**删掉 3 个专有码，新增 1 个通用带详情告警码 `host_monitor_alert`**：

- **网关侧**（`integrations/dalton-channel-gateway/src/ops-alerts.ts`）：
  - **单点声明、其余派生（不在 5 处手写）**：删除 `DEFAULT_FIXED_MESSAGES`（`:58-60`）中的 `alphaengine_login_required`、`alphaengine_module_page_required` 以及 `DEFAULT_DETAIL_TEMPLATES`（`:67`）中的 `alphaengine_token_expiring`，只在 **`DEFAULT_DETAIL_TEMPLATES`（`:62-71`）** 声明一次：
    ```ts
    host_monitor_alert: "Dalton 宿主机监控告警：{detail}",
    ```
  - 由两张模板表直接派生其余集合与报错提示（删掉原先在 `:16-54`、`:663,674` 的手写副本）：
    - `DETAIL_ALERT_CODES = new Set(Object.keys(DEFAULT_DETAIL_TEMPLATES))`；
    - `ALERT_CODES = new Set([...Object.keys(DEFAULT_FIXED_MESSAGES), ...Object.keys(DEFAULT_DETAIL_TEMPLATES)])`；
    - `ALLOWED_MESSAGE_KEYS = new Set(ALERT_CODES)`；
    - `:663` 与 `:674` 的校验错误提示分别由 `[...ALERT_CODES].join(", ")` 与 `[...DETAIL_ALERT_CODES].join(", ")` 拼接生成。
  - 直接复用现有带详情告警的校验、脱敏与渲染路径；同步更新 `integrations/dalton-channel-gateway/test/ops-alerts.test.ts`（`:252-1399`）。

### 6.2 Everflow 侧 3 个发送方（已全仓核对，无其他发送方）

全仓执行 `git grep -n -E "alphaengine_(login_required|module_page_required|token_expiring)" scripts/ src/ integrations/ plugins/` 核对，除网关自身、测试与示例文件外，仅有以下 **3 个发送方**：

| 发送方 | 当前位置 | 切换后的 `detail`（原有文案与去重机制不变） |
|---|---|---|
| `scripts/dalton/research_runtime/scripts/alphaengine-mcp/desktop-watchdog.sh` | `:79-117` | `notify()` 改为通过现有 JSON 序列化方式发送 `{"code":"host_monitor_alert","detail":...}`；**冷却文件后缀使用独立的本地键**（如 `module_page_required` / `login_required`），确保两类告警互不压制（同步更新 `tests/unit/dalton/test_host_services_switch.py:100,219,220,273,290`，保留其「两类告警互不抑制」测试意图） |
| `scripts/dalton/research_runtime/scripts/alphaengine-mcp/server.mjs` | `:1298`（测试 `server.test.mjs:442`） | `code: "host_monitor_alert"`，`detail` 传原账号过期提醒文案；保留原有每日 marker 去重 |
| `scripts/dalton/research_runtime/extra_plugins/dalton-wechat-mp/sync.py` | `:424,440`（测试 `tests/unit/dalton/test_wechat_mp_store_and_sync.py:665,680,1780,2244`） | `code="host_monitor_alert"`，`detail` 传模块页提示与登录失效提示文案；保留原有 `emit_daily_ops_alert` 按日去重（注：`:428-436` 已通过 `_detail_alert_code()` 发详情告警，保持不动） |

- 同步更新 `scripts/dalton/ops/ops-alerts.json.example:11-13`（替换 3 个旧键为 `host_monitor_alert`）。
- **上线与回退约束**：网关与上述 3 个发送方在同一步切换上线；生产部署脚本先重启 `alphaengine-mcp` 再切网关，若网关切换失败被脚本自动回退导致新发送方被旧网关拒收，由 lead 整体回退到上一版主分支重新部署，不为此加新机制或兼容旧码。

---

## 7. 发布包与专有词扫描

### 7.1 白名单、测试剔除与扫描规则

- `scripts/standalone/package_release.sh`：
  - 将 `integrations/dalton-channel-gateway` 加入 `ALLOWLIST_OPTIONAL`（`:231-248`）；
  - 对照 `:320-325` 剔除 `web/e2e` 与 `web/**/__tests__`，当 `INCLUDE_CI -eq 0`（默认客户发布包）时增加 `rm -rf "${EXPORT_ROOT}/integrations/dalton-channel-gateway/test"`。
- `scripts/dalton/ops/check_core_release_package.py`：
  - 将 `integrations/dalton-channel-gateway/src` 加入 `EXPORT_MIGRATED_TARGETS`（`:81-94`），持续守门防回流；
  - **必改**：在 `CI_TEST_EXEMPT_PATH_PATTERNS`（`:114-126`）加入 `"integrations/dalton-channel-gateway/test/**"`（`--include-ci` 测试包中保留测试目录时，其内 13 处虚构 `discord:user:` / `discord:channel:` ID 会命中 `LEAK_REGEX_PATTERNS`，必须加此豁免）。
- `tests/standalone/test_check_framework.py`：
  - 更新 `:297,381`（当前断言发布包不得包含 `integrations/dalton-channel-gateway`）。
  - 注：`tests/standalone/checks/b1_dev_mode.py:76` 检查的是 **backend 镜像内**不得含网关目录，无需改动。

### 7.2 实跑扫描结果回顾（第 1 轮核实）

- `WHOLE_PACKAGE_FORBIDDEN_COMMERCIAL_TERMS`：**0 处**；
- `PROPRIETARY_SCAN_TERMS`：**48 处**（全部为 `alphaengine`：`src/ops-alerts.ts` 13 处 + `test/ops-alerts.test.ts` 35 处，按 §6 切换后生产源码降为 0）；
- `LEAK_REGEX_PATTERNS`：**13 处**（全部为 `test/` 下虚构 `discord_target_id`，默认包随 `test/` 剔除，`--include-ci` 由 `CI_TEST_EXEMPT_PATH_PATTERNS` 豁免）。

---

## 8. 健康检查、启动顺序、升级与恢复

### 8.1 容器 `healthcheck` 与依赖顺序

- `/health` 对所有请求（除 Discord History MCP）要求常量时间 `X-Service-Token` 校验（`server.ts:959-962`），`isGatewayReady()`（`:968-981`）在未停机、已持租且微信初始快照已应用后返回 `ready: true`。
- 容器 `healthcheck` 使用 Node 内置 `fetch`（与 `upgrade.sh:2021` 判定一致）：
  ```yaml
  healthcheck:
    test:
      - CMD
      - node
      - -e
      - 'const tok=(process.env.INTERNAL_SERVICE_TOKEN||"").trim(); if(!tok) process.exit(1); fetch("http://127.0.0.1:8962/health",{headers:{"X-Service-Token":tok}}).then(async r=>{if(!r.ok) process.exit(1); const d=await r.json(); process.exit(d&&d.ok===true&&d.ready===true?0:1);}).catch(()=>process.exit(1));'
    interval: 15s
    timeout: 5s
    retries: 6
    start_period: 30s
  ```
- 启动依赖：`postgres` / `redis` / `minio-init` / `migrate` → `backend (service_healthy)` → `channel-gateway (service_healthy)`。

### 8.2 `upgrade.sh` 与 `restore.sh` 改动点

| 脚本 | 现状（已核实） | 本次必改 |
|---|---|---|
| `scripts/standalone/upgrade.sh` | ① `CHANNEL_GATEWAY_IMAGE` / `PRE_GATEWAY_TAG` 未在 `:368-376` 声明（脚本启用 `set -u`）；② `CONFIG_SERVICES_LIST`（`:384`）在正常路径要到迁移前 `:2682-2683` 才赋值（`:1720` 仅在 `research-host` 分支内赋值），构建阶段 `:1764` 判断时还是空的；③ 构建阶段 `:1764-1769` 只建 `backend edge`，`:730-742` 与 `:1988-1996` 只有 `backend`/`edge`/`crawler`；④ `:524-535` 是手工回退提示文本；⑤ `:2686` 已先停 `channel-gateway`，`:2012-2022,2832-2834` 已有 `/health` 探测；⑥ 沿用现有通用回退边界 | ① 在 `:368-376` 与 `BACKEND_IMAGE` / `PRE_BACKEND_TAG` 并列声明 `CHANNEL_GATEWAY_IMAGE`、`CHANNEL_GATEWAY_REPO` 与 `PRE_GATEWAY_TAG=""`；② 替换发行文件、处理 `.env` 之后且构建 `:1764` 之前，用与 `:2683` 相同的写法（`compose_cmd config --services 2>/dev/null \|\| true`）取一次 `CONFIG_SERVICES_LIST`，后续步骤复用；③ `:1764-1769` 若含 `channel-gateway` 且未设 `--skip-build`，同步构建 `channel-gateway`（保留 `--skip-build`）；④ `:730-742` 与 `:1988-1996` 增加网关镜像备份/还原，`:524-535` 手工回退提示补网关 `docker tag` 行；⑤ `POST_UPGRADE_HEALTH_SERVICES` 通过后追加下方跨容器探测 |
| `scripts/standalone/restore.sh` | `:1988-1993` 仅在 `$ENV_FROM_BACKUP -eq 1 && $SKIP_EDGE_BUILD -eq 0` 时重建 `edge`；`:1656-1682` 已有可选 profile 探测范式（`transcription`）；Step 7 `:2252-2270` 已有 `backend` 限时等待循环（60 × 2s） | ① 在**写入数据前**（Step 3 预检之后、Step 4 开始写 MinIO/PG 之前），若目标 Compose 配置包含 `channel-gateway` 且镜像缺失或需随包构建，先完成 `compose_cmd build channel-gateway`；② 在 Step 7 `compose_cmd up -d`（`:2254`）后，若包含 `channel-gateway`，**把下方 Python 跨容器探测放进与 `backend`（`:2257-2269`）相同的限时等待循环**，以 `ok=true` 且 `ready=true` 为通过（不做单次探测） |

**跨容器探测命令**（使用后端 `/app/.venv/bin/python` 直接读容器环境变量，**令牌绝不出现在命令行参数里**，且用 `ProxyHandler({})` **绕过 `.env` 中可能配置的代理**）：

```bash
docker compose exec -T backend /app/.venv/bin/python -c '
import json, os, sys, urllib.request
tok = os.environ.get("INTERNAL_SERVICE_TOKEN", "").strip()
if not tok:
    sys.exit(1)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
req = urllib.request.Request(
    "http://channel-gateway:8962/health",
    headers={"X-Service-Token": tok},
)
with opener.open(req, timeout=5) as resp:
    data = json.loads(resp.read().decode("utf-8"))
sys.exit(0 if resp.status == 200 and data.get("ok") is True and data.get("ready") is True else 1)
'
```

---

## 9. 文档更新清单

所有用户可见文档采用正面说法，且不写具体模型名：

1. **`docs/dalton/dev-guide/STANDALONE-DEPLOY.md`**
   - 在 `§5` 新增可选消息网关小节（对齐 `§5.4` 语音转写结构）：说明 `.env` 只需填两项（`COMPOSE_PROFILES=channel-gateway` 与 `CHANNEL_GATEWAY_URL=http://channel-gateway:8962`）、按 §4.3 实际顺序在网页配三家渠道凭据并统一重启 `channel-gateway`、以及用 §8.2 的跨容器 `/health` 探测 + 测试通知 + 自动任务回执确认推送成功。
   - 更新 `:850`「核心安装不含渠道网关容器」的旧描述。
2. **`docs-site/src/content/docs/get-started/standalone-core.mdx`**
   - 在 `## 五、开源研究数据与可选扩展`（`:105`）补一段可选消息网关简介与开启入口。
3. **`docs-site/src/content/docs/get-started/admin-integrations.mdx`**
   - 将 `:111` 的 `### 7. 消息渠道机器人与通知投递（Everflow）` 拆出 `DALTON_DOC_ELSE` 核心版可见分支，按 §4.3 写清三家渠道首次配置顺序及 `docker compose ... restart channel-gateway` 生效方式（Everflow 的 `launchctl` 说明保留在 `DALTON_DOC:everflow` 内）。
4. **`integrations/dalton-channel-gateway/README.md`**
   - 更新 `:30-31` 已过期的 Vault 描述为 `DALTON_FEISHU_CREDENTIAL_SOURCE=deployment` + `deployment_settings`；
   - 补充容器部署说明（`--listen-all-interfaces`、`DALTON_BACKEND_URL=http://backend:8000`、健康检查）。

---

## 10. 对 Everflow 生产的影响

| 维度 | Everflow 生产现状 | 改动后行为 | 依据 |
|---|---|---|---|
| 托管方式 | macOS `launchd` `com.dalton.channel-gateway` | **不变**（不启用 Compose 容器） | `scripts/dalton/launchd/com.dalton.channel-gateway.plist.template:18-65` |
| 监听与绑定保护 | `GATEWAY_HOST=127.0.0.1`，不传 CLI 参数 | **不变**（环境变量无法切到 `0.0.0.0`） | `plist.template:26-40`、`config.ts:116-126,159-163` |
| 凭据来源 | `DALTON_FEISHU_CREDENTIAL_SOURCE=deployment` + `0600` 令牌文件 | **不变** | `plist.template:48-52`、`main.ts:224-265` |
| 能力默认值 | 4 个渠道能力默认开启 | **不变**（`capabilities.py` / `dalton.yaml` 零改动） | `src/dalton/capabilities.py:234-259` |
| 部署脚本 | `scripts/dalton/ops/prod/deploy_main.sh` | **不变**（零改动） | `scripts/dalton/ops/prod/deploy_main.sh:23-25,6534` |
| `/internal/ops-alerts` | 仅接受宿主机回环 IP；3 个发送方与网关同步切到 `host_monitor_alert` | 语义、文案与去重不变；**回退须网关与 3 个发送方一起回退** | `src/ops-alerts.ts:15,115,634`、§6.2 |
| `backend` 访问地址 | `get_dalton_channel_gateway_url()` 容器内回环重写为 `host.docker.internal:8962` | **不变** | `src/dalton/settings.py:2040-2055` |

---

## 11. 拆步与验收（4 步，每步 ≤ 10 个文件）

标注 **`[lead 沙箱外执行]`** 的命令需要 Docker / Compose / 实机打包。

### 第 1 步：镜像与容器监听参数

**改动文件（7 个）**：
1. `integrations/dalton-channel-gateway/Dockerfile`（新增）
2. `integrations/dalton-channel-gateway/.dockerignore`（新增）
3. `integrations/dalton-channel-gateway/package.json`（加 `"packageManager": "pnpm@12.6.0"`）
4. `integrations/dalton-channel-gateway/src/config.ts`（`host: "127.0.0.1" | "0.0.0.0"`，单点解析，保留 `GATEWAY_HOST === "127.0.0.1"`）
5. `integrations/dalton-channel-gateway/src/main.ts`（解析 CLI `--listen-all-interfaces`）
6. `integrations/dalton-channel-gateway/src/server.ts`（放宽校验至 `"127.0.0.1" | "0.0.0.0"`，实际绑定 `config.host`）
7. `integrations/dalton-channel-gateway/test/protocol-contract.test.ts`（保留原 `GATEWAY_HOST` 用例，新增 `--listen-all-interfaces` 实际监听地址用例）

**验收命令**：
- 沙箱内：`cd integrations/dalton-channel-gateway && pnpm typecheck && pnpm test test/protocol-contract.test.ts && pnpm build`
- **`[lead 沙箱外执行]`**：
  - `docker build -t dalton-core-channel-gateway:local integrations/dalton-channel-gateway`
  - `docker run --rm --entrypoint id dalton-core-channel-gateway:local`（确认 `uid=1000(node)`）
  - `docker run --rm --entrypoint ls dalton-core-channel-gateway:local -la /app`（确认无 `src/`、`test/`）
  - `docker run --rm --entrypoint node dalton-core-channel-gateway:local -e 'import("/app/dist/index.mjs")'`（确认 `external` 依赖 `@larksuiteoapi/node-sdk` 与 `undici` 可正常解析）

### 第 2 步：告警码切换（网关 + Everflow 3 个发送方，同步上线）

**改动文件（9 个）**：
1. `integrations/dalton-channel-gateway/src/ops-alerts.ts`（只在 `DEFAULT_DETAIL_TEMPLATES` 声明 `host_monitor_alert`，其余集合与提示派生）
2. `integrations/dalton-channel-gateway/test/ops-alerts.test.ts`
3. `scripts/dalton/research_runtime/scripts/alphaengine-mcp/desktop-watchdog.sh`（`:79-117`，改发 `{"code":"host_monitor_alert","detail":...}`，独立本地冷却键）
4. `scripts/dalton/research_runtime/scripts/alphaengine-mcp/server.mjs`（`:1298`）
5. `scripts/dalton/research_runtime/scripts/alphaengine-mcp/server.test.mjs`（`:442`）
6. `scripts/dalton/research_runtime/extra_plugins/dalton-wechat-mp/sync.py`（`:424,440`）
7. `scripts/dalton/ops/ops-alerts.json.example`（`:11-13`）
8. `tests/unit/dalton/test_host_services_switch.py`（`:100,219,220,273,290`，保留两类告警互不抑制测试意图）
9. `tests/unit/dalton/test_wechat_mp_store_and_sync.py`（`:665,680,1780,2244`）

**验收命令**：
- 沙箱内：
  - `cd integrations/dalton-channel-gateway && pnpm typecheck && pnpm test test/ops-alerts.test.ts`
  - `node --test scripts/dalton/research_runtime/scripts/alphaengine-mcp/server.test.mjs`
  - `bash -n scripts/dalton/research_runtime/scripts/alphaengine-mcp/desktop-watchdog.sh`
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/unit/dalton/test_host_services_switch.py tests/unit/dalton/test_wechat_mp_store_and_sync.py`
  - `.venv/bin/ruff check --select F821,F841,F811,F401 scripts/dalton/research_runtime/extra_plugins/dalton-wechat-mp/sync.py`
  - `git grep -n -E "alphaengine_(login_required|module_page_required|token_expiring)" scripts/ src/ integrations/ plugins/`（确认 0 命中）

### 第 3 步：核心发布包

**改动文件（3 个）**：
1. `scripts/standalone/package_release.sh`（加入 `ALLOWLIST_OPTIONAL`，非 `--include-ci` 时剔除 `integrations/dalton-channel-gateway/test`）
2. `scripts/dalton/ops/check_core_release_package.py`（`EXPORT_MIGRATED_TARGETS` 加 `integrations/dalton-channel-gateway/src`；`CI_TEST_EXEMPT_PATH_PATTERNS` 必加 `"integrations/dalton-channel-gateway/test/**"`）
3. `tests/standalone/test_check_framework.py`（更新 `:297,381`）

**验收命令**：
- 沙箱内：
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/standalone/test_check_framework.py`
  - `./scripts/dalton/check_hooks.sh --strict --audit 2>&1 | grep -c UNHOOKED_EDIT`（不高于主分支基线）
- **`[lead 沙箱外执行]`**：
  - 默认客户包 + tarball 检查：`bash scripts/standalone/package_release.sh --ref HEAD --output /tmp/dalton-core-dist --tar /tmp/dalton-core.tar.gz --report /tmp/scan.txt`（确认 `status: PASS`、无 `test/`）
  - CI 包 + tarball 检查：`bash scripts/standalone/package_release.sh --ref HEAD --include-ci --tar /tmp/dalton-core-ci.tar.gz --report /tmp/scan-ci.txt`（确认 `status: PASS`、`CI_TEST_EXEMPT_PATH_PATTERNS` 生效）
  - 从实际客户发布包构建网关镜像：`docker build -t dalton-core-channel-gateway:pkg-check /tmp/dalton-core-dist/integrations/dalton-channel-gateway`（验证构建上下文完整）

### 第 4 步：Compose 配置组、升级 / 恢复、安装指南和帮助页

**数据目录**：网关把飞书文档登记写在 `/var/dalton/feishu_doc_registry.json`（`src/feishu-openapi/doc-registry.ts` 按工作目录推出；补授权要读它）。镜像第 1 步已建好该目录并交给 `node` 用户；Compose 给 `channel-gateway` 挂一个命名卷到 `/var/dalton`，让登记跨容器重建保留，备份与恢复按现有命名卷的做法带上。

**改动文件（8 个）**：
1. `docker-compose.core.yml`
2. `.env.core.example`
3. `scripts/standalone/upgrade.sh`（`:368-376` 声明 `CHANNEL_GATEWAY_IMAGE`/`PRE_GATEWAY_TAG`、`:1764` 构建前先取 `CONFIG_SERVICES_LIST` 并构建网关、`:730-742` 备份、`:1988-1996` 还原、`:524-535` 手工回退提示、绕过代理的跨容器 `/health` 探测）
4. `scripts/standalone/restore.sh`（写入数据前准备网关镜像、Step 7 将绕过代理的跨容器 `/health` 探测放进限时等待循环）
5. `docs/dalton/dev-guide/STANDALONE-DEPLOY.md`
6. `docs-site/src/content/docs/get-started/standalone-core.mdx`
7. `docs-site/src/content/docs/get-started/admin-integrations.mdx`
8. `integrations/dalton-channel-gateway/README.md`

**验收命令**：
- 沙箱内：
  - `bash -n scripts/standalone/upgrade.sh scripts/standalone/restore.sh`
  - `.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 tests/unit/dalton/test_core_capabilities_gate.py tests/unit/dalton/test_standalone_upgrade.py`
  - `./scripts/dalton/check_hooks.sh --strict --audit 2>&1 | grep -c UNHOOKED_EDIT`（不高于主分支基线）
- **`[lead 沙箱外执行]`**：
  - `docker compose -f docker-compose.yml -f docker-compose.core.yml config --services`（确认默认**不含** `channel-gateway`）
  - `docker compose -f docker-compose.yml -f docker-compose.core.yml --profile channel-gateway config --services`（确认含 `channel-gateway` 且无 `ports:` 映射）
  - 拉起后执行 §8.2 跨容器 Python 探测确认 `{"ok":true,"ready":true}`，按 §4.3 顺序实测三家渠道配置与自动任务推送，并演练 `upgrade.sh` / `restore.sh`。

---

## 12. 不做的事

以下事项本次刻意不纳入，保持最小改动：

1. **不做多副本网关 / 水平扩容**：核心部署固定单副本，单活依赖现有 `dalton_channel_gateway_lease` 单行租约。
2. **不放开 `/internal/ops-alerts` 的非回环访问**：继续保留 `LOOPBACK` 校验。
3. **不在核心安装中默认开启或预启动网关**：`.env.core.example` 中 `COMPOSE_PROFILES` 与 `CHANNEL_GATEWAY_URL` 两项均保持默认注释（Compose 配置组控制容器启动，`CHANNEL_GATEWAY_URL` 供现有 `capabilities.py:394-396` 能力解析使用）。
4. **不加 `init.sh` 参数**：不新增 `--with-channel-gateway`，与现有可选 `transcription` 一致。
5. **不只给网关传部分配置**：`channel-gateway` 与其他容器一样使用 `env_file: .env`，`environment:` 仅锁 `DALTON_BACKEND_URL`、`DALTON_FEISHU_CREDENTIAL_SOURCE`、`GATEWAY_PORT`。
6. **不加新的网络隔离/防火墙措施**：Docker 宿主机进程与 `core_internal` 同网容器显式纳入信任边界，依靠 `X-Service-Token`（与 Discord 历史 MCP 独立 Bearer）鉴权。
7. **不做配置文件声明自定义告警码**：统一用 `host_monitor_alert` 一个通用带详情告警码。
8. **不改动 Everflow 生产部署脚本与 `launchd` 模板**：`scripts/dalton/ops/prod/deploy_main.sh` 与 `com.dalton.channel-gateway.plist.template` 保持原样。
9. **不把 `8962` 暴露到宿主机端口或 Caddy 反代**。
10. **不新建第二套渠道凭据设置页、不回退到旧个人 Vault、不做运行期热更新凭据**。
11. **不新增 `d049` 专用回退条件**（沿用现有通用回退边界），也不顺手改 `store.py` 中 `DALTON_CAP_CHANNEL_WEIXIN` 缺父能力预校验的既有小差异。
