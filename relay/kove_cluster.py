"""Kove 450RR (SiQi / Thinkerride) cluster binary protocol & multi-port TCP server.

Matches the verified framing in KoveProtocol.java & KoveClusterServer.java:
- Port 17818: control/navi JSON + binary keepalive (2s interval)
- Port 15457: 6-byte heartbeat `02 01 00 00 00 00` (450ms interval)
- Port 15456: 69-byte "android" + 1280x640 video header + Annex-B H.264 stream with
  zero-glitch IDR synchronization gate and bounded drop queue.
"""

from __future__ import annotations

import collections
import logging
import socket
import struct
import threading
import time
from typing import Any, Callable, Optional

from .config import ClusterConfig

logger = logging.getLogger("siqi.kove")


class KoveProtocol:
    """Byte-exact encoder for SiQi / Kove 450RR cluster wire packets."""

    @staticmethod
    def wrap_frame(payload: bytes) -> bytes:
        header = struct.pack(">2sI", b"\xee\xfd", len(payload))
        return header + payload + b"\xff"

    @staticmethod
    def make_device_type_packet() -> bytes:
        return struct.pack(">BBII", 1, 23, 4, 2)  # 2 = Android receiver format

    @staticmethod
    def make_link_info_packet(nickname: str = "CarPlay-Bridge") -> bytes:
        header = bytes([0x01, 0x0C, 0x00, 0x00, 0x01, 0x00])
        raw = (nickname or "CarPlay-Bridge").encode("utf-8")[:256]
        padded = raw.ljust(256, b"\x00")
        return header + padded

    @staticmethod
    def make_firmware_request_packet() -> bytes:
        return bytes([0x01, 0x01, 0x00, 0x00, 0x00, 0x00])

    @staticmethod
    def make_keepalive_packet() -> bytes:
        return bytes([0x02, 0x01, 0x00, 0x00, 0x00, 0x00])

    @staticmethod
    def make_navi_start_packet() -> bytes:
        navi_json = (
            '{"msg_id":27,"func":"NAVI","CMD":"inside_naviinfo",'
            '"start":"30.0,120.0","waynum":0,"end":"30.1,120.1",'
            '"routeId":1,"strategy":0,"dst":"Apple CarPlay",'
            '"naviType":1,"carType":1,"isRestricted":0,"carNumber":"",'
            '"carCC":450,"themeMode":0}'
        )
        return KoveProtocol.wrap_frame(navi_json.encode("utf-8"))

    @staticmethod
    def make_navi_info_packet(
        turn_icon: int = 1,
        next_road: str = "Apple CarPlay",
        turn_dist: int = 1000,
        total_dist: int = 10000,
        remain_time: int = 1800,
    ) -> bytes:
        """Encode 274-byte TCP 17818 `03 01` navi packet matching official `Lt10;.x`:
        `[0..1]=03 01`, `[2..5]=>I 268`, `[6..9]=>I icon`, `[10..265]=next_road(UTF-8, <=256B)`,
        `[266..269]=>I turn_dist`, `[270..273]=>I total_dist`.
        """
        _ = remain_time  # retained for caller compatibility; Lt10.x has no remain_time field
        buf = bytearray(274)
        buf[0] = 3
        buf[1] = 1
        struct.pack_into(">II", buf, 2, 268, max(0, int(turn_icon)))
        road_bytes = (next_road or "Apple CarPlay").encode("utf-8")
        if len(road_bytes) > 256:
            road_bytes = road_bytes[:256].decode("utf-8", errors="ignore").encode("utf-8")
        buf[10 : 10 + len(road_bytes)] = road_bytes
        struct.pack_into(">II", buf, 266, max(0, int(turn_dist)), max(0, int(total_dist)))
        return bytes(buf)

    @staticmethod
    def make_video_format_header(width: int = 1280, height: int = 640) -> bytes:
        buf = bytearray(69)
        tag = b"android"
        buf[1 : 1 + len(tag)] = tag
        struct.pack_into(">HH", buf, 65, width, height)
        return bytes(buf)


class KoveClusterServer:
    """Three-port TCP gateway communicating directly with the Kove 450RR TFT cluster."""

    def __init__(self, config: Optional[ClusterConfig] = None) -> None:
        self.config = config or ClusterConfig()
        self._running = False
        self._lock = threading.RLock()

        self._srv_ctrl: Optional[socket.socket] = None
        self._srv_hb: Optional[socket.socket] = None
        self._srv_vid: Optional[socket.socket] = None

        self._ctrl_client: Optional[socket.socket] = None
        self._ctrl_write_lock = threading.Lock()
        self._ctrl_connected_mono: float = 0.0
        self._ctrl_rx_packets: int = 0
        self._ctrl_rx_bytes: int = 0
        self._ctrl_rx_keepalive: bool = False
        self._hb_client: Optional[socket.socket] = None
        self._vid_client: Optional[socket.socket] = None

        self._queue_cond = threading.Condition()
        self._frame_queue: collections.deque[tuple[bytes, bool]] = collections.deque()
        self._awaiting_idr = True
        self._last_congestion_reset_s = 0.0

        self.total_frames_streamed = 0
        self.total_bytes_streamed = 0

        self._navi_lock = threading.Lock()
        self._navi_state: Optional[dict[str, Any]] = None
        self._last_navi_push_s = 0.0
        self._last_pushed_sig: Optional[tuple[int, str]] = None

        self.on_cluster_connected: Optional[Callable[[str], None]] = None
        self.on_cluster_disconnected: Optional[Callable[[], None]] = None
        self.on_video_active: Optional[Callable[[], None]] = None
        self.on_video_closed: Optional[Callable[[], None]] = None
        self.on_need_keyframe: Optional[Callable[[], None]] = None

        self._threads: list[threading.Thread] = []

    @property
    def control_port(self) -> int:
        if self._srv_ctrl is not None:
            try:
                return int(self._srv_ctrl.getsockname()[1])
            except OSError:
                pass
        return self.config.control_port

    @property
    def heartbeat_port(self) -> int:
        if self._srv_hb is not None:
            try:
                return int(self._srv_hb.getsockname()[1])
            except OSError:
                pass
        return self.config.heartbeat_port

    @property
    def video_port(self) -> int:
        if self._srv_vid is not None:
            try:
                return int(self._srv_vid.getsockname()[1])
            except OSError:
                pass
        return self.config.video_port

    def is_control_connected(self) -> bool:
        return self._ctrl_client is not None

    def control_connected_age_s(self) -> float:
        with self._lock:
            if self._ctrl_client is None or self._ctrl_connected_mono <= 0.0:
                return 0.0
            return max(0.0, time.monotonic() - self._ctrl_connected_mono)

    def has_ctrl_keepalive_ack(self) -> bool:
        with self._lock:
            return bool(self._ctrl_rx_keepalive)

    def is_heartbeat_connected(self) -> bool:
        return self._hb_client is not None

    def disconnect_control(self) -> None:
        """Close any stale 17818/15457 sockets so the cluster re-registers cleanly."""
        with self._lock:
            ctrl = self._ctrl_client
            self._ctrl_client = None
            hb = self._hb_client
            self._hb_client = None
        self._close_quietly(ctrl)
        self._close_quietly(hb)

    def is_video_active(self) -> bool:
        return self._vid_client is not None

    def is_any_cluster_active(self) -> bool:
        return self.is_control_connected() or self.is_video_active()

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True

            self._srv_ctrl = self._bind_server(self.config.control_port)
            self._srv_hb = self._bind_server(self.config.heartbeat_port)
            self._srv_vid = self._bind_server(self.config.video_port)

            for name, target in [
                ("KoveCtrlAccept", self._accept_ctrl_loop),
                ("KoveHbAccept", self._accept_hb_loop),
                ("KoveVidAccept", self._accept_vid_loop),
            ]:
                t = threading.Thread(target=target, name=name, daemon=True)
                t.start()
                self._threads.append(t)

            logger.info(
                "KoveClusterServer listening on %d (ctrl), %d (hb), %d (vid)",
                self.control_port,
                self.heartbeat_port,
                self.video_port,
            )

    def stop(self) -> None:
        with self._lock:
            self._running = False
            for srv in (self._srv_ctrl, self._srv_hb, self._srv_vid):
                self._close_quietly(srv)
            self._srv_ctrl = None
            self._srv_hb = None
            self._srv_vid = None

        self._close_video_client(notify=True)
        self._close_quietly(self._ctrl_client)
        self._ctrl_client = None
        self._close_quietly(self._hb_client)
        self._hb_client = None

        with self._queue_cond:
            self._frame_queue.clear()
            self._awaiting_idr = True
            self._queue_cond.notify_all()

    def reset_idr_gate(self) -> None:
        """Drop stale queued frames and arm the IDR gate without firing on_need_keyframe()."""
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
        """Queue an Annex-B H.264 Access Unit / NALU with pre-IDR gating and stall drop."""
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
                self._frame_queue.clear()
                self._frame_queue.append((data, True))
                self._queue_cond.notify_all()
                return

            if len(self._frame_queue) >= self.config.max_queued_frames:
                self._frame_queue.clear()
                self._awaiting_idr = True
                now = time.monotonic()
                if now - self._last_congestion_reset_s > self.config.congestion_idr_cooldown_s:
                    self._last_congestion_reset_s = now
                    need_idr = True
                logger.warning("Video queue congested (>= %d frames), syncing IDR", self.config.max_queued_frames)
            else:
                self._frame_queue.append((data, False))
                self._queue_cond.notify_all()

        if need_idr and self.on_need_keyframe:
            try:
                self.on_need_keyframe()
            except Exception:
                logger.exception("on_need_keyframe callback failed")

    def send_navi_ready_refresh(self) -> bool:
        """Reinforce NAVI ready state on TCP 17818 (e.g. right after 15456 closes) so long-press UP stays armed."""
        with self._lock:
            client = self._ctrl_client
        if client is None:
            return False
        try:
            with self._ctrl_write_lock:
                client.sendall(KoveProtocol.make_navi_start_packet())
            return True
        except OSError:
            return False

    def send_handshake_refresh(self) -> bool:
        """Re-send full 17818 identification + NAVI ready handshake when cluster ignores initial boot connect."""
        with self._lock:
            client = self._ctrl_client
        if client is None:
            return False
        try:
            with self._ctrl_write_lock:
                client.sendall(KoveProtocol.make_device_type_packet())
                client.sendall(KoveProtocol.make_link_info_packet("CarPlay-Bridge"))
                client.sendall(KoveProtocol.make_navi_start_packet())
                client.sendall(self._current_navi_info_packet())
            return True
        except OSError:
            return False

    def _current_navi_info_packet(self) -> bytes:
        with self._navi_lock:
            st = dict(self._navi_state) if self._navi_state is not None else None
        if st is None or not st.get("active"):
            return KoveProtocol.make_navi_info_packet()
        return KoveProtocol.make_navi_info_packet(
            turn_icon=int(st.get("turn_icon", 1)),
            next_road=str(st.get("next_road", "Apple CarPlay")),
            turn_dist=int(st.get("turn_dist", 0)),
            total_dist=int(st.get("total_dist", 0)),
            remain_time=int(st.get("remain_time", 0)),
        )

    def _push_ctrl_packet(self, pkt: bytes) -> bool:
        with self._lock:
            client = self._ctrl_client
        if client is None:
            return False
        try:
            with self._ctrl_write_lock:
                client.sendall(pkt)
            return True
        except OSError:
            return False

    def update_navi_info(
        self,
        *,
        turn_icon: int,
        next_road: str,
        turn_dist: int,
        total_dist: int = 0,
        remain_time: int = 0,
        active: bool = True,
        source: str = "carplay",
        push_now: bool = True,
    ) -> bool:
        """Update live 17818 `0x03 0x01` navigation packet and optionally push immediately."""
        if not active:
            self.clear_navi_info(push_now=push_now)
            return True
        clean_icon = max(0, min(int(turn_icon), 99))
        clean_road = str(next_road or "CarPlay 导航").strip()[:252]
        clean_turn_dist = max(0, int(turn_dist))
        clean_total_dist = max(0, int(total_dist))
        clean_remain_time = max(0, int(remain_time))
        sig = (clean_icon, clean_road)
        now = time.monotonic()
        should_push = False
        with self._navi_lock:
            self._navi_state = {
                "active": True,
                "source": str(source or "carplay"),
                "turn_icon": clean_icon,
                "turn_dist": clean_turn_dist,
                "total_dist": clean_total_dist,
                "remain_time": clean_remain_time,
                "next_road": clean_road,
            }
            if push_now and (
                source == "web_test"
                or self._last_pushed_sig != sig
                or (now - self._last_navi_push_s) >= 0.25
            ):
                should_push = True
                self._last_navi_push_s = now
                self._last_pushed_sig = sig
        if should_push:
            pkt = KoveProtocol.make_navi_info_packet(
                turn_icon=clean_icon,
                next_road=clean_road,
                turn_dist=clean_turn_dist,
                total_dist=clean_total_dist,
                remain_time=clean_remain_time,
            )
            return self._push_ctrl_packet(pkt)
        return self.is_control_connected()

    def clear_navi_info(self, push_now: bool = True) -> None:
        """Revert TCP 17818 `0x03 0x01` back to standby packet (keeps long-press UP armed)."""
        with self._navi_lock:
            was_active = self._navi_state is not None
            self._navi_state = None
            self._last_pushed_sig = None
            self._last_navi_push_s = time.monotonic()
        if was_active and push_now:
            self._push_ctrl_packet(KoveProtocol.make_navi_info_packet())

    def get_navi_status(self) -> dict[str, Any]:
        with self._navi_lock:
            st = dict(self._navi_state) if self._navi_state is not None else None
        with self._lock:
            rx_pkts = self._ctrl_rx_packets
            rx_bytes = self._ctrl_rx_bytes
            hb_ok = self._hb_client is not None
        if st is None:
            return {
                "active": False,
                "source": "standby",
                "turn_icon": 1,
                "turn_dist": 1000,
                "total_dist": 10000,
                "remain_time": 1800,
                "next_road": "Apple CarPlay",
                "cluster_control": self.is_control_connected(),
                "hb_connected": hb_ok,
                "ctrl_rx_packets": rx_pkts,
                "ctrl_rx_bytes": rx_bytes,
            }
        st["cluster_control"] = self.is_control_connected()
        st["hb_connected"] = hb_ok
        st["ctrl_rx_packets"] = rx_pkts
        st["ctrl_rx_bytes"] = rx_bytes
        return st

    @staticmethod
    def _tune_tcp_keepalive(
        sock: socket.socket,
        *,
        keepidle_s: int = 5,
        keepintvl_s: int = 2,
        keepcnt: int = 4,
        user_timeout_ms: int = 12000,
    ) -> None:
        """Enable TCP dead-peer detection tuned per channel (resilient on 17818/15457, prompt on 15456)."""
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

    def _bind_server(self, port: int) -> socket.socket:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.config.bind_host, port))
        srv.listen(4)
        return srv

    def _accept_ctrl_loop(self) -> None:
        srv = self._srv_ctrl
        while self._running and srv is not None:
            try:
                client, addr = srv.accept()
            except OSError:
                break
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xE0)  # WMM AC_VO: control jumps ahead of video
            except OSError:
                pass
            self._tune_tcp_keepalive(client, keepidle_s=10, keepintvl_s=3, keepcnt=5, user_timeout_ms=20000)
            with self._lock:
                prev = self._ctrl_client
                self._ctrl_client = client
                self._ctrl_connected_mono = time.monotonic()
                self._ctrl_rx_packets = 0
                self._ctrl_rx_bytes = 0
                self._ctrl_rx_keepalive = False
            if prev is not None and prev is not client:
                self._close_quietly(prev)
            logger.info(">>> Bike connected on control %d from %s", self.control_port, addr[0])
            # Send initial 17818 handshake BEFORE notifying listeners (so SIM_TRIGGER never beats handshake)
            handshake_sent = threading.Event()
            threading.Thread(
                target=self._handle_ctrl_client,
                args=(client, handshake_sent),
                name="KoveCtrlClient",
                daemon=True,
            ).start()
            handshake_sent.wait(0.5)
            if self.on_cluster_connected:
                try:
                    self.on_cluster_connected(addr[0])
                except Exception:
                    logger.exception("on_cluster_connected failed")

    def _handle_ctrl_client(
        self,
        client: socket.socket,
        handshake_sent: Optional[threading.Event] = None,
    ) -> None:
        stop_evt = threading.Event()

        def keepalive_loop() -> None:
            hb = KoveProtocol.make_keepalive_packet()
            navi_start = KoveProtocol.make_navi_start_packet()
            count = 0
            try:
                # Initial handshake just sent inside_naviinfo + 03 01; wait one interval before first keepalive tick
                while self._running and not stop_evt.is_set() and self._ctrl_client is client:
                    if stop_evt.wait(self.config.control_keepalive_interval_s):
                        break
                    if not (self._running and not stop_evt.is_set() and self._ctrl_client is client):
                        break
                    navi_info = self._current_navi_info_packet()
                    with self._lock:
                        rx_zero = (self._ctrl_rx_packets == 0)
                    need_id_refresh = rx_zero and (not self.is_video_active()) and (count % 3 == 0)
                    with self._ctrl_write_lock:
                        if need_id_refresh:
                            client.sendall(KoveProtocol.make_device_type_packet())
                            client.sendall(KoveProtocol.make_link_info_packet("CarPlay-Bridge"))
                        client.sendall(hb)
                        client.sendall(navi_info)
                        count += 1
                        if need_id_refresh or (count % 2 == 0):
                            client.sendall(navi_start)
            except OSError:
                self._close_quietly(client)

        try:
            get_tuc = b'{"msg_id":27,"func":"TUC","act":"GET"}'
            with self._ctrl_write_lock:
                client.sendall(KoveProtocol.wrap_frame(get_tuc))
                client.sendall(KoveProtocol.make_device_type_packet())
                client.sendall(KoveProtocol.make_link_info_packet("CarPlay-Bridge"))
                client.sendall(KoveProtocol.make_firmware_request_packet())
                client.sendall(KoveProtocol.make_navi_start_packet())
                client.sendall(self._current_navi_info_packet())
            if handshake_sent is not None:
                handshake_sent.set()

            ka = threading.Thread(target=keepalive_loop, name="KoveCtrlKeepalive", daemon=True)
            ka.start()

            while self._running and self._ctrl_client is client:
                data = client.recv(2048)
                if not data:
                    break
                with self._lock:
                    self._ctrl_rx_packets += 1
                    self._ctrl_rx_bytes += len(data)
                    if b"\x02\x01\x00\x00\x00\x00" in data:
                        self._ctrl_rx_keepalive = True
                    rx_num = self._ctrl_rx_packets
                text = data.decode("utf-8", errors="ignore")
                if rx_num <= 2:
                    preview = "".join(ch if 32 <= ord(ch) < 127 else "." for ch in text[:100])
                    logger.info(
                        "Cluster 17818 RX #%d (%dB): hex=%s text=%r",
                        rx_num,
                        len(data),
                        data[:24].hex(),
                        preview,
                    )
                if "NAVI" in text or "get_" in text or "status" in text:
                    with self._ctrl_write_lock:
                        client.sendall(KoveProtocol.make_navi_start_packet())
                        client.sendall(self._current_navi_info_packet())
        except OSError:
            pass
        finally:
            if handshake_sent is not None:
                handshake_sent.set()
            stop_evt.set()
            self._close_quietly(client)
            lost_active = False
            with self._lock:
                rx_pkts = self._ctrl_rx_packets
                rx_bytes = self._ctrl_rx_bytes
                if self._ctrl_client is client:
                    self._ctrl_client = None
                    self._ctrl_connected_mono = 0.0
                    lost_active = True
            if lost_active:
                logger.info(
                    "<<< Bike disconnected from control %d (rx_pkts=%d, rx_bytes=%d)",
                    self.control_port,
                    rx_pkts,
                    rx_bytes,
                )
            if lost_active and self.on_cluster_disconnected:
                try:
                    self.on_cluster_disconnected()
                except Exception:
                    logger.exception("on_cluster_disconnected failed")

    def _accept_hb_loop(self) -> None:
        srv = self._srv_hb
        while self._running and srv is not None:
            try:
                client, addr = srv.accept()
            except OSError:
                break
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xE0)  # WMM AC_VO: heartbeat never starved by video
            except OSError:
                pass
            self._tune_tcp_keepalive(client, keepidle_s=10, keepintvl_s=3, keepcnt=5, user_timeout_ms=20000)
            with self._lock:
                prev = self._hb_client
                self._hb_client = client
            if prev is not None and prev is not client:
                self._close_quietly(prev)
            logger.info(">>> Bike connected on heartbeat %d from %s", self.heartbeat_port, addr[0])
            threading.Thread(
                target=self._handle_hb_client,
                args=(client,),
                name="KoveHbClient",
                daemon=True,
            ).start()

    def _handle_hb_client(self, client: socket.socket) -> None:
        stop_evt = threading.Event()
        hb_pkt = bytes([0x02, 0x01, 0x00, 0x00, 0x00, 0x00])

        def drain_loop() -> None:
            try:
                while self._running and not stop_evt.is_set() and self._hb_client is client:
                    chunk = client.recv(128)
                    if not chunk:
                        break
            except OSError:
                pass
            finally:
                stop_evt.set()
                self._close_quietly(client)

        threading.Thread(target=drain_loop, name="KoveHbDrain", daemon=True).start()
        try:
            while self._running and not stop_evt.is_set() and self._hb_client is client:
                client.sendall(hb_pkt)
                if stop_evt.wait(self.config.heartbeat_interval_s):
                    break
        except OSError:
            pass
        finally:
            stop_evt.set()
            self._close_quietly(client)
            with self._lock:
                if self._hb_client is client:
                    self._hb_client = None

    def _accept_vid_loop(self) -> None:
        srv = self._srv_vid
        while self._running and srv is not None:
            try:
                client, addr = srv.accept()
            except OSError:
                break
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, self.config.video_sndbuf_bytes)
                client.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xA0)  # WMM AC_VI low-latency video
            except OSError:
                pass
            self._tune_tcp_keepalive(client, keepidle_s=5, keepintvl_s=2, keepcnt=4, user_timeout_ms=12000)
            logger.info(">>> Bike connected on video %d from %s", self.video_port, addr[0])
            threading.Thread(
                target=self._setup_video_client,
                args=(client,),
                name="KoveVidSetup",
                daemon=True,
            ).start()

    def _setup_video_client(self, client: socket.socket) -> None:
        self._close_video_client(notify=False)
        with self._lock:
            self._vid_client = client
        self.total_frames_streamed = 0
        self.total_bytes_streamed = 0

        with self._queue_cond:
            self._frame_queue.clear()
            self._awaiting_idr = True
            self._queue_cond.notify_all()

        try:
            client.settimeout(4.0)
            header = KoveProtocol.make_video_format_header(
                self.config.cluster_width, self.config.cluster_height
            )
            client.sendall(header)
            client.settimeout(None)
        except OSError as exc:
            logger.warning("Failed sending 69-byte video header: %s", exc)
            self._close_video_client(notify=False)
            return

        threading.Thread(
            target=self._video_reader_loop,
            args=(client,),
            name="KoveVidReader",
            daemon=True,
        ).start()
        threading.Thread(
            target=self._video_sender_loop,
            args=(client,),
            name="KoveVidSender",
            daemon=True,
        ).start()

        if self.on_video_active:
            try:
                self.on_video_active()
            except Exception:
                logger.exception("on_video_active failed")

    def _video_reader_loop(self, client: socket.socket) -> None:
        try:
            while self._running and self._vid_client is client:
                data = client.recv(128)
                if not data:
                    break
        except OSError:
            pass
        if self._vid_client is client:
            self._close_video_client(notify=True)

    def _video_sender_loop(self, client: socket.socket) -> None:
        first_idr_sent = False
        try:
            while self._running and self._vid_client is client:
                with self._queue_cond:
                    while not self._frame_queue and self._running and self._vid_client is client:
                        self._queue_cond.wait(timeout=0.2)
                    if not self._running or self._vid_client is not client:
                        break
                    if not self._frame_queue:
                        continue
                    data, is_key = self._frame_queue.popleft()

                if not first_idr_sent:
                    if not is_key:
                        continue
                    first_idr_sent = True
                    logger.info("Emitted first IDR keyframe (%d bytes) to cluster", len(data))

                client.sendall(data)
                self.total_frames_streamed += 1
                self.total_bytes_streamed += len(data)
        except OSError:
            if self._vid_client is client:
                self._close_video_client(notify=True)

    def _close_video_client(self, notify: bool) -> None:
        with self._lock:
            client = self._vid_client
            self._vid_client = None
        if client is not None:
            self._close_quietly(client)
        with self._queue_cond:
            self._frame_queue.clear()
            self._awaiting_idr = True
            self._queue_cond.notify_all()
        if client is not None and notify and self.on_video_closed:
            try:
                self.on_video_closed()
            except Exception:
                logger.exception("on_video_closed failed")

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
