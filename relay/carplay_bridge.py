"""Local IPC bridge for the Wireless CarPlay (AirPlay + iAP2 + MFi) engine on Linux.

Allows a dedicated Linux CarPlay worker (such as our pure-JVM shared AirPlay/iAP2 core
or a native C++ CarPlay daemon running alongside on Radxa Zero 3W) to:
1. Push raw 1280x560 Annex-B H.264 frames into `127.0.0.1:15556`, automatically transcoded
   via RKMPP/RGA onto the 450RR 1280x640 cluster;
2. Receive newline-delimited JSON handlebar knob/Siri/cluster-state commands on `127.0.0.1:15557`.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
from typing import Callable, Dict, Optional

from .config import CarPlayBridgeConfig
from .gpio_controller import KeyEventAction

logger = logging.getLogger("siqi.carplay_bridge")

ACTION_TO_CARPLAY_COMMAND: Dict[KeyEventAction, dict] = {
    KeyEventAction.UP: {"cmd": "knob_wheel", "delta": -1},
    KeyEventAction.DOWN: {"cmd": "knob_wheel", "delta": 1},
    KeyEventAction.LEFT: {"cmd": "knob_left"},
    KeyEventAction.RIGHT: {"cmd": "knob_right"},
    KeyEventAction.OK_SHORT: {"cmd": "knob_select"},
    KeyEventAction.BACK_SHORT: {"cmd": "knob_back"},
    KeyEventAction.SIRI: {"cmd": "request_siri"},
    KeyEventAction.HOME: {"cmd": "knob_home"},
    KeyEventAction.PREV_TRACK: {"cmd": "media_prev"},
    KeyEventAction.NEXT_TRACK: {"cmd": "media_next"},
}


class CarPlayBridge:
    """Bi-directional local TCP IPC bridge for Wireless CarPlay integration."""

    def __init__(
        self,
        config: Optional[CarPlayBridgeConfig] = None,
        on_video_h264: Optional[Callable[[bytes], None]] = None,
    ) -> None:
        self.config = config or CarPlayBridgeConfig()
        self.on_video_h264 = on_video_h264
        self._running = False
        self._lock = threading.RLock()

        self._srv_vid: Optional[socket.socket] = None
        self._srv_ctrl: Optional[socket.socket] = None
        self._vid_client: Optional[socket.socket] = None
        self._ctrl_clients: list[socket.socket] = []

    @property
    def video_port(self) -> int:
        return int(self._srv_vid.getsockname()[1]) if self._srv_vid else self.config.video_ingest_port

    @property
    def control_port(self) -> int:
        return int(self._srv_ctrl.getsockname()[1]) if self._srv_ctrl else self.config.control_port

    def is_video_connected(self) -> bool:
        return self._vid_client is not None

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._srv_vid = self._bind(self.config.video_ingest_port)
            self._srv_ctrl = self._bind(self.config.control_port)
            threading.Thread(target=self._accept_vid, name="CarPlayVidIn", daemon=True).start()
            threading.Thread(target=self._accept_ctrl, name="CarPlayCtrl", daemon=True).start()
            logger.info(
                "CarPlayBridge listening on 127.0.0.1:%d (video) / %d (ctrl)",
                self.video_port,
                self.control_port,
            )

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._close_quietly(self._srv_vid)
            self._close_quietly(self._srv_ctrl)
            self._close_quietly(self._vid_client)
            self._srv_vid = self._srv_ctrl = self._vid_client = None
            for c in list(self._ctrl_clients):
                self._close_quietly(c)
            self._ctrl_clients.clear()

    def send_key_action(self, action: KeyEventAction) -> bool:
        payload = ACTION_TO_CARPLAY_COMMAND.get(action)
        if not payload:
            return False
        return self.broadcast_json(payload)

    def notify_cluster_state(self, active: bool) -> bool:
        return self.broadcast_json(
            {
                "cmd": "cluster_state",
                "active": bool(active),
                "canvas_width": 1280,
                "canvas_height": 560,
                "corner_masks": True,
                "disable_safe_area": True,
                "headset_audio_default": True,
            }
        )

    def broadcast_json(self, obj: dict) -> bool:
        line = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        delivered = False
        with self._lock:
            alive: list[socket.socket] = []
            for client in self._ctrl_clients:
                try:
                    client.sendall(line)
                    alive.append(client)
                    delivered = True
                except OSError:
                    self._close_quietly(client)
            self._ctrl_clients = alive
        return delivered

    def _bind(self, port: int) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.config.bind_host, port))
        s.listen(4)
        return s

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
            with self._lock:
                prev = self._vid_client
                self._vid_client = client
            if prev is not None and prev is not client:
                self._close_quietly(prev)
            threading.Thread(target=self._handle_vid, args=(client,), daemon=True).start()

    def _handle_vid(self, client: socket.socket) -> None:
        try:
            while self._running and self._vid_client is client:
                chunk = client.recv(65536)
                if not chunk:
                    break
                if self.on_video_h264:
                    self.on_video_h264(chunk)
        except OSError:
            pass
        finally:
            self._close_quietly(client)
            with self._lock:
                if self._vid_client is client:
                    self._vid_client = None

    def _accept_ctrl(self) -> None:
        srv = self._srv_ctrl
        while self._running and srv is not None:
            try:
                client, _ = srv.accept()
            except OSError:
                break
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            with self._lock:
                self._ctrl_clients.append(client)
            threading.Thread(target=self._handle_ctrl, args=(client,), daemon=True).start()

    def _handle_ctrl(self, client: socket.socket) -> None:
        try:
            while self._running:
                data = client.recv(1024)
                if not data:
                    break
        except OSError:
            pass
        finally:
            self._close_quietly(client)
            with self._lock:
                if client in self._ctrl_clients:
                    self._ctrl_clients.remove(client)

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
