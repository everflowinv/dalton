#!/usr/bin/env bash
# Shared allowlisted python-dotenv loader for scripts/dalton/ops/prod/*.sh.
# Compatible with macOS Bash 3.2 under `set -euo pipefail`.
# Never `source`s the target .env file and never installs or clears caller traps.

# Keys the shared bucket resolver (storage_config.resolve -> consistent_backup.resolve_runtime_bucket_specs)
# reads from the environment. Every backup entry point builds its own allowlist from this one.
DALTON_STORAGE_DOTENV_KEYS=(
    STORAGE_PROVIDER
    STORAGE_ENDPOINT_URL
    STORAGE_BUCKET_NAME
    STORAGE_ACCESS_KEY_ID
    STORAGE_SECRET_ACCESS_KEY
    STORAGE_REGION
    STORAGE_ADDRESSING_STYLE
    STORAGE_KEY_PREFIX
    DALTON_HOST_STORAGE_ENDPOINT_URL
    S3_ENDPOINT_URL
    S3_BUCKET_NAME
    S3_ACCESS_KEY_ID
    S3_SECRET_ACCESS_KEY
    S3_REGION
    AWS_ACCESS_KEY_ID
    AWS_SECRET_ACCESS_KEY
    AWS_SESSION_TOKEN
    AWS_DEFAULT_REGION
    AWS_REGION
    OSS_BUCKET_NAME
    MINIO_ROOT_USER
    MINIO_ROOT_PASSWORD
    DALTON_ASR_STORAGE_ENDPOINT_URL
    DALTON_ASR_STORAGE_BUCKET_NAME
    DALTON_ASR_STORAGE_ACCESS_KEY_ID
    DALTON_ASR_STORAGE_SECRET_ACCESS_KEY
    DALTON_ASR_STORAGE_REGION
    DALTON_ASR_STORAGE_ADDRESSING_STYLE
    DALTON_ASR_STORAGE_KEY_PREFIX
    DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL
    DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME
    DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID
    DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY
    DALTON_CHAT_UPLOAD_STORAGE_REGION
    DALTON_CHAT_UPLOAD_STORAGE_ADDRESSING_STYLE
    DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX
    APP_ENV
    DALTON_PROFILE
    LANGALPHA_CONFIG_FILE
)

DOTENV_LOAD_ERROR=""

load_dotenv_allowlist() {
    # Usage: load_dotenv_allowlist <py_bin> <backup_lib> <env_file> [allow_key...]
    # On success: exports allowlisted keys into the current shell and returns 0.
    # On error: sets DOTENV_LOAD_ERROR (single-line, no raw secret values) and returns non-zero.
    local py_bin="$1"
    local backup_lib="$2"
    local env_file="$3"
    shift 3

    DOTENV_LOAD_ERROR=""

    local -a key_args=()
    local k
    for k in "$@"; do
        if [[ -n "${k}" ]]; then
            key_args+=(--allow-key "${k}")
        fi
    done

    local err_tmp
    err_tmp="$(mktemp "${TMPDIR:-/tmp}/dalton-dotenv-err.XXXXXX")"
    local env_exports=""
    local env_rc=0
    if env_exports="$("${py_bin}" "${backup_lib}" export-dotenv \
        --env-file "${env_file}" \
        ${key_args[@]+"${key_args[@]}"} 2>"${err_tmp}")"; then
        env_rc=0
    else
        env_rc=$?
    fi

    if [[ "${env_rc}" -ne 0 ]]; then
        local err_line=""
        err_line="$(tr '\n' ' ' < "${err_tmp}" 2>/dev/null | sed -e 's/[[:space:]]*$//' || true)"
        rm -f "${err_tmp}" 2>/dev/null || true
        DOTENV_LOAD_ERROR="${err_line:-export-dotenv exited ${env_rc}}"
        return "${env_rc}"
    fi
    rm -f "${err_tmp}" 2>/dev/null || true

    if [[ -n "${env_exports}" ]]; then
        eval "${env_exports}" || return $?
    fi
    return 0
}
