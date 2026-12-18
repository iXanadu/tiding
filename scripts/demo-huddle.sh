#!/usr/bin/env bash
set +x
set -euo pipefail

if (( $# )); then
  echo "Use ENGRAM_URL and ENGRAM_API_TOKEN in the environment, never command-line arguments." >&2
  exit 2
fi

url=${ENGRAM_URL:-http://localhost:8920}
run=$(python3 -c 'import secrets; print(secrets.token_hex(8))')
a=demo-huddle-a-$run
b=demo-huddle-b-$run
sent=
reply=
wait_pid=
wake=$(mktemp)

api() {
  local path=$1 payload=$2
  {
    if [[ -n ${ENGRAM_API_TOKEN:-} ]]; then
      printf 'Authorization: Bearer %s\n' "$ENGRAM_API_TOKEN"
    fi
  } | curl -q -sS --max-time 20 -H @- -H 'Content-Type: application/json' \
        -d "$payload" -w '\n%{http_code}' "$url/memory/$path" |
    python3 -c '
import json, sys

path, expected = sys.argv[1:]
body, _, code = sys.stdin.read().rpartition("\n")
if not (len(code) == 3 and code.isdigit() and code.startswith("2")):
    sys.exit(f"{path} failed (HTTP {code or 0})")
try:
    data = json.loads(body)
except ValueError:
    sys.exit(f"{path} returned invalid JSON")
status = data.get("status")
if status != "ok":
    sys.exit(f"{path} failed (status={status})")
if path == "send":
    if not data.get("id"):
        sys.exit("send returned no message ID")
    print(data["id"])
elif path == "inbox/wait":
    print(data["waited_seconds"])
    for message in data["messages"]:
        print(message["id"])
elif path == "inbox":
    for message in data["messages"]:
        if message["id"] == expected:
            print(message["body"])
            break
    else:
        sys.exit(f"inbox missing {expected}")
' "$path" "${3:-}"
}

close_mail() {
  local id=$1 reader=$2 rc=0
  [[ -n $id ]] || return 0
  api "inbox/$id/resolve" "{\"reader_identity\":\"$reader@demo\"}" || rc=1
  api "inbox/$id/archive" "{\"reader_identity\":\"$reader@demo\"}" || rc=1
  return "$rc"
}

cleanup() {
  local rc=$?
  if [[ -n $wait_pid ]]; then
    wait "$wait_pid" || rc=1
  fi
  rm -f "$wake"
  close_mail "$sent" "$b" || rc=1
  close_mail "$reply" "$a" || rc=1
  if (( rc == 0 )); then
    echo "Cleanup complete. Both messages resolved and archived."
  fi
  exit "$rc"
}
trap cleanup EXIT

read_mail() {
  api inbox "{\"listen_set\":[\"$1\"],\"reader_identity\":\"$1@demo\",\"unread_only\":false}" "$2"
}

echo "B ($b) waits for action mail at $url/memory/inbox/wait"
api inbox/wait "{\"listen_set\":[\"$b\"],\"reader_identity\":\"$b@demo\",\"timeout_seconds\":12}" >"$wake" &
wait_pid=$!
sleep 0.6
if ! kill -0 "$wait_pid" 2>/dev/null; then
  echo "B's wait ended before A sent mail." >&2
  exit 1
fi

sent=$(api send "{\"to\":\"$b\",\"from_\":\"$a\",\"subject\":\"demo huddle\",\"body\":\"hello from A — please reply\",\"intent\":\"action\"}")
echo "A ($a) sent $sent to B."
wait "$wait_pid"
wait_pid=
if ! grep -Fxq "$sent" "$wake"; then
  echo "B woke without A's message." >&2
  exit 1
fi
read -r seconds <"$wake"
echo "B woke after $seconds seconds."

body=$(read_mail "$b" "$sent")
echo "B reads: $body"
reply=$(api send "{\"to\":\"$a\",\"from_\":\"$b\",\"subject\":\"re: demo huddle\",\"body\":\"hello from B — woke and read you\",\"intent\":\"action\",\"in_reply_to\":\"$sent\"}")
echo "B replied with $reply."
body=$(read_mail "$a" "$reply")
echo "A sees: $body"
