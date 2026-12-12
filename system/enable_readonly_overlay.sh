#!/usr/bin/env bash
# Enables tmpfs OverlayFS on root filesystem so hard ignition-off power cuts never corrupt the TF card.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root (sudo bash $0)"
  exit 1
fi

apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y overlayroot

cat > /etc/overlayroot.conf <<'EOF'
overlayroot="tmpfs:swap=1,recurse=0"
overlayroot_cfgdisk="disabled"
EOF

echo "[siqi] OverlayFS enabled in /etc/overlayroot.conf."
echo "[siqi] Reboot now to enter read-only TF card protection mode."
