#!/usr/bin/env bash
# Container smoke test: builds the image, starts it under its own Compose project and checks
# the public surface. Used by CI and runnable locally (Git Bash on Windows works).
# It never touches a developer's real project or volumes: everything lives in the
# "theater-smoke" project, which is removed (with its volumes) at the end or on failure.
set -eu # no pipefail: `curl | grep -q` would fail on SIGPIPE
cd "$(dirname "$0")/.."

export MSYS_NO_PATHCONV=1 # Git Bash must not rewrite container paths such as /data
PROJECT=theater-smoke
PORT="${THEATER_HOST_PORT:-18080}"
PASS=ci-password

if [ -n "$(docker compose -p "$PROJECT" ps -a -q 2>/dev/null)" ] ||
  [ -n "$(docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT")" ]; then
  echo "Compose project $PROJECT already exists; run: docker compose -p $PROJECT down -v" >&2
  exit 1
fi

mkdir -p content
JAR=""
ENVFILE="$(mktemp ./.smoke-env.XXXXXX)"
printf 'ADMIN_PASSWORD=%s\nTHEATER_HOST_PORT=%s\nTHEATER_BIND=127.0.0.1\n' "$PASS" "$PORT" >"$ENVFILE"
dc() { docker compose -p "$PROJECT" --env-file "$ENVFILE" "$@"; }

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo "--- smoke test failed (exit $status); container logs:" >&2
    dc logs >&2 || true
  fi
  dc down -v >&2 || true
  rm -f "$ENVFILE" ${JAR:+"$JAR"}
  exit "$status"
}
trap cleanup EXIT

dc up -d --build
B="http://localhost:$PORT"
for _ in $(seq 1 30); do
  curl -fsS "$B/api/status" >/dev/null && break
  sleep 2
done
curl -fsS "$B/api/status" | grep '"now"'
curl -fsS "$B/" | grep -q '<video'
M="$B/manage"
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
test "$(code "$M")" = 401
test "$(code "$M/api/queue")" = 401
test "$(code -u admin:wrong "$M/api/queue")" = 401
test "$(code -u "admin:$PASS" "$M/api/queue")" = 200
curl -fsS -u "admin:$PASS" "$M" | grep -qi 'Theater control'
curl -fsS -u "admin:$PASS" "$M/api/queue" | grep -q '"queue"'
# writes must be JSON and same-site
test "$(code -u "admin:$PASS" -X POST -d qid=1 "$M/api/skip")" = 415
test "$(code -u "admin:$PASS" -X POST -H 'Content-Type: application/json' -H 'Origin: http://evil.example' -d '{"qid":1}' "$M/api/skip")" = 403
test "$(code -u "admin:$PASS" -X POST -H 'Content-Type: application/json' -d '{"qid":1}' "$M/api/skip")" = 404
# only the one port is published
! curl -s --max-time 3 http://localhost:5455/ -o /dev/null
! curl -s --max-time 3 http://localhost:80/ -o /dev/null
# a saved setting survives the recreated container too
test "$(code -u "admin:$PASS" -X POST -H 'Content-Type: application/json' -d '{"changes":{"width":854,"height":480}}' "$M/api/settings")" = 200
# state in /data survives a recreated container: same login cookie still works
JAR="$(mktemp ./.smoke-jar.XXXXXX)"
test "$(code -c "$JAR" -X POST -H 'Content-Type: application/json' -d "{\"password\":\"$PASS\"}" "$M/api/login")" = 200
test "$(code -b "$JAR" "$M/api/queue")" = 200
dc exec -T theater sh -c 'touch /data/.w && rm /data/.w'
dc up -d --force-recreate theater
for _ in $(seq 1 30); do
  curl -fsS "$B/api/status" >/dev/null && break
  sleep 2
done
test "$(code -b "$JAR" "$M/api/queue")" = 200
curl -fsS -u "admin:$PASS" "$M/api/settings" | grep -q '"width":854'
CID="$(dc ps -q theater)"
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$CID")" = "${PROJECT}_data"
docker volume inspect "${PROJECT}_data" >/dev/null
# chat: post a message, read it back from the stream (curl exits 28 when the timer ends it)
CHATJSON='{"name":"Smoke","text":"hello from smoke","cid":"smoke-client-1"}'
test "$(code -X POST -H 'Content-Type: application/json' -d "$CHATJSON" "$B/api/chat")" = 200
test "$(code -X POST -H 'Content-Type: application/json' -H 'Origin: http://evil.example' -d "$CHATJSON" "$B/api/chat")" = 403
OUT=$(curl -sN --max-time 3 "$B/api/chat/stream" || true)
echo "$OUT" | grep -q 'hello from smoke'
echo "$OUT" | grep -q 'event: hello'
# last check: stopping the container with a stream open must be quick and clean
STREAMOUT="$(mktemp ./.smoke-stream.XXXXXX)"
curl -sN "$B/api/chat/stream" >"$STREAMOUT" &
CURLPID=$!
for _ in $(seq 1 20); do
  grep -q 'event: hello' "$STREAMOUT" && break
  sleep 0.5
done
grep -q 'event: hello' "$STREAMOUT"
T0=$(date +%s)
dc stop theater
T1=$(date +%s)
kill "$CURLPID" 2>/dev/null || true
rm -f "$STREAMOUT"
test $((T1 - T0)) -lt 9
LOGS="$(dc logs theater 2>&1)"
! echo "$LOGS" | grep -qi 'timeout graceful shutdown exceeded'
echo "$LOGS" | grep -q 'player stopped'
echo "smoke test passed"
