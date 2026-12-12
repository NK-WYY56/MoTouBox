"""BlueZ GATT client pushing CarPlay RouteGuidance to Kove 450RR (ThinkerRide CQKY BLE)."""

from __future__ import annotations

import ctypes
import errno
import json
import logging
import math
import os
import re
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger("siqi.cluster_ble")

THINKERRIDE_BLE_SERVICE_UUID = "0000e0ff-3c17-d293-8e48-14fe2e4da212"
THINKERRIDE_BLE_SERVICE_UUIDS = frozenset(
    {
        "0000e0ff-3c17-d293-8e48-14fe2e4da212",
        "0000e0ff-3c17-d293-8e48-14fe2e4da213",
        "0000e0ff-3d17-d293-8e48-14fe2e4da212",
        "0000e0ff-3e17-d293-8e48-14fe2e4da212",
        "0000e0ff-4017-d293-8e48-14fe2e4da212",
        "0000e0ff-5817-d293-8e48-14fe2e4da212",
        "0000e0ff-5817-d293-8e48-14fe2e4da213",
        "0000d0ff-3c17-d293-8e48-14fe2e4da212",
    }
)
THINKERRIDE_BLE_UART_FALLBACK_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"
THINKERRIDE_BLE_WRITE_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"
THINKERRIDE_BLE_NOTIFY_UUID = "0000ffe2-0000-1000-8000-00805f9b34fb"
THINKERRIDE_BLE_CCCD_UUID = "00002902-0000-1000-8000-00805f9b34fb"

_THINKERRIDE_E0FF_RE = re.compile(r"^0000e0ff-[0-9a-f]{4}-d293-8e48-14fe2e4da21[0-9a-f]$")

VALID_BLE_NAVI_PROTOS = ("auto", "new", "old")
BYTECAT_MAX_CHUNK_BYTES = 100
BYTECAT_PACKET_BYTES = 104
MAC_RE = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
_MAC_HEX12_RE = re.compile(r"^[0-9A-Fa-f]{12}$")

# Linux BlueZ socket / HCI / L2CAP ATT constants (also safe on macOS for unit tests)
AF_BLUETOOTH = 31
SOCK_RAW = 3
SOCK_SEQPACKET = 5
BTPROTO_L2CAP = 0
BTPROTO_HCI = 1
SOL_HCI = 0
HCI_FILTER = 2
HCI_CHANNEL_RAW = 0
SOL_BLUETOOTH = 274
BT_SECURITY = 4
BT_SECURITY_LOW = 1
BT_SECURITY_MEDIUM = 2
BT_SECURITY_HIGH = 3
ATT_CID = 4
BDADDR_BREDR = 0
BDADDR_LE_PUBLIC = 1
BDADDR_LE_RANDOM = 2


def is_thinkerride_service_uuid(uuid_str: Any) -> bool:
    """Return True if UUID belongs to the ThinkerRide / SiQi cluster BLE service family."""
    clean = str(uuid_str or "").strip().lower()
    if not clean:
        return False
    return (clean in THINKERRIDE_BLE_SERVICE_UUIDS) or bool(_THINKERRIDE_E0FF_RE.match(clean))


def sanitize_cluster_ble_mac(mac: Any) -> str:
    """Normalize a cluster BLE MAC address (`:`, `-`, or bare 12-hex) to XX:XX:XX:XX:XX:XX."""
    if not isinstance(mac, str):
        return ""
    raw = mac.strip().upper()
    if not raw:
        return ""
    if "-" in raw and ":" not in raw:
        raw = raw.replace("-", ":")
    elif _MAC_HEX12_RE.match(raw):
        raw = ":".join(raw[i : i + 2] for i in range(0, 12, 2))
    return raw if MAC_RE.match(raw) else ""


def is_cluster_ble_device(
    alias: str = "",
    uuids: Iterable[str] = (),
    address: str = "",
    saved_mac: str = "",
) -> bool:
    """Return True if a BlueZ device represents the Kove/ThinkerRide cluster BLE peripheral."""
    for u in (uuids or ()):
        if is_thinkerride_service_uuid(u):
            return True
    clean_alias = str(alias or "").strip().upper()
    if clean_alias.startswith("CQKY_"):
        return True
    clean_saved = sanitize_cluster_ble_mac(saved_mac)
    clean_addr = sanitize_cluster_ble_mac(address)
    if clean_saved and clean_addr and clean_addr == clean_saved:
        return True
    return False


def uuid_bytes_le_to_str(raw: bytes) -> str:
    """Convert little-endian 2-byte or 16-byte BLE UUID bytes into a canonical lowercase string."""
    if len(raw) == 2:
        u16 = struct.unpack_from("<H", raw, 0)[0]
        return f"{u16:08x}-0000-1000-8000-00805f9b34fb"
    if len(raw) == 16:
        b = raw[::-1]
        h = b.hex()
        return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"
    return ""


def parse_ble_ad_structures(ad_data: bytes) -> dict[str, Any]:
    """Parse Bluetooth GAP AD structures (flags, local name, 16/128-bit UUIDs, mfg_id)."""
    flags: Optional[int] = None
    complete_name = ""
    short_name = ""
    uuids: list[str] = []
    seen_uuids: set[str] = set()
    mfg_id: Optional[int] = None

    idx = 0
    total = len(ad_data)
    while idx < total:
        length = ad_data[idx]
        idx += 1
        if length == 0:
            break
        if idx + length > total:
            break
        ad_type = ad_data[idx]
        payload = ad_data[idx + 1 : idx + length]
        idx += length

        if ad_type == 0x01 and len(payload) >= 1:
            flags = int(payload[0])
        elif ad_type == 0x09:
            txt = payload.decode("utf-8", errors="replace").rstrip("\x00").strip()
            if txt:
                complete_name = txt
        elif ad_type == 0x08:
            txt = payload.decode("utf-8", errors="replace").rstrip("\x00").strip()
            if txt:
                short_name = txt
        elif ad_type in (0x02, 0x03):
            for off in range(0, len(payload) - 1, 2):
                u = uuid_bytes_le_to_str(payload[off : off + 2])
                if u and u not in seen_uuids:
                    seen_uuids.add(u)
                    uuids.append(u)
        elif ad_type in (0x06, 0x07):
            for off in range(0, len(payload) - 15, 16):
                u = uuid_bytes_le_to_str(payload[off : off + 16])
                if u and u not in seen_uuids:
                    seen_uuids.add(u)
                    uuids.append(u)
        elif ad_type == 0xFF and len(payload) >= 2:
            mfg_id = int(struct.unpack_from("<H", payload, 0)[0])

    return {
        "flags": flags,
        "name": complete_name or short_name,
        "uuids": uuids,
        "mfg_id": mfg_id,
    }


def _hci_addr_type_str(raw_addr_type: int) -> str:
    return "random" if int(raw_addr_type) in (1, 3) else "public"


def _signed_i8(val: int) -> int:
    v = int(val) & 0xFF
    return v - 256 if v > 127 else v


def parse_hci_le_adv_packet(pkt: bytes) -> list[dict[str, Any]]:
    """Parse raw HCI LE Meta Event (`0x04 0x3E`) Legacy (`0x02`) & Extended (`0x0D`) adv reports."""
    if not isinstance(pkt, (bytes, bytearray)) or len(pkt) < 5:
        return []
    if pkt[0] != 0x04 or pkt[1] != 0x3E:
        return []

    subevent = pkt[3]
    num_reports = pkt[4]
    if num_reports == 0:
        return []

    reports: list[dict[str, Any]] = []
    pos = 5
    total = len(pkt)

    if subevent == 0x02:
        for _ in range(num_reports):
            if pos + 9 > total:
                break
            raw_addr_type = pkt[pos + 1]
            addr = ":".join(f"{b:02X}" for b in reversed(pkt[pos + 2 : pos + 8]))
            dlen = pkt[pos + 8]
            if pos + 10 + dlen > total:
                break
            ad_data = bytes(pkt[pos + 9 : pos + 9 + dlen])
            rssi = _signed_i8(pkt[pos + 9 + dlen])
            if rssi == 127:
                rssi = -127
            parsed = parse_ble_ad_structures(ad_data)
            reports.append(
                {
                    "address": addr,
                    "addr_type": _hci_addr_type_str(raw_addr_type),
                    "rssi": rssi,
                    "name": parsed["name"],
                    "uuids": parsed["uuids"],
                    "flags": parsed["flags"],
                    "mfg_id": parsed["mfg_id"],
                }
            )
            pos += 10 + dlen
    elif subevent == 0x0D:
        for _ in range(num_reports):
            if pos + 24 > total:
                break
            raw_addr_type = pkt[pos + 2]
            addr = ":".join(f"{b:02X}" for b in reversed(pkt[pos + 3 : pos + 9]))
            rssi = _signed_i8(pkt[pos + 13])
            if rssi == 127:
                rssi = -127
            dlen = pkt[pos + 23]
            if pos + 24 + dlen > total:
                break
            if raw_addr_type != 0xFF:
                ad_data = bytes(pkt[pos + 24 : pos + 24 + dlen])
                parsed = parse_ble_ad_structures(ad_data)
                reports.append(
                    {
                        "address": addr,
                        "addr_type": _hci_addr_type_str(raw_addr_type),
                        "rssi": rssi,
                        "name": parsed["name"],
                        "uuids": parsed["uuids"],
                        "flags": parsed["flags"],
                        "mfg_id": parsed["mfg_id"],
                    }
                )
            pos += 24 + dlen

    return reports


def pack_sockaddr_l2(
    mac: str,
    cid: int = ATT_CID,
    bdaddr_type: int = BDADDR_LE_PUBLIC,
) -> bytes:
    """Pack a 14-byte Linux `struct sockaddr_l2` for `BTPROTO_L2CAP`."""
    clean = sanitize_cluster_ble_mac(mac) or "00:00:00:00:00:00"
    mac_le = bytes(reversed([int(part, 16) for part in clean.split(":")]))
    return struct.pack("<HH6sHBB", AF_BLUETOOTH, 0, mac_le, int(cid) & 0xFFFF, int(bdaddr_type) & 0xFF, 0)


def pack_sockaddr_hci(dev_id: int, channel: int = HCI_CHANNEL_RAW) -> bytes:
    """Pack a 6-byte Linux `struct sockaddr_hci` for `BTPROTO_HCI`."""
    return struct.pack("<HHH", AF_BLUETOOTH, int(dev_id) & 0xFFFF, int(channel) & 0xFFFF)


def pack_hci_le_meta_filter() -> bytes:
    """Pack a 16-byte Linux `struct hci_filter` capturing `HCI_EVENT_PKT` + `EVT_LE_META_EVENT`."""
    return struct.pack("<IIIHH", 1 << 4, 0, 1 << (0x3E - 32), 0, 0)


def parse_att_read_by_group_rsp(pdu: bytes) -> list[tuple[int, int, str]]:
    """Parse ATT `Read By Group Type Response` (opcode `0x11`) into `(start_h, end_h, uuid)`."""
    if not isinstance(pdu, (bytes, bytearray)) or len(pdu) < 2 or pdu[0] != 0x11:
        return []
    entry_len = pdu[1]
    if entry_len not in (6, 20):
        return []
    out: list[tuple[int, int, str]] = []
    pos = 2
    while pos + entry_len <= len(pdu):
        start_h, end_h = struct.unpack_from("<HH", pdu, pos)
        uuid_str = uuid_bytes_le_to_str(bytes(pdu[pos + 4 : pos + entry_len]))
        out.append((start_h, end_h, uuid_str))
        pos += entry_len
    return out


def parse_att_read_by_type_chars(pdu: bytes) -> list[tuple[int, int, int, str]]:
    """Parse ATT `Read By Type Response` (opcode `0x09`) for `0x2803` characteristics."""
    if not isinstance(pdu, (bytes, bytearray)) or len(pdu) < 2 or pdu[0] != 0x09:
        return []
    entry_len = pdu[1]
    if entry_len not in (7, 21):
        return []
    out: list[tuple[int, int, int, str]] = []
    pos = 2
    while pos + entry_len <= len(pdu):
        decl_h, props, val_h = struct.unpack_from("<HBH", pdu, pos)
        uuid_str = uuid_bytes_le_to_str(bytes(pdu[pos + 5 : pos + entry_len]))
        out.append((decl_h, props, val_h, uuid_str))
        pos += entry_len
    return out


def parse_att_find_info_rsp(pdu: bytes) -> list[tuple[int, str]]:
    """Parse ATT `Find Information Response` (opcode `0x05`) into `(handle, uuid)`."""
    if not isinstance(pdu, (bytes, bytearray)) or len(pdu) < 2 or pdu[0] != 0x05:
        return []
    fmt = pdu[1]
    if fmt == 1:
        step = 4
    elif fmt == 2:
        step = 18
    else:
        return []
    out: list[tuple[int, str]] = []
    pos = 2
    while pos + step <= len(pdu):
        handle = struct.unpack_from("<H", pdu, pos)[0]
        uuid_str = uuid_bytes_le_to_str(bytes(pdu[pos + 2 : pos + step]))
        out.append((handle, uuid_str))
        pos += step
    return out


def encode_bytecat_packets(
    payload_obj: dict[str, Any] | str,
    seq_start: int = 0,
) -> tuple[list[bytes], int]:
    """Encode a ThinkerRide BLE JSON message into fixed 104-byte ByteCat write packets.

    Matches `d93.a` + `ji.b` + `ji.l` + `go1.e` in the official ThinkerRide app:
      raw = utf8(json)
      sum8 = sum(raw) & 0xFF
      payload = raw + bytes([((sum8 & 0xF0) >> 4) | 0x80, (sum8 & 0x0F) | 0x80, 0x00])
      Each <=100B slice is wrapped as: 0xFE | >H seq | slice | 0xFF | zero-pad to 104B.
    """
    if isinstance(payload_obj, str):
        json_str = payload_obj
    else:
        json_str = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":"))
    raw = json_str.encode("utf-8")
    checksum = sum(raw) & 0xFF
    chk_hi = ((checksum & 0xF0) >> 4) | 0x80
    chk_lo = (checksum & 0x0F) | 0x80
    framed = raw + bytes((chk_hi, chk_lo, 0))

    packets: list[bytes] = []
    seq = int(seq_start) & 0xFFFF
    for offset in range(0, len(framed), BYTECAT_MAX_CHUNK_BYTES):
        chunk = framed[offset : offset + BYTECAT_MAX_CHUNK_BYTES]
        pkt = bytearray(BYTECAT_PACKET_BYTES)
        pkt[0] = 0xFE
        struct.pack_into(">H", pkt, 1, seq)
        pkt[3 : 3 + len(chunk)] = chunk
        pkt[3 + len(chunk)] = 0xFF
        packets.append(bytes(pkt))
        seq = (seq + 1) & 0xFFFF
    return packets, seq


def parse_thinkerride_version_kv(version_str: Any) -> dict[str, str]:
    """Parse ThinkerRide `msg_id=13` underscore-delimited `K=V` version metadata."""
    if not isinstance(version_str, str) or not version_str.strip():
        return {}
    out: dict[str, str] = {}
    for token in version_str.strip().split("_"):
        if "=" not in token:
            continue
        k, v = token.split("=", 1)
        key = k.strip()
        if key:
            out[key] = v.strip()
    return out


class JsonStreamAssembler:
    """Thread-safe streaming extractor for fragmented UTF-8 JSON objects from BLE notify."""

    def __init__(self, max_buffer_bytes: int = 16384) -> None:
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._max_buffer_bytes = max(1024, int(max_buffer_bytes))

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()

    def feed(self, data: bytes) -> list[str]:
        if not data:
            return []
        with self._lock:
            self._buf.extend(data)
            if len(self._buf) > self._max_buffer_bytes:
                # Discard oldest bytes while trying to keep a trailing partial JSON frame
                last_open = self._buf.rfind(b"{")
                if last_open > 0:
                    del self._buf[:last_open]
                if len(self._buf) > self._max_buffer_bytes:
                    self._buf.clear()
                    return []

            out: list[str] = []
            depth = 0
            start_idx = -1
            in_str = False
            escaped = False
            consumed = 0

            for idx, b in enumerate(self._buf):
                if start_idx < 0:
                    if b == 0x7B:  # '{'
                        start_idx = idx
                        depth = 1
                        in_str = False
                        escaped = False
                    else:
                        consumed = idx + 1
                    continue

                if escaped:
                    escaped = False
                    continue
                if in_str:
                    if b == 0x5C:  # '\\'
                        escaped = True
                    elif b == 0x22:  # '"'
                        in_str = False
                    continue
                if b == 0x22:  # '"'
                    in_str = True
                elif b == 0x7B:  # '{'
                    depth += 1
                elif b == 0x7D:  # '}'
                    depth -= 1
                    if depth == 0:
                        raw_obj = bytes(self._buf[start_idx : idx + 1])
                        out.append(raw_obj.decode("utf-8", errors="replace"))
                        start_idx = -1
                        consumed = idx + 1

            if consumed > 0:
                del self._buf[:consumed]
            return out


def _clean_road_text(text: str, *, fallback: str = "", max_len: int = 64) -> str:
    clean = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    if not clean:
        clean = fallback
    return clean[:max_len]


def _format_km_floor(meters: int) -> str:
    """Format >=1000m turn distance matching Android `c11.f` (`Math.floor(m/1000*10)/10`)."""
    val = math.floor((float(meters) / 1000.0) * 10.0) / 10.0
    return f"{val:.1f}"


def _format_km_round(meters: int) -> str:
    """Format >=1000m remaining path distance matching Android `DecimalFormat("#.0")`."""
    return f"{float(meters) / 1000.0:.1f}"


def format_ble_navi_payload(
    turn_icon: int,
    next_road: str,
    current_road: str = "",
    turn_dist_m: int = 0,
    total_dist_m: int = 0,
    remain_time_s: int = 0,
    *,
    proto: str = "new",
    arrival_epoch_s: Optional[int] = None,
    retain_rate: int = 0,
    now_epoch_s: Optional[int] = None,
) -> dict[str, Any]:
    """Build ThinkerRide simple-navi JSON payload (`new`: msg_id=27 NAVI; `old`: msg_id=1)."""
    icon = max(0, int(turn_icon))
    turn_m = max(0, int(turn_dist_m))
    total_m = max(0, int(total_dist_m))
    rem_s = max(0, int(remain_time_s))
    rate = max(0, min(int(retain_rate), 100))
    next_clean = _clean_road_text(next_road, fallback="前方路口")
    cur_clean = _clean_road_text(current_road, fallback=next_clean)

    if proto == "old":
        return {
            "msg_id": 1,
            "icon": icon,
            "next_road": next_clean,
            "cur_retain_distance": turn_m,
            "path_retain_distance": total_m,
            "remain_time": rem_s,
        }

    if turn_m < 1000:
        cur_str = str(turn_m)
        cur_unit = 0
    else:
        cur_str = _format_km_floor(turn_m)
        cur_unit = 1

    if total_m < 1000:
        path_str = str(total_m)
        path_unit = 0
    else:
        path_str = _format_km_round(total_m)
        path_unit = 1

    if arrival_epoch_s is not None and int(arrival_epoch_s) > 0:
        eta_epoch = int(arrival_epoch_s)
    else:
        base_now = int(now_epoch_s) if now_epoch_s is not None else int(time.time())
        eta_epoch = base_now + rem_s

    return {
        "msg_id": 27,
        "func": "NAVI",
        "act": 3,
        "icon": icon,
        "next_road": next_clean,
        "cur_road": cur_clean,
        "retain_rate": rate,
        "cur_retain_distance": cur_str,
        "cur_unittype": cur_unit,
        "path_retain_distance": path_str,
        "path_cur_unittype": path_unit,
        "cur_retain_time": rem_s,
        "remain_time": eta_epoch,
    }


def build_ble_end_navi_payload() -> dict[str, Any]:
    """Build ThinkerRide simple-navi termination payload (`c11.e`)."""
    return {"msg_id": 15}


def build_ble_lane_clear_payload(proto: str = "new") -> dict[str, Any]:
    """Build ThinkerRide onStartNavi lane-clear payload (`wm0$d.m1` -> `t.b` -> `t.c`/`t.d`)."""
    if proto == "old":
        return {"msg_id": 5}
    return {"msg_id": 27, "func": "NAVI", "act": 4, "list_lane": []}


def build_ble_time_payload(
    tag: int = -1,
    now_struct: Optional[time.struct_time] = None,
) -> dict[str, Any]:
    """Build ThinkerRide BLE clock sync / `msg_id=10 item=4` reply (`c11.f0`)."""
    ts_str = time.strftime("%Y-%m-%d %H:%M:%S", now_struct or time.localtime())
    return {"msg_id": 11, "time": ts_str, "tag": int(tag)}


def has_stored_ble_ltk(
    local_mac: str,
    peer_mac: str,
    bt_root: str = "/var/lib/bluetooth",
) -> bool:
    """Return True if BlueZ storage already holds a BLE `[LongTermKey]` for `peer_mac`."""
    clean_local = sanitize_cluster_ble_mac(local_mac)
    clean_peer = sanitize_cluster_ble_mac(peer_mac)
    if not clean_local or not clean_peer:
        return False
    info_path = os.path.join(bt_root, clean_local, clean_peer, "info")
    try:
        with open(info_path, "r", encoding="utf-8", errors="ignore") as fh:
            return "[LongTermKey]" in fh.read()
    except OSError:
        return False


def build_ble_handshake_payloads(
    stage: str,
    *,
    box_name: str = "KOVE",
    clock_synced: bool = False,
    now_struct: Optional[time.struct_time] = None,
) -> list[dict[str, Any]]:
    """Return initial or post-version ThinkerRide BLE handshake payloads (never sends mirror start)."""
    if stage == "init":
        return [
            {"msg_id": 13},
            {"msg_id": 27, "func": "TUC", "act": "GET"},
            {"msg_id": 27, "func": "PAIR", "act": "get_pairinfo"},
        ]
    if stage == "post_version":
        msgs: list[dict[str, Any]] = []
        if clock_synced:
            msgs.append(build_ble_time_payload(tag=-1, now_struct=now_struct))
        msgs.append({"msg_id": 24, "unique_info": (box_name or "KOVE")[:24]})
        msgs.append({"msg_id": 26})
        return msgs
    raise ValueError(f"Unknown ThinkerRide BLE handshake stage: {stage!r}")


_LIBC_LOCK = threading.Lock()
_LIBC_INSTANCE: Any = None


def _load_linux_libc() -> Any:
    """Load libc with explicit socket/bind/connect/setsockopt/getsockopt signatures for Linux ARM64."""
    global _LIBC_INSTANCE
    with _LIBC_LOCK:
        if _LIBC_INSTANCE is not None:
            return _LIBC_INSTANCE
        libc = ctypes.CDLL(None, use_errno=True)
        libc.socket.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        libc.socket.restype = ctypes.c_int
        libc.bind.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        libc.bind.restype = ctypes.c_int
        libc.connect.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        libc.connect.restype = ctypes.c_int
        libc.setsockopt.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        libc.setsockopt.restype = ctypes.c_int
        libc.getsockopt.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        libc.getsockopt.restype = ctypes.c_int
        _LIBC_INSTANCE = libc
        return libc


class _PassiveHciLeObserver:
    """Read-only raw HCI LE Meta Event observer (never transmits HCI commands)."""

    def __init__(self, dev_id: int = 0) -> None:
        self._dev_id = max(0, int(dev_id))
        self._fd: Optional[int] = None
        self.devices: dict[str, dict[str, Any]] = {}

    def start(self) -> bool:
        self.close()
        if sys.platform != "linux":
            return False
        try:
            libc = _load_linux_libc()
            fd = int(libc.socket(AF_BLUETOOTH, SOCK_RAW, BTPROTO_HCI))
            if fd < 0:
                err = ctypes.get_errno()
                logger.debug("Passive HCI socket open failed: %s", os.strerror(err))
                return False
            addr = pack_sockaddr_hci(self._dev_id, HCI_CHANNEL_RAW)
            addr_buf = ctypes.create_string_buffer(addr, len(addr))
            if libc.bind(fd, addr_buf, len(addr)) < 0:
                err = ctypes.get_errno()
                os.close(fd)
                logger.debug("Passive HCI bind failed: %s", os.strerror(err))
                return False
            flt = pack_hci_le_meta_filter()
            flt_buf = ctypes.create_string_buffer(flt, len(flt))
            if libc.setsockopt(fd, SOL_HCI, HCI_FILTER, flt_buf, len(flt)) < 0:
                err = ctypes.get_errno()
                os.close(fd)
                logger.debug("Passive HCI filter setsockopt failed: %s", os.strerror(err))
                return False
            os.set_blocking(fd, False)
            self._fd = fd
            return True
        except Exception as exc:
            logger.debug("Passive HCI observer init skipped: %s", exc)
            self.close()
            return False

    def drain(self) -> list[dict[str, Any]]:
        """Read all buffered LE advertising reports and update `self.devices`."""
        if self._fd is None:
            return []
        updated: list[dict[str, Any]] = []
        for _ in range(128):
            try:
                pkt = os.read(self._fd, 1024)
            except BlockingIOError:
                break
            except OSError:
                break
            if not pkt:
                break
            for rep in parse_hci_le_adv_packet(pkt):
                addr = sanitize_cluster_ble_mac(rep.get("address", ""))
                if not addr or addr == "00:00:00:00:00:00":
                    continue
                cur = self.devices.get(addr)
                if cur is None:
                    cur = {
                        "address": addr,
                        "name": "",
                        "addr_type": rep.get("addr_type") or "public",
                        "rssi": int(rep.get("rssi", -127)),
                        "uuids": [],
                        "flags": rep.get("flags"),
                        "mfg_id": rep.get("mfg_id"),
                        "source": "hci_raw",
                    }
                    self.devices[addr] = cur
                if rep.get("name"):
                    cur["name"] = str(rep["name"])
                if rep.get("addr_type"):
                    cur["addr_type"] = str(rep["addr_type"])
                cur["rssi"] = int(rep.get("rssi", cur["rssi"]))
                if rep.get("flags") is not None:
                    cur["flags"] = rep["flags"]
                if rep.get("mfg_id") is not None:
                    cur["mfg_id"] = rep["mfg_id"]
                existing_uuids = set(cur["uuids"])
                for u in rep.get("uuids") or ():
                    if u not in existing_uuids:
                        existing_uuids.add(u)
                        cur["uuids"].append(u)
                updated.append(cur)
        return updated

    def close(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is not None and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class DirectL2capAttClient:
    """Direct Linux BLE GATT client over `BTPROTO_L2CAP` ATT fixed channel (`CID=4`)."""

    def __init__(self) -> None:
        self.fd: Optional[int] = None
        self.mtu: int = 23
        self.peer_mac: str = ""
        self.addr_type: str = "public"
        self.security_level: int = BT_SECURITY_LOW
        self.write_handle: int = 0
        self.write_mode: str = "command"
        self.notify_handle: int = 0
        self.cccd_handle: int = 0
        self.services: list[tuple[int, int, str]] = []
        self._pending_notifies: list[bytes] = []

    def close(self) -> None:
        fd = self.fd
        self.fd = None
        self.security_level = BT_SECURITY_LOW
        self._pending_notifies.clear()
        if fd is not None and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def get_security_level(self) -> int:
        """Query current Linux `BT_SECURITY` level on the active L2CAP ATT socket."""
        if self.fd is None or sys.platform != "linux":
            return int(self.security_level)
        try:
            libc = _load_linux_libc()
            sec_buf = ctypes.create_string_buffer(2)
            olen = ctypes.c_uint32(2)
            if libc.getsockopt(self.fd, SOL_BLUETOOTH, BT_SECURITY, sec_buf, ctypes.byref(olen)) == 0 and olen.value >= 1:
                self.security_level = int(sec_buf.raw[0])
        except Exception:
            pass
        return int(self.security_level)

    def upgrade_security(
        self,
        level: int = BT_SECURITY_MEDIUM,
        *,
        timeout_s: float = 4.0,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> tuple[bool, int, str]:
        """Request in-place BLE SMP encryption/bonding on an active L2CAP ATT socket."""
        want = max(BT_SECURITY_LOW, int(level))
        if self.fd is None:
            return False, 0, "closed"
        cur = self.get_security_level()
        if cur >= want:
            return True, cur, "already_encrypted"
        if sys.platform != "linux":
            return False, cur, "non_linux"

        libc = _load_linux_libc()
        sec_buf = ctypes.create_string_buffer(struct.pack("<BB", want, 0), 2)
        rc = int(libc.setsockopt(self.fd, SOL_BLUETOOTH, BT_SECURITY, sec_buf, 2))
        if rc < 0:
            err = ctypes.get_errno()
            if err != errno.EINPROGRESS:
                return False, cur, f"setsockopt: {os.strerror(err)}"

        deadline = time.monotonic() + max(0.5, float(timeout_s))
        while time.monotonic() < deadline:
            if abort_check is not None and abort_check():
                return False, self.get_security_level(), "aborted"
            cur = self.get_security_level()
            if cur >= want:
                return True, cur, "encrypted"
            rem = max(0.02, min(0.08, deadline - time.monotonic()))
            try:
                rlist, _, _ = select.select([self.fd], [], [], rem)
            except OSError as exc:
                return False, cur, f"select: {exc}"
            if rlist:
                while True:
                    try:
                        pdu = os.read(self.fd, 1024)
                    except BlockingIOError:
                        break
                    except OSError as exc:
                        return False, self.get_security_level(), f"read: {exc}"
                    if not pdu:
                        return False, self.get_security_level(), "disconnected"
                    self._handle_unsolicited_pdu(pdu)
        cur = self.get_security_level()
        return (cur >= want), cur, ("encrypted" if cur >= want else "timeout")

    def connect(
        self,
        peer_mac: str,
        addr_type: str = "public",
        local_mac: str = "00:00:00:00:00:00",
        timeout_s: float = 7.5,
        security_level: int = BT_SECURITY_LOW,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.close()
        clean_peer = sanitize_cluster_ble_mac(peer_mac)
        if not clean_peer:
            raise ValueError(f"Invalid peer MAC: {peer_mac!r}")
        norm_type = "random" if str(addr_type).strip().lower() == "random" else "public"
        bd_type = BDADDR_LE_RANDOM if norm_type == "random" else BDADDR_LE_PUBLIC
        req_sec = max(BT_SECURITY_LOW, int(security_level))

        libc = _load_linux_libc()
        fd = int(libc.socket(AF_BLUETOOTH, SOCK_SEQPACKET, BTPROTO_L2CAP))
        if fd < 0:
            raise OSError(ctypes.get_errno(), f"L2CAP socket failed: {os.strerror(ctypes.get_errno())}")

        try:
            clean_local = sanitize_cluster_ble_mac(local_mac) or "00:00:00:00:00:00"
            bound = False
            last_bind_err = 0
            for cand_local in (clean_local, "00:00:00:00:00:00"):
                saddr = pack_sockaddr_l2(cand_local, cid=ATT_CID, bdaddr_type=BDADDR_LE_PUBLIC)
                sbuf = ctypes.create_string_buffer(saddr, len(saddr))
                if libc.bind(fd, sbuf, len(saddr)) == 0:
                    bound = True
                    break
                last_bind_err = ctypes.get_errno()
                if cand_local == "00:00:00:00:00:00":
                    break
            if not bound:
                raise OSError(last_bind_err, f"L2CAP bind failed: {os.strerror(last_bind_err)}")

            sec_buf = ctypes.create_string_buffer(struct.pack("<BB", req_sec, 0), 2)
            libc.setsockopt(fd, SOL_BLUETOOTH, BT_SECURITY, sec_buf, 2)
            os.set_blocking(fd, False)

            daddr = pack_sockaddr_l2(clean_peer, cid=ATT_CID, bdaddr_type=bd_type)
            dbuf = ctypes.create_string_buffer(daddr, len(daddr))
            rc = libc.connect(fd, dbuf, len(daddr))
            if rc < 0:
                err = ctypes.get_errno()
                if err != errno.EINPROGRESS:
                    raise OSError(err, f"L2CAP ATT connect({clean_peer}, {norm_type}): {os.strerror(err)}")
                deadline = time.monotonic() + max(0.5, float(timeout_s))
                connected = False
                while time.monotonic() < deadline:
                    if abort_check is not None and abort_check():
                        raise InterruptedError("Cluster BLE L2CAP connect aborted")
                    rem = max(0.02, min(0.15, deadline - time.monotonic()))
                    _, wlist, _ = select.select([], [fd], [], rem)
                    if wlist:
                        so_err = ctypes.c_int(0)
                        olen = ctypes.c_uint32(ctypes.sizeof(so_err))
                        sol_socket = getattr(socket, "SOL_SOCKET", 1)
                        opt_error = getattr(socket, "SO_ERROR", 4)
                        if libc.getsockopt(fd, sol_socket, opt_error, ctypes.byref(so_err), ctypes.byref(olen)) < 0:
                            gerr = ctypes.get_errno()
                            raise OSError(gerr, os.strerror(gerr))
                        if so_err.value != 0:
                            raise OSError(
                                so_err.value,
                                f"L2CAP ATT connect({clean_peer}, {norm_type}): {os.strerror(so_err.value)}",
                            )
                        connected = True
                        break
                if not connected:
                    raise TimeoutError(f"L2CAP ATT connect({clean_peer}, {norm_type}) timed out")

            self.fd = fd
            self.mtu = 23
            self.peer_mac = clean_peer
            self.addr_type = norm_type
            self.security_level = req_sec
            self.get_security_level()
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def _handle_unsolicited_pdu(self, pdu: bytes) -> bool:
        """Handle peer MTU requests and unsolicited notifications/indications; return True if consumed."""
        if not pdu or self.fd is None:
            return False
        op = pdu[0]
        if op == 0x02 and len(pdu) >= 3:
            try:
                os.write(self.fd, struct.pack("<BH", 0x03, 247))
            except OSError:
                pass
            return True
        if op == 0x1B and len(pdu) >= 3:
            self._pending_notifies.append(bytes(pdu[3:]))
            return True
        if op == 0x1D and len(pdu) >= 3:
            try:
                os.write(self.fd, b"\x1e")
            except OSError:
                pass
            self._pending_notifies.append(bytes(pdu[3:]))
            return True
        return False

    def _att_exchange(
        self,
        req_pdu: bytes,
        expected_op: int,
        timeout_s: float = 2.5,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> tuple[int, bytes]:
        if self.fd is None:
            raise ConnectionError("L2CAP ATT socket is closed")
        os.write(self.fd, req_pdu)
        deadline = time.monotonic() + max(0.3, float(timeout_s))
        while time.monotonic() < deadline:
            if abort_check is not None and abort_check():
                raise InterruptedError("ATT exchange aborted")
            rem = max(0.02, min(0.10, deadline - time.monotonic()))
            rlist, _, _ = select.select([self.fd], [], [], rem)
            if not rlist:
                continue
            while True:
                try:
                    pdu = os.read(self.fd, 1024)
                except BlockingIOError:
                    break
                if not pdu:
                    raise EOFError("L2CAP ATT peer disconnected")
                op = pdu[0]
                if op == expected_op or op == 0x01:
                    return op, bytes(pdu)
                self._handle_unsolicited_pdu(pdu)
        raise TimeoutError(f"ATT response 0x{expected_op:02X} timeout")

    def _discover_primary_services(self, abort_check: Optional[Callable[[], bool]] = None) -> list[tuple[int, int, str]]:
        services: list[tuple[int, int, str]] = []
        cur = 0x0001
        while cur <= 0xFFFF:
            req = struct.pack("<BHHH", 0x10, cur, 0xFFFF, 0x2800)
            op, rsp = self._att_exchange(req, 0x11, abort_check=abort_check)
            if op == 0x01:
                break
            chunk = parse_att_read_by_group_rsp(rsp)
            if not chunk:
                break
            services.extend(chunk)
            last_end = chunk[-1][1]
            if last_end >= 0xFFFF or last_end < cur:
                break
            cur = last_end + 1
        return services

    def _discover_characteristics(
        self,
        start_h: int,
        end_h: int,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> list[tuple[int, int, int, str]]:
        chars: list[tuple[int, int, int, str]] = []
        cur = max(1, int(start_h))
        hi = min(0xFFFF, int(end_h))
        while cur <= hi:
            req = struct.pack("<BHHH", 0x08, cur, hi, 0x2803)
            op, rsp = self._att_exchange(req, 0x09, abort_check=abort_check)
            if op == 0x01:
                break
            chunk = parse_att_read_by_type_chars(rsp)
            if not chunk:
                break
            chars.extend(chunk)
            max_seen = max(max(c[0], c[2]) for c in chunk)
            if max_seen >= hi or max_seen < cur:
                break
            cur = max_seen + 1
        return chars

    def _discover_descriptors(
        self,
        start_h: int,
        end_h: int,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> list[tuple[int, str]]:
        descs: list[tuple[int, str]] = []
        cur = max(1, int(start_h))
        hi = min(0xFFFF, int(end_h))
        while cur <= hi:
            req = struct.pack("<BHH", 0x04, cur, hi)
            op, rsp = self._att_exchange(req, 0x05, abort_check=abort_check)
            if op == 0x01:
                break
            chunk = parse_att_find_info_rsp(rsp)
            if not chunk:
                break
            descs.extend(chunk)
            last_h = chunk[-1][0]
            if last_h >= hi or last_h < cur:
                break
            cur = last_h + 1
        return descs

    def setup_thinkerride_gatt(self, abort_check: Optional[Callable[[], bool]] = None) -> dict[str, Any]:
        """Negotiate MTU 247, discover E0FF/FFE1/FFE2 handles, and enable FFE2 CCCD."""
        try:
            op, rsp = self._att_exchange(struct.pack("<BH", 0x02, 247), 0x03, abort_check=abort_check)
            if op == 0x03 and len(rsp) >= 3:
                srv_mtu = struct.unpack_from("<H", rsp, 1)[0]
                self.mtu = max(23, min(247, int(srv_mtu)))
        except TimeoutError:
            pass

        self.services = self._discover_primary_services(abort_check=abort_check)
        e0ff_svcs = [s for s in self.services if is_thinkerride_service_uuid(s[2])]
        ffe0_svcs = [s for s in self.services if s[2] == THINKERRIDE_BLE_UART_FALLBACK_UUID]
        target_ranges = [(s[0], s[1], True) for s in e0ff_svcs] or [(s[0], s[1], False) for s in ffe0_svcs]
        if not target_ranges:
            target_ranges = [(0x0001, 0xFFFF, False)]

        write_cand: Optional[tuple[bool, int, str]] = None
        notify_cand: Optional[tuple[bool, int, int, int]] = None  # (in_e0ff, val_h, props, svc_end)
        discovered_groups: list[tuple[int, int, list[tuple[int, int, int, str]]]] = []

        for s_start, s_end, in_e0ff in target_ranges:
            chars = self._discover_characteristics(s_start, s_end, abort_check=abort_check)
            discovered_groups.append((s_start, s_end, chars))
            for idx, (decl_h, props, val_h, cuuid) in enumerate(chars):
                next_decl = chars[idx + 1][0] if idx + 1 < len(chars) else (s_end + 1)
                char_end = min(s_end, next_decl - 1)
                if cuuid == THINKERRIDE_BLE_WRITE_UUID or (in_e0ff and (props & 0x0C) and write_cand is None):
                    if props & 0x0C:
                        w_mode = "command" if (props & 0x04) else "request"
                        score_exact = (cuuid == THINKERRIDE_BLE_WRITE_UUID)
                        if write_cand is None or (in_e0ff and not write_cand[0]) or score_exact:
                            write_cand = (in_e0ff, val_h, w_mode)
                if cuuid == THINKERRIDE_BLE_NOTIFY_UUID or (in_e0ff and (props & 0x30) and notify_cand is None):
                    if props & 0x30:
                        score_exact = (cuuid == THINKERRIDE_BLE_NOTIFY_UUID)
                        if notify_cand is None or (in_e0ff and not notify_cand[0]) or score_exact:
                            notify_cand = (in_e0ff, val_h, props, char_end)

        if write_cand is None and target_ranges != [(0x0001, 0xFFFF, False)]:
            chars = self._discover_characteristics(0x0001, 0xFFFF, abort_check=abort_check)
            for idx, (decl_h, props, val_h, cuuid) in enumerate(chars):
                char_end = chars[idx + 1][0] - 1 if idx + 1 < len(chars) else 0xFFFF
                if cuuid == THINKERRIDE_BLE_WRITE_UUID and (props & 0x0C) and write_cand is None:
                    write_cand = (False, val_h, "command" if (props & 0x04) else "request")
                elif cuuid == THINKERRIDE_BLE_NOTIFY_UUID and (props & 0x30) and notify_cand is None:
                    notify_cand = (False, val_h, props, char_end)

        if write_cand is None:
            raise RuntimeError("GATT 服务 (E0FF/FFE1) 未就绪")

        self.write_handle = write_cand[1]
        self.write_mode = write_cand[2]
        self.notify_handle = notify_cand[1] if notify_cand is not None else 0
        self.cccd_handle = 0

        if notify_cand is not None:
            _, n_val_h, n_props, n_end_h = notify_cand
            if n_end_h >= n_val_h + 1:
                descs = self._discover_descriptors(n_val_h + 1, n_end_h, abort_check=abort_check)
                for dh, duuid in descs:
                    if duuid == THINKERRIDE_BLE_CCCD_UUID:
                        self.cccd_handle = dh
                        break
            if self.cccd_handle > 0:
                cccd_val = b"\x01\x00" if (n_props & 0x10) else b"\x02\x00"
                op, rsp = self._att_exchange(
                    struct.pack("<BH", 0x12, self.cccd_handle) + cccd_val,
                    0x13,
                    abort_check=abort_check,
                )
                if op == 0x01 and len(rsp) >= 5:
                    logger.debug("Cluster BLE L2CAP CCCD write error: 0x%02X", rsp[4])

        return {
            "write_handle": self.write_handle,
            "write_mode": self.write_mode,
            "notify_handle": self.notify_handle,
            "cccd_handle": self.cccd_handle,
            "mtu": self.mtu,
            "services": [s[2] for s in self.services],
        }

    def write_packets(
        self,
        packets: list[bytes],
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> int:
        if self.fd is None or self.write_handle <= 0:
            raise ConnectionError("L2CAP ATT write handle not ready")
        max_val = max(20, int(self.mtu) - 3)
        written = 0
        for idx, pkt in enumerate(packets):
            for off in range(0, len(pkt), max_val):
                chunk = pkt[off : off + max_val]
                if self.write_mode == "command":
                    os.write(self.fd, struct.pack("<BH", 0x52, self.write_handle) + chunk)
                else:
                    op, rsp = self._att_exchange(
                        struct.pack("<BH", 0x12, self.write_handle) + chunk,
                        0x13,
                        abort_check=abort_check,
                    )
                    if op == 0x01 and len(rsp) >= 5:
                        raise OSError(f"ATT Write Error 0x{rsp[4]:02X}")
                if off + max_val < len(pkt):
                    time.sleep(0.01)
            written += 1
            if idx + 1 < len(packets):
                time.sleep(0.025)
        return written

    def poll_notifications(self, timeout_s: float = 0.10) -> list[bytes]:
        if self.fd is None:
            raise ConnectionError("L2CAP ATT socket is closed")
        out: list[bytes] = []
        if self._pending_notifies:
            out.extend(self._pending_notifies)
            self._pending_notifies.clear()
        rlist, _, _ = select.select([self.fd], [], [], max(0.01, float(timeout_s)))
        if rlist:
            while True:
                try:
                    pdu = os.read(self.fd, 1024)
                except BlockingIOError:
                    break
                if not pdu:
                    raise EOFError("L2CAP ATT peer disconnected")
                self._handle_unsolicited_pdu(pdu)
                if self._pending_notifies:
                    out.extend(self._pending_notifies)
                    self._pending_notifies.clear()
        return out


class KoveBleNaviClient:
    """Isolated BlueZ GATT / L2CAP ATT client pushing simple-navi payloads to CQKY_xxxx when hci0 is idle."""

    def __init__(
        self,
        *,
        adapter_name: str = "hci0",
        enabled: bool = True,
        saved_mac: str = "",
        proto_mode: str = "auto",
        box_name: str = "KOVE",
        is_clock_synced: Optional[Callable[[], bool]] = None,
        on_device_learned: Optional[Callable[[str, str], None]] = None,
        on_bt_bonded: Optional[Callable[[str], None]] = None,
    ) -> None:
        clean_adapter = str(adapter_name or "hci0").strip() or "hci0"
        if not re.match(r"^hci\d+$", clean_adapter):
            clean_adapter = "hci0"
        self._adapter_name = clean_adapter
        self._adapter_dev_id = int(clean_adapter[3:])
        self._adapter_path = f"/org/bluez/{clean_adapter}"

        self._lock = threading.RLock()
        self._enabled = bool(enabled)
        self._allowed = False
        self._saved_mac = sanitize_cluster_ble_mac(saved_mac)
        self._proto_mode = proto_mode if proto_mode in VALID_BLE_NAVI_PROTOS else "auto"
        self._box_name = (box_name or "KOVE").strip()[:24] or "KOVE"
        self._is_clock_synced = is_clock_synced or (lambda: False)
        self._on_device_learned = on_device_learned
        self._on_bt_bonded = on_bt_bonded

        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._released_evt = threading.Event()
        self._released_evt.set()
        self._reconnect_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # Desired navigation state (updated by CarPlay RouteGuidance or Web Portal test)
        self._navi_active = False
        self._navi_icon = 0
        self._navi_next_road = ""
        self._navi_current_road = ""
        self._navi_turn_dist_m = 0
        self._navi_total_dist_m = 0
        self._navi_remain_time_s = 0
        self._navi_arrival_epoch_s: Optional[int] = None
        self._navi_retain_rate = 0
        self._navi_source = ""
        self._desired_gen = 0
        self._force_push = False
        self._sent_gen = 0
        self._last_sent_json = ""
        self._last_sent_logical_key: Optional[tuple[Any, ...]] = None
        self._last_logged_navi_icon: Optional[int] = None
        self._lane_clear_sent_for_active = False
        self._last_navi_tx_mono = -100.0

        # Connection / telemetry state
        self._connected = False
        self._connecting = False
        self._scanning = False
        self._device_name = ""
        self._device_mac = ""
        self._transport = ""
        self._addr_type = ""
        self._mtu = 0
        self._security_level = 0
        self._bonded = False
        self._pair_result: Optional[int] = None
        self._detected_proto = ""
        self._cluster_version = ""
        self._cluster_cv = ""
        self._tx_packets = 0
        self._tx_messages = 0
        self._rx_messages = 0
        self._last_error = ""
        self._last_tx_summary = ""
        self._last_tx_mono: Optional[float] = None
        self._last_scan_count = 0
        self._last_scan_devices: list[dict[str, Any]] = []
        self._rssi_dbm: Optional[int] = None
        self._rssi_updated_mono: float = 0.0

        self._seq = 0
        self._rx_assembler = JsonStreamAssembler()
        self._post_version_sent = False
        self._hb_logged_this_conn = False
        self._smp_upgrade_attempted_this_conn = False
        self._awaiting_smp_encrypt = False
        self._needs_bluez_pair_mac = ""
        self._bluez_pair_attempted_macs: set[str] = set()
        self._last_time_reply_mono = -100.0
        self._last_good_addr_type = ""
        self._connected_mono = 0.0
        self._allowed_since_mono = 0.0

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_evt.clear()
            self._wake_evt.clear()
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="ClusterBleNavi",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._allowed = False
            self._stop_evt.set()
            self._wake_evt.set()
            t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.5)
        with self._lock:
            self._thread = None

    def set_config(
        self,
        *,
        enabled: Optional[bool] = None,
        saved_mac: Optional[str] = None,
        proto_mode: Optional[str] = None,
        box_name: Optional[str] = None,
    ) -> None:
        repush = False
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if saved_mac is not None:
                clean_mac = sanitize_cluster_ble_mac(saved_mac)
                if clean_mac != self._saved_mac:
                    self._last_good_addr_type = ""
                self._saved_mac = clean_mac
            if proto_mode is not None and proto_mode in VALID_BLE_NAVI_PROTOS:
                if proto_mode != self._proto_mode:
                    self._proto_mode = proto_mode
                    if self._navi_active:
                        self._desired_gen += 1
                        self._force_push = True
                        repush = True
            if box_name is not None:
                clean_name = str(box_name).strip()[:24]
                if clean_name:
                    self._box_name = clean_name
            if not self._enabled or repush:
                self._wake_evt.set()
            else:
                self._wake_evt.set()

    def set_allowed(self, allowed: bool) -> None:
        want = bool(allowed)
        with self._lock:
            if want == self._allowed:
                return
            self._allowed = want
            if want:
                self._released_evt.clear()
                self._allowed_since_mono = time.monotonic()
            self._wake_evt.set()
        logger.debug("Cluster BLE navi gate -> allowed=%s", want)

    def release_sync(self, timeout_s: float = 1.5) -> None:
        """Forbid cluster BLE and wait briefly until hci0 discovery & GATT are completely released."""
        with self._lock:
            was_busy = self._allowed or self._connected or self._connecting or self._scanning
            self._allowed = False
            self._wake_evt.set()
        if not was_busy and self._released_evt.is_set():
            return
        self._released_evt.wait(max(0.1, float(timeout_s)))

    def request_reconnect(self) -> None:
        self._reconnect_evt.set()
        self._wake_evt.set()

    def update_navi(
        self,
        *,
        turn_icon: int,
        next_road: str,
        current_road: str = "",
        turn_dist_m: int = 0,
        total_dist_m: int = 0,
        remain_time_s: int = 0,
        arrival_epoch_s: Optional[int] = None,
        retain_rate: int = 0,
        source: str = "CarPlay",
        force: bool = False,
    ) -> bool:
        with self._lock:
            self._navi_active = True
            self._navi_icon = max(0, int(turn_icon))
            self._navi_next_road = str(next_road or "").strip()
            self._navi_current_road = str(current_road or "").strip()
            self._navi_turn_dist_m = max(0, int(turn_dist_m))
            self._navi_total_dist_m = max(0, int(total_dist_m))
            self._navi_remain_time_s = max(0, int(remain_time_s))
            self._navi_arrival_epoch_s = int(arrival_epoch_s) if arrival_epoch_s is not None else None
            self._navi_retain_rate = max(0, min(int(retain_rate), 100))
            self._navi_source = str(source or "CarPlay")
            self._desired_gen += 1
            if force:
                self._force_push = True
            ready = bool(self._connected and self._allowed and self._enabled)
            self._wake_evt.set()
            return ready

    def clear_navi(self, *, force: bool = False) -> bool:
        with self._lock:
            was_active = self._navi_active
            self._navi_active = False
            self._navi_icon = 0
            self._navi_next_road = ""
            self._navi_current_road = ""
            self._navi_turn_dist_m = 0
            self._navi_total_dist_m = 0
            self._navi_remain_time_s = 0
            self._navi_arrival_epoch_s = None
            self._navi_retain_rate = 0
            self._navi_source = ""
            if was_active or force:
                self._desired_gen += 1
                if force:
                    self._force_push = True
            ready = bool(self._connected and self._allowed and self._enabled)
            self._wake_evt.set()
            return ready

    def _effective_proto_locked(self) -> str:
        if self._proto_mode in ("new", "old"):
            return self._proto_mode
        return self._detected_proto or "new"

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            last_age = (
                round(max(0.0, time.monotonic() - self._last_tx_mono), 1)
                if self._last_tx_mono is not None
                else None
            )
            rssi_dbm = self._rssi_dbm
            if (not self._connected) and rssi_dbm is not None and (time.monotonic() - self._rssi_updated_mono) > 30.0:
                rssi_dbm = None
            signal_pct = None
            if rssi_dbm is not None:
                if rssi_dbm >= -50:
                    signal_pct = 100
                elif rssi_dbm <= -95:
                    signal_pct = 10
                else:
                    signal_pct = max(10, min(100, int((rssi_dbm + 95) * 100 / 45)))
            nearby = [
                {
                    "address": d.get("address", ""),
                    "name": d.get("name", ""),
                    "rssi": d.get("rssi", -127),
                    "addr_type": d.get("addr_type", ""),
                    "source": d.get("source", ""),
                    "flags": d.get("flags"),
                    "is_cluster": bool(d.get("is_cluster")),
                }
                for d in self._last_scan_devices[:15]
            ]
            return {
                "enabled": self._enabled,
                "allowed": self._allowed,
                "connected": self._connected,
                "connecting": self._connecting,
                "scanning": self._scanning,
                "device_name": self._device_name,
                "device_mac": self._device_mac,
                "saved_mac": self._saved_mac,
                "transport": self._transport,
                "addr_type": self._addr_type,
                "mtu": self._mtu,
                "security_level": self._security_level,
                "encrypted": bool(self._connected and self._security_level >= BT_SECURITY_MEDIUM),
                "bonded": bool(self._bonded),
                "proto_mode": self._proto_mode,
                "detected_proto": self._detected_proto,
                "effective_proto": self._effective_proto_locked(),
                "cluster_version": self._cluster_version,
                "cluster_cv": self._cluster_cv,
                "tx_packets": self._tx_packets,
                "tx_messages": self._tx_messages,
                "rx_messages": self._rx_messages,
                "last_error": self._last_error,
                "last_tx_summary": self._last_tx_summary,
                "last_tx_age_s": last_age,
                "last_scan_count": self._last_scan_count,
                "nearby_devices": nearby,
                "rssi_dbm": rssi_dbm,
                "signal_pct": signal_pct,
                "navi_active": self._navi_active,
                "navi_source": self._navi_source,
            }

    # ------------------------------------------------------------------
    # BlueZ D-Bus / L2CAP ATT GATT runtime (Linux only)
    # ------------------------------------------------------------------

    @staticmethod
    def _close_fd_quiet(fd: Optional[int]) -> None:
        if fd is not None and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def _get_local_adapter_mac(self, pbus: Any) -> str:
        import dbus

        if pbus is not None:
            try:
                props = dbus.Interface(
                    pbus.get_object("org.bluez", self._adapter_path),
                    "org.freedesktop.DBus.Properties",
                )
                clean = sanitize_cluster_ble_mac(str(props.Get("org.bluez.Adapter1", "Address")))
                if clean:
                    return clean
            except Exception:
                pass
        sys_path = f"/sys/class/bluetooth/{self._adapter_name}/address"
        try:
            with open(sys_path, "r", encoding="utf-8") as fh:
                clean = sanitize_cluster_ble_mac(fh.read())
                if clean:
                    return clean
        except OSError:
            pass
        return "00:00:00:00:00:00"

    def _abort_connect_check(self) -> bool:
        with self._lock:
            return bool(self._stop_evt.is_set() or self._reconnect_evt.is_set() or not (self._allowed and self._enabled))

    def _teardown_connection(
        self,
        pbus: Any,
        *,
        l2cap_client: Optional[DirectL2capAttClient] = None,
        device_path: Optional[str],
        write_path: Optional[str],
        write_mode: str,
        notify_path: Optional[str],
        notify_fd: Optional[int],
        notify_started: bool,
        send_end_navi: bool,
    ) -> None:
        import dbus

        if send_end_navi:
            with self._lock:
                should_end = self._navi_active and self._connected
            if should_end:
                try:
                    self._send_json_active(
                        pbus=pbus,
                        l2cap_client=l2cap_client,
                        write_path=write_path,
                        payload_obj=build_ble_end_navi_payload(),
                        write_mode=write_mode,
                    )
                except Exception:
                    pass

        if l2cap_client is not None:
            l2cap_client.close()

        self._close_fd_quiet(notify_fd)
        if pbus is not None and notify_started and notify_path is not None:
            try:
                nc = dbus.Interface(pbus.get_object("org.bluez", notify_path), "org.bluez.GattCharacteristic1")
                nc.StopNotify(timeout=1.5)
            except Exception:
                pass

        if pbus is not None and device_path is not None:
            try:
                dev = dbus.Interface(pbus.get_object("org.bluez", device_path), "org.bluez.Device1")
                dev.Disconnect(timeout=2.5)
            except Exception:
                pass

        with self._lock:
            was_conn = self._connected
            old_mac = self._device_mac
            old_tr = self._transport
            self._connected = False
            self._connecting = False
            self._transport = ""
            self._addr_type = ""
            self._mtu = 0
            self._security_level = 0
            self._bonded = False
            self._pair_result = None
            self._detected_proto = ""
            self._cluster_version = ""
            self._cluster_cv = ""
            self._post_version_sent = False
            self._hb_logged_this_conn = False
            self._smp_upgrade_attempted_this_conn = False
            self._awaiting_smp_encrypt = False
            self._last_time_reply_mono = -100.0
            self._lane_clear_sent_for_active = False
            self._last_sent_json = ""
            self._last_sent_logical_key = None
            self._last_logged_navi_icon = None
        if was_conn:
            logger.info("Cluster BLE disconnected (%s %s)", old_tr or "ble", device_path or old_mac)

    def _send_json_over_gatt(
        self,
        pbus: Any,
        write_path: str,
        payload_obj: dict[str, Any],
        *,
        write_mode: str,
    ) -> tuple[bool, str, int]:
        import dbus

        json_str = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            seq_start = self._seq
        packets, next_seq = encode_bytecat_packets(json_str, seq_start=seq_start)
        with self._lock:
            self._seq = next_seq

        char_iface = dbus.Interface(
            pbus.get_object("org.bluez", write_path),
            "org.bluez.GattCharacteristic1",
        )
        mode = write_mode
        for idx, pkt in enumerate(packets):
            arr = dbus.Array([dbus.Byte(b) for b in pkt], signature="y")
            try:
                char_iface.WriteValue(arr, {"type": dbus.String(mode)}, timeout=4.0)
            except Exception as exc:
                err_s = str(exc)
                if mode == "command" and "NotSupported" in err_s:
                    mode = "request"
                    char_iface.WriteValue(arr, {"type": dbus.String(mode)}, timeout=4.0)
                else:
                    raise
            with self._lock:
                self._tx_packets += 1
            if idx + 1 < len(packets):
                time.sleep(0.025)

        with self._lock:
            self._tx_messages += 1
            self._last_tx_mono = time.monotonic()
        return True, mode, len(packets)

    def _send_json_over_l2cap(
        self,
        l2cap_client: DirectL2capAttClient,
        payload_obj: dict[str, Any],
    ) -> tuple[bool, str, int]:
        json_str = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            seq_start = self._seq
        packets, next_seq = encode_bytecat_packets(json_str, seq_start=seq_start)
        with self._lock:
            self._seq = next_seq

        n_pkts = l2cap_client.write_packets(packets, abort_check=self._abort_connect_check)
        with self._lock:
            self._tx_packets += n_pkts
            self._tx_messages += 1
            self._last_tx_mono = time.monotonic()
        return True, l2cap_client.write_mode, n_pkts

    def _send_json_active(
        self,
        *,
        pbus: Any,
        l2cap_client: Optional[DirectL2capAttClient],
        write_path: Optional[str],
        payload_obj: dict[str, Any],
        write_mode: str,
    ) -> tuple[bool, str, int]:
        if l2cap_client is not None:
            return self._send_json_over_l2cap(l2cap_client, payload_obj)
        if pbus is not None and write_path is not None:
            return self._send_json_over_gatt(pbus, write_path, payload_obj, write_mode=write_mode)
        raise ConnectionError("Cluster BLE transport not ready")

    def _find_candidate_device(self, pbus: Any, saved_mac: str) -> Optional[dict[str, Any]]:
        import dbus

        om = dbus.Interface(pbus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
        prefix = self._adapter_path.rstrip("/") + "/"
        candidates: list[dict[str, Any]] = []
        for path, ifaces in om.GetManagedObjects().items():
            s_path = str(path)
            if not s_path.startswith(prefix):
                continue
            dp = ifaces.get("org.bluez.Device1")
            if not dp:
                continue
            addr = sanitize_cluster_ble_mac(str(dp.get("Address", "")))
            alias = str(dp.get("Alias") or dp.get("Name") or addr)
            uuids = [str(u).lower() for u in (dp.get("UUIDs") or ())]
            if not is_cluster_ble_device(alias=alias, uuids=uuids, address=addr, saved_mac=saved_mac):
                continue
            try:
                rssi = int(dp.get("RSSI", -127))
            except Exception:
                rssi = -127
            addr_type = str(dp.get("AddressType") or "").strip().lower()
            exact = bool(saved_mac and addr == saved_mac)
            candidates.append(
                {
                    "path": s_path,
                    "address": addr,
                    "alias": alias,
                    "connected": bool(dp.get("Connected")),
                    "exact": exact,
                    "rssi": rssi,
                    "addr_type": addr_type if addr_type in ("public", "random") else "",
                    "transport": "bluez",
                }
            )
        if not candidates:
            return None
        candidates.sort(key=lambda d: (not d["exact"], not d["connected"], -d["rssi"]))
        return candidates[0]

    def _find_gatt_characteristics(self, pbus: Any, device_path: str) -> Optional[dict[str, Any]]:
        import dbus

        om = dbus.Interface(pbus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
        objects = om.GetManagedObjects()
        dev_if = (objects.get(device_path) or {}).get("org.bluez.Device1")
        if not dev_if or not bool(dev_if.get("Connected")) or not bool(dev_if.get("ServicesResolved")):
            return None

        prefix = device_path.rstrip("/") + "/"
        svc_e0ff_paths: set[str] = set()
        svc_ffe0_paths: set[str] = set()
        for path, ifaces in objects.items():
            sp = str(path)
            if not sp.startswith(prefix):
                continue
            svc = ifaces.get("org.bluez.GattService1")
            if not svc:
                continue
            suuid = str(svc.get("UUID", "")).lower()
            if is_thinkerride_service_uuid(suuid):
                svc_e0ff_paths.add(sp)
            elif suuid == THINKERRIDE_BLE_UART_FALLBACK_UUID:
                svc_ffe0_paths.add(sp)

        write_cand: Optional[tuple[bool, str, str, int]] = None
        notify_cand: Optional[tuple[bool, str]] = None
        for path, ifaces in objects.items():
            cp = str(path)
            if not cp.startswith(prefix):
                continue
            ch = ifaces.get("org.bluez.GattCharacteristic1")
            if not ch:
                continue
            cuuid = str(ch.get("UUID", "")).lower()
            svc_path = str(ch.get("Service", ""))
            in_e0ff = svc_path in svc_e0ff_paths
            in_pref = in_e0ff or (svc_path in svc_ffe0_paths)
            if cuuid == THINKERRIDE_BLE_WRITE_UUID:
                flags = {str(f).lower() for f in (ch.get("Flags") or ())}
                w_mode = "command" if "write-without-response" in flags else "request"
                try:
                    mtu = int(ch.get("MTU", 0) or 0)
                except Exception:
                    mtu = 0
                if write_cand is None or (in_e0ff and not write_cand[0]) or (in_pref and not write_cand[0]):
                    write_cand = (in_e0ff, cp, w_mode, mtu)
            elif cuuid == THINKERRIDE_BLE_NOTIFY_UUID:
                if notify_cand is None or (in_e0ff and not notify_cand[0]) or (in_pref and not notify_cand[0]):
                    notify_cand = (in_e0ff, cp)

        if write_cand is None:
            return None
        return {
            "write_path": write_cand[1],
            "write_mode": write_cand[2],
            "mtu": write_cand[3],
            "notify_path": notify_cand[1] if notify_cand is not None else None,
        }

    def _collect_nearby_snapshot(
        self,
        pbus: Any,
        observer_devices: dict[str, dict[str, Any]],
        saved_mac: str,
    ) -> list[dict[str, Any]]:
        import dbus

        merged: dict[str, dict[str, Any]] = {}
        for addr, info in observer_devices.items():
            uuids = list(info.get("uuids") or ())
            name = str(info.get("name") or "")
            is_cl = is_cluster_ble_device(alias=name, uuids=uuids, address=addr, saved_mac=saved_mac)
            merged[addr] = {
                "address": addr,
                "name": name,
                "rssi": int(info.get("rssi", -127)),
                "addr_type": str(info.get("addr_type") or "public"),
                "uuids": uuids,
                "flags": info.get("flags"),
                "source": "hci_raw",
                "is_cluster": is_cl,
            }

        try:
            om = dbus.Interface(pbus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
            prefix = self._adapter_path.rstrip("/") + "/"
            for path, ifaces in om.GetManagedObjects().items():
                if not str(path).startswith(prefix):
                    continue
                dp = ifaces.get("org.bluez.Device1")
                if not dp:
                    continue
                addr = sanitize_cluster_ble_mac(str(dp.get("Address", "")))
                if not addr:
                    continue
                if bool(dp.get("Paired")) and not is_cluster_ble_device(
                    alias=str(dp.get("Alias") or dp.get("Name") or ""),
                    uuids=[str(u).lower() for u in (dp.get("UUIDs") or ())],
                    address=addr,
                    saved_mac=saved_mac,
                ):
                    continue
                name = str(dp.get("Name") or dp.get("Alias") or "")
                uuids = [str(u).lower() for u in (dp.get("UUIDs") or ())]
                try:
                    rssi = int(dp.get("RSSI", -127))
                except Exception:
                    rssi = -127
                addr_type = str(dp.get("AddressType") or "").strip().lower()
                is_cl = is_cluster_ble_device(alias=name, uuids=uuids, address=addr, saved_mac=saved_mac)
                cur = merged.get(addr)
                if cur is None:
                    merged[addr] = {
                        "address": addr,
                        "name": name,
                        "rssi": rssi,
                        "addr_type": addr_type if addr_type in ("public", "random") else "",
                        "uuids": uuids,
                        "flags": None,
                        "source": "bluez",
                        "is_cluster": is_cl,
                    }
                else:
                    if name and (not cur["name"] or cur["name"].replace(":", "-") == addr.replace(":", "-")):
                        cur["name"] = name
                    if rssi > -127:
                        cur["rssi"] = rssi
                    if addr_type in ("public", "random") and not cur["addr_type"]:
                        cur["addr_type"] = addr_type
                    cur["is_cluster"] = bool(cur["is_cluster"] or is_cl)
                    cur["source"] = "bluez+hci"
        except Exception:
            pass

        items = list(merged.values())
        items.sort(
            key=lambda d: (
                not bool(d.get("is_cluster")),
                not bool(d.get("name")),
                -int(d.get("rssi", -127)),
            )
        )
        return items[:15]

    def _find_hci_candidate(
        self,
        observer_devices: dict[str, dict[str, Any]],
        saved_mac: str,
    ) -> Optional[dict[str, Any]]:
        matches: list[dict[str, Any]] = []
        for addr, info in observer_devices.items():
            name = str(info.get("name") or "")
            uuids = list(info.get("uuids") or ())
            if not is_cluster_ble_device(alias=name, uuids=uuids, address=addr, saved_mac=saved_mac):
                continue
            exact = bool(saved_mac and addr == saved_mac)
            matches.append(
                {
                    "path": None,
                    "address": addr,
                    "alias": name or addr,
                    "connected": False,
                    "exact": exact,
                    "rssi": int(info.get("rssi", -127)),
                    "addr_type": str(info.get("addr_type") or "public"),
                    "transport": "l2cap_att",
                }
            )
        if not matches:
            return None
        matches.sort(key=lambda d: (not d["exact"], -d["rssi"]))
        return matches[0]

    def _discover_cluster_ble(self, pbus: Any, saved_mac: str) -> Optional[dict[str, Any]]:
        import dbus

        adapter = dbus.Interface(
            pbus.get_object("org.bluez", self._adapter_path),
            "org.bluez.Adapter1",
        )
        observer = _PassiveHciLeObserver(self._adapter_dev_id)
        observer_active = observer.start()
        discovery_started = False
        with self._lock:
            self._scanning = True
        try:
            passes = (
                ("le", 4.5, "LE"),
                ("auto", 3.0, "AUTO"),
            )
            logger.info(
                "Cluster BLE scanning on %s for CQKY_xxxx (passive_hci=%s saved_mac=%s)...",
                self._adapter_name,
                observer_active,
                saved_mac or "-",
            )
            for transport_mode, duration_s, tag in passes:
                if self._abort_connect_check():
                    return None
                try:
                    adapter.SetDiscoveryFilter(
                        {
                            "Transport": dbus.String(transport_mode),
                            "DuplicateData": dbus.Boolean(True),
                        },
                        timeout=3.0,
                    )
                except Exception:
                    pass
                discovery_started = False
                try:
                    adapter.StartDiscovery(timeout=3.0)
                    discovery_started = True
                except Exception as exc:
                    if "InProgress" in str(exc):
                        discovery_started = True
                    else:
                        logger.debug("StartDiscovery (%s) failed: %s", tag, exc)

                deadline = time.monotonic() + duration_s
                hci_hit_at: Optional[float] = None
                while time.monotonic() < deadline and not self._stop_evt.is_set():
                    if self._abort_connect_check():
                        return None
                    cand = self._find_candidate_device(pbus, saved_mac)
                    if cand is not None:
                        return cand
                    if observer_active:
                        observer.drain()
                        hci_cand = self._find_hci_candidate(observer.devices, saved_mac)
                        if hci_cand is not None:
                            if hci_hit_at is None:
                                hci_hit_at = time.monotonic()
                            elif (time.monotonic() - hci_hit_at) >= 0.4:
                                return hci_cand
                    self._wake_evt.wait(0.20)
                    self._wake_evt.clear()

                cand = self._find_candidate_device(pbus, saved_mac)
                if cand is not None:
                    return cand
                if observer_active:
                    observer.drain()
                    hci_cand = self._find_hci_candidate(observer.devices, saved_mac)
                    if hci_cand is not None:
                        return hci_cand

                if discovery_started:
                    try:
                        adapter.StopDiscovery(timeout=2.0)
                    except Exception:
                        pass
                    discovery_started = False
                    time.sleep(0.15)
            return None
        finally:
            if discovery_started:
                try:
                    adapter.StopDiscovery(timeout=2.0)
                except Exception:
                    pass
            try:
                adapter.SetDiscoveryFilter({}, timeout=2.0)
            except Exception:
                pass
            if observer_active:
                observer.drain()
            nearby = self._collect_nearby_snapshot(pbus, observer.devices, saved_mac)
            observer.close()
            with self._lock:
                self._last_scan_devices = nearby
                self._last_scan_count = len(nearby)
                self._scanning = False
                target_mac = (self._device_mac or self._saved_mac).upper()
                for d in nearby:
                    addr = str(d.get("address") or "").upper()
                    r_val = d.get("rssi")
                    if isinstance(r_val, int) and -120 <= r_val < 0:
                        if (target_mac and addr == target_mac) or (not target_mac and d.get("is_cluster")):
                            self._rssi_dbm = r_val
                            self._rssi_updated_mono = time.monotonic()
                            break
            top_desc = ", ".join(
                f"{d.get('name') or '?'}[{d.get('address')},{d.get('rssi')}dBm,{d.get('source')}]"
                for d in nearby[:6]
            )
            logger.info("Cluster BLE scan done: seen=%d top=[%s]", len(nearby), top_desc)

    @staticmethod
    def _parse_hcitool_con_handle(con_output: str, mac: str) -> Optional[int]:
        target = mac.strip().upper()
        if not target or not con_output:
            return None
        pat = re.compile(rf"\b{re.escape(target)}\b.*?\bhandle\s+(\d+)", re.IGNORECASE)
        for line in con_output.splitlines():
            m = pat.search(line)
            if m:
                try:
                    return int(m.group(1))
                except ValueError:
                    pass
        return None

    @staticmethod
    def _parse_hci_read_rssi(cmd_output: str) -> Optional[int]:
        if not cmd_output:
            return None
        idx = cmd_output.find("HCI Event: 0x0e")
        if idx < 0:
            return None
        tail = cmd_output[idx:].splitlines()[1:]
        hex_bytes: list[int] = []
        for ln in tail:
            s = ln.strip()
            if not s or s.startswith("<") or s.startswith(">"):
                break
            for tok in s.split():
                if len(tok) == 2:
                    try:
                        hex_bytes.append(int(tok, 16))
                    except ValueError:
                        pass
        # Command Complete for Read_RSSI (0x05 0x0005): [num_cmds, op_lo, op_hi, status, h_lo, h_hi, rssi]
        if len(hex_bytes) >= 7 and hex_bytes[3] == 0:
            raw = hex_bytes[6]
            val = raw - 256 if raw >= 128 else raw
            if -120 <= val <= 20:
                return val
        return None

    @classmethod
    def _query_connected_rssi(cls, mac: str) -> Optional[int]:
        try:
            con_res = subprocess.run(
                ["hcitool", "con"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=1.5,
            )
            if con_res.returncode == 0 and con_res.stdout:
                handle = cls._parse_hcitool_con_handle(con_res.stdout, mac)
                if handle is not None:
                    lo = f"{handle & 0xFF:02x}"
                    hi = f"{(handle >> 8) & 0xFF:02x}"
                    cmd_res = subprocess.run(
                        ["hcitool", "cmd", "0x05", "0x0005", lo, hi],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        timeout=1.5,
                    )
                    if cmd_res.returncode == 0:
                        val = cls._parse_hci_read_rssi(cmd_res.stdout)
                        if val is not None:
                            return val
        except Exception:
            pass
        try:
            res = subprocess.run(
                ["hcitool", "rssi", mac],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=1.5,
            )
            if res.returncode == 0 and res.stdout:
                m = re.search(r"RSSI return value:\s*(-?\d+)", res.stdout)
                if m:
                    val = int(m.group(1))
                    if -120 <= val <= 20:
                        return val
        except Exception:
            pass
        return None

    @classmethod
    def _cleanup_stale_le_handle(cls, pbus: Any, device_path: Optional[str], mac: str) -> bool:
        cleaned = False
        if pbus is not None and device_path:
            try:
                import dbus

                dev_obj = pbus.get_object("org.bluez", device_path)
                dbus.Interface(dev_obj, "org.bluez.Device1").Disconnect(timeout=2.0)
                cleaned = True
            except Exception:
                pass
        try:
            con_res = subprocess.run(
                ["hcitool", "con"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=1.5,
            )
            if con_res.returncode == 0 and con_res.stdout:
                handle = cls._parse_hcitool_con_handle(con_res.stdout, mac)
                if handle is not None:
                    subprocess.run(
                        ["hcitool", "ledc", str(handle)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=1.5,
                        check=False,
                    )
                    cleaned = True
        except Exception:
            pass
        if cleaned:
            time.sleep(0.15)
        return cleaned

    @staticmethod
    def _compact_rx_log(raw_json: str, max_len: int = 220) -> str:
        return " ".join(str(raw_json or "").split())[:max_len]

    @staticmethod
    def _is_l2cap_unsupported_error(exc: BaseException) -> bool:
        err_no = getattr(exc, "errno", None)
        return err_no in {
            errno.EPROTONOSUPPORT,
            errno.EAFNOSUPPORT,
            errno.EACCES,
            errno.EPERM,
            errno.ENOPROTOOPT,
            errno.EINVAL,
        }

    @staticmethod
    def _build_navi_logical_key(proto: str, payload: dict[str, Any]) -> tuple[Any, ...]:
        """Extract logical navigation fields ignoring wall-clock `remain_time` churn when stationary."""
        if payload.get("msg_id") == 15:
            return ("stop",)
        if proto == "old":
            return (
                "old",
                payload.get("icon"),
                payload.get("next_road"),
                payload.get("cur_retain_distance"),
                payload.get("path_retain_distance"),
                payload.get("remain_time"),
            )
        return (
            "new",
            payload.get("icon"),
            payload.get("next_road"),
            payload.get("cur_road"),
            payload.get("cur_retain_distance"),
            payload.get("cur_unittype"),
            payload.get("path_retain_distance"),
            payload.get("path_cur_unittype"),
            payload.get("cur_retain_time"),
            payload.get("retain_rate"),
        )

    def _should_send_navi_payload(
        self,
        *,
        logical_key: tuple[Any, ...],
        force: bool,
        now_m: float,
    ) -> bool:
        """Return True if a nav payload should be transmitted (deduplicates 1Hz wall-clock ETA churn)."""
        if force:
            return True
        if logical_key != self._last_sent_logical_key:
            return True
        if logical_key != ("stop",) and (now_m - self._last_navi_tx_mono) >= 30.0:
            return True
        return False

    def _is_peer_bonded(self, pbus: Any, local_mac: str, peer_mac: str) -> bool:
        """Return True if `peer_mac` already has a stored BLE `[LongTermKey]` or BlueZ `Paired=True`."""
        if has_stored_ble_ltk(local_mac, peer_mac):
            return True
        if pbus is None:
            return False
        try:
            import dbus

            om = dbus.Interface(pbus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
            prefix = self._adapter_path.rstrip("/") + "/"
            clean_peer = sanitize_cluster_ble_mac(peer_mac)
            for path, ifaces in om.GetManagedObjects().items():
                if not str(path).startswith(prefix):
                    continue
                dp = ifaces.get("org.bluez.Device1")
                if not dp:
                    continue
                if sanitize_cluster_ble_mac(str(dp.get("Address", ""))) == clean_peer:
                    return bool(dp.get("Paired") or dp.get("Bonded"))
        except Exception:
            pass
        return False

    def _notify_bt_bonded(self, reason: str) -> None:
        cb = self._on_bt_bonded
        if cb is None:
            return
        try:
            cb(reason)
        except Exception as exc:
            logger.debug("Cluster BLE on_bt_bonded(%s) skipped: %s", reason, exc)

    def _pair_via_bluez_dbus(self, pbus: Any, peer_mac: str) -> bool:
        """One-shot BLE SMP Just-Works bonding via BlueZ `Device1.Pair()` when L2CAP is released."""
        if pbus is None or sys.platform != "linux":
            return False
        clean_peer = sanitize_cluster_ble_mac(peer_mac)
        if not clean_peer:
            return False
        import dbus

        adapter = dbus.Interface(pbus.get_object("org.bluez", self._adapter_path), "org.bluez.Adapter1")

        def _find_dev() -> tuple[Optional[str], bool]:
            om = dbus.Interface(pbus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
            prefix = self._adapter_path.rstrip("/") + "/"
            for path, ifaces in om.GetManagedObjects().items():
                if not str(path).startswith(prefix):
                    continue
                dp = ifaces.get("org.bluez.Device1")
                if not dp:
                    continue
                if sanitize_cluster_ble_mac(str(dp.get("Address", ""))) == clean_peer:
                    return str(path), bool(dp.get("Paired") or dp.get("Bonded"))
            return None, False

        dev_path, was_paired = _find_dev()
        if dev_path is not None and was_paired:
            # Stale bond after cluster factory reset: clear before re-pairing
            logger.info("Cluster BLE removing stale BlueZ bond %s before fresh Pair()", clean_peer)
            try:
                adapter.RemoveDevice(dev_path, timeout=3.0)
                time.sleep(0.25)
            except Exception as exc:
                logger.debug("Cluster BLE RemoveDevice(%s) skipped: %s", clean_peer, exc)
            dev_path = None

        if dev_path is None:
            disc_started = False
            try:
                try:
                    adapter.SetDiscoveryFilter(
                        {"Transport": dbus.String("le"), "DuplicateData": dbus.Boolean(True)},
                        timeout=2.0,
                    )
                except Exception:
                    pass
                try:
                    adapter.StartDiscovery(timeout=3.0)
                    disc_started = True
                except Exception as exc:
                    if "InProgress" in str(exc):
                        disc_started = True
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not self._abort_connect_check():
                    dev_path, _ = _find_dev()
                    if dev_path is not None:
                        break
                    time.sleep(0.20)
            finally:
                if disc_started:
                    try:
                        adapter.StopDiscovery(timeout=2.0)
                    except Exception:
                        pass
                try:
                    adapter.SetDiscoveryFilter({}, timeout=2.0)
                except Exception:
                    pass

        if dev_path is None or self._abort_connect_check():
            logger.info("Cluster BLE BlueZ Pair() skipped: %s not visible on %s", clean_peer, self._adapter_name)
            return False

        dev_iface = dbus.Interface(pbus.get_object("org.bluez", dev_path), "org.bluez.Device1")
        props_iface = dbus.Interface(pbus.get_object("org.bluez", dev_path), "org.freedesktop.DBus.Properties")
        paired_ok = False
        try:
            logger.info("Cluster BLE initiating BlueZ SMP Pair() for %s...", clean_peer)
            dev_iface.Pair(timeout=10.0)
            paired_ok = True
        except Exception as exc:
            err_s = str(exc)
            if "AlreadyExists" in err_s:
                paired_ok = True
            else:
                logger.info("Cluster BLE BlueZ Pair(%s) did not complete: %s", clean_peer, err_s)
        try:
            _, now_paired = _find_dev()
            paired_ok = bool(paired_ok or now_paired)
        except Exception:
            pass
        if paired_ok:
            try:
                props_iface.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True))
            except Exception:
                pass
            self._notify_bt_bonded("cluster_ble_pair")
            logger.info("Cluster BLE BlueZ SMP Pair() succeeded for %s", clean_peer)
        try:
            dev_iface.Disconnect(timeout=2.5)
        except Exception:
            pass
        time.sleep(0.30)
        return paired_ok

    def _should_transmit_navi_locked(self, now_m: float) -> bool:
        """Gate NAVI transmission until post_version handshake completes (or 2.0s fallback fires) and SMP isn't pending."""
        if not self._post_version_sent or self._awaiting_smp_encrypt:
            return False
        has_update = (self._desired_gen != self._sent_gen) or self._force_push
        if not has_update:
            return False
        if self._force_push or (not self._navi_active):
            return True
        return (now_m - self._navi_tx_ts()) >= 0.25

    def _handle_rx_json(
        self,
        *,
        pbus: Any,
        l2cap_client: Optional[DirectL2capAttClient],
        write_path: Optional[str],
        write_mode: str,
        raw_json: str,
    ) -> str:
        with self._lock:
            self._rx_messages += 1
        try:
            obj = json.loads(raw_json)
        except Exception:
            logger.debug("Cluster BLE << non-JSON: %r", raw_json[:120])
            return write_mode
        if not isinstance(obj, dict):
            return write_mode

        msg_id = obj.get("msg_id")
        if "version" in obj and isinstance(obj.get("version"), str):
            ver_str = obj["version"]
            kv = parse_thinkerride_version_kv(ver_str)
            cv = kv.get("CV", "")
            detected = "new" if cv else "old"
            with self._lock:
                self._cluster_version = ver_str
                self._cluster_cv = cv
                self._detected_proto = detected
                should_post = not self._post_version_sent
                self._post_version_sent = True
                box_name = self._box_name
                if self._navi_active:
                    self._desired_gen += 1
                    self._force_push = True
                    self._wake_evt.set()
            logger.info(
                "Cluster BLE version=%s (CV=%r) -> auto proto=%s",
                ver_str,
                cv,
                detected,
            )
            if should_post:
                for p in build_ble_handshake_payloads(
                    "post_version",
                    box_name=box_name,
                    clock_synced=bool(self._is_clock_synced()),
                ):
                    try:
                        _, write_mode, _ = self._send_json_active(
                            pbus=pbus,
                            l2cap_client=l2cap_client,
                            write_path=write_path,
                            payload_obj=p,
                            write_mode=write_mode,
                        )
                    except Exception as exc:
                        logger.debug("Cluster BLE post-version send skipped: %s", exc)
        elif msg_id == 10:
            compact = self._compact_rx_log(raw_json)
            now_m = time.monotonic()
            with self._lock:
                first_hb = not self._hb_logged_this_conn
                self._hb_logged_this_conn = True
                want_time_reply = (
                    obj.get("item") == 4
                    and bool(self._is_clock_synced())
                    and (now_m - self._last_time_reply_mono) >= 10.0
                )
                if want_time_reply:
                    self._last_time_reply_mono = now_m
            if first_hb:
                logger.info("Cluster BLE << heartbeat active (%s); suppressing further msg_id=10", compact)
            else:
                logger.debug("Cluster BLE << %s", compact)
            if want_time_reply:
                try:
                    tag_val = int(obj.get("tag", 0) or 0)
                except (TypeError, ValueError):
                    tag_val = 0
                try:
                    _, write_mode, _ = self._send_json_active(
                        pbus=pbus,
                        l2cap_client=l2cap_client,
                        write_path=write_path,
                        payload_obj=build_ble_time_payload(tag=tag_val),
                        write_mode=write_mode,
                    )
                    logger.debug("Cluster BLE -> replied msg_id=11 time sync (tag=%d)", tag_val)
                except Exception as exc:
                    logger.debug("Cluster BLE msg_id=11 time reply skipped: %s", exc)
        elif obj.get("func") == "PAIR" or obj.get("act") in ("send_pairinfo", "send_pairresult") or msg_id in (13, 27):
            logger.info("Cluster BLE << %s", self._compact_rx_log(raw_json))
            act = str(obj.get("act") or "")
            if act == "send_pairinfo":
                try:
                    info_val = int(obj.get("info", 0) or 0)
                except (TypeError, ValueError):
                    info_val = 0
                if info_val == 1 and l2cap_client is not None:
                    with self._lock:
                        cur_sec = self._security_level
                        already_tried = self._smp_upgrade_attempted_this_conn
                        peer_mac = self._device_mac
                        post_sent = self._post_version_sent
                        box_name = self._box_name
                    if cur_sec >= BT_SECURITY_MEDIUM:
                        with self._lock:
                            self._awaiting_smp_encrypt = False
                        logger.debug("Cluster BLE send_pairinfo=1: link already encrypted (level=%d)", cur_sec)
                    elif not already_tried:
                        with self._lock:
                            self._smp_upgrade_attempted_this_conn = True
                            self._awaiting_smp_encrypt = True
                        ok, new_lvl, why = l2cap_client.upgrade_security(
                            BT_SECURITY_MEDIUM,
                            timeout_s=4.0,
                            abort_check=self._abort_connect_check,
                        )
                        if ok and new_lvl >= BT_SECURITY_MEDIUM:
                            with self._lock:
                                self._security_level = new_lvl
                                self._bonded = True
                                self._awaiting_smp_encrypt = False
                                self._post_version_sent = True
                                self._lane_clear_sent_for_active = False
                                if self._navi_active:
                                    self._desired_gen += 1
                                    self._force_push = True
                                    self._wake_evt.set()
                            logger.info(
                                "Cluster BLE SMP encrypted in-place (%s): security_level=%d (%s)",
                                peer_mac or l2cap_client.peer_mac,
                                new_lvl,
                                why,
                            )
                            self._notify_bt_bonded("cluster_ble_smp")
                            for p in build_ble_handshake_payloads(
                                "post_version",
                                box_name=box_name,
                                clock_synced=bool(self._is_clock_synced()),
                            ):
                                try:
                                    _, write_mode, _ = self._send_json_active(
                                        pbus=pbus,
                                        l2cap_client=l2cap_client,
                                        write_path=write_path,
                                        payload_obj=p,
                                        write_mode=write_mode,
                                    )
                                except Exception:
                                    break
                        else:
                            with self._lock:
                                self._security_level = new_lvl
                                self._awaiting_smp_encrypt = False
                                can_pair_fallback = bool(
                                    peer_mac and peer_mac not in self._bluez_pair_attempted_macs
                                )
                                if can_pair_fallback:
                                    self._needs_bluez_pair_mac = peer_mac
                                    self._wake_evt.set()
                            logger.info(
                                "Cluster BLE in-place SMP upgrade incomplete (%s): level=%d reason=%s%s",
                                peer_mac or l2cap_client.peer_mac,
                                new_lvl,
                                why,
                                " -> scheduling BlueZ Pair() fallback" if can_pair_fallback else "",
                            )
            elif act == "send_pairresult":
                try:
                    res_val = int(obj.get("result", 0) or 0)
                except (TypeError, ValueError):
                    res_val = 0
                with self._lock:
                    self._pair_result = res_val
                    if res_val >= 1:
                        self._bonded = True
        return write_mode

    def _connect_via_l2cap_att(
        self,
        pbus: Any,
        peer_mac: str,
        preferred_addr_type: str = "",
        timeout_s: float = 7.5,
    ) -> tuple[DirectL2capAttClient, dict[str, Any]]:
        local_mac = self._get_local_adapter_mac(pbus)
        already_bonded = self._is_peer_bonded(pbus, local_mac, peer_mac)
        pref = preferred_addr_type if preferred_addr_type in ("public", "random") else self._last_good_addr_type
        if pref in ("public", "random"):
            alt = "random" if pref == "public" else "public"
            type_order = (pref, alt)
        else:
            # Realtek RTL8762 ThinkerRide clusters (Kove 450RR CQKY_xxxx) advertise Static Random addresses.
            type_order = ("random", "public")

        transient_errnos = {
            errno.ENOSYS,
            errno.EBUSY,
            errno.EAGAIN,
            getattr(errno, "EALREADY", 114),
        }
        last_exc: Optional[Exception] = None
        for atype in type_order:
            sec_plan = (BT_SECURITY_MEDIUM, BT_SECURITY_LOW) if already_bonded else (BT_SECURITY_LOW,)
            for req_sec in sec_plan:
                sec_tag = "MEDIUM" if req_sec >= BT_SECURITY_MEDIUM else "LOW"
                fallback_to_low = False
                for attempt in range(2):
                    if self._abort_connect_check():
                        raise InterruptedError("Cluster BLE L2CAP connect aborted")
                    cli = DirectL2capAttClient()
                    try:
                        logger.info(
                            "Cluster BLE direct L2CAP ATT connect to %s (%s, sec=%s)...",
                            peer_mac,
                            atype,
                            sec_tag,
                        )
                        cli.connect(
                            peer_mac,
                            addr_type=atype,
                            local_mac=local_mac,
                            timeout_s=timeout_s,
                            security_level=req_sec,
                            abort_check=self._abort_connect_check,
                        )
                        gatt = cli.setup_thinkerride_gatt(abort_check=self._abort_connect_check)
                        with self._lock:
                            self._last_good_addr_type = atype
                        return cli, gatt
                    except Exception as exc:
                        last_exc = exc
                        cli.close()
                        err_no = getattr(exc, "errno", None)
                        if attempt == 0 and err_no in transient_errnos and not self._abort_connect_check():
                            logger.info(
                                "Cluster BLE direct L2CAP ATT (%s, %s, sec=%s) transient (%s) -> retrying once",
                                peer_mac,
                                atype,
                                sec_tag,
                                exc,
                            )
                            time.sleep(0.35)
                            continue
                        if req_sec >= BT_SECURITY_MEDIUM and not self._abort_connect_check():
                            logger.info(
                                "Cluster BLE direct L2CAP ATT (%s, %s, sec=MEDIUM) failed (%s) -> retrying LOW",
                                peer_mac,
                                atype,
                                exc,
                            )
                            fallback_to_low = True
                            break
                        logger.info("Cluster BLE direct L2CAP ATT (%s, %s) failed: %s", peer_mac, atype, exc)
                        break
                if not fallback_to_low:
                    break
        assert last_exc is not None
        raise last_exc

    def _worker_loop(self) -> None:
        if sys.platform != "linux":
            # Non-Linux dev environments (macOS unit tests): idle cleanly on _wake_evt.
            while not self._stop_evt.is_set():
                with self._lock:
                    if not self._allowed or not self._enabled:
                        self._released_evt.set()
                self._wake_evt.wait(0.5)
                self._wake_evt.clear()
            return

        import dbus

        pbus: Any = None
        l2cap_client: Optional[DirectL2capAttClient] = None
        device_path: Optional[str] = None
        write_path: Optional[str] = None
        write_mode = "command"
        notify_path: Optional[str] = None
        notify_fd: Optional[int] = None
        notify_started = False
        last_conn_check = 0.0
        backoff_until = 0.0

        try:
            while not self._stop_evt.is_set():
                with self._lock:
                    allowed = self._allowed and self._enabled
                    saved_mac = self._saved_mac

                if not allowed or self._reconnect_evt.is_set():
                    was_reconn = self._reconnect_evt.is_set()
                    if was_reconn:
                        self._reconnect_evt.clear()
                    if device_path is not None or l2cap_client is not None or self._connected or self._scanning:
                        self._teardown_connection(
                            pbus,
                            l2cap_client=l2cap_client,
                            device_path=device_path,
                            write_path=write_path,
                            write_mode=write_mode,
                            notify_path=notify_path,
                            notify_fd=notify_fd,
                            notify_started=notify_started,
                            send_end_navi=not was_reconn,
                        )
                    l2cap_client = None
                    device_path = None
                    write_path = None
                    notify_path = None
                    notify_fd = None
                    notify_started = False
                    if not allowed:
                        with self._lock:
                            self._last_error = ""
                        self._released_evt.set()
                        self._wake_evt.wait(0.5)
                        self._wake_evt.clear()
                        continue

                if pbus is None:
                    try:
                        pbus = dbus.SystemBus(private=True)
                        if hasattr(pbus, "set_exit_on_disconnect"):
                            pbus.set_exit_on_disconnect(False)
                    except Exception as exc:
                        with self._lock:
                            self._last_error = f"DBus错误: {exc}"
                        self._stop_evt.wait(2.0)
                        continue

                # 1. Connect + GATT discovery if not currently connected
                if not self._connected:
                    now_m = time.monotonic()
                    if now_m < backoff_until:
                        self._wake_evt.wait(min(0.5, backoff_until - now_m))
                        self._wake_evt.clear()
                        continue

                    # Allow AIC8800D80 UART HCI ~0.35s to finish phone Classic ACL teardown before LE connect
                    settle_rem = (self._allowed_since_mono + 0.35) - now_m
                    if settle_rem > 0.02:
                        self._wake_evt.wait(min(0.35, settle_rem))
                        self._wake_evt.clear()
                        continue

                    try:
                        cached = self._find_candidate_device(pbus, saved_mac)
                        cand: Optional[dict[str, Any]] = None
                        l2cap_client = None
                        connected_via_l2cap = False
                        mtu = 0

                        # Fast path: when saved_mac is known, try Direct L2CAP ATT immediately (~1-3s)
                        # even if BlueZ still caches Connected=True from a previous process.
                        if saved_mac:
                            if cached is not None and cached.get("connected"):
                                self._cleanup_stale_le_handle(pbus, cached.get("path"), saved_mac)
                            fast_alias = (
                                cached["alias"]
                                if (cached is not None and cached.get("address") == saved_mac)
                                else (
                                    self._device_name
                                    if (self._device_mac == saved_mac and self._device_name)
                                    else saved_mac
                                )
                            )
                            fast_atype = (
                                str(cached.get("addr_type") or "")
                                if (cached is not None and cached.get("address") == saved_mac)
                                else ""
                            )
                            with self._lock:
                                if not (self._allowed and self._enabled):
                                    continue
                                self._connecting = True
                                self._device_name = fast_alias
                                self._device_mac = saved_mac
                                self._last_error = ""
                            try:
                                l2cap_client, l2_gatt = self._connect_via_l2cap_att(
                                    pbus,
                                    saved_mac,
                                    preferred_addr_type=fast_atype,
                                )
                                write_mode = l2_gatt["write_mode"]
                                mtu = int(l2_gatt["mtu"])
                                connected_via_l2cap = True
                                cand = {
                                    "path": cached.get("path") if cached is not None else None,
                                    "address": saved_mac,
                                    "alias": fast_alias,
                                    "connected": False,
                                    "exact": True,
                                    "rssi": cached.get("rssi", -127) if cached is not None else -127,
                                    "addr_type": l2cap_client.addr_type,
                                    "transport": "l2cap_att",
                                }
                            except Exception as fast_exc:
                                if self._abort_connect_check():
                                    raise
                                logger.info(
                                    "Cluster BLE fast L2CAP to saved MAC %s failed (%s) -> falling back to scan",
                                    saved_mac,
                                    fast_exc,
                                )
                                self._cleanup_stale_le_handle(pbus, cached.get("path") if cached else None, saved_mac)
                                with self._lock:
                                    self._connecting = False

                        if l2cap_client is None:
                            cand = cached if (cached is not None and (not saved_mac or cached.get("connected"))) else None
                            if cand is None:
                                cand = self._discover_cluster_ble(pbus, saved_mac)

                            if cand is None and saved_mac:
                                with self._lock:
                                    n_seen = self._last_scan_count
                                    self._last_error = f"未连上目标仪表 {saved_mac} (扫描见 {n_seen} 台)"
                                backoff_until = time.monotonic() + 5.0
                                continue

                            if cand is None:
                                with self._lock:
                                    n_seen = self._last_scan_count
                                    self._last_error = f"未发现 CQKY 仪表 BLE 广播 (扫描见 {n_seen} 台)"
                                backoff_until = time.monotonic() + 5.0
                                continue

                            with self._lock:
                                if not (self._allowed and self._enabled):
                                    continue
                                self._connecting = True
                                self._device_name = cand["alias"]
                                self._device_mac = cand["address"]
                                self._last_error = ""

                            use_existing_bluez = bool(
                                cand.get("transport") == "bluez"
                                and cand.get("path")
                                and cand.get("connected")
                            )

                            if not use_existing_bluez:
                                time.sleep(0.15)
                                try:
                                    l2cap_client, l2_gatt = self._connect_via_l2cap_att(
                                        pbus,
                                        cand["address"],
                                        preferred_addr_type=str(cand.get("addr_type") or ""),
                                    )
                                    write_mode = l2_gatt["write_mode"]
                                    mtu = int(l2_gatt["mtu"])
                                    connected_via_l2cap = True
                                except Exception as l2_exc:
                                    if (
                                        not self._is_l2cap_unsupported_error(l2_exc)
                                        or not cand.get("path")
                                        or self._abort_connect_check()
                                    ):
                                        raise
                                    logger.info(
                                        "Cluster BLE L2CAP unsupported (%s) -> trying BlueZ fallback for %s",
                                        l2_exc,
                                        cand["address"],
                                    )
                                    use_existing_bluez = True

                            if use_existing_bluez and l2cap_client is None:
                                try:
                                    device_path = cand["path"]
                                    dev_iface = dbus.Interface(
                                        pbus.get_object("org.bluez", device_path),
                                        "org.bluez.Device1",
                                    )
                                    if not cand["connected"]:
                                        logger.info(
                                            "Cluster BLE connecting via BlueZ to %s [%s]...",
                                            cand["alias"],
                                            cand["address"],
                                        )
                                        dev_iface.Connect(timeout=8.0)

                                    props_iface = dbus.Interface(
                                        pbus.get_object("org.bluez", device_path),
                                        "org.freedesktop.DBus.Properties",
                                    )
                                    gatt_info: Optional[dict[str, Any]] = None
                                    res_deadline = time.monotonic() + 6.0
                                    while time.monotonic() < res_deadline and not self._stop_evt.is_set():
                                        if self._abort_connect_check():
                                            break
                                        resolved = bool(props_iface.Get("org.bluez.Device1", "ServicesResolved"))
                                        if resolved:
                                            gatt_info = self._find_gatt_characteristics(pbus, device_path)
                                            if gatt_info is not None:
                                                break
                                        self._stop_evt.wait(0.15)

                                    if self._abort_connect_check():
                                        raise InterruptedError("Cluster BLE aborted")
                                    if gatt_info is None:
                                        raise RuntimeError("GATT 服务 (E0FF/FFE1) 未就绪")

                                    write_path = gatt_info["write_path"]
                                    write_mode = gatt_info["write_mode"]
                                    notify_path = gatt_info["notify_path"]
                                    mtu = int(gatt_info.get("mtu", 0) or 0)

                                    if notify_path is not None:
                                        nc = dbus.Interface(
                                            pbus.get_object("org.bluez", notify_path),
                                            "org.bluez.GattCharacteristic1",
                                        )
                                        try:
                                            fd_obj, acq_mtu = nc.AcquireNotify({}, timeout=3.0)
                                            notify_fd = fd_obj.take()
                                            os.set_blocking(notify_fd, False)
                                            if int(acq_mtu or 0) > 0:
                                                mtu = int(acq_mtu)
                                        except Exception as exc:
                                            logger.debug("AcquireNotify fallback to StartNotify (%s): %s", notify_path, exc)
                                            try:
                                                nc.StartNotify(timeout=3.0)
                                                notify_started = True
                                            except Exception as exc2:
                                                logger.debug("StartNotify skipped: %s", exc2)
                                except Exception as bz_exc:
                                    logger.info(
                                        "Cluster BLE BlueZ connect failed (%s): %s -> fallback L2CAP ATT",
                                        cand.get("address") or "?",
                                        bz_exc,
                                    )
                                    try:
                                        if device_path is not None:
                                            dbus.Interface(
                                                pbus.get_object("org.bluez", device_path),
                                                "org.bluez.Device1",
                                            ).Disconnect(timeout=2.0)
                                    except Exception:
                                        pass
                                    device_path = None
                                    write_path = None
                                    notify_path = None
                                    self._close_fd_quiet(notify_fd)
                                    notify_fd = None
                                    notify_started = False
                                    if not cand.get("address") or self._abort_connect_check():
                                        raise
                                    time.sleep(0.20)
                                    l2cap_client, l2_gatt = self._connect_via_l2cap_att(
                                        pbus,
                                        cand["address"],
                                        preferred_addr_type=str(cand.get("addr_type") or ""),
                                    )
                                    write_mode = l2_gatt["write_mode"]
                                    mtu = int(l2_gatt["mtu"])
                                    connected_via_l2cap = True

                        assert cand is not None
                        tr_name = "l2cap_att" if connected_via_l2cap else "bluez"
                        at_name = (
                            l2cap_client.addr_type
                            if l2cap_client is not None
                            else str(cand.get("addr_type") or "")
                        )
                        sec_lvl = (
                            l2cap_client.get_security_level()
                            if l2cap_client is not None
                            else BT_SECURITY_MEDIUM
                        )
                        local_mac_now = self._get_local_adapter_mac(pbus)
                        bonded_now = bool(
                            sec_lvl >= BT_SECURITY_MEDIUM
                            or self._is_peer_bonded(pbus, local_mac_now, cand["address"])
                        )
                        with self._lock:
                            self._connecting = False
                            self._connected = True
                            self._transport = tr_name
                            self._addr_type = at_name
                            self._mtu = mtu
                            self._security_level = sec_lvl
                            self._bonded = bonded_now
                            self._pair_result = None
                            self._seq = 0
                            self._rx_assembler.clear()
                            self._post_version_sent = False
                            self._hb_logged_this_conn = False
                            self._smp_upgrade_attempted_this_conn = False
                            self._lane_clear_sent_for_active = False
                            self._last_sent_json = ""
                            self._last_sent_logical_key = None
                            self._last_logged_navi_icon = None
                            self._connected_mono = time.monotonic()
                            if self._navi_active:
                                self._desired_gen += 1
                                self._force_push = True

                        logger.info(
                            "Cluster BLE connected (%s): %s [%s] mode=%s mtu=%d sec=%d bonded=%s",
                            tr_name,
                            cand["alias"],
                            cand["address"],
                            write_mode,
                            mtu,
                            sec_lvl,
                            bonded_now,
                        )
                        if not saved_mac and cand["address"] and self._on_device_learned is not None:
                            try:
                                self._on_device_learned(cand["address"], cand["alias"])
                            except Exception:
                                pass

                        for p in build_ble_handshake_payloads("init", box_name=self._box_name):
                            _, write_mode, _ = self._send_json_active(
                                pbus=pbus,
                                l2cap_client=l2cap_client,
                                write_path=write_path,
                                payload_obj=p,
                                write_mode=write_mode,
                            )
                        last_conn_check = time.monotonic()
                    except Exception as exc:
                        err_s = str(exc)
                        with self._lock:
                            self._last_error = err_s[:160]
                        logger.info("Cluster BLE connect/setup incomplete (%s): %s", self._device_mac or "?", err_s)
                        self._teardown_connection(
                            pbus,
                            l2cap_client=l2cap_client,
                            device_path=device_path,
                            write_path=write_path,
                            write_mode=write_mode,
                            notify_path=notify_path,
                            notify_fd=notify_fd,
                            notify_started=notify_started,
                            send_end_navi=False,
                        )
                        l2cap_client = None
                        device_path = None
                        write_path = None
                        notify_path = None
                        notify_fd = None
                        notify_started = False
                        backoff_until = time.monotonic() + 5.0
                        continue

                # 2. Connected servicing loop: drain notifications, fallback post-version handshake, push navi deltas
                if l2cap_client is not None:
                    try:
                        chunks = l2cap_client.poll_notifications(timeout_s=0.10)
                        for chunk in chunks:
                            for obj_s in self._rx_assembler.feed(chunk):
                                write_mode = self._handle_rx_json(
                                    pbus=pbus,
                                    l2cap_client=l2cap_client,
                                    write_path=None,
                                    write_mode=write_mode,
                                    raw_json=obj_s,
                                )
                    except Exception as exc:
                        with self._lock:
                            self._last_error = str(exc)[:160]
                        self._teardown_connection(
                            pbus,
                            l2cap_client=l2cap_client,
                            device_path=device_path,
                            write_path=write_path,
                            write_mode=write_mode,
                            notify_path=notify_path,
                            notify_fd=notify_fd,
                            notify_started=notify_started,
                            send_end_navi=False,
                        )
                        l2cap_client = None
                        device_path = None
                        write_path = None
                        notify_path = None
                        notify_fd = None
                        notify_started = False
                        backoff_until = time.monotonic() + 2.5
                        continue
                    self._wake_evt.clear()
                elif notify_fd is not None:
                    try:
                        rlist, _, _ = select.select([notify_fd], [], [], 0.10)
                        if rlist:
                            while True:
                                try:
                                    chunk = os.read(notify_fd, 1024)
                                except BlockingIOError:
                                    break
                                if not chunk:
                                    raise EOFError("Cluster BLE notify fd closed")
                                for obj_s in self._rx_assembler.feed(chunk):
                                    if write_path is not None:
                                        write_mode = self._handle_rx_json(
                                            pbus=pbus,
                                            l2cap_client=None,
                                            write_path=write_path,
                                            write_mode=write_mode,
                                            raw_json=obj_s,
                                        )
                    except Exception as exc:
                        with self._lock:
                            self._last_error = str(exc)[:160]
                        self._teardown_connection(
                            pbus,
                            l2cap_client=None,
                            device_path=device_path,
                            write_path=write_path,
                            write_mode=write_mode,
                            notify_path=notify_path,
                            notify_fd=notify_fd,
                            notify_started=notify_started,
                            send_end_navi=False,
                        )
                        l2cap_client = None
                        device_path = None
                        write_path = None
                        notify_path = None
                        notify_fd = None
                        notify_started = False
                        backoff_until = time.monotonic() + 2.0
                        continue
                    self._wake_evt.clear()
                else:
                    self._wake_evt.wait(0.12)
                    self._wake_evt.clear()

                now_m = time.monotonic()

                # Poll live BLE link RSSI every ~4s while connected (non-blocking relative to TX)
                with self._lock:
                    need_rssi = (
                        self._connected
                        and bool(self._device_mac)
                        and (now_m - self._rssi_updated_mono) >= 4.0
                    )
                    rssi_mac = self._device_mac
                if need_rssi and rssi_mac:
                    live_rssi = self._query_connected_rssi(rssi_mac)
                    with self._lock:
                        self._rssi_updated_mono = now_m
                        if live_rssi is not None:
                            self._rssi_dbm = live_rssi

                # One-shot BlueZ Device1.Pair() fallback when cluster asked send_pairinfo=1 and in-place SMP did not finish
                with self._lock:
                    pair_target_mac = self._needs_bluez_pair_mac
                    if pair_target_mac:
                        self._needs_bluez_pair_mac = ""
                        self._bluez_pair_attempted_macs.add(pair_target_mac)
                if pair_target_mac:
                    self._teardown_connection(
                        pbus,
                        l2cap_client=l2cap_client,
                        device_path=device_path,
                        write_path=write_path,
                        write_mode=write_mode,
                        notify_path=notify_path,
                        notify_fd=notify_fd,
                        notify_started=notify_started,
                        send_end_navi=False,
                    )
                    l2cap_client = None
                    device_path = None
                    write_path = None
                    notify_path = None
                    notify_fd = None
                    notify_started = False
                    self._pair_via_bluez_dbus(pbus, pair_target_mac)
                    backoff_until = 0.0
                    continue

                # Periodic Connected check (~2s) so cluster power-off is noticed promptly
                if l2cap_client is None and device_path is not None and (now_m - last_conn_check) >= 2.0:
                    last_conn_check = now_m
                    try:
                        props_iface = dbus.Interface(
                            pbus.get_object("org.bluez", device_path),
                            "org.freedesktop.DBus.Properties",
                        )
                        if not bool(props_iface.Get("org.bluez.Device1", "Connected")):
                            raise ConnectionError("Cluster BLE Device1.Connected=False")
                    except Exception as exc:
                        with self._lock:
                            self._last_error = str(exc)[:160]
                        self._teardown_connection(
                            pbus,
                            l2cap_client=None,
                            device_path=device_path,
                            write_path=write_path,
                            write_mode=write_mode,
                            notify_path=notify_path,
                            notify_fd=notify_fd,
                            notify_started=notify_started,
                            send_end_navi=False,
                        )
                        l2cap_client = None
                        device_path = None
                        write_path = None
                        notify_path = None
                        notify_fd = None
                        notify_started = False
                        backoff_until = time.monotonic() + 2.5
                        continue

                # Poll live BLE link RSSI every ~4s while connected (non-blocking relative to TX)
                with self._lock:
                    need_rssi = (
                        self._connected
                        and bool(self._device_mac)
                        and (now_m - self._rssi_updated_mono) >= 4.0
                    )
                    rssi_mac = self._device_mac
                if need_rssi and rssi_mac:
                    live_rssi = self._query_connected_rssi(rssi_mac)
                    with self._lock:
                        self._rssi_updated_mono = now_m
                        if live_rssi is not None:
                            self._rssi_dbm = live_rssi

                # If cluster did not answer msg_id=13 within 2.0s (and SMP isn't pending), proceed with post_version anyway
                with self._lock:
                    need_post_fb = (
                        (not self._post_version_sent)
                        and (not self._awaiting_smp_encrypt)
                        and (now_m - self._connected_mono) >= 2.0
                    )
                    if need_post_fb:
                        self._post_version_sent = True
                    box_name = self._box_name
                if need_post_fb and (l2cap_client is not None or write_path is not None):
                    for p in build_ble_handshake_payloads(
                        "post_version",
                        box_name=box_name,
                        clock_synced=bool(self._is_clock_synced()),
                    ):
                        try:
                            _, write_mode, _ = self._send_json_active(
                                pbus=pbus,
                                l2cap_client=l2cap_client,
                                write_path=write_path,
                                payload_obj=p,
                                write_mode=write_mode,
                            )
                        except Exception:
                            break

                # Transmit pending navigation update if ready (after post_version completes)
                with self._lock:
                    is_active = self._navi_active
                    can_tx = self._should_transmit_navi_locked(now_m)
                    if can_tx:
                        gen_snap = self._desired_gen
                        force_snap = self._force_push
                        proto = self._effective_proto_locked()
                        need_lane_clear = is_active and (not self._lane_clear_sent_for_active)
                        if is_active:
                            payload = format_ble_navi_payload(
                                turn_icon=self._navi_icon,
                                next_road=self._navi_next_road,
                                current_road=self._navi_current_road,
                                turn_dist_m=self._navi_turn_dist_m,
                                total_dist_m=self._navi_total_dist_m,
                                remain_time_s=self._navi_remain_time_s,
                                proto=proto,
                                arrival_epoch_s=self._navi_arrival_epoch_s,
                                retain_rate=self._navi_retain_rate,
                            )
                            summary = (
                                f"[{proto}] icon={self._navi_icon} {self._navi_turn_dist_m}m -> "
                                f"{self._navi_next_road or '前方'}"
                            )
                            cur_icon = self._navi_icon
                        else:
                            payload = build_ble_end_navi_payload()
                            summary = f"[{proto}] stop_navi (msg_id=15)"
                            cur_icon = None
                        logical_key = self._build_navi_logical_key(proto, payload)
                        should_send = self._should_send_navi_payload(
                            logical_key=logical_key,
                            force=force_snap,
                            now_m=now_m,
                        )
                        prev_logged_icon = self._last_logged_navi_icon
                    else:
                        payload = None
                        summary = ""
                        gen_snap = 0
                        force_snap = False
                        proto = "new"
                        need_lane_clear = False
                        logical_key = ()
                        should_send = False
                        cur_icon = None
                        prev_logged_icon = None

                if payload is not None and (l2cap_client is not None or write_path is not None):
                    cur_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                    if should_send:
                        try:
                            if need_lane_clear:
                                lane_obj = build_ble_lane_clear_payload(proto)
                                _, write_mode, _ = self._send_json_active(
                                    pbus=pbus,
                                    l2cap_client=l2cap_client,
                                    write_path=write_path,
                                    payload_obj=lane_obj,
                                    write_mode=write_mode,
                                )
                                with self._lock:
                                    self._lane_clear_sent_for_active = True
                                logger.info(
                                    "Cluster BLE -> %s [%s] lane_clear (%s)",
                                    self._device_name or self._device_mac,
                                    proto,
                                    json.dumps(lane_obj, ensure_ascii=False, separators=(",", ":")),
                                )
                            _, write_mode, n_pkts = self._send_json_active(
                                pbus=pbus,
                                l2cap_client=l2cap_client,
                                write_path=write_path,
                                payload_obj=payload,
                                write_mode=write_mode,
                            )
                            with self._lock:
                                self._sent_gen = gen_snap
                                self._force_push = False
                                self._last_sent_json = cur_json
                                self._last_sent_logical_key = logical_key
                                self._last_navi_tx_mono = time.monotonic()
                                self._last_tx_summary = summary
                                self._last_error = ""
                                if not is_active:
                                    self._lane_clear_sent_for_active = False
                                    self._last_logged_navi_icon = None
                                elif cur_icon != prev_logged_icon:
                                    self._last_logged_navi_icon = cur_icon
                            if is_active and cur_icon != prev_logged_icon:
                                logger.info(
                                    "Cluster BLE -> %s %s (%d pkts) json=%s",
                                    self._device_name or self._device_mac,
                                    summary,
                                    n_pkts,
                                    cur_json,
                                )
                            else:
                                logger.info(
                                    "Cluster BLE -> %s %s (%d pkts)",
                                    self._device_name or self._device_mac,
                                    summary,
                                    n_pkts,
                                )
                        except Exception as exc:
                            err_s = str(exc)
                            with self._lock:
                                self._last_error = err_s[:160]
                            logger.info("Cluster BLE write failed -> reconnecting: %s", err_s)
                            self._teardown_connection(
                                pbus,
                                l2cap_client=l2cap_client,
                                device_path=device_path,
                                write_path=write_path,
                                write_mode=write_mode,
                                notify_path=notify_path,
                                notify_fd=notify_fd,
                                notify_started=notify_started,
                                send_end_navi=False,
                            )
                            l2cap_client = None
                            device_path = None
                            write_path = None
                            notify_path = None
                            notify_fd = None
                            notify_started = False
                            backoff_until = time.monotonic() + 2.5
                    else:
                        with self._lock:
                            self._sent_gen = gen_snap
                            self._force_push = False
        finally:
            self._teardown_connection(
                pbus,
                l2cap_client=l2cap_client,
                device_path=device_path,
                write_path=write_path,
                write_mode=write_mode,
                notify_path=notify_path,
                notify_fd=notify_fd,
                notify_started=notify_started,
                send_end_navi=False,
            )
            if pbus is not None:
                try:
                    pbus.close()
                except Exception:
                    pass
            self._released_evt.set()

    def _navi_tx_ts(self) -> float:
        return self._last_navi_tx_mono
