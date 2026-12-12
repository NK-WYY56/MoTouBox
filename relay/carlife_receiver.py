"""Native Baidu CarLife / Xiaomi CarWith / OPPO Car+ / vivo Jovi InCar receiver.

Self-contained minimal Protobuf wire codec supporting BOTH directions of Wireless CarLife:
1. Active Head-Unit (HU) TCP Client + UDP 7999 `"CarlifeHost"` discovery & Wi-Fi peer prober
   (standard Baidu CarLife / vivo Jovi InCar "车机热点 CarLife 通道" / Xiaomi CarWith / OPPO Car+):
   - Discovers Android phone IP via UDP 7999 broadcast OR `wlan_phone` DHCP leases / ARP
   - Connects all 6 standard CarLife MD channels:
     * 7240: CMD control (ProtocolVersion 2.0, compliant CarlifeDeviceInfo with real BT MAC,
             FeatureConfig response with FOCUS_UI=1 & phone/BT audio, VideoEncoderInit/Start)
     * 8240: VIDEO H.264 stream (12-byte media header -> Annex-B video pipeline)
     * 9240: MEDIA audio drain (prevents backpressure; audio stays on rider's helmet BT)
     * 9241: TTS audio drain
     * 9242: VR voice channel keep-open
     * 9340: TOUCH / Hardkey return channel (injects handlebar UP/DOWN/OK/BACK/HOME/SIRI)
2. Passive TCP Server fallback (7240 / 8240 / 9240 / 9340) for reverse-direction CarLife apps
   and local test harnesses.
"""

from __future__ import annotations

import logging
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Optional

from .config import CarLifeConfig
from .gpio_controller import KeyEventAction

logger = logging.getLogger("siqi.carlife")


# ---- CarLife Control, Video & Touch Service Message IDs (official Baidu CommonParams.java) ----
MSG_CMD_HU_PROTOCOL_VERSION = 0x00018001
MSG_CMD_MD_PROTOCOL_VERSION_STATUS = 0x00010002
MSG_CMD_HU_INFO = 0x00018003
MSG_CMD_MD_INFO = 0x00010004
MSG_CMD_HU_BT_OOB_INFO = 0x00018005
MSG_CMD_MD_BT_OOB_INFO = 0x00010006
MSG_CMD_VIDEO_ENCODER_INIT = 0x00018007
MSG_CMD_VIDEO_ENCODER_INIT_DONE = 0x00010008
MSG_CMD_VIDEO_ENCODER_START = 0x00018009
MSG_CMD_VIDEO_ENCODER_PAUSE = 0x0001800A
MSG_CMD_VIDEO_ENCODER_RESET = 0x0001800B
MSG_CMD_VIDEO_ENCODER_FRAME_RATE_CHANGE = 0x0001800C
MSG_CMD_MD_FOREGROUND = 0x0001001B
MSG_CMD_MD_BACKGROUND = 0x0001001C
MSG_CMD_LAUNCH_MODE_NORMAL = 0x0001801D
MSG_CMD_GO_TO_DESKTOP = 0x00010021
MSG_CMD_GO_TO_FOREGROUND = 0x00018025
MSG_CMD_MODULE_STATUS = 0x00010026
MSG_CMD_STATISTIC_INFO = 0x00018027
MSG_CMD_MODULE_CONTROL = 0x00018028
MSG_CMD_REQUEST_GO_TO_FOREGROUND = 0x00010038
MSG_CMD_BT_HFP_CONNECTION = 0x00018042
MSG_CMD_START_BT_AUTOPAIR_REQUEST = 0x0001004D
MSG_CMD_MD_FEATURE_CONFIG_REQUEST = 0x00010051
MSG_CMD_HU_FEATURE_CONFIG_RESPONSE = 0x00018052
MSG_CMD_MD_EXIT = 0x00010059

HFP_HF_UUID_STR = "0000111e-0000-1000-8000-00805f9b34fb"

MSG_VIDEO_DATA = 0x00020001
MSG_VIDEO_HEARTBEAT = 0x00020002

MSG_TOUCH_ACTION = 0x00068001
MSG_TOUCH_ACTION_DOWN = 0x00068002
MSG_TOUCH_ACTION_UP = 0x00068003
MSG_TOUCH_ACTION_MOVE = 0x00068004
MSG_TOUCH_SINGLE_CLICK = 0x00068005
MSG_TOUCH_DOUBLE_CLICK = 0x00068006
MSG_TOUCH_LONG_PRESS = 0x00068007
MSG_TOUCH_CAR_HARD_KEY_CODE = 0x00068008

# Standard Baidu CarLife MD ports
CARLIFE_PORT_CMD = 7240
CARLIFE_PORT_VIDEO = 8240
CARLIFE_PORT_MEDIA = 9240
CARLIFE_PORT_TTS = 9241
CARLIFE_PORT_VR = 9242
CARLIFE_PORT_TOUCH = 9340
CARLIFE_UDP_DISCOVERY_PORT = 7999

# Official Baidu CarLife CommonParams.KEYCODE_* enum (NOT Android KeyEvent values!)
KEYCODE_HOME = 0x00000001
KEYCODE_PHONE_CALL = 0x00000002
KEYCODE_PHONE_END = 0x00000003
KEYCODE_SELECTOR_NEXT = 0x00000006       # Rotary knob clockwise / next focus item
KEYCODE_SELECTOR_PREVIOUS = 0x00000007   # Rotary knob counter-clockwise / previous focus item
KEYCODE_BACK = 0x0000000E
KEYCODE_SEEK_SUB = 0x0000000F            # Previous track
KEYCODE_SEEK_ADD = 0x00000010            # Next track
KEYCODE_OK = 0x00000014                  # Rotary / D-pad confirm
KEYCODE_MOVE_LEFT = 0x00000015
KEYCODE_MOVE_RIGHT = 0x00000016
KEYCODE_MOVE_UP = 0x00000017
KEYCODE_MOVE_DOWN = 0x00000018
KEYCODE_VR_START = 0x00000021            # Voice assistant

# Legacy constant aliases kept for import compatibility
KEYCODE_DPAD_UP = KEYCODE_SELECTOR_PREVIOUS
KEYCODE_DPAD_DOWN = KEYCODE_SELECTOR_NEXT
KEYCODE_DPAD_LEFT = KEYCODE_MOVE_LEFT
KEYCODE_DPAD_RIGHT = KEYCODE_MOVE_RIGHT
KEYCODE_DPAD_CENTER = KEYCODE_OK
KEYCODE_MEDIA_PREVIOUS = KEYCODE_SEEK_SUB
KEYCODE_MEDIA_NEXT = KEYCODE_SEEK_ADD
KEYCODE_VOICE_ASSIST = KEYCODE_VR_START

# 4-key motorcycle handlebar mapping: UP/DOWN drive rotary SELECTOR_PREVIOUS/NEXT so a 4-key bike
# traverses EVERY dock icon, navigation card, and button on Jovi InCar / CarWith / Car+ / CarLife!
ACTION_TO_CARLIFE_KEYCODE: Dict[KeyEventAction, int] = {
    KeyEventAction.UP: KEYCODE_SELECTOR_PREVIOUS,
    KeyEventAction.DOWN: KEYCODE_SELECTOR_NEXT,
    KeyEventAction.LEFT: KEYCODE_MOVE_LEFT,
    KeyEventAction.RIGHT: KEYCODE_MOVE_RIGHT,
    KeyEventAction.OK_SHORT: KEYCODE_OK,
    KeyEventAction.BACK_SHORT: KEYCODE_BACK,
    KeyEventAction.HOME: KEYCODE_HOME,
    KeyEventAction.SIRI: KEYCODE_VR_START,
    KeyEventAction.PREV_TRACK: KEYCODE_SEEK_SUB,
    KeyEventAction.NEXT_TRACK: KEYCODE_SEEK_ADD,
}


class MiniProtobuf:
    """Zero-dependency minimal Protobuf wire encoder & decoder."""

    @staticmethod
    def encode_varint(value: int) -> bytes:
        out = bytearray()
        v = value & 0xFFFFFFFFFFFFFFFF
        while True:
            to_write = v & 0x7F
            v >>= 7
            if v:
                out.append(to_write | 0x80)
            else:
                out.append(to_write)
                break
        return bytes(out)

    @staticmethod
    def field_varint(field_num: int, value: int) -> bytes:
        tag = (field_num << 3) | 0
        return MiniProtobuf.encode_varint(tag) + MiniProtobuf.encode_varint(value)

    @staticmethod
    def field_bytes(field_num: int, payload: bytes) -> bytes:
        tag = (field_num << 3) | 2
        return (
            MiniProtobuf.encode_varint(tag)
            + MiniProtobuf.encode_varint(len(payload))
            + payload
        )

    @staticmethod
    def field_str(field_num: int, text: str) -> bytes:
        return MiniProtobuf.field_bytes(field_num, text.encode("utf-8"))

    @staticmethod
    def decode(data: bytes) -> Dict[int, list[bytes | int]]:
        fields: Dict[int, list[bytes | int]] = {}
        idx = 0
        n = len(data)
        while idx < n:
            tag, idx = MiniProtobuf._read_varint(data, idx)
            field_num = tag >> 3
            wire_type = tag & 0x07
            if wire_type == 0:
                val, idx = MiniProtobuf._read_varint(data, idx)
                fields.setdefault(field_num, []).append(val)
            elif wire_type == 2:
                length, idx = MiniProtobuf._read_varint(data, idx)
                end = min(n, idx + length)
                fields.setdefault(field_num, []).append(data[idx:end])
                idx = end
            elif wire_type == 5:
                idx = min(n, idx + 4)
            elif wire_type == 1:
                idx = min(n, idx + 8)
            else:
                break
        return fields

    @staticmethod
    def _read_varint(data: bytes, idx: int) -> tuple[int, int]:
        shift = 0
        result = 0
        while idx < len(data):
            b = data[idx]
            idx += 1
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                return result, idx
            shift += 7
        return result, idx


def pack_cmd_message(service_type: int, payload: bytes = b"") -> bytes:
    """8-byte CarLife CMD header: `[len:u16_be][reserved:u16_be][service_type:u32_be]`."""
    return struct.pack(">HHI", len(payload), 0, service_type) + payload


def pack_media_message(service_type: int, payload: bytes = b"", timestamp_ms: int = 0) -> bytes:
    """12-byte CarLife Video/Media header: `[len:u32_be][ts:u32_be][service_type:u32_be]`."""
    return struct.pack(">III", len(payload), timestamp_ms & 0xFFFFFFFF, service_type) + payload


def build_feature_config_response(configs: Dict[str, int]) -> bytes:
    """Encode CarlifeFeatureConfigList protobuf (`cnt=1, repeated featureConfig(key=1, value=2)=2`)."""
    out = bytearray(MiniProtobuf.field_varint(1, len(configs)))
    for key, val in configs.items():
        item = MiniProtobuf.field_str(1, key) + MiniProtobuf.field_varint(2, val)
        out.extend(MiniProtobuf.field_bytes(2, item))
    return bytes(out)


def parse_dnsmasq_leases(
    path: str = "/var/lib/misc/dnsmasq.leases",
    *,
    subnet_prefix: str = "192.168.50.",
    exclude_ips: tuple[str, ...] = ("192.168.50.1",),
) -> list[str]:
    """Return active phone hotspot client IPs from dnsmasq.leases (newest/last entries first)."""
    ips: list[str] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return ips
    for line in reversed(lines):
        parts = line.strip().split()
        if len(parts) < 3:
            continue
        ip = parts[2]
        if ip.startswith(subnet_prefix) and ip not in exclude_ips and ip not in ips:
            ips.append(ip)
    return ips


def parse_proc_arp(
    path: str = "/proc/net/arp",
    *,
    subnet_prefix: str = "192.168.50.",
    exclude_ips: tuple[str, ...] = ("192.168.50.1",),
    iface: Optional[str] = None,
) -> list[str]:
    """Return reachable phone hotspot peer IPs from /proc/net/arp."""
    ips: list[str] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()[1:]
    except OSError:
        return ips
    for line in lines:
        parts = line.strip().split()
        if len(parts) < 6:
            continue
        ip, _hw, flags, mac, _mask, dev = parts[:6]
        if flags == "0x0" or mac == "00:00:00:00:00:00":
            continue
        if iface and dev != iface:
            continue
        if ip.startswith(subnet_prefix) and ip not in exclude_ips and ip not in ips:
            ips.append(ip)
    return ips


def parse_ip_neigh_output(
    text: str,
    *,
    subnet_prefix: str = "192.168.50.",
    exclude_ips: tuple[str, ...] = ("192.168.50.1",),
) -> list[str]:
    """Parse `ip -4 neigh show` output for active phone AP peers (works even with dnsmasq leasefile-ro)."""
    ips: list[str] = []
    for line in text.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        ip = parts[0]
        if "FAILED" in parts or "INCOMPLETE" in parts:
            continue
        if ip.startswith(subnet_prefix) and ip not in exclude_ips and ip not in ips:
            ips.append(ip)
    return ips


def _recv_exact(sock: socket.socket, size: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < size:
        try:
            chunk = sock.recv(size - len(buf))
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


class CarLifeReceiver:
    """Supports both active HU-Client (real wireless CarLife/Jovi/CarWith) and passive TCP Server."""

    def __init__(
        self,
        config: Optional[CarLifeConfig] = None,
        on_video_h264: Optional[Callable[[bytes], None]] = None,
        on_session_changed: Optional[Callable[[bool], None]] = None,
        on_car_ui_requested: Optional[Callable[[], None]] = None,
        *,
        bt_mac: Optional[str] = None,
        should_probe_peers: Optional[Callable[[], bool]] = None,
        enable_client_dial: Optional[bool] = None,
        discovery_port: int = CARLIFE_UDP_DISCOVERY_PORT,
        leases_file: str = "/var/lib/misc/dnsmasq.leases",
        arp_file: str = "/proc/net/arp",
    ) -> None:
        self.config = config or CarLifeConfig()
        self.on_video_h264 = on_video_h264
        self.on_session_changed = on_session_changed
        self.on_car_ui_requested = on_car_ui_requested
        self._bt_mac = (bt_mac or "02:45:04:50:CA:AA").strip().upper()
        self._should_probe_peers = should_probe_peers
        self._enable_client_dial = (
            bool(enable_client_dial) if enable_client_dial is not None else (self.config.control_port != 0)
        )
        self._discovery_port = discovery_port
        self._leases_file = leases_file
        self._arp_file = arp_file

        self._running = False
        self._accept_enabled = True
        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._dial_evt = threading.Event()

        self._srv_cmd: Optional[socket.socket] = None
        self._srv_vid: Optional[socket.socket] = None
        self._srv_touch: Optional[socket.socket] = None
        self._srv_touch_alt: Optional[socket.socket] = None
        self._udp_disc: Optional[socket.socket] = None

        self._cmd_client: Optional[socket.socket] = None
        self._vid_client: Optional[socket.socket] = None
        self._touch_client: Optional[socket.socket] = None
        self._aux_clients: list[socket.socket] = []

        self._peer_ip: Optional[str] = None
        self._peer_touch_port: int = CARLIFE_PORT_TOUCH
        self._connection_mode: Optional[str] = None  # "client" | "server" | None
        self._last_discovery_ip: Optional[str] = None
        self._last_discovery_ts: float = 0.0
        self._fast_probe_until: float = 0.0
        self._display_width: int = self.config.width
        self._display_height: int = self.config.height
        self._negotiated_resolution: Optional[str] = None
        self._video_packets: int = 0
        self._video_bytes: int = 0
        self._cmd_packets_rx: int = 0
        self._feature_config_sent: bool = False
        self._hardkeys_sent: int = 0

    def set_bt_mac(self, bt_mac: str) -> None:
        cleaned = bt_mac.strip().upper()
        if cleaned:
            self._bt_mac = cleaned

    def update_display_size(self, width: int, height: int) -> None:
        """Align CarLife encoder target to the motorcycle cluster viewport (16-pixel aligned)."""
        w = max(320, (int(width) // 16) * 16)
        h = max(240, (int(height) // 16) * 16)
        self._display_width = w
        self._display_height = h

    def set_accept_connections(self, enabled: bool) -> None:
        self._accept_enabled = bool(enabled)

    def disconnect_session(self) -> bool:
        """Actively close active CarLife TCP channels (e.g. user confirmed switch to CarPlay)."""
        with self._lock:
            cmd = self._cmd_client
            vid = self._vid_client
            touch = self._touch_client
            aux = list(self._aux_clients)
            had_session = cmd is not None
            self._cmd_client = None
            self._vid_client = None
            self._touch_client = None
            self._aux_clients.clear()
            self._peer_ip = None
            self._connection_mode = None
        if cmd is not None:
            try:
                cmd.sendall(pack_cmd_message(MSG_CMD_VIDEO_ENCODER_PAUSE))
            except OSError:
                pass
        for s in (cmd, vid, touch, *aux):
            self._close_quietly(s)
        if had_session:
            logger.info("Actively disconnected CarLife session for mode switch")
            if self.on_session_changed is not None:
                self.on_session_changed(False)
        return had_session

    def trigger_discovery_now(self) -> None:
        """Wake the wireless CarLife HU client prober immediately with 20s fast-poll burst."""
        self._fast_probe_until = time.monotonic() + 20.0
        self._dial_evt.set()

    @property
    def control_port(self) -> int:
        return int(self._srv_cmd.getsockname()[1]) if self._srv_cmd else self.config.control_port

    @property
    def video_port(self) -> int:
        return int(self._srv_vid.getsockname()[1]) if self._srv_vid else self.config.video_port

    @property
    def touch_port(self) -> int:
        return int(self._srv_touch.getsockname()[1]) if self._srv_touch else self.config.touch_control_port

    def is_connected(self) -> bool:
        return self._cmd_client is not None

    def get_status(self) -> dict[str, Any]:
        return {
            "connected": self.is_connected(),
            "touch_connected": self._touch_client is not None,
            "feature_config_sent": self._feature_config_sent,
            "hardkeys_sent": self._hardkeys_sent,
            "requested_resolution": f"{self._display_width}x{self._display_height}",
            "negotiated_resolution": self._negotiated_resolution,
            "mode": self._connection_mode,
            "peer_ip": self._peer_ip,
            "video_packets": self._video_packets,
            "video_bytes": self._video_bytes,
            "last_discovery_ip": self._last_discovery_ip,
        }

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_evt.clear()
            self._dial_evt.clear()
            self._srv_cmd = self._bind(self.config.control_port)
            self._srv_vid = self._bind(self.config.video_port)
            self._srv_touch = self._bind(self.config.touch_control_port)
            # Also listen on standard Baidu CarLife touch port 9340 when using default 9240
            if self.config.touch_control_port == 9240:
                try:
                    self._srv_touch_alt = self._bind(CARLIFE_PORT_TOUCH)
                except OSError:
                    self._srv_touch_alt = None

            acceptors = [
                ("CarLifeCmdAccept", self._accept_cmd),
                ("CarLifeVidAccept", self._accept_vid),
                ("CarLifeTouchAccept", lambda: self._accept_touch(self._srv_touch)),
            ]
            if self._srv_touch_alt is not None:
                acceptors.append(("CarLifeTouch9340Accept", lambda: self._accept_touch(self._srv_touch_alt)))

            if self._enable_client_dial:
                try:
                    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    except OSError:
                        pass
                    udp.bind((self.config.bind_host, self._discovery_port))
                    udp.settimeout(1.0)
                    self._udp_disc = udp
                    acceptors.append(("CarLifeUdp7999", self._udp_discovery_loop))
                except OSError as exc:
                    logger.warning("CarLife UDP %d discovery bind skipped: %s", self._discovery_port, exc)
                    self._udp_disc = None
                acceptors.append(("CarLifePeerDial", self._client_dial_loop))

            for name, fn in acceptors:
                threading.Thread(target=fn, name=name, daemon=True).start()

            logger.info(
                "CarLifeReceiver ready: tcp=%d/%d/%d, udp_disc=%s, client_dial=%s",
                self.control_port,
                self.video_port,
                self.touch_port,
                self._discovery_port if self._udp_disc else "off",
                "on" if self._enable_client_dial else "off",
            )

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._stop_evt.set()
            self._dial_evt.set()
            sockets_to_close = [
                self._srv_cmd,
                self._srv_vid,
                self._srv_touch,
                self._srv_touch_alt,
                self._udp_disc,
                self._cmd_client,
                self._vid_client,
                self._touch_client,
                *self._aux_clients,
            ]
            for s in sockets_to_close:
                self._close_quietly(s)
            self._srv_cmd = self._srv_vid = self._srv_touch = self._srv_touch_alt = self._udp_disc = None
            self._cmd_client = self._vid_client = self._touch_client = None
            self._aux_clients.clear()
            self._peer_ip = None
            self._connection_mode = None

    def request_foreground(self) -> bool:
        """Wake CarLife/Jovi InCar back into foreground projection after visiting Motou Box Launcher UI."""
        client = self._cmd_client
        if client is None:
            return False
        try:
            client.sendall(pack_cmd_message(MSG_CMD_VIDEO_ENCODER_START))
            client.sendall(pack_cmd_message(MSG_CMD_LAUNCH_MODE_NORMAL))
            client.sendall(pack_cmd_message(MSG_CMD_GO_TO_FOREGROUND))
            logger.info("CarLife sent foreground resume (START + LAUNCH_MODE_NORMAL + GO_TO_FOREGROUND)")
            return True
        except OSError:
            return False

    def request_pause(self) -> bool:
        """Pause Android CarLife H.264 encoder when switching away to CarPlay (frees 5GHz Wi-Fi airtime)."""
        client = self._cmd_client
        if client is None:
            return False
        try:
            client.sendall(pack_cmd_message(MSG_CMD_VIDEO_ENCODER_PAUSE))
            logger.info("CarLife sent VIDEO_ENCODER_PAUSE (0x%08x)", MSG_CMD_VIDEO_ENCODER_PAUSE)
            return True
        except OSError:
            return False

    def send_key_action(self, action: KeyEventAction) -> bool:
        keycode = ACTION_TO_CARLIFE_KEYCODE.get(action)
        if keycode is None:
            return False
        client = self._touch_client
        # Auto-heal: if touch channel wasn't up yet or dropped in HU-Client mode, redial 9340 once
        if client is None and self._connection_mode == "client" and self._peer_ip:
            redial = self._dial_tcp(self._peer_ip, self._peer_touch_port, 0.5)
            if redial is not None:
                with self._lock:
                    self._touch_client = redial
                threading.Thread(
                    target=self._handle_touch, args=(redial,), name="CarLifeTouchRedial", daemon=True
                ).start()
                client = redial
                logger.info("CarLife HU-Client reconnected TOUCH %s:%d", self._peer_ip, self._peer_touch_port)
        if client is None:
            logger.warning(
                "CarLife send_key_action(%s) dropped: touch channel not connected (peer=%s)",
                action.value,
                self._peer_ip,
            )
            return False
        payload = MiniProtobuf.field_varint(1, keycode)
        packet = pack_cmd_message(MSG_TOUCH_CAR_HARD_KEY_CODE, payload)
        try:
            client.sendall(packet)
            self._hardkeys_sent += 1
            logger.info(
                "CarLife hardkey %s -> keycode=0x%02x (msg=0x%08x, total=%d)",
                action.value,
                keycode,
                MSG_TOUCH_CAR_HARD_KEY_CODE,
                self._hardkeys_sent,
            )
            return True
        except OSError as exc:
            logger.warning("CarLife hardkey %s send failed: %s", action.value, exc)
            self._close_quietly(client)
            with self._lock:
                if self._touch_client is client:
                    self._touch_client = None
            return False

    def _bind(self, port: int) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.config.bind_host, port))
        s.listen(2)
        return s

    # ------------------------------------------------------------------
    # Wireless CarLife HU-as-Client Discovery & 6-Channel Dialer
    # ------------------------------------------------------------------

    def _udp_discovery_loop(self) -> None:
        udp = self._udp_disc
        while self._running and udp is not None:
            try:
                data, addr = udp.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            peer_ip = addr[0]
            if not peer_ip or peer_ip in ("127.0.0.1", "192.168.50.1"):
                continue
            tag = data[:48].decode("utf-8", errors="replace").strip()
            logger.info("CarLife UDP %d discovery from %s payload=%r", self._discovery_port, peer_ip, tag)
            self._last_discovery_ip = peer_ip
            self._last_discovery_ts = time.monotonic()
            self._dial_evt.set()

    def discover_wifi_peers(self) -> list[str]:
        peers: list[str] = []
        if self._last_discovery_ip and (time.monotonic() - self._last_discovery_ts) <= 30.0:
            peers.append(self._last_discovery_ip)
        for ip in parse_dnsmasq_leases(self._leases_file):
            if ip not in peers:
                peers.append(ip)
        for ip in parse_proc_arp(self._arp_file):
            if ip not in peers:
                peers.append(ip)
        if not peers and sys.platform == "linux":
            try:
                out = subprocess.check_output(
                    ["ip", "-4", "neigh", "show", "dev", "wlan_phone"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=1.5,
                )
                for ip in parse_ip_neigh_output(out):
                    if ip not in peers:
                        peers.append(ip)
            except Exception:
                pass
        return peers

    def _client_dial_loop(self) -> None:
        while self._running and not self._stop_evt.is_set():
            self._dial_evt.clear()
            if self._accept_enabled and not self.is_connected():
                allowed = True
                if self._should_probe_peers is not None:
                    try:
                        allowed = bool(self._should_probe_peers())
                    except Exception:
                        allowed = True
                if allowed:
                    for peer_ip in self.discover_wifi_peers():
                        if not self._running or not self._accept_enabled or self.is_connected():
                            break
                        if self.dial_peer(peer_ip):
                            break
            wait_s = 0.6 if time.monotonic() < self._fast_probe_until else 1.2
            self._dial_evt.wait(wait_s)

    @staticmethod
    def _tune_tcp_keepalive(
        sock: socket.socket,
        *,
        keepidle_s: int = 4,
        keepintvl_s: int = 2,
        keepcnt: int = 3,
        user_timeout_ms: int = 10000,
    ) -> None:
        """Enable fast TCP dead-peer detection on CarLife sockets so Wi-Fi drops never freeze the cluster."""
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
        for opt_name, val in (
            ("TCP_KEEPIDLE", keepidle_s),
            ("TCP_KEEPINTVL", keepintvl_s),
            ("TCP_KEEPCNT", keepcnt),
            ("TCP_USER_TIMEOUT", user_timeout_ms),
        ):
            opt = getattr(socket, opt_name, None)
            if opt is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, opt, val)
                except OSError:
                    pass

    @staticmethod
    def _dial_tcp(host: str, port: int, timeout_s: float) -> Optional[socket.socket]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout_s)
        try:
            s.connect((host, port))
            s.settimeout(None)
            try:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            CarLifeReceiver._tune_tcp_keepalive(s)
            return s
        except OSError:
            CarLifeReceiver._close_quietly(s)
            return None

    def dial_peer(
        self,
        peer_ip: str,
        *,
        cmd_port: Optional[int] = None,
        video_port: Optional[int] = None,
        media_port: Optional[int] = CARLIFE_PORT_MEDIA,
        tts_port: Optional[int] = CARLIFE_PORT_TTS,
        vr_port: Optional[int] = CARLIFE_PORT_VR,
        touch_port: Optional[int] = CARLIFE_PORT_TOUCH,
        connect_timeout_s: float = 0.6,
    ) -> bool:
        """Connect outward as a standard Baidu CarLife Head Unit (HU) to an Android phone MD."""
        if not self._running or self.is_connected():
            return False
        c_port = cmd_port if cmd_port is not None else (self.config.control_port or CARLIFE_PORT_CMD)
        v_port = video_port if video_port is not None else (self.config.video_port or CARLIFE_PORT_VIDEO)

        cmd_sock = self._dial_tcp(peer_ip, c_port, connect_timeout_s)
        if cmd_sock is None:
            return False

        logger.info("CarLife HU-Client connected CMD %s:%d -> opening companion channels", peer_ip, c_port)

        # Open VIDEO, MEDIA, TTS, VR, TOUCH companion channels concurrently (Baidu CarLife MD often
        # waits for all 6 channels to accept before sending MD_INFO / starting H.264 encoder!)
        comp_specs: list[tuple[str, Optional[int]]] = [
            ("video", v_port),
            ("media", media_port),
            ("tts", tts_port),
            ("vr", vr_port),
            ("touch", touch_port),
        ]
        comp_results: dict[str, Optional[socket.socket]] = {}

        def _dial_one(label: str, port: int) -> None:
            comp_results[label] = self._dial_tcp(peer_ip, port, 1.2)

        workers: list[threading.Thread] = []
        for label, port in comp_specs:
            if port is None or port <= 0:
                continue
            t = threading.Thread(target=_dial_one, args=(label, port), daemon=True)
            t.start()
            workers.append(t)
        for t in workers:
            t.join(timeout=1.4)

        vid_sock = comp_results.get("video")
        touch_sock = comp_results.get("touch")
        aux_list: list[tuple[str, socket.socket]] = []
        for label in ("media", "tts", "vr"):
            sock = comp_results.get(label)
            if sock is not None:
                aux_list.append((label, sock))

        opened = [name for name, s in comp_results.items() if s is not None]
        logger.info("CarLife HU-Client %s channels ready: cmd + %s", peer_ip, ",".join(opened) or "none")

        with self._lock:
            if not self._running or self._cmd_client is not None:
                for s in (cmd_sock, vid_sock, touch_sock, *(x[1] for x in aux_list)):
                    self._close_quietly(s)
                return False
            self._cmd_client = cmd_sock
            self._vid_client = vid_sock
            self._touch_client = touch_sock
            self._aux_clients = [s for _, s in aux_list]
            self._peer_ip = peer_ip
            self._peer_touch_port = touch_port if (touch_port and touch_port > 0) else CARLIFE_PORT_TOUCH
            self._connection_mode = "client"
            self._video_packets = 0
            self._video_bytes = 0
            self._cmd_packets_rx = 0
            self._feature_config_sent = False
            self._hardkeys_sent = 0

        if vid_sock is not None:
            threading.Thread(target=self._handle_vid, args=(vid_sock,), name="CarLifeVidClient", daemon=True).start()
        if touch_sock is not None:
            threading.Thread(target=self._handle_touch, args=(touch_sock,), name="CarLifeTouchClient", daemon=True).start()
        for label, sock in aux_list:
            threading.Thread(
                target=self._drain_aux_channel,
                args=(sock, label),
                name=f"CarLifeAux-{label}",
                daemon=True,
            ).start()

        if self.on_session_changed:
            self.on_session_changed(True)
        threading.Thread(
            target=self._handle_cmd,
            args=(cmd_sock, True),
            name="CarLifeCmdClient",
            daemon=True,
        ).start()
        return True

    def _drain_aux_channel(self, sock: socket.socket, label: str) -> None:
        """Silently drain MEDIA/TTS/VR audio streams so Android never blocks & audio stays on BT headset."""
        try:
            while self._running:
                data = sock.recv(8192)
                if not data:
                    break
        except OSError:
            pass
        finally:
            self._close_quietly(sock)
            with self._lock:
                try:
                    self._aux_clients.remove(sock)
                except ValueError:
                    pass
            logger.debug("CarLife aux channel %s closed", label)

    # ------------------------------------------------------------------
    # Passive TCP Server Acceptors (backward-compatible / reverse mode)
    # ------------------------------------------------------------------

    def _accept_cmd(self) -> None:
        srv = self._srv_cmd
        while self._running and srv is not None:
            try:
                client, addr = srv.accept()
            except OSError:
                break
            if not self._accept_enabled:
                logger.info("Ignoring incoming CarLife control from %s (CarPlay mode locked)", addr[0])
                self._close_quietly(client)
                continue
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            CarLifeReceiver._tune_tcp_keepalive(client)
            with self._lock:
                prev = self._cmd_client
                self._cmd_client = client
                self._peer_ip = addr[0]
                self._connection_mode = "server"
                self._video_packets = 0
                self._video_bytes = 0
                self._cmd_packets_rx = 0
                self._feature_config_sent = False
                self._hardkeys_sent = 0
            if prev is not None and prev is not client:
                self._close_quietly(prev)
            logger.info("CarLife/CarWith control connected from %s (server mode)", addr[0])
            if self.on_session_changed:
                self.on_session_changed(True)
            threading.Thread(target=self._handle_cmd, args=(client, False), daemon=True).start()

    def _build_hu_info_payload(self) -> bytes:
        """Encode schema-compliant Baidu CarlifeDeviceInfo with stable hardware serial & BT MAC."""
        bt_hex = self._bt_mac.replace(":", "")
        return (
            MiniProtobuf.field_str(1, "Linux")                                              # os
            + MiniProtobuf.field_str(2, "rk3566")                                           # board
            + MiniProtobuf.field_str(4, "KOVE")                                             # brand
            + MiniProtobuf.field_str(7, "motou-box")                                        # device
            + MiniProtobuf.field_str(8, f"{self._display_width}x{self._display_height}")    # display
            + MiniProtobuf.field_str(10, "radxa-zero-3w")                                   # hardware
            + MiniProtobuf.field_str(11, "motou-box")                                       # host
            + MiniProtobuf.field_str(12, "20022100")                                        # cid
            + MiniProtobuf.field_str(13, "Kove")                                            # manufacturer
            + MiniProtobuf.field_str(14, self.config.hu_name)                               # model
            + MiniProtobuf.field_str(15, "motou-box")                                       # product
            + MiniProtobuf.field_str(16, f"KOVE-{bt_hex}")                                  # serial (stable ID!)
            + MiniProtobuf.field_varint(21, 28)                                             # sdk_int
            + MiniProtobuf.field_str(22, f"motou-{bt_hex}")                                 # token (stable ID!)
            + MiniProtobuf.field_str(23, self._bt_mac)                                      # btaddress (real hci0 MAC!)
            + MiniProtobuf.field_str(24, self.config.hu_name)                               # btname
        )

    def _build_bt_oob_info_payload(self) -> bytes:
        """Encode CarlifeBTPairInfo so Jovi InCar / CarWith permanently binds this vehicle to KOVE BT MAC."""
        return (
            MiniProtobuf.field_str(1, self._bt_mac)         # address
            + MiniProtobuf.field_str(5, HFP_HF_UUID_STR)    # uuid (HFP-HF)
            + MiniProtobuf.field_str(6, self.config.hu_name)  # name ("KOVE")
            + MiniProtobuf.field_varint(7, 2)               # status = 2 (paired & connected)
        )

    def _build_bt_hfp_connection_payload(self) -> bytes:
        """Encode CarlifeBTHfpConnection reporting active HFP vehicle link."""
        return (
            MiniProtobuf.field_varint(1, 2)                 # state = 2 (HFP connected)
            + MiniProtobuf.field_str(2, self._bt_mac)       # address
            + MiniProtobuf.field_str(3, self.config.hu_name)  # name
        )

    def _build_statistic_info_payload(self) -> bytes:
        """Encode Baidu CarlifeStatisticsInfo so CarLife 2.0 MDs send MD_FEATURE_CONFIG_REQUEST (0x10051)."""
        return (
            MiniProtobuf.field_str(1, f"KOVE-{self._bt_mac.replace(':', '')}")  # cuid
            + MiniProtobuf.field_str(2, "2.0.0")                                # versionName
            + MiniProtobuf.field_varint(3, 200)                                 # versionCode
            + MiniProtobuf.field_str(4, "20022100")                             # channel
            + MiniProtobuf.field_varint(5, 1)                                   # connectCount
            + MiniProtobuf.field_varint(6, 1)                                   # connectSuccessCount
            + MiniProtobuf.field_varint(7, 1)                                   # connectTime
        )

    def _send_feature_config_response(self, client: socket.socket, reason: str) -> None:
        resp = build_feature_config_response(
            {
                "FOCUS_UI": 1,                 # CRITICAL: enable rotary/D-pad focus UI for motorcycle keys!
                "VOICE_MIC": 1,                # Prefer phone / helmet BT mic
                "VOICE_WAKEUP": 0,
                "AUDIO_TRANSMISSION_MODE": 0,  # Keep media audio on BT headset / phone
                "BLUETOOTH_INTERNAL_UI": 0,
                "BLUETOOTH_AUTO_PAIR": 1,      # Allow phone to bind & auto-reconnect this vehicle via BT MAC
                "CONTENT_ENCRYPTION": 0,
                "INPUT_DISABLE": 0,
            }
        )
        client.sendall(pack_cmd_message(MSG_CMD_HU_FEATURE_CONFIG_RESPONSE, resp))
        self._feature_config_sent = True
        logger.info("CarLife sent HU_FEATURE_CONFIG_RESPONSE (0x%08x, FOCUS_UI=1, %s)", MSG_CMD_HU_FEATURE_CONFIG_RESPONSE, reason)

    def _handle_cmd(self, client: socket.socket, close_companions_on_exit: bool = False) -> None:
        try:
            # 1. Send Head Unit Protocol Version (major=2, minor=0)
            ver = MiniProtobuf.field_varint(1, 2) + MiniProtobuf.field_varint(2, 0)
            client.sendall(pack_cmd_message(MSG_CMD_HU_PROTOCOL_VERSION, ver))

            # 2. Send stable HU identity + BT OOB/HFP binding + statistics (prevents duplicate 'My Car 1'!)
            client.sendall(pack_cmd_message(MSG_CMD_HU_INFO, self._build_hu_info_payload()))
            client.sendall(pack_cmd_message(MSG_CMD_HU_BT_OOB_INFO, self._build_bt_oob_info_payload()))
            client.sendall(pack_cmd_message(MSG_CMD_BT_HFP_CONNECTION, self._build_bt_hfp_connection_payload()))
            client.sendall(pack_cmd_message(MSG_CMD_STATISTIC_INFO, self._build_statistic_info_payload()))

            # 3. Request native cluster wide-screen canvas (e.g. 1280x480@30fps on 450RR -> 1:1 aspect, zero squish!)
            enc_init = (
                MiniProtobuf.field_varint(1, self._display_width)
                + MiniProtobuf.field_varint(2, self._display_height)
                + MiniProtobuf.field_varint(3, self.config.fps)
            )
            client.sendall(pack_cmd_message(MSG_CMD_VIDEO_ENCODER_INIT, enc_init))
            client.sendall(pack_cmd_message(MSG_CMD_VIDEO_ENCODER_START))
            client.sendall(pack_cmd_message(MSG_CMD_LAUNCH_MODE_NORMAL))
            client.sendall(pack_cmd_message(MSG_CMD_GO_TO_FOREGROUND))

            while self._running and self._cmd_client is client:
                hdr = _recv_exact(client, 8)
                if not hdr:
                    break
                length, _reserved, svc_type = struct.unpack(">HHI", hdr)
                payload = _recv_exact(client, length) if length > 0 else b""
                if payload is None:
                    break
                self._on_cmd_packet(client, svc_type, payload)
        except OSError as exc:
            logger.info("CarLife CMD link closed: %s", exc)
        finally:
            self._close_quietly(client)
            lost = False
            companions_to_close: list[socket.socket] = []
            with self._lock:
                if self._cmd_client is client:
                    self._cmd_client = None
                    self._peer_ip = None
                    self._connection_mode = None
                    lost = True
                    if close_companions_on_exit:
                        for s in (self._vid_client, self._touch_client, *self._aux_clients):
                            if s is not None:
                                companions_to_close.append(s)
                        self._vid_client = None
                        self._touch_client = None
                        self._aux_clients.clear()
            for s in companions_to_close:
                self._close_quietly(s)
            if lost:
                logger.info("CarLife session disconnected")
                if self.on_session_changed:
                    self.on_session_changed(False)

    def _on_cmd_packet(self, client: socket.socket, svc_type: int, payload: bytes) -> None:
        self._cmd_packets_rx += 1
        # Always log handshake & rare control packets (ignore periodic media/nav telemetry after initial 30)
        if self._cmd_packets_rx <= 30 or svc_type not in (0x00010026, 0x00010030, 0x00010035, 0x00010036):
            logger.info("CarLife MD CMD #%d svc=0x%08x len=%d", self._cmd_packets_rx, svc_type, len(payload))
        if svc_type == MSG_CMD_MD_PROTOCOL_VERSION_STATUS:
            logger.info("CarLife MD protocol version ack received")
        elif svc_type == MSG_CMD_MD_INFO:
            fields = MiniProtobuf.decode(payload)
            logger.info("CarLife MD info fields=%s", list(fields.keys()))
        elif svc_type == MSG_CMD_MD_FEATURE_CONFIG_REQUEST:
            self._send_feature_config_response(client, reason="md_request")
        elif svc_type == MSG_CMD_START_BT_AUTOPAIR_REQUEST:
            client.sendall(pack_cmd_message(MSG_CMD_HU_BT_OOB_INFO, self._build_bt_oob_info_payload()))
            client.sendall(pack_cmd_message(MSG_CMD_BT_HFP_CONNECTION, self._build_bt_hfp_connection_payload()))
            logger.info("CarLife replied to START_BT_AUTOPAIR_REQUEST with BT MAC %s", self._bt_mac)
        elif svc_type == MSG_CMD_REQUEST_GO_TO_FOREGROUND:
            client.sendall(pack_cmd_message(MSG_CMD_GO_TO_FOREGROUND))
        elif svc_type in (MSG_CMD_GO_TO_DESKTOP, MSG_CMD_MD_BACKGROUND):
            label = "GO_TO_DESKTOP" if svc_type == MSG_CMD_GO_TO_DESKTOP else "MD_BACKGROUND"
            logger.info("CarLife MD sent %s (0x%08x) -> returning to Motou Box Launcher UI", label, svc_type)
            if self.on_car_ui_requested is not None:
                self.on_car_ui_requested()
        elif svc_type == MSG_CMD_MD_FOREGROUND:
            logger.info("CarLife MD entered FOREGROUND (0x%08x)", svc_type)
        elif svc_type == MSG_CMD_MD_EXIT:
            logger.info("CarLife MD sent MD_EXIT (0x%08x) -> closing CarLife session", svc_type)
            self._close_quietly(client)
        elif svc_type == MSG_CMD_VIDEO_ENCODER_INIT_DONE:
            fields = MiniProtobuf.decode(payload)
            w = int(fields[1][0]) if 1 in fields and fields[1] else 0
            h = int(fields[2][0]) if 2 in fields and fields[2] else 0
            fps = int(fields[3][0]) if 3 in fields and fields[3] else 0
            if w and h:
                self._negotiated_resolution = f"{w}x{h}@{fps}"
                logger.info(
                    "CarLife MD VIDEO_ENCODER_INIT_DONE: %dx%d@%dfps (requested %dx%d)",
                    w,
                    h,
                    fps,
                    self._display_width,
                    self._display_height,
                )
            if not self._feature_config_sent:
                # Proactively advertise FOCUS_UI=1 even if MD didn't send 0x00010051 first
                self._send_feature_config_response(client, reason="proactive_init_done")
            client.sendall(pack_cmd_message(MSG_CMD_VIDEO_ENCODER_START))
            client.sendall(pack_cmd_message(MSG_CMD_LAUNCH_MODE_NORMAL))
            client.sendall(pack_cmd_message(MSG_CMD_GO_TO_FOREGROUND))

    def _accept_vid(self) -> None:
        srv = self._srv_vid
        while self._running and srv is not None:
            try:
                client, _ = srv.accept()
            except OSError:
                break
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            CarLifeReceiver._tune_tcp_keepalive(client)
            with self._lock:
                prev = self._vid_client
                self._vid_client = client
            if prev is not None and prev is not client:
                self._close_quietly(prev)
            threading.Thread(target=self._handle_vid, args=(client,), daemon=True).start()

    def _handle_vid(self, client: socket.socket) -> None:
        try:
            while self._running and self._vid_client is client:
                hdr = _recv_exact(client, 12)
                if not hdr:
                    break
                length, _ts, svc = struct.unpack(">III", hdr)
                if length <= 0 or length > 8 * 1024 * 1024:
                    continue
                payload = _recv_exact(client, length)
                if payload is None:
                    break
                if svc == MSG_VIDEO_HEARTBEAT:
                    continue
                self._video_packets += 1
                self._video_bytes += len(payload)
                if self._video_packets <= 2:
                    logger.info(
                        "CarLife video packet #%d len=%d svc=0x%08x head=%s",
                        self._video_packets,
                        len(payload),
                        svc,
                        payload[:16].hex(),
                    )
                if self.on_video_h264:
                    self.on_video_h264(payload)
        except OSError:
            pass
        finally:
            self._close_quietly(client)
            with self._lock:
                if self._vid_client is client:
                    self._vid_client = None

    def _accept_touch(self, srv: Optional[socket.socket] = None) -> None:
        srv = srv if srv is not None else self._srv_touch
        while self._running and srv is not None:
            try:
                client, _ = srv.accept()
            except OSError:
                break
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            CarLifeReceiver._tune_tcp_keepalive(client)
            with self._lock:
                prev = self._touch_client
                self._touch_client = client
            if prev is not None and prev is not client:
                self._close_quietly(prev)
            threading.Thread(target=self._handle_touch, args=(client,), daemon=True).start()

    def _handle_touch(self, client: socket.socket) -> None:
        try:
            while self._running and self._touch_client is client:
                data = client.recv(512)
                if not data:
                    break
        except OSError:
            pass
        finally:
            self._close_quietly(client)
            with self._lock:
                if self._touch_client is client:
                    self._touch_client = None

    @staticmethod
    def _close_quietly(sock: Optional[socket.socket]) -> None:
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
