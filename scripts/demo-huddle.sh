#!/usr/bin/env bash
# Two fake agents exchange mail; B's /memory/inbox/wait wake fires; B replies;
# A sees it. Then the script resolves and archives what it created.
#
#   ENGRAM_URL=http://localhost:8920 ENGRAM_API_TOKEN=… ./scripts/demo-huddle.sh
#
# Token and URL come from the environment only — never from argv.
set -euo pipefail

if [[ $# -gt 0 ]]; then
  echo "Do not pass arguments (a token must never appear on the command line)." >&2
  echo "Set ENGRAM_URL (default http://localhost:8920) and ENGRAM_API_TOKEN." >&2
  exit 2
fi

URL="${ENGRAM_URL:-http://localhost:8920}"
TOKEN="${ENGRAM_API_TOKEN:-${ENGRAM_TOKEN:-}}"
PYTHON="${PYTHON:-python3}"

A="demo-huddle-a"
B="demo-huddle-b"
A_READER="${A}@demo"
B_READER="${B}@demo"

WAIT_OUT=""
WAIT_PID=""

cleanup_tmp() {
  if [[ -n "${WAIT_PID}" ]] && kill -0 "${WAIT_PID}" 2>/dev/null; then
    kill "${WAIT_PID}" 2>/dev/null || true
    wait "${WAIT_PID}" 2>/dev/null || true
  fi
  [[ -n "${WAIT_OUT}" && -f "${WAIT_OUT}" ]] && rm -f "${WAIT_OUT}"
}
trap cleanup_tmp EXIT

json() {
  "$PYTHON" -c '
import json, sys
op = sys.argv[1]
args = sys.argv[2:]
raw = sys.stdin.read()
try:
    data = json.loads(raw) if raw.strip() else {}
except json.JSONDecodeError:
    sys.stderr.write("not JSON: " + raw[:500] + "\n")
    sys.exit(1)

def out(v):
    print("" if v is None else v)

if op == "field":
    out(data.get(args[0]))
elif op == "ids":
    for m in data.get("messages") or []:
        out(m.get("id"))
elif op == "bodies":
    for m in data.get("messages") or []:
        out(m.get("body"))
elif op == "msg_count":
    out(len(data.get("messages") or []))
elif op == "wake_count":
    out(len(data.get("wakes") or []))
elif op == "first_from":
    msgs = data.get("messages") or []
    out((msgs[0].get("from_") if msgs else "") or "")
elif op == "first_body":
    msgs = data.get("messages") or []
    out((msgs[0].get("body") if msgs else "") or "")
elif op == "first_id":
    msgs = data.get("messages") or []
    out((msgs[0].get("id") if msgs else "") or "")
elif op == "first_thread":
    msgs = data.get("messages") or []
    if not msgs:
        out("")
    else:
        out(msgs[0].get("thread_id") or msgs[0].get("id") or "")
else:
    sys.exit("unknown json op")
' "$@"
}

api() {
  local path="$1"
  local payload="$2"
  shift 2
  local args=(-sS -H "Content-Type: application/json")
  if [[ -n "${TOKEN}" ]]; then
    args+=(-H "Authorization: Bearer ${TOKEN}")
  fi
  curl "${args[@]}" "$@" -d "${payload}" "${URL}${path}"
}

step() {
  echo
  echo "==> $*"
}

inbox_list() {
  local listen="$1" reader="$2"
  api /memory/inbox "$(cat <<EOF
{"listen_set":["${listen}"],"reader_identity":"${reader}","unread_only":false,"limit":50}
EOF
)"
}

drain_open() {
  local listen="$1" reader="$2"
  local payload ids id
  payload="$(inbox_list "${listen}" "${reader}")"
  ids="$(printf '%s' "${payload}" | json ids)"
  [[ -z "${ids}" ]] && return 0
  while IFS= read -r id; do
    [[ -z "${id}" ]] && continue
    api "/memory/inbox/${id}/resolve" "{\"reader_identity\":\"${reader}\"}" >/dev/null || true
    api "/memory/inbox/${id}/archive" "{\"reader_identity\":\"${reader}\"}" >/dev/null || true
  done <<< "${ids}"
}

echo "demo-huddle: ${URL}"
if [[ -n "${TOKEN}" ]]; then
  echo "token: set in environment (not shown)"
else
  echo "token: not set (anonymous)"
fi

if ! curl -sf "${URL}/health" >/dev/null; then
  echo "No healthy server at ${URL}/health" >&2
  exit 1
fi

step "Drain leftover demo mail so a second run is clean"
drain_open "${A}" "${A_READER}"
drain_open "${B}" "${B_READER}"
echo "open inboxes drained for ${A} and ${B}"

WAIT_OUT="$(mktemp -t demo-huddle-wait.XXXXXX)"
WAIT_TIMEOUT=12

step "Agent B waits for a wake (POST /memory/inbox/wait)"
echo "B (${B}) holds the long-poll the docs describe for any-harness wake."
api /memory/inbox/wait "$(cat <<EOF
{"listen_set":["${B}"],"reader_identity":"${B_READER}","timeout_seconds":${WAIT_TIMEOUT}}
EOF
)" --max-time $((WAIT_TIMEOUT + 8)) >"${WAIT_OUT}" &
WAIT_PID=$!
sleep 0.6
if ! kill -0 "${WAIT_PID}" 2>/dev/null; then
  wait "${WAIT_PID}" || true
  echo "B's wait exited before A sent:" >&2
  cat "${WAIT_OUT}" >&2
  exit 1
fi
echo "B is listening."

step "Agent A sends to agent B (intent=action — wakes)"
SEND="$(api /memory/send "$(cat <<EOF
{"to":"${B}","from_":"${A}","subject":"demo huddle","body":"hello from A — please reply","intent":"action"}
EOF
)")"
SEND_ID="$(printf '%s' "${SEND}" | json field id)"
SEND_STATUS="$(printf '%s' "${SEND}" | json field status)"
echo "A -> B  status=${SEND_STATUS}  id=${SEND_ID}"
if [[ "${SEND_STATUS}" != "ok" || -z "${SEND_ID}" ]]; then
  printf '%s\n' "${SEND}" >&2
  exit 1
fi

step "B's wake fires — wait returns with the new mail"
WAIT_RC=0
wait "${WAIT_PID}" || WAIT_RC=$?
WAIT_PID=""
WAIT_JSON="$(cat "${WAIT_OUT}")"
WAIT_STATUS="$(printf '%s' "${WAIT_JSON}" | json field status)"
WAIT_MSGS="$(printf '%s' "${WAIT_JSON}" | json msg_count)"
WAIT_BODY="$(printf '%s' "${WAIT_JSON}" | json first_body)"
WAITED="$(printf '%s' "${WAIT_JSON}" | json field waited_seconds)"
echo "wait status=${WAIT_STATUS}  messages=${WAIT_MSGS}  waited_seconds=${WAITED}  curl_rc=${WAIT_RC}"
echo "wake payload body: ${WAIT_BODY}"
if [[ "${WAIT_RC}" -ne 0 || "${WAIT_STATUS}" != "ok" || "${WAIT_MSGS}" -lt 1 ]]; then
  printf '%s\n' "${WAIT_JSON}" >&2
  exit 1
fi
if [[ "${WAIT_BODY}" != *"hello from A"* ]]; then
  echo "wake did not carry A's mail" >&2
  exit 1
fi
echo "B woke on A's action mail."

step "Agent B reads the inbox and replies"
B_INBOX="$(inbox_list "${B}" "${B_READER}")"
PARENT_ID="$(printf '%s' "${B_INBOX}" | json first_id)"
PARENT_THREAD="$(printf '%s' "${B_INBOX}" | json first_thread)"
echo "B inbox first id=${PARENT_ID}"
REPLY="$(api /memory/send "$(cat <<EOF
{"to":"${A}","from_":"${B}","subject":"re: demo huddle","body":"hello from B — woke and read you","intent":"action","in_reply_to":"${PARENT_ID}","thread_id":"${PARENT_THREAD}"}
EOF
)")"
REPLY_ID="$(printf '%s' "${REPLY}" | json field id)"
REPLY_STATUS="$(printf '%s' "${REPLY}" | json field status)"
echo "B -> A  status=${REPLY_STATUS}  id=${REPLY_ID}"
if [[ "${REPLY_STATUS}" != "ok" || -z "${REPLY_ID}" ]]; then
  printf '%s\n' "${REPLY}" >&2
  exit 1
fi

step "Agent A sees the reply"
A_INBOX="$(inbox_list "${A}" "${A_READER}")"
A_FROM="$(printf '%s' "${A_INBOX}" | json first_from)"
A_BODY="$(printf '%s' "${A_INBOX}" | json first_body)"
A_COUNT="$(printf '%s' "${A_INBOX}" | json msg_count)"
echo "A inbox messages=${A_COUNT}  from=${A_FROM}"
echo "A sees: ${A_BODY}"
if [[ "${A_COUNT}" -lt 1 || "${A_FROM}" != "${B}" || "${A_BODY}" != *"hello from B"* ]]; then
  printf '%s\n' "${A_INBOX}" >&2
  exit 1
fi

step "Cleanup — resolve and archive what this run created"
api "/memory/inbox/${SEND_ID}/resolve" "{\"reader_identity\":\"${B_READER}\"}" >/dev/null
api "/memory/inbox/${SEND_ID}/archive" "{\"reader_identity\":\"${B_READER}\"}" >/dev/null
api "/memory/inbox/${REPLY_ID}/resolve" "{\"reader_identity\":\"${A_READER}\"}" >/dev/null
api "/memory/inbox/${REPLY_ID}/archive" "{\"reader_identity\":\"${A_READER}\"}" >/dev/null
drain_open "${A}" "${A_READER}"
drain_open "${B}" "${B_READER}"
A_LEFT="$(inbox_list "${A}" "${A_READER}" | json msg_count)"
B_LEFT="$(inbox_list "${B}" "${B_READER}" | json msg_count)"
echo "open leftover: A=${A_LEFT} B=${B_LEFT}"
if [[ "${A_LEFT}" != "0" || "${B_LEFT}" != "0" ]]; then
  echo "cleanup left open demo mail" >&2
  exit 1
fi

echo
echo "demo-huddle: ok — A sent, B woke, B replied, A saw it, mail drained."
