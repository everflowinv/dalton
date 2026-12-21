# Dalton 通用运维脚本（`scripts/dalton/ops/`）

本目录存放 Everflow 生产与独立核心安装共用的运维工具与发布校验脚本。Everflow 生产专用脚本（异地备份、宿主机服务切换、launchd 模板、数据任务探针、用量采集、模型可用性监控等）见 [`prod/README.md`](./prod/README.md)。

| 文件 | 用途 |
|---|---|
| `check_core_release_package.py` | 独立核心发行包的包外校验门禁，读取 `scripts/standalone/release_exclusions.py` 中的剔除清单与泄漏扫描规则（由 `scripts/standalone/package_release.sh` 调用） |
| `ops-alerts.json.example` | `dalton-channel-gateway` 告警配置模板（`targets` 与 `messages`） |
| `merge_duplicate_company_workspace.py` | 历史重复公司工作区合并工具（默认只读 dry-run，显式传 `--apply` 执行合并与归档） |
| `privatize_shared_thread_objects.py` | 公开分享脱敏方案 A（私有桶）运维工具：预热共享线程原始 `turn_slices`（`--warm-shared-slices`）与校验桶私有策略（`--verify`） |
| `probe_workspace_dedup.py` | 基于 LLM 的公司工作区去重只读探针（同时兼容团队模式与独立单用户模式） |
| `switch_model_refs.py` | 批量切换数据库中的系统模型引用（默认只读计划模式，显式传 `--apply` 写入并留存归档） |

完整系统运维拓扑、恢复流程与故障处置见 [OPERATIONS.md](../../../docs/dalton/OPERATIONS.md)。
