#!/usr/bin/env bash
# One-time base setup for a fresh Ubuntu 24.04 droplet (run as root). Idempotent.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
# 1 GB swap: the $4 droplet has 512 MB RAM
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
  sysctl -w vm.swappiness=20 && echo 'vm.swappiness=20' > /etc/sysctl.d/99-swap.conf
fi
cloud-init status --wait >/dev/null 2>&1 || true
APT="apt-get -o DPkg::Lock::Timeout=900"
$APT update -q
$APT install -y -q sqlite3 ufw unattended-upgrades rsync curl >/dev/null
# local OCR for camera "offline" cards (tools/camocr.py; optional: without it detection uses hashes + heuristics)
$APT install -y -q --no-install-recommends tesseract-ocr tesseract-ocr-eng >/dev/null || echo "tesseract-ocr not installed; OCR placeholder check off"
# journald: default limits (no custom cap)
rm -f /etc/systemd/journald.conf.d/size.conf  # owner policy: no log/data limits
systemctl restart systemd-journald  # picks up the default journald limits
id routewatch >/dev/null 2>&1 || useradd --system --create-home --home-dir /opt/route-watch --shell /usr/sbin/nologin routewatch
mkdir -p /opt/route-watch/app /var/lib/route-watch && chown -R routewatch: /opt/route-watch /var/lib/route-watch
if [ ! -x /usr/local/bin/uv ]; then curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh >/dev/null; fi
ufw allow 22/tcp >/dev/null; ufw delete allow 80/tcp >/dev/null 2>&1 || true; ufw delete allow 443/tcp >/dev/null 2>&1 || true; ufw --force enable >/dev/null
echo "provisioned: $(free -m | awk '/Mem/{print $2}') MB RAM, $(df -h / | awk 'NR==2{print $4}') free, uv $(uv --version)"
