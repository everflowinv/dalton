# 客户端设计：Mac、Windows、iPhone、安卓

四端共用同一套服务器网页：客户端只带一层窗口外壳和断网恢复页，业务界面从服务器实时加载，更新网页后各端立即生效。同一套代码产出两种版本：**Everflow 版**固定连接 Everflow 服务器；**核心版（Core）**首次打开时由用户填写自己的服务器地址。

## 一、各端形态

| 平台 | 实现 | 首版能力 |
|---|---|---|
| Mac（Apple 芯片、Intel） | 上游 `desktop/`（Electron） | 顶栏拖拽、菜单栏面板、全局快捷键、任务通知与未读角标、拖放上传、导出 PDF、断网恢复页、新版提醒 |
| Windows（x64） | 上游 `desktop/`，装进当前用户目录 | 同上（系统托盘代替菜单栏），后台下载更新并在退出或重启时完成 |
| iPhone | Safari「添加到主屏幕」的网页应用，加网页推送（iOS 16.4 起） | 独立图标、全屏显示、安全区与主题色、系统分享、锁屏提醒点开直达对话 |
| 安卓 | `mobile/android/`，Kotlin 外壳加系统 WebView | 直接装 APK、拍照与文件上传、下载转系统分享、返回手势逐层关闭、应用内校验并覆盖升级 |

智能体在服务器上运行。客户端构建时关闭上游桌面版的本机控制助手、访达扩展、本机浏览器和内置后端。安卓的离线提醒由飞书、微信渠道承担。

## 二、一套代码、两种版本

- 品牌与连接参数在 `config/dalton/clients/<profile>.json`，图标在同目录 `assets/<profile>/`，字段说明见该目录 `README.md`。`CLIENT_*` 环境变量可以覆盖。Everflow 的服务器地址只在构建机上通过环境变量传入，仓库里的 `everflow.json` 只标明此项必填。
- 桌面：`desktop/scripts/dalton-build.mjs` 生成构建配置，`desktop/src/daltonProfile.js` 供外壳读取；上游桌面文件里只留带 `DALTON-HOOK(native-clients)` 标记的短调用。安卓构建直接读同一份 JSON。
- 网页形态判断用 `web/src/config/brand.ts`，后端用 `src.dalton.profile` 和 `src.dalton.capabilities`。

## 三、登录与服务器地址

- 各端直接使用网页登录页，会话保存在外壳的 Cookie 里。安卓在登录后立即把 Cookie 写盘。
- 邮件重置密码等链接经 `<scheme>://callback` 回到客户端。
- 核心版支持公网 HTTPS、设备已信任的企业根证书和内网 `http://`。使用内网 `http://` 时，在服务器 `.env` 设置 `DALTON_AUTH_COOKIE_SECURE=false`。

## 四、iPhone 主屏幕与网页推送

- 构建网页时，`web/src/lib/dalton/brandIndexHtml.ts` 按版本产出应用清单、图标和主题色。
- `web/public/sw.js` 只处理推送、点击通知和订阅变化，页面与静态资源照旧由浏览器直接加载。点击通知时，已打开该对话的窗口会被聚焦，其他情况打开新窗口。
- 开关在「设置 → 通用与外观 → 通知」，每台设备单独开启。iPhone 上尚未添加到主屏幕时显示三步引导。桌面客户端使用系统通知，设置页隐藏此开关。
- 浏览器在一台设备上只有一份订阅，它始终属于当前登录的账号：退出、会话失效、切换账号时撤销；登录时，开启过推送的账号重新绑定，其他账号登录则撤销遗留订阅（`web/src/lib/dalton/webPushSession.ts`、`webPush.ts`）。退出最多为此等待 2 秒。
- 后端在 `src/dalton/web_push/`，借用上游的发件箱：对话结束和定时唤醒各多排一条 `dalton_web_push` 任务，通知内容与上游手机推送相同（`settle_news`）。发送前核对账号状态和订阅归属；每送达一份立即记账，重试时跳过；推送服务返回 404 或 410 时删除订阅。每个账号保留最新 10 份。
- 订阅地址只接受苹果、Google、Mozilla、微软四家推送服务的 HTTPS 域名。
- 服务器的推送身份密钥（VAPID）首次使用时生成，加密存入 `deployment_settings`，之后保持不变。

## 五、安装与更新

| 平台 | 首次安装 | 更新 |
|---|---|---|
| Mac | 打开 `.dmg` 拖入「应用程序」，再到「系统设置 → 隐私与安全性 → 仍要打开」放行 | 客户端查 `latest-mac.yml`，有新版时提示并打开下载页，手动覆盖安装 |
| Windows | 运行 `.exe`，SmartScreen 提示时点「更多信息 → 仍要运行」 | 客户端查 `latest.yml`，校验 `sha512` 后静默升级 |
| iPhone | Safari 分享 →「添加到主屏幕」 | 打开即最新 |
| 安卓 | 下载 APK，允许浏览器安装应用 | 客户端查 `latest-android.json`，校验 SHA-256 后调系统安装器 |

Mac 用本机免费签名（ad-hoc），Windows 安装包未签名。开启了「智能应用控制」的 Windows 11 电脑会拦截未签名程序，需由电脑使用者决定是否关闭该功能。

## 六、构建与发布

| | Everflow 版 | 核心版 |
|---|---|---|
| 构建 | Mac mini：`scripts/dalton/clients/build_desktop.sh`、`build_android.sh` | GitHub Actions：`.github/workflows/dalton-clients-release.yml` |
| 安卓签名 | 本机 `scripts/dalton/clients/sign_android.sh`，密钥存放在仓库外并另有备份 | 密钥存 GitHub Secret，编译完成后才写入构建机 |
| 发布 | `scripts/dalton/ops/prod/publish_downloads.sh` 写入 `var/dalton/downloads/`，由网关以 `/downloads/` 提供，`/download` 页面展示 | 每版一个 GitHub Release（`client-core-v<版本>`），另有固定入口 `client-core-latest` 供客户端查更新 |

发布顺序固定为先安装包、后清单，清单里出现的文件都已就位。同名文件内容不同时拒绝发布，改用新版本号。旧版本安装包保留。

核心版部署可用 `VITE_DOWNLOAD_URL` 指定页面上的客户端下载地址。

## 七、以后扩展

- 购置苹果开发者账号和 Windows 代码签名证书后，可开启 Mac 自动更新并去掉首次安装提示。签名身份会随之改变，已安装的 Mac 用户需手动覆盖安装一次。
- 按需增加 Windows ARM64 安装包、安卓后台实时提醒。
- 上线后用真机确认：Windows 连续升级两版、大陆网络下 iPhone 锁屏收到推送、国产安卓机的登录保持与文件分享。
