#!/usr/bin/env bash
# Install the HY2 VPS side. The NAT exit uses the frozen jieshu release.
set -Eeuo pipefail
umask 077
[[ $EUID == 0 ]] || { echo '请使用 root 运行。' >&2; exit 1; }
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if ! command -v python3 >/dev/null; then
    apt-get update -o Acquire::Retries=3
    DEBIAN_FRONTEND=noninteractive apt-get install -y python3
fi
exec python3 -I "$root/hy2-wg.py" "${1:-install}" "${2:-${WG_PORT:-51820}}"
