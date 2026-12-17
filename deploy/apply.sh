#!/usr/bin/env bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/environment.sh"

umask 077
exec 9> .secrets/deploy.lock
if ! flock -n 9; then
    echo 'Another deployment is already running.' >&2
    exit 1
fi
.venv/bin/python - <<'PY'
import ipaddress
import os

for name in ("ROOT_HUB_BIND_HOST", "ROOT_HUB_PROXY_IP"):
    try:
        value = ipaddress.IPv4Address(os.environ.get(name, ""))
        if value.is_unspecified or value.is_multicast:
            raise ValueError
    except ValueError:
        raise SystemExit(f"Set {name} to a specific IPv4 address in .secrets/cabinet.env.")
PY
.venv/bin/python -m pip install -r deploy/requirements.txt
.venv/bin/python manage.py check --deploy --fail-level ERROR
.venv/bin/python manage.py check --database default
psql --no-password --set ON_ERROR_STOP=1 --command "SELECT 1" >/dev/null

if [[ ! -f /etc/systemd/system/root-hub-imports.service ]]; then
    echo 'Run ./deploy/setup.sh first to install the imports service.' >&2
    exit 1
fi
backup_dir="$PWD/.secrets/backups"
mkdir -p "$backup_dir"
tasks=()
if systemctl is-enabled --quiet root-hub-builds.service; then
    tasks+=(root-hub-builds.service)
fi
if systemctl is-enabled --quiet root-hub-tasks.service; then
    tasks+=(root-hub-tasks.service)
fi
# Stop new web requests before taking the existing provisioning worker down.
sudo systemctl stop root-hub-cabinet.service root-hub-provision.service root-hub-imports.service "${tasks[@]}"
backup_file="$(mktemp "$backup_dir/cabinet-$(date +%Y%m%d-%H%M%S)-XXXXXX.dump")"
if ! pg_dump --no-password --format=custom --file="$backup_file"; then
    rm -f -- "$backup_file"
    echo 'Database backup failed. Deployment stopped before migrations.' >&2
    exit 1
fi
echo "Database backup: $backup_file"

.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py collectstatic --noinput
sudo systemctl enable --now root-hub-cabinet.service root-hub-provision.service root-hub-imports.service "${tasks[@]}"
sudo systemctl --no-pager status root-hub-cabinet.service root-hub-provision.service root-hub-imports.service "${tasks[@]}"
