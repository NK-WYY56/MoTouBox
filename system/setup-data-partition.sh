#!/usr/bin/env bash
# Configure Motou Box to use a dedicated 128MB ext4 `/data` partition (LABEL=MOTOU_DATA)
# so `/media/root-ro` stays 100% permanently read-only and NEVER needs remount,rw.
#
# Usage (once a 128MB ext4 partition labeled MOTOU_DATA exists on mmcblk1p2):
#   sudo bash /opt/siqi-relay/system/setup-data-partition.sh
set -euo pipefail

PART_DEV=$(blkid -L MOTOU_DATA 2>/dev/null || true)
if [ -z "$PART_DEV" ]; then
  echo "No partition with LABEL=MOTOU_DATA found."
  echo "Tip: On a PC/Mac or Linux host, shrink mmcblk1p1 by 128MB, create ext4 mmcblk1p2 with:"
  echo "  mkfs.ext4 -L MOTOU_DATA /dev/mmcblk1p2"
  echo "Then re-run this script on the board."
  exit 1
fi

mkdir -p /data
if ! mountpoint -q /data; then
  mount "$PART_DEV" /data
fi
mkdir -p /data/persist

# Seed current persistent user configs & relay code into /data/persist
for p in /var/lib/siqi /var/lib/bluetooth /etc/wpa_supplicant/wpa_supplicant.conf /etc/hostapd/hostapd-siqi.conf /etc/hostapd/hostapd.conf /etc/bluetooth/main.conf /opt/siqi-relay; do
  if [ -e "$p" ]; then
    rel="${p#/}"
    mkdir -p "/data/persist/$(dirname "$rel")"
    cp -a "$p" "/data/persist/$rel"
  fi
done

# Ensure /etc/fstab mounts LABEL=MOTOU_DATA at /data
if ! grep -q "LABEL=MOTOU_DATA" /etc/fstab; then
  echo "LABEL=MOTOU_DATA /data ext4 defaults,noatime,nofail,sync 0 2" >> /etc/fstab
fi

# Install and enable early-boot restore unit
cp -f /opt/siqi-relay/system/siqi-data-restore.service /etc/systemd/system/siqi-data-restore.service
systemctl daemon-reload
systemctl enable siqi-data-restore.service
sync
echo "Dedicated /data persistent partition enabled ($PART_DEV). Reboot to activate 100% immutable OS root!"
