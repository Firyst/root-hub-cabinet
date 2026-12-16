#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
id rh-worker >/dev/null
sudo install -d -m 755 /etc/root-hub /opt/root-hub
if ! sudo test -f /etc/root-hub/compute.env; then
    sudo bash -c 'set -eu
        umask 077
        token=$(openssl rand -hex 32)
        printf "COMPUTE_URL=https://root-hub.ru\nCOMPUTE_NODE=vm-ai-core\nCOMPUTE_TOKEN=%s\n" "$token" > /etc/root-hub/compute.env'
fi
sudo install -m 644 compute/agent.py /opt/root-hub/agent.py
sudo install -m 644 deploy/root-hub-compute.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo bash -c 'source /etc/root-hub/compute.env; printf "%s " "$COMPUTE_NODE"; printf %s "$COMPUTE_TOKEN" | sha256sum'
sudo systemctl enable root-hub-compute.service
sudo systemctl restart root-hub-compute.service
sudo systemctl is-active root-hub-compute.service
