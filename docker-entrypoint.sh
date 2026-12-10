#!/bin/sh
# Entrypoint: make the claim-batch data dir (possibly a Render persistent disk mounted as root) owned by the
# app user with mode 700, then drop privileges to the app user before starting the server.
set -e
DATA_DIR="${CLAIM_STATUS_DATA_DIR:-/app/claim_status_data}"
if [ "$(id -u)" = "0" ]; then
  mkdir -p "$DATA_DIR"
  chown app:app "$DATA_DIR" || true
  chmod 700 "$DATA_DIR" || true
  exec python -c 'import os, pwd, sys
info = pwd.getpwnam("app")
os.setgroups([])
os.setgid(info.pw_gid)
os.setuid(info.pw_uid)
os.environ["HOME"] = "/app"
os.execvp(sys.argv[1], sys.argv[1:])' "$@"
fi
exec "$@"
