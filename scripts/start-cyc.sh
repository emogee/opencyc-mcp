#!/bin/bash
# start-cyc.sh - bring OpenCyc 4.0 up from any state (e.g. after a reboot).
# Starts Docker Desktop, pulls the image, creates or starts the "opencyc"
# container, and waits until the Cyc browser answers. Safe to re-run.
# Ports are bound to 127.0.0.1 only: never expose Cyc (admin login, SubL eval).

set -u
IMAGE=bovlb/opencyc
NAME=opencyc
URL='http://localhost:3602/cgi-bin/cg?cb-start'
WAIT_SECS=300

say() { echo "[start-cyc] $*"; }

# 1. Docker daemon
if ! docker info >/dev/null 2>&1; then
  if [ "$(uname)" != Darwin ]; then
    say "Docker is not running. Start it (e.g. sudo systemctl start docker) and re-run."; exit 1
  fi
  say "starting Docker Desktop..."
  open -a Docker || { say "could not launch Docker Desktop"; exit 1; }
  for i in $(seq 1 60); do docker info >/dev/null 2>&1 && break; sleep 2; done
  docker info >/dev/null 2>&1 || { say "Docker did not come up"; exit 1; }
fi

# 2. Image (amd64 only; Docker runs it through Rosetta in its VM)
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  say "pulling $IMAGE (about 600 MB)..."
  docker pull --platform linux/amd64 "$IMAGE" || exit 1
fi

# 3. Container: create if missing, start if stopped
if ! docker container inspect "$NAME" >/dev/null 2>&1; then
  say "creating container $NAME..."
  # -dit keeps the CYC(n): prompt's stdin open while detached.
  # 3602 = Cyc browser, 3601 = SubL API (for the MCP server), 3901 = from Gavin's notes.
  docker run -dit --platform linux/amd64 \
    -p 127.0.0.1:3602:3602 -p 127.0.0.1:3601:3601 -p 127.0.0.1:3901:3901 \
    --name="$NAME" "$IMAGE" >/dev/null || exit 1
elif [ "$(docker inspect -f '{{.State.Running}}' "$NAME")" != true ]; then
  say "starting existing container $NAME..."
  docker start "$NAME" >/dev/null || exit 1
else
  say "container $NAME already running"
fi

if ! docker port "$NAME" 3601 >/dev/null 2>&1; then
  say "note: this container does not publish port 3601 (SubL API)."
  say "      For the MCP server: docker rm -f $NAME && $0  (discards in-container changes)"
fi

# 4. Wait for the Cyc browser
say "waiting for Cyc (usually about 30 s)..."
start=$(date +%s)
while [ $(( $(date +%s) - start )) -lt $WAIT_SECS ]; do
  if [ "$(docker inspect -f '{{.State.Running}}' "$NAME")" != true ]; then
    say "container stopped; last log lines:"; docker logs --tail 20 "$NAME"; exit 1
  fi
  if [ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$URL")" = 200 ]; then
    say "ready after $(( $(date +%s) - start )) s"
    say "browser:    $URL"
    say "interactor: http://localhost:3602/cgi-bin/cg?cb-handle-interactor"
    say "SubL prompt: docker attach $NAME   (type, then Return; leave with Ctrl-P Ctrl-Q)"
    exit 0
  fi
  sleep 3
done
say "Cyc did not answer within $WAIT_SECS s; see: docker logs --tail 40 $NAME"
exit 1
