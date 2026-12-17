#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID == 0 ]] || { echo 'Run with sudo on Compute' >&2; exit 1; }
worker=$(id -u rh-worker)
[[ $worker != 0 ]]
# Explicit public IPv4 addresses can be supplied for multi-WAN / split DNS.
wan=$(python3 - "$@" <<'PY'
import ipaddress, socket, sys
ips = sys.argv[1:] or socket.gethostbyname_ex("root-hub.ru")[2]
addrs = sorted(set(map(ipaddress.IPv4Address, ips)))
if not addrs or any(not a.is_global or a.is_multicast for a in addrs):
    sys.exit("Pass public WAN IPv4 addresses to deploy/egress.sh")
print(", ".join(map(str, addrs)))
PY
)
echo "Blocking WAN loopback to $wan for UID $worker"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
sed -e "s/@WORKER@/$worker/g" -e "s/@WAN@/$wan/g" compute/egress.nft > "$tmp/egress.nft"
/usr/sbin/nft -c -f "$tmp/egress.nft"
echo 'rh-worker ALL=(root) NOPASSWD: /usr/sbin/nft -n list table inet rh_compute' > "$tmp/check"
visudo -cf "$tmp/check"
install -d -m 755 /etc/root-hub /opt/root-hub
install -m 440 "$tmp/check" /etc/sudoers.d/root-hub-egress
install -m 644 "$tmp/egress.nft" /etc/root-hub/
install -m 644 deploy/root-hub-{compute,egress}.service /etc/systemd/system/
install -m 644 compute/{relay,build}.py /opt/root-hub/
systemctl daemon-reload
systemctl restart root-hub-compute.service root-hub-relay.service
systemctl enable root-hub-egress.service
systemctl restart root-hub-egress.service
runuser -u rh-worker -- sudo -n /usr/sbin/nft -n list table inet rh_compute | cmp - /run/root-hub-egress.rules
install -m 644 compute/runtime.py /opt/root-hub/runtime.py
