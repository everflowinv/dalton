# 新电脑恢复（Everflow 生产）

本页回答一个问题：生产电脑或外置磁盘坏了，怎样在新的设备上把 Dalton 恢复起来。逐项的解密、灌库、核对命令写在 [OPERATIONS.md 第 4 节](../../../../docs/dalton/OPERATIONS.md#4-备份与恢复)，本页给出判断和顺序。

## 1. 先看坏的是哪一个

| 情况 | 数据损失 | 做法 |
|---|---|---|
| 只有电脑坏，外置盘完好 | 数据库、对象文件、沙箱无损失（都在外置盘的 Colima 磁盘里）；`var/dalton`（定时任务数据、转写文件、监控状态）在内置盘，回到最近一个周日 | 第 3 节装好新电脑，接上原来的外置盘；第 4 节只做 `var/dalton` 和转写归档 |
| 只有外置盘坏，电脑完好 | 回到最近一次异地备份，最多约 7 天 | 换新盘，从第 4 节开始 |
| 两个都坏 | 同上；配置最多少 6 小时的改动 | 第 3、4、5 节依次做 |

备份放在两处：配置和密钥每 6 小时加密推到私有 Git 仓库；数据库、对象文件、`var/dalton`、Redis 和沙箱工作区每周日加密上传到 Google Drive 的 `DaltonBackup/`。

## 2. 手边要有的东西

- `backup.key`：另外保存的那一份。两处备份都用它解密，没有它备份打不开。
- GitHub 账号（代码仓库和配置备份仓库的读权限）、备份所在的 Google 账号、Tailscale 管理员账号。
- 一块容量充足的外置盘（按现有数据与恢复临时空间选择），卷名设为 `EveSSD`；新电脑用 Apple 芯片的 Mac，用户名沿用 `everflow`（服务配置里写的是这个用户的绝对路径）。

## 3. 装好新电脑

1. 安装 Homebrew，再装工具：
   ```bash
   brew install colima docker docker-compose rclone uv node@24 tailscale ffmpeg poppler pandoc tesseract tesseract-lang gh
   brew link --overwrite node@24 && npm install -g pnpm
   ```
2. 登录：`gh auth login`；`rclone config` 建立名为 `gdrive` 的 Google Drive 连接（步骤见 [README](README.md)）。
3. 取回代码和配置：
   ```bash
   mkdir -p ~/Projects ~/Backups ~/.config/dalton
   git clone <Dalton 代码仓库> ~/Projects/dalton-langalpha
   git clone <配置备份仓库> ~/Backups/dalton-config-repo
   # 把另存的 backup.key 放到 ~/.config/dalton/backup.key
   chmod 600 ~/.config/dalton/backup.key
   ```
4. 解密配置并放回原位（OPERATIONS 第 4 节「密钥与配置备份」）：`prod_overrides/` 放到代码目录，`dot_config_dalton/` 放到 `~/.config/dalton/`，`launch_agents/` 放到 `~/Library/LaunchAgents/`，`colima/` 里的配置放到外置盘 `/Volumes/EveSSD/Dalton/colima`。服务此时先不加载。
5. 在代码目录安装 Python 环境：`uv sync --frozen`。
6. 启动 Colima。数据目录在外置盘，先建好软链接：
   ```bash
   ln -s /Volumes/EveSSD/Dalton/colima ~/.colima
   mkdir -p ~/.local/bin
   cp ~/Backups/dalton-config-repo/backup_scripts/colima_launch.sh ~/.local/bin/dalton-colima-launch.sh
   colima start
   ```
   原外置盘还在时，启动后 `docker volume ls` 能看到原来的数据卷，只需再恢复 `var/dalton`，然后到第 5 节。

## 4. 恢复数据

按 OPERATIONS 第 4 节「按顺序恢复各备份项」执行，顺序是：

1. 读 `DaltonBackup/db/` 里日期最新一天的 `LATEST.json`，按清单下载、校验、解密。它同时指明配套的是哪一周的 `weekly/` 目录。
2. 数据库：只启动 Postgres，灌入导出文件，升级三条迁移链，再运行个人连接重置脚本。
3. 对象文件：周备份加增量，按当天清单写回 MinIO。
4. Redis、`var/dalton`、转写归档。外置盘完好时从这里取 `var/dalton` 和转写归档即可。
5. 运行两条核对命令，都以 0 退出后再继续。

## 5. 启动并接回入口

1. 构建镜像并启动：`docker_build_backend.sh` 构建后端，`docker build --build-arg INSTALL_AGENT_BROWSER=0 -f Dockerfile.sandbox -t langalpha-sandbox:latest .` 构建沙箱（浏览器保持关闭时必须显式传此参数），前端按 OPERATIONS 第 1 节构建，然后启动全部容器。
2. 按需恢复沙箱文件（OPERATIONS 第 4 节第 9 步）：外置盘损坏时，先让应用为需要还原的工作区重建电脑容器，再把 `gdrive:DaltonBackup/weekly/<baseline_dir>/sandbox-<容器名>-<YYYY-MM-DD>-<运行编号>.tar.gz.enc` 解密后在无写入时 `docker cp` 解压进去（已有容器时可直接还原；周备份 `data_backup.sh` 会跳过超过 `DALTON_SANDBOX_MAX_SIZE_GB`，默认 `5` GiB 的容器）。
3. 加载 `com.dalton.*` 后台服务；`com.dalton.backend-watchdog` 等第 7 节核查全部通过后再加载。
4. 接回公网入口。主站地址跟着 Tailscale 的机器名走：先在 Tailscale 管理后台移除旧机器，给新机器起同样的名字，再按 [PUBLIC-DEPLOY.md](../../../../docs/dalton/dev-guide/PUBLIC-DEPLOY.md) 第 5 节开启 `8443` 入口。应用预览由边缘服务器转到本机的 Tailscale 地址，新机器地址变了就改边缘服务器上的转发目标。
5. 把新机器的 SSH 公钥加到远程 Mac、云端测试机和彭博 Windows 机，彭博数据任务要用。

## 6. 需要重新登录的

- 个人连接（Google、飞书个人邮箱和日历）：恢复脚本会清空旧令牌，每位成员在网页里重新连接一次。
- 本机桌面应用：AlphaEngine、飞书。
- 微信渠道：在网页里查看状态，失效的重新扫码。
- 开发工具：`claude`、`codex`、`agy` 各登录一次。

## 7. 确认恢复完成

- OPERATIONS 第 4 节「恢复后核查」全部通过，`check_public_edge.sh` 通过。
- 用浏览器登录，打开一条旧对话和一个旧文件，再发一条新消息并得到回答。
- 手动运行一次 `dalton_config_git_backup.sh` 和 `db_offsite.sh`，确认新机器的备份也在工作。
