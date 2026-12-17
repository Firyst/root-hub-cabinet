#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID == 0 ]] || { echo "Use sudo on Compute"; exit 1; }
pasta --help 2>&1 | grep -- '--splice-only' >/dev/null
install -o root -g root -m 644 compute/{runtime,relay}.py /opt/root-hub/
install -m 644 deploy/root-hub-relay.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable root-hub-relay.service
systemctl restart root-hub-relay.service
