#!/usr/bin/env bash
set -euo pipefail

HERMES_ENV="${HERMES_HOME:-/root/.hermes}/.env"
if [ -f "$HERMES_ENV" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$HERMES_ENV"
  set +a
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOL="$SCRIPT_DIR/obsidian-sync-tool"

# Pre-check queue in ~20ms without burning any LLM tokens when idle
NEXT_JSON="$("$TOOL" queue-next 2>/dev/null || true)"
HAS_ITEM="$(/usr/local/lib/hermes-agent/venv/bin/python -c '
import json, sys
try:
    d = json.loads(sys.argv[1])
    print("1" if d.get("success") and (d.get("data") or {}).get("item") else "0")
except Exception:
    print("0")
' "$NEXT_JSON")"

if [ "$HAS_ITEM" != "1" ]; then
  exit 0
fi

exec /usr/local/lib/hermes-agent/venv/bin/python -m hermes_cli.main chat --oneshot -t obsidian_sync -q "$(
  cat <<'PROMPT'
Process one pending Obsidian Sync Hermes queue item.

Rules:
1. Call obsidian_queue_next first.
2. If there is no item, reply "no pending item" and stop.
3. If there is an item, inspect merge_content and source_type.
4. Search related notes with obsidian_search_notes.
5. Read the most relevant note when deciding whether to append.
6. Prefer appending to a clearly relevant existing note. Create a new note only when no existing note is a good fit.
7. For GitHub repository links, create or update a concise project note under the existing Git open-source project area when appropriate.
8. After a successful write, call obsidian_complete_queue with the item id.
9. If you cannot safely process the item, call obsidian_fail_queue with a short reason.
10. Keep the final reply short and include the target path.
PROMPT
)"
