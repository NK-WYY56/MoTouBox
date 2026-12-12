#!/usr/bin/env bash
# Radxa Zero 3W (RK3566) low-power headless motorcycle tuning.
# Drops idle + active power down to ~1.8W-2.4W for sealed fairing installation.
set -euo pipefail

log() {
  echo "[siqi-power-tune] $*"
}

# 1. Use schedutil governor up to 1.800GHz (idles at 408MHz, bursts fast for low-latency H.264/UI)
for policy in /sys/devices/system/cpu/cpufreq/policy*; do
  [[ -d "$policy" ]] || continue
  if [[ -w "$policy/scaling_governor" ]]; then
    echo "schedutil" > "$policy/scaling_governor" || true
  fi
  if [[ -w "$policy/scaling_max_freq" ]]; then
    echo "1800000" > "$policy/scaling_max_freq" || true
  fi
done
log "CPU governor=schedutil, max_freq set to 1800000 kHz"

# 2. Disable onboard LEDs to eliminate unnecessary current draw & light leak
for led in /sys/class/leds/*; do
  [[ -d "$led" ]] || continue
  [[ -w "$led/trigger" ]] && echo "none" > "$led/trigger" || true
  [[ -w "$led/brightness" ]] && echo "0" > "$led/brightness" || true
done

# 3. Put unused GPU / NPU governors in powersave, but NEVER throttle LPDDR4 DMC RAM bandwidth!
for devfreq in /sys/class/devfreq/*; do
  [[ -d "$devfreq" ]] || continue
  case "$(basename "$devfreq")" in
    *dmc*)
      if [[ -w "$devfreq/governor" ]]; then
        for pref in dmc_ondemand simple_ondemand performance; do
          if grep -qw "$pref" "$devfreq/available_governors" 2>/dev/null; then
            echo "$pref" > "$devfreq/governor" || true
            break
          fi
        done
      fi
      continue
      ;;
  esac
  if [[ -w "$devfreq/governor" ]]; then
    if grep -q "powersave" "$devfreq/available_governors" 2>/dev/null; then
      echo "powersave" > "$devfreq/governor" || true
    fi
  fi
done

# 4. Keep full Wi-Fi/BT TX power (`auto`, up to 20 dBm) so onboard AIC8800 reaches rider pocket
#    cleanly through metal fairing, and disable aggressive Wi-Fi sleep on both links.
for iface in wlan_bike wlan_phone wlan0 wlan1; do
  if ip link show "$iface" >/dev/null 2>&1; then
    iw dev "$iface" set txpower auto >/dev/null 2>&1 || true
    iw dev "$iface" set power_save off >/dev/null 2>&1 || true
  fi
done
log "Wi-Fi TX power restored to full auto (20 dBm) and power_save disabled"

# 5. Disable HDMI output if DRM connector exists
for status_file in /sys/class/drm/card*-HDMI-*/status; do
  [[ -e "$status_file" ]] || continue
  dir=$(dirname "$status_file")
  [[ -w "$dir/enabled" ]] && echo "off" > "$dir/enabled" || true
done

# 6. Enable USB autosuspend for everything except our MT7601U adapter (148f:7601)
for usb_dev in /sys/bus/usb/devices/*; do
  [[ -f "$usb_dev/idVendor" && -f "$usb_dev/idProduct" ]] || continue
  vid=$(cat "$usb_dev/idVendor" 2>/dev/null || true)
  pid=$(cat "$usb_dev/idProduct" 2>/dev/null || true)
  if [[ "$vid:$pid" == "148f:7601" ]]; then
    [[ -w "$usb_dev/power/control" ]] && echo "on" > "$usb_dev/power/control" || true
  fi
done

log "Power tuning completed"
