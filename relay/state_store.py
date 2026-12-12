"""Thread-safe persistent JSON configuration store for 摩投盒子."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from .cluster_ble_navi import VALID_BLE_NAVI_PROTOS, sanitize_cluster_ble_mac
from .persist import atomic_write_text, sync_file_to_overlay_lower

logger = logging.getLogger("siqi.state")

VALID_ACTIVE_MODES = ("auto", "carplay", "carlife")
VALID_CLUSTER_PROTOCOLS = ("thinkerride", "easyconn", "yunmo", "erya")
VALID_NIGHT_MODES = ("auto", "night", "day")
VALID_VIDEO_MODES = ("transcode", "passthrough")


def parse_hhmm_minutes(val: Any, default_mins: int) -> int:
    """Parse 'HH:MM' into minutes since midnight (0..1439), or default_mins on invalid input."""
    if not isinstance(val, str):
        return default_mins
    parts = val.strip().split(":")
    if len(parts) != 2:
        return default_mins
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return default_mins
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    return default_mins


def sanitize_hhmm(val: Any, default: str) -> str:
    """Validate and normalize a clock string into 'HH:MM'."""
    default_mins = parse_hhmm_minutes(default, 18 * 60 + 30)
    mins = parse_hhmm_minutes(val, default_mins)
    return f"{mins // 60:02d}:{mins % 60:02d}"


def resolve_night_mode(
    mode: str,
    now_struct: Optional[time.struct_time] = None,
    *,
    night_start: str = "18:30",
    night_end: str = "06:30",
    utc_epoch: Optional[float] = None,
    tz_offset_min: Optional[int] = None,
    clock_synced: bool = True,
) -> bool:
    """Resolve user night_mode preference into CarPlay setNightMode boolean.

    When `mode == "auto"` and the offline zero-RTC box has not synced real wall-clock time yet
    (`clock_synced=False`), default safely to daytime (`False`) instead of trusting a stale
    fake-hwclock timestamp (e.g. frozen at 22:50).
    """
    if mode == "night":
        return True
    if mode == "day":
        return False
    if not clock_synced and now_struct is None:
        return False
    if now_struct is not None:
        t = now_struct
    elif tz_offset_min is not None:
        base_epoch = float(utc_epoch) if utc_epoch is not None else time.time()
        t = time.gmtime(base_epoch + int(tz_offset_min) * 60)
    elif utc_epoch is not None:
        t = time.localtime(float(utc_epoch))
    else:
        t = time.localtime()
    mins = t.tm_hour * 60 + t.tm_min
    start_m = parse_hhmm_minutes(night_start, 18 * 60 + 30)
    end_m = parse_hhmm_minutes(night_end, 6 * 60 + 30)
    if start_m == end_m:
        return False
    if start_m > end_m:
        # Overnight range (default 18:30 -> 06:30 local time)
        return mins >= start_m or mins < end_m
    # Same-day range (e.g. 08:00 -> 17:00)
    return start_m <= mins < end_m


@dataclass
class RelayState:
    """Persistent user preferences, device identity, and learned phone connection state."""

    active_mode: str = "auto"
    last_connected_mode: Optional[str] = None
    has_paired_phone: bool = False
    auto_fullscreen_enabled: bool = True
    headset_audio_default: bool = True
    night_mode: str = "auto"
    night_start: str = "18:30"
    night_end: str = "06:30"
    tz_offset_min: int = 480
    video_mode: str = "transcode"
    bike_profile: str = "kove_450rr"
    cluster_protocol: str = "thinkerride"
    box_name: str = "KOVE"
    wifi_password: str = "12345678"
    viewport_top: int = 78
    viewport_height: int = 484
    sim_trigger_duration_ms: int = 1500
    cluster_ble_navi_enabled: bool = True
    cluster_ble_mac: str = ""
    cluster_ble_proto: str = "auto"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RelayState":
        defaults = cls()
        mode = raw.get("active_mode", defaults.active_mode)
        if mode not in VALID_ACTIVE_MODES:
            mode = defaults.active_mode
        last_mode = raw.get("last_connected_mode", defaults.last_connected_mode)
        if last_mode not in (None, "carplay", "carlife"):
            last_mode = None
        proto = str(raw.get("cluster_protocol", defaults.cluster_protocol))
        if proto not in VALID_CLUSTER_PROTOCOLS:
            proto = defaults.cluster_protocol
        night_mode = str(raw.get("night_mode", defaults.night_mode))
        if night_mode not in VALID_NIGHT_MODES:
            night_mode = defaults.night_mode
        night_start = sanitize_hhmm(raw.get("night_start"), defaults.night_start)
        night_end = sanitize_hhmm(raw.get("night_end"), defaults.night_end)
        try:
            tz_offset = int(raw.get("tz_offset_min", defaults.tz_offset_min))
        except (TypeError, ValueError):
            tz_offset = defaults.tz_offset_min
        tz_offset = max(-720, min(tz_offset, 840))
        video_mode = str(raw.get("video_mode", defaults.video_mode))
        if video_mode not in VALID_VIDEO_MODES:
            video_mode = defaults.video_mode
        box_name = str(raw.get("box_name", defaults.box_name)).strip()
        if not box_name or len(box_name.encode("utf-8")) > 24:
            box_name = defaults.box_name
        wifi_pwd = str(raw.get("wifi_password", defaults.wifi_password)).strip()
        if not (8 <= len(wifi_pwd.encode("utf-8")) <= 63):
            wifi_pwd = defaults.wifi_password
        top = int(raw.get("viewport_top", defaults.viewport_top))
        height = int(raw.get("viewport_height", defaults.viewport_height))
        top = max(0, min(top, 240))
        height = max(240, min(height, 640 - top))
        dur = int(raw.get("sim_trigger_duration_ms", defaults.sim_trigger_duration_ms))
        dur = max(200, min(dur, 4000))
        ble_mac = sanitize_cluster_ble_mac(raw.get("cluster_ble_mac", defaults.cluster_ble_mac))
        ble_proto = str(raw.get("cluster_ble_proto", defaults.cluster_ble_proto)).strip().lower()
        if ble_proto not in VALID_BLE_NAVI_PROTOS:
            ble_proto = defaults.cluster_ble_proto
        return cls(
            active_mode=mode,
            last_connected_mode=last_mode,
            has_paired_phone=bool(raw.get("has_paired_phone", defaults.has_paired_phone)),
            auto_fullscreen_enabled=bool(
                raw.get("auto_fullscreen_enabled", defaults.auto_fullscreen_enabled)
            ),
            headset_audio_default=bool(
                raw.get("headset_audio_default", defaults.headset_audio_default)
            ),
            night_mode=night_mode,
            night_start=night_start,
            night_end=night_end,
            tz_offset_min=tz_offset,
            video_mode=video_mode,
            bike_profile=str(raw.get("bike_profile", defaults.bike_profile)),
            cluster_protocol=proto,
            box_name=box_name,
            wifi_password=wifi_pwd,
            viewport_top=top,
            viewport_height=height,
            sim_trigger_duration_ms=dur,
            cluster_ble_navi_enabled=bool(
                raw.get("cluster_ble_navi_enabled", defaults.cluster_ble_navi_enabled)
            ),
            cluster_ble_mac=ble_mac,
            cluster_ble_proto=ble_proto,
        )


class StateStore:
    """Thread-safe JSON store with automatic OverlayFS lower-layer persistence."""

    def __init__(self, path: Optional[str] = "/var/lib/siqi/state.json") -> None:
        self.path = path
        self._lock = threading.RLock()
        self._sync_pending = False
        self._sync_lock = threading.Lock()
        self._state = self._load_initial()

    def _load_initial(self) -> RelayState:
        if not self.path:
            return RelayState()
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return RelayState.from_dict(data)
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning("Failed reading state file %s: %s", self.path, exc)
        return RelayState()

    def snapshot(self) -> RelayState:
        with self._lock:
            return RelayState.from_dict(asdict(self._state))

    def update(self, **changes: Any) -> RelayState:
        with self._lock:
            merged = asdict(self._state)
            merged.update(changes)
            self._state = RelayState.from_dict(merged)
            self._persist_locked()
            return RelayState.from_dict(asdict(self._state))

    def record_phone_connected(self, mode: str) -> RelayState:
        clean_mode = mode if mode in ("carplay", "carlife") else None
        return self.update(has_paired_phone=True, last_connected_mode=clean_mode)

    def forget_phone(self) -> RelayState:
        return self.update(has_paired_phone=False, last_connected_mode=None)

    def _schedule_overlay_sync(self) -> None:
        """Persist state.json to /data or OverlayFS lower asynchronously (never stalls UI keys!)."""
        path = self.path
        if not path:
            return
        with self._sync_lock:
            if self._sync_pending:
                return
            self._sync_pending = True

        def _worker() -> None:
            try:
                while True:
                    with self._sync_lock:
                        self._sync_pending = False
                    sync_file_to_overlay_lower(path)
                    with self._sync_lock:
                        if not self._sync_pending:
                            return
            except Exception:
                with self._sync_lock:
                    self._sync_pending = False

        threading.Thread(target=_worker, name="StateOverlaySync", daemon=True).start()

    def _persist_locked(self) -> None:
        if not self.path:
            return
        try:
            payload = json.dumps(asdict(self._state), indent=2, ensure_ascii=False)
            atomic_write_text(Path(self.path), payload)
            self._schedule_overlay_sync()
        except OSError as exc:
            logger.warning("StateStore running in memory only (%s): %s", self.path, exc)
