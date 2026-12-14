# Common setup for scripts run by the deployment user.
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
if (( EUID == 0 )); then
    echo 'Run as the deployment user.' >&2
    exit 1
fi
if [[ ! -r .secrets/cabinet.env || ! -x .venv/bin/python ]]; then
    echo 'Run ./deploy/setup.sh first.' >&2
    exit 1
fi
set -a
# shellcheck source=/dev/null
source .secrets/cabinet.env
set +a
export DJANGO_SETTINGS_MODULE=config.production
