"""Live hotspot SSID/password and Bluetooth alias manager for 摩投盒子."""

from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .persist import sync_file_to_overlay_lower
from .state_store import StateStore

logger = logging.getLogger("siqi.hotspot")


class HotspotManager:
    """Safely renames the 5GHz AP (`hostapd`) and Bluetooth (`main.conf` + daemon) in one step."""

    def __init__(
        self,
        state_store: StateStore,
        hostapd_conf: str = "/etc/hostapd/hostapd-siqi.conf",
        bt_main_conf: str = "/etc/bluetooth/main.conf",
        apply_restart_fn: Optional[Callable[[], None]] = None,
    ) -> None:
        self.state_store = state_store
        self.hostapd_conf = Path(hostapd_conf)
        self.bt_main_conf = Path(bt_main_conf)
        self._apply_restart_fn = apply_restart_fn or self._default_restart
        self._lock = threading.Lock()

    @staticmethod
    def validate(box_name: str, wifi_password: str) -> tuple[str, str]:
        name = box_name.strip()
        pwd = wifi_password.strip()
        if not name or len(name.encode("utf-8")) > 24 or any(c in name for c in "\r\n\x00"):
            raise ValueError("设备名称需为 1~24 字节且不能包含换行符")
        if not (8 <= len(pwd.encode("utf-8")) <= 63) or any(c in pwd for c in "\r\n\x00"):
            raise ValueError("热点密码需为 8~63 位字符")
        return name, pwd

    def update_hotspot(self, box_name: str, wifi_password: str) -> dict[str, Any]:
        name, pwd = self.validate(box_name, wifi_password)
        with self._lock:
            self.state_store.update(box_name=name, wifi_password=pwd)
            self._patch_hostapd_conf(name, pwd)
            self._patch_bluetooth_conf(name)
            self._schedule_restart(name)
        logger.info("Updated hotspot & Bluetooth name -> %s", name)
        return {"ok": True, "box_name": name, "wifi_password": pwd, "restarting": True}

    def _patch_hostapd_conf(self, ssid: str, password: str) -> None:
        if not self.hostapd_conf.exists():
            return
        text = self.hostapd_conf.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^ssid=.*$", text, flags=re.MULTILINE):
            text = re.sub(r"^ssid=.*$", lambda _m: f"ssid={ssid}", text, flags=re.MULTILINE)
        else:
            text += f"\nssid={ssid}\n"
        if re.search(r"^wpa_passphrase=.*$", text, flags=re.MULTILINE):
            text = re.sub(
                r"^wpa_passphrase=.*$",
                lambda _m: f"wpa_passphrase={password}",
                text,
                flags=re.MULTILINE,
            )
        else:
            text += f"wpa_passphrase={password}\n"
        tmp = self.hostapd_conf.with_suffix(".conf.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(self.hostapd_conf)
        sync_file_to_overlay_lower(self.hostapd_conf)

    def _patch_bluetooth_conf(self, name: str) -> None:
        if not self.bt_main_conf.exists():
            return
        text = self.bt_main_conf.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^\s*#?\s*Name\s*=.*$", text, flags=re.MULTILINE):
            text = re.sub(
                r"^\s*#?\s*Name\s*=.*$",
                lambda _m: f"Name = {name}",
                text,
                count=1,
                flags=re.MULTILINE,
            )
        elif re.search(r"^\[General\]\s*$", text, flags=re.MULTILINE):
            text = re.sub(
                r"^(\[General\]\s*)$",
                lambda m: f"{m.group(1)}\nName = {name}",
                text,
                count=1,
                flags=re.MULTILINE,
            )
        else:
            text = f"[General]\nName = {name}\n\n" + text
        tmp = self.bt_main_conf.with_suffix(".conf.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(self.bt_main_conf)
        sync_file_to_overlay_lower(self.bt_main_conf)

    def _schedule_restart(self, name: str = "") -> None:
        def _delayed() -> None:
            time.sleep(1.5)
            if self._apply_restart_fn is not None and self._apply_restart_fn != self._default_restart:
                self._apply_restart_fn()
            else:
                self._default_restart(name)

        threading.Thread(target=_delayed, name="HotspotRestart", daemon=True).start()

    @staticmethod
    def _default_restart(name: str = "") -> None:
        if name:
            # Update BlueZ persistent alias & raw HCI local name so scanners see it immediately
            subprocess.run(["bluetoothctl", "system-alias", name], check=False, timeout=5.0)
            subprocess.run(["hciconfig", "hci0", "name", name], check=False, timeout=5.0)
        subprocess.run(["systemctl", "restart", "bluetooth.service"], check=False, timeout=15.0)
        subprocess.run(["systemctl", "restart", "hostapd.service"], check=False, timeout=15.0)
        subprocess.run(["systemctl", "restart", "siqi-relay.service"], check=False, timeout=15.0)
