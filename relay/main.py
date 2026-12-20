"""Main orchestrator and hardware bench-test CLI for the Radxa Zero 3W SiQi relay."""

from __future__ import annotations

import argparse
import calendar
import glob
import logging
import os
from dataclasses import replace
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Optional

from .carlife_receiver import CarLifeReceiver
from .carplay_bridge import CarPlayBridge
from .carplay_engine import WirelessCarPlayEngine
from .cluster_ble_navi import (
    KoveBleNaviClient,
    VALID_BLE_NAVI_PROTOS,
    sanitize_cluster_ble_mac,
)
from .config import BIKE_PROFILES, GpioConfig, RelayConfig, get_bike_profile
from .gpio_controller import (
    GpioHandlebarController,
    KeyEventAction,
    MockGpioBackend,
    SystemState,
)
from .hotspot_manager import HotspotManager
from .kove_cluster import KoveClusterServer
from .easyconn_ble import EasyConnBleProvisioner
from .easyconn_cluster import EasyConnClusterServer
from .launcher_ui import ClusterLauncherUI
from .ota_manager import OtaManager
from .route_guidance import RouteGuidanceSnapshot
from .state_store import RelayState, StateStore, resolve_night_mode
from .video_pipeline import RkMppVideoPipeline
from .web_portal import WebPortalServer
from .wifi_manager import BikeWifiManager

logger = logging.getLogger("siqi.main")


class SiQiZero3WDaemon:
    """Coordinates Cluster 17818/15457/15456 + GPIO FSM + Launcher UI + Web Portal + CarPlay/CarLife."""

    def __init__(self, config: Optional[RelayConfig] = None) -> None:
        self.config = config or RelayConfig()
        self.state_store = StateStore(self.config.state_file)
        saved_state = self.state_store.snapshot()
        self._cluster_protocol: str = saved_state.cluster_protocol
        self._cluster_override: Any = None
        self.thinkerride_cluster = KoveClusterServer(self.config.cluster)
        self.easyconn_cluster = EasyConnClusterServer(self.config.cluster)
        self._started = False
        backend = MockGpioBackend() if self.config.use_mock_gpio else None
        self.gpio = GpioHandlebarController(self.config.gpio, backend=backend)
        self.video = RkMppVideoPipeline(
            self.config.cluster,
            on_encoded_frame=lambda frame, is_key: self.cluster.enqueue_h264_frame(frame, is_key),
            backend_mode=self.config.video_backend,
        )
        self.carlife = CarLifeReceiver(
            self.config.carlife,
            on_video_h264=self._on_carlife_video_chunk,
            on_session_changed=self._on_carlife_session_changed,
            on_car_ui_requested=self._on_carlife_ui_requested,
            should_probe_peers=self._should_probe_carlife_peers,
        )
        self.carplay = CarPlayBridge(
            self.config.carplay,
            on_video_h264=lambda chunk: self._on_carplay_video_chunk(chunk, complete_au=False),
        )
        self.video.update_viewport(saved_state.viewport_top, saved_state.viewport_height)
        effective_cp_cfg = replace(
            self.config.carplay_engine,
            accessory_name=saved_state.box_name,
            wifi_ssid=saved_state.box_name,
            wifi_password=saved_state.wifi_password,
        )
        self.carplay_engine = WirelessCarPlayEngine(
            effective_cp_cfg,
            on_video_h264=lambda chunk: self._on_carplay_video_chunk(chunk, complete_au=True),
            on_session_changed=self._on_carplay_session_changed,
            on_car_ui_requested=self._on_car_ui_requested,
            on_control_connected=self._on_carplay_control_connected,
            on_device_id_resolved=self.carlife.set_bt_mac,
            is_carlife_connected=self.carlife.is_connected,
            on_hfp_connected=self._on_bt_hfp_connected,
            on_fallback_widened=self._on_bt_fallback_widened,
            on_wall_clock_synced=self._on_wall_clock_synced,
            on_local_time_synced=self._on_local_time_synced,
            on_route_guidance=self._on_carplay_route_guidance,
            on_bt_handoff_done=self._sync_cluster_ble_gate,
            on_bt_reclaim=self._reclaim_bt_from_cluster_ble,
        )
        self.carplay_engine.set_cluster_ble_mac(saved_state.cluster_ble_mac)
        self.carlife.set_bt_mac(self.carplay_engine.device_id)
        self.video.on_need_input_keyframe = self.carplay_engine.request_keyframe_burst
        self._clock_synced = bool(
            sys.platform == "linux" and os.path.exists("/run/systemd/timesync/synchronized")
        )
        self._clock_source = "ntp" if self._clock_synced else "unsynced"
        self._clock_offset_s = 0.0
        self.cluster_ble_navi = KoveBleNaviClient(
            adapter_name=effective_cp_cfg.bluetooth_adapter,
            enabled=saved_state.cluster_ble_navi_enabled,
            saved_mac=saved_state.cluster_ble_mac,
            proto_mode=saved_state.cluster_ble_proto,
            box_name=saved_state.box_name,
            is_clock_synced=lambda: self._clock_synced,
            on_device_learned=self._on_cluster_ble_learned,
            on_bt_bonded=self.carplay_engine.persist_bluetooth_storage,
        )
        self._last_wifi_check_s = 0.0
        self._last_wifi_ssid = ""
        self.easyconn_ble = EasyConnBleProvisioner(
            adapter_name=effective_cp_cfg.bluetooth_adapter,
            enabled=(self._cluster_protocol == "easyconn"),
            is_cluster_streaming=self.easyconn_cluster.is_video_active,
            is_wifi_connected_to=self._is_wlan_bike_connected_to,
            on_dash_wifi_credentials=self._on_easyconn_wifi_credentials,
            on_dash_ip_discovered=self.easyconn_cluster.hint_dash_ip,
        )
        self._boot_mono_s = time.monotonic()
        self._first_phone_connect_s: Optional[float] = None
        self._last_switch_mono_s: Optional[float] = None
        self._last_switch_target: Optional[str] = None
        self._last_reconnect_s: Optional[float] = None
        self._reconnect_history: list[dict[str, Any]] = []
        self._last_pushed_night: Optional[bool] = None
        self._boot_fallback_widened = False
        self._sync_night_mode(saved_state.night_mode)
        self._sync_video_mode(saved_state)
        self._sync_phone_mode_gates(saved_state)
        # Pure manual mode: search & reconnect paired phones strictly matching the active mode (CarPlay or CarLife)
        self.carplay_engine.set_bt_reconnect_mode(
            self._desired_bt_reconnect_mode(saved_state),
            allow_fallback=False,
        )
        self.launcher = ClusterLauncherUI(
            self.state_store,
            self.config.cluster,
            on_state_updated=self._on_launcher_state_updated,
            on_forget_phone=self.carplay_engine.clear_paired_controllers,
            on_confirm_switch=self._on_confirm_phone_switch,
            icon_path=effective_cp_cfg.oem_icon_path,
            wifi_ssid=effective_cp_cfg.wifi_ssid,
            wifi_password=effective_cp_cfg.wifi_password,
        )
        self.wifi_manager = BikeWifiManager(
            ignore_ssids=(effective_cp_cfg.wifi_ssid,),
        )
        self.hotspot_manager = HotspotManager(self.state_store)
        self.ota_manager = OtaManager()
        self.web_portal = WebPortalServer(
            self.config.web_portal,
            self.state_store,
            get_runtime_status=self.get_runtime_status,
            on_config_updated=self._on_launcher_state_updated,
            on_test_trigger=lambda: self.gpio.trigger_auto_fullscreen(
                self.state_store.snapshot().sim_trigger_duration_ms, force=True
            ),
            on_forget_phone=self.carplay_engine.clear_paired_controllers,
            on_launcher_preview=self._render_launcher_preview_png,
            on_launcher_key=self._handle_web_launcher_key,
            get_paired_devices=self._get_paired_devices,
            on_switch_phone=self._handle_web_switch_phone,
            on_remove_paired_device=self._handle_web_remove_paired_device,
            on_sync_time=self._handle_web_sync_time,
            on_navi_test=self._handle_web_navi_test,
            wifi_manager=self.wifi_manager,
            hotspot_manager=self.hotspot_manager,
            ota_manager=self.ota_manager,
        )
        self._carplay_session_noted = False
        self._navi_test_override = False
        self._last_rg_log_sig: Optional[tuple[bool, int, str]] = None
        self._last_rg_log_s = 0.0
        self._launcher_overlay_active = False
        self._active_phone_source: Optional[str] = None  # "carplay" | "carlife" | None
        self._last_carplay_action: Optional[KeyEventAction] = None
        self._last_carplay_action_s = 0.0
        self._last_ignored_request_ui_s = 0.0
        self._carplay_wakeup_gen = 0
        self._cluster_ever_connected = False
        self._cluster_lost_since_s: Optional[float] = None
        self._last_bike_wifi_heal_s = 0.0
        self._bike_wifi_heal_attempts = 0
        self._bike_wifi_heal_inflight = False
        self._fullscreen_trigger_mono: Optional[float] = None
        self._fullscreen_retry_count = 0
        self._fullscreen_delay_timer: Optional[threading.Timer] = None
        self._cluster_video_ever_active = False
        self._boot_ctrl_recycled = False
        self._post_recycle_trigger_pending = False
        self._stop_evt = threading.Event()
        self._launcher_render_evt = threading.Event()
        self._launcher_force_render = False
        self._launcher_thread: Optional[threading.Thread] = None
        self._prewarm_thread: Optional[threading.Thread] = None
        self._last_key_latency_ms: Optional[float] = None
        self.video.set_cluster_active(False)
        self._sync_gpio_mode()
        self._wire_callbacks()

    @property
    def cluster(self) -> Any:
        if self._cluster_override is not None:
            return self._cluster_override
        return self.easyconn_cluster if self._cluster_protocol == "easyconn" else self.thinkerride_cluster

    @cluster.setter
    def cluster(self, value: Any) -> None:
        self._cluster_override = value

    def _wire_callbacks(self) -> None:
        for srv in (self.thinkerride_cluster, self.easyconn_cluster):
            srv.on_cluster_connected = self._on_cluster_control_connected
            srv.on_cluster_disconnected = self._on_cluster_control_disconnected
            srv.on_video_active = self._on_cluster_video_active
            srv.on_video_closed = self._on_cluster_video_closed
            srv.on_need_keyframe = self._on_cluster_need_keyframe
        self.gpio.on_action = self._on_handlebar_action
        self.gpio.on_state_changed = self._on_fsm_state_changed

    def _is_carplay_active(self) -> bool:
        return self.carplay_engine.is_video_connected() or self.carplay.is_video_connected()

    def _is_carplay_resumable(self) -> bool:
        return self._is_carplay_active() or self.carplay_engine.has_active_session()

    def _effective_manual_mode(self, state: RelayState) -> Optional[str]:
        """Resolve manual mode ('carplay' | 'carlife'), or None only on a brand-new unpaired 'auto' box."""
        if state.active_mode in ("carplay", "carlife"):
            return state.active_mode
        if state.has_paired_phone and state.last_connected_mode in ("carplay", "carlife"):
            return state.last_connected_mode
        return None

    def _should_probe_carlife_peers(self) -> bool:
        """Probe wlan_phone peers for wireless CarLife only in CarLife mode (or brand-new unpaired box)."""
        if self._boot_fallback_widened:
            return not self._is_carplay_active()
        eff = self._effective_manual_mode(self.state_store.snapshot())
        if eff == "carplay":
            return False
        if eff == "carlife":
            return True
        return not self._is_carplay_active()

    def _sync_phone_mode_gates(self, state: RelayState) -> None:
        """Prevent the unselected phone OS from fighting back in strict manual switching mode."""
        if self._boot_fallback_widened:
            self.carplay_engine.set_accept_connections(True)
            self.carlife.set_accept_connections(True)
            return
        eff = self._effective_manual_mode(state)
        if eff == "carplay":
            self.carplay_engine.set_accept_connections(True)
            self.carlife.set_accept_connections(False)
        elif eff == "carlife":
            self.carplay_engine.set_accept_connections(False)
            self.carlife.set_accept_connections(True)
        else:
            self.carplay_engine.set_accept_connections(True)
            self.carlife.set_accept_connections(True)

    def _on_bt_fallback_widened(self) -> None:
        """Boot timeout fallback: preferred phone absent after 12s -> accept & probe BOTH CarPlay & CarLife!"""
        self._boot_fallback_widened = True
        self.carplay_engine.set_accept_connections(True)
        self.carlife.set_accept_connections(True)
        self.carlife.trigger_discovery_now()
        logger.info("Boot auto-fallback active -> opened BOTH CarPlay & CarLife gates for alternate paired phone")

    @staticmethod
    def _desired_bt_reconnect_mode(state: RelayState) -> str:
        """Reconnect last-used phone type on power-on (Android HFP-AG if last session was CarLife, else iPhone iAP2)."""
        if state.active_mode == "carlife":
            return "carlife"
        if state.active_mode == "carplay":
            return "carplay"
        return "carlife" if state.last_connected_mode == "carlife" else "carplay"

    def _on_bt_hfp_connected(self, device_path: str) -> None:
        logger.info("Android HFP-HF connected (%s) -> waking fast wireless CarLife discovery", device_path)
        self.carlife.trigger_discovery_now()

    def get_runtime_status(self) -> dict[str, Any]:
        phone_channel = self._resolved_active_phone_channel()
        if phone_channel is None and self._is_carplay_resumable():
            phone_channel = "carplay"
        return {
            "cluster_control": self.cluster.is_control_connected(),
            "cluster_video": self.cluster.is_video_active(),
            "fsm_state": self.gpio.state.value,
            "photomos_level": self.gpio.photomos_level,
            "sim_trigger_active": self.gpio.sim_trigger_active,
            "manual_exit_locked": self.gpio.manual_exit_locked,
            "phone_channel": phone_channel,
            "launcher_overlay_active": self._launcher_overlay_active,
            "night_mode_active": bool(self._last_pushed_night),
            "ext_ant_enabled": (sys.platform == "linux" and os.path.exists("/proc/device-tree/board-antenna")),
            "box_time": self._box_local_time_str(),
            "clock_synced": self._clock_synced,
            "clock_source": self._clock_source,
            "reconnect_metrics": self.get_reconnect_metrics(),
            "last_key_latency_ms": self._last_key_latency_ms,
            "cluster_navi": self.cluster.get_navi_status(),
            "cluster_ble_navi": self.cluster_ble_navi.get_status(),
            "easyconn_ble": self.easyconn_ble.get_status(),
            "carplay_engine": self.carplay_engine.get_status(),
            "carlife": self.carlife.get_status(),
            "video_pipeline": self.video.get_stats(),
        }

    def _sync_gpio_mode(self) -> None:
        """Keep OK zero-wait in all modes (press-instant in Launcher; release-instant in CarPlay)."""
        self.gpio.set_ok_double_click_enabled(False)
        self.gpio.set_launcher_mode(not self._is_phone_view_active())

    def _sync_video_mode(self, state: RelayState) -> None:
        """Sync transcode vs zero-CPU H.264 passthrough across pipeline, CarPlay /info, and CarLife canvas."""
        # Align CarLife encoder height to cluster viewport (16px multiple: 484 -> 480 for 1:1 zero-squish wide UI!)
        carlife_h = max(240, (state.viewport_height // 16) * 16)
        self.carlife.update_display_size(self.config.cluster.cluster_width, carlife_h)
        is_pt = state.video_mode == "passthrough"
        self.video.set_passthrough_mode(is_pt)
        if is_pt:
            bottom = max(0, self.config.cluster.cluster_height - state.viewport_top - state.viewport_height)
            self.carplay_engine.update_display_config(
                width=self.config.cluster.cluster_width,
                height=self.config.cluster.cluster_height,
                safe_area_top=state.viewport_top,
                safe_area_bottom=bottom,
                corner_masks=(state.viewport_top == 0 and bottom == 0),
            )
        else:
            self.carplay_engine.update_display_config(
                width=self.config.cluster.source_width,
                height=self.config.cluster.source_height,
                safe_area_top=0,
                safe_area_bottom=0,
                corner_masks=True,
            )

    @staticmethod
    def _apply_runtime_low_latency_tuning() -> None:
        """Best-effort runtime tuning (applied even after OTA without touching /etc):
        - Disable Wi-Fi power_save on wlan_bike/wlan_phone to eliminate DTIM beacon lag
        - Allow full 1.8GHz schedutil burst & keep LPDDR4 DMC out of powersave for libx264/Pillow
        """
        if sys.platform != "linux":
            return
        iw = shutil.which("iw")
        if iw:
            for iface in ("wlan_bike", "wlan_phone"):
                for iw_args in (
                    ["set", "txpower", "auto"],
                    ["set", "power_save", "off"],
                ):
                    try:
                        subprocess.run(
                            [iw, "dev", iface, *iw_args],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=1.5,
                            check=False,
                        )
                    except Exception:
                        pass
        for max_path in glob.glob("/sys/devices/system/cpu/cpufreq/policy*/scaling_max_freq"):
            try:
                with open(max_path, "w", encoding="utf-8") as fh:
                    fh.write("1800000\n")
            except OSError:
                pass
        for dmc_dir in glob.glob("/sys/class/devfreq/*dmc*"):
            gov_path = f"{dmc_dir}/governor"
            avail_path = f"{dmc_dir}/available_governors"
            try:
                with open(avail_path, "r", encoding="utf-8") as fh:
                    avail = fh.read().split()
                for pref in ("dmc_ondemand", "simple_ondemand", "performance"):
                    if pref in avail:
                        with open(gov_path, "w", encoding="utf-8") as gfh:
                            gfh.write(pref + "\n")
                        break
            except OSError:
                pass

        # Keep external MT7601U USB Wi-Fi dongle (148f:7601) out of USB autosuspend at runtime too
        for vid_path in glob.glob("/sys/bus/usb/devices/*/idVendor"):
            try:
                dev_dir = vid_path.rsplit("/", 1)[0]
                with open(vid_path, "r", encoding="utf-8") as fh:
                    vid = fh.read().strip().lower()
                with open(f"{dev_dir}/idProduct", "r", encoding="utf-8") as fh:
                    pid = fh.read().strip().lower()
                if f"{vid}:{pid}" == "148f:7601":
                    with open(f"{dev_dir}/power/control", "w", encoding="utf-8") as fh:
                        fh.write("on\n")
            except OSError:
                pass

    def _is_phone_ready(self) -> bool:
        return (
            self.carlife.is_connected()
            or self._is_carplay_active()
            or self.carplay_engine.is_control_connected()
        )

    def _on_cluster_control_connected(self, _ip: str) -> None:
        self._cluster_ever_connected = True
        self._cluster_lost_since_s = None
        self._bike_wifi_heal_attempts = 0
        threading.Thread(
            target=self._apply_runtime_low_latency_tuning,
            name="WifiPowerSaveOff",
            daemon=True,
        ).start()
        if self._post_recycle_trigger_pending:
            self._post_recycle_trigger_pending = False

            def _delayed_recycle_trigger() -> None:
                if self._stop_evt.wait(1.3):
                    return
                st = self.state_store.snapshot()
                if (
                    st.auto_fullscreen_enabled
                    and self.cluster.is_control_connected()
                    and (not self.cluster.is_video_active())
                    and (not self.gpio.manual_exit_locked)
                ):
                    ok = bool(self.gpio.trigger_auto_fullscreen(st.sim_trigger_duration_ms, force=True))
                    if ok:
                        self._fullscreen_trigger_mono = time.monotonic()
                        self._fullscreen_retry_count = 1

            threading.Thread(
                target=_delayed_recycle_trigger,
                name="PostRecycleFullscreen",
                daemon=True,
            ).start()
            return
        self._maybe_trigger_auto_fullscreen()

    def _on_cluster_control_disconnected(self) -> None:
        if self._cluster_ever_connected and self._cluster_lost_since_s is None:
            self._cluster_lost_since_s = time.monotonic()
            logger.warning("Cluster 17818 control link lost -> arming automatic wlan_bike self-heal watchdog")

    def _run_bike_wifi_heal(self, reason: str) -> None:
        try:
            res = self.wifi_manager.heal_bike_link(reason=reason)
            logger.info(
                "Bike Wi-Fi self-heal (%s) finished: action=%s ssid=%s ip=%s",
                reason,
                res.get("action", ""),
                res.get("ssid", "") or "-",
                res.get("ip", "") or "-",
            )
        except Exception as exc:
            logger.debug("Bike Wi-Fi self-heal (%s) error: %s", reason, exc)
        finally:
            self._bike_wifi_heal_inflight = False

    def _maybe_heal_bike_cluster_link(self, now_m: float) -> None:
        """Non-destructive wlan_bike self-heal: only recover offline/no-IP wlan_bike; never tear down an active 17818 link."""
        if sys.platform != "linux":
            return
        if self.cluster.is_control_connected():
            self._cluster_lost_since_s = None
            self._bike_wifi_heal_attempts = 0
            if self.cluster.is_video_active() or self.gpio.manual_exit_locked:
                self._fullscreen_trigger_mono = None
                self._fullscreen_retry_count = 0
                return
            st = self.state_store.snapshot()
            if (
                st.auto_fullscreen_enabled
                and self._fullscreen_trigger_mono is not None
                and self._fullscreen_retry_count == 0
                and (now_m - self._fullscreen_trigger_mono) >= 6.0
            ):
                self._fullscreen_retry_count = 1
                logger.warning(
                    "Cluster 17818 online but 15456 video not active after %.1fs -> reinforcing full handshake & retrying SIM_TRIGGER once",
                    now_m - self._fullscreen_trigger_mono,
                )
                self.cluster.send_handshake_refresh()
                self.gpio.trigger_auto_fullscreen(st.sim_trigger_duration_ms, force=True)
                return
            age_fn = getattr(self.cluster, "control_connected_age_s", None)
            ack_fn = getattr(self.cluster, "has_ctrl_keepalive_ack", None)
            ctrl_age_s = float(age_fn()) if callable(age_fn) else 0.0
            has_ack = bool(ack_fn()) if callable(ack_fn) else True
            if (
                not self._boot_ctrl_recycled
                and not self._cluster_video_ever_active
                and not self.cluster.is_heartbeat_connected()
            ):
                stale_after_retry = (
                    st.auto_fullscreen_enabled
                    and self._fullscreen_retry_count == 1
                    and self._fullscreen_trigger_mono is not None
                    and (now_m - self._fullscreen_trigger_mono) >= 11.0
                )
                stale_early_boot = (
                    (not st.auto_fullscreen_enabled or self._fullscreen_trigger_mono is None)
                    and self._is_phone_ready()
                    and (not has_ack)
                    and ctrl_age_s >= 10.0
                )
                if stale_after_retry or stale_early_boot:
                    self._boot_ctrl_recycled = True
                    self._fullscreen_trigger_mono = None
                    self._fullscreen_retry_count = 0
                    if st.auto_fullscreen_enabled:
                        self._post_recycle_trigger_pending = True
                    logger.warning(
                        "Cluster 17818 stale early-boot socket detected (age=%.1fs, hb=False, ack=%s) -> recycling 17818 TCP once without dropping Wi-Fi",
                        ctrl_age_s,
                        has_ack,
                    )
                    self.cluster.disconnect_control()
            return
        if self._bike_wifi_heal_inflight:
            return
        if self._cluster_ever_connected:
            if self._cluster_lost_since_s is None or (now_m - self._cluster_lost_since_s) < 15.0:
                return
            reason = "dropped"
        else:
            if (now_m - self._boot_mono_s) < 12.0:
                return
            reason = "boot_wait"
        # Backoff (45s -> 90s) so we never spam reassociate or cause Wi-Fi flapping
        attempts = getattr(self, "_bike_wifi_heal_attempts", 0)
        min_interval = 45.0 if attempts == 0 else 90.0
        if self._last_bike_wifi_heal_s > 0.0 and (now_m - self._last_bike_wifi_heal_s) < min_interval:
            return
        if not self.wifi_manager.list_saved_networks():
            self._last_bike_wifi_heal_s = now_m
            return
        self._last_bike_wifi_heal_s = now_m
        self._bike_wifi_heal_attempts = attempts + 1
        self._bike_wifi_heal_inflight = True
        logger.warning(
            "Cluster 17818 offline (%s, attempt=%d) -> checking %s (wpa_cli + DHCP) in background",
            reason,
            self._bike_wifi_heal_attempts,
            self.wifi_manager.interface,
        )
        threading.Thread(
            target=self._run_bike_wifi_heal,
            args=(reason,),
            name="BikeWifiHeal",
            daemon=True,
        ).start()

    def _current_utc_epoch(self) -> float:
        return time.time() + self._clock_offset_s

    def _box_local_time_str(self, tz_offset_min: Optional[int] = None) -> str:
        tz = tz_offset_min if tz_offset_min is not None else self.state_store.snapshot().tz_offset_min
        lt = time.gmtime(self._current_utc_epoch() + int(tz) * 60)
        return f"{lt.tm_hour:02d}:{lt.tm_min:02d}"

    def sync_wall_clock(
        self,
        epoch_s: float,
        *,
        tz_offset_min: Optional[int] = None,
        source: str = "phone",
    ) -> dict[str, Any]:
        """Sync box wall clock (offline zero-RTC Radxa Zero 3W) and immediately update CarPlay day/night."""
        target_epoch = float(epoch_s)
        if not (1_700_000_000.0 <= target_epoch <= 2_500_000_000.0):
            raise ValueError("时间戳超出有效范围")
        os_clock_set = False
        if sys.platform == "linux":
            try:
                if hasattr(time, "clock_settime") and hasattr(time, "CLOCK_REALTIME"):
                    time.clock_settime(time.CLOCK_REALTIME, target_epoch)
                    os_clock_set = True
            except OSError:
                os_clock_set = False
            if not os_clock_set:
                try:
                    res = subprocess.run(
                        ["date", "-u", "-s", f"@{int(target_epoch)}"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=2.0,
                        check=False,
                    )
                    os_clock_set = res.returncode == 0
                except Exception:
                    os_clock_set = False
        self._clock_offset_s = 0.0 if os_clock_set else (target_epoch - time.time())
        self._clock_synced = True
        self._clock_source = source
        if tz_offset_min is not None:
            clean_tz = max(-720, min(int(tz_offset_min), 840))
            if self.state_store.snapshot().tz_offset_min != clean_tz:
                self.state_store.update(tz_offset_min=clean_tz)
        logger.info(
            "Box wall clock synced via %s -> local=%s (os_set=%s)",
            source,
            self._box_local_time_str(),
            os_clock_set,
        )
        self._sync_night_mode(force=True)
        return {
            "ok": True,
            "box_time": self._box_local_time_str(),
            "clock_synced": True,
            "clock_source": self._clock_source,
            "night_mode_active": bool(self._last_pushed_night),
            "ext_ant_enabled": (sys.platform == "linux" and os.path.exists("/proc/device-tree/board-antenna")),
        }

    def _on_wall_clock_synced(
        self,
        epoch_s: float,
        source: str,
        tz_offset_min: Optional[int] = None,
    ) -> None:
        try:
            self.sync_wall_clock(epoch_s, tz_offset_min=tz_offset_min, source=source)
        except Exception as exc:
            logger.debug("Wall clock sync (%s) skipped: %s", source, exc)

    def _on_local_time_synced(
        self,
        dt_tuple: tuple[int, int, int, int, int, int],
        tz_offset_min: Optional[int],
        source: str,
    ) -> None:
        try:
            tz = tz_offset_min if tz_offset_min is not None else self.state_store.snapshot().tz_offset_min
            utc_epoch = float(calendar.timegm((*dt_tuple, 0, 0, 0)) - int(tz) * 60)
            self.sync_wall_clock(utc_epoch, tz_offset_min=tz_offset_min, source=source)
        except Exception as exc:
            logger.debug("Local BT clock sync (%s) skipped: %s", source, exc)

    def _handle_web_sync_time(self, epoch_ms: float, tz_offset_min: Optional[int]) -> dict[str, Any]:
        return self.sync_wall_clock(
            float(epoch_ms) / 1000.0,
            tz_offset_min=tz_offset_min,
            source="web_phone",
        )

    def _on_cluster_ble_learned(self, mac: str, name: str) -> None:
        clean = sanitize_cluster_ble_mac(mac)
        if not clean:
            return
        self.state_store.update(cluster_ble_mac=clean)
        self.carplay_engine.set_cluster_ble_mac(clean)
        logger.info("Saved Kove cluster BLE device: %s [%s]", name, clean)

    def _is_wlan_bike_connected_to(self, target_ssid: str) -> bool:
        now = time.monotonic()
        if (now - self._last_wifi_check_s) >= 2.0:
            self._last_wifi_check_s = now
            try:
                st = self.wifi_manager.get_status()
                self._last_wifi_ssid = str(st.get("ssid", "") or "") if st.get("connected") else ""
            except Exception:
                self._last_wifi_ssid = ""
        return bool(target_ssid and self._last_wifi_ssid == target_ssid)

    def _on_easyconn_wifi_credentials(self, ssid: str, password: str, is_p2p: bool) -> None:
        logger.info("EasyConn BLE woke cluster Wi-Fi: ssid=%s (p2p=%s) -> connecting wlan_bike", ssid, is_p2p)
        try:
            self.wifi_manager.connect(ssid, password)
        except Exception as exc:
            logger.warning("EasyConn auto-connect wlan_bike(%s) failed: %s", ssid, exc)

    def _sync_cluster_ble_gate(self) -> None:
        st = self.state_store.snapshot()
        bt_idle = (not self.carlife.is_connected()) and self.carplay_engine.is_bt_idle_for_cluster_ble()
        bt_free_fn = getattr(self.carplay_engine, "is_bt_free_for_ble_scan", None)
        bt_free = bool(bt_free_fn()) if callable(bt_free_fn) else True
        proto = getattr(self, "_cluster_protocol", st.cluster_protocol)
        is_ec = proto == "easyconn"
        self.cluster_ble_navi.set_allowed(st.cluster_ble_navi_enabled and (not is_ec) and bt_idle)
        ec_ble = getattr(self, "easyconn_ble", None)
        if ec_ble is not None:
            ec_ble.set_enabled(is_ec)
            # EasyConn BLE wake MUST run in standby, CarPlay, AND CarLife whenever hci0 is free
            # (otherwise Android phones or cold-boot before phone connect can never wake the cluster AP).
            ec_ble.set_allowed(is_ec and bt_free)

    def _reclaim_bt_from_cluster_ble(self) -> None:
        self.cluster_ble_navi.release_sync(timeout_s=1.5)

    def _on_carplay_route_guidance(self, snapshot: RouteGuidanceSnapshot) -> None:
        """Forward live CarPlay iAP2 RouteGuidance (`0x5201`/`0x5202`) to cluster BLE & 17818."""
        now = time.monotonic()
        if snapshot.active:
            self._navi_test_override = False
            road = snapshot.next_road or snapshot.maneuver_desc or "CarPlay 导航"
            src = snapshot.source_name or "CarPlay"
            self.cluster_ble_navi.update_navi(
                turn_icon=snapshot.turn_icon,
                next_road=road,
                current_road=snapshot.current_road,
                turn_dist_m=snapshot.turn_dist_m,
                total_dist_m=snapshot.total_dist_m,
                remain_time_s=snapshot.remain_time_s,
                arrival_epoch_s=snapshot.arrival_epoch_s,
                source=src,
            )
            self.cluster.update_navi_info(
                turn_icon=snapshot.turn_icon,
                next_road=road,
                turn_dist=snapshot.turn_dist_m,
                total_dist=snapshot.total_dist_m,
                remain_time=snapshot.remain_time_s,
                active=True,
                source=src,
                push_now=True,
            )
            sig = (True, snapshot.turn_icon, road)
            if sig != self._last_rg_log_sig or (now - self._last_rg_log_s) >= 60.0:
                self._last_rg_log_sig = sig
                self._last_rg_log_s = now
                logger.info(
                    "CarPlay RouteGuidance -> cluster: icon=%d (%s) turn=%dm total=%dm road=%r src=%s",
                    snapshot.turn_icon,
                    snapshot.maneuver_desc,
                    snapshot.turn_dist_m,
                    snapshot.total_dist_m,
                    road,
                    snapshot.source_name or "unknown",
                )
        else:
            if not self._navi_test_override:
                self.cluster_ble_navi.clear_navi()
                self.cluster.clear_navi_info(push_now=True)
            if self._last_rg_log_sig is not None and self._last_rg_log_sig[0]:
                self._last_rg_log_sig = (False, 0, "")
                self._last_rg_log_s = now
                logger.info("CarPlay RouteGuidance ended -> reverted cluster navi to standby")

    def _handle_web_navi_test(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action", "push")).strip().lower()
        if action == "config":
            updates: dict[str, Any] = {}
            if "enabled" in payload:
                updates["cluster_ble_navi_enabled"] = bool(payload["enabled"])
            if "proto" in payload:
                proto = str(payload["proto"]).strip().lower()
                if proto not in VALID_BLE_NAVI_PROTOS:
                    raise ValueError(f"协议必须为 {', '.join(VALID_BLE_NAVI_PROTOS)}")
                updates["cluster_ble_proto"] = proto
            if "saved_mac" in payload:
                raw_mac = str(payload.get("saved_mac") or "").strip()
                if raw_mac == "":
                    clean_mac = ""
                else:
                    clean_mac = sanitize_cluster_ble_mac(raw_mac)
                    if not clean_mac:
                        raise ValueError("仪表 MAC 格式应为 XX:XX:XX:XX:XX:XX")
                updates["cluster_ble_mac"] = clean_mac
            if updates:
                new_st = self.state_store.update(**updates)
                self.carplay_engine.set_cluster_ble_mac(new_st.cluster_ble_mac)
                self.cluster_ble_navi.set_config(
                    enabled=new_st.cluster_ble_navi_enabled,
                    saved_mac=new_st.cluster_ble_mac,
                    proto_mode=new_st.cluster_ble_proto,
                )
                self._sync_cluster_ble_gate()
            if payload.get("reconnect") or ("cluster_ble_mac" in updates):
                self._sync_cluster_ble_gate()
                self.cluster_ble_navi.request_reconnect()
            return {"ok": True, "cluster_ble_navi": self.cluster_ble_navi.get_status()}
        if action == "reconnect":
            self._sync_cluster_ble_gate()
            self.cluster_ble_navi.request_reconnect()
            return {"ok": True, "cluster_ble_navi": self.cluster_ble_navi.get_status()}
        if action == "forget_ble":
            self.state_store.update(cluster_ble_mac="")
            self.carplay_engine.set_cluster_ble_mac("")
            self.cluster_ble_navi.set_config(saved_mac="")
            self._sync_cluster_ble_gate()
            self.cluster_ble_navi.request_reconnect()
            return {"ok": True, "cluster_ble_navi": self.cluster_ble_navi.get_status()}
        if action == "clear":
            self._navi_test_override = False
            self.cluster_ble_navi.clear_navi(force=True)
            self.cluster.clear_navi_info(push_now=True)
            logger.info("Web navi test cleared -> reverted cluster BLE & 17818 to standby")
            return {
                "ok": True,
                "cleared": True,
                "cluster_navi": self.cluster.get_navi_status(),
                "cluster_ble_navi": self.cluster_ble_navi.get_status(),
            }
        if action != "push":
            raise ValueError("action 必须为 push / clear / config / reconnect / forget_ble")
        try:
            turn_icon = max(0, min(int(payload.get("turn_icon", 2)), 99))
            turn_dist = max(0, min(int(payload.get("turn_dist", 200)), 999_999))
            total_dist = max(0, min(int(payload.get("total_dist", 3200)), 9_999_999))
            remain_time = max(0, min(int(payload.get("remain_time", 600)), 86_400))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"导航参数无效: {exc}") from exc
        next_road = str(payload.get("next_road") or "简图测试").strip()[:252]
        self._navi_test_override = True
        ble_sent = self.cluster_ble_navi.update_navi(
            turn_icon=turn_icon,
            next_road=next_road,
            current_road=next_road,
            turn_dist_m=turn_dist,
            total_dist_m=total_dist,
            remain_time_s=remain_time,
            source="web_test",
            force=True,
        )
        tcp_sent = self.cluster.update_navi_info(
            turn_icon=turn_icon,
            next_road=next_road,
            turn_dist=turn_dist,
            total_dist=total_dist,
            remain_time=remain_time,
            active=True,
            source="web_test",
            push_now=True,
        )
        logger.info(
            "Web navi test -> BLE(sent=%s) & 17818(sent=%s): icon=%d turn=%dm total=%dm road=%r",
            ble_sent,
            tcp_sent,
            turn_icon,
            turn_dist,
            total_dist,
            next_road,
        )
        return {
            "ok": True,
            "sent": bool(ble_sent or tcp_sent),
            "ble_sent": bool(ble_sent),
            "tcp_sent": bool(tcp_sent),
            "cluster_navi": self.cluster.get_navi_status(),
            "cluster_ble_navi": self.cluster_ble_navi.get_status(),
        }

    def _sync_night_mode(self, mode: Optional[str] = None, *, force: bool = False) -> None:
        if (
            not self._clock_synced
            and sys.platform == "linux"
            and os.path.exists("/run/systemd/timesync/synchronized")
        ):
            self._clock_synced = True
            self._clock_source = "ntp"
        st = self.state_store.snapshot()
        m = mode if mode is not None else st.night_mode
        want_night = resolve_night_mode(
            m,
            night_start=st.night_start,
            night_end=st.night_end,
            utc_epoch=self._current_utc_epoch(),
            tz_offset_min=st.tz_offset_min,
            clock_synced=self._clock_synced,
        )
        if force or self._last_pushed_night != want_night:
            self._last_pushed_night = want_night
            self.carplay_engine.set_night_mode(want_night)
            logger.info(
                "CarPlay night_mode=%s (%s~%s, box_time=%s, clock=%s) -> setNightMode(%s)",
                m,
                st.night_start,
                st.night_end,
                self._box_local_time_str(st.tz_offset_min),
                self._clock_source,
                want_night,
            )

    def _on_car_ui_requested(self) -> None:
        """Open Motou Box Launcher UI ONLY when rider deliberately taps the KOVE OEM icon (OK_SHORT).

        Short-pressing BACK inside CarPlay (even twice quickly on the CarPlay Home screen) causes iOS
        to emit `requestUI`; we ignore that so accidental BACK presses never kick the rider out of
        CarPlay — exiting CarPlay requires long-press BACK (>= 550ms Seamless Handover).
        """
        if not self._is_phone_streaming():
            return
        if self._last_carplay_action is not None:
            age_s = time.monotonic() - self._last_carplay_action_s
            if self._last_carplay_action != KeyEventAction.OK_SHORT or age_s > 3.0:
                self._last_ignored_request_ui_s = time.monotonic()
                logger.info(
                    "Ignoring CarPlay requestUI (last_action=%s, age=%.2fs; long-press BACK exits CarPlay, OK on KOVE icon opens Launcher UI)",
                    self._last_carplay_action.value,
                    age_s,
                )
                return
        t0 = time.monotonic()
        self._launcher_overlay_active = True
        self._sync_gpio_mode()
        self.video.set_output_paused(True)
        self.launcher.set_connected_channel("carplay")
        self.launcher.show_home(cursor=0)
        if self._push_or_schedule_launcher_frame(force=True):
            logger.info("Launcher UI return (carplay) -> instant inline push (cache=HIT, %.2fms)", (time.monotonic() - t0) * 1000.0)

    def _on_carlife_ui_requested(self) -> None:
        """Open Motou Box Launcher UI when rider taps '返回车机桌面' in CarLife / Jovi InCar / CarWith."""
        if not self.carlife.is_connected():
            return
        if self._active_phone_source == "carplay" and self._is_carplay_active():
            return
        logger.info("CarLife 'Return to Car Desktop' tapped -> opening Motou Box Launcher UI")
        t0 = time.monotonic()
        self._launcher_overlay_active = True
        self._sync_gpio_mode()
        self.video.set_output_paused(True)
        self.launcher.set_connected_channel("carlife")
        self.launcher.show_home(cursor=1)
        if self._push_or_schedule_launcher_frame(force=True):
            logger.info("Launcher UI return (carlife) -> instant inline push (cache=HIT, %.2fms)", (time.monotonic() - t0) * 1000.0)

    def _schedule_carplay_wakeup_fallback(self, delay_s: float = 1.8) -> None:
        """If iPhone doesn't reopen video stream 110 after requestUI, fall back to Launcher UI."""
        self._carplay_wakeup_gen += 1
        gen = self._carplay_wakeup_gen

        def _fallback() -> None:
            if self._stop_evt.wait(delay_s):
                return
            if gen != self._carplay_wakeup_gen:
                return
            if self.cluster.is_video_active() and not self._is_phone_view_active():
                logger.info("CarPlay stream 110 did not resume within %.1fs -> showing Launcher UI", delay_s)
                self._sync_gpio_mode()
                self._push_or_schedule_launcher_frame(force=True)

        threading.Thread(target=_fallback, name="CarPlayWakeFallback", daemon=True).start()

    def _enter_phone_view(self, *, request_carplay_ui: bool = False) -> None:
        """Enter or snap back to live CarPlay / CarLife stream immediately (single clean restart + DPB flush)."""
        was_overlay = self._launcher_overlay_active
        self._launcher_overlay_active = False
        self._carplay_wakeup_gen += 1
        self.launcher.close_encoder()
        self.launcher.show_home(cursor=0)
        self._sync_gpio_mode()

        if self.cluster.is_video_active():
            self.cluster.reset_idr_gate()
            self.video.set_output_paused(False, restart=False)
            if self._is_phone_streaming():
                self.video.set_cluster_active(True, force_restart=True)
                if self._resolved_active_phone_channel() == "carlife":
                    if was_overlay:
                        self.carlife.request_foreground()
                elif self.carplay_engine.is_video_connected():
                    if request_carplay_ui or was_overlay:
                        self.carplay_engine.request_carplay_ui()
                    self.carplay_engine.request_keyframe_burst()
            elif request_carplay_ui and self.carplay_engine.has_active_session():
                self.video.set_cluster_active(True, force_restart=False)
                self.carplay_engine.request_carplay_ui()
                self._schedule_carplay_wakeup_fallback()
        else:
            self.video.set_output_paused(False, restart=False)
            if self._resolved_active_phone_channel() == "carlife" and was_overlay:
                self.carlife.request_foreground()
            elif request_carplay_ui and self.carplay_engine.has_active_session():
                self.carplay_engine.request_carplay_ui()

    def _resume_phone_from_overlay(self) -> None:
        """Exit Launcher overlay and snap back to live CarPlay / CarLife stream (< 80ms)."""
        if not self._launcher_overlay_active:
            return
        want_carplay = self._resolved_active_phone_channel() != "carlife" and self._is_carplay_resumable()
        self._enter_phone_view(request_carplay_ui=want_carplay)

    def _on_cluster_video_active(self) -> None:
        logger.info("Cluster 15456 video active -> switching PhotoMOS to CARPLAY_INTERCEPT")
        self._cluster_video_ever_active = True
        self._post_recycle_trigger_pending = False
        self._launcher_overlay_active = False
        self._carplay_wakeup_gen += 1
        self.gpio.set_casting_active(True)
        self.carplay.notify_cluster_state(True)
        if self._is_phone_streaming():
            # Phone already connected (CarPlay or CarLife) -> jump STRAIGHT into phone screen (skip Launcher UI!)
            self.launcher.close_encoder()
            self.launcher.show_home(cursor=0)
            self._sync_gpio_mode()
            self.cluster.reset_idr_gate()
            self.video.set_output_paused(False, restart=False)
            self.video.set_cluster_active(True, force_restart=True)
            if self.carplay_engine.is_video_connected():
                self.carplay_engine.request_keyframe_burst()
        elif self.carplay_engine.has_active_session():
            # CarPlay RTSP control+event connected while stream 110 sleeping -> wake CarPlay directly!
            self.launcher.close_encoder()
            self.launcher.show_home(cursor=0)
            self._sync_gpio_mode()
            self.cluster.reset_idr_gate()
            self.video.set_output_paused(False, restart=False)
            self.video.set_cluster_active(True, force_restart=False)
            self.carplay_engine.request_carplay_ui()
            self._schedule_carplay_wakeup_fallback()
        else:
            self._sync_gpio_mode()
            self.video.set_output_paused(False, restart=False)
            self.video.set_cluster_active(True, force_restart=False)
            self._push_or_schedule_launcher_frame(force=True)

    def _on_cluster_video_closed(self) -> None:
        logger.info("Cluster 15456 video closed -> restoring PhotoMOS to OEM_PASSTHROUGH")
        self._launcher_overlay_active = False
        self._carplay_wakeup_gen += 1
        self.gpio.set_casting_active(False)
        self.video.set_output_paused(False, restart=False)
        self.video.set_cluster_active(False)
        self.launcher.close_encoder()
        self.launcher.show_home(cursor=0)
        self._sync_gpio_mode()
        self.cluster.send_navi_ready_refresh()
        self.carplay.notify_cluster_state(False)

    def _on_cluster_need_keyframe(self) -> None:
        if self._is_phone_view_active():
            if self.video.resolved_backend == "passthrough":
                if self.carplay_engine.is_video_connected():
                    self.carplay_engine.request_keyframe_burst()
            else:
                # Never kill a healthy live transcoder on 2.4GHz TCP jitter — libx264 keyint=20
                # emits a clean glitch-free IDR every <= 0.67s automatically with zero blackout!
                if not self.video.is_proc_alive():
                    self.video.force_output_keyframe(allow_restart_transcoder=True)
        else:
            self._request_launcher_render(force=True)

    def _on_fsm_state_changed(self, state: SystemState) -> None:
        logger.info("Handlebar FSM -> %s", state.value)

    def _resolved_active_phone_channel(self) -> Optional[str]:
        """Return currently selected live phone channel, respecting explicit dual-phone switches."""
        if self._active_phone_source == "carlife" and self.carlife.is_connected():
            return "carlife"
        if self._active_phone_source == "carplay" and self._is_carplay_active():
            return "carplay"
        if self.carlife.is_connected() and self.state_store.snapshot().active_mode == "carlife":
            return "carlife"
        if self._is_carplay_active():
            return "carplay"
        if self.carlife.is_connected():
            return "carlife"
        return None

    def _on_carlife_session_changed(self, connected: bool) -> None:
        if connected:
            self._reclaim_bt_from_cluster_ble()
            switching = self._active_phone_source == "carplay"
            self._active_phone_source = "carlife"
            self._launcher_overlay_active = False
            self._carplay_wakeup_gen += 1
            self.carplay_engine.set_bt_reconnect_mode("carlife")
            self.launcher.set_connected_channel("carlife")
            self._sync_gpio_mode()
            self.launcher.close_encoder()
            self.launcher.show_home(cursor=1)
            if switching:
                self.video.reset_stream(clear_cache=True)
            self._on_phone_connected("carlife")
            if self.cluster.is_video_active():
                self.cluster.reset_idr_gate()
                self.video.set_output_paused(False, restart=False)
                self.video.set_cluster_active(True, force_restart=True)
            else:
                self.video.set_output_paused(False, restart=False)
            self._sync_cluster_ble_gate()
        else:
            was_active = self._active_phone_source == "carlife"
            if was_active:
                self._active_phone_source = "carplay" if self._is_carplay_active() else None
            self._launcher_overlay_active = False
            self.video.set_output_paused(False, restart=False)
            self._sync_gpio_mode()
            self.video.reset_stream(clear_cache=True)
            self.launcher.set_connected_channel(self._resolved_active_phone_channel())
            self.launcher.mark_dirty()
            if self._active_phone_source is None:
                self._push_or_schedule_launcher_frame(force=True)
        self._sync_cluster_ble_gate()

    def _on_carlife_video_chunk(self, chunk: bytes) -> None:
        if self._active_phone_source == "carplay" and self._is_carplay_active():
            return
        self.video.push_h264(chunk, complete_au=True)

    def _on_carplay_session_changed(self, connected: bool) -> None:
        if connected:
            if self.state_store.snapshot().active_mode == "carlife" and self.carlife.is_connected():
                logger.info("CarPlay video connected in background while CarLife is active -> keeping CarLife on screen")
                self._carplay_session_noted = True
                return
            switching = self._active_phone_source == "carlife"
            self._active_phone_source = "carplay"
            self._carplay_session_noted = True
            self._launcher_overlay_active = False
            self._carplay_wakeup_gen += 1
            self.launcher.set_connected_channel("carplay")
            self._sync_gpio_mode()
            self.launcher.close_encoder()
            self.launcher.show_home(cursor=0)
            if switching:
                self.video.reset_stream(clear_cache=True)
            self._sync_night_mode(force=True)
            self._on_phone_connected("carplay")
            if self.cluster.is_video_active():
                self.cluster.reset_idr_gate()
                self.video.set_output_paused(False, restart=False)
                self.video.set_cluster_active(True, force_restart=True)
                # Request a crisp follow-up IDR ~0.65s after stream 110 connects (once ffmpeg is warmed up)
                # so CarPlay's infinite-GOP decoder starts from a clean full-UI reference frame with zero corruption.
                def _post_connect_idr() -> None:
                    if not self._stop_evt.wait(0.65) and self.carplay_engine.is_video_connected():
                        self.carplay_engine.request_keyframe_burst()

                threading.Thread(target=_post_connect_idr, name="CarPlayStartIDR", daemon=True).start()
            else:
                self.video.set_output_paused(False, restart=False)
            self._sync_cluster_ble_gate()
        else:
            if (
                self.carplay_engine.has_active_session()
                and (time.monotonic() - self._last_ignored_request_ui_s) <= 3.0
            ):
                logger.info("CarPlay stream 110 closed right after ignored BACK requestUI -> auto-requesting CarPlay UI")
                self._carplay_session_noted = False
                self._launcher_overlay_active = False
                self.carplay_engine.request_carplay_ui()
                self._schedule_carplay_wakeup_fallback()
                return
            self._carplay_session_noted = False
            if not self._navi_test_override and not self.carplay_engine.has_active_session():
                self.cluster_ble_navi.clear_navi()
                self.cluster.clear_navi_info(push_now=True)
            self._sync_cluster_ble_gate()
            if self._active_phone_source == "carplay":
                self._active_phone_source = "carlife" if self.carlife.is_connected() else None
            if self._active_phone_source == "carlife":
                return
            self._launcher_overlay_active = False
            self.video.set_output_paused(False, restart=False)
            self._sync_gpio_mode()
            self.video.reset_stream(clear_cache=True)
            self.launcher.set_connected_channel(self._resolved_active_phone_channel())
            self.launcher.mark_dirty()
            self._push_or_schedule_launcher_frame(force=True)
            if self.carplay_engine.bt_reconnect_mode == "carplay" and not self.carplay_engine.is_control_connected():
                logger.info("CarPlay disconnected unexpectedly -> waking Bluetooth auto-reconnect")
                self.carplay_engine.trigger_reconnect_now()

    def _on_carplay_video_chunk(self, chunk: bytes, *, complete_au: bool = True) -> None:
        if self._active_phone_source == "carlife" and self.carlife.is_connected():
            return
        if not self._carplay_session_noted:
            self._carplay_session_noted = True
            self._active_phone_source = "carplay"
            self._launcher_overlay_active = False
            self._carplay_wakeup_gen += 1
            self._sync_gpio_mode()
            self.launcher.close_encoder()
            self._sync_night_mode(force=True)
            self._on_phone_connected("carplay")
            if self.cluster.is_video_active():
                self.cluster.reset_idr_gate()
                self.video.set_output_paused(False, restart=False)
                self.video.set_cluster_active(True, force_restart=False)
            else:
                self.video.set_output_paused(False, restart=False)
        self.video.push_h264(chunk, complete_au=complete_au)

    def _on_carplay_control_connected(self, peer_ip: str) -> None:
        """Pre-trigger cluster auto-fullscreen as soon as RTSP :7000 connects, overlapping 3.3s cluster switch with CarPlay SETUP."""
        logger.info("CarPlay RTSP control connected from %s -> checking early auto-fullscreen trigger", peer_ip)
        self._maybe_trigger_auto_fullscreen()

    def get_reconnect_metrics(self) -> dict[str, Any]:
        return {
            "uptime_s": round(max(0.0, time.monotonic() - self._boot_mono_s), 2),
            "boot_to_first_connect_s": self._first_phone_connect_s,
            "last_reconnect_s": self._last_reconnect_s,
            "history": list(self._reconnect_history),
        }

    def _mark_switch_started(self, target_mode: str) -> None:
        self._last_switch_mono_s = time.monotonic()
        self._last_switch_target = "carlife" if target_mode == "carlife" else "carplay"

    def _record_reconnect_metric(self, mode: str) -> None:
        now_m = time.monotonic()
        trigger: Optional[str] = None
        elapsed: Optional[float] = None
        if self._last_switch_mono_s is not None:
            trigger = "switch"
            elapsed = round(max(0.0, now_m - self._last_switch_mono_s), 2)
            self._last_switch_mono_s = None
            self._last_switch_target = None
        elif self._first_phone_connect_s is None:
            trigger = "boot"
            elapsed = round(max(0.0, now_m - self._boot_mono_s), 2)
            self._first_phone_connect_s = elapsed
        if trigger is not None and elapsed is not None:
            self._last_reconnect_s = elapsed
            entry = {
                "trigger": trigger,
                "mode": mode,
                "elapsed_s": elapsed,
                "at_box_time": self._box_local_time_str(),
            }
            self._reconnect_history.append(entry)
            if len(self._reconnect_history) > 12:
                del self._reconnect_history[:-12]
            logger.info("Reconnect metric (%s -> %s): %.2fs", trigger, mode, elapsed)

    def _on_phone_connected(self, mode: str) -> None:
        self._boot_fallback_widened = False
        self._record_reconnect_metric(mode)
        st = self.state_store.record_phone_connected(mode)
        if st.active_mode == "auto" and mode in ("carplay", "carlife"):
            st = self.state_store.update(active_mode=mode)
            self._sync_phone_mode_gates(st)
            self.carplay_engine.set_bt_reconnect_mode(mode, allow_fallback=False)
        logger.info("Phone connected via %s (active_mode=%s, auto_fullscreen=%s)", mode, st.active_mode, st.auto_fullscreen_enabled)
        self.launcher.mark_dirty()
        self._maybe_trigger_auto_fullscreen()

    def _maybe_trigger_auto_fullscreen(self) -> None:
        st = self.state_store.snapshot()
        if not st.auto_fullscreen_enabled or not st.has_paired_phone:
            return
        if not self.cluster.is_control_connected() or self.cluster.is_video_active():
            return
        if not self._is_phone_ready():
            return
        # On Linux, if 17818 just connected (< 1.2s ago), wait briefly so the cluster finishes
        # parsing the initial 17818 handshake before pulsing SIM_TRIGGER (prevents 3ms race).
        if sys.platform == "linux":
            age_fn = getattr(self.cluster, "control_connected_age_s", None)
            age_s = float(age_fn()) if callable(age_fn) else 0.0
            if 0.0 < age_s < 1.2:
                prev = self._fullscreen_delay_timer
                if prev is None or not prev.is_alive():
                    delay_s = max(0.3, 1.3 - age_s)
                    logger.info(
                        "Cluster 17818 just connected (%.2fs ago) -> deferring SIM_TRIGGER by %.2fs for cluster handshake settle",
                        age_s,
                        delay_s,
                    )
                    t = threading.Timer(delay_s, self._maybe_trigger_auto_fullscreen)
                    t.daemon = True
                    self._fullscreen_delay_timer = t
                    t.start()
                return
        ok = bool(self.gpio.trigger_auto_fullscreen(st.sim_trigger_duration_ms, force=False))
        if ok:
            self._fullscreen_trigger_mono = time.monotonic()
            self._fullscreen_retry_count = 0

    def _on_confirm_phone_switch(self, target_mode: str, *, preferred_address: Optional[str] = None) -> None:
        """User confirmed dual-phone switch: actively disconnect current phone & actively dial target phone."""
        clean = "carlife" if target_mode == "carlife" else "carplay"
        logger.info(
            "Rider confirmed switch -> %s (target=%s; actively disconnecting current phone & paging target)",
            clean,
            preferred_address or "any",
        )
        self._boot_fallback_widened = False
        self._mark_switch_started(clean)
        updated = self.state_store.update(active_mode=clean)
        self._active_phone_source = None
        self._launcher_overlay_active = False
        self._carplay_wakeup_gen += 1
        self.video.reset_stream(clear_cache=True)
        self.video.set_output_paused(False, restart=False)
        self._sync_phone_mode_gates(updated)

        if clean == "carplay":
            # Disconnect Android CarLife TCP + Android HFP Bluetooth, then immediately page paired iPhone!
            self.carlife.disconnect_session()
            self.carplay_engine.disconnect_for_switch("carplay", preferred_address=preferred_address)
        else:
            # Disconnect iPhone AirPlay CarPlay + iPhone BT, then immediately page paired Android HFP + probe CarLife!
            self.carplay_engine.disconnect_for_switch("carlife", preferred_address=preferred_address)
            self.carlife.trigger_discovery_now()

        self.launcher.set_connected_channel(None)
        self._sync_gpio_mode()
        self._push_or_schedule_launcher_frame(force=True)

    def _get_paired_devices(self) -> list[dict[str, Any]]:
        active_ch = self._resolved_active_phone_channel()
        devs = self.carplay_engine.list_paired_devices()
        for d in devs:
            d["streaming"] = bool(active_ch and d.get("type") == active_ch)
        return devs

    def _handle_web_switch_phone(self, mode: str, address: Optional[str] = None) -> dict[str, Any]:
        clean = "carlife" if mode == "carlife" else "carplay"
        self.launcher.show_home(cursor=0 if clean == "carplay" else 1)
        self._on_confirm_phone_switch(clean, preferred_address=address)
        return {
            "ok": True,
            "mode": clean,
            "address": address or "",
            "active_mode": self.state_store.snapshot().active_mode,
        }

    def _handle_web_remove_paired_device(self, address: str) -> dict[str, Any]:
        clean_addr = address.strip().upper()
        if not clean_addr:
            return {"ok": False, "error": "缺少设备蓝牙地址"}
        devs_before = self.carplay_engine.list_paired_devices()
        target_type = next((d.get("type") for d in devs_before if d.get("address") == clean_addr), None)
        removed = self.carplay_engine.remove_paired_device(clean_addr)
        if not removed:
            return {"ok": False, "error": f"未找到已配对设备 {clean_addr}"}
        if target_type == "carlife" and self.carlife.is_connected():
            self.carlife.disconnect_session()
        elif target_type == "carplay" and self._is_carplay_resumable():
            self.carplay_engine.disconnect_active_sessions()
        remaining = self.carplay_engine.list_paired_devices()
        if not remaining:
            self.state_store.forget_phone()
        return {"ok": True, "removed": clean_addr, "remaining": len(remaining)}

    def _on_launcher_state_updated(self, state: RelayState) -> None:
        self._boot_fallback_widened = False
        self.launcher.mark_dirty()
        if state.cluster_protocol != self._cluster_protocol:
            prev_proto = self._cluster_protocol
            prev_srv = self.cluster
            self._cluster_protocol = state.cluster_protocol
            if self._started:
                logger.info("Switching cluster protocol: %s -> %s", prev_proto, state.cluster_protocol)
                try:
                    prev_srv.stop()
                except Exception:
                    logger.exception("Failed stopping previous cluster server")
                self.cluster.start()
        self.video.update_viewport(state.viewport_top, state.viewport_height)
        self.cluster_ble_navi.set_config(
            enabled=state.cluster_ble_navi_enabled,
            saved_mac=state.cluster_ble_mac,
            proto_mode=state.cluster_ble_proto,
            box_name=state.box_name,
        )
        self.carplay_engine.set_cluster_ble_mac(state.cluster_ble_mac)
        self._sync_cluster_ble_gate()
        self._sync_video_mode(state)
        self._sync_night_mode(state.night_mode)
        self._sync_phone_mode_gates(state)
        bt_mode = self._desired_bt_reconnect_mode(state)
        prev_bt_mode = self.carplay_engine.bt_reconnect_mode
        if bt_mode != prev_bt_mode:
            self._mark_switch_started(bt_mode)
            if bt_mode == "carplay" and self.carlife.is_connected():
                self.carlife.disconnect_session()
            self.carplay_engine.disconnect_for_switch(bt_mode)
            if bt_mode == "carlife":
                self.carlife.trigger_discovery_now()
        else:
            self.carplay_engine.set_bt_reconnect_mode(bt_mode, allow_fallback=False)
            if bt_mode == "carlife":
                self.carlife.trigger_discovery_now()
            elif not self._is_carplay_active():
                self.carplay_engine.trigger_reconnect_now()
        self._push_or_schedule_launcher_frame(force=True)

    def _is_phone_streaming(self) -> bool:
        return self._is_carplay_active() or self.carlife.is_connected()

    def _is_phone_view_active(self) -> bool:
        return self._is_phone_streaming() and not self._launcher_overlay_active

    def _launcher_status_args(self) -> tuple[bool, str, bool]:
        st = self.state_store.snapshot()
        status_text = (
            f"MODE:{st.active_mode.upper()}"
            if not st.has_paired_phone
            else f"WAIT {(st.last_connected_mode or st.active_mode).upper()}"
        )
        bt_ready = bool(self.carplay_engine.get_status().get("bluetooth_ready"))
        return self.cluster.is_control_connected(), status_text, bt_ready

    def _render_launcher_preview_png(self, show_bounds: bool = False) -> bytes:
        cluster_ok, status_text, bt_ready = self._launcher_status_args()
        return self.launcher.render_png(
            cluster_connected=cluster_ok,
            phone_status=status_text,
            bluetooth_ready=bt_ready,
            show_bounds=show_bounds,
        )

    def _try_enter_phone_from_launcher(self, action: KeyEventAction) -> bool:
        """Handle Launcher Home / Guide actions that jump straight into connected CarPlay / CarLife."""
        page = self.launcher.page
        if page == "home":
            if self._launcher_overlay_active and action == KeyEventAction.BACK_SHORT:
                self._resume_phone_from_overlay()
                return True
            if action == KeyEventAction.OK_SHORT:
                sel = self.launcher.selected_item()
                if sel.key == "carplay":
                    if self._is_carplay_resumable():
                        self._active_phone_source = "carplay"
                        self.carplay_engine.set_bt_reconnect_mode("carplay")
                        self._enter_phone_view(request_carplay_ui=True)
                        return True
                    if self.carlife.is_connected():
                        # Android CarLife is currently connected -> pop up confirmation modal to switch!
                        self.launcher.show_confirm_switch(from_mode="carlife", target_mode="carplay")
                        self._push_or_schedule_launcher_frame(force=True)
                        return True
                if sel.key == "carlife":
                    if self.carlife.is_connected():
                        self._active_phone_source = "carlife"
                        self.carplay_engine.set_bt_reconnect_mode("carlife")
                        self.carlife.request_foreground()
                        self._enter_phone_view()
                        return True
                    if self._is_carplay_resumable():
                        # iPhone CarPlay is currently connected -> pop up confirmation modal to switch!
                        self.launcher.show_confirm_switch(from_mode="carplay", target_mode="carlife")
                        self._push_or_schedule_launcher_frame(force=True)
                        return True
        elif page == "guide_carplay" and action == KeyEventAction.OK_SHORT and self._is_carplay_resumable():
            switching = self._active_phone_source == "carlife"
            self._active_phone_source = "carplay"
            self.carplay_engine.set_bt_reconnect_mode("carplay")
            if switching:
                self.carlife.request_pause()
                self.video.reset_stream(clear_cache=True)
            self._enter_phone_view(request_carplay_ui=True)
            return True
        elif page == "guide_carlife" and action == KeyEventAction.OK_SHORT and self.carlife.is_connected():
            switching = self._active_phone_source == "carplay"
            self._active_phone_source = "carlife"
            self.carplay_engine.set_bt_reconnect_mode("carlife")
            if switching:
                self.video.reset_stream(clear_cache=True)
            self.carlife.request_foreground()
            self._enter_phone_view()
            return True
        return False

    def _handle_web_launcher_key(self, action_name: str) -> bool:
        mapping = {
            "up": KeyEventAction.UP,
            "down": KeyEventAction.DOWN,
            "left": KeyEventAction.LEFT,
            "right": KeyEventAction.RIGHT,
            "ok": KeyEventAction.OK_SHORT,
            "back": KeyEventAction.BACK_SHORT,
        }
        act = mapping.get(action_name)
        if act is None:
            return False
        if self._try_enter_phone_from_launcher(act):
            return True
        changed = self.launcher.handle_action(act)
        if changed:
            self._request_launcher_render(force=True)
        return changed

    def _push_or_schedule_launcher_frame(self, force: bool = True) -> bool:
        """Push cached 5-frame flush burst inline (<0.2ms!) on RAM hit; else encode asynchronously."""
        if not self.cluster.is_video_active() or self._is_phone_view_active():
            return False
        cached = self.launcher.get_cached_idr()
        if cached:
            self.cluster.enqueue_h264_frame(cached, is_keyframe=True)
            return True
        self._request_launcher_render(force=force)
        return False

    def _request_launcher_render(self, force: bool = True) -> None:
        """Coalesce rapid key presses onto the async LauncherRender worker thread."""
        if force:
            self._launcher_force_render = True
        self._launcher_render_evt.set()

    def _push_launcher_frame_if_idle(self, force: bool = False) -> None:
        if not self.cluster.is_video_active() or self._is_phone_view_active():
            return
        t0 = time.monotonic()
        cluster_ok, status_text, bt_ready = self._launcher_status_args()
        idr = self.launcher.encode_h264_idr(
            cluster_connected=cluster_ok,
            phone_status=status_text,
            bluetooth_ready=bt_ready,
            force=force,
        )
        if idr and self.cluster.is_video_active() and not self._is_phone_view_active():
            self.cluster.enqueue_h264_frame(idr, is_keyframe=True)
            dt_ms = (time.monotonic() - t0) * 1000.0
            self._last_key_latency_ms = round(dt_ms, 2)
            if dt_ms >= 5.0:
                logger.info("Launcher UI async push (%dB) took %.1fms", len(idr), dt_ms)

    def _launcher_refresh_loop(self) -> None:
        last_night_check = 0.0
        while not self._stop_evt.is_set():
            triggered = self._launcher_render_evt.wait(timeout=2.0)
            if self._stop_evt.is_set():
                break
            force = self._launcher_force_render
            self._launcher_force_render = False
            self._launcher_render_evt.clear()
            if self.cluster.is_video_active() and not self._is_phone_view_active():
                self._push_launcher_frame_if_idle(force=force or triggered)
            now_m = time.monotonic()
            self._maybe_heal_bike_cluster_link(now_m)
            if now_m - last_night_check >= 30.0:
                last_night_check = now_m
                self._sync_night_mode()

    def _prewarm_launcher_cache(self) -> None:
        # Never steal CPU during the initial boot/BT/CarPlay handshake window (~5s).
        # Even when a paired phone connects in <5s, gently prewarm the essential return-to-Home &
        # switch-confirm frames at 12s (paced 0.35s/frame, then close the encoder pipe) so tapping
        # the KOVE / Go-to-Desktop icon later is ALWAYS an instant <5ms cache=HIT!
        st = self.state_store.snapshot()
        delay_s = 12.0 if st.has_paired_phone else 2.5
        if self._stop_evt.wait(delay_s):
            return
        phone_busy = self._is_phone_view_active() or self.carplay_engine.is_control_connected()
        try:
            if phone_busy:
                self.launcher.prewarm_all_cache(
                    should_stop=self._stop_evt.is_set,
                    pace_s=0.35,
                    essential_only=True,
                )
            else:
                self.launcher.prewarm_all_cache(
                    should_stop=lambda: (
                        self._stop_evt.is_set()
                        or self._is_phone_view_active()
                        or self.carplay_engine.is_control_connected()
                    ),
                    pace_s=0.05,
                    essential_only=False,
                )
                # If phone connected mid-idle-prewarm, finish essential return-to-Home frames gently
                if not self._stop_evt.is_set() and (
                    self._is_phone_view_active() or self.carplay_engine.is_control_connected()
                ):
                    self.launcher.prewarm_all_cache(
                        should_stop=self._stop_evt.is_set,
                        pace_s=0.35,
                        essential_only=True,
                    )
        finally:
            if self._is_phone_view_active():
                self.launcher.close_encoder()

    def _on_handlebar_action(self, action: KeyEventAction) -> None:
        t0 = time.monotonic()
        if action == KeyEventAction.RESET_BT_PAIRING:
            logger.info("Handlebar combo (UP+OK >= 3s) -> clearing Bluetooth/CarPlay pairing")
            self.state_store.forget_phone()
            self.carplay_engine.clear_paired_controllers()
            self.launcher.mark_dirty()
            self._push_or_schedule_launcher_frame(force=True)
            return

        if action == KeyEventAction.HANDOVER_TO_OEM:
            logger.info("Seamless Handover triggered via long-press BACK")
            self.carplay.notify_cluster_state(False)
            return

        if self._is_phone_view_active():
            active_ch = self._resolved_active_phone_channel()
            if active_ch == "carplay":
                self._last_carplay_action = action
                self._last_carplay_action_s = time.monotonic()
                if self.carplay_engine.is_video_connected():
                    self.carplay_engine.send_key_action(action)
                if self.carplay.is_video_connected():
                    self.carplay.send_key_action(action)
            elif active_ch == "carlife":
                self.carlife.send_key_action(action)
            dt_ms = (time.monotonic() - t0) * 1000.0
            self._last_key_latency_ms = round(dt_ms, 2)
            logger.info("Phone HID %s dispatched in %.2fms", action.value, dt_ms)
            return

        # Home / Guide big-icon Enter behavior: tapping CarPlay / CarLife jumps straight in if connected,
        # otherwise opens the minimalist connection guide page (and wakes BT auto-reconnect).
        if self._try_enter_phone_from_launcher(action):
            return

        # Standby / Overlay mode: drive Launcher UI with zero-wakeup inline cached push
        if self.launcher.handle_action(action):
            hit = self._push_or_schedule_launcher_frame(force=True)
            dt_ms = (time.monotonic() - t0) * 1000.0
            if hit:
                self._last_key_latency_ms = round(dt_ms, 2)
                logger.info("Launcher UI %s -> instant inline push (cache=HIT, %.2fms)", action.value, dt_ms)
        self.carplay.send_key_action(action)

    def start(self) -> None:
        logger.info(
            "Starting SiQiZero3WDaemon (cluster_protocol=%s, video_backend=%s)",
            self._cluster_protocol,
            self.video.resolved_backend,
        )
        self._started = True
        self._stop_evt.clear()
        threading.Thread(
            target=self._apply_runtime_low_latency_tuning,
            name="RuntimeTune",
            daemon=True,
        ).start()
        self.gpio.start()
        self.video.start()
        self.cluster.start()
        self.carlife.start()
        self.carplay.start()
        self.carplay_engine.start()
        self.cluster_ble_navi.start()
        self._sync_cluster_ble_gate()
        self.easyconn_ble.start()
        self.web_portal.start()
        self._launcher_thread = threading.Thread(
            target=self._launcher_refresh_loop, name="LauncherRender", daemon=True
        )
        self._launcher_thread.start()
        self._prewarm_thread = threading.Thread(
            target=self._prewarm_launcher_cache, name="LauncherPrewarm", daemon=True
        )
        self._prewarm_thread.start()

    def stop(self) -> None:
        logger.info("Stopping SiQiZero3WDaemon (enforcing fail-safe 0 on all outputs)...")
        self._stop_evt.set()
        self._launcher_render_evt.set()
        self.launcher.close_encoder()
        self.web_portal.stop()
        self.easyconn_ble.stop()
        self.cluster_ble_navi.stop()
        self.carplay_engine.stop()
        self.carplay.stop()
        self.carlife.stop()
        self._started = False
        self.thinkerride_cluster.stop()
        self.easyconn_cluster.stop()
        if self._cluster_override is not None:
            self._cluster_override.stop()
        self.video.stop()
        self.gpio.stop()


def _run_test_photomos(gpio_cfg: GpioConfig) -> int:
    ctrl = GpioHandlebarController(gpio_cfg)
    ctrl.start(spawn_thread=False)
    try:
        for cycle in range(3):
            print(f"[{cycle + 1}/3] PHOTOMOS_CTRL = 0 (OEM_PASSTHROUGH -> AQY412EH CLOSED / 导通)")
            ctrl.set_casting_active(False)
            time.sleep(2.5)
            print(f"[{cycle + 1}/3] PHOTOMOS_CTRL = 1 (CARPLAY_INTERCEPT -> AQY412EH OPEN / 断开)")
            ctrl.set_casting_active(True)
            time.sleep(2.5)
    except KeyboardInterrupt:
        pass
    finally:
        ctrl.stop()
        print("Test ended: PHOTOMOS_CTRL restored to 0 (Fail-Safe OEM passthrough)")
    return 0


def _run_test_sim_trigger(gpio_cfg: GpioConfig) -> int:
    ctrl = GpioHandlebarController(gpio_cfg)
    ctrl.start(spawn_thread=True)
    try:
        print(f"Pulsing SIM_TRIGGER (line {gpio_cfg.line_sim_trigger}) HIGH for {gpio_cfg.sim_trigger_duration_ms}ms...")
        ctrl.trigger_auto_fullscreen(gpio_cfg.sim_trigger_duration_ms, force=True)
        time.sleep(gpio_cfg.sim_trigger_duration_ms / 1000.0 + 0.4)
        print("Pulse complete: multimeter across UP and GND should have shorted during hold and opened back cleanly.")
    except KeyboardInterrupt:
        pass
    finally:
        ctrl.stop()
    return 0


def _run_test_gpio(gpio_cfg: GpioConfig) -> int:
    ctrl = GpioHandlebarController(gpio_cfg)
    ctrl.on_action = lambda act: print(f">>> ACTION: {act.value}")
    ctrl.on_state_changed = lambda st: print(f">>> STATE:  {st.value} (PHOTOMOS_CTRL={ctrl.photomos_level})")
    ctrl.start()
    print("GPIO Bench Test active (currently OEM_PASSTHROUGH). Press buttons or ground pads; Ctrl+C to exit.")
    print("Tip: Hold OK >= 0.65s to enter CARPLAY_INTERCEPT, then test UP/DOWN/OK/BACK; hold BACK >= 0.55s for Seamless Handover.")
    try:
        while True:
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        ctrl.stop()
    return 0


def _run_test_cluster() -> int:
    srv = KoveClusterServer()
    srv.on_cluster_connected = lambda ip: print(f">>> CLUSTER CONTROL CONNECTED from {ip}")
    srv.on_video_active = lambda: print(">>> CLUSTER VIDEO 15456 ACTIVE (69-byte header sent)")
    srv.on_cluster_disconnected = lambda: print(">>> CLUSTER DISCONNECTED")
    srv.start()
    print("KoveClusterServer bench mode listening on 17818/15457/15456. Ctrl+C to exit.")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SiQi Kove 450RR Radxa Zero 3W Relay")
    parser.add_argument(
        "--profile",
        default="kove_450rr",
        choices=sorted(BIKE_PROFILES.keys()),
        help="Motorcycle handlebar/cluster profile (default: kove_450rr)",
    )
    parser.add_argument("--gpio-chip", default="/dev/gpiochip3", help="GPIO device node (default /dev/gpiochip3)")
    parser.add_argument("--line-left", type=int, default=None, help="Optional gpiochip3 line for LEFT key (e.g. 3 / Pin 12)")
    parser.add_argument("--line-right", type=int, default=None, help="Optional gpiochip3 line for RIGHT key (e.g. 17 / Pin 22)")
    parser.add_argument("--mock-gpio", action="store_true", help="Use in-memory mock GPIO (no hardware needed)")
    parser.add_argument("--video-backend", default="auto", choices=["auto", "gstreamer", "ffmpeg_rkmpp", "ffmpeg_x264", "passthrough"])
    parser.add_argument("--web-host", default=None, help="Web portal bind IP (default 192.168.50.1 via IP_FREEBIND)")
    parser.add_argument("--web-port", type=int, default=8080, help="Mobile web setup portal port (default 8080)")
    parser.add_argument("--bt-adapter", default=None, help="BlueZ HCI adapter name (default hci0)")
    parser.add_argument("--no-web", action="store_true", help="Disable built-in web config portal")
    parser.add_argument("--state-file", default="/var/lib/siqi/state.json", help="Persistent state JSON path")
    parser.add_argument("--test-photomos", action="store_true", help="Toggle AQY412EH every 2.5s for multimeter test")
    parser.add_argument("--test-sim-trigger", action="store_true", help="Pulse Pin 7 SIM_TRIGGER once for multimeter check")
    parser.add_argument("--test-gpio", action="store_true", help="Interactive handlebar GPIO + FSM bench test")
    parser.add_argument("--test-cluster", action="store_true", help="Start only Kove 17818/15457/15456 sockets")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    cfg = get_bike_profile(
        args.profile,
        gpio_chip=args.gpio_chip,
        line_left=args.line_left,
        line_right=args.line_right,
        use_mock_gpio=args.mock_gpio,
        video_backend=args.video_backend,
        web_host=args.web_host,
        web_port=args.web_port,
        web_enabled=not args.no_web,
        bt_adapter=args.bt_adapter,
        state_file=args.state_file,
    )
    if args.test_photomos:
        return _run_test_photomos(cfg.gpio)
    if args.test_sim_trigger:
        return _run_test_sim_trigger(cfg.gpio)
    if args.test_gpio:
        return _run_test_gpio(cfg.gpio)
    if args.test_cluster:
        return _run_test_cluster()

    # Power-loss protection: if ignition was cut mid-OTA swap, auto-rollback BEFORE starting services!
    try:
        rec = OtaManager().recover_interrupted_upgrade()
        if rec and rec.get("recovered") and sys.platform == "linux":
            logger.warning(
                "Recovered interrupted OTA -> restored v%s; re-executing relay process cleanly",
                rec.get("restored_version"),
            )
            os.execv(sys.executable, [sys.executable, *sys.argv])
    except Exception as exc:
        logger.warning("Startup OTA power-loss check skipped: %s", exc)

    daemon = SiQiZero3WDaemon(cfg)
    stop_event = threading.Event()

    def _sig_handler(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    daemon.start()
    try:
        stop_event.wait()
    finally:
        daemon.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
