#!/usr/bin/env sh
# Build the guest rootfs: Alpine with python3 and the saferun guest agent as init.
# Needs: docker, mkfs.ext4 (e2fsprogs), root or sudo for the loop mount.
# Usage: scripts/build_rootfs.sh [output-path] [size-mib]
set -eu
out="${1:-rootfs.ext4}"
size_mib="${2:-1024}"
here="$(cd "$(dirname "$0")" && pwd)"
agent="$here/../src/saferun/guest/agent.py"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

echo "exporting an Alpine filesystem with python3"
cid="$(docker create alpine:3.20 sh -c 'apk add --no-cache python3 && mkdir -p /workspace /opt/saferun')"
docker start -a "$cid" >/dev/null
docker export "$cid" > "$tmp/rootfs.tar"
docker rm "$cid" >/dev/null

mkdir -p "$tmp/root"
tar -xf "$tmp/rootfs.tar" -C "$tmp/root"
mkdir -p "$tmp/root/opt/saferun" "$tmp/root/workspace"
cp "$agent" "$tmp/root/opt/saferun/agent.py"
cat > "$tmp/root/opt/saferun/init" <<'INIT'
#!/bin/sh
# PID 1 of the microVM: mount the basics, then run the guest agent on vsock.
mount -t proc proc /proc 2>/dev/null || true
mount -t sysfs sys /sys 2>/dev/null || true
mount -t devtmpfs dev /dev 2>/dev/null || true
hostname saferun
exec /usr/bin/python3 /opt/saferun/agent.py --vsock 52 --workspace /workspace
INIT
chmod +x "$tmp/root/opt/saferun/init"

echo "writing $out ($size_mib MiB ext4)"
truncate -s "${size_mib}M" "$out"
mkfs.ext4 -q -F -d "$tmp/root" "$out"
echo "rootfs written to $out"
