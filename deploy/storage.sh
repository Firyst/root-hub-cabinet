#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID == 0 && -x /usr/sbin/smartctl && -x /usr/sbin/zpool ]] || {
    echo 'Run on Proxmox as root with smartmontools and zfsutils-linux installed.' >&2
    exit 1
}
if ! id rh-storage >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin rh-storage
fi
install -d -m 755 /opt/root-hub/storage /etc/root-hub
install -m 644 host_agent/storage{,_send}.py /opt/root-hub/storage/
install -m 644 deploy/root-hub-storage.{service,timer} /etc/systemd/system/
umask 077
if [[ ! -e /etc/root-hub/storage.token ]]; then
    openssl rand -hex 32 > /etc/root-hub/storage.token
fi
chown root:rh-storage /etc/root-hub/storage.token
chmod 0640 /etc/root-hub/storage.token
systemctl daemon-reload
printf 'HOST_STORAGE_DIGEST='
tr -d '\n' </etc/root-hub/storage.token | sha256sum | cut -d' ' -f1
echo 'Configure cabinet first, then systemctl enable --now root-hub-storage.timer'
