"""EasyConn / CarbitLink EC-BTP BLE auto-wakeup client for Kove 450RR 亿联仪表.

Uses the proven zero-DBus HCI passive scanner + L2CAP ATT client from `cluster_ble_navi.py`:
  1. Scans BLE advertisements for EasyConn EC-BTP services (`0x6967`, `0xB360`, `b360-d6d8...`,
     `b363-d6d8...`, plus generic `fff0`/`ffe0`/`1c00` with strict name/RSSI filtering).
  2. Connects L2CAP ATT, discovers write/notify characteristics, enables CCCD, sends
     `0x30 CLIENT_INFO` (phoneType=1, MD5 phoneID) and `0x50 REQUEST_BUILD_NET`.
  3. On `status=0/1` with cluster AP credentials, saves & connects `wlan_bike` automatically
     via callback (`wifi_manager.connect`) and sends `0x51 NETWORKING_STATUS`.
  4. On `0x53` IP report, hands the exact IPv4 straight to `EasyConnClusterServer.hint_dash_ip()`.
  5. While EasyConn Wi-Fi streaming is online, NEVER re-sends `0x50` on BLE reconnect (answers
     only `0x01`/`0x55` clock sync), preventing the Mandao 1 disconnect avalanche.
  6. Blacklists unresponsive or non-EC-BTP MACs for 60s to prevent scan deadlocks.
"""

from __future__ import annotations

import json
import logging
import struct
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .cluster_ble_navi import (
    THINKERRIDE_BLE_CCCD_UUID,
    DirectL2capAttClient,
    _PassiveHciLeObserver,
    is_thinkerride_service_uuid,
    sanitize_cluster_ble_mac,
)
from .easyconn_cluster import (
    ECBTP_ADV_UUID_6967,
    ECBTP_ADV_UUID_B360_SHORT,
    ECBTP_CMD_CAR_INFO_59,
    ECBTP_CMD_CLIENT_INFO,
    ECBTP_CMD_CLOCK_EPOCH,
    ECBTP_CMD_CLOCK_STRING,
    ECBTP_CMD_NETWORKING_STATUS,
    ECBTP_CMD_NOTIFY_CAR_NET_INFO,
    ECBTP_CMD_REQUEST_BUILD_NET,
    ECBTP_CMD_SUPPORT_FUNCTION,
    ECBTP_SERVICE_UUID_B360,
    ECBTP_SERVICE_UUID_B363,
    ECBTP_STATUS_ALREADY_BUILT,
    ECBTP_STATUS_AUTH_PENDING,
    ECBTP_STATUS_PHONE_JOINS_DASH,
    ECBTP_STATUS_USE_PHONE_AP,
    ECBTP_WRITE_UUID_B362,
    EcBtpFrameAssembler,
    EcBtpProtocol,
)

logger = logging.getLogger("siqi.easyconn_ble")

ECBTP_SERVICE_UUID_B364_SCRAMBLED = "0000b364-d6d8-c7ec-bdf0-eab1bfc6bcbc"
ECBTP_ADV_UUID_FFF0 = "0000fff0-0000-1000-8000-00805f9b34fb"
ECBTP_ADV_UUID_FFE0 = "0000ffe0-0000-1000-8000-00805f9b34fb"
ECBTP_SERVICE_UUID_1C00_ED = "00001c00-d102-11e1-9b23-000efb0000c6"
ECBTP_WRITE_UUID_FFF1 = "0000fff1-0000-1000-8000-00805f9b34fb"
ECBTP_WRITE_UUID_FFE1 = "0000ffe1-0000-1000-8000-00805f9b34fb"
ECBTP_WRITE_UUID_1C01 = "00001c01-d102-11e1-9b23-000efb0000c6"

DEDICATED_EASYCONN_UUIDS = frozenset(
    {
        ECBTP_ADV_UUID_6967,
        ECBTP_ADV_UUID_B360_SHORT,
        ECBTP_SERVICE_UUID_B360,
        ECBTP_SERVICE_UUID_B363,
        ECBTP_SERVICE_UUID_B364_SCRAMBLED,
    }
)
GENERIC_HUD_UUIDS = frozenset(
    {
        ECBTP_ADV_UUID_FFF0,
        ECBTP_ADV_UUID_FFE0,
        ECBTP_SERVICE_UUID_1C00_ED,
    }
)
EASYCONN_WRITE_UUIDS = frozenset(
    {
        ECBTP_WRITE_UUID_B362,
        ECBTP_WRITE_UUID_FFF1,
        ECBTP_WRITE_UUID_FFE1,
        ECBTP_WRITE_UUID_1C01,
    }
)
SERVICE_PRIORITY_ORDER = (
    ECBTP_SERVICE_UUID_B360,
    ECBTP_SERVICE_UUID_B363,
    ECBTP_ADV_UUID_B360_SHORT,
    ECBTP_ADV_UUID_6967,
    ECBTP_ADV_UUID_FFF0,
    ECBTP_ADV_UUID_FFE0,
    ECBTP_SERVICE_UUID_1C00_ED,
)


def is_easyconn_dedicated_uuid(uuid_str: Any) -> bool:
    return str(uuid_str or "").strip().lower() in DEDICATED_EASYCONN_UUIDS


def is_easyconn_generic_uuid(uuid_str: Any) -> bool:
    return str(uuid_str or "").strip().lower() in GENERIC_HUD_UUIDS


def is_easyconn_service_uuid(uuid_str: Any) -> bool:
    return is_easyconn_dedicated_uuid(uuid_str) or is_easyconn_generic_uuid(uuid_str)


def is_easyconn_write_uuid(uuid_str: Any) -> bool:
    return str(uuid_str or "").strip().lower() in EASYCONN_WRITE_UUIDS


def is_known_non_projection_ble_name(name: str) -> bool:
    upper = (name or "").strip().upper()
    if not upper:
        return False
    return "FSC-CARKIT" in upper or upper.startswith("GWM") or upper.startswith("LIFAN")


def is_easyconn_ble_name(name: str) -> bool:
    upper = (name or "").strip().upper()
    if not upper or upper.endswith("_BLE"):
        return False
    return (
        "CARBIT" in upper
        or "EASYCONN" in upper
        or "EC-" in upper
        or "450RR" in upper
        or "BT401" in upper
        or "TRINK" in upper
        or "JDY-64A" in upper
        or "PFMOTO" in upper
        or upper.startswith("PF-")
        or upper.startswith("PF_")
        or (upper.startswith("KY") and len(upper) >= 8)
    )


def select_easyconn_ble_candidate(
    devices: Iterable[dict[str, Any]],
    *,
    saved_mac: str = "",
    cooldown_until: Optional[dict[str, float]] = None,
    now_s: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Score & pick the best EC-BTP BLE candidate while ignoring ThinkerRide/non-projection devices."""
    now = time.monotonic() if now_s is None else now_s
    clean_saved = sanitize_cluster_ble_mac(saved_mac)
    cooldowns = cooldown_until or {}
    best_score = -1
    best_dev: Optional[dict[str, Any]] = None

    for dev in devices:
        mac = sanitize_cluster_ble_mac(dev.get("address", ""))
        if not mac or mac == "00:00:00:00:00:00":
            continue
        if cooldowns.get(mac, 0.0) > now:
            continue
        name = str(dev.get("name", "") or "")
        rssi = int(dev.get("rssi", -127))
        uuids = [str(u).lower() for u in (dev.get("uuids") or ())]
        has_ded = any(is_easyconn_dedicated_uuid(u) for u in uuids)
        has_gen = any(is_easyconn_generic_uuid(u) for u in uuids)
        has_uuid = has_ded or has_gen
        is_thinker_only = (not has_uuid) and any(is_thinkerride_service_uuid(u) for u in uuids)
        if is_thinker_only:
            continue

        matches_saved = bool(clean_saved and mac == clean_saved)
        matches_name = is_easyconn_ble_name(name)
        strong_ded = has_ded and rssi > -85
        strong_gen = has_gen and (not is_known_non_projection_ble_name(name)) and (rssi > -85 if matches_name else rssi > -78)
        if not (matches_saved or strong_ded or strong_gen or (matches_name and rssi > -85)):
            continue

        score = 0
        if matches_saved:
            score += 200
        if strong_ded:
            score += 120
        elif strong_gen:
            score += 60
        if matches_name:
            score += 40
        score += max(-100, min(0, rssi)) + 100
        if score > best_score:
            best_score = score
            best_dev = dict(dev, address=mac)
    return best_dev


def choose_easyconn_gatt_handles(
    services: list[tuple[int, int, str]],
    chars_by_service: dict[str, list[tuple[int, int, int, str]]],
) -> dict[str, Any]:
    """Select the preferred EC-BTP / eDrive HUD service, write handle, and notify handle."""
    svc_map = {s[2].lower(): s for s in services}
    selected_uuid = ""
    for cand in SERVICE_PRIORITY_ORDER:
        if cand in svc_map:
            selected_uuid = cand
            break
    if not selected_uuid:
        if ECBTP_SERVICE_UUID_B364_SCRAMBLED in svc_map:
            return {"error": "scrambled_b364", "message": "该仪表使用加密蓝牙服务 b364，暂不支持免 App 自动唤醒，请手动连仪表 Wi-Fi"}
        return {"error": "no_service", "message": "未发现亿联 EC-BTP / eDrive HUD 蓝牙服务"}

    s_start, s_end, _ = svc_map[selected_uuid]
    chars = chars_by_service.get(selected_uuid, [])
    write_cand: Optional[tuple[int, str, bool]] = None  # (val_h, mode, is_exact_uuid)
    notify_cand: Optional[tuple[int, int, int]] = None  # (val_h, props, char_end)

    for idx, (_decl_h, props, val_h, cuuid) in enumerate(chars):
        cu = cuuid.lower()
        next_decl = chars[idx + 1][0] if idx + 1 < len(chars) else (s_end + 1)
        char_end = min(s_end, next_decl - 1)
        if (props & 0x30) and notify_cand is None:
            notify_cand = (val_h, props, char_end)
        if props & 0x0C:
            mode = "command" if (props & 0x04) else "request"
            exact = is_easyconn_write_uuid(cu)
            if write_cand is None or (exact and not write_cand[2]):
                write_cand = (val_h, mode, exact)

    if write_cand is None or notify_cand is None:
        return {"error": "missing_chars", "message": "EC-BTP 服务缺少写/通知特征值"}

    return {
        "error": "",
        "service_uuid": selected_uuid,
        "using_ed_hud": selected_uuid in GENERIC_HUD_UUIDS,
        "write_handle": write_cand[0],
        "write_mode": write_cand[1],
        "notify_handle": notify_cand[0],
        "notify_props": notify_cand[1],
        "notify_end_handle": notify_cand[2],
    }


def clock_string_reply_frame(now_s: Optional[float] = None) -> bytes:
    """0x55 clock reply: ASCII 'dd.MM.yyyy HH:mm:ss:SSS'."""
    ts = time.time() if now_s is None else now_s
    ms = int((ts - int(ts)) * 1000)
    text = time.strftime("%d.%m.%Y %H:%M:%S", time.localtime(ts)) + f":{ms:03d}"
    return EcBtpProtocol.encode_frame(ECBTP_CMD_CLOCK_STRING, text.encode("ascii"))


class EasyConnBleProvisioner:
    """Background EC-BTP BLE auto-wakeup client for EasyConn / CarbitLink clusters."""

    def __init__(
        self,
        *,
        adapter_name: str = "hci0",
        enabled: bool = False,
        store_path: Optional[str | Path] = "/var/lib/siqi/easyconn_ble.json",
        is_cluster_streaming: Optional[Callable[[], bool]] = None,
        is_wifi_connected_to: Optional[Callable[[str], bool]] = None,
        on_dash_wifi_credentials: Optional[Callable[[str, str, bool], None]] = None,
        on_dash_ip_discovered: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._adapter_name = adapter_name or "hci0"
        self._enabled = bool(enabled)
        self._allowed = False
        self._store_path = Path(store_path) if store_path else None
        self._is_cluster_streaming = is_cluster_streaming
        self._is_wifi_connected_to = is_wifi_connected_to
        self._on_dash_wifi_credentials = on_dash_wifi_credentials
        self._on_dash_ip_discovered = on_dash_ip_discovered

        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._phone_uuid = ""
        self._saved_mac = ""
        self._saved_name = ""
        self._saved_ssid = ""
        self._saved_pwd = ""
        self._saved_p2p = False
        self._load_store()

        self._cooldowns: dict[str, float] = {}
        self._scanning = False
        self._connected = False
        self._verified = False
        self._connected_mac = ""
        self._connected_name = ""
        self._last_dash_ip = ""
        self._status_text = "未启用亿联蓝牙唤醒"
        self._last_error = ""
        self._net_ack_sent_for_ssid = ""

    def _load_store(self) -> None:
        if self._store_path and self._store_path.is_file():
            try:
                raw = json.loads(self._store_path.read_text(encoding="utf-8"))
                self._phone_uuid = str(raw.get("phone_uuid", "") or "")
                self._saved_mac = sanitize_cluster_ble_mac(raw.get("ble_mac", ""))
                self._saved_name = str(raw.get("ble_name", "") or "")
                self._saved_ssid = str(raw.get("ssid", "") or "")
                self._saved_pwd = str(raw.get("password", "") or "")
                self._saved_p2p = bool(raw.get("is_p2p", False))
            except Exception as exc:
                logger.debug("EasyConn BLE store load notice: %s", exc)
        if not self._phone_uuid:
            self._phone_uuid = str(uuid.uuid4())
            self._save_store()

    def _save_store(self) -> None:
        if not self._store_path:
            return
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            self._store_path.write_text(
                json.dumps(
                    {
                        "phone_uuid": self._phone_uuid,
                        "ble_mac": self._saved_mac,
                        "ble_name": self._saved_name,
                        "ssid": self._saved_ssid,
                        "password": self._saved_pwd,
                        "is_p2p": self._saved_p2p,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.debug("EasyConn BLE store save notice: %s", exc)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_evt.clear()
            self._thread = threading.Thread(target=self._run_loop, name="EasyConnBleWake", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake_evt.set()
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            changed = self._enabled != bool(enabled)
            self._enabled = bool(enabled)
            if not self._enabled:
                self._status_text = "未启用亿联蓝牙唤醒"
        if changed:
            self._wake_evt.set()

    def set_allowed(self, allowed: bool) -> None:
        with self._lock:
            changed = self._allowed != bool(allowed)
            self._allowed = bool(allowed)
        if changed:
            self._wake_evt.set()

    def request_wake_now(self) -> None:
        self._wake_evt.set()

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "allowed": self._allowed,
                "scanning": self._scanning,
                "connected": self._connected,
                "verified": self._verified,
                "device_mac": self._connected_mac or self._saved_mac,
                "device_name": self._connected_name or self._saved_name,
                "saved_ssid": self._saved_ssid,
                "last_dash_ip": self._last_dash_ip,
                "status_text": self._status_text,
                "last_error": self._last_error,
            }

    def _adapter_index(self) -> int:
        digits = "".join(ch for ch in self._adapter_name if ch.isdigit())
        return int(digits) if digits else 0

    def _should_run(self) -> bool:
        with self._lock:
            return (not self._stop_evt.is_set()) and self._enabled and self._allowed

    def _run_loop(self) -> None:
        while not self._stop_evt.is_set():
            if not self._should_run():
                with self._lock:
                    self._scanning = False
                    self._connected = False
                self._wake_evt.wait(1.0)
                self._wake_evt.clear()
                continue

            try:
                cand = self._scan_for_candidate(timeout_s=8.0)
                if not self._should_run():
                    continue
                if cand is None:
                    with self._lock:
                        if self._saved_mac:
                            self._status_text = f"未扫到亿联仪表 {self._saved_name or self._saved_mac}，重试中..."
                        else:
                            self._status_text = "正在蓝牙扫描亿联仪表（0xB360 / 0x6967）..."
                    self._wake_evt.wait(2.5)
                    self._wake_evt.clear()
                    continue
                self._run_ecbtp_session(cand)
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)[:180]
                    self._connected = False
                    self._scanning = False
                logger.warning("EasyConn BLE wake loop notice: %s", exc)
                self._wake_evt.wait(3.0)
                self._wake_evt.clear()

    def _scan_via_bluez_dbus(self, timeout_s: float = 8.0) -> tuple[bool, Optional[dict[str, Any]]]:
        """Run active BlueZ D-Bus LE discovery (Transport='le') so real EasyConn BLE ads are actually received."""
        try:
            import dbus
        except ImportError:
            return False, None

        adapter_path = f"/org/bluez/{self._adapter_name}"
        pbus: Any = None
        adapter: Any = None
        started = False
        try:
            pbus = dbus.SystemBus(private=True)
            if hasattr(pbus, "set_exit_on_disconnect"):
                try:
                    pbus.set_exit_on_disconnect(False)
                except Exception:
                    pass
            adapter = dbus.Interface(pbus.get_object("org.bluez", adapter_path), "org.bluez.Adapter1")
            om = dbus.Interface(pbus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
            try:
                adapter.SetDiscoveryFilter({"Transport": dbus.String("le")})
            except Exception:
                pass
            try:
                adapter.StartDiscovery()
                started = True
            except Exception as exc:
                if "InProgress" not in str(exc):
                    logger.debug("EasyConn BLE StartDiscovery unavailable (%s); falling back to passive HCI", exc)
                    return False, None

            with self._lock:
                self._scanning = True
                self._status_text = "正在蓝牙扫描亿联仪表..."

            deadline = time.monotonic() + timeout_s
            while self._should_run() and time.monotonic() < deadline:
                objs = om.GetManagedObjects()
                devs: list[dict[str, Any]] = []
                for path, ifaces in objs.items():
                    if not str(path).startswith(adapter_path + "/dev_"):
                        continue
                    props = ifaces.get("org.bluez.Device1")
                    if not props or props.get("Paired"):
                        continue
                    devs.append(
                        {
                            "address": str(props.get("Address", "")),
                            "name": str(props.get("Name", "") or props.get("Alias", "")),
                            "addr_type": str(props.get("AddressType", "public") or "public"),
                            "rssi": int(props.get("RSSI", -127)),
                            "uuids": [str(u).lower() for u in (props.get("UUIDs") or ())],
                            "source": "bluez_le",
                        }
                    )
                cand = select_easyconn_ble_candidate(
                    devs,
                    saved_mac=self._saved_mac,
                    cooldown_until=self._cooldowns,
                    now_s=time.monotonic(),
                )
                if cand is not None:
                    logger.info(
                        "EasyConn BLE discovered candidate: %s [%s] rssi=%s uuids=%s",
                        cand.get("name") or "(unnamed)",
                        cand.get("address"),
                        cand.get("rssi"),
                        cand.get("uuids"),
                    )
                    return True, cand
                time.sleep(0.4)
            return True, None
        except Exception as exc:
            logger.debug("EasyConn BLE D-Bus scan error (%s)", exc)
            return False, None
        finally:
            if started and adapter is not None:
                try:
                    adapter.StopDiscovery()
                except Exception:
                    pass
            if pbus is not None:
                try:
                    pbus.close()
                except Exception:
                    pass
            with self._lock:
                self._scanning = False

    def _scan_for_candidate(self, timeout_s: float = 8.0) -> Optional[dict[str, Any]]:
        dbus_ok, cand = self._scan_via_bluez_dbus(timeout_s=timeout_s)
        if dbus_ok:
            return cand
        scanner = _PassiveHciLeObserver(dev_id=self._adapter_index())
        if not scanner.start():
            with self._lock:
                self._status_text = "BLE 扫描器暂不可用，等待 hci0 就绪..."
            return None
        with self._lock:
            self._scanning = True
            self._status_text = "正在蓝牙扫描亿联仪表..."
        try:
            deadline = time.monotonic() + timeout_s
            while self._should_run() and time.monotonic() < deadline:
                scanner.drain()
                now_s = time.monotonic()
                cand = select_easyconn_ble_candidate(
                    scanner.devices.values(),
                    saved_mac=self._saved_mac,
                    cooldown_until=self._cooldowns,
                    now_s=now_s,
                )
                if cand is not None:
                    return cand
                time.sleep(0.25)
            return None
        finally:
            scanner.close()
            with self._lock:
                self._scanning = False

    def _blacklist_mac(self, mac: str, seconds: float = 60.0) -> None:
        clean = sanitize_cluster_ble_mac(mac)
        if not clean:
            return
        with self._lock:
            self._cooldowns[clean] = time.monotonic() + seconds
            if self._saved_mac == clean:
                self._saved_mac = ""
                self._saved_name = ""
                self._save_store()

    def _is_streaming_now(self) -> bool:
        cb = self._is_cluster_streaming
        if cb is None:
            return False
        try:
            return bool(cb())
        except Exception:
            return False

    def _run_ecbtp_session(self, cand: dict[str, Any]) -> None:
        mac = sanitize_cluster_ble_mac(cand.get("address", ""))
        name = str(cand.get("name", "") or f"EasyConn-{mac}")
        addr_type = str(cand.get("addr_type", "public") or "public")
        client = DirectL2capAttClient()
        assembler = EcBtpFrameAssembler()
        abort = lambda: not self._should_run()

        with self._lock:
            self._status_text = f"正在连接亿联仪表蓝牙 {name}..."
            self._connected_mac = mac
            self._connected_name = name
            self._verified = False
            self._last_error = ""
            self._net_ack_sent_for_ssid = ""

        try:
            client.connect(mac, addr_type=addr_type, timeout_s=7.5, abort_check=abort)
            # Negotiate MTU 247 if supported
            try:
                op, rsp = client._att_exchange(struct.pack("<BH", 0x02, 247), 0x03, abort_check=abort)
                if op == 0x03 and len(rsp) >= 3:
                    client.mtu = max(23, min(247, struct.unpack_from("<H", rsp, 1)[0]))
            except TimeoutError:
                pass

            services = client._discover_primary_services(abort_check=abort)
            chars_by_svc: dict[str, list[tuple[int, int, int, str]]] = {}
            for s_start, s_end, suuid in services:
                su = suuid.lower()
                if is_easyconn_service_uuid(su):
                    chars_by_svc[su] = client._discover_characteristics(s_start, s_end, abort_check=abort)

            sel = choose_easyconn_gatt_handles(services, chars_by_svc)
            if sel.get("error"):
                msg = str(sel.get("message", "未发现 EC-BTP 服务"))
                logger.info("EasyConn BLE skipping %s [%s]: %s", name, mac, msg)
                with self._lock:
                    self._status_text = msg
                if sel["error"] != "scrambled_b364":
                    self._blacklist_mac(mac, 60.0)
                return

            client.write_handle = int(sel["write_handle"])
            client.write_mode = str(sel["write_mode"])
            client.notify_handle = int(sel["notify_handle"])
            n_props = int(sel["notify_props"])
            n_end = int(sel["notify_end_handle"])
            if n_end >= client.notify_handle + 1:
                descs = client._discover_descriptors(client.notify_handle + 1, n_end, abort_check=abort)
                for dh, duuid in descs:
                    if duuid.lower() == THINKERRIDE_BLE_CCCD_UUID:
                        cccd_val = b"\x01\x00" if (n_props & 0x10) else b"\x02\x00"
                        client._att_exchange(struct.pack("<BH", 0x12, dh) + cccd_val, 0x13, abort_check=abort)
                        break

            with self._lock:
                self._connected = True
                self._status_text = f"已连亿联蓝牙 {name}，正在发送 0x30 握手..."

            # 1. Send 0x30 CLIENT_INFO (phoneType=1 prompts cluster to open its own AP!)
            client.write_packets([EcBtpProtocol.client_info_frame(self._phone_uuid, 1)], abort_check=abort)
            handshake_at = time.monotonic()
            build_net_sent = False
            build_net_retries = 0
            last_build_net_at = 0.0
            auth_retries = 0
            next_auth_retry_at = 0.0
            verified = False

            while self._should_run():
                now = time.monotonic()
                streaming = self._is_streaming_now()

                # Trigger 0x50 REQUEST_BUILD_NET 2s after 0x30 if cluster didn't reply yet (NEVER while streaming!)
                if (not streaming) and (not build_net_sent) and (now - handshake_at >= 2.0):
                    build_net_sent = True
                    last_build_net_at = now
                    with self._lock:
                        self._status_text = "正在通过蓝牙唤醒亿联仪表 Wi-Fi..."
                    client.write_packets([EcBtpProtocol.request_build_net_frame()], abort_check=abort)
                elif (not streaming) and build_net_sent and (not verified) and (now - last_build_net_at >= 3.0):
                    if build_net_retries >= 3:
                        logger.info("EasyConn BLE %s [%s] gave 0 EC-BTP replies after 3x 0x50 -> blacklisting 60s", name, mac)
                        self._blacklist_mac(mac, 60.0)
                        return
                    build_net_retries += 1
                    last_build_net_at = now
                    client.write_packets([EcBtpProtocol.request_build_net_frame()], abort_check=abort)
                elif (not streaming) and next_auth_retry_at > 0.0 and now >= next_auth_retry_at:
                    next_auth_retry_at = 0.0
                    last_build_net_at = now
                    client.write_packets([EcBtpProtocol.request_build_net_frame()], abort_check=abort)

                # Once wlan_bike finishes associating to the discovered SSID, send 0x51 NETWORKING_STATUS
                if self._saved_ssid and self._net_ack_sent_for_ssid != self._saved_ssid and self._is_wifi_connected_to:
                    try:
                        if self._is_wifi_connected_to(self._saved_ssid):
                            self._net_ack_sent_for_ssid = self._saved_ssid
                            client.write_packets([EcBtpProtocol.networking_status_frame()], abort_check=abort)
                            logger.info("EasyConn BLE sent 0x51 NETWORKING_STATUS (joined %s)", self._saved_ssid)
                    except Exception:
                        pass

                chunks = client.poll_notifications(timeout_s=0.25)
                for chunk in chunks:
                    for cmd, payload in assembler.append(chunk):
                        if cmd in (ECBTP_CMD_CLIENT_INFO, ECBTP_CMD_SUPPORT_FUNCTION, ECBTP_CMD_CAR_INFO_59):
                            if not verified:
                                verified = True
                                self._mark_verified(mac, name)
                            if (not build_net_sent) and (not self._is_streaming_now()):
                                build_net_sent = True
                                last_build_net_at = time.monotonic()
                                client.write_packets([EcBtpProtocol.request_build_net_frame()], abort_check=abort)
                        elif cmd in (ECBTP_CMD_REQUEST_BUILD_NET, ECBTP_CMD_NETWORKING_STATUS):
                            if cmd == ECBTP_CMD_NETWORKING_STATUS and (not payload or not payload.lstrip().startswith(b"{")):
                                continue
                            if not verified:
                                verified = True
                                self._mark_verified(mac, name)
                            reply = EcBtpProtocol.parse_build_net_reply(payload)
                            if reply is None:
                                continue
                            status = int(reply["status"])
                            if status == ECBTP_STATUS_AUTH_PENDING:
                                if auth_retries < 8:
                                    auth_retries += 1
                                    next_auth_retry_at = time.monotonic() + 0.25
                                else:
                                    with self._lock:
                                        self._status_text = "亿联仪表组网鉴权超时，请确认仪表处于互联界面"
                            elif status in (ECBTP_STATUS_ALREADY_BUILT, ECBTP_STATUS_PHONE_JOINS_DASH):
                                ssid = str(reply.get("ssid", "") or "")
                                pwd = str(reply.get("password", "") or "")
                                is_p2p = bool(reply.get("wifi_direct", False))
                                if ssid:
                                    with self._lock:
                                        self._saved_ssid = ssid
                                        self._saved_pwd = pwd
                                        self._saved_p2p = is_p2p
                                        self._status_text = f"仪表热点已唤醒：{ssid}，正在自动接入 wlan_bike..."
                                        self._save_store()
                                    if self._on_dash_wifi_credentials:
                                        self._on_dash_wifi_credentials(ssid, pwd, is_p2p)
                            elif status == ECBTP_STATUS_USE_PHONE_AP:
                                with self._lock:
                                    self._status_text = "仪表请求外置热点(status=2)；当前双网卡优先直连仪表热点模式"
                                logger.warning("EasyConn cluster returned status=2 (requesting external AP)")
                        elif cmd == ECBTP_CMD_NOTIFY_CAR_NET_INFO:
                            if not verified:
                                verified = True
                                self._mark_verified(mac, name)
                            ip = EcBtpProtocol.parse_dash_ip_from_0x53(payload)
                            if ip:
                                with self._lock:
                                    self._last_dash_ip = ip
                                    self._status_text = f"亿联仪表已上线（IP {ip}），正在握手投屏..."
                                if self._on_dash_ip_discovered:
                                    self._on_dash_ip_discovered(ip)
                        elif cmd == ECBTP_CMD_CLOCK_EPOCH:
                            now_ms = int(time.time() * 1000)
                            tz_off_ms = (-time.altzone if time.daylight else -time.timezone) * 1000
                            client.write_packets([EcBtpProtocol.clock_epoch_reply(now_ms, tz_off_ms)], abort_check=abort)
                        elif cmd == ECBTP_CMD_CLOCK_STRING:
                            client.write_packets([clock_string_reply_frame()], abort_check=abort)
        finally:
            client.close()
            with self._lock:
                self._connected = False

    def _mark_verified(self, mac: str, name: str) -> None:
        with self._lock:
            self._verified = True
            self._saved_mac = mac
            self._saved_name = name
            self._save_store()
        logger.info("Verified EasyConn EC-BTP device: %s [%s]", name, mac)
