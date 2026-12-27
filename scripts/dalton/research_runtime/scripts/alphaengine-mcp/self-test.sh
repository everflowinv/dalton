#!/usr/bin/env bash
set -euo pipefail

SERVICE_URL="${ALPHAENGINE_MCP_URL:-http://127.0.0.1:8950}"
SERVICE_URL="${SERVICE_URL%/}"
WITH_API="${1:-}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

resolve_mcp_token() {
  local target_url="$1"
  python3 - "$RUNTIME_DIR" "$target_url" <<'PY'
import sys
runtime_dir, target_url = sys.argv[1], sys.argv[2]
sys.path.insert(0, runtime_dir)
from legacy_shared_loader import get_legacy_shared
sys.stdout.write(get_legacy_shared().resolve_alphaengine_mcp_token(target_url))
PY
}

mcp_rpc() {
  local payload="$1"
  local mcp_url="${SERVICE_URL}/mcp"
  local token="" rc=0 _xtrace_was_on=0
  case "$-" in
    *x*) _xtrace_was_on=1; set +x ;;
  esac
  token="$(resolve_mcp_token "$mcp_url" 2>/dev/null || true)"
  if [[ -n "$token" ]]; then
    printf 'Authorization: Bearer %s\n' "$token" | \
      curl -fsS --noproxy '*' -H 'Content-Type: application/json' -H 'Accept: application/json' \
        -H @- -X POST --data "$payload" "$mcp_url" || rc=$?
  else
    curl -fsS --noproxy '*' -H 'Content-Type: application/json' -H 'Accept: application/json' \
      -X POST --data "$payload" "$mcp_url" || rc=$?
  fi
  token=""
  if [[ "$_xtrace_was_on" == "1" ]]; then set -x; fi
  return "$rc"
}

health="$(curl -fsS --noproxy '*' "$SERVICE_URL/health")"
jq -e '.ok == true and .service == "alphaengine-mcp" and .authenticated == true' \
  >/dev/null <<<"$health"

schema="$(mcp_rpc '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}')"
for tool in search_library get_document download_document list_filters auth_status get_document_info list_attachments list_recording_tasks get_recording_status get_recording_task book_institution_meeting; do
  jq -e --arg tool "$tool" '.result.tools | any(.name == $tool)' >/dev/null <<<"$schema"
done

categories="$(mcp_rpc '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_filters","arguments":{"filter_type":"categories"}}}' | jq '.result.structuredContent // (.result.content[0].text | fromjson)')"
jq -e '.categories | any(.id == "sell_side_comment")' >/dev/null <<<"$categories"

if [[ "$WITH_API" == "--with-api" ]]; then
  sources="$(mcp_rpc '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"list_filters","arguments":{"filter_type":"sources","query":"摩根士丹利","limit":10}}}' | jq '.result.structuredContent // (.result.content[0].text | fromjson)')"
  jq -e '.sources | any(.institution_name == "Morgan Stanley")' >/dev/null <<<"$sources"
fi

echo "alphaengine-mcp self-test: PASS"
