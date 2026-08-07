#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

command -v uv >/dev/null
command -v git >/dev/null
command -v opencode >/dev/null
command -v pnpm >/dev/null
command -v curl >/dev/null
command -v python3 >/dev/null

uv sync --extra dev
uv run ruff check remeloc tests/remeloc
uv run pytest -q tests/remeloc

(
  cd opencode-plugin
  pnpm install --ignore-scripts
  pnpm run typecheck
)

TMP_REPO="$(mktemp -d "${TMPDIR:-/tmp}/remeloc-macos.XXXXXX")"
SERVER_PID=""
cleanup() {
  if [[ -n "$SERVER_PID" ]]; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$TMP_REPO"
}
trap cleanup EXIT

git -C "$TMP_REPO" init -q
git -C "$TMP_REPO" config user.name "ReMeLoc macOS Test"
git -C "$TMP_REPO" config user.email "remeloc-test@example.invalid"
printf 'def hello():\n    return "hello"\n' > "$TMP_REPO/app.py"
git -C "$TMP_REPO" add app.py
git -C "$TMP_REPO" commit -q -m "initial app"

uv run remeloc --repo "$TMP_REPO" init \
  --components graph,commit-index,plugin \
  --non-interactive >/dev/null

test -f "$TMP_REPO/.remeloc/graph.pkl"
test -f "$TMP_REPO/.remeloc/memory.sqlite3"
test -f "$TMP_REPO/.opencode/plugins/remeloc.ts"
uv run remeloc --repo "$TMP_REPO" status >/dev/null

HEAD_SHA="$(git -C "$TMP_REPO" rev-parse HEAD)"
SESSION_ID="remeloc-macos-smoke"
CLASSIFY_JSON="$(uv run remeloc --repo "$TMP_REPO" classify-task --task 'Fix incorrect hello behavior')"
MEMORY_JSON="$(uv run remeloc --repo "$TMP_REPO" memory-get --task-type bug_fix --subtype general)"
EVIDENCE_JSON="$(uv run remeloc --repo "$TMP_REPO" evidence-search --query initial --sources commit --session-id "$SESSION_ID")"
EXPAND_JSON="$(uv run remeloc --repo "$TMP_REPO" evidence-expand --evidence-id "commit:$HEAD_SHA" --session-id "$SESSION_ID")"
SYMBOL_JSON="$(uv run remeloc --repo "$TMP_REPO" graph-symbol-search --query hello)"
RELATION_JSON="$(uv run remeloc --repo "$TMP_REPO" graph-relation-search --node-id app.py:hello --max-children 2)"
python3 - "$CLASSIFY_JSON" "$MEMORY_JSON" "$EVIDENCE_JSON" "$EXPAND_JSON" "$SYMBOL_JSON" "$RELATION_JSON" "$HEAD_SHA" <<'PY'
import json
import sys

classify, memory, evidence, expand, symbols, relations = map(json.loads, sys.argv[1:7])
head = sys.argv[7]

if classify["task_type"] != "bug_fix":
    raise SystemExit("classify-task returned the wrong task type")
if memory["found"] or memory["historical_memory"] is not None:
    raise SystemExit("cold init unexpectedly generated historical memory")
if not any(item["evidence_id"] == f"commit:{head}" for item in evidence["results"]):
    raise SystemExit("evidence-search did not return the indexed HEAD commit")
if evidence["patches_included"] is not False:
    raise SystemExit("evidence-search returned a patch eagerly")
if expand.get("ok") is not True or expand["evidence"]["candidate"]["sha"] != head:
    raise SystemExit("evidence-expand did not load the selected commit")
if "initial app" not in expand["patch"]:
    raise SystemExit("evidence-expand did not return the commit patch")
if expand["memory_created"] is not False:
    raise SystemExit("evidence-expand generated memory before post-run")
if not symbols["matches"] or symbols["relations_included"] is not False:
    raise SystemExit("graph-symbol-search did not return a compact node candidate")
if relations.get("ok") is not True or relations["node_id"] != "app.py:hello":
    raise SystemExit("graph-relation-search did not expand the selected node")
PY

PORT="$(python3 -c 'import socket; sock = socket.socket(); sock.bind(("127.0.0.1", 0)); print(sock.getsockname()[1]); sock.close()')"
SERVER_LOG="$TMP_REPO/opencode-server.log"
(
  cd "$TMP_REPO"
  env -u OPENCODE_SERVER_PASSWORD -u OPENCODE_SERVER_USERNAME \
    OPENCODE_DISABLE_MODELS_FETCH=1 \
    opencode serve --hostname 127.0.0.1 --port "$PORT" >"$SERVER_LOG" 2>&1
) &
SERVER_PID=$!

TOOL_IDS=""
DEADLINE=$((SECONDS + 60))
while (( SECONDS < DEADLINE )); do
  if TOOL_IDS="$(curl --max-time 15 -fsS --get \
    --data-urlencode "directory=$TMP_REPO" \
    "http://127.0.0.1:$PORT/experimental/tool/ids" 2>/dev/null)"; then
    break
  fi
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    break
  fi
  sleep 0.25
done

if [[ -z "$TOOL_IDS" ]]; then
  printf 'OpenCode did not expose its tool registry. Server log:\n' >&2
  sed -n '1,200p' "$SERVER_LOG" >&2
  exit 1
fi

printf '%s' "$TOOL_IDS" | python3 -c '
import json
import sys

actual = set(json.load(sys.stdin))
expected = {
    "remeloc_classify_task",
    "remeloc_memory_get",
    "remeloc_evidence_search",
    "remeloc_evidence_expand",
    "remeloc_graph_symbol_search",
    "remeloc_graph_relation_search",
}
missing = sorted(expected - actual)
if missing:
    raise SystemExit(f"OpenCode did not load ReMeLoc tools: {missing}")
'

printf 'macOS ReMeLoc smoke test passed; OpenCode %s loaded all plugin tools\n' "$(opencode --version)"
