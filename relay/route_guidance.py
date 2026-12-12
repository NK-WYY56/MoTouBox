"""Apple CarPlay iAP2 RouteGuidance (`0x5200`-`0x5204`) & AirPlay `type=130` DataStream decoder."""

from __future__ import annotations

import struct
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Optional, Sequence

try:
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    HAS_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover
    HAS_CRYPTOGRAPHY = False
    ChaCha20Poly1305 = None  # type: ignore[assignment]


MAX_AP_PACKAGE_BYTES = 4 * 1024 * 1024
AP_PACKAGE_HEADER_BYTES = 32
AP_MESSAGE_TYPE_OFFSET = 16
AP_MSG_TYPE_COMM = 0x636F6D6D  # b"comm"

ROUTE_GUIDANCE_UPDATE = 0x5201
ROUTE_GUIDANCE_MANEUVER_UPDATE = 0x5202
LANE_GUIDANCE_INFO_UPDATE = 0x5204

STALE_ROUTE_TIMEOUT_S = 30.0
EMPTY_LIST_HIDE_TIMEOUT_S = 3.0


@dataclass(frozen=True)
class RouteGuidanceSnapshot:
    """Latest normalized Turn-by-Turn guidance state extracted from iAP2 `0x5201`/`0x5202`."""

    active: bool = False
    turn_icon: int = 0
    apple_maneuver_type: int = 0
    driving_side: int = 0
    turn_dist_m: int = 0
    total_dist_m: int = 0
    remain_time_s: int = 0
    next_road: str = ""
    current_road: str = ""
    source_name: str = ""
    maneuver_desc: str = ""
    arrival_epoch_s: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def apple_maneuver_to_siqi(apple_type: int, driving_side: int = 0) -> tuple[int, str]:
    """Map Apple iAP2 `RouteGuidanceManeuverType` (`0..53`) to AMap/SiQi `turn_icon` & label."""
    left_hand = int(driving_side) == 1
    if 28 <= apple_type <= 46:
        exit_num = apple_type - 27
        return 12, f"环岛第{exit_num}出口"
    if apple_type in (1, 20):
        return 2, "左转"
    if apple_type in (2, 21):
        return 3, "右转"
    if apple_type in (13, 22, 49, 52):
        return 4, "左前方"
    if apple_type in (14, 23, 50, 53):
        return 5, "右前方"
    if apple_type == 47:
        return 6, "左后方"
    if apple_type == 48:
        return 7, "右后方"
    if apple_type in (4, 18, 19, 26):
        return (19, "右掉头") if left_hand else (8, "掉头")
    if apple_type in (3, 5, 8, 9, 11, 51):
        return 9, "直行"
    if apple_type == 6:
        return 11, "进入环岛"
    if apple_type == 7:
        return 12, "驶出环岛"
    if apple_type in (10, 12, 24, 25, 27):
        return 15, "到达目的地"
    return 9, "直行"


def parse_ap_transport_packages(buf: bytearray) -> list[bytes]:
    """Extract `b\"comm\"` iAP2 payloads from buffered `APTransportPackage` records in place."""
    emitted: list[bytes] = []
    offset = 0
    total = len(buf)
    while total - offset >= AP_PACKAGE_HEADER_BYTES:
        pkg_size = struct.unpack_from(">I", buf, offset)[0]
        if pkg_size < AP_PACKAGE_HEADER_BYTES or pkg_size > MAX_AP_PACKAGE_BYTES:
            raise ValueError(f"invalid APTransportPackage size {pkg_size}")
        if total - offset < pkg_size:
            break
        msg_type = struct.unpack_from(">I", buf, offset + AP_MESSAGE_TYPE_OFFSET)[0]
        if msg_type == AP_MSG_TYPE_COMM and pkg_size > AP_PACKAGE_HEADER_BYTES:
            emitted.append(bytes(buf[offset + AP_PACKAGE_HEADER_BYTES : offset + pkg_size]))
        offset += pkg_size
    if offset:
        del buf[:offset]
    return emitted


class DataStreamChaChaDecryptor:
    """Receive-only NetSocketChaCha20Poly1305 decryptor for AirPlay `type=130` DataStreams."""

    def __init__(self, read_key: bytes) -> None:
        if not HAS_CRYPTOGRAPHY or ChaCha20Poly1305 is None:
            raise RuntimeError("cryptography package required for AirPlay DataStream decryption")
        if len(read_key) != 32:
            raise ValueError("DataStream ChaCha20-Poly1305 read key must be 32 bytes")
        self._aead = ChaCha20Poly1305(bytes(read_key))
        self._counter = 0
        self._buf = bytearray()
        self._failed = False

    def receive(self, data: bytes) -> bytes:
        """Feed ciphertext chunks and return newly decrypted plaintext bytes."""
        if self._failed:
            raise ValueError("DataStream cipher is closed")
        if not data:
            return b""
        if len(self._buf) + len(data) > 4 * 1024 * 1024:
            self._failed = True
            self._buf.clear()
            raise ValueError("DataStream encrypted buffer overflow")
        self._buf.extend(data)
        plain = bytearray()
        try:
            while len(self._buf) >= 2:
                frame_len = struct.unpack_from("<H", self._buf, 0)[0]
                total_len = 2 + frame_len + 16
                if len(self._buf) < total_len:
                    break
                aad = bytes(self._buf[:2])
                sealed = bytes(self._buf[2:total_len])
                nonce = b"\x00\x00\x00\x00" + struct.pack("<Q", self._counter)
                plain.extend(self._aead.decrypt(nonce, sealed, aad))
                self._counter += 1
                del self._buf[:total_len]
        except Exception as exc:
            self._failed = True
            self._buf.clear()
            raise ValueError(f"DataStream decrypt error: {exc}") from exc
        return bytes(plain)


def _decode_tlv_list(raw: bytes) -> list[tuple[int, bytes]]:
    params: list[tuple[int, bytes]] = []
    offset = 0
    total = len(raw)
    while offset < total:
        if offset + 4 > total:
            raise ValueError("truncated TLV header")
        plen, pid = struct.unpack_from(">HH", raw, offset)
        if plen < 4 or offset + plen > total:
            raise ValueError("invalid TLV length")
        params.append((pid, raw[offset + 4 : offset + plen]))
        offset += plen
    return params


def _coerce_params(params_or_payload: bytes | bytearray | Sequence[Any]) -> Optional[list[tuple[int, bytes]]]:
    if isinstance(params_or_payload, (bytes, bytearray)):
        try:
            return _decode_tlv_list(bytes(params_or_payload))
        except ValueError:
            return None
    out: list[tuple[int, bytes]] = []
    for item in params_or_payload:
        if isinstance(item, tuple) and len(item) == 2:
            out.append((int(item[0]), bytes(item[1])))
        else:
            out.append((int(item.id), bytes(item.value)))
    return out


def _decode_utf8(raw: bytes) -> str:
    nul = raw.find(b"\x00")
    if nul >= 0:
        raw = raw[:nul]
    return raw.decode("utf-8", errors="replace").strip()


class RouteGuidanceState:
    """Thread-safe iAP2 RouteGuidance (`0x5201` / `0x5202` / `0x5204`) aggregator."""

    def __init__(
        self,
        *,
        monotonic_fn: Callable[[], float] = time.monotonic,
        stale_route_s: float = STALE_ROUTE_TIMEOUT_S,
        empty_list_hide_s: float = EMPTY_LIST_HIDE_TIMEOUT_S,
    ) -> None:
        self._lock = threading.Lock()
        self._monotonic = monotonic_fn
        self._stale_route_s = float(stale_route_s)
        self._empty_list_hide_s = float(empty_list_hide_s)

        self._maneuvers: dict[int, tuple[int, int, str]] = {}
        self._route_active = False
        self._active_index = -1
        self._turn_dist_m = 0
        self._remain_meters = 0
        self._remain_seconds = 0
        self._current_road = ""
        self._destination_name = ""
        self._source_name = ""
        self._arrival_epoch_s: Optional[int] = None
        self._last_route_update_s: Optional[float] = None
        self._empty_list_since_s: Optional[float] = None

        self.count_5201 = 0
        self.count_5202 = 0
        self.count_5204 = 0

    def clear(self) -> bool:
        """Clear active route guidance state; returns True if a route was active."""
        with self._lock:
            return self._clear_locked()

    def _clear_locked(self) -> bool:
        was_active = self._route_active
        self._route_active = False
        self._active_index = -1
        self._turn_dist_m = 0
        self._remain_meters = 0
        self._remain_seconds = 0
        self._current_road = ""
        self._destination_name = ""
        self._arrival_epoch_s = None
        self._last_route_update_s = None
        self._empty_list_since_s = None
        self._maneuvers.clear()
        return was_active

    def _active_maneuver_locked(self) -> Optional[tuple[int, int, str]]:
        if not self._route_active or self._active_index < 0:
            return None
        updated = self._last_route_update_s
        if updated is None:
            return None
        now = self._monotonic()
        if now - updated >= self._stale_route_s:
            return None
        if self._empty_list_since_s is not None and (now - self._empty_list_since_s) >= self._empty_list_hide_s:
            return None
        return self._maneuvers.get(self._active_index)

    def _build_snapshot_locked(self) -> RouteGuidanceSnapshot:
        maneuver = self._active_maneuver_locked()
        if maneuver is None:
            return RouteGuidanceSnapshot(active=False, source_name=self._source_name)
        apple_type, driving_side, after_road = maneuver
        turn_icon, desc = apple_maneuver_to_siqi(apple_type, driving_side)
        next_road = after_road or self._current_road or self._destination_name
        return RouteGuidanceSnapshot(
            active=True,
            turn_icon=turn_icon,
            apple_maneuver_type=apple_type,
            driving_side=driving_side,
            turn_dist_m=max(0, self._turn_dist_m),
            total_dist_m=max(0, self._remain_meters),
            remain_time_s=max(0, self._remain_seconds),
            next_road=next_road,
            current_road=self._current_road,
            source_name=self._source_name,
            maneuver_desc=desc,
            arrival_epoch_s=self._arrival_epoch_s,
        )

    def snapshot(self) -> RouteGuidanceSnapshot:
        with self._lock:
            return self._build_snapshot_locked()

    def get_diagnostics(self) -> dict[str, Any]:
        with self._lock:
            snap = self._build_snapshot_locked()
            return {
                "count_5201": self.count_5201,
                "count_5202": self.count_5202,
                "count_5204": self.count_5204,
                "cached_maneuvers": len(self._maneuvers),
                "snapshot": snap.to_dict(),
            }

    def accept_message(
        self,
        msg_id: int,
        params_or_payload: bytes | bytearray | Sequence[Any],
    ) -> Optional[RouteGuidanceSnapshot]:
        """Process `0x5201` / `0x5202` / `0x5204` and return an updated snapshot when state changes."""
        params = _coerce_params(params_or_payload)
        if params is None:
            return None

        with self._lock:
            if msg_id == LANE_GUIDANCE_INFO_UPDATE:
                self.count_5204 += 1
                return None

            if msg_id == ROUTE_GUIDANCE_UPDATE:
                self.count_5201 += 1
                self._last_route_update_s = self._monotonic()
                state: Optional[int] = None
                distance: Optional[int] = None
                first_maneuver: Optional[int] = None
                list_present = False

                for pid, val in params:
                    if pid == 0x01 and len(val) >= 1:
                        state = val[0]
                    elif pid == 0x03:
                        self._current_road = _decode_utf8(val)
                    elif pid == 0x04:
                        self._destination_name = _decode_utf8(val)
                    elif pid == 0x05 and len(val) >= 8:
                        epoch = struct.unpack_from(">Q", val, 0)[0]
                        self._arrival_epoch_s = epoch if epoch > 0 else None
                    elif pid == 0x06 and len(val) >= 8:
                        self._remain_seconds = max(0, int(struct.unpack_from(">Q", val, 0)[0]))
                    elif pid == 0x07 and len(val) >= 4:
                        self._remain_meters = max(0, int(struct.unpack_from(">I", val, 0)[0]))
                    elif pid == 0x0A and len(val) >= 4:
                        distance = max(0, int(struct.unpack_from(">I", val, 0)[0]))
                    elif pid == 0x0D:
                        list_present = True
                        if len(val) >= 2:
                            first_maneuver = struct.unpack_from(">H", val, 0)[0]
                    elif pid == 0x0E:
                        self._source_name = _decode_utf8(val)

                if state in (0, 2):
                    was_active = self._clear_locked()
                    return self._build_snapshot_locked() if was_active else None

                if list_present and first_maneuver is None:
                    if self._empty_list_since_s is None:
                        self._empty_list_since_s = self._monotonic()
                    return None

                if first_maneuver is not None:
                    self._empty_list_since_s = None
                    self._active_index = first_maneuver
                    self._route_active = True
                elif state is not None:
                    self._route_active = True

                if distance is not None:
                    self._turn_dist_m = distance

                snap = self._build_snapshot_locked()
                return snap if snap.active else None

            if msg_id == ROUTE_GUIDANCE_MANEUVER_UPDATE:
                self.count_5202 += 1
                index: Optional[int] = None
                mtype: Optional[int] = None
                driving_side = 0
                after_road = ""

                for pid, val in params:
                    if pid == 0x01 and len(val) >= 2:
                        index = struct.unpack_from(">H", val, 0)[0]
                    elif pid == 0x03 and len(val) >= 1:
                        mtype = val[0]
                    elif pid == 0x04:
                        after_road = _decode_utf8(val)
                    elif pid == 0x08 and len(val) >= 1:
                        driving_side = val[0]

                if index is not None and mtype is not None:
                    self._maneuvers[index] = (mtype, driving_side, after_road)
                snap = self._build_snapshot_locked()
                return snap if snap.active else None

        return None
