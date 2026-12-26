#!/usr/bin/env sh
# Install a Firecracker release binary (x86_64 or aarch64).
# Usage: scripts/fetch_firecracker.sh [install-dir] [version]
set -eu
dest="${1:-/usr/local/bin}"
ver="${2:-v1.10.1}"
arch="$(uname -m)"
url="https://github.com/firecracker-microvm/firecracker/releases/download/${ver}/firecracker-${ver}-${arch}.tgz"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
echo "fetching $url"
curl -fsSL "$url" | tar -xz -C "$tmp"
install -m 0755 "$tmp/release-${ver}-${arch}/firecracker-${ver}-${arch}" "$dest/firecracker"
"$dest/firecracker" --version | head -n 1
