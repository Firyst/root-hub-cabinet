#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
(( EUID == 0 )) || { echo "Run with sudo on Compute"; exit 1; }
id rh-worker >/dev/null
install -d -m 755 -o root -g root /opt/root-hub
install -o root -g root -m 644 compute/gpu_power.sh /opt/root-hub/gpu_power.sh
install -o root -g root -m 755 compute/gpu_power.py /opt/root-hub/gpu_power.py
install -m 644 deploy/root-hub-gpu-power.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable root-hub-gpu-power.service
systemctl restart root-hub-gpu-power.service
tmp=$(mktemp)
trap 'rm -f -- "$tmp"' EXIT
cat > "$tmp" <<'EOF'
rh-worker ALL=(root) NOPASSWD: /opt/root-hub/gpu_start.py ""
rh-worker ALL=(root) NOPASSWD: /opt/root-hub/gpu_power.py ""
EOF
visudo -cf "$tmp"
install -o root -g root -m 755 compute/gpu_start.py /opt/root-hub/gpu_start.py
install -o root -g root -m 440 "$tmp" /etc/sudoers.d/root-hub-gpu
install -o root -g root -m 644 compute/runtime.py /opt/root-hub/runtime.py
