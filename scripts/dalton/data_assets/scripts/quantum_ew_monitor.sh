#!/bin/bash
# quantum-ew-monitor: Calculate EW index gain from recent low and send daily alert
# Called by cron or heartbeat
#
# 配置项（工作区与配置文件查找顺序见同目录 data_tasks_env.sh）：
#   DALTON_DATA_TASK_WORKSPACE  数据任务工作目录

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=data_tasks_env.sh
source "$(dirname "${BASH_SOURCE[0]}")/data_tasks_env.sh"
resolve_data_task_env

SCRIPT="$WORKSPACE/scripts/quantum_ew_daily_v4.py"
if [[ ! -f "$SCRIPT" && -f "${SCRIPT_DIR}/quantum_ew_daily_v4.py" ]]; then
  SCRIPT="${SCRIPT_DIR}/quantum_ew_daily_v4.py"
fi

# Run the calculation script
python3 "$SCRIPT" 2>&1
