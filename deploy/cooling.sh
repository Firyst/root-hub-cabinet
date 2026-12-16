#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID == 0 ]] || { echo 'Run as root.' >&2; exit 1; }
case "${1:-}" in
    compute) unit=root-hub-gpu-sensors ;;
    host) unit=root-hub-cooling
        [[ -x /usr/bin/ipmitool && -c /dev/ipmi0 ]] || {
            echo 'Missing /usr/bin/ipmitool or /dev/ipmi0.' >&2; exit 1;
        } ;;
    *) echo 'Usage: ./deploy/cooling.sh compute|host' >&2; exit 1 ;;
esac
install -d -m 755 /etc/root-hub /opt/root-hub
key=/etc/root-hub/cooling.key
umask 077
if [[ ! -e "$key" ]]; then
    if [[ $1 == compute ]]; then
        openssl rand -hex 32 > "$key"
    else
        read -rsp 'Shared key from Compute (64 hex characters): ' secret
        echo
        [[ $secret =~ ^[[:xdigit:]]{64}$ ]] || exit 1
        printf '%s\n' "$secret" > "$key"
    fi
fi
chmod 600 "$key"
chown root:root "$key"
grep -qxE '[[:xdigit:]]{64}' "$key"
install -m 0644 host_agent/cooling.py /opt/root-hub/cooling.py
install -m 0644 "deploy/$unit.service" /etc/systemd/system/
systemctl daemon-reload
if [[ $1 == compute ]]; then
    systemctl enable "$unit"
    systemctl restart "$unit"
    systemctl is-active "$unit"
    /usr/bin/python3 -I /opt/root-hub/cooling.py gpu
else
    echo 'Read-only check. No IPMI writes.'
    /usr/bin/python3 -I /opt/root-hub/cooling.py check
fi
