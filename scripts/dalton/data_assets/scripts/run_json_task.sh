#!/usr/bin/env bash
# 跑一条输出 JSON 的采集命令，把 `ok:false` 也算作失败。
#
# 用途：那几个原来靠 agentTurn「跑脚本 + 发飞书」的 cron，现在只保留采集这一半，payload 改成
# command。command 的成败只看退出码，而这些 skill 的 CLI 在部分失败路径上仍然退出 0、只把
# ok:false 写进 JSON——直接换成 command 会得到一个天天报 ok 的哑巴 cron，正是 BBG 那次
# 三天没人发现的同一个坑。所以这里额外校验最后一行 JSON 的 ok 字段。
#
# 用法: bash scripts/run_json_task.sh <命令...>
# 退出码: 0 = 命令退出 0 且 JSON 没说 ok:false；1 = 其余情况。stdout 原样透传。
#
# 配置项（工作区与配置文件查找顺序见同目录 data_tasks_env.sh）：
#   DALTON_DATA_TASK_WORKSPACE  数据任务工作目录
set -uo pipefail

# shellcheck source=data_tasks_env.sh
source "$(dirname "${BASH_SOURCE[0]}")/data_tasks_env.sh"
resolve_data_task_env

cd "$WORKSPACE" || exit 1

out="$("$@" 2>&1)"
code=$?
printf '%s\n' "$out"
if [ "$code" -ne 0 ]; then
  echo "run_json_task: 命令退出码 $code — $*" >&2
  exit 1
fi

printf '%s' "$out" | python3 -c '
import json, sys
# 只看最后一行合法 JSON：脚本前面可能打了进度或 warning，那些不是结果。
last = None
for line in sys.stdin.read().splitlines():
    line = line.strip()
    if not line.startswith("{"):
        continue
    try:
        last = json.loads(line)
    except Exception:
        continue
if last is None:
    # 没有 JSON 输出不算失败：有些采集脚本本来就只打人类可读文本，退出码已经判过了。
    raise SystemExit(0)
if last.get("ok") is False:
    print("run_json_task: JSON 返回 ok:false — %s" % (last.get("error") or last.get("hint") or ""), file=sys.stderr)
    raise SystemExit(1)
raise SystemExit(0)
'
