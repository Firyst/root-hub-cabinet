#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
host=192.168.100.101
keyname=volumes
helper=volume_files
if [[ ${1:-} == build ]]; then
    keyname=build
    helper=build
    shift
elif [[ ${1:-} == runtime ]]; then
    keyname=runtime
    helper=runtime
    shift
fi
validate() {
    [[ "$1" =~ ^ssh-ed25519\ AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}$ ]] &&
        ssh-keygen -lf - <<< "$1" >/dev/null || { echo "Invalid Ed25519 key" >&2; exit 1; }
}
case "${1:-}" in
key)
    (( EUID != 0 ))
    mkdir -p .secrets
    if [[ ! -e .secrets/$keyname.key ]]; then
        ssh-keygen -q -t ed25519 -f .secrets/$keyname.key -N '' -C root-hub-$keyname
    fi
    cut -d' ' -f1,2 .secrets/$keyname.key.pub
    ;;
compute)
    (( EUID == 0 )) || { echo "Run with sudo" >&2; exit 1; }
    mountpoint -q /srv/root-hub/bulk
    for root in /srv/root-hub/reliable /srv/root-hub/bulk/volumes; do
        runuser -u rh-worker -- test -w "$root"
    done
    read -r -p "VM100 public key (ssh-ed25519 ...): " key
    validate "$key"
    install -d -m 755 /opt/root-hub
    install -m 644 compute/$helper.py /opt/root-hub/$helper.py
    line='from="192.168.100.100",restrict,command="/usr/bin/python3 -I /opt/root-hub/'"$helper"'.py" '"$key"
    runuser -u rh-worker -- bash -ec '
        cd "$HOME"
        umask 077
        mkdir -p .ssh
        touch .ssh/authorized_keys
        grep -qxF "$1" .ssh/authorized_keys || printf "\n%s\n" "$1" >> .ssh/authorized_keys
    ' bash "$line"
    printf '%s ' "$host"
    cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub
    ;;
trust)
    [[ $keyname == volumes ]]
    (( EUID != 0 ))
    read -r -p "Compute host key (192.168.100.101 ssh-ed25519 ...): " line
    [[ "$line" == "$host "* ]]
    validate "${line#* }"
    tmp=$(mktemp .secrets/hosts.XXXXXX)
    trap 'rm -f -- "$tmp"' EXIT
    printf '%s\n' "$line" > "$tmp"
    reply=$(ssh -F /dev/null -T -oBatchMode=yes -oIdentitiesOnly=yes -oConnectTimeout=5 \
        -oStrictHostKeyChecking=yes -oUserKnownHostsFile="$tmp" -i .secrets/$keyname.key \
        "rh-worker@$host" volumes <<< '{"action":"ping"}')
    [[ "$reply" == '{"result": "ready"}' ]] || { echo "$reply" >&2; exit 1; }
    mv "$tmp" .secrets/volumes.known_hosts
    echo "Compute storage ready"
    ;;
*) echo "Usage: $0 [runtime|build] key|compute or $0 trust" >&2; exit 1 ;;
esac
