#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3-venv ca-certificates git rsync
if ! id xautoposter >/dev/null 2>&1; then
  useradd --system --create-home --home-dir /var/lib/xautoposter --shell /usr/sbin/nologin xautoposter
fi
install -d -m 0755 /opt/xautoposter
install -d -m 0700 /etc/xautoposter
install -d -o xautoposter -g xautoposter -m 0700 /var/lib/xautoposter/reports /var/lib/xautoposter/config /var/lib/xautoposter/data
if [ "$(swapon --show --noheadings | wc -l)" -eq 0 ] && [ ! -e /swapfile ]; then
  fallocate -l 1G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  printf '\n/swapfile none swap sw 0 0\n' >> /etc/fstab
fi
install -d /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=100M\nRuntimeMaxUse=30M\nMaxRetentionSec=14day\n' > /etc/systemd/journald.conf.d/xautoposter.conf
systemctl restart systemd-journald
echo 'BOOTSTRAP_READY'
