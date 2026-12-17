#!/usr/bin/env bash
# Run as the deployment user on Compute. Only installation needs sudo.
set -euo pipefail
cd "$(dirname "$0")/../compute/sandbox"
command -v go >/dev/null || { echo 'Install golang-go (Go >= 1.25) first.' >&2; exit 1; }
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export CGO_ENABLED=0 GOWORK=off
go build -mod=readonly -trimpath -ldflags='-s -w' -o "$work/rh-sandbox" .
go mod verify
sudo install -d -m 755 /opt/root-hub
sudo install -o root -g root -m 755 "$work/rh-sandbox" /opt/root-hub/rh-sandbox.new
sudo mv -f /opt/root-hub/rh-sandbox{.new,}
sudo install -o root -g root -m 644 ../build.py /opt/root-hub/build.py.new
sudo mv -f /opt/root-hub/build.py{.new,}
sudo install -o root -g root -m 644 ../runtime.py /opt/root-hub/runtime.py.new
sudo mv -f /opt/root-hub/runtime.py{.new,}
