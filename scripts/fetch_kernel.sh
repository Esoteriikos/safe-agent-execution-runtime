#!/usr/bin/env sh
# Download a guest kernel built by the Firecracker project (x86_64 or aarch64).
# Usage: scripts/fetch_kernel.sh [output-path]
set -eu
out="${1:-vmlinux}"
arch="$(uname -m)"
case "$arch" in
  x86_64) url="https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/v1.10/x86_64/vmlinux-6.1.102" ;;
  aarch64) url="https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/v1.10/aarch64/vmlinux-6.1.102" ;;
  *) echo "unsupported architecture: $arch" >&2; exit 1 ;;
esac
echo "fetching $url"
curl -fsSL -o "$out" "$url"
echo "kernel written to $out"
