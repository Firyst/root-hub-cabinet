#!/usr/bin/env bash
# The model gateway on Compute. The argument is the model server's key file on a volume
# (the API_KEY_FILE of the serving wrapper): the gateway accepts it as a client's key and
# puts it in place of every user's personal key on the way to the server.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID == 0 ]] || { echo 'Use sudo on Compute'; exit 1; }
key=/etc/root-hub/strata.key
if [[ -n "${1:-}" && "$(readlink -f -- "$1")" != "$key" ]]; then
    install -o root -g root -m 0600 "$1" "$key"
fi
[[ -s "$key" ]] || { echo 'Pass the path to the model API key on its volume.' >&2; exit 1; }
env_file=/etc/root-hub/model-gateway.env
if [[ ! -e "$env_file" ]]; then
    # Created once: the token is shared with the cabinet as MODEL_WAKE_DIGEST, see the end of this script.
    umask 077
    token=$(openssl rand -hex 32)
    printf 'LISTEN=192.168.100.101\nPORT=8095\nALLOW=192.168.100.1,192.168.100.100\nCABINET_URL=https://root-hub.ru\nMODEL_WAKE_TOKEN=%s\n' "$token" > "$env_file"
    chown root:root "$env_file"
fi
grep -qxE 'MODEL_WAKE_TOKEN=[0-9a-f]{64}' "$env_file" || { echo "No MODEL_WAKE_TOKEN in $env_file" >&2; exit 1; }
install -d -m 755 /opt/root-hub
install -o root -g root -m 644 compute/model_gateway.py /opt/root-hub/
install -m 644 deploy/root-hub-model-gateway.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable root-hub-model-gateway.service
systemctl restart root-hub-model-gateway.service
systemctl is-active root-hub-model-gateway.service
bash -c 'source /etc/root-hub/model-gateway.env; printf "MODEL_WAKE_DIGEST="; printf %s "$MODEL_WAKE_TOKEN" | sha256sum | cut -d" " -f1'
