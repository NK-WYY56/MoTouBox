#!/usr/bin/env bash
# One-click provisioner for Radxa Zero 3W (Debian Bookworm CLI arm64).
# Installs runtime dependencies, udev dual-WiFi naming, 5GHz AP, power tuning, and siqi-relay daemon.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root: sudo bash $0"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TARGET_DIR="/opt/siqi-relay"

echo "[1/7] Installing system packages..."
apt-get update -qq
DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y \
  python3 python3-libgpiod gpiod \
  python3-cryptography python3-dbus python3-gi gir1.2-glib-2.0 \
  python3-pil fonts-wqy-microhei \
  hostapd dnsmasq avahi-daemon ifupdown \
  iw bluez ffmpeg

# Install standard GStreamer tools/plugins first so a missing Rockchip package never skips them
DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y \
  gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good
# Try installing Rockchip GStreamer MPP/RGA plugin separately (optional if using ffmpeg rkmpp)
DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y gstreamer1.0-rockchip1 \
  || echo "[warn] gstreamer1.0-rockchip1 install failed or not in apt cache; verify with: gst-inspect-1.0 mpph264enc"

echo "[2/7] Deploying relay and system files to $TARGET_DIR..."
mkdir -p "$TARGET_DIR" /var/lib/siqi
rm -rf "$TARGET_DIR/relay" "$TARGET_DIR/system"
cp -r "$REPO_ROOT/relay" "$TARGET_DIR/relay"
cp -r "$REPO_ROOT/system" "$TARGET_DIR/system"

echo "[3/7] Installing udev dual-WiFi naming rules..."
install -m 0644 "$SCRIPT_DIR/99-siqi-wifi.rules" /etc/udev/rules.d/99-siqi-wifi.rules
udevadm control --reload-rules || true

echo "[4/7] Configuring 5GHz phone AP (wlan_phone = 192.168.50.1/24)..."
install -m 0644 "$SCRIPT_DIR/hostapd-siqi.conf" /etc/hostapd/hostapd-siqi.conf
ln -sf /etc/hostapd/hostapd-siqi.conf /etc/hostapd/hostapd.conf
install -m 0644 "$SCRIPT_DIR/dnsmasq-siqi.conf" /etc/dnsmasq.d/siqi.conf
if [[ -f /etc/default/hostapd ]]; then
  sed -i 's|^#\?DAEMON_CONF=.*|DAEMON_CONF="/etc/hostapd/hostapd-siqi.conf"|' /etc/default/hostapd
fi

# Prevent NetworkManager from taking over wlan_phone (hostapd) or wlan_bike (wpa_supplicant/ifupdown)
mkdir -p /etc/NetworkManager/conf.d
cat > /etc/NetworkManager/conf.d/99-siqi-unmanaged.conf <<'EOF'
[keyfile]
unmanaged-devices=interface-name:wlan_phone;interface-name:wlan_bike
EOF

mkdir -p /etc/network/interfaces.d
cat > /etc/network/interfaces.d/siqi-ap <<'EOF'
allow-hotplug wlan_phone
iface wlan_phone inet static
    address 192.168.50.1
    netmask 255.255.255.0
EOF

cat > /etc/network/interfaces.d/siqi-bike <<'EOF'
allow-hotplug wlan_bike
iface wlan_bike inet dhcp
    wpa-conf /etc/wpa_supplicant/wpa_supplicant.conf
EOF

echo "[5/7] Deploying low-power tuning script and systemd services..."
install -m 0755 "$SCRIPT_DIR/power_tune.sh" /usr/local/bin/siqi-power-tune.sh
install -m 0644 "$SCRIPT_DIR/siqi-power-tune.service" /etc/systemd/system/siqi-power-tune.service
install -m 0644 "$SCRIPT_DIR/siqi-bt-hci.service" /etc/systemd/system/siqi-bt-hci.service
install -m 0644 "$SCRIPT_DIR/siqi-relay.service" /etc/systemd/system/siqi-relay.service

echo "[6/7] Configuring Avahi mDNS announcement for CarLife / AirPlay discovery..."
if [[ -f /etc/avahi/avahi-daemon.conf ]]; then
  sed -i -E 's/^#?\s*use-ipv4=.*/use-ipv4=yes/' /etc/avahi/avahi-daemon.conf
  sed -i -E 's/^#?\s*use-ipv6=.*/use-ipv6=no/' /etc/avahi/avahi-daemon.conf
  if grep -qE '^#?\s*allow-interfaces=' /etc/avahi/avahi-daemon.conf; then
    sed -i -E 's/^#?\s*allow-interfaces=.*/allow-interfaces=wlan_phone/' /etc/avahi/avahi-daemon.conf
  else
    sed -i '/^\[server\]/a allow-interfaces=wlan_phone' /etc/avahi/avahi-daemon.conf
  fi
  if grep -qE '^#?\s*publish-aaaa-on-ipv4=' /etc/avahi/avahi-daemon.conf; then
    sed -i -E 's/^#?\s*publish-aaaa-on-ipv4=.*/publish-aaaa-on-ipv4=no/' /etc/avahi/avahi-daemon.conf
  else
    sed -i '/^\[publish\]/a publish-aaaa-on-ipv4=no' /etc/avahi/avahi-daemon.conf
  fi
fi
mkdir -p /etc/avahi/services
cat > /etc/avahi/services/siqi-carplay.service <<'EOF'
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">Kove-450RR-CarPlay</name>
  <service>
    <type>_airplay._tcp</type>
    <port>7000</port>
    <txt-record>deviceid=58:55:CA:45:04:50</txt-record>
    <txt-record>features=0x5A7FFFF7,0x1E</txt-record>
    <txt-record>model=Kove-450RR-CarPlay</txt-record>
  </service>
</service-group>
EOF

echo "[7/7] Enabling services..."
systemctl daemon-reload
systemctl unmask hostapd || true
if [[ -f /lib/systemd/system/rsetup-aic8800-reset@.service ]]; then
  echo "[info] Detected Radxa rsetup-aic8800-reset@ / rsetup-hciattach@ttyS1; masking siqi-bt-hci.service to avoid /dev/ttyS1 conflict"
  sed -i 's/siqi-bt-hci.service //' /etc/systemd/system/siqi-relay.service
  systemctl disable --now siqi-bt-hci.service 2>/dev/null || true
  rm -f /etc/systemd/system/siqi-bt-hci.service
  systemctl mask siqi-bt-hci.service
  systemctl daemon-reload
  systemctl enable bluetooth.service hostapd dnsmasq avahi-daemon siqi-power-tune.service siqi-relay.service
else
  systemctl enable siqi-power-tune.service siqi-bt-hci.service bluetooth.service hostapd dnsmasq avahi-daemon siqi-relay.service
fi

echo ""
echo "=== Setup complete! ==="
echo "Next:"
echo "  1. Plug in MT7601U USB Wi-Fi dongle and reboot so udev assigns wlan_bike & wlan_phone."
echo "  2. Connect wlan_bike to your Kove 450RR cluster Wi-Fi once with nmcli."
echo "  3. Bench test GPIO with: cd /opt/siqi-relay && sudo python3 -m relay.main --test-gpio"
echo "  4. Once tested, run: sudo bash $SCRIPT_DIR/enable_readonly_overlay.sh && sudo reboot"
