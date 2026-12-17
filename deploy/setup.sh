#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

app_home="$(pwd -P)"
app_user="$(id -un)"
if (( EUID == 0 )) || [[ ! "$app_home" =~ ^/[[:alnum:]_./-]+$ || ! "$app_user" =~ ^[[:alnum:]_.-]+$ ]]; then
    echo 'Run as the deployment user from a checkout path without spaces.' >&2
    exit 1
fi
python_bin="${ROOT_HUB_PYTHON:-python3}"
if [[ -x .venv/bin/python ]]; then
    python_bin=.venv/bin/python
fi
"$python_bin" -c 'import sys; sys.exit(sys.version_info < (3, 12))' || {
    echo 'Python 3.12 or newer is required.' >&2
    exit 1
}

umask 077
mkdir -p .secrets
chmod 700 .secrets
if [[ ! -e .secrets/cabinet.env ]]; then
    secret="$(openssl rand -hex 32)"
    (set -o noclobber; sed "s/__DJANGO_SECRET_KEY__/$secret/" deploy/cabinet.env.example > .secrets/cabinet.env)
fi
if [[ ! -x .venv/bin/python ]]; then
    "$python_bin" -m venv .venv
fi

temp_dir="$(mktemp -d)"
trap 'rm -rf -- "$temp_dir"' EXIT
for service in root-hub-cabinet root-hub-provision root-hub-imports root-hub-tasks root-hub-builds; do
    sed -e "s|@APP_HOME@|$app_home|g" -e "s|@APP_USER@|$app_user|g" \
        "deploy/$service.service" > "$temp_dir/$service.service"
    sudo install -m 0644 "$temp_dir/$service.service" "/etc/systemd/system/$service.service"
done
sudo systemctl daemon-reload
echo 'Fill .secrets/cabinet.env and the Proxmox credentials, then run ./deploy/apply.sh.'
