"""EasyConn / CarbitLink (PXC + EC-BTP) protocol & multi-port TCP server for Kove 450RR 亿联仪表.

Ported from MoTouAndroid (`KoveEcBtpProtocol.java`, `KoveEasyConnProtocol.java`, `KoveEasyConnServer.java`)
with the field-verified fixes from `实车诊断问题汇总与修改建议_20261216.md`:
  - Ports: 10920 (video pull), 10921 (media aux), 10922 (control C2P/P2C), 10930 (probe)
  - EC-BTP BLE provisioning codec (`0x24 CMD LEN PAYLOAD XOR 0x0A`) for waking cluster Wi-Fi
  - RSA-1024 PKCS#1 v1.5 private-key HUID signing (byte-exact with Java RSA/ECB/PKCS1Padding)
  - Explicit `0x10040` ACK without 25Hz log spam
  - Clean `close_all_sockets()` & 15s socket read timeout on loop exit (prevents 90s hung sockets)
  - P2C `0x20020` consecutive-timeout auto-reconnect (3 timeouts -> clean rebuild)
"""

from __future__ import annotations

import base64
import collections
import hashlib
import json
import logging
import os
import re
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from .config import ClusterConfig

logger = logging.getLogger("siqi.easyconn")

# EC-BTP BLE UUIDs
ECBTP_ADV_UUID_6967 = "00006967-0000-1000-8000-00805f9b34fb"
ECBTP_ADV_UUID_B360_SHORT = "0000b360-0000-1000-8000-00805f9b34fb"
ECBTP_SERVICE_UUID_B360 = "0000b360-d6d8-c7ec-bdf0-eab1bfc6bcbc"
ECBTP_SERVICE_UUID_B363 = "0000b363-d6d8-c7ec-bdf0-eab1bfc6bcbc"
ECBTP_WRITE_UUID_B362 = "0000b362-d6d8-c7ec-bdf0-eab1bfc6bcbc"
ECBTP_HEADER_BYTE = 0x24
ECBTP_FOOTER_BYTE = 0x0A

# EC-BTP Commands
ECBTP_CMD_CLOCK_EPOCH = 0x01
ECBTP_CMD_CLIENT_INFO = 0x30
ECBTP_CMD_REQUEST_BUILD_NET = 0x50
ECBTP_CMD_NETWORKING_STATUS = 0x51
ECBTP_CMD_NOTIFY_AP_INFO = 0x52
ECBTP_CMD_NOTIFY_CAR_NET_INFO = 0x53
ECBTP_CMD_CLOCK_STRING = 0x55
ECBTP_CMD_SUPPORT_FUNCTION = 0x58
ECBTP_CMD_CAR_INFO_59 = 0x59

ECBTP_STATUS_AUTH_PENDING = -1
ECBTP_STATUS_ALREADY_BUILT = 0
ECBTP_STATUS_PHONE_JOINS_DASH = 1
ECBTP_STATUS_USE_PHONE_AP = 2
ECBTP_MODE_WIFI_DIRECT = 8

# EasyConn PXC TCP Ports & Commands
PORT_VIDEO = 10920
PORT_MEDIA = 10921
PORT_CONTROL = 10922
PORT_PROBE = 10930

CMD_CHANNEL_CONTROL = 0x10000
CMD_CHANNEL_DATA = 0x20000
CMD_CLIENT_INFO = 0x10010
CMD_ENABLE_HUD_TO_CAR = 0x10040
CMD_GPS_QUERY = 0x10430
CMD_TIME_QUERY = 0x10450
CMD_QUERY_SPEED = 0x10690
CMD_RUNNING_LOG = 0x10780
CMD_CHECK_SN = 0x103E0
CMD_CHECK_SN_RESULT = 0x201C0
CMD_APPSTATUS_FOREGROUND = 0x20020
CMD_APPSTATUS_BACKGROUND = 0x20030
CMD_APPSTATUS_SCREEN_UNLOCKED = 0x20050
CMD_NAVI_INFO = 0x20110
CMD_SWITCH_FRONT = 0x201D0
CMD_NAVI_STATUS = 0x201E0
CMD_MUTE_LOGIN_STATE = 0x20310
CMD_HUD_ROAD_JUNCTION = 0x203E0
CMD_HUD_LANE_GUIDANCE = 0x20440
CMD_HEARTBEAT = 0x70000000
CMD_PROBE = 0x70000010
CMD_PROBE_ACK = 0x70000011
CMD_UNSUPPORTED = 0x80000010

AUX_CONFIG_CAPTURE = 16
AUX_SCREEN_EVENT = 32
AUX_GET_VERSION = 48
AUX_MEDIA_HEARTBEAT = 64
AUX_CONFIG_EXTEND = 96
AUX_DATA_START = 112
AUX_DATA_NEXT = 114
AUX_UNSUPPORTED = 0x7F02

MAX_CONTROL_SIZE = 65_536
MAX_AUX_PAYLOAD = 8_192
MAX_H264_PAYLOAD = 8 * 1024 * 1024
DEFAULT_PACKAGE = "net.easyconn.carman.easyride"
FALLBACK_PACKAGE = "net.easyconn.carman"
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def is_valid_ipv4(ip: str) -> bool:
    if not ip or not _IPV4_RE.match(ip):
        return False
    return all(0 <= int(part) <= 255 for part in ip.split("."))


def _read_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("EasyConn EOF")
        buf.extend(chunk)
    return bytes(buf)


def _trim_null_json(payload: bytes) -> str:
    end = len(payload)
    while end > 0 and payload[end - 1] == 0:
        end -= 1
    return payload[:end].decode("utf-8", errors="replace") if end > 0 else ""


class EcBtpProtocol:
    """EasyConn / CarbitLink EC-BTP BLE provisioning frame codec."""

    @staticmethod
    def md5_hex32(seed: str) -> str:
        clean = (seed or "MoTou").strip()
        if len(clean) == 32 and all(c in "0123456789abcdefABCDEF" for c in clean):
            return clean.lower()
        return hashlib.md5(clean.encode("utf-8")).hexdigest()

    @staticmethod
    def encode_frame(command: int, payload: bytes = b"") -> bytes:
        length = len(payload) + 4
        if length > 255:
            raise ValueError(f"EC-BTP frame payload too large: {len(payload)}")
        cmd = command & 0xFF
        xor = ECBTP_HEADER_BYTE ^ cmd ^ length
        for b in payload:
            xor ^= b
        return bytes([ECBTP_HEADER_BYTE, cmd, length]) + payload + bytes([xor & 0xFF, ECBTP_FOOTER_BYTE])

    @staticmethod
    def encode_json_frame(command: int, obj: dict[str, Any]) -> bytes:
        return EcBtpProtocol.encode_frame(command, json.dumps(obj, separators=(",", ":")).encode("utf-8"))

    @staticmethod
    def client_info_frame(phone_id: str, phone_type: int = 1) -> bytes:
        return EcBtpProtocol.encode_json_frame(
            ECBTP_CMD_CLIENT_INFO,
            {"phoneType": phone_type, "phoneID": EcBtpProtocol.md5_hex32(phone_id)},
        )

    @staticmethod
    def request_build_net_frame() -> bytes:
        return EcBtpProtocol.encode_frame(ECBTP_CMD_REQUEST_BUILD_NET, b"")

    @staticmethod
    def networking_status_frame() -> bytes:
        return EcBtpProtocol.encode_frame(ECBTP_CMD_NETWORKING_STATUS, b"")

    @staticmethod
    def notify_ap_info_frame(ssid: str, password: str, ip: str = "", mac: str = "", *, command: int = ECBTP_CMD_NOTIFY_AP_INFO) -> bytes:
        auth = "NONE" if not password else "WPA2"
        body: dict[str, str] = {"auth": auth, "mac": mac or "", "pwd": password or "", "ssid": ssid or ""}
        if ip:
            body["ip"] = ip
        return EcBtpProtocol.encode_json_frame(command, body)

    @staticmethod
    def clock_epoch_reply(epoch_ms: int, tz_offset_ms: int = 0) -> bytes:
        return EcBtpProtocol.encode_frame(ECBTP_CMD_CLOCK_EPOCH, struct.pack("<Q", (epoch_ms + tz_offset_ms) & 0xFFFFFFFFFFFFFFFF))

    @staticmethod
    def parse_build_net_reply(payload: bytes) -> Optional[dict[str, Any]]:
        text = _trim_null_json(payload).strip()
        if not text:
            return None
        try:
            obj = json.loads(text)
        except ValueError:
            return None
        info = obj.get("carNetDeviceInfo") if isinstance(obj.get("carNetDeviceInfo"), dict) else obj
        ssid = str(info.get("ssid", "") or "")
        mode = int(info.get("mode", 0) or 0)
        return {
            "status": int(obj.get("status", ECBTP_STATUS_AUTH_PENDING)),
            "ssid": ssid,
            "password": str(info.get("pwd", "") or ""),
            "mac": str(info.get("mac", "") or ""),
            "auth": str(info.get("auth", "") or ""),
            "name": str(info.get("name", "") or ""),
            "mode": mode,
            "phone_ap_frequency": int(obj.get("phoneApFrequency", 0) or 0),
            "wifi_direct": mode == ECBTP_MODE_WIFI_DIRECT or ssid.upper().startswith("DIRECT-"),
        }

    @staticmethod
    def parse_dash_ip_from_0x53(payload: bytes) -> Optional[str]:
        text = _trim_null_json(payload).strip()
        if not text:
            return None
        try:
            obj = json.loads(text)
        except ValueError:
            return None
        direct = str(obj.get("ip", "") or "").strip()
        if is_valid_ipv4(direct):
            return direct
        data = obj.get("data")
        if isinstance(data, list):
            fallback: Optional[str] = None
            for item in data:
                if not isinstance(item, dict):
                    continue
                ip = str(item.get("ip", "") or "").strip()
                name = str(item.get("name", "") or "").lower()
                if not is_valid_ipv4(ip) or ip.startswith("127."):
                    continue
                if any(tok in name for tok in ("wlan", "p2p", "ap")):
                    return ip
                if fallback is None:
                    fallback = ip
            return fallback
        return None

    @staticmethod
    def parse_easyconn_qr(raw: str) -> Optional[dict[str, Any]]:
        text = (raw or "").strip()
        if not text:
            return None
        if text.upper().startswith("WIFI:"):
            ssid = ""
            pwd = ""
            for seg in text[5:].split(";"):
                if seg.startswith("S:"):
                    ssid = seg[2:]
                elif seg.startswith("P:"):
                    pwd = seg[2:]
            if ssid:
                return {"ssid": ssid, "password": pwd, "wifi_direct": ssid.upper().startswith("DIRECT-"), "mac": ""}
        if "Wifi=" in text:
            rest = text.split("Wifi=", 1)[1].strip()
            if "#" in rest:
                ssid, pwd = rest.split("#", 1)
                pwd = pwd.split("&", 1)[0].strip()
                ssid = ssid.strip()
                if ssid:
                    return {"ssid": ssid, "password": pwd, "wifi_direct": ssid.upper().startswith("DIRECT-"), "mac": ""}
        query = text.split("?", 1)[1] if "?" in text else text
        if any(k in query for k in ("ssid=", "SSID=", "w=")):
            ssid = pwd = mac = ""
            p2p = False
            for pair in query.split("&"):
                if "=" not in pair:
                    continue
                k, v = pair.split("=", 1)
                kl = k.strip().lower()
                vd = urllib.parse.unquote(v.strip())
                if kl in ("ssid", "w", "name"):
                    ssid = vd
                elif kl in ("pwd", "password", "p"):
                    pwd = vd
                elif kl in ("mac", "bssid"):
                    mac = vd
                elif kl in ("action", "mode") and vd == "8":
                    p2p = True
            if ssid:
                return {"ssid": ssid, "password": pwd, "wifi_direct": p2p or ssid.upper().startswith("DIRECT-"), "mac": mac}
        return None


class EcBtpFrameAssembler:
    """Stateful stream assembler tolerant to 20-byte BLE notify chunking."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def reset(self) -> None:
        self._buf.clear()

    def append(self, chunk: bytes) -> list[tuple[int, bytes]]:
        frames: list[tuple[int, bytes]] = []
        if not chunk:
            return frames
        self._buf.extend(chunk)
        data = self._buf
        pos = 0
        while pos < len(data):
            if data[pos] != ECBTP_HEADER_BYTE:
                pos += 1
                continue
            if len(data) - pos < 5:
                break
            cmd = data[pos + 1]
            length = data[pos + 2]
            if length < 4:
                pos += 1
                continue
            total_len = length + 1
            if len(data) - pos < total_len:
                break
            if data[pos + total_len - 1] != ECBTP_FOOTER_BYTE:
                pos += 1
                continue
            payload_len = length - 4
            xor = 0
            for i in range(pos, pos + 3 + payload_len):
                xor ^= data[i]
            if xor != data[pos + 3 + payload_len]:
                pos += 1
                continue
            frames.append((cmd, bytes(data[pos + 3 : pos + 3 + payload_len])))
            pos += total_len
        if pos > 0:
            del data[:pos]
        if len(data) > 1024:
            del data[:]
        return frames


class EasyConnIdentity:
    """Persistent RSA-1024 identity used for EasyConn PXC 10922 HUID authentication."""

    def __init__(self, phone_id: str, pubkey_der: bytes, n: int, d: int) -> None:
        self.phone_id = phone_id
        self.pubkey_der = pubkey_der
        self._n = n
        self._d = d
        self._k = (n.bit_length() + 7) // 8

    @classmethod
    def generate(cls, phone_id: Optional[str] = None) -> "EasyConnIdentity":
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa

            priv = rsa.generate_private_key(public_exponent=65537, key_size=1024)
            pub_der = priv.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            nums = priv.private_numbers()
            return cls(phone_id or str(uuid.uuid4()), pub_der, nums.public_numbers.n, nums.d)
        except ModuleNotFoundError:
            key_pem = subprocess.check_output(["openssl", "genrsa", "1024"], stderr=subprocess.DEVNULL)
            pub_der = subprocess.check_output(
                ["openssl", "rsa", "-pubout", "-outform", "DER"],
                input=key_pem,
                stderr=subprocess.DEVNULL,
            )
            text = subprocess.check_output(
                ["openssl", "rsa", "-text", "-noout"],
                input=key_pem,
                stderr=subprocess.DEVNULL,
            ).decode("ascii", errors="ignore")

            def _extract_hex_int(label: str) -> int:
                m = re.search(rf"{label}:\s*\n((?:\s+[0-9a-fA-F:]+\n)+)", text)
                if not m:
                    raise RuntimeError(f"Could not parse RSA {label} from openssl output")
                return int(re.sub(r"[^0-9a-fA-F]", "", m.group(1)), 16)

            return cls(phone_id or str(uuid.uuid4()), pub_der, _extract_hex_int("modulus"), _extract_hex_int("privateExponent"))

    @classmethod
    def load_or_create(cls, path: Optional[str | Path] = "/var/lib/siqi/easyconn_identity.json") -> "EasyConnIdentity":
        p = Path(path) if path else None
        if p and p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                return cls(
                    str(raw["phone_id"]),
                    base64.b64decode(raw["pubkey_der_b64"]),
                    int(raw["n"]),
                    int(raw["d"]),
                )
            except Exception as exc:
                logger.warning("Failed reading EasyConn identity %s (%s); regenerating", p, exc)
        ident = cls.generate()
        if p:
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(
                    json.dumps(
                        {
                            "phone_id": ident.phone_id,
                            "pubkey_der_b64": base64.b64encode(ident.pubkey_der).decode("ascii"),
                            "n": str(ident._n),
                            "d": str(ident._d),
                        }
                    ),
                    encoding="utf-8",
                )
            except OSError as exc:
                logger.warning("Could not persist EasyConn identity to %s: %s", p, exc)
        return ident

    def sign_raw_huid(self, huid: str) -> bytes:
        """Byte-exact match for Java `Cipher.getInstance("RSA/ECB/PKCS1Padding")` ENCRYPT_MODE with PrivateKey."""
        msg = huid.encode("utf-8")
        pad_len = self._k - len(msg) - 3
        if pad_len < 8:
            raise ValueError(f"HUID too long for RSA-{self._k * 8}: {len(msg)} bytes")
        em = b"\x00\x01" + (b"\xff" * pad_len) + b"\x00" + msg
        m_int = int.from_bytes(em, "big")
        c_int = pow(m_int, self._d, self._n)
        return c_int.to_bytes(self._k, "big")


class EasyConnProtocol:
    """Binary wire codec for EasyConn / CarbitLink PXC TCP channels."""

    @staticmethod
    def encode_control(command: int, identifier: int = 0, payload: bytes = b"") -> bytes:
        total = 16 + len(payload)
        if total > MAX_CONTROL_SIZE:
            raise ValueError(f"EasyConn control frame too large: {total}")
        cmd_u = command & 0xFFFFFFFF
        xor = (cmd_u ^ total) & 0xFFFFFFFF
        return struct.pack("<IIII", cmd_u, total, xor, identifier & 0xFFFFFFFF) + payload

    @staticmethod
    def read_control(sock: socket.socket) -> tuple[int, int, bytes]:
        head = _read_exact(sock, 16)
        cmd, total, xor, ident = struct.unpack("<IIII", head)
        if total < 16 or total > MAX_CONTROL_SIZE or xor != ((cmd ^ total) & 0xFFFFFFFF):
            raise ValueError(f"EasyConn control frame invalid: cmd=0x{cmd:x} total={total}")
        payload = _read_exact(sock, total - 16) if total > 16 else b""
        return cmd, ident, payload

    @staticmethod
    def encode_aux(command: int, token: int = 0, payload: bytes = b"") -> bytes:
        if len(payload) > MAX_AUX_PAYLOAD:
            raise ValueError(f"EasyConn aux payload too large: {len(payload)}")
        return struct.pack("<HHI", command & 0xFFFF, len(payload), token & 0xFFFFFFFF) + payload

    @staticmethod
    def read_aux(sock: socket.socket) -> tuple[int, int, bytes]:
        head = _read_exact(sock, 8)
        cmd, length, token = struct.unpack("<HHI", head)
        if length > MAX_AUX_PAYLOAD:
            raise ValueError(f"EasyConn aux payload too large: {length}")
        payload = _read_exact(sock, length) if length > 0 else b""
        return cmd, token, payload

    @staticmethod
    def parse_capture_config(payload: bytes) -> dict[str, int]:
        if len(payload) < 4:
            raise ValueError("EasyConn capture config truncated")
        w, h = struct.unpack_from("<HH", payload, 0)
        if not (240 <= w <= 1920 and 240 <= h <= 1080):
            raise ValueError(f"EasyConn capture size out of range: {w}x{h}")
        reported_fps = struct.unpack_from("<I", payload, 4)[0] if len(payload) >= 8 else 0
        if 1 <= reported_fps <= 60:
            fps = reported_fps
        elif w <= 680 and h <= 400:
            fps = 15
        else:
            fps = 25
        raw_enc = struct.unpack_from("<I", payload, 8)[0] if len(payload) >= 12 else 2
        encoder = 2 if raw_enc == 0 else raw_enc
        ext_flag = payload[29] if len(payload) >= 30 else 0
        return {
            "width": w & ~1,
            "height": h if h % 2 == 0 else h + 1,
            "fps": fps,
            "encoder": encoder,
            "ext_flag": ext_flag,
        }

    @staticmethod
    def encode_capture_reply(cfg: dict[str, int]) -> bytes:
        base = struct.pack("<IHH", cfg["encoder"], cfg["width"], cfg["height"])
        ext = cfg.get("ext_flag", 0)
        return base if ext == 0 else (base + bytes([ext & 0xFF]))

    @staticmethod
    def encode_h264_packet(annex_b: bytes) -> bytes:
        if not annex_b or len(annex_b) > MAX_H264_PAYLOAD:
            raise ValueError("Invalid Annex-B H.264 frame for EasyConn")
        if annex_b[:4] == b"\x00\x00\x00\x01":
            if len(annex_b) <= 4:
                raise ValueError("Invalid Annex-B H.264 frame for EasyConn")
            normalized = annex_b
        elif annex_b[:3] == b"\x00\x00\x01":
            if len(annex_b) <= 3:
                raise ValueError("Invalid Annex-B H.264 frame for EasyConn")
            normalized = b"\x00" + annex_b
        else:
            raise ValueError("Invalid Annex-B H.264 frame for EasyConn")
        return struct.pack("<I", len(normalized)) + normalized


def discover_bike_gateways(route_file: str = "/proc/net/route", prefer_iface: str = "wlan_bike") -> list[str]:
    """Read Linux `/proc/net/route` for default gateways on bike Wi-Fi interfaces (zero subprocesses)."""
    p = Path(route_file)
    if not p.is_file():
        return []
    preferred: list[str] = []
    others: list[str] = []
    try:
        lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()[1:]
    except OSError:
        return []
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        iface, dest, gw = parts[0], parts[1], parts[2]
        if dest != "00000000" or gw == "00000000":
            continue
        try:
            ip = socket.inet_ntoa(struct.pack("<I", int(gw, 16)))
        except (ValueError, OSError):
            continue
        if not is_valid_ipv4(ip) or ip.startswith("127."):
            continue
        if iface == prefer_iface:
            if ip not in preferred:
                preferred.append(ip)
        elif iface.startswith(("wlan", "p2p")) and iface != "wlan_phone":
            if ip not in others:
                others.append(ip)
    return preferred + others


class EasyConnClusterServer:
    """Drop-in EasyConn / CarbitLink PXC cluster gateway matching KoveClusterServer's interface."""

    def __init__(
        self,
        config: Optional[ClusterConfig] = None,
        *,
        identity_path: Optional[str | Path] = "/var/lib/siqi/easyconn_identity.json",
        probe_port: int = PORT_PROBE,
        control_port: int = PORT_CONTROL,
        media_port: int = PORT_MEDIA,
        video_port: int = PORT_VIDEO,
        hinted_ip: str = "",
    ) -> None:
        self.config = config or ClusterConfig()
        self._identity_path = identity_path
        self._identity: Optional[EasyConnIdentity] = None
        self._probe_port = probe_port
        self._control_port_cfg = control_port
        self._media_port_cfg = media_port
        self._video_port_cfg = video_port
        self._hinted_ip = hinted_ip.strip()

        self._running = False
        self._lock = threading.RLock()
        self._retry_evt = threading.Event()

        self._srv_ctrl: Optional[socket.socket] = None
        self._srv_media: Optional[socket.socket] = None
        self._srv_vid: Optional[socket.socket] = None
        self._active_sockets: list[socket.socket] = []

        self._primary_ctrl: Optional[socket.socket] = None
        self._reverse_ctrl: Optional[socket.socket] = None
        self._vid_client: Optional[socket.socket] = None

        self._connected = False
        self._media_started = False
        self._has_negotiated = False
        self._video_lost_since_s: Optional[float] = None
        self._logged_10040 = False
        self._pending_check_sn: Optional[str] = None
        self._active_pkg = DEFAULT_PACKAGE

        self.negotiated_width = self.config.cluster_width
        self.negotiated_height = self.config.cluster_height
        self.target_fps = self.config.fps

        self._queue_cond = threading.Condition()
        self._frame_queue: collections.deque[tuple[bytes, bool]] = collections.deque()
        self._awaiting_idr = True
        self._last_congestion_reset_s = 0.0
        self.total_frames_streamed = 0
        self.total_bytes_streamed = 0

        self._navi_lock = threading.Lock()
        self._navi_state: Optional[dict[str, Any]] = None
        self._navi_dirty = False

        self.on_cluster_connected: Optional[Callable[[str], None]] = None
        self.on_cluster_disconnected: Optional[Callable[[], None]] = None
        self.on_video_active: Optional[Callable[[], None]] = None
        self.on_video_closed: Optional[Callable[[], None]] = None
        self.on_need_keyframe: Optional[Callable[[], None]] = None

        self._session_thread: Optional[threading.Thread] = None

    @property
    def control_port(self) -> int:
        return int(self._srv_ctrl.getsockname()[1]) if self._srv_ctrl else self._control_port_cfg

    @property
    def media_port(self) -> int:
        return int(self._srv_media.getsockname()[1]) if self._srv_media else self._media_port_cfg

    @property
    def video_port(self) -> int:
        return int(self._srv_vid.getsockname()[1]) if self._srv_vid else self._video_port_cfg

    def hint_dash_ip(self, ip: str) -> None:
        clean = (ip or "").strip()
        if is_valid_ipv4(clean):
            self._hinted_ip = clean
            self._retry_evt.set()

    def is_control_connected(self) -> bool:
        return self._connected or self._primary_ctrl is not None

    def is_heartbeat_connected(self) -> bool:
        return self._reverse_ctrl is not None

    def is_video_active(self) -> bool:
        return self._vid_client is not None

    def is_any_cluster_active(self) -> bool:
        return self.is_control_connected() or self.is_video_active()

    def disconnect_control(self) -> None:
        self._close_all_sockets()

    def send_handshake_refresh(self) -> bool:
        self._retry_evt.set()
        return self.is_control_connected()

    def send_navi_ready_refresh(self) -> bool:
        return self.is_control_connected()

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._retry_evt.clear()
            self._identity = EasyConnIdentity.load_or_create(self._identity_path)
            self._session_thread = threading.Thread(target=self._run_session_loop, name="EasyConnLoop", daemon=True)
            self._session_thread.start()
            logger.info("EasyConnClusterServer started (probe=%d ctrl=%d media=%d vid=%d)", self._probe_port, self._control_port_cfg, self._media_port_cfg, self._video_port_cfg)

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._connected = False
            self._media_started = False
        self._retry_evt.set()
        self._close_all_sockets()
        with self._queue_cond:
            self._frame_queue.clear()
            self._awaiting_idr = True
            self._queue_cond.notify_all()

    def reset_idr_gate(self) -> None:
        with self._queue_cond:
            self._frame_queue.clear()
            self._awaiting_idr = True
            self._queue_cond.notify_all()

    def force_keyframe(self) -> None:
        self.reset_idr_gate()
        cb = self.on_need_keyframe
        if cb:
            try:
                cb()
            except Exception:
                logger.exception("on_need_keyframe callback failed")

    def enqueue_h264_frame(self, data: bytes, is_keyframe: bool) -> None:
        if not self._running or not self.is_video_active() or not data:
            return
        need_idr = False
        with self._queue_cond:
            if self._awaiting_idr:
                if not is_keyframe:
                    return
                self._frame_queue.clear()
                self._frame_queue.append((data, True))
                self._awaiting_idr = False
                self._queue_cond.notify_all()
                return
            if is_keyframe:
                if len(self._frame_queue) >= 2:
                    self._frame_queue.clear()
                self._frame_queue.append((data, True))
                self._queue_cond.notify_all()
                return
            if len(self._frame_queue) >= self.config.max_queued_frames:
                self._frame_queue.clear()
                self._awaiting_idr = True
                now = time.monotonic()
                if now - self._last_congestion_reset_s >= 1.2:
                    self._last_congestion_reset_s = now
                    need_idr = True
            else:
                self._frame_queue.append((data, False))
                self._queue_cond.notify_all()
        if need_idr and self.on_need_keyframe:
            try:
                self.on_need_keyframe()
            except Exception:
                pass

    def update_navi_info(
        self,
        *,
        turn_icon: int = 1,
        next_road: str = "",
        turn_dist: int = 0,
        total_dist: int = 0,
        remain_time: int = 0,
        source: str = "carplay",
        push_now: bool = True,
    ) -> bool:
        with self._navi_lock:
            self._navi_state = {
                "active": True,
                "source": source,
                "turn_icon": int(turn_icon),
                "next_road": str(next_road or ""),
                "turn_dist": int(turn_dist),
                "total_dist": int(total_dist),
                "remain_time": int(remain_time),
            }
            self._navi_dirty = True
        return bool(push_now and self._reverse_ctrl is not None)

    def clear_navi_info(self, *, push_now: bool = True) -> bool:
        with self._navi_lock:
            self._navi_state = None
            self._navi_dirty = True
        return bool(push_now and self._reverse_ctrl is not None)

    def get_navi_status(self) -> dict[str, Any]:
        with self._navi_lock:
            st = dict(self._navi_state) if self._navi_state else {"active": False}
        st["protocol"] = "easyconn"
        st["negotiated_size"] = f"{self.negotiated_width}x{self.negotiated_height}@{self.target_fps}"
        return st

    def _bind_server(self, port: int) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.config.bind_host, port))
        s.listen(4)
        return s

    def _start_servers(self) -> None:
        if self._srv_ctrl is not None and self._srv_media is not None and self._srv_vid is not None:
            return
        self._close_all_sockets()
        self._srv_ctrl = self._bind_server(self._control_port_cfg)
        self._srv_media = self._bind_server(self._media_port_cfg)
        self._srv_vid = self._bind_server(self._video_port_cfg)
        for srv, port in ((self._srv_ctrl, PORT_CONTROL), (self._srv_media, PORT_MEDIA), (self._srv_vid, PORT_VIDEO)):
            threading.Thread(target=self._accept_loop, args=(srv, port), name=f"EasyConnAccept-{port}", daemon=True).start()

    def _probe_cluster(self, ip: str) -> None:
        pkgs = [DEFAULT_PACKAGE, FALLBACK_PACKAGE]
        last_err: Optional[Exception] = None
        for pkg in pkgs:
            if not self._running:
                return
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.settimeout(3.0)
                sock.connect((ip, self._probe_port))
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                req = json.dumps({"phoneType": "Android", "packageName": pkg}).encode("utf-8")
                sock.sendall(EasyConnProtocol.encode_control(CMD_PROBE, 0, req))
                cmd, _ident, payload = EasyConnProtocol.read_control(sock)
                ack = json.loads(_trim_null_json(payload) or "{}")
                if cmd == CMD_PROBE_ACK and ack.get("status"):
                    self._active_pkg = pkg
                    logger.info("EasyConn probe accepted by %s (pkg=%s)", ip, pkg)
                    return
                last_err = RuntimeError(f"Probe rejected ({pkg}): {ack}")
            except OSError as exc:
                # TCP connect failure (refused / timeout) won't improve with a second package name
                raise exc
            except Exception as exc:
                last_err = exc
            finally:
                try:
                    sock.close()
                except OSError:
                    pass
        if last_err:
            raise last_err

    def _discover_candidates(self) -> list[str]:
        out: list[str] = []
        if self._hinted_ip and is_valid_ipv4(self._hinted_ip):
            out.append(self._hinted_ip)
        for gw in discover_bike_gateways():
            if gw not in out:
                out.append(gw)
        return out

    def _run_session_loop(self) -> None:
        while self._running:
            was_connected = False
            try:
                candidates = self._discover_candidates()
                if not candidates:
                    self._retry_evt.wait(2.0)
                    self._retry_evt.clear()
                    continue
                self._media_started = False
                self._logged_10040 = False
                self._start_servers()
                matched = False
                for ip in candidates:
                    if not self._running:
                        break
                    try:
                        self._probe_cluster(ip)
                        matched = True
                        break
                    except Exception as exc:
                        logger.debug("EasyConn probe %s:%d failed: %s", ip, self._probe_port, exc)
                if not matched:
                    self._retry_evt.wait(2.0)
                    self._retry_evt.clear()
                    continue

                deadline = time.monotonic() + 20.0
                while self._running and (not self._media_started or self._vid_client is None) and time.monotonic() < deadline:
                    time.sleep(0.1)
                if not self._running:
                    break
                if not self._media_started or self._vid_client is None:
                    raise TimeoutError("EasyConn cluster did not negotiate 10920/10921/10922 within 20s")

                self._connected = True
                was_connected = True
                if self.on_cluster_connected:
                    self.on_cluster_connected(self._hinted_ip or candidates[0])
                if self.on_video_active:
                    self.on_video_active()
                self.force_keyframe()

                while self._running and self._connected:
                    lost = self._video_lost_since_s
                    if self._vid_client is None and lost is not None and (time.monotonic() - lost) > 8.0:
                        raise TimeoutError("EasyConn video channel lost > 8s")
                    time.sleep(0.5)
            except Exception as exc:
                if self._running:
                    logger.warning("EasyConn session notice: %s", exc)
            finally:
                # Always close all sockets on BOTH normal break and exception (fixes 90s hung socket!)
                had_conn = was_connected or self._connected
                self._connected = False
                self._media_started = False
                self._video_lost_since_s = None
                self._close_all_sockets()
                if had_conn:
                    if self.on_video_closed:
                        try:
                            self.on_video_closed()
                        except Exception:
                            pass
                    if self.on_cluster_disconnected:
                        try:
                            self.on_cluster_disconnected()
                        except Exception:
                            pass
                if self._running:
                    delay = 0.4 if self._hinted_ip else 2.0
                    self._retry_evt.wait(delay)
                    self._retry_evt.clear()

    def _accept_loop(self, srv: socket.socket, port: int) -> None:
        while self._running:
            try:
                client, addr = srv.accept()
            except OSError:
                break
            with self._lock:
                self._active_sockets.append(client)
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if port == PORT_VIDEO:
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, self.config.video_sndbuf_bytes)
                    self._vid_client = client
                    self._video_lost_since_s = None
                    if self._connected:
                        self.force_keyframe()
            except OSError:
                pass
            logger.info("EasyConn cluster connected port=%d from %s", port, addr)
            threading.Thread(target=self._serve_client, args=(client, port), name=f"EasyConn-{port}", daemon=True).start()

    def _serve_client(self, sock: socket.socket, port: int) -> None:
        write_lock = threading.Lock()
        try:
            sock.settimeout(15.0)
            while self._running:
                if port == PORT_CONTROL:
                    cmd, ident, payload = EasyConnProtocol.read_control(sock)
                    if self._handle_control(sock, write_lock, cmd, ident, payload):
                        return
                else:
                    cmd, token, payload = EasyConnProtocol.read_aux(sock)
                    self._handle_aux(sock, write_lock, cmd, token, payload)
        except Exception as exc:
            if self._running and self._connected:
                logger.warning("EasyConn port=%d closed: %s", port, exc)
            if self._running and self._connected and port == PORT_CONTROL and sock is self._primary_ctrl:
                self._connected = False
        finally:
            if sock is self._reverse_ctrl:
                self._reverse_ctrl = None
            if sock is self._primary_ctrl:
                self._primary_ctrl = None
            if port == PORT_VIDEO and sock is self._vid_client:
                self._vid_client = None
                if self._connected and self._video_lost_since_s is None:
                    self._video_lost_since_s = time.monotonic()
            try:
                sock.close()
            except OSError:
                pass

    def _send_ctrl(self, sock: socket.socket, wlock: threading.Lock, cmd: int, ident: int, payload: bytes = b"") -> None:
        wire = EasyConnProtocol.encode_control(cmd, ident, payload)
        with wlock:
            sock.sendall(wire)

    def _send_aux(self, sock: socket.socket, wlock: threading.Lock, wire: bytes) -> None:
        with wlock:
            sock.sendall(wire)

    def _p2c_step(self, sock: socket.socket, wlock: threading.Lock, cmd: int, payload: bytes = b"") -> bool:
        sock.settimeout(2.0)
        self._send_ctrl(sock, wlock, cmd, 0, payload)
        try:
            EasyConnProtocol.read_control(sock)
            return True
        except socket.timeout:
            return False

    def _display_state_json(self) -> bytes:
        w = max(240, min(self.negotiated_width, self.negotiated_height))
        h = max(240, max(self.negotiated_width, self.negotiated_height))
        return json.dumps(
            {
                "displayRotation": 0,
                "width": w,
                "height": h,
                "enableAccessibility": False,
                "enableAOAHid": True,
                "mode": 2,
            }
        ).encode("utf-8")

    def _run_reverse_control_loop(self, sock: socket.socket, wlock: threading.Lock) -> None:
        for _ in range(12):
            if not self._running or self._has_negotiated:
                break
            time.sleep(0.025)

        # Exact OEM EasyRide sequence: NEVER send 0x20030 (BACKGROUND)!
        navi_off = b'{"status":false}'
        navi_on = json.dumps({"status": 1, "naviIcon": 0, "signalIntensity": 2}).encode("utf-8")
        disp = self._display_state_json()
        mute = b'{"ismute":false,"islogin":false}'
        for cmd, body in (
            (CMD_NAVI_STATUS, navi_off),
            (CMD_NAVI_INFO, navi_on),
            (CMD_HUD_ROAD_JUNCTION, b"\x00"),
            (CMD_HUD_LANE_GUIDANCE, b"\x00"),
            (CMD_APPSTATUS_SCREEN_UNLOCKED, b""),
            (CMD_APPSTATUS_FOREGROUND, disp),
            (CMD_MUTE_LOGIN_STATE, mute),
        ):
            self._p2c_step(sock, wlock, cmd, body)

        consecutive_timeouts = 0
        tick = 0
        while self._running and sock is self._reverse_ctrl:
            sn = self._pending_check_sn
            if sn is not None:
                self._pending_check_sn = None
                res = json.dumps({"isOk": True, "errCode": 0, "errMsg": "", "id": sn, "client_set": ""}).encode("utf-8")
                self._p2c_step(sock, wlock, CMD_CHECK_SN_RESULT, res)

            with self._navi_lock:
                navi_dirty = self._navi_dirty
                navi_copy = dict(self._navi_state) if self._navi_state else None
                self._navi_dirty = False
            if navi_dirty:
                if navi_copy:
                    payload = json.dumps(
                        {
                            "status": 1,
                            "naviIcon": navi_copy["turn_icon"],
                            "roadRemainingDistance": navi_copy["turn_dist"],
                            "destinationRemainingDistance": navi_copy["total_dist"],
                            "destinationRemainingTime": navi_copy["remain_time"],
                            "signalIntensity": 2,
                        }
                    ).encode("utf-8")
                    self._p2c_step(sock, wlock, CMD_NAVI_INFO, payload)
                else:
                    self._p2c_step(sock, wlock, CMD_NAVI_STATUS, navi_off)

            time.sleep(0.2)
            if not self._running or sock is not self._reverse_ctrl:
                break
            if tick % 5 == 0:
                if self._p2c_step(sock, wlock, CMD_APPSTATUS_FOREGROUND, self._display_state_json()):
                    consecutive_timeouts = 0
                else:
                    consecutive_timeouts += 1
                    if consecutive_timeouts >= 3:
                        raise TimeoutError("EasyConn P2C 0x20020 keepalive timed out 3x")
            tick += 1

    def _handle_control(
        self,
        sock: socket.socket,
        wlock: threading.Lock,
        cmd: int,
        ident: int,
        payload: bytes,
    ) -> bool:
        if cmd == CMD_UNSUPPORTED or (cmd & 0x0F) == 1:
            return False
        if cmd == CMD_CHANNEL_CONTROL:
            self._primary_ctrl = sock
            self._send_ctrl(sock, wlock, cmd + 1, ident)
            return False
        if cmd == CMD_CHANNEL_DATA:
            self._reverse_ctrl = sock
            self._send_ctrl(sock, wlock, cmd + 1, ident)
            self._run_reverse_control_loop(sock, wlock)
            return True
        if cmd == CMD_ENABLE_HUD_TO_CAR:
            if not self._logged_10040:
                self._logged_10040 = True
                logger.info("EasyConn 0x10040 received (subsequent 25Hz polls silenced)")
            self._send_ctrl(sock, wlock, cmd + 1, ident)
            return False
        if cmd in (CMD_QUERY_SPEED, CMD_RUNNING_LOG, CMD_HEARTBEAT):
            self._send_ctrl(sock, wlock, cmd + 1, ident)
            return False
        if cmd == CMD_GPS_QUERY:
            gps = {
                "status": False, "longitude": 0, "latitude": 0, "speed": 0, "altitude": 0,
                "course": 0, "time": 0, "province": "", "city": "", "district": "",
                "road": "", "number": "", "poiname": "",
            }
            self._send_ctrl(sock, wlock, cmd + 1, ident, json.dumps(gps).encode("utf-8"))
            return False
        if cmd == CMD_TIME_QUERY:
            now_ms = int(time.time() * 1000)
            tz_off = -time.altzone if time.daylight else -time.timezone
            reply = {
                "time": now_ms,
                "currentTime": now_ms + tz_off * 1000,
                "currentTimeZone": "Asia/Shanghai",
                "dateTime": time.strftime("%d.%m.%Y %H:%M:%S:000", time.localtime()),
            }
            self._send_ctrl(sock, wlock, cmd + 1, ident, json.dumps(reply).encode("utf-8"))
            return False
        if cmd == CMD_CLIENT_INFO:
            obj = json.loads(_trim_null_json(payload) or "{}")
            huid = str(obj.get("HUID") or obj.get("huid") or "")
            if not huid:
                raise ValueError("EasyConn CLIENT_INFO missing HUID")
            if self._identity is None:
                self._identity = EasyConnIdentity.load_or_create(self._identity_path)
            sig = self._identity.sign_raw_huid(huid)
            dash_fn = int(obj.get("supportFunction") or 128)
            reply = {
                "pxcVersion": "1.0.2",
                "phoneUUID": self._identity.phone_id,
                "phoneBrand": "MoTou",
                "phoneModel": "MoTouBox",
                "phoneOsVersion": "33",
                "phoneOs": "Android",
                "package": self._active_pkg,
                "versionCode": 39 if self._active_pkg == DEFAULT_PACKAGE else 10100,
                "token": 0,
                "pubkey": base64.b64encode(self._identity.pubkey_der).decode("ascii"),
                "encryptedHUID": base64.b64encode(sig).decode("ascii"),
                "bluetoothName": "KOVE",
                "supportH264IFrame": True,
                "supportFunction": dash_fn if dash_fn > 0 else 8192,
                "appVersionFingerPrint": "V:5.3.0(39)-e9104f58158-ONLINE",
                "speechEngineType": 2,
            }
            self._send_ctrl(sock, wlock, cmd + 1, ident, json.dumps(reply).encode("utf-8"))
            logger.info("EasyConn 10922 HUID auth OK (HUID=%s)", huid)
            return False
        if cmd == CMD_CHECK_SN:
            obj = json.loads(_trim_null_json(payload) or "{}")
            self._pending_check_sn = str(obj.get("sn", ""))
            self._send_ctrl(sock, wlock, cmd + 1, ident)
            return False
        logger.debug("EasyConn C2P unhandled cmd=0x%08X len=%d", cmd, len(payload))
        self._send_ctrl(sock, wlock, cmd + 1, ident)
        return False

    def _handle_aux(self, sock: socket.socket, wlock: threading.Lock, cmd: int, token: int, payload: bytes) -> None:
        if cmd == AUX_CONFIG_CAPTURE:
            cfg = EasyConnProtocol.parse_capture_config(payload)
            self.negotiated_width = cfg["width"]
            self.negotiated_height = cfg["height"]
            self.target_fps = cfg["fps"]
            self._has_negotiated = True
            self._send_aux(sock, wlock, EasyConnProtocol.encode_aux(AUX_CONFIG_CAPTURE + 1, token, EasyConnProtocol.encode_capture_reply(cfg)))
            self.force_keyframe()
            logger.info("EasyConn negotiated %dx%d@%dfps", cfg["width"], cfg["height"], cfg["fps"])
            return
        if cmd == AUX_SCREEN_EVENT:
            return
        if cmd == AUX_GET_VERSION:
            self._send_aux(sock, wlock, EasyConnProtocol.encode_aux(AUX_GET_VERSION + 1, token, struct.pack("<II", 3, 1)))
            return
        if cmd == AUX_MEDIA_HEARTBEAT:
            self._send_aux(sock, wlock, EasyConnProtocol.encode_aux(AUX_MEDIA_HEARTBEAT + 1, token))
            return
        if cmd == AUX_CONFIG_EXTEND:
            self._send_aux(sock, wlock, EasyConnProtocol.encode_aux(AUX_CONFIG_EXTEND + 1, token, b'{"state":0,"supportFunction":128}'))
            return
        if cmd == AUX_DATA_START:
            self._media_started = True
            self._send_aux(sock, wlock, EasyConnProtocol.encode_aux(AUX_DATA_START + 1, token))
            self.force_keyframe()
            return
        if cmd == AUX_DATA_NEXT:
            frame = self._await_next_frame(0.045)
            if frame is not None:
                try:
                    pkt = EasyConnProtocol.encode_h264_packet(frame)
                except ValueError as exc:
                    logger.warning(
                        "EasyConn skipping invalid H.264 frame (%dB, head=%s): %s",
                        len(frame),
                        frame[:8].hex(),
                        exc,
                    )
                    self._send_aux(sock, wlock, b"\x00\x00\x00\x00")
                    return
                self._send_aux(sock, wlock, pkt)
                self.total_frames_streamed += 1
                self.total_bytes_streamed += len(frame)
            else:
                # Standard 4 zero bytes when queue is empty; never repeat stale IDR
                self._send_aux(sock, wlock, b"\x00\x00\x00\x00")
            return
        self._send_aux(sock, wlock, EasyConnProtocol.encode_aux(AUX_UNSUPPORTED, token))

    def _await_next_frame(self, timeout_s: float) -> Optional[bytes]:
        with self._queue_cond:
            if not self._frame_queue and self._running:
                self._queue_cond.wait(timeout=timeout_s)
            if self._frame_queue:
                return self._frame_queue.popleft()[0]
            return None

    def _close_all_sockets(self) -> None:
        with self._lock:
            self._vid_client = None
            self._primary_ctrl = None
            self._reverse_ctrl = None
            self._has_negotiated = False
            srvs = (self._srv_ctrl, self._srv_media, self._srv_vid)
            self._srv_ctrl = self._srv_media = self._srv_vid = None
            clients = list(self._active_sockets)
            self._active_sockets.clear()
        for s in (*srvs, *clients):
            if s is not None:
                try:
                    # On Linux, shutdown() wakes threads blocked in accept()/recv() immediately;
                    # plain close() alone leaves listen fds alive and causes Errno 98 on rebind.
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass
