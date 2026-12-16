#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID == 0 && -d /etc/pve/qemu-server && -d /etc/nginx/sites-enabled ]] || {
    echo "Run on the Proxmox host as root" >&2
    exit 1
}
nginx -t
if ! id rh-routes >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin rh-routes
fi
install -d -m 755 /opt/root-hub/routes /etc/root-hub
install -m 644 host_agent/{routes,policy,client}.py /opt/root-hub/routes/
install -m 644 deploy/root-hub-routes.{service,timer} /etc/systemd/system/
umask 077
if [[ ! -e /etc/root-hub/routes.token ]]; then
    openssl rand -hex 32 > /etc/root-hub/routes.token
fi
chown root:rh-routes /etc/root-hub/routes.token
chmod 0640 /etc/root-hub/routes.token
touch /etc/root-hub/reserved
include=/etc/nginx/sites-enabled/root-hub-managed
line='include /run/root-hub-routes/*.conf;'
if [[ ! -e "$include" && ! -L "$include" ]]; then
    printf '%s\n' "$line" > "$include"
    if ! nginx -t; then
        unlink "$include"
        exit 1
    fi
elif [[ $(cat "$include") != "$line" ]]; then
    echo "Unexpected existing NGINX include" >&2
    exit 1
fi
systemctl daemon-reload
printf 'HOST_ROUTES_DIGEST='
tr -d '\n' </etc/root-hub/routes.token | sha256sum | cut -d' ' -f1
echo 'After configuring the cabinet and reviewing reserved names: systemctl enable --now root-hub-routes.timer'
