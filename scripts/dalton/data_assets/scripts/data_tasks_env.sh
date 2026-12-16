# shellcheck shell=bash
# 共用的数据任务 config/data_tasks.env 读取与工作区定位函数库（仅定义函数，由同目录脚本 source）。
#
# 两段式查找顺序（唯一说明处）：
#   1. 引导配置：BOOT_CFG="${DALTON_DATA_TASKS_CONFIG:-$PWD/config/data_tasks.env}"
#   2. 工作区 WORKSPACE：环境变量 DALTON_DATA_TASK_WORKSPACE -> DALTON_WORKSPACE
#      -> OPENCLAW_WORKSPACE -> WORKDIR -> 引导配置里的 DALTON_DATA_TASK_WORKSPACE
#      -> DALTON_WORKSPACE -> $PWD
#   3. 正式配置：CFG_FILE="${DALTON_DATA_TASKS_CONFIG:-$WORKSPACE/config/data_tasks.env}"
#
# 解析语义（与同目录 data_tasks_env.py 对齐）：忽略空行与 `#` 注释，支持可选 `export `
# 前缀，去除键/值首尾空白与成对单/双引号；重复键取最后一次出现。

_read_cfg_key() {
  local key="$1" file="$2" line lhs val last_val="" found=0
  [[ -f "$file" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    if [[ "$line" == export\ * ]]; then
      line="${line#export }"
      line="${line#"${line%%[![:space:]]*}"}"
    fi
    [[ "$line" == *=* ]] || continue
    lhs="${line%%=*}"
    lhs="${lhs%"${lhs##*[![:space:]]}"}"
    if [[ "$lhs" == "$key" ]]; then
      val="${line#*=}"
      val="${val#"${val%%[![:space:]]*}"}"
      val="${val%"${val##*[![:space:]]}"}"
      if [[ ${#val} -ge 2 ]]; then
        if [[ "${val:0:1}" == '"' && "${val: -1}" == '"' ]]; then
          val="${val:1:${#val}-2}"
        elif [[ "${val:0:1}" == "'" && "${val: -1}" == "'" ]]; then
          val="${val:1:${#val}-2}"
        fi
      fi
      last_val="$val"
      found=1
    fi
  done < "$file"
  if [[ "$found" -eq 1 ]]; then
    printf '%s' "$last_val"
  fi
  return 0
}

_read_first_cfg_key() {
  local file="$1"
  shift
  local k val
  for k in "$@"; do
    val="$(_read_cfg_key "$k" "$file")"
    if [[ -n "$val" ]]; then
      printf '%s' "$val"
      return 0
    fi
  done
  return 0
}

resolve_data_task_env() {
  local runtime_pwd="${PWD}"
  local boot_cfg="${DALTON_DATA_TASKS_CONFIG:-$runtime_pwd/config/data_tasks.env}"
  WORKSPACE="${DALTON_DATA_TASK_WORKSPACE:-${DALTON_WORKSPACE:-${OPENCLAW_WORKSPACE:-${WORKDIR:-}}}}"
  if [[ -z "$WORKSPACE" ]]; then
    WORKSPACE="$(_read_first_cfg_key "$boot_cfg" "DALTON_DATA_TASK_WORKSPACE" "DALTON_WORKSPACE")"
  fi
  if [[ -z "$WORKSPACE" ]]; then
    WORKSPACE="$runtime_pwd"
  fi
  # shellcheck disable=SC2034
  CFG_FILE="${DALTON_DATA_TASKS_CONFIG:-$WORKSPACE/config/data_tasks.env}"
}
