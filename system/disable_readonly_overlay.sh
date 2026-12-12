#!/usr/bin/env bash
# Disables OverlayFS so you can perform system updates or code upgrades, then re-enable afterward.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root (sudo bash $0)"
  exit 1
fi

if [[ -f /etc/overlayroot.conf ]]; then
  cat > /etc/overlayroot.conf <<'EOF'
overlayroot=""
EOF
fi

echo "[siqi] OverlayFS disabled. If currently booted read-only, reboot now to apply writable root."
echo "[siqi] Remember to run enable_readonly_overlay.sh after finishing updates!"
