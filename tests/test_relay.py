"""Comprehensive offline verification suite for SiQiZero3W relay components."""

from __future__ import annotations

import json
import socket
import struct
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from relay.carlife_receiver import (
    MSG_CMD_BT_HFP_CONNECTION,
    MSG_CMD_GO_TO_DESKTOP,
    MSG_CMD_GO_TO_FOREGROUND,
    MSG_CMD_HU_BT_OOB_INFO,
    MSG_CMD_HU_FEATURE_CONFIG_RESPONSE,
    MSG_CMD_HU_INFO,
    MSG_CMD_HU_PROTOCOL_VERSION,
    MSG_CMD_MD_BACKGROUND,
    MSG_CMD_MD_FEATURE_CONFIG_REQUEST,
    MSG_CMD_STATISTIC_INFO,
    MSG_CMD_VIDEO_ENCODER_INIT,
    MSG_CMD_VIDEO_ENCODER_PAUSE,
    MSG_CMD_VIDEO_ENCODER_START,
    MSG_TOUCH_CAR_HARD_KEY_CODE,
    MSG_VIDEO_DATA,
    MSG_VIDEO_HEARTBEAT,
    CarLifeReceiver,
    KEYCODE_BACK,
    KEYCODE_DPAD_DOWN,
    KEYCODE_DPAD_LEFT,
    KEYCODE_DPAD_RIGHT,
    KEYCODE_HOME,
    KEYCODE_MEDIA_NEXT,
    KEYCODE_MEDIA_PREVIOUS,
    KEYCODE_OK,
    KEYCODE_SELECTOR_NEXT,
    KEYCODE_SELECTOR_PREVIOUS,
    MiniProtobuf,
    pack_cmd_message,
    pack_media_message,
    parse_dnsmasq_leases,
    parse_ip_neigh_output,
    parse_proc_arp,
)
from relay.carplay_bridge import CarPlayBridge
from relay.carplay_engine import (
    HAS_CRYPTOGRAPHY,
    HFP_AG_UUID,
    HFP_HF_UUID,
    AccessoryMessages,
    CarPlayInfoBuilder,
    ControlCipher,
    HFPHandsFreeSession,
    IAP2Message,
    IAP2Packet,
    IAP2Parameter,
    IAP2Parser,
    IAP2Session,
    MFiIdentity,
    MFiSAP,
    RTSPParser,
    SRPServer,
    TLV8,
    WirelessCarPlayEngine,
    counter_nonce,
    hkdf_sha512,
    label_nonce,
)
from relay.config import (
    RESERVED_LINE_LEFT,
    RESERVED_LINE_RIGHT,
    RESERVED_LINE_SIM_TRIGGER,
    CarLifeConfig,
    CarPlayBridgeConfig,
    CarPlayEngineConfig,
    ClusterConfig,
    GpioConfig,
    RelayConfig,
    WebPortalConfig,
    get_bike_profile,
)
from relay.gpio_controller import (
    GpioHandlebarController,
    KeyEventAction,
    MockGpioBackend,
    SystemState,
)
from relay.hotspot_manager import HotspotManager
from relay.kove_cluster import KoveClusterServer, KoveProtocol
from relay.launcher_ui import ClusterLauncherUI
from relay.main import SiQiZero3WDaemon
from relay.ota_manager import OtaManager
from relay.state_store import StateStore
from relay.video_pipeline import AnnexBNaluParser, RkMppVideoPipeline
from relay.web_portal import WebPortalServer
from relay.wifi_manager import (
    BikeWifiManager,
    parse_wpa_supplicant_conf,
    render_wpa_supplicant_conf,
)


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class KoveProtocolAndServerTests(unittest.TestCase):
    def test_protocol_binary_packets_match_java(self) -> None:
        wrapped = KoveProtocol.wrap_frame(b"ABC")
        self.assertEqual(wrapped, b"\xee\xfd\x00\x00\x00\x03ABC\xff")

        dev = KoveProtocol.make_device_type_packet()
        self.assertEqual(dev, b"\x01\x17\x00\x00\x00\x04\x00\x00\x00\x02")

        hb = KoveProtocol.make_keepalive_packet()
        self.assertEqual(hb, b"\x02\x01\x00\x00\x00\x00")

        hdr = KoveProtocol.make_video_format_header(1280, 640)
        self.assertEqual(len(hdr), 69)
        self.assertEqual(hdr[1:8], b"android")
        w, h = struct.unpack(">HH", hdr[65:69])
        self.assertEqual((w, h), (1280, 640))

    def test_cluster_server_handshake_and_idr_gate(self) -> None:
        cfg = ClusterConfig(
            bind_host="127.0.0.1",
            control_port=0,
            heartbeat_port=0,
            video_port=0,
            heartbeat_interval_s=0.05,
            control_keepalive_interval_s=0.1,
        )
        srv = KoveClusterServer(cfg)
        connected = []
        video_active = []
        srv.on_cluster_connected = lambda ip: connected.append(ip)
        srv.on_video_active = lambda: video_active.append(True)
        srv.start()

        try:
            # 1. Connect control client
            ctrl_sock = socket.create_connection(("127.0.0.1", srv.control_port), timeout=2.0)
            hb_sock = socket.create_connection(("127.0.0.1", srv.heartbeat_port), timeout=2.0)
            vid_sock = socket.create_connection(("127.0.0.1", srv.video_port), timeout=2.0)

            ctrl_data = bytearray()
            ctrl_sock.settimeout(2.0)
            while b"CarPlay-Bridge" not in ctrl_data:
                chunk = ctrl_sock.recv(1024)
                if not chunk:
                    break
                ctrl_data.extend(chunk)
            self.assertIn(b'"func":"TUC"', ctrl_data)
            self.assertIn(b"CarPlay-Bridge", ctrl_data)

            hb_data = hb_sock.recv(6)
            self.assertEqual(hb_data, b"\x02\x01\x00\x00\x00\x00")

            # Video socket must first receive the 69-byte "android" 1280x640 header
            vid_hdr = vid_sock.recv(69)
            self.assertEqual(len(vid_hdr), 69)
            self.assertEqual(vid_hdr[1:8], b"android")

            # Pre-IDR P-frame must be dropped
            p_frame = b"\x00\x00\x00\x01\x41\x9a\x01\x02"
            srv.enqueue_h264_frame(p_frame, is_keyframe=False)
            time.sleep(0.05)

            # Enqueue IDR -> emitted cleanly, followed by subsequent P-frame
            idr_frame = b"\x00\x00\x00\x01\x67\x42\x00\x1f\x00\x00\x00\x01\x65\x88\x84"
            srv.enqueue_h264_frame(idr_frame, is_keyframe=True)
            srv.enqueue_h264_frame(p_frame, is_keyframe=False)

            received = bytearray()
            vid_sock.settimeout(2.0)
            while len(received) < len(idr_frame) + len(p_frame):
                chunk = vid_sock.recv(4096)
                if not chunk:
                    break
                received.extend(chunk)

            self.assertEqual(bytes(received), idr_frame + p_frame)
            self.assertTrue(len(connected) >= 1)
            self.assertEqual(video_active, [True])

            ctrl_sock.close()
            hb_sock.close()
            vid_sock.close()
        finally:
            srv.stop()


class GpioFsmTests(unittest.TestCase):
    def test_debounce_intercept_and_seamless_back_handover(self) -> None:
        clk = FakeClock()
        backend = MockGpioBackend()
        cfg = GpioConfig(
            debounce_ms=25,
            ok_long_press_ms=650,
            ok_double_click_ms=320,
            back_handover_ms=550,
            handover_cooldown_ms=150,
        )
        ctrl = GpioHandlebarController(cfg, backend=backend, clock=clk)
        actions: list[KeyEventAction] = []
        states: list[SystemState] = []
        ctrl.on_action = actions.append
        ctrl.on_state_changed = states.append
        ctrl.start(spawn_thread=False)

        # Initial fail-safe state must be OEM_PASSTHROUGH (0)
        self.assertEqual(ctrl.state, SystemState.OEM_PASSTHROUGH)
        self.assertEqual(backend.output_value, 0)

        # Short press in OEM_PASSTHROUGH must not emit CarPlay events
        backend.set_input_level(cfg.line_up, 0)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        backend.set_input_level(cfg.line_up, 1)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        self.assertEqual(actions, [])

        # Simulate cluster 15456 casting becoming active -> PhotoMOS switches HIGH (1)
        ctrl.set_casting_active(True)
        self.assertEqual(ctrl.state, SystemState.CARPLAY_INTERCEPT)
        self.assertEqual(backend.output_value, 1)

        # Bounce shorter than 25ms must be ignored completely
        backend.set_input_level(cfg.line_down, 0)
        ctrl.step()
        clk.advance(0.010)
        backend.set_input_level(cfg.line_down, 1)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        self.assertEqual(actions, [])

        # Valid DOWN press
        backend.set_input_level(cfg.line_down, 0)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        backend.set_input_level(cfg.line_down, 1)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        self.assertEqual(actions, [KeyEventAction.DOWN])

        # OK single short click emits after double-click window expires
        backend.set_input_level(cfg.line_ok, 0)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        backend.set_input_level(cfg.line_ok, 1)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        self.assertEqual(actions[-1], KeyEventAction.DOWN)  # still within 320ms window
        clk.advance(0.350)
        ctrl.step()
        self.assertEqual(actions[-1], KeyEventAction.OK_SHORT)

        # OK double click -> HOME
        for _ in range(2):
            backend.set_input_level(cfg.line_ok, 0)
            ctrl.step()
            clk.advance(0.030)
            ctrl.step()
            backend.set_input_level(cfg.line_ok, 1)
            ctrl.step()
            clk.advance(0.030)
            ctrl.step()
            clk.advance(0.050)
        self.assertEqual(actions[-1], KeyEventAction.HOME)

        # OK long press >= 650ms -> SIRI
        backend.set_input_level(cfg.line_ok, 0)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        clk.advance(0.700)
        ctrl.step()
        self.assertEqual(actions[-1], KeyEventAction.SIRI)
        backend.set_input_level(cfg.line_ok, 1)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()

        # BACK short press (< 550ms) -> BACK_SHORT while PhotoMOS stays open (1)
        backend.set_input_level(cfg.line_back, 0)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        clk.advance(0.200)
        ctrl.step()
        backend.set_input_level(cfg.line_back, 1)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        self.assertEqual(actions[-1], KeyEventAction.BACK_SHORT)
        self.assertEqual(backend.output_value, 1)

        # BACK hold >= 550ms -> Seamless Handover (PHOTOMOS drops to 0 WHILE finger still held)
        backend.set_input_level(cfg.line_back, 0)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        clk.advance(0.600)
        ctrl.step()
        self.assertEqual(ctrl.state, SystemState.OEM_PASSTHROUGH)
        self.assertEqual(backend.output_value, 0)
        self.assertEqual(actions[-1], KeyEventAction.HANDOVER_TO_OEM)

        # Releasing BACK during cooldown must not emit spurious BACK_SHORT
        prev_len = len(actions)
        backend.set_input_level(cfg.line_back, 1)
        ctrl.step()
        clk.advance(0.030)
        ctrl.step()
        self.assertEqual(len(actions), prev_len)

        # Closing enforces fail-safe 0
        ctrl.set_casting_active(True)
        self.assertEqual(backend.output_value, 1)
        ctrl.stop()
        self.assertTrue(backend.closed)
        self.assertEqual(backend.output_value, 0)

    def test_six_key_left_right_short_and_long_media(self) -> None:
        # 1. Default kove_450rr profile keeps LEFT/RIGHT disabled (only 4 inputs)
        kove_cfg = get_bike_profile("kove_450rr")
        kove_backend = MockGpioBackend()
        kove_ctrl = GpioHandlebarController(kove_cfg.gpio, backend=kove_backend)
        kove_ctrl.start(spawn_thread=False)
        self.assertEqual(set(kove_backend.inputs.keys()), {1, 2, 8, 9})
        kove_ctrl.stop()

        # 2. generic_6key profile claims reserved Pin 12 (line 3) & Pin 22 (line 17)
        clk = FakeClock()
        cfg_6 = get_bike_profile("generic_6key")
        backend_6 = MockGpioBackend()
        ctrl_6 = GpioHandlebarController(cfg_6.gpio, backend=backend_6, clock=clk)
        actions: list[KeyEventAction] = []
        ctrl_6.on_action = actions.append
        ctrl_6.start(spawn_thread=False)
        try:
            self.assertEqual(
                set(backend_6.inputs.keys()),
                {1, 2, 8, 9, RESERVED_LINE_LEFT, RESERVED_LINE_RIGHT},
            )
            ctrl_6.set_casting_active(True)

            # Short LEFT press -> LEFT
            backend_6.set_input_level(RESERVED_LINE_LEFT, 0)
            ctrl_6.step()
            clk.advance(0.030)
            ctrl_6.step()
            clk.advance(0.100)
            backend_6.set_input_level(RESERVED_LINE_LEFT, 1)
            ctrl_6.step()
            clk.advance(0.030)
            ctrl_6.step()
            self.assertEqual(actions[-1], KeyEventAction.LEFT)

            # Long LEFT hold >= 650ms -> PREV_TRACK
            backend_6.set_input_level(RESERVED_LINE_LEFT, 0)
            ctrl_6.step()
            clk.advance(0.030)
            ctrl_6.step()
            clk.advance(0.700)
            ctrl_6.step()
            self.assertEqual(actions[-1], KeyEventAction.PREV_TRACK)
            backend_6.set_input_level(RESERVED_LINE_LEFT, 1)
            ctrl_6.step()
            clk.advance(0.030)
            ctrl_6.step()

            # Short RIGHT press -> RIGHT
            backend_6.set_input_level(RESERVED_LINE_RIGHT, 0)
            ctrl_6.step()
            clk.advance(0.030)
            ctrl_6.step()
            clk.advance(0.100)
            backend_6.set_input_level(RESERVED_LINE_RIGHT, 1)
            ctrl_6.step()
            clk.advance(0.030)
            ctrl_6.step()
            self.assertEqual(actions[-1], KeyEventAction.RIGHT)

            # Long RIGHT hold >= 650ms -> NEXT_TRACK
            backend_6.set_input_level(RESERVED_LINE_RIGHT, 0)
            ctrl_6.step()
            clk.advance(0.030)
            ctrl_6.step()
            clk.advance(0.700)
            ctrl_6.step()
            self.assertEqual(actions[-1], KeyEventAction.NEXT_TRACK)
        finally:
            ctrl_6.stop()

    def test_auto_fullscreen_trigger_and_safety_interlocks(self) -> None:
        clk = FakeClock(initial=100.0)
        backend = MockGpioBackend()
        cfg = GpioConfig(
            debounce_ms=25,
            sim_trigger_duration_ms=1500,
            sim_trigger_quiet_window_s=3.0,
            back_handover_ms=550,
        )
        ctrl = GpioHandlebarController(cfg, backend=backend, clock=clk)
        ctrl.start(spawn_thread=False)
        try:
            # 1. Blocked if rider touched UP/OK within the last 3s
            backend.set_input_level(cfg.line_up, 0)
            ctrl.step()
            clk.advance(0.030)
            ctrl.step()
            backend.set_input_level(cfg.line_up, 1)
            ctrl.step()
            clk.advance(0.030)
            ctrl.step()

            allowed, reason = ctrl.can_auto_trigger_fullscreen()
            self.assertFalse(allowed)
            self.assertIn("rider_active", reason)
            self.assertFalse(ctrl.trigger_auto_fullscreen(force=False))
            self.assertEqual(backend.get_output_value(RESERVED_LINE_SIM_TRIGGER), 0)

            # 2. Once rider is idle >= 3s, auto-trigger fires HIGH for 1500ms and auto-releases
            clk.advance(3.5)
            self.assertTrue(ctrl.trigger_auto_fullscreen(force=False))
            self.assertTrue(ctrl.sim_trigger_active)
            self.assertEqual(backend.get_output_value(RESERVED_LINE_SIM_TRIGGER), 1)

            # Only allowed once per boot
            self.assertFalse(ctrl.trigger_auto_fullscreen(force=False))

            # Advance past 1500ms -> automatically drops back to 0
            clk.advance(1.55)
            ctrl.step()
            self.assertFalse(ctrl.sim_trigger_active)
            self.assertEqual(backend.get_output_value(RESERVED_LINE_SIM_TRIGGER), 0)

            # 3. Force trigger is cancelled IMMEDIATELY once 15456 video opens
            self.assertTrue(ctrl.trigger_auto_fullscreen(duration_ms=1500, force=True))
            self.assertEqual(backend.get_output_value(RESERVED_LINE_SIM_TRIGGER), 1)
            ctrl.set_casting_active(True)
            self.assertFalse(ctrl.sim_trigger_active)
            self.assertEqual(backend.get_output_value(RESERVED_LINE_SIM_TRIGGER), 0)

            # 4. Manual exit via holding BACK >= 550ms locks auto-trigger permanently for this ride
            backend.set_input_level(cfg.line_back, 0)
            ctrl.step()
            clk.advance(0.030)
            ctrl.step()
            clk.advance(0.600)
            ctrl.step()
            self.assertTrue(ctrl.manual_exit_locked)
            ctrl.set_casting_active(False)
            allowed2, reason2 = ctrl.can_auto_trigger_fullscreen()
            self.assertFalse(allowed2)
            self.assertEqual(reason2, "manual_exit_locked")
        finally:
            ctrl.stop()
            self.assertEqual(backend.get_output_value(RESERVED_LINE_SIM_TRIGGER), 0)
            self.assertEqual(backend.get_output_value(cfg.line_photomos_ctrl), 0)

    def test_six_key_bridge_and_carlife_mappings(self) -> None:
        from relay.carlife_receiver import ACTION_TO_CARLIFE_KEYCODE
        from relay.carplay_bridge import ACTION_TO_CARPLAY_COMMAND

        self.assertEqual(ACTION_TO_CARLIFE_KEYCODE[KeyEventAction.LEFT], KEYCODE_DPAD_LEFT)
        self.assertEqual(ACTION_TO_CARLIFE_KEYCODE[KeyEventAction.RIGHT], KEYCODE_DPAD_RIGHT)
        self.assertEqual(ACTION_TO_CARLIFE_KEYCODE[KeyEventAction.PREV_TRACK], KEYCODE_MEDIA_PREVIOUS)
        self.assertEqual(ACTION_TO_CARLIFE_KEYCODE[KeyEventAction.NEXT_TRACK], KEYCODE_MEDIA_NEXT)

        self.assertEqual(ACTION_TO_CARPLAY_COMMAND[KeyEventAction.LEFT], {"cmd": "knob_left"})
        self.assertEqual(ACTION_TO_CARPLAY_COMMAND[KeyEventAction.RIGHT], {"cmd": "knob_right"})
        self.assertEqual(ACTION_TO_CARPLAY_COMMAND[KeyEventAction.PREV_TRACK], {"cmd": "media_prev"})
        self.assertEqual(ACTION_TO_CARPLAY_COMMAND[KeyEventAction.NEXT_TRACK], {"cmd": "media_next"})

    def test_rapid_key_taps_instant_ok_and_async_dispatch(self) -> None:
        clk = FakeClock(initial=10.0)
        backend = MockGpioBackend()
        cfg = GpioConfig(debounce_ms=15, ok_double_click_ms=220)
        ctrl = GpioHandlebarController(cfg, backend=backend, clock=clk)
        actions: list[KeyEventAction] = []
        ctrl.on_action = actions.append
        ctrl.start(spawn_thread=False)
        try:
            ctrl.set_casting_active(True)
            # Rapid 5 consecutive DOWN presses spaced 60ms apart must ALL register (zero swallowed!)
            for _ in range(5):
                backend.set_input_level(cfg.line_down, 0)
                ctrl.step()
                clk.advance(0.020)
                ctrl.step()
                backend.set_input_level(cfg.line_down, 1)
                ctrl.step()
                clk.advance(0.020)
                ctrl.step()
                clk.advance(0.020)
            self.assertEqual(actions, [KeyEventAction.DOWN] * 5)

            # With OK double-click disabled (Launcher UI mode), OK_SHORT emits IMMEDIATELY on release (0ms wait)
            ctrl.set_ok_double_click_enabled(False)
            backend.set_input_level(cfg.line_ok, 0)
            ctrl.step()
            clk.advance(0.020)
            ctrl.step()
            backend.set_input_level(cfg.line_ok, 1)
            ctrl.step()
            clk.advance(0.020)
            ctrl.step()
            self.assertEqual(actions[-1], KeyEventAction.OK_SHORT)
        finally:
            ctrl.stop()

    def test_video_pipeline_cached_idr_replay_and_static_flush(self) -> None:
        # 1. Static trailing IDR flushed cleanly via AnnexBNaluParser.flush()
        parser = AnnexBNaluParser()
        sps = b"\x00\x00\x00\x01\x67\x42\x00\x1e"
        pps = b"\x00\x00\x00\x01\x68\xce\x3c\x80"
        idr = b"\x00\x00\x00\x01\x65\x88\x84\x21"
        self.assertEqual(parser.feed(sps + pps + idr), [])
        self.assertTrue(parser.has_pending())
        flushed = parser.flush()
        self.assertEqual(flushed, [(sps + pps + idr, True)])
        self.assertFalse(parser.has_pending())

        # 2. Late-joining cluster 15456 immediately receives cached CarPlay SPS/PPS+IDR
        emitted: list[tuple[bytes, bool]] = []
        pipe = RkMppVideoPipeline(
            ClusterConfig(),
            on_encoded_frame=lambda data, is_key: emitted.append((data, is_key)),
            backend_mode="passthrough",
        )
        pipe.set_cluster_active(False)
        pipe.start()
        try:
            # Phone connects BEFORE cluster enters fullscreen -> caches SPS/PPS + IDR without emitting
            pipe.push_h264(sps + pps)
            pipe.push_h264(idr)
            self.assertEqual(emitted, [])
            stats = pipe.get_stats()
            self.assertTrue(stats["has_sps_pps"])
            self.assertTrue(stats["has_idr"])

            # Auto-fullscreen opens cluster 15456 -> cached SPS/PPS+IDR replayed immediately!
            pipe.set_cluster_active(True, force_restart=True)
            self.assertEqual(emitted, [(sps + pps + idr, True)])
        finally:
            pipe.stop()

    def test_450rr_trim_profiles_night_mode_car_ui_return_and_data_persist(self) -> None:
        from relay.config import get_bike_profile_meta
        from relay.persist import sync_dir_to_overlay_lower, sync_file_to_overlay_lower
        from relay.state_store import resolve_night_mode

        # 1. Verify SiQi 450RR avoids right ECO/Gear badge, while EasyConn/Kove trims do NOT
        siqi = get_bike_profile_meta("kove_450rr")
        self.assertTrue(siqi.avoid_right_gear_badge)
        self.assertEqual((siqi.cluster_protocol, siqi.viewport_top, siqi.viewport_height), ("thinkerride", 78, 484))
        perf = get_bike_profile_meta("kove_450rr_perf")
        self.assertFalse(perf.avoid_right_gear_badge)
        self.assertEqual((perf.cluster_protocol, perf.viewport_top, perf.viewport_height), ("easyconn", 65, 510))
        iom1 = get_bike_profile_meta("kove_450rr_iom1")
        self.assertFalse(iom1.avoid_right_gear_badge)
        self.assertEqual((iom1.cluster_protocol, iom1.viewport_top, iom1.viewport_height), ("easyconn", 0, 640))
        kove_app = get_bike_profile_meta("kove_450rr_kove")
        self.assertFalse(kove_app.avoid_right_gear_badge)
        self.assertEqual((kove_app.cluster_protocol, kove_app.viewport_top, kove_app.viewport_height), ("erya", 0, 640))
        from relay.config import BIKE_PROFILE_ORDER
        self.assertEqual(
            BIKE_PROFILE_ORDER,
            ("kove_450rr", "kove_450rr_perf", "kove_450rr_iom1", "kove_450rr_kove"),
        )

        # 2. Verify Night Mode resolution (day / night / auto time boundaries)
        self.assertTrue(resolve_night_mode("night"))
        self.assertFalse(resolve_night_mode("day"))
        self.assertFalse(resolve_night_mode("auto", time.strptime("2026-12-05 12:00", "%Y-%m-%d %H:%M")))
        self.assertTrue(resolve_night_mode("auto", time.strptime("2026-12-05 20:15", "%Y-%m-%d %H:%M")))
        self.assertTrue(resolve_night_mode("auto", time.strptime("2026-12-05 05:30", "%Y-%m-%d %H:%M")))

        # 3. Verify Settings cycling night_mode + bike_profile updates state cleanly
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            st = StateStore(str(root / "state.json"))
            ui = ClusterLauncherUI(st, ClusterConfig())
            ui.handle_action(KeyEventAction.DOWN)  # carlife
            ui.handle_action(KeyEventAction.DOWN)  # settings
            ui.handle_action(KeyEventAction.OK_SHORT)  # enter settings (row 0 = auto_full)
            ui.handle_action(KeyEventAction.DOWN)  # row 1 = headset
            ui.handle_action(KeyEventAction.DOWN)  # row 2 = night_mode
            ui.handle_action(KeyEventAction.OK_SHORT)  # auto -> night
            self.assertEqual(st.snapshot().night_mode, "night")
            ui.handle_action(KeyEventAction.DOWN)  # row 3 = bike_profile
            ui.handle_action(KeyEventAction.OK_SHORT)  # kove_450rr -> kove_450rr_perf
            snap = st.snapshot()
            self.assertEqual(snap.bike_profile, "kove_450rr_perf")
            self.assertEqual(snap.cluster_protocol, "easyconn")
            self.assertEqual((snap.viewport_top, snap.viewport_height), (65, 510))

            # 4. Verify dedicated /data persistence helper mirrors file & directory atomically
            data_persist = root / "data_persist"
            sample_file = root / "state.json"
            self.assertTrue(sync_file_to_overlay_lower(sample_file, data_root=data_persist))
            mirrored_file = data_persist / str(sample_file.resolve()).lstrip("/")
            self.assertEqual(mirrored_file.read_bytes(), sample_file.read_bytes())

            bt_dir = root / "bt_sample"
            (bt_dir / "dev1").mkdir(parents=True)
            (bt_dir / "dev1" / "info").write_text("Trusted=true\n", encoding="utf-8")
            self.assertTrue(sync_dir_to_overlay_lower(bt_dir, data_root=data_persist))
            mirrored_info = data_persist / str((bt_dir / "dev1" / "info").resolve()).lstrip("/")
            self.assertEqual(mirrored_info.read_text(encoding="utf-8"), "Trusted=true\n")

            # 5. Verify CarPlay KOVE OEM icon (requestUI) overlay enter & resume flow on daemon
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(enabled=False),
                state_file=str(root / "daemon_state.json"),
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)
            daemon._is_carplay_active = lambda: True  # type: ignore[method-assign]
            daemon._on_car_ui_requested()
            self.assertTrue(daemon._launcher_overlay_active)
            self.assertFalse(daemon._is_phone_view_active())
            self.assertEqual(daemon.launcher.page, "home")
            # Pressing OK on CarPlay card resumes CarPlay immediately
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            self.assertFalse(daemon._launcher_overlay_active)
            self.assertTrue(daemon._is_phone_view_active())

    def test_v101_low_latency_gpio_aud_and_passthrough_mode(self) -> None:
        # 1. Launcher mode fires OK immediately on falling edge (~6ms) without release double-fire
        clk = FakeClock()
        backend = MockGpioBackend()
        cfg = GpioConfig(debounce_ms=6)
        ctrl = GpioHandlebarController(cfg, backend=backend, clock=clk)
        actions: list[KeyEventAction] = []
        ctrl.on_action = actions.append
        ctrl.start(spawn_thread=False)
        ctrl.set_casting_active(True)
        ctrl.set_ok_double_click_enabled(False)
        ctrl.set_launcher_mode(True)

        backend.set_input_level(cfg.line_ok, 0)
        ctrl.step()
        clk.advance(0.007)
        ctrl.step()
        self.assertEqual(actions, [KeyEventAction.OK_SHORT])  # Fired BEFORE release!

        backend.set_input_level(cfg.line_ok, 1)
        ctrl.step()
        clk.advance(0.010)
        ctrl.step()
        self.assertEqual(actions, [KeyEventAction.OK_SHORT])  # No duplicate on release!

        # Switching to phone view restores release-based OK (preserving long-press Siri) with 0ms double-click wait
        ctrl.set_launcher_mode(False)
        backend.set_input_level(cfg.line_ok, 0)
        ctrl.step()
        clk.advance(0.007)
        ctrl.step()
        self.assertEqual(len(actions), 1)  # Still waiting for release/hold
        backend.set_input_level(cfg.line_ok, 1)
        ctrl.step()
        clk.advance(0.007)
        ctrl.step()
        self.assertEqual(actions, [KeyEventAction.OK_SHORT, KeyEventAction.OK_SHORT])  # Instant on release!

        # 2. AnnexBNaluParser fast scanner strips internal AUD (type 9) cleanly and keeps SPS+PPS+IDR + P
        parser = AnnexBNaluParser()
        sample = (
            b"\x00\x00\x00\x01\x67\x42\x00\x1f"
            b"\x00\x00\x00\x01\x68\xce\x3c\x80"
            b"\x00\x00\x00\x01\x65\x88\x84"
            b"\x00\x00\x00\x01\x09\xf0"
            b"\x00\x00\x00\x01\x41\x9a\x01"
            b"\x00\x00\x00\x01\x09\xf0"
        )
        out = parser.feed(sample) + parser.flush()
        self.assertEqual(len(out), 2)
        self.assertTrue(out[0][1])
        self.assertFalse(out[1][1])
        self.assertNotIn(b"\x09\xf0", out[0][0])
        self.assertNotIn(b"\x09\xf0", out[1][0])

        # 2b. Multi-slice libx264 (`sliced-threads=1`) MUST reassemble ALL 4 slices of IDR & P into 1 intact AU each!
        ms_parser = AnnexBNaluParser()
        aud_i = b"\x00\x00\x00\x01\x09\x10"
        aud_p = b"\x00\x00\x00\x01\x09\x30"
        sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
        pps = b"\x00\x00\x00\x01\x68\xce\x3c\x80"
        idr_s1 = b"\x00\x00\x00\x01\x65\x88\x11"  # first_mb_in_slice=0 (0x88 & 0x80 != 0)
        idr_s2 = b"\x00\x00\x00\x01\x65\x04\x22"  # first_mb_in_slice>0 (0x04 & 0x80 == 0)
        idr_s3 = b"\x00\x00\x00\x01\x65\x02\x33"
        idr_s4 = b"\x00\x00\x00\x01\x65\x01\x44"
        p_s1 = b"\x00\x00\x00\x01\x41\x9a\x11"    # first_mb_in_slice=0 (0x9a & 0x80 != 0)
        p_s2 = b"\x00\x00\x00\x01\x41\x04\x22"    # continuation slice
        p_s3 = b"\x00\x00\x00\x01\x41\x02\x33"
        p_s4 = b"\x00\x00\x00\x01\x41\x01\x44"
        ms_out = ms_parser.feed(aud_i + sps + pps + idr_s1 + idr_s2 + idr_s3 + idr_s4 + aud_p + p_s1 + p_s2 + p_s3 + p_s4) + ms_parser.flush()
        self.assertEqual(len(ms_out), 2)
        self.assertEqual(ms_out[0], (sps + pps + idr_s1 + idr_s2 + idr_s3 + idr_s4, True))
        self.assertEqual(ms_out[1], (p_s1 + p_s2 + p_s3 + p_s4, False))
        # Also test WITHOUT AUD (pure first_mb_in_slice==0 boundary detection)
        ms_parser2 = AnnexBNaluParser()
        ms_out2 = ms_parser2.feed(sps + pps + idr_s1 + idr_s2 + idr_s3 + idr_s4 + p_s1 + p_s2 + p_s3 + p_s4) + ms_parser2.flush()
        self.assertEqual(len(ms_out2), 2)
        self.assertEqual(ms_out2[0], (sps + pps + idr_s1 + idr_s2 + idr_s3 + idr_s4, True))
        self.assertEqual(ms_out2[1], (p_s1 + p_s2 + p_s3 + p_s4, False))

        # 3. Launcher 5-frame burst picture counter
        idr_c, pic_c = ClusterLauncherUI._count_picture_nalus(
            b"\x00\x00\x00\x01\x67\x42\x00\x00\x00\x01\x68\xce"
            b"\x00\x00\x00\x01\x65\x88"
            + b"\x00\x00\x00\x01\x41\x9a" * 4
        )
        self.assertEqual((idr_c, pic_c), (1, 5))

        # 4. Passthrough CarPlay /info geometry emits exact safeArea matching 450RR cluster viewport
        pt_cfg = CarPlayEngineConfig(
            width=1280,
            height=640,
            safe_area_top=78,
            safe_area_bottom=78,
            corner_masks=False,
        )
        info = CarPlayInfoBuilder.build(pt_cfg, "B0:06:EC:2E:C5:1E")
        disp = info["displays"][0]
        self.assertEqual((disp["widthPixels"], disp["heightPixels"]), (1280, 640))
        self.assertNotIn("cornerMasks", disp)
        sa = disp["viewAreas"][0]["safeArea"]
        self.assertEqual(sa["originYPixels"], 78)
        self.assertEqual(sa["heightPixels"], 484)
        self.assertTrue(sa["drawUIOutsideSafeArea"])

        # 5. ffmpeg_x264 command uses single-thread slice decoding + genpts + fps_mode passthrough (no discardcorrupt)
        emitted: list[tuple[bytes, bool]] = []
        vp = RkMppVideoPipeline(ClusterConfig(), lambda d, k: emitted.append((d, k)), backend_mode="ffmpeg_x264")
        cmd = vp._build_command("ffmpeg_x264")
        i_idx = cmd.index("-i")
        self.assertIn("-threads", cmd[:i_idx])
        self.assertEqual(cmd[cmd[:i_idx].index("-threads") + 1], "1")
        self.assertIn("-thread_type", cmd[:i_idx])
        self.assertIn("-framerate", cmd[:i_idx])
        self.assertIn("-fps_mode", cmd)
        self.assertEqual(cmd[cmd.index("-fps_mode") + 1], "passthrough")
        fflags_val = cmd[cmd[:i_idx].index("-fflags") + 1]
        self.assertNotIn("flush_packets", fflags_val)
        self.assertNotIn("discardcorrupt", fflags_val)
        self.assertIn("genpts", fflags_val)
        self.assertIn("fast", cmd[cmd[:i_idx].index("-flags2") + 1])
        self.assertNotIn("showall", cmd[cmd[:i_idx].index("-flags2") + 1])

        # Verify _enqueue_nonblocking NEVER drops initial SPS/PPS or IDR even under heavy P-frame startup burst!
        sps_chunk = b"\x00\x00\x00\x01\x67\x42\x00\x1f\x00\x00\x00\x01\x68\xce\x3c\x80"
        idr_chunk = b"\x00\x00\x00\x01\x65\x88\x84\x21"
        vp._enqueue_nonblocking(sps_chunk, is_keyframe=False, is_critical=True)
        vp._enqueue_nonblocking(idr_chunk, is_keyframe=True, is_critical=True)
        for idx in range(30):
            vp._enqueue_nonblocking(b"\x00\x00\x00\x01\x41\x9a" + bytes([idx]), is_keyframe=False, is_critical=False)
        queued_chunks = []
        while not vp._in_queue.empty():
            queued_chunks.append(vp._in_queue.get_nowait()[0])
        self.assertEqual(queued_chunks[:2], [sps_chunk, idr_chunk])

        vp.start()
        try:
            vp.set_passthrough_mode(True)
            vp.push_h264(b"\x00\x00\x00\x01\x67\x42\x00\x00\x00\x01\x68\xce", complete_au=True)
            vp.push_h264(b"\x00\x00\x00\x01\x65\x88\x84", complete_au=True)
            vp.push_h264(b"\x00\x00\x00\x01\x41\x9a\x01", complete_au=True)
            self.assertEqual(len(emitted), 2)
            self.assertTrue(emitted[0][1])
            self.assertFalse(emitted[1][1])
        finally:
            vp.stop()

        # 6. StateStore video_mode persistence & Launcher Settings toggle (row 4 = video_mode)
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(str(Path(tmp) / "state.json"))
            self.assertEqual(store.snapshot().video_mode, "transcode")
            ui = ClusterLauncherUI(store)
            ui.handle_action(KeyEventAction.DOWN)  # CarLife
            ui.handle_action(KeyEventAction.DOWN)  # Settings
            ui.handle_action(KeyEventAction.OK_SHORT)  # enter Settings (row 0 = auto_full)
            for _ in range(4):
                ui.handle_action(KeyEventAction.DOWN)  # row 4 = video_mode
            ui.handle_action(KeyEventAction.OK_SHORT)  # toggle -> passthrough
            self.assertEqual(store.snapshot().video_mode, "passthrough")

    def test_negative_signed_int64_stream_connection_id_and_overlayfs_exdev_safe_ota(self) -> None:
        import plistlib
        from relay.carplay_engine import ScreenStream

        # 1. Exact negative signed int64 connID from real iPhone 15 Pro on-bike log:
        #    -3913635904407125619 == uint64 14533108169302426000 (0xc9b036b98462c44d)
        neg_cid = -3913635904407125619
        unsigned_cid = neg_cid & 0xFFFFFFFFFFFFFFFF
        self.assertEqual(unsigned_cid, 14533108169302425997)

        # Confirm plistlib binary round-trip preserves MSB=1 64-bit integer as negative in Python
        encoded_plist = plistlib.dumps({"streamConnectionID": neg_cid}, fmt=plistlib.FMT_BINARY)
        decoded_cid = plistlib.loads(encoded_plist)["streamConnectionID"]
        self.assertEqual(decoded_cid, neg_cid)

        if HAS_CRYPTOGRAPHY:
            from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

            secret = b"\x42" * 32
            # iPhone derives key with unsigned uint64 decimal string
            iphone_key = hkdf_sha512(secret, f"DataStream-Salt{unsigned_cid}", "DataStream-Output-Encryption-Key")
            stream = ScreenStream(secret, decoded_cid)
            idr_nal = b"\x65\x88\x84\x21\xaa\xbb"
            avcc_frame = struct.pack(">I", len(idr_nal)) + idr_nal
            hdr = struct.pack("<IB", len(avcc_frame) + 16, 0) + bytes(123)
            ct = ChaCha20Poly1305(iphone_key).encrypt(counter_nonce(0), avcc_frame, hdr)
            out = stream.append(hdr + ct)
            self.assertEqual(out, [b"\x00\x00\x00\x01" + idr_nal])

        # 2. Verify OtaManager._copy_tree_into NEVER calls Path.rename on directories (OverlayFS EXDEV safe!)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            src = root / "src"
            dst = root / "dst"
            (src / "relay").mkdir(parents=True)
            (src / "relay" / "main.py").write_text("# new v1.0.0\n", encoding="utf-8")
            (dst / "relay").mkdir(parents=True)
            (dst / "relay" / "main.py").write_text("# old v1.2.0\n", encoding="utf-8")
            (dst / "relay" / "obsolete.py").write_text("# removed\n", encoding="utf-8")

            orig_rename = Path.rename

            def guard_no_dir_rename(self_p: Path, target: Path) -> Path:
                if self_p.is_dir():
                    raise OSError(18, "Invalid cross-device link (simulated OverlayFS EXDEV)")
                return orig_rename(self_p, target)

            Path.rename = guard_no_dir_rename  # type: ignore[method-assign]
            try:
                OtaManager._copy_tree_into(src, dst, "1.0.0")
            finally:
                Path.rename = orig_rename  # type: ignore[method-assign]

            self.assertEqual((dst / "relay" / "main.py").read_text(encoding="utf-8"), "# new v1.0.0\n")
            self.assertFalse((dst / "relay" / "obsolete.py").exists())
            self.assertEqual((dst / "VERSION").read_text(encoding="utf-8").strip(), "1.0.0")


class VideoAndPhoneProtocolTests(unittest.TestCase):
    def test_annexb_nalu_parser_splits_and_bundles_sps_pps_with_idr(self) -> None:
        parser = AnnexBNaluParser()
        sps = b"\x00\x00\x00\x01\x67\x42\x00\x1e"
        pps = b"\x00\x00\x00\x01\x68\xce\x3c\x80"
        idr = b"\x00\x00\x00\x01\x65\x88\x84\x21"
        p = b"\x00\x00\x01\x41\x9a\x22\x33"
        next_sps = b"\x00\x00\x00\x01\x67\x00"

        # Split awkwardly across chunks
        out1 = parser.feed(sps[:5])
        self.assertEqual(out1, [])
        out2 = parser.feed(sps[5:] + pps + idr + p + next_sps)
        self.assertEqual(len(out2), 2)
        self.assertEqual(out2[0], (sps + pps + idr, True))
        self.assertEqual(out2[1], (p, False))

    def test_carlife_receiver_handshake_video_and_hardkey(self) -> None:
        cfg = CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0)
        got_video: list[bytes] = []
        rx = CarLifeReceiver(cfg, on_video_h264=got_video.append)
        rx.start()
        try:
            cmd = socket.create_connection(("127.0.0.1", rx.control_port), timeout=2.0)
            vid = socket.create_connection(("127.0.0.1", rx.video_port), timeout=2.0)
            touch = socket.create_connection(("127.0.0.1", rx.touch_port), timeout=2.0)

            # Read HU protocol version + HU_INFO + VIDEO_ENCODER_INIT packets
            buf = cmd.recv(2048)
            svc_types: list[int] = []
            offset = 0
            while offset + 8 <= len(buf):
                length, _res, svc = struct.unpack(">HHI", buf[offset : offset + 8])
                svc_types.append(svc)
                if svc == MSG_CMD_VIDEO_ENCODER_INIT:
                    enc_fields = MiniProtobuf.decode(buf[offset + 8 : offset + 8 + length])
                    self.assertEqual(enc_fields[1][0], 1280)
                    self.assertEqual(enc_fields[2][0], 480)
                    self.assertEqual(enc_fields[3][0], 30)
                offset += 8 + length

            self.assertIn(MSG_CMD_HU_PROTOCOL_VERSION, svc_types)
            self.assertIn(MSG_CMD_HU_INFO, svc_types)
            self.assertIn(MSG_CMD_VIDEO_ENCODER_INIT, svc_types)

            # Stream CarLife 12-byte media frame to video port
            h264_chunk = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
            vid.sendall(pack_media_message(0x00020001, h264_chunk, timestamp_ms=42))
            deadline = time.monotonic() + 1.5
            while not got_video and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(got_video, [h264_chunk])

            # Inject handlebar DOWN key -> verify protobuf keycode arrives on touch port
            self.assertTrue(rx.send_key_action(KeyEventAction.DOWN))
            touch_pkt = touch.recv(64)
            tlen, _tres, tsvc = struct.unpack(">HHI", touch_pkt[:8])
            self.assertEqual(tsvc, MSG_TOUCH_CAR_HARD_KEY_CODE)
            tfields = MiniProtobuf.decode(touch_pkt[8 : 8 + tlen])
            self.assertEqual(tfields[1][0], KEYCODE_DPAD_DOWN)

            cmd.close()
            vid.close()
            touch.close()
        finally:
            rx.stop()

    def test_launcher_ui_navigation_persistence_and_framebuffer(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = str(Path(tmpdir) / "state.json")
            store = StateStore(state_path)
            forgot: list[bool] = []
            launcher = ClusterLauncherUI(
                store,
                ClusterConfig(),
                on_forget_phone=lambda: forgot.append(True),
            )

            # Home screen: 3 cards (0=CarPlay, 1=CarLife, 2=Settings)
            # Pressing OK on CarPlay / CarLife while disconnected enters the connection guide page
            self.assertEqual(launcher.page, "home")
            self.assertTrue(launcher.handle_action(KeyEventAction.OK_SHORT))
            self.assertEqual(store.snapshot().active_mode, "carplay")
            self.assertEqual(launcher.page, "guide_carplay")
            self.assertTrue(launcher.handle_action(KeyEventAction.BACK_SHORT))
            self.assertEqual(launcher.page, "home")

            # Move to CarLife (idx 1) and select -> enters CarLife connection guide
            launcher.handle_action(KeyEventAction.DOWN)
            self.assertEqual(launcher.cursor, 1)
            launcher.handle_action(KeyEventAction.OK_SHORT)
            self.assertEqual(store.snapshot().active_mode, "carlife")
            self.assertEqual(launcher.page, "guide_carlife")
            launcher.handle_action(KeyEventAction.OK_SHORT)  # OK on guide also returns home
            self.assertEqual(launcher.page, "home")

            # Move to Settings (idx 2) and enter Settings page
            launcher.handle_action(KeyEventAction.DOWN)
            self.assertEqual(launcher.cursor, 2)
            launcher.handle_action(KeyEventAction.OK_SHORT)
            self.assertEqual(launcher.page, "settings")

            # Row 0 in Settings is auto_full -> toggle OFF
            launcher.handle_action(KeyEventAction.OK_SHORT)
            self.assertFalse(store.snapshot().auto_fullscreen_enabled)

            # BACK_SHORT exits Settings cleanly back to 3-card Home
            launcher.handle_action(KeyEventAction.BACK_SHORT)
            self.assertEqual(launcher.page, "home")

            # Reload from disk to confirm persistence
            reloaded = StateStore(state_path).snapshot()
            self.assertEqual(reloaded.active_mode, "carlife")
            self.assertFalse(reloaded.auto_fullscreen_enabled)

            # Verify framebuffer geometry: pure black outside y=78..562 and visible UI inside
            rgb = launcher.render_rgb24(cluster_connected=True, phone_status="WAIT CARPLAY")
            w, h = 1280, 640
            self.assertEqual(len(rgb), w * h * 3)
            self.assertEqual(set(rgb[: 78 * w * 3]), {0})
            self.assertEqual(set(rgb[562 * w * 3 :]), {0})
            safe_band = rgb[78 * w * 3 : 562 * w * 3]
            self.assertGreater(max(safe_band), 150)

    def test_wifi_manager_and_ota_upgrade_rollback(self) -> None:
        import tarfile

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            wpa_path = root / "wpa_supplicant.conf"
            wpa_path.write_text(
                'ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev\n'
                'update_config=1\ncountry=CN\n\n'
                'network={\n    ssid="63-1"\n    key_mgmt=WPA-PSK\n    psk=0fc40b25b6f3b108aed6873629450bacf4c1f35bac9ecfb134b094d6c8d2f993\n    priority=1\n}\n',
                encoding="utf-8",
            )
            calls: list[list[str]] = []

            def fake_cmd(cmd: list[str], _timeout: float) -> tuple[int, str]:
                calls.append(cmd)
                if cmd[-1] == "status":
                    return 0, "ssid=63-1\nwpa_state=COMPLETED\nip_address=192.168.10.120\n"
                if cmd[-1] == "scan":
                    return 0, "OK\n"
                if cmd[-1] == "scan_results":
                    return (
                        0,
                        "bssid / frequency / signal level / flags / ssid\n"
                        "aa:bb:cc:dd:ee:01\t2412\t-45\t[WPA2-PSK-CCMP]\tKOVE-450RR-DASH\n"
                        "aa:bb:cc:dd:ee:02\t5180\t-30\t[WPA2-PSK-CCMP]\tKOVE\n",
                    )
                return 0, "OK\n"

            wm = BikeWifiManager(wpa_conf_path=str(wpa_path), run_cmd=fake_cmd)
            st = wm.get_status()
            self.assertTrue(st["connected"])
            self.assertEqual(st["ssid"], "63-1")
            scanned = wm.scan()
            self.assertEqual([s["ssid"] for s in scanned], ["KOVE-450RR-DASH"])  # own KOVE AP filtered out

            # Add cluster Wi-Fi while preserving home 63-1
            wm.connect("KOVE-450RR-DASH", "88888888")
            _hdr, nets = parse_wpa_supplicant_conf(wpa_path.read_text(encoding="utf-8"))
            by_ssid = {n.ssid: n for n in nets}
            self.assertIn("63-1", by_ssid)
            self.assertIn("KOVE-450RR-DASH", by_ssid)
            self.assertGreater(by_ssid["KOVE-450RR-DASH"].priority, by_ssid["63-1"].priority)
            rendered = render_wpa_supplicant_conf(_hdr, nets)
            self.assertIn('ssid="KOVE-450RR-DASH"', rendered)
            self.assertIn("psk=0fc40b25b6f3b108aed6873629450bacf4c1f35bac9ecfb134b094d6c8d2f993", rendered)
            self.assertFalse(next(s for s in wm.list_saved_networks() if s["ssid"] == "63-1")["open"])

            # OTA end-to-end: build real verified .ota.tar.gz -> apply -> rollback
            install_dir = root / "opt_siqi"
            backup_dir = root / "ota_bak"
            (install_dir / "relay").mkdir(parents=True)
            (install_dir / "relay" / "main.py").write_text("# v1.0.0\n", encoding="utf-8")
            (install_dir / "VERSION").write_text("1.0.0\n", encoding="utf-8")

            from tools.build_ota import build_ota

            ota_file = root / "test.ota.tar.gz"
            build_ota(PROJECT_ROOT, ota_file, "1.2.1", "unit-test release")
            restarted: list[bool] = []
            ota = OtaManager(
                install_dir=str(install_dir),
                backup_dir=str(backup_dir),
                restart_fn=lambda: restarted.append(True),
            )
            res = ota.apply_archive(ota_file.read_bytes(), filename=ota_file.name)
            self.assertTrue(res["ok"])
            self.assertEqual(res["version"], "1.2.1")
            self.assertEqual(ota.current_version(), "1.2.1")
            self.assertTrue(ota.get_status()["has_backup"])
            self.assertEqual(ota.backup_version(), "1.0.0")

            # Reject path traversal OTA cleanly
            bad_tar = root / "bad.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                import io as _io

                ti = tarfile.TarInfo(name="../evil.py")
                ti.size = 4
                tf.addfile(ti, _io.BytesIO(b"pass"))
            with self.assertRaises(ValueError):
                ota.apply_archive(bad_tar.read_bytes(), filename="bad.tar.gz")

            # Rollback back to 1.0.0
            rb = ota.rollback()
            self.assertTrue(rb["ok"])
            self.assertEqual(ota.current_version(), "1.0.0")

            # HotspotManager validation & live config patch
            hostapd_f = root / "hostapd.conf"
            hostapd_f.write_text("ssid=KOVE\nwpa_passphrase=12345678\n", encoding="utf-8")
            bt_f = root / "main.conf"
            bt_f.write_text("#Name = KOVE\nClass = 0x200408\n", encoding="utf-8")
            st_store = StateStore(str(root / "state.json"))
            hs_restarted: list[bool] = []
            hm = HotspotManager(
                st_store,
                hostapd_conf=str(hostapd_f),
                bt_main_conf=str(bt_f),
                apply_restart_fn=lambda: hs_restarted.append(True),
            )
            hres = hm.update_hotspot("KOVE-88", "87654321")
            self.assertTrue(hres["ok"])
            self.assertIn("ssid=KOVE-88", hostapd_f.read_text(encoding="utf-8"))
            self.assertIn("wpa_passphrase=87654321", hostapd_f.read_text(encoding="utf-8"))
            self.assertIn("Name = KOVE-88", bt_f.read_text(encoding="utf-8"))
            self.assertEqual(st_store.snapshot().box_name, "KOVE-88")

            # Also verify main.conf without an existing Name line inserts Name under [General]
            bt_f.write_text("[General]\nClass = 0x200408\n", encoding="utf-8")
            hm.update_hotspot("KOVE-99", "87654321")
            bt_text = bt_f.read_text(encoding="utf-8")
            self.assertIn("[General]\nName = KOVE-99\n", bt_text)

            # Handlebar UP + DOWN 3s combo -> RESET_BT_PAIRING
            clk = FakeClock(initial=50.0)
            backend = MockGpioBackend()
            ctrl = GpioHandlebarController(GpioConfig(debounce_ms=25, combo_reset_bt_ms=3000), backend=backend, clock=clk)
            acts: list[KeyEventAction] = []
            ctrl.on_action = acts.append
            ctrl.start(spawn_thread=False)
            try:
                backend.set_input_level(ctrl.config.line_up, 0)
                backend.set_input_level(ctrl.config.line_down, 0)
                ctrl.step()
                clk.advance(0.030)
                ctrl.step()
                clk.advance(3.05)
                ctrl.step()
                self.assertIn(KeyEventAction.RESET_BT_PAIRING, acts)
            finally:
                ctrl.stop()

    def test_web_portal_status_and_config_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = StateStore(str(Path(tmpdir) / "state.json"))
            launcher = ClusterLauncherUI(store, ClusterConfig())
            triggered_calls: list[bool] = []
            portal = WebPortalServer(
                WebPortalConfig(bind_host="127.0.0.1", port=0, enabled=True),
                store,
                get_runtime_status=lambda: {
                    "cluster_control": True,
                    "cluster_video": False,
                    "fsm_state": "OEM_PASSTHROUGH",
                    "phone_channel": None,
                },
                on_test_trigger=lambda: (triggered_calls.append(True) or True),
                on_launcher_preview=lambda bounds: launcher.render_png(show_bounds=bounds),
                on_launcher_key=lambda k: launcher.handle_action(
                    {"up": KeyEventAction.UP, "down": KeyEventAction.DOWN, "ok": KeyEventAction.OK_SHORT}[k]
                ),
            )
            portal.start()
            try:
                base = f"http://127.0.0.1:{portal.port}"
                with urllib.request.urlopen(base + "/", timeout=2.0) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertIn("摩投盒子", html)
                    self.assertNotIn("Radxa", html)
                    self.assertIn("/api/launcher-preview.png", html)

                # Verify live PNG preview endpoint & virtual handlebar key endpoint
                with urllib.request.urlopen(base + "/api/launcher-preview.png?bounds=1", timeout=2.0) as resp:
                    png_bytes = resp.read()
                    self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
                kreq = urllib.request.Request(
                    base + "/api/launcher-key",
                    data=json.dumps({"action": "down"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(kreq, timeout=2.0) as resp:
                    kres = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(kres["ok"])
                    self.assertTrue(kres["changed"])
                self.assertEqual(launcher.cursor, 1)

                req = urllib.request.Request(
                    base + "/api/config",
                    data=json.dumps({"active_mode": "carlife", "sim_trigger_duration_ms": 1800}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["active_mode"], "carlife")

                with urllib.request.urlopen(base + "/api/status", timeout=2.0) as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(st["state"]["active_mode"], "carlife")
                    self.assertEqual(st["state"]["sim_trigger_duration_ms"], 1800)
                    self.assertTrue(st["runtime"]["cluster_control"])

                treq = urllib.request.Request(base + "/api/test-trigger", data=b"{}", method="POST")
                with urllib.request.urlopen(treq, timeout=2.0) as resp:
                    tres = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(tres["triggered"])
                self.assertEqual(triggered_calls, [True])
            finally:
                portal.stop()

    def test_carplay_bridge_and_daemon_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                gpio=GpioConfig(debounce_ms=25, back_handover_ms=550),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(bind_host="127.0.0.1", port=0, enabled=True),
                state_file=str(Path(tmpdir) / "state.json"),
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)
            daemon.start()
            try:
                cp_ctrl = socket.create_connection(("127.0.0.1", daemon.carplay.control_port), timeout=2.0)
                cp_vid = socket.create_connection(("127.0.0.1", daemon.carplay.video_port), timeout=2.0)
                bike_vid = socket.create_connection(("127.0.0.1", daemon.cluster.video_port), timeout=2.0)

                self.assertEqual(len(bike_vid.recv(69)), 69)

                # Once bike 15456 connects, daemon switches PhotoMOS HIGH & broadcasts cluster_state
                cp_ctrl.settimeout(2.0)
                msg = json.loads(cp_ctrl.recv(1024).decode("utf-8").splitlines()[0])
                self.assertEqual(msg["cmd"], "cluster_state")
                self.assertTrue(msg["active"])
                self.assertEqual((msg["canvas_width"], msg["canvas_height"]), (1280, 560))

                # Wait briefly for callback to update GPIO backend
                deadline = time.monotonic() + 1.0
                while daemon.gpio.photomos_level != 1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(daemon.gpio.photomos_level, 1)

                # Send Annex-B frames so CarPlayBridge marks video streaming active
                sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
                idr = b"\x00\x00\x00\x01\x65\x88\x84\x21"
                trail = b"\x00\x00\x00\x01\x41\x9a\x00\x01"
                cp_vid.sendall(sps + idr + trail)

                bike_vid.settimeout(2.0)
                streamed = bike_vid.recv(4096)
                self.assertEqual(streamed, sps + idr)

                # Trigger handlebar UP while phone is streaming -> CarPlayBridge must emit knob_wheel delta=-1
                daemon._on_handlebar_action(KeyEventAction.UP)
                knob_msg = json.loads(cp_ctrl.recv(1024).decode("utf-8").splitlines()[0])
                self.assertEqual(knob_msg, {"cmd": "knob_wheel", "delta": -1})

                cp_ctrl.close()
                cp_vid.close()
                bike_vid.close()
            finally:
                daemon.stop()
                mock_backend = daemon.gpio.backend
                if isinstance(mock_backend, MockGpioBackend):
                    self.assertEqual(mock_backend.output_value, 0)


def _make_test_mfi_dir(tmpdir: Path) -> Path:
    """Use real MFi identity if present locally or on Zero 3W, else generate synthetic P-256 identity."""
    for candidate in (
        Path("/Users/wyy/Desktop/450/CarWithinSiQi/App/BundledIdentity"),
        Path("/var/lib/siqi/mfi"),
    ):
        if (candidate / "private.x963").exists():
            return candidate
    from datetime import datetime, timedelta, timezone
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    mfi_dir = tmpdir / "mfi"
    mfi_dir.mkdir(parents=True, exist_ok=True)
    priv = ec.generate_private_key(ec.SECP256R1())
    nums = priv.private_numbers()
    pub_nums = nums.public_numbers
    x963 = (
        b"\x04"
        + pub_nums.x.to_bytes(32, "big")
        + pub_nums.y.to_bytes(32, "big")
        + nums.private_value.to_bytes(32, "big")
    )
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "SiQiTestMFi")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(priv.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .sign(priv, hashes.SHA256())
    )
    leaf_der = cert.public_bytes(serialization.Encoding.DER)
    (mfi_dir / "private.x963").write_bytes(x963)
    (mfi_dir / "leaf.cer").write_bytes(leaf_der)
    (mfi_dir / "certificate.p7b").write_bytes(leaf_der)
    return mfi_dir


@unittest.skipUnless(HAS_CRYPTOGRAPHY, "cryptography package required")
class WirelessCarPlayEngineTests(unittest.TestCase):
    def test_mfi_identity_and_mfisap_nist_and_verification(self) -> None:
        # 1. Exact NIST AES-128-CTR vector matching ProtocolTests.swift
        encrypted = MFiSAP.aes_ctr(
            bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c"),
            bytes.fromhex("f0f1f2f3f4f5f6f7f8f9fafbfcfdfeff"),
            bytes.fromhex("6bc1bee22e409f96e93d7e117393172a"),
        )
        self.assertEqual(encrypted, bytes.fromhex("874d6191b620e3261bef6864990db6ce"))

        # 2. MFiSAP handshake round-trip verification against leaf certificate
        import hashlib
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import x25519

        with tempfile.TemporaryDirectory() as tmp:
            mfi_dir = _make_test_mfi_dir(Path(tmp))
            identity = MFiIdentity.from_directory(mfi_dir)
            ctrl_priv = x25519.X25519PrivateKey.generate()
            ctrl_pub = ctrl_priv.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
            resp = MFiSAP.respond(b"\x01" + ctrl_pub, identity)
            acc_pub_bytes = resp[:32]
            chain_len = struct.unpack_from(">I", resp, 32)[0]
            self.assertEqual(chain_len, len(identity.certificate_chain))
            self.assertEqual(resp[36 : 36 + chain_len], identity.certificate_chain)
            sig_len = struct.unpack_from(">I", resp, 36 + chain_len)[0]
            self.assertEqual(sig_len, 64)
            enc_sig = resp[40 + chain_len : 40 + chain_len + sig_len]

            shared = ctrl_priv.exchange(x25519.X25519PublicKey.from_public_bytes(acc_pub_bytes))
            aes_key = hashlib.sha1(b"AES-KEY" + shared).digest()[:16]
            aes_iv = hashlib.sha1(b"AES-IV" + shared).digest()[:16]
            sig = MFiSAP.aes_ctr(aes_key, aes_iv, enc_sig)
            digest = hashlib.sha256(acc_pub_bytes + ctrl_pub).digest()
            identity.verify(digest, sig)

    def test_iap2_framing_and_full_wireless_carplay_handshake(self) -> None:
        # Exact known header checksum vector matching ProtocolTests.swift
        ack = IAP2Packet(control=0x40, sequence=1, acknowledgement=2, session=0)
        self.assertEqual(ack.encoded(), bytes([0xFF, 0x5A, 0, 9, 0x40, 1, 2, 0, 0x5B]))

        with tempfile.TemporaryDirectory() as tmp:
            mfi_dir = _make_test_mfi_dir(Path(tmp))
            identity = MFiIdentity.from_directory(mfi_dir)
            cfg = CarPlayEngineConfig(
                advertise_ip="192.168.50.1",
                rtsp_port=7000,
                wifi_ssid="KOVE",
                wifi_password="12345678",
                wifi_channel=36,
                accessory_name="KOVE",
            )
            sent_raw = bytearray()
            session = IAP2Session(
                config=cfg,
                identity=identity,
                device_id="B0:06:EC:2E:C5:1E",
                send_bytes=sent_raw.extend,
            )
            parser = IAP2Parser()

            def pop_sent_messages() -> list[IAP2Message]:
                raw = bytes(sent_raw)
                sent_raw.clear()
                msgs: list[IAP2Message] = []
                for kind, pkt in parser.append(raw):
                    if kind == "packet" and pkt and pkt.payload and not (pkt.control & 0x80):
                        msgs.append(IAP2Message.parse(pkt.payload))
                return msgs

            session.start_handshake()
            events = parser.append(bytes(sent_raw))
            sent_raw.clear()
            self.assertEqual(events[0][0], "presence")
            self.assertEqual(events[1][0], "packet")
            self.assertTrue(events[1][1].control & 0x80)

            # iPhone responds with SYN+ACK selecting session ID 1
            syn_ack = IAP2Packet(
                control=0xC0,
                sequence=1,
                acknowledgement=0x10,
                session=0,
                payload=bytes([1, 5, 8, 0, 7, 0xD0, 0, 0xFA, 3, 3, 1, 0, 1]),
            )
            session.feed(syn_ack.encoded())
            self.assertTrue(session.linked)
            pop_sent_messages()

            iphone_seq = 1

            def send_from_iphone(msg: IAP2Message) -> list[IAP2Message]:
                nonlocal iphone_seq
                iphone_seq += 1
                pkt = IAP2Packet(
                    control=0x40,
                    sequence=iphone_seq,
                    acknowledgement=session.sequence,
                    session=1,
                    payload=msg.encoded(),
                )
                session.feed(pkt.encoded())
                return pop_sent_messages()

            # 0xAA00 -> 0xAA01 certificate chain
            out = send_from_iphone(IAP2Message(0xAA00))
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0].id, 0xAA01)
            self.assertEqual(out[0].parameters[0].value, identity.certificate_chain)

            # 0xAA02 -> 0xAA03 verified ECDSA challenge signature
            challenge = bytes(range(32))
            out = send_from_iphone(IAP2Message(0xAA02, [IAP2Parameter(0, challenge)]))
            self.assertEqual(out[0].id, 0xAA03)
            identity.verify(challenge, out[0].parameters[0].value)

            # 0xAA05 -> authenticated
            send_from_iphone(IAP2Message(0xAA05))
            self.assertTrue(session.authenticated)

            # 0x1D00 -> 0x1D01 with real BT MAC
            out = send_from_iphone(IAP2Message(0x1D00))
            self.assertEqual(out[0].id, 0x1D01)
            bt_group = next(p for p in out[0].parameters if p.id == 17)
            bt_fields = IAP2Parameter.parse(bt_group.value)
            self.assertEqual(
                next(p.value for p in bt_fields if p.id == 3),
                bytes([0xB0, 0x06, 0xEC, 0x2E, 0xC5, 0x1E]),
            )

            # 0x1D02 -> identified, then 0x4300 -> 0x4301 StartSession with 5GHz AP creds
            send_from_iphone(IAP2Message(0x1D02))
            self.assertTrue(session.identified)
            out = send_from_iphone(IAP2Message(0x4300))
            self.assertEqual(out[0].id, 0x4301)
            wifi_group = next(p for p in out[0].parameters if p.id == 1)
            wf = {p.id: p.value for p in IAP2Parameter.parse(wifi_group.value)}
            self.assertEqual(wf[0], b"KOVE\x00")
            self.assertEqual(wf[1], b"12345678\x00")
            self.assertEqual(wf[2], bytes([36]))
            self.assertEqual(wf[3], b"192.168.50.1\x00")
            self.assertEqual(wf[4], bytes([2]))
            port_param = next(p.value for p in out[0].parameters if p.id == 2)
            self.assertEqual(struct.unpack(">I", port_param)[0], 7000)

    def test_airplay_rtsp_full_session_video_and_handlebar_hid(self) -> None:
        import hashlib
        import plistlib
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            mfi_dir = _make_test_mfi_dir(tpath)
            avahi_xml = tpath / "siqi-carplay.service"
            creds_json = tpath / "creds.json"
            received_video: list[bytes] = []
            session_states: list[bool] = []

            cfg = CarPlayEngineConfig(
                enabled=True,
                bind_host="127.0.0.1",
                rtsp_port=0,
                mfi_dir=str(mfi_dir),
                credentials_file=str(creds_json),
                avahi_service_file=str(avahi_xml),
                bluetooth_enabled=False,
                device_id="B0:06:EC:2E:C5:1E",
            )
            engine = WirelessCarPlayEngine(
                cfg,
                on_video_h264=received_video.append,
                on_session_changed=session_states.append,
            )
            self.assertTrue(engine.is_available)
            engine.start()
            try:
                # Verify dynamic Avahi service XML has real pi + 64-hex pk
                xml_text = avahi_xml.read_text(encoding="utf-8")
                self.assertIn("deviceid=B0:06:EC:2E:C5:1E", xml_text)
                self.assertIn(f"pi={engine.credentials.identifier}", xml_text)
                self.assertIn(f"pk={engine.credentials.public_key_bytes.hex()}", xml_text)

                sock = socket.create_connection(("127.0.0.1", engine.rtsp_port), timeout=2.0)
                sock.settimeout(2.0)
                parser = RTSPParser(allow_responses=True)
                cseq = 0
                client_cipher: Optional[ControlCipher] = None

                def rtsp_call(
                    method: str,
                    target: str,
                    body: bytes = b"",
                    ctype: str = "application/octet-stream",
                ) -> tuple[str, bytes]:
                    nonlocal cseq
                    cseq += 1
                    raw = (
                        f"{method} {target} RTSP/1.0\r\n"
                        f"CSeq: {cseq}\r\n"
                        f"Content-Type: {ctype}\r\n"
                        f"Content-Length: {len(body)}\r\n\r\n"
                    ).encode("utf-8") + body
                    wire = client_cipher.encrypt(raw) if client_cipher else raw
                    sock.sendall(wire)
                    while True:
                        chunk = sock.recv(65536)
                        self.assertTrue(chunk)
                        plain = client_cipher.receive(chunk) if client_cipher else chunk
                        resps = parser.append(plain)
                        if resps:
                            return resps[0].target, resps[0].body

                # 1. Pair-Setup (SRP-6a PIN 3939)
                ctrl_ed = ed25519.Ed25519PrivateKey.generate()
                ctrl_pub_bytes = ctrl_ed.public_key().public_bytes(
                    serialization.Encoding.Raw, serialization.PublicFormat.Raw
                )
                ctrl_id = b"IPHONE-TEST-001"

                status, m2 = rtsp_call("POST", "/pair-setup", TLV8.encode([(6, b"\x01"), (0, b"\x00")]))
                self.assertEqual(status, "200")
                m2f = TLV8.decode(m2)
                salt, B_bytes = m2f[2], m2f[3]

                def h512(*parts: bytes) -> bytes:
                    h = hashlib.sha512()
                    for p in parts:
                        h.update(p)
                    return h.digest()

                N, g = SRPServer.MODULUS, SRPServer.GENERATOR
                a = 0x123456789ABCDEF123456789ABCDEF12
                A_bytes = SRPServer.pad(pow(g, a, N))
                x = int.from_bytes(h512(salt, h512(b"Pair-Setup:3939")), "big")
                k = int.from_bytes(h512(SRPServer.pad(N), SRPServer.pad(g)), "big")
                u = int.from_bytes(h512(A_bytes, B_bytes), "big")
                B_int = int.from_bytes(B_bytes, "big")
                base = (B_int - (k * pow(g, x, N)) % N) % N
                S_int = pow(base, a + u * x, N)
                K = h512(S_int.to_bytes((S_int.bit_length() + 7) // 8, "big"))
                hn = h512(N.to_bytes((N.bit_length() + 7) // 8, "big"))
                hg = h512(g.to_bytes((g.bit_length() + 7) // 8, "big"))
                xor = bytes(p ^ q for p, q in zip(hn, hg))
                M1 = h512(xor, h512(b"Pair-Setup"), salt, A_bytes, B_bytes, K)

                status, m4 = rtsp_call(
                    "POST",
                    "/pair-setup",
                    TLV8.encode([(6, b"\x03"), (3, A_bytes), (4, M1)]),
                )
                self.assertEqual(status, "200")
                self.assertEqual(TLV8.decode(m4)[4], h512(A_bytes, M1, K))

                enc_key = hkdf_sha512(K, "Pair-Setup-Encrypt-Salt", "Pair-Setup-Encrypt-Info")
                ctrl_sign_key = hkdf_sha512(
                    K, "Pair-Setup-Controller-Sign-Salt", "Pair-Setup-Controller-Sign-Info"
                )
                ctrl_sig = ctrl_ed.sign(ctrl_sign_key + ctrl_id + ctrl_pub_bytes)
                m5_sub = TLV8.encode([(1, ctrl_id), (3, ctrl_pub_bytes), (10, ctrl_sig)])
                m5_enc = ChaCha20Poly1305(enc_key).encrypt(label_nonce("PS-Msg05"), m5_sub, None)
                status, m6 = rtsp_call("POST", "/pair-setup", TLV8.encode([(6, b"\x05"), (5, m5_enc)]))
                self.assertEqual(status, "200")
                m6_sub = TLV8.decode(
                    ChaCha20Poly1305(enc_key).decrypt(label_nonce("PS-Msg06"), TLV8.decode(m6)[5], None)
                )
                self.assertEqual(m6_sub[3], engine.credentials.public_key_bytes)

                # 2. Pair-Verify (X25519 + Ed25519 -> ControlCipher switchover)
                pv_priv = x25519.X25519PrivateKey.generate()
                pv_pub = pv_priv.public_key().public_bytes(
                    serialization.Encoding.Raw, serialization.PublicFormat.Raw
                )
                status, pv2 = rtsp_call("POST", "/pair-verify", TLV8.encode([(6, b"\x01"), (3, pv_pub)]))
                self.assertEqual(status, "200")
                pv2f = TLV8.decode(pv2)
                acc_eph = pv2f[3]
                shared = pv_priv.exchange(x25519.X25519PublicKey.from_public_bytes(acc_eph))
                pv_enc_key = hkdf_sha512(shared, "Pair-Verify-Encrypt-Salt", "Pair-Verify-Encrypt-Info")
                pv3_sig = ctrl_ed.sign(pv_pub + ctrl_id + acc_eph)
                pv3_sub = TLV8.encode([(1, ctrl_id), (10, pv3_sig)])
                pv3_enc = ChaCha20Poly1305(pv_enc_key).encrypt(label_nonce("PV-Msg03"), pv3_sub, None)
                status, pv4 = rtsp_call("POST", "/pair-verify", TLV8.encode([(6, b"\x03"), (5, pv3_enc)]))
                self.assertEqual(status, "200")
                self.assertEqual(TLV8.decode(pv4)[6], b"\x04")

                # Enable client-side encrypted control cipher (mirrored read/write keys)
                client_cipher = ControlCipher(
                    read_key=hkdf_sha512(shared, "Control-Salt", "Control-Read-Encryption-Key"),
                    write_key=hkdf_sha512(shared, "Control-Salt", "Control-Write-Encryption-Key"),
                )

                # 3. Encrypted GET /info + POST /auth-setup
                status, info_bin = rtsp_call("GET", "/info")
                self.assertEqual(status, "200")
                info = plistlib.loads(info_bin)
                self.assertEqual(info["displays"][0]["widthPixels"], 1280)
                self.assertEqual(info["displays"][0]["heightPixels"], 560)
                self.assertEqual(info["displays"][0]["widthPhysical"], 100)
                self.assertTrue(info["displays"][0]["cornerMasks"])
                self.assertNotIn("safeArea", info["displays"][0]["viewAreas"][0])
                self.assertNotIn("audioFormats", info)

                sap_priv = x25519.X25519PrivateKey.generate()
                sap_pub = sap_priv.public_key().public_bytes(
                    serialization.Encoding.Raw, serialization.PublicFormat.Raw
                )
                status, _sap_resp = rtsp_call("POST", "/auth-setup", b"\x01" + sap_pub)
                self.assertEqual(status, "200")

                # 4. Initial SETUP -> eventPort + timingPort
                setup1_req = plistlib.dumps({"timingPort": 0, "features": ["viewAreas"]}, fmt=plistlib.FMT_BINARY)
                status, setup1_bin = rtsp_call("SETUP", "rtsp://127.0.0.1/1", setup1_req, "application/x-apple-binary-plist")
                self.assertEqual(status, "200")
                setup1 = plistlib.loads(setup1_bin)
                event_port = setup1["eventPort"]
                timing_port = setup1["timingPort"]

                # Test UDP NTP timing reply
                udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                udp.settimeout(1.5)
                udp.sendto(bytes([0x80, 210, 0, 7]) + bytes(20) + b"\x11\x22\x33\x44\x55\x66\x77\x88", ("127.0.0.1", timing_port))
                ntp_resp, _ = udp.recvfrom(64)
                self.assertEqual(len(ntp_resp), 32)
                self.assertEqual(ntp_resp[1], 211)
                self.assertEqual(ntp_resp[8:16], b"\x11\x22\x33\x44\x55\x66\x77\x88")
                udp.close()

                # Connect encrypted event channel
                evt_sock = socket.create_connection(("127.0.0.1", event_port), timeout=2.0)
                evt_sock.settimeout(2.0)
                evt_client_cipher = ControlCipher(
                    read_key=hkdf_sha512(shared, "Events-Salt", "Events-Write-Encryption-Key"),
                    write_key=hkdf_sha512(shared, "Events-Salt", "Events-Read-Encryption-Key"),
                )

                # 5. Stream 110 SETUP + RECORD + encrypted H.264 video frame
                conn_id = 424242
                setup2_req = plistlib.dumps(
                    {"streams": [{"type": 110, "streamConnectionID": conn_id}]},
                    fmt=plistlib.FMT_BINARY,
                )
                status, setup2_bin = rtsp_call("SETUP", "rtsp://127.0.0.1/1", setup2_req, "application/x-apple-binary-plist")
                self.assertEqual(status, "200")
                video_port = plistlib.loads(setup2_bin)["streams"][0]["dataPort"]

                vid_sock = socket.create_connection(("127.0.0.1", video_port), timeout=2.0)
                status, _ = rtsp_call("RECORD", "rtsp://127.0.0.1/1")
                self.assertEqual(status, "200")

                # Send avcC config (opcode=1) + encrypted AVCC IDR slice (opcode=0)
                sps_nal = b"\x67\x42\x00\x1f"
                pps_nal = b"\x68\xce\x3c\x80"
                avcc = (
                    bytes([1, 0x42, 0x00, 0x1F, 0xFF, 0xE1])
                    + struct.pack(">H", len(sps_nal))
                    + sps_nal
                    + bytes([1])
                    + struct.pack(">H", len(pps_nal))
                    + pps_nal
                )
                hdr1 = struct.pack("<IB", len(avcc), 1) + bytes(123)
                vid_sock.sendall(hdr1 + avcc)

                idr_nal = b"\x65\x88\x84\x21\xaa\xbb"
                avcc_frame = struct.pack(">I", len(idr_nal)) + idr_nal
                stream_key = hkdf_sha512(
                    shared,
                    f"DataStream-Salt{conn_id}",
                    "DataStream-Output-Encryption-Key",
                )
                hdr0 = struct.pack("<IB", len(avcc_frame) + 16, 0) + bytes(123)
                enc_frame = ChaCha20Poly1305(stream_key).encrypt(counter_nonce(0), avcc_frame, hdr0)
                vid_sock.sendall(hdr0 + enc_frame)

                deadline = time.monotonic() + 2.0
                while len(received_video) < 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(
                    received_video[0],
                    b"\x00\x00\x00\x01" + sps_nal + b"\x00\x00\x00\x01" + pps_nal,
                )
                self.assertEqual(received_video[1], b"\x00\x00\x00\x01" + idr_nal)
                self.assertIn(True, session_states)

                # 6. Wait briefly for event channel accept, then trigger handlebar UP + Siri + forceKeyFrame
                deadline = time.monotonic() + 2.0
                while not engine.send_key_action(KeyEventAction.UP) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(engine.send_key_action(KeyEventAction.SIRI))
                self.assertTrue(engine.request_keyframe())

                evt_parser = RTSPParser(allow_responses=False)
                cmds: list[dict] = []
                deadline = time.monotonic() + 2.0
                while len(cmds) < 5 and time.monotonic() < deadline:
                    plain_evt = evt_client_cipher.receive(evt_sock.recv(16384))
                    for req in evt_parser.append(plain_evt):
                        cmds.append(plistlib.loads(req.body))
                self.assertEqual(cmds[0]["type"], "hidSendReport")
                self.assertEqual(cmds[0]["uuid"], CarPlayInfoBuilder.HID_KNOB)
                self.assertEqual(cmds[0]["hidReport"], CarPlayInfoBuilder.knob_report(wheel=-1))
                self.assertEqual(cmds[1]["hidReport"], CarPlayInfoBuilder.knob_report())
                self.assertEqual(cmds[2], {"type": "requestSiri", "params": {"siriAction": 2}})
                self.assertEqual(cmds[3], {"type": "requestSiri", "params": {"siriAction": 3}})
                self.assertEqual(cmds[4], {"type": "forceKeyFrame"})

                vid_sock.close()
                evt_sock.close()
                sock.close()
            finally:
                engine.stop()


class CarPlayUxFlowTests(unittest.TestCase):
    def test_v105_back_exit_guard_carplay_resume_and_direct_fullscreen_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(enabled=False),
                state_file=str(root / "state.json"),
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)

            cp_video_live = [True]
            cp_session_alive = [True]
            cl_connected = [False]
            cluster_vid_active = [True]
            req_ui_calls: list[bool] = []
            req_kf_calls: list[bool] = []
            launcher_pushes: list[bool] = []
            video_restarts: list[tuple[bool, bool]] = []

            daemon.carplay_engine.is_video_connected = lambda: cp_video_live[0]  # type: ignore[method-assign]
            daemon.carplay_engine.has_active_session = lambda: cp_video_live[0] or cp_session_alive[0]  # type: ignore[method-assign]
            daemon.carplay_engine.request_carplay_ui = lambda: (req_ui_calls.append(True) or True)  # type: ignore[method-assign]
            daemon.carplay_engine.request_keyframe_burst = lambda: req_kf_calls.append(True)  # type: ignore[method-assign]
            daemon.carplay_engine.send_key_action = lambda _act: True  # type: ignore[method-assign]
            daemon.carlife.is_connected = lambda: cl_connected[0]  # type: ignore[method-assign]
            daemon.cluster.is_video_active = lambda: cluster_vid_active[0]  # type: ignore[method-assign]

            orig_set_active = daemon.video.set_cluster_active

            def _track_set_active(active: bool, *, force_restart: bool = False) -> None:
                video_restarts.append((active, force_restart))
                orig_set_active(active, force_restart=force_restart)

            daemon.video.set_cluster_active = _track_set_active  # type: ignore[method-assign]
            daemon._push_or_schedule_launcher_frame = lambda force=True: (launcher_pushes.append(force) or True)  # type: ignore[method-assign]

            # 1. Double-pressing BACK_SHORT inside CarPlay -> iOS requestUI MUST be ignored (stays in CarPlay!)
            daemon._on_handlebar_action(KeyEventAction.BACK_SHORT)
            daemon._on_handlebar_action(KeyEventAction.BACK_SHORT)
            daemon._on_car_ui_requested()
            self.assertFalse(daemon._launcher_overlay_active)
            self.assertTrue(daemon._is_phone_view_active())
            self.assertEqual(launcher_pushes, [])

            # 1b. If iOS tears down stream 110 right after an ignored BACK requestUI while RTSP event stays alive,
            #     daemon auto-sends request_carplay_ui() instead of dropping to Launcher UI!
            cp_video_live[0] = False
            daemon._on_carplay_session_changed(False)
            self.assertEqual(len(req_ui_calls), 1)
            self.assertEqual(launcher_pushes, [])
            cp_video_live[0] = True
            daemon._on_carplay_session_changed(True)

            # 2. Deliberate OK_SHORT on KOVE OEM icon inside CarPlay -> opens Launcher UI cleanly
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            daemon._on_car_ui_requested()
            self.assertTrue(daemon._launcher_overlay_active)
            self.assertFalse(daemon._is_phone_view_active())
            self.assertEqual(daemon.launcher.page, "home")
            self.assertEqual(len(launcher_pushes), 1)

            # 3. Clicking CarPlay card via handlebar OK_SHORT snaps straight back with EXACTLY ONE restart!
            video_restarts.clear()
            req_ui_calls.clear()
            req_kf_calls.clear()
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            self.assertFalse(daemon._launcher_overlay_active)
            self.assertTrue(daemon._is_phone_view_active())
            self.assertEqual(video_restarts, [(True, True)])
            self.assertEqual(len(req_ui_calls), 1)
            self.assertEqual(len(req_kf_calls), 1)

            # 3b. Clicking CarPlay card via Web Portal "确认" ALSO enters CarPlay cleanly!
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            daemon._on_car_ui_requested()
            self.assertTrue(daemon._launcher_overlay_active)
            video_restarts.clear()
            self.assertTrue(daemon._handle_web_launcher_key("ok"))
            self.assertFalse(daemon._launcher_overlay_active)
            self.assertTrue(daemon._is_phone_view_active())
            self.assertEqual(video_restarts, [(True, True)])

            # 3c. Clicking CarPlay card when stream 110 is closed but RTSP control+event is active wakes CarPlay
            #     instead of opening guide_carplay!
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            daemon._on_car_ui_requested()
            cp_video_live[0] = False
            cp_session_alive[0] = True
            req_ui_calls.clear()
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            self.assertEqual(daemon.launcher.page, "home")
            self.assertEqual(len(req_ui_calls), 1)

            # 4. Exiting fullscreen to OEM dashboard while in Launcher overlay resets overlay state,
            #    so re-entering via long-press UP goes STRAIGHT into CarPlay (no Launcher UI flash!)
            cp_video_live[0] = True
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            daemon._on_car_ui_requested()
            self.assertTrue(daemon._launcher_overlay_active)

            cluster_vid_active[0] = False
            daemon._on_cluster_video_closed()
            self.assertFalse(daemon._launcher_overlay_active)

            launcher_pushes.clear()
            video_restarts.clear()
            req_kf_calls.clear()
            cluster_vid_active[0] = True
            daemon._on_cluster_video_active()
            self.assertFalse(daemon._launcher_overlay_active)
            self.assertTrue(daemon._is_phone_view_active())
            self.assertEqual(launcher_pushes, [])
            self.assertEqual(video_restarts, [(True, True)])
            self.assertEqual(len(req_kf_calls), 1)
            self.assertFalse(daemon.gpio._launcher_mode)

            # 4b. Same direct entry when CarLife is already connected
            cp_video_live[0] = False
            cp_session_alive[0] = False
            cl_connected[0] = True
            launcher_pushes.clear()
            video_restarts.clear()
            daemon._on_cluster_video_active()
            self.assertTrue(daemon._is_phone_view_active())
            self.assertEqual(launcher_pushes, [])
            self.assertEqual(video_restarts, [(True, True)])

            # 4c. When NO phone is connected, long-press UP shows minimalist Launcher UI cleanly
            cl_connected[0] = False
            launcher_pushes.clear()
            daemon._on_cluster_video_active()
            self.assertFalse(daemon._is_phone_view_active())
            self.assertEqual(len(launcher_pushes), 1)
            self.assertTrue(daemon.gpio._launcher_mode)

        # 5. Verify transcode RkMppVideoPipeline replays cached SPS/PPS+IDR as a 4-frame DPB flush burst
        vp = RkMppVideoPipeline(ClusterConfig(), lambda _d, _k: None, backend_mode="ffmpeg_x264")
        vp._running = True
        vp.set_cluster_active(False)
        sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
        pps = b"\x00\x00\x00\x01\x68\xce\x3c\x80"
        idr = b"\x00\x00\x00\x01\x65\x88\x84\x21"
        vp.push_h264(sps + pps + idr, complete_au=True)
        vp.set_cluster_active(True, force_restart=True)
        queued = vp._in_queue.get_nowait()
        self.assertIsNotNone(queued)
        assert queued is not None
        self.assertEqual(queued[0], sps + pps + idr)
        self.assertTrue(queued[1])
        self.assertEqual(queued[2], 3)

    def test_v106_settings_no_active_mode_bt_handoff_and_one_hold_back_pulse(self) -> None:
        import plistlib
        import threading
        from relay.carplay_engine import AirPlayCarPlayServer, RTSPRequest, _RTSPClientState
        from relay.launcher_ui import SETTINGS_ITEMS

        # 1. Settings menu removed redundant active_mode row (7 clean rows)
        keys = [it.key for it in SETTINGS_ITEMS]
        self.assertNotIn("active_mode", keys)
        self.assertEqual(
            keys,
            ["auto_full", "headset", "night_mode", "bike_profile", "video_mode", "forget_phone", "back_home"],
        )

        # 2. One-hold Seamless BACK Handover synthesizes a crisp 150ms short-press pulse (0 -> 1 -> 0)
        #    so Kove 450RR cluster exits fullscreen in ONE hold without needing a second short BACK tap!
        clk = FakeClock(initial=50.0)
        backend = MockGpioBackend()
        cfg = GpioConfig(
            debounce_ms=6,
            back_handover_ms=450,
            back_handover_pulse_ms=150,
            back_handover_max_hold_mask_ms=2000,
        )
        ctrl = GpioHandlebarController(cfg, backend=backend, clock=clk)
        actions: list[KeyEventAction] = []
        ctrl.on_action = actions.append
        ctrl.start(spawn_thread=False)
        try:
            ctrl.set_casting_active(True)
            self.assertEqual(backend.output_value, 1)

            # Hold BACK continuously past 450ms -> PhotoMOS drops to 0 (cluster falling edge)
            backend.set_input_level(cfg.line_back, 0)
            ctrl.step()
            clk.advance(0.010)
            ctrl.step()
            clk.advance(0.455)
            ctrl.step()
            self.assertEqual(actions, [KeyEventAction.HANDOVER_TO_OEM])
            self.assertEqual(ctrl.state, SystemState.OEM_PASSTHROUGH)
            self.assertEqual(backend.output_value, 0)
            self.assertEqual(ctrl.photomos_level, 0)

            # Inside 150ms pulse window (at +100ms): PhotoMOS remains 0 (LOW held to cluster)
            clk.advance(0.100)
            ctrl.step()
            self.assertEqual(backend.output_value, 0)

            # At +160ms (>= 150ms) while finger STILL held: PhotoMOS opens (1) to emit crisp rising edge!
            clk.advance(0.060)
            ctrl.step()
            self.assertEqual(backend.output_value, 1)
            self.assertEqual(ctrl.photomos_level, 1)

            # Cluster closes 15456 while finger still held -> PhotoMOS stays 1 until finger lifts (no extra BACK!)
            ctrl.set_casting_active(False)
            self.assertEqual(backend.output_value, 1)

            # Finger lifts -> PhotoMOS immediately returns to 0 (OEM_PASSTHROUGH)
            backend.set_input_level(cfg.line_back, 1)
            ctrl.step()
            clk.advance(0.010)
            ctrl.step()
            self.assertEqual(backend.output_value, 0)
            self.assertEqual(ctrl.photomos_level, 0)

            # 2b. Early finger release (< 150ms after handover) cancels chop and stays cleanly at 0
            ctrl.set_casting_active(True)
            backend.set_input_level(cfg.line_back, 0)
            ctrl.step()
            clk.advance(0.010)
            ctrl.step()
            clk.advance(0.460)
            ctrl.step()
            self.assertEqual(backend.output_value, 0)
            clk.advance(0.060)
            backend.set_input_level(cfg.line_back, 1)
            ctrl.step()
            clk.advance(0.010)
            ctrl.step()
            clk.advance(0.200)
            ctrl.step()
            self.assertEqual(backend.output_value, 0)
        finally:
            ctrl.stop()

        # 3. AirPlay RTSP POST /command {"type": "disableBluetooth"} fires on_disable_bluetooth callback
        bt_done = threading.Event()
        srv = AirPlayCarPlayServer(
            config=CarPlayEngineConfig(),
            identity=None,  # type: ignore[arg-type]
            credentials=None,  # type: ignore[arg-type]
            device_id="AA:BB:CC:DD:EE:FF",
            oem_icon_png=None,
            on_video_h264=lambda _b: None,
            on_disable_bluetooth=bt_done.set,
        )
        fake_state = _RTSPClientState(
            sock=None,  # type: ignore[arg-type]
            peer_ip="192.168.50.45",
            setup=None,  # type: ignore[arg-type]
            verify=None,  # type: ignore[arg-type]
            authenticated=True,
            cipher=object(),  # type: ignore[arg-type]
        )
        req = RTSPRequest(
            method="POST",
            target="/command",
            version="RTSP/1.0",
            headers={"cseq": "9"},
            body=plistlib.dumps({"type": "disableBluetooth"}, fmt=plistlib.FMT_BINARY),
        )
        resp = srv._handle_request(req, fake_state)
        self.assertEqual(resp.status, 200)
        self.assertTrue(bt_done.wait(timeout=1.5))

    def test_v107_anti_flicker_zero_kill_congestion_and_cluster_resilience(self) -> None:
        # 1. Verify ClusterConfig 2.4GHz MT7601U headroom defaults
        cc = ClusterConfig()
        self.assertEqual(cc.max_queued_frames, 18)
        self.assertEqual(cc.video_sndbuf_bytes, 65536)
        self.assertEqual(cc.bitrate_kbps, 1600)

        # 2. Verify ffmpeg_x264 flags: -fpsprobesize 0 (no 1s probe stall), keyint=20, 1600k bitrate
        vp = RkMppVideoPipeline(cc, lambda _d, _k: None, backend_mode="ffmpeg_x264")
        cmd = vp._build_command("ffmpeg_x264")
        i_idx = cmd.index("-i")
        self.assertIn("-fpsprobesize", cmd[:i_idx])
        self.assertEqual(cmd[cmd[:i_idx].index("-fpsprobesize") + 1], "0")
        self.assertEqual(cmd[cmd.index("-loglevel") + 1], "error")
        self.assertIn("keyint=20:", cmd[cmd.index("-x264-params") + 1])
        self.assertEqual(cmd[cmd.index("-b:v") + 1], "1600k")

        # 3. Verify congestion NEVER kills a healthy live ffmpeg_x264 transcoder!
        class _AliveProc:
            def poll(self) -> Optional[int]:
                return None

        vp._proc = _AliveProc()  # type: ignore[assignment]
        vp._cluster_active = True
        vp._output_paused = False
        restarts: list[bool] = []
        vp.set_cluster_active = lambda active, *, force_restart=False: restarts.append(force_restart)  # type: ignore[method-assign]
        vp.force_output_keyframe()
        self.assertEqual(restarts, [])  # Healthy transcoder NOT killed!
        # If transcoder actually died, force_output_keyframe DOES recover it
        vp._proc = None
        vp.force_output_keyframe()
        self.assertEqual(restarts, [True])

        # 4. Verify daemon _on_cluster_need_keyframe does NOT kill healthy transcoder,
        #    _on_cluster_video_closed refreshes NAVI ready state, and 17818 drop arms self-heal watchdog
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(enabled=False),
                state_file=str(Path(tmpdir) / "state.json"),
                use_mock_gpio=True,
                video_backend="ffmpeg_x264",
            )
            daemon = SiQiZero3WDaemon(cfg)
            daemon._is_carplay_active = lambda: True  # type: ignore[method-assign]
            daemon.video.is_proc_alive = lambda: True  # type: ignore[method-assign]
            kf_calls: list[bool] = []
            daemon.video.force_output_keyframe = lambda **kw: kf_calls.append(True)  # type: ignore[method-assign]
            daemon._on_cluster_need_keyframe()
            self.assertEqual(kf_calls, [])

            navi_refreshes: list[bool] = []
            daemon.cluster.send_navi_ready_refresh = lambda: (navi_refreshes.append(True) or True)  # type: ignore[method-assign]
            daemon._on_cluster_video_closed()
            self.assertEqual(navi_refreshes, [True])

            daemon._on_cluster_control_connected("192.168.10.1")
            self.assertTrue(daemon._cluster_ever_connected)
            self.assertIsNone(daemon._cluster_lost_since_s)
            daemon._on_cluster_control_disconnected()
            self.assertIsNotNone(daemon._cluster_lost_since_s)

    def test_v108_fast_boot_early_autofullscreen_and_nonblocking_video_init(self) -> None:
        # 1. Verify RkMppVideoPipeline(backend_mode="auto") initializes instantaneously without blocking on subprocesses
        t0 = time.monotonic()
        vp = RkMppVideoPipeline(ClusterConfig(), lambda _d, _k: None, backend_mode="auto")
        self.assertLess(time.monotonic() - t0, 0.25)
        self.assertIn(vp.resolved_backend, ("ffmpeg_x264", "passthrough", "ffmpeg_rkmpp", "gstreamer"))

        # 2. Verify early auto-fullscreen pre-triggers as soon as CarPlay RTSP control :7000 connects
        #    (overlapping cluster's 3.3s fullscreen switch with CarPlay SETUP/RECORD!)
        with tempfile.TemporaryDirectory() as tmpdir:
            st_file = str(Path(tmpdir) / "state.json")
            store = StateStore(st_file)
            store.record_phone_connected("carplay")
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(enabled=False),
                state_file=st_file,
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)
            daemon.cluster.is_control_connected = lambda: True  # type: ignore[method-assign]
            daemon.cluster.is_video_active = lambda: False  # type: ignore[method-assign]
            daemon.carplay_engine.is_video_connected = lambda: False  # type: ignore[method-assign]
            daemon.carplay_engine.is_control_connected = lambda: True  # type: ignore[method-assign]
            triggered: list[int] = []
            daemon.gpio.trigger_auto_fullscreen = lambda dur=None, force=False: (triggered.append(int(dur or 0)) or True)  # type: ignore[method-assign]
            daemon._on_carplay_control_connected("192.168.50.45")
            self.assertEqual(len(triggered), 1)

        # 3. Verify siqi-power-tune.service no longer stalls hostapd/siqi-relay behind systemd-udev-settle
        unit_txt = (PROJECT_ROOT / "system" / "siqi-power-tune.service").read_text(encoding="utf-8")
        self.assertNotIn("systemd-udev-settle", unit_txt)
        self.assertNotIn("Before=siqi-relay.service", unit_txt)

        # 4. Verify siqi-bt-hci.service orders after hostapd.service and checks for non-zero BD Address
        bt_unit = (PROJECT_ROOT / "system" / "siqi-bt-hci.service").read_text(encoding="utf-8")
        self.assertIn("hostapd.service", bt_unit)
        self.assertIn("00:00:00:00:00:00", bt_unit)
        self.assertIn("Restart=always", bt_unit)

    def test_v1011_dual_phone_carlife_pause_iphone_and_android_ssp_agent(self) -> None:
        # 1. Verify BlueZ agent uses DisplayYesNo + sspmode 1 for Android/iOS SSP pairing compatibility
        cp_src = (PROJECT_ROOT / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        self.assertIn('RegisterAgent(agent_path, "DisplayYesNo")', cp_src)
        self.assertIn('"sspmode", "1"', cp_src)

        # 2. Verify selecting CarLife pauses iPhone BT auto-reconnect (keeping pairing!) and selecting CarPlay resumes it
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(enabled=False),
                state_file=str(Path(tmpdir) / "state.json"),
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)
            self.assertTrue(daemon.carplay_engine._auto_reconnect_enabled)

            # Click CarLife card on Launcher Home -> enters guide_carlife & PAUSES iPhone auto-reconnect!
            daemon._on_handlebar_action(KeyEventAction.DOWN)  # focus CarLife
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            self.assertEqual(daemon.launcher.page, "guide_carlife")
            self.assertEqual(daemon.state_store.snapshot().active_mode, "carlife")
            self.assertFalse(daemon.carplay_engine._auto_reconnect_enabled)

            # Return home and click CarPlay card -> RE-ENABLES iPhone auto-reconnect immediately!
            daemon._on_handlebar_action(KeyEventAction.BACK_SHORT)
            self.assertEqual(daemon.launcher.page, "home")
            daemon._on_handlebar_action(KeyEventAction.UP)  # focus CarPlay
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            self.assertEqual(daemon.launcher.page, "guide_carplay")
            self.assertEqual(daemon.state_store.snapshot().active_mode, "carplay")
            self.assertTrue(daemon.carplay_engine._auto_reconnect_enabled)

            # 3. Mid-ride dual-phone isolation: when both CarPlay and CarLife are connected, active source owns video & keys!
            cp_live = [True]
            cl_live = [True]
            daemon.carplay_engine.is_video_connected = lambda: cp_live[0]  # type: ignore[method-assign]
            daemon.carlife.is_connected = lambda: cl_live[0]  # type: ignore[method-assign]
            pushed: list[bytes] = []
            daemon.video.push_h264 = lambda chunk, **kw: pushed.append(chunk)  # type: ignore[method-assign]
            cl_keys: list[KeyEventAction] = []
            cp_keys: list[KeyEventAction] = []
            daemon.carlife.send_key_action = lambda act: (cl_keys.append(act) or True)  # type: ignore[method-assign]
            daemon.carplay_engine.send_key_action = lambda act: (cp_keys.append(act) or True)  # type: ignore[method-assign]

            daemon._on_carlife_session_changed(True)
            self.assertEqual(daemon._active_phone_source, "carlife")
            self.assertFalse(daemon.carplay_engine._auto_reconnect_enabled)
            # Background CarPlay chunk must NOT corrupt active CarLife video stream!
            daemon._on_carplay_video_chunk(b"CARPLAY_BG")
            daemon._on_carlife_video_chunk(b"CARLIFE_FG")
            self.assertEqual(pushed, [b"CARLIFE_FG"])
            # Handlebar key routes strictly to CarLife, NOT background CarPlay!
            daemon._on_handlebar_action(KeyEventAction.DOWN)
            self.assertEqual(cl_keys, [KeyEventAction.DOWN])
            self.assertEqual(cp_keys, [])

    def test_v1012_hfp_hf_slc_and_wireless_carlife_hu_client(self) -> None:
        import threading

        # 1. Verify BlueZ registers HFP-HF (0x111E) & SPP (0x1101) so Android (vivo X300) stays connected
        cp_src = (PROJECT_ROOT / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        self.assertIn("HFP_HF_UUID", cp_src)
        self.assertEqual(HFP_HF_UUID, "0000111e-0000-1000-8000-00805f9b34fb")
        self.assertEqual(HFP_AG_UUID, "0000111f-0000-1000-8000-00805f9b34fb")

        # 2. Simulate Android AG RFCOMM peer completing HFP-HF SLC AT handshake over local socketpair
        hf_sock, ag_sock = socket.socketpair()
        stop_evt = threading.Event()
        cancel_evt = threading.Event()
        hf_session = HFPHandsFreeSession(
            hf_sock.fileno(),
            "/org/bluez/hci0/dev_80_BF_21_01_15_18",
            stop_evt=stop_evt,
            cancel_evt=cancel_evt,
            cmd_timeout_s=2.0,
        )
        received_cmds: list[str] = []

        def _mock_android_ag() -> None:
            ag_sock.settimeout(2.0)
            buf = b""
            replies = {
                "AT+BRSF=0": b"\r\n+BRSF: 4079\r\n\r\nOK\r\n",
                "AT+CIND=?": b'\r\n+CIND: ("call",(0,1)),("signal",(0-5))\r\n\r\nOK\r\n',
                "AT+CIND?": b"\r\n+CIND: 0,4\r\n\r\nOK\r\n",
                "AT+CMER=3,0,0,1": b"\r\nOK\r\n",
            }
            while len(received_cmds) < 4:
                chunk = ag_sock.recv(512)
                if not chunk:
                    break
                buf += chunk
                while b"\r" in buf:
                    line, buf = buf.split(b"\r", 1)
                    cmd = line.strip().decode("ascii")
                    if not cmd:
                        continue
                    received_cmds.append(cmd)
                    ag_sock.sendall(replies.get(cmd, b"\r\nOK\r\n"))
            # Send unsolicited indicator update to verify keep-alive drain stays open until cancelled
            ag_sock.sendall(b"\r\n+CIEV: 2,5\r\n")
            time.sleep(0.15)
            cancel_evt.set()

        ag_thread = threading.Thread(target=_mock_android_ag, daemon=True)
        ag_thread.start()
        try:
            ok = hf_session.run()
            ag_thread.join(timeout=2.0)
            self.assertTrue(ok)
            self.assertTrue(hf_session.slc_established)
            self.assertEqual(hf_session.ag_features, 4079)
            self.assertEqual(
                received_cmds,
                ["AT+BRSF=0", "AT+CIND=?", "AT+CIND?", "AT+CMER=3,0,0,1"],
            )
        finally:
            hf_sock.close()
            ag_sock.close()

        # 3. Verify dnsmasq.leases / /proc/net/arp / ip-neigh phone peer discovery helpers
        with tempfile.TemporaryDirectory() as tmpdir:
            leases = Path(tmpdir) / "dnsmasq.leases"
            leases.write_text(
                "1796500000 80:bf:21:01:15:18 192.168.50.23 vivo-X300 *\n"
                "1796500001 aa:bb:cc:dd:ee:ff 192.168.50.1 gateway *\n",
                encoding="utf-8",
            )
            self.assertEqual(parse_dnsmasq_leases(str(leases)), ["192.168.50.23"])

            arp = Path(tmpdir) / "arp"
            arp.write_text(
                "IP address       HW type     Flags       HW address            Mask     Device\n"
                "192.168.50.23    0x1         0x2         80:bf:21:01:15:18     *        wlan_phone\n"
                "192.168.50.24    0x1         0x0         00:00:00:00:00:00     *        wlan_phone\n"
                "192.168.1.1      0x1         0x2         11:22:33:44:55:66     *        wlan_bike\n",
                encoding="utf-8",
            )
            self.assertEqual(parse_proc_arp(str(arp)), ["192.168.50.23"])

            neigh_txt = (
                "192.168.50.23 lladdr 80:bf:21:01:15:18 REACHABLE\n"
                "192.168.50.25 FAILED\n"
                "192.168.50.1 lladdr 02:45:04:50:ca:aa PERMANENT\n"
            )
            self.assertEqual(parse_ip_neigh_output(neigh_txt), ["192.168.50.23"])

        # 4. Verify CarLifeReceiver 6-channel HU-Client dial + compliant CarlifeDeviceInfo + FeatureConfig + Video + Key
        def _mk_srv() -> socket.socket:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            s.settimeout(3.0)
            return s

        md_srvs = {k: _mk_srv() for k in ("cmd", "video", "media", "tts", "vr", "touch")}
        received_frames: list[bytes] = []
        session_states: list[bool] = []
        md_rx_cmds: list[tuple[int, bytes]] = []
        md_rx_keys: list[int] = []
        md_done = threading.Event()

        def _recv_n(sock: socket.socket, n: int) -> bytes:
            out = bytearray()
            while len(out) < n:
                chunk = sock.recv(n - len(out))
                if not chunk:
                    raise EOFError()
                out.extend(chunk)
            return bytes(out)

        def _run_mock_md() -> None:
            accepted: dict[str, socket.socket] = {}
            try:
                accepted["cmd"], _ = md_srvs["cmd"].accept()
                for ch in ("video", "media", "tts", "vr", "touch"):
                    accepted[ch], _ = md_srvs[ch].accept()
                    accepted[ch].settimeout(3.0)
                cmd_s = accepted["cmd"]
                cmd_s.settimeout(3.0)
                # Read HU_PROTOCOL_VERSION, HU_INFO, HU_BT_OOB_INFO, BT_HFP_CONNECTION, STATISTIC_INFO,
                # VIDEO_ENCODER_INIT, START, LAUNCH_MODE, GO_TO_FOREGROUND (9 startup messages)
                for _ in range(9):
                    hdr = _recv_n(cmd_s, 8)
                    ln, _, svc = struct.unpack(">HHI", hdr)
                    pl = _recv_n(cmd_s, ln) if ln else b""
                    md_rx_cmds.append((svc, pl))
                # Request feature config (0x00010051) from HU -> verify HU responds (0x00018052) with FOCUS_UI=1
                cmd_s.sendall(pack_cmd_message(MSG_CMD_MD_FEATURE_CONFIG_REQUEST))
                hdr = _recv_n(cmd_s, 8)
                ln, _, svc = struct.unpack(">HHI", hdr)
                pl = _recv_n(cmd_s, ln) if ln else b""
                md_rx_cmds.append((svc, pl))

                # Send a video heartbeat (must be ignored) + real H.264 IDR frame on video channel
                accepted["video"].sendall(pack_media_message(MSG_VIDEO_HEARTBEAT, b"\x00\x00\x00\x00", 1))
                accepted["video"].sendall(
                    pack_media_message(MSG_VIDEO_DATA, b"\x00\x00\x00\x01\x65CARLIFE_VIVO_IDR", 33)
                )
                # Also send audio payload on media channel to ensure aux drain doesn't stall
                accepted["media"].sendall(b"PCM_AUDIO_SILENT_DRAIN" * 32)

                # Read handlebar UP/DOWN/OK/BACK hardkeys sent from HU over touch channel (0x00068008)
                for _ in range(4):
                    thdr = _recv_n(accepted["touch"], 8)
                    tln, _, tsvc = struct.unpack(">HHI", thdr)
                    tpl = _recv_n(accepted["touch"], tln)
                    if tsvc == MSG_TOUCH_CAR_HARD_KEY_CODE:
                        f = MiniProtobuf.decode(tpl)
                        md_rx_keys.append(int(f[1][0]))
                md_done.wait(2.0)
            finally:
                for s in accepted.values():
                    try:
                        s.close()
                    except OSError:
                        pass

        md_thread = threading.Thread(target=_run_mock_md, daemon=True)
        md_thread.start()

        receiver = CarLifeReceiver(
            CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
            on_video_h264=received_frames.append,
            on_session_changed=session_states.append,
            bt_mac="AA:BB:CC:DD:EE:01",
            enable_client_dial=False,
        )
        receiver.start()
        try:
            dialed = receiver.dial_peer(
                "127.0.0.1",
                cmd_port=md_srvs["cmd"].getsockname()[1],
                video_port=md_srvs["video"].getsockname()[1],
                media_port=md_srvs["media"].getsockname()[1],
                tts_port=md_srvs["tts"].getsockname()[1],
                vr_port=md_srvs["vr"].getsockname()[1],
                touch_port=md_srvs["touch"].getsockname()[1],
            )
            self.assertTrue(dialed)
            self.assertTrue(receiver.is_connected())
            self.assertEqual(receiver.get_status()["mode"], "client")

            # Wait for video frame from mock Android MD
            deadline = time.monotonic() + 2.0
            while not received_frames and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(received_frames, [b"\x00\x00\x00\x01\x65CARLIFE_VIVO_IDR"])

            # Verify official Baidu CarLife CommonParams hex constants (v1.0.13 fix)
            self.assertEqual(MSG_TOUCH_CAR_HARD_KEY_CODE, 0x00068008)
            self.assertEqual(MSG_CMD_MD_FEATURE_CONFIG_REQUEST, 0x00010051)
            self.assertEqual(MSG_CMD_HU_FEATURE_CONFIG_RESPONSE, 0x00018052)
            self.assertEqual(MSG_CMD_GO_TO_FOREGROUND, 0x00018025)
            self.assertEqual(KEYCODE_HOME, 0x01)
            self.assertEqual(KEYCODE_SELECTOR_NEXT, 0x06)
            self.assertEqual(KEYCODE_SELECTOR_PREVIOUS, 0x07)
            self.assertEqual(KEYCODE_BACK, 0x0E)
            self.assertEqual(KEYCODE_OK, 0x14)

            # Send 4-key motorcycle handlebar sequence -> mock MD touch channel receives real CarLife keycodes
            self.assertTrue(receiver.send_key_action(KeyEventAction.UP))
            self.assertTrue(receiver.send_key_action(KeyEventAction.DOWN))
            self.assertTrue(receiver.send_key_action(KeyEventAction.OK_SHORT))
            self.assertTrue(receiver.send_key_action(KeyEventAction.BACK_SHORT))
            deadline = time.monotonic() + 2.0
            while len(md_rx_keys) < 4 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(
                md_rx_keys,
                [KEYCODE_SELECTOR_PREVIOUS, KEYCODE_SELECTOR_NEXT, KEYCODE_OK, KEYCODE_BACK],
            )
            md_done.set()
            md_thread.join(timeout=2.0)

            cmd_map = dict(md_rx_cmds)
            self.assertIn(MSG_CMD_HU_PROTOCOL_VERSION, cmd_map)
            self.assertIn(MSG_CMD_HU_INFO, cmd_map)
            self.assertIn(MSG_CMD_HU_BT_OOB_INFO, cmd_map)
            self.assertIn(MSG_CMD_BT_HFP_CONNECTION, cmd_map)
            self.assertIn(MSG_CMD_STATISTIC_INFO, cmd_map)
            self.assertIn(MSG_CMD_VIDEO_ENCODER_INIT, cmd_map)
            self.assertIn(MSG_CMD_GO_TO_FOREGROUND, cmd_map)
            self.assertIn(MSG_CMD_HU_FEATURE_CONFIG_RESPONSE, cmd_map)

            # Verify CarlifeDeviceInfo uses official string wire types + stable serial/token + 1280x480 wide display!
            hu_fields = MiniProtobuf.decode(cmd_map[MSG_CMD_HU_INFO])
            self.assertEqual(hu_fields[1][0], b"Linux")
            self.assertEqual(hu_fields[8][0], b"1280x480")
            self.assertEqual(hu_fields[11][0], b"motou-box")
            self.assertEqual(hu_fields[16][0], b"KOVE-AABBCCDDEE01")
            self.assertEqual(hu_fields[21][0], 28)
            self.assertEqual(hu_fields[22][0], b"motou-AABBCCDDEE01")
            self.assertEqual(hu_fields[23][0], b"AA:BB:CC:DD:EE:01")
            self.assertEqual(hu_fields[24][0], b"KOVE")

            # Verify HU_BT_OOB_INFO & BT_HFP_CONNECTION bind vehicle permanently to KOVE BT MAC
            oob_fields = MiniProtobuf.decode(cmd_map[MSG_CMD_HU_BT_OOB_INFO])
            self.assertEqual(oob_fields[1][0], b"AA:BB:CC:DD:EE:01")
            self.assertEqual(oob_fields[6][0], b"KOVE")
            self.assertEqual(oob_fields[7][0], 2)
            hfp_fields = MiniProtobuf.decode(cmd_map[MSG_CMD_BT_HFP_CONNECTION])
            self.assertEqual(hfp_fields[1][0], 2)
            self.assertEqual(hfp_fields[2][0], b"AA:BB:CC:DD:EE:01")

            # Verify FeatureConfig response encodes FOCUS_UI=1 and BLUETOOTH_AUTO_PAIR=1
            fc_fields = MiniProtobuf.decode(cmd_map[MSG_CMD_HU_FEATURE_CONFIG_RESPONSE])
            fc_items = {}
            for raw_item in fc_fields[2]:
                assert isinstance(raw_item, bytes)
                item_f = MiniProtobuf.decode(raw_item)
                fc_items[item_f[1][0].decode("utf-8")] = int(item_f[2][0])
            self.assertEqual(fc_items.get("FOCUS_UI"), 1)
            self.assertEqual(fc_items.get("BLUETOOTH_AUTO_PAIR"), 1)
            self.assertEqual(fc_items.get("AUDIO_TRANSMISSION_MODE"), 0)
            self.assertIn(True, session_states)
        finally:
            md_done.set()
            receiver.stop()
            for s in md_srvs.values():
                s.close()

    def test_v1014_second_boot_android_hfp_reconnect_and_viewport_resolution_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = str(Path(tmpdir) / "state.json")
            # Simulate previous ride connected via Android CarLife (active_mode="auto", last_connected_mode="carlife")
            st = StateStore(state_path)
            st.record_phone_connected("carlife")
            self.assertEqual(st.snapshot().active_mode, "auto")
            self.assertEqual(st.snapshot().last_connected_mode, "carlife")

            # Second power-on: daemon must arm Bluetooth auto-reconnect for Android HFP-AG ("carlife")
            # AND align CarLife requested resolution to 1280x480 (matching 450RR 1280x484 viewport)!
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(enabled=False),
                state_file=state_path,
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)
            self.assertEqual(daemon.carplay_engine._bt_reconnect_mode, "carlife")
            self.assertEqual(daemon.carlife.get_status()["requested_resolution"], "1280x480")

            # Switching viewport to EasyConn full 640px updates CarLife target resolution to 1280x640
            daemon._on_launcher_state_updated(daemon.state_store.update(viewport_top=0, viewport_height=640))
            self.assertEqual(daemon.carlife.get_status()["requested_resolution"], "1280x640")

    def test_v1015_overlayfs_safe_bluetooth_linkkey_persistence(self) -> None:
        from relay.persist import sync_dir_to_overlay_lower

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            src_bt = root / "var" / "lib" / "bluetooth"
            adapter_dir = src_bt / "B0:06:EC:2E:C5:1E"
            iphone_dir = adapter_dir / "D0:6B:78:E1:4B:DD"
            vivo_dir = adapter_dir / "80:BF:21:01:15:18"
            iphone_dir.mkdir(parents=True)
            vivo_dir.mkdir(parents=True)
            (iphone_dir / "info").write_text("[General]\nTrusted=true\n[LinkKey]\nKey=1111\n", encoding="utf-8")
            (vivo_dir / "info").write_text(
                "[General]\nName=vivo X300\nTrusted=true\nServices=0000111f-0000-1000-8000-00805f9b34fb;\n[LinkKey]\nKey=2222\n",
                encoding="utf-8",
            )

            lower = root / "media" / "root-ro"
            lower_bt = lower / str(src_bt.resolve()).lstrip("/")
            lower_bt.mkdir(parents=True)
            orig_inode = lower_bt.stat().st_ino

            # 1. Sync in-place into OverlayFS lower root without EVER renaming/replacing lower_bt inode!
            ok = sync_dir_to_overlay_lower(src_bt, lower_root=lower)
            self.assertTrue(ok)
            self.assertEqual(lower_bt.stat().st_ino, orig_inode)
            synced_vivo_info = lower_bt / "B0:06:EC:2E:C5:1E" / "80:BF:21:01:15:18" / "info"
            self.assertTrue(synced_vivo_info.is_file())
            self.assertIn("Key=2222", synced_vivo_info.read_text(encoding="utf-8"))

            # 2. Removing a device and re-syncing prunes only the removed subdir while keeping lower_bt inode intact
            import shutil

            shutil.rmtree(iphone_dir)
            self.assertTrue(sync_dir_to_overlay_lower(src_bt, lower_root=lower))
            self.assertEqual(lower_bt.stat().st_ino, orig_inode)
            self.assertFalse((lower_bt / "B0:06:EC:2E:C5:1E" / "D0:6B:78:E1:4B:DD").exists())
            self.assertTrue(synced_vivo_info.is_file())

        # 3. Verify carplay_engine persists BT keys on Bonded/ServicesResolved/HFP-SLC/startup
        cp_src = (PROJECT_ROOT / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        self.assertIn("hfp_slc_established", cp_src)
        self.assertIn("startup_unsynced_keys", cp_src)
        self.assertIn("ServicesResolved", cp_src)

    def test_v1016_carlife_go_to_desktop_and_switch_to_carplay(self) -> None:
        # 1. Verify CarLifeReceiver handles GO_TO_DESKTOP (0x00010021) & MD_BACKGROUND (0x0001001C)
        #    and sends VIDEO_ENCODER_PAUSE / foreground resume commands properly
        ui_reqs: list[bool] = []
        rx = CarLifeReceiver(
            CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
            on_car_ui_requested=lambda: ui_reqs.append(True),
            enable_client_dial=False,
        )
        rx.start()
        try:
            cmd = socket.create_connection(("127.0.0.1", rx.control_port), timeout=2.0)
            cmd.settimeout(2.0)
            # Drain startup burst
            time.sleep(0.08)
            cmd.recv(4096)

            # Phone taps "返回车机桌面" -> sends MSG_CMD_GO_TO_DESKTOP (0x00010021)
            cmd.sendall(pack_cmd_message(MSG_CMD_GO_TO_DESKTOP))
            deadline = time.monotonic() + 1.5
            while len(ui_reqs) < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(ui_reqs), 1)

            # Phone sends MSG_CMD_MD_BACKGROUND (0x0001001C) -> also triggers return to Launcher UI
            cmd.sendall(pack_cmd_message(MSG_CMD_MD_BACKGROUND))
            deadline = time.monotonic() + 1.5
            while len(ui_reqs) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(ui_reqs), 2)

            # Verify request_pause() and request_foreground() emit exact CarLife CMD packets (4 * 8B)
            self.assertTrue(rx.request_pause())
            self.assertTrue(rx.request_foreground())
            raw = bytearray()
            while len(raw) < 32:
                chunk = cmd.recv(32 - len(raw))
                if not chunk:
                    break
                raw.extend(chunk)
            svcs = []
            off = 0
            while off + 8 <= len(raw):
                ln, _, svc = struct.unpack(">HHI", raw[off : off + 8])
                svcs.append(svc)
                off += 8 + ln
            self.assertIn(MSG_CMD_VIDEO_ENCODER_PAUSE, svcs)
            self.assertIn(MSG_CMD_VIDEO_ENCODER_START, svcs)
            self.assertIn(MSG_CMD_GO_TO_FOREGROUND, svcs)
            cmd.close()
        finally:
            rx.stop()

        # 2. Verify full Daemon flow: CarLife live -> GO_TO_DESKTOP -> Launcher UI -> switch to CarPlay (or resume CarLife)
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(enabled=False),
                state_file=str(Path(tmpdir) / "state.json"),
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)
            daemon.cluster.is_video_active = lambda: True  # type: ignore[method-assign]
            daemon.carlife.is_connected = lambda: True  # type: ignore[method-assign]
            paused_calls: list[bool] = []
            fg_calls: list[bool] = []
            daemon.carlife.request_pause = lambda: (paused_calls.append(True) or True)  # type: ignore[method-assign]
            daemon.carlife.request_foreground = lambda: (fg_calls.append(True) or True)  # type: ignore[method-assign]

            daemon._on_carlife_session_changed(True)
            self.assertTrue(daemon._is_phone_view_active())
            self.assertEqual(daemon._active_phone_source, "carlife")

            # Click "返回车机桌面" in vivo Jovi InCar -> Launcher Home opens on CarLife card (cursor=1)
            daemon._on_carlife_ui_requested()
            self.assertTrue(daemon._launcher_overlay_active)
            self.assertFalse(daemon._is_phone_view_active())
            self.assertEqual(daemon.launcher.page, "home")
            self.assertEqual(daemon.launcher.cursor, 1)

            # Pressing BACK on Launcher Home snaps straight back to CarLife & sends foreground wake!
            daemon._on_handlebar_action(KeyEventAction.BACK_SHORT)
            self.assertFalse(daemon._launcher_overlay_active)
            self.assertTrue(daemon._is_phone_view_active())
            self.assertEqual(len(fg_calls), 1)

            # Return to Launcher UI again, move UP to CarPlay card, press OK -> pops up confirmation dialog!
            daemon._on_carlife_ui_requested()
            daemon._on_handlebar_action(KeyEventAction.UP)  # cursor 1 -> 0 (CarPlay)
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            self.assertEqual(daemon.launcher.page, "confirm_switch")
            self.assertEqual(daemon.launcher.cursor, 0)  # default focus on "确认切换"

            # Cancel via BACK -> stays on Home with CarLife still connected!
            daemon._on_handlebar_action(KeyEventAction.BACK_SHORT)
            self.assertEqual(daemon.launcher.page, "home")

            # Open confirmation modal again and confirm -> actively disconnects CarLife & dials CarPlay!
            disconnected_cl: list[bool] = []
            switch_calls: list[str] = []
            daemon.carlife.disconnect_session = lambda: (disconnected_cl.append(True) or True)  # type: ignore[method-assign]
            daemon.carplay_engine.disconnect_for_switch = lambda mode, preferred_address=None: (  # type: ignore[method-assign]
                switch_calls.append(mode),
                daemon.carplay_engine.set_bt_reconnect_mode(mode),
            )
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            self.assertEqual(daemon.launcher.page, "confirm_switch")
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)  # Confirm switch!
            self.assertEqual(daemon.launcher.page, "guide_carplay")
            self.assertEqual(daemon.state_store.snapshot().active_mode, "carplay")
            self.assertEqual(daemon.carplay_engine._bt_reconnect_mode, "carplay")
            self.assertEqual(disconnected_cl, [True])
            self.assertEqual(switch_calls, ["carplay"])
            # Anti-fightback gate: CarLife peer probing & accept are now disabled while switching to CarPlay!
            self.assertFalse(daemon._should_probe_carlife_peers())
            self.assertFalse(daemon.carlife._accept_enabled)
            self.assertTrue(daemon.carplay_engine._accept_rtsp)

    def test_v1017_confirm_switch_carplay_to_carlife_and_cancel_option(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(enabled=False),
                state_file=str(Path(tmpdir) / "state.json"),
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)
            daemon.cluster.is_video_active = lambda: True  # type: ignore[method-assign]
            cp_live = [True]
            daemon.carplay_engine.is_video_connected = lambda: cp_live[0]  # type: ignore[method-assign]
            daemon.carlife.is_connected = lambda: False  # type: ignore[method-assign]

            daemon._on_carplay_session_changed(True)
            daemon._last_carplay_action = KeyEventAction.OK_SHORT
            daemon._last_carplay_action_s = time.monotonic()
            daemon._on_car_ui_requested()
            self.assertTrue(daemon._launcher_overlay_active)
            self.assertEqual(daemon.launcher.page, "home")
            self.assertEqual(daemon.launcher.cursor, 0)

            # Move DOWN to CarLife card & press OK -> opens confirmation dialog
            daemon._on_handlebar_action(KeyEventAction.DOWN)
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            self.assertEqual(daemon.launcher.page, "confirm_switch")

            # Move DOWN to "取消" & press OK -> cancels cleanly without disconnecting CarPlay
            daemon._on_handlebar_action(KeyEventAction.DOWN)
            self.assertEqual(daemon.launcher.cursor, 1)
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            self.assertEqual(daemon.launcher.page, "home")

            # Re-open confirmation & confirm switch CarPlay -> CarLife
            switch_calls: list[str] = []
            disc_wakes: list[bool] = []
            daemon.carplay_engine.disconnect_for_switch = lambda mode, preferred_address=None: (  # type: ignore[method-assign]
                switch_calls.append(mode),
                daemon.carplay_engine.set_accept_connections(mode != "carlife"),
                daemon.carplay_engine.set_bt_reconnect_mode(mode),
            )
            daemon.carlife.trigger_discovery_now = lambda: disc_wakes.append(True)  # type: ignore[method-assign]
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)
            self.assertEqual(daemon.launcher.page, "confirm_switch")
            daemon._on_handlebar_action(KeyEventAction.OK_SHORT)

            self.assertEqual(daemon.launcher.page, "guide_carlife")
            self.assertEqual(daemon.state_store.snapshot().active_mode, "carlife")
            self.assertEqual(switch_calls, ["carlife"])
            self.assertEqual(disc_wakes, [True])
            self.assertFalse(daemon.carplay_engine._accept_rtsp)
            self.assertTrue(daemon.carlife._accept_enabled)
            self.assertTrue(daemon._should_probe_carlife_peers())

    def test_v1018_boot_timeout_auto_fallback_and_web_phone_management(self) -> None:
        from relay.carplay_engine import (
            IAP2_IPHONE_UUID,
            classify_paired_device_type,
            select_auto_reconnect_targets,
        )

        # 1. Verify paired device classification & 12s boot auto-fallback alternation across iPhone + Android
        iphone_a = {
            "path": "/org/bluez/hci0/dev_D0_6B_78_E1_4B_DD",
            "address": "D0:6B:78:E1:4B:DD",
            "alias": "WYY的15 Pro",
            "connected": False,
            "uuids": {IAP2_IPHONE_UUID, HFP_AG_UUID},
        }
        iphone_b = {
            "path": "/org/bluez/hci0/dev_11_22_33_44_55_66",
            "address": "11:22:33:44:55:66",
            "alias": "Backup iPhone",
            "connected": False,
            "uuids": {IAP2_IPHONE_UUID},
        }
        vivo_x300 = {
            "path": "/org/bluez/hci0/dev_80_BF_21_01_15_18",
            "address": "80:BF:21:01:15:18",
            "alias": "vivo X300",
            "connected": False,
            "uuids": {HFP_AG_UUID},
        }
        self.assertEqual(classify_paired_device_type(iphone_a["uuids"]), "carplay")
        self.assertEqual(classify_paired_device_type(vivo_x300["uuids"]), "carlife")

        devs = [iphone_a, iphone_b, vivo_x300]
        # Before fallback: strictly dials preferred Android (vivo X300)
        m0, t0 = select_auto_reconnect_targets(devs, preferred_mode="carlife", fallback_active=False, attempt=1)
        self.assertEqual(m0, "carlife")
        self.assertEqual([d["alias"] for d in t0], ["vivo X300"])

        # After 12s boot fallback: alternates odd/even turns between iPhone and Android!
        m1, t1 = select_auto_reconnect_targets(devs, preferred_mode="carlife", fallback_active=True, attempt=1)
        m2, t2 = select_auto_reconnect_targets(devs, preferred_mode="carlife", fallback_active=True, attempt=2)
        self.assertEqual(m1, "carplay")
        self.assertEqual([d["alias"] for d in t1], ["WYY的15 Pro", "Backup iPhone"])
        self.assertEqual(m2, "carlife")
        self.assertEqual([d["alias"] for d in t2], ["vivo X300"])

        # Preferred MAC prioritization (Web Portal one-click target device)
        m3, t3 = select_auto_reconnect_targets(
            devs, preferred_mode="carplay", preferred_address="11:22:33:44:55:66", fallback_active=False, attempt=1
        )
        self.assertEqual(m3, "carplay")
        self.assertEqual(t3[0]["address"], "11:22:33:44:55:66")

        # 2. Verify boot fallback widens BOTH accept gates even when active_mode="carlife" & auto-updates on connect
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = str(Path(tmpdir) / "state.json")
            StateStore(state_path).update(active_mode="carlife", has_paired_phone=True, last_connected_mode="carlife")
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(bind_host="127.0.0.1", port=0, enabled=True),
                state_file=state_path,
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)
            # v1.0.19: pure manual switching defaults allow_fallback=False
            self.assertFalse(daemon.carplay_engine._bt_allow_fallback)
            self.assertFalse(daemon.carplay_engine._accept_rtsp)

            daemon._on_bt_fallback_widened()
            self.assertTrue(daemon.carplay_engine._accept_rtsp)
            self.assertTrue(daemon.carlife._accept_enabled)

            # Connecting CarPlay records last_connected_mode='carplay' and clears widened flag
            daemon._on_phone_connected("carplay")
            self.assertEqual(daemon.state_store.snapshot().last_connected_mode, "carplay")
            self.assertFalse(daemon._boot_fallback_widened)

            # 3. Verify Web Portal /api/phones, /api/phones/switch, and single-device /api/phones/forget
            mock_paired = [
                {"address": "D0:6B:78:E1:4B:DD", "alias": "WYY的15 Pro", "type": "carplay", "connected": False, "trusted": True},
                {"address": "80:BF:21:01:15:18", "alias": "vivo X300", "type": "carlife", "connected": True, "trusted": True},
            ]
            daemon.carplay_engine.list_paired_devices = lambda: [dict(x) for x in mock_paired]  # type: ignore[method-assign]

            def _mock_remove(addr: str) -> bool:
                before = len(mock_paired)
                mock_paired[:] = [d for d in mock_paired if d["address"] != addr]
                return len(mock_paired) < before

            daemon.carplay_engine.remove_paired_device = _mock_remove  # type: ignore[method-assign]
            sw_targets: list[tuple[str, Optional[str]]] = []
            daemon.carplay_engine.disconnect_for_switch = (  # type: ignore[method-assign]
                lambda mode, preferred_address=None: sw_targets.append((mode, preferred_address))
            )

            daemon.web_portal.start()
            try:
                base = f"http://127.0.0.1:{daemon.web_portal.port}"
                with urllib.request.urlopen(base + "/", timeout=2.0) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertIn("已配对手机与一键切换", html)
                    self.assertIn("/api/phones/switch", html)
                    self.assertIn("/api/phones/forget", html)

                with urllib.request.urlopen(base + "/api/phones", timeout=2.0) as resp:
                    pdata = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(pdata["ok"])
                    self.assertEqual(len(pdata["phones"]), 2)

                # One-click switch to specific iPhone MAC via Web Portal
                sreq = urllib.request.Request(
                    base + "/api/phones/switch",
                    data=json.dumps({"mode": "carplay", "address": "D0:6B:78:E1:4B:DD"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(sreq, timeout=2.0) as resp:
                    sres = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(sres["ok"])
                    self.assertEqual(sres["mode"], "carplay")
                self.assertEqual(sw_targets, [("carplay", "D0:6B:78:E1:4B:DD")])

                # Single-device delete vivo X300 -> keeps WYY's iPhone intact & has_paired_phone=True!
                dreq = urllib.request.Request(
                    base + "/api/phones/forget",
                    data=json.dumps({"address": "80:BF:21:01:15:18"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(dreq, timeout=2.0) as resp:
                    dres = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(dres["ok"])
                    self.assertEqual(dres["remaining"], 1)
                self.assertTrue(daemon.state_store.snapshot().has_paired_phone)
                self.assertEqual([d["address"] for d in mock_paired], ["D0:6B:78:E1:4B:DD"])
            finally:
                daemon.web_portal.stop()

    def test_v1019_long_press_cursor_repeat_manual_switch_and_bt_resilience(self) -> None:
        import ast
        import builtins
        import urllib.request

        from relay.carplay_engine import (
            HFP_AG_UUID,
            IAP2_IPHONE_UUID,
            select_auto_reconnect_targets,
        )

        # 1. Static AST audit across ALL relay/*.py ensuring ZERO missing stdlib imports (prevents NameError: sys)
        relay_dir = Path(__file__).resolve().parent.parent / "relay"
        builtin_names = set(dir(builtins)) | {"__name__", "__file__", "__doc__", "__package__", "__spec__"}
        stdlib_watch = {
            "sys", "os", "time", "re", "json", "math", "shutil", "subprocess", "socket",
            "struct", "select", "threading", "signal", "glob", "contextlib", "hashlib",
            "hmac", "uuid", "io", "logging", "queue", "collections", "zlib", "tempfile",
            "tarfile", "zipfile",
        }
        for py_path in sorted(relay_dir.glob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), str(py_path))
            mod_defs = set(builtin_names)
            for stmt in tree.body:
                if isinstance(stmt, ast.Import):
                    for a in stmt.names:
                        mod_defs.add(a.asname or a.name.split(".")[0])
                elif isinstance(stmt, ast.ImportFrom):
                    for a in stmt.names:
                        mod_defs.add(a.asname or a.name)
                elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    mod_defs.add(stmt.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    if node.id in stdlib_watch and node.id not in mod_defs:
                        # Also allow local function-level imports
                        self.fail(f"Undefined stdlib name '{node.id}' in {py_path.name}:{node.lineno}")

        # 2. Verify long-press UP / DOWN fast cursor repeat + UP+DOWN 3s combo safety
        clock = FakeClock(10.0)
        cfg = GpioConfig(
            debounce_ms=6,
            nav_repeat_delay_ms=380,
            nav_repeat_interval_ms=130,
            combo_reset_bt_ms=3000,
        )
        backend = MockGpioBackend()
        ctrl = GpioHandlebarController(cfg, backend=backend, clock=clock)
        actions: list[KeyEventAction] = []
        ctrl.on_action = actions.append
        ctrl.start(spawn_thread=False)

        def tick(dt: float) -> None:
            clock.advance(dt)
            ctrl.step()

        # In OEM_PASSTHROUGH: holding DOWN for 1.0s emits ZERO events
        backend.set_input_level(cfg.line_down, 0)
        tick(0.000)
        tick(0.008)
        for _ in range(10):
            tick(0.100)
        backend.set_input_level(cfg.line_down, 1)
        tick(0.000)
        tick(0.008)
        self.assertEqual(actions, [])

        # Enter CARPLAY_INTERCEPT
        ctrl.set_casting_active(True)
        # Short tap DOWN (200ms < 380ms) -> exactly 1 DOWN
        backend.set_input_level(cfg.line_down, 0)
        tick(0.000)
        tick(0.008)
        tick(0.200)
        backend.set_input_level(cfg.line_down, 1)
        tick(0.000)
        tick(0.008)
        self.assertEqual(actions, [KeyEventAction.DOWN])

        # Long hold DOWN (380ms + 3 * 130ms = 770ms) -> 1 initial + 3 repeats = 4 DOWNs
        actions.clear()
        backend.set_input_level(cfg.line_down, 0)
        tick(0.000)
        tick(0.008)  # initial press
        self.assertEqual(actions, [KeyEventAction.DOWN])
        tick(0.370)  # 370ms < 380ms -> still 1
        self.assertEqual(actions, [KeyEventAction.DOWN])
        tick(0.020)  # 390ms >= 380ms -> 2nd
        self.assertEqual(len(actions), 2)
        tick(0.135)  # +135ms -> 3rd
        self.assertEqual(len(actions), 3)
        tick(0.135)  # +135ms -> 4th
        self.assertEqual(actions, [KeyEventAction.DOWN] * 4)
        backend.set_input_level(cfg.line_down, 1)
        tick(0.000)
        tick(0.008)
        tick(0.300)  # After release -> no further repeats
        self.assertEqual(len(actions), 4)

        # Long hold UP -> repeats UP cleanly
        actions.clear()
        backend.set_input_level(cfg.line_up, 0)
        tick(0.000)
        tick(0.008)
        tick(0.390)
        tick(0.135)
        backend.set_input_level(cfg.line_up, 1)
        tick(0.000)
        tick(0.008)
        self.assertEqual(actions, [KeyEventAction.UP] * 3)

        # Staggered UP + DOWN simultaneous 3s hold -> suppresses repeat & fires RESET_BT_PAIRING cleanly
        actions.clear()
        backend.set_input_level(cfg.line_up, 0)
        tick(0.000)
        tick(0.008)  # initial UP
        tick(0.025)
        backend.set_input_level(cfg.line_down, 0)
        tick(0.000)
        tick(0.008)  # initial DOWN; now both held -> repeats cancelled!
        for _ in range(32):  # 3.2s held together
            tick(0.100)
        self.assertEqual(actions.count(KeyEventAction.UP), 1)
        self.assertEqual(actions.count(KeyEventAction.DOWN), 1)
        self.assertEqual(actions.count(KeyEventAction.RESET_BT_PAIRING), 1)
        backend.set_input_level(cfg.line_up, 1)
        backend.set_input_level(cfg.line_down, 1)
        tick(0.000)
        tick(0.008)
        ctrl.stop()

        # 3. Verify Android device without cached HFP-AG UUID is still selected for CarLife auto-reconnect
        devs = [
            {"path": "/dev/cp", "address": "AA:11", "alias": "iPhone", "connected": False, "uuids": {IAP2_IPHONE_UUID}},
            {"path": "/dev/cl_uncached", "address": "BB:22", "alias": "vivo X300", "connected": False, "uuids": {"0000110a-0000-1000-8000-00805f9b34fb"}},
            {"path": "/dev/cl_hfp", "address": "CC:33", "alias": "Xiaomi", "connected": False, "uuids": {HFP_AG_UUID}},
        ]
        dm, t = select_auto_reconnect_targets(devs, preferred_mode="carlife", fallback_active=False, attempt=1)
        self.assertEqual(dm, "carlife")
        self.assertEqual([d["alias"] for d in t], ["Xiaomi", "vivo X300"])

        # 4. Verify Web Portal removed redundant active_mode dropdown & enforces strict manual switching
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = str(Path(tmpdir) / "state.json")
            StateStore(state_path).update(active_mode="carlife", has_paired_phone=True, last_connected_mode="carlife")
            rcfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(bind_host="127.0.0.1", port=0, enabled=True),
                state_file=state_path,
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(rcfg)
            self.assertFalse(daemon.carplay_engine._bt_allow_fallback)
            self.assertFalse(daemon.carplay_engine._accept_rtsp)
            self.assertTrue(daemon._should_probe_carlife_peers())
            cp_st = daemon.carplay_engine.get_status()
            self.assertIn("bluetooth_error", cp_st)
            self.assertEqual(cp_st["bt_reconnect_mode"], "carlife")

            daemon.web_portal.start()
            try:
                base = f"http://127.0.0.1:{daemon.web_portal.port}"
                with urllib.request.urlopen(base + "/", timeout=2.0) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertNotIn('id="active_mode"', html)
                    self.assertIn('id="stActiveMode"', html)
                    self.assertIn('id="btnModeCp"', html)
                    self.assertIn('id="btnModeCl"', html)

                # Switch manually to CarPlay via Web Portal -> locks CarPlay gate & closes CarLife probe
                req = urllib.request.Request(
                    base + "/api/phones/switch",
                    data=json.dumps({"mode": "carplay"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["active_mode"], "carplay")
                self.assertTrue(daemon.carplay_engine._accept_rtsp)
                self.assertFalse(daemon._should_probe_carlife_peers())
                self.assertEqual(daemon.carplay_engine._bt_reconnect_mode, "carplay")
                self.assertFalse(daemon.carplay_engine._bt_allow_fallback)
            finally:
                daemon.web_portal.stop()

        # 5. Verify BlueZ D-Bus server source enforces thread-safe private buses & org.bluez auto-recovery
        ce_src = (relay_dir / "carplay_engine.py").read_text(encoding="utf-8")
        self.assertIn("dbus.SystemBus(private=True", ce_src)
        self.assertIn("threads_init", ce_src)
        self.assertIn("NameOwnerChanged", ce_src)

    def test_v1020_up_ok_bt_reset_combo_and_unpaired_bt_guard(self) -> None:
        # 1. Kove 450RR single-rocker safe combo: UP + OK >= 3s suppresses UP repeat, SIRI, and stray OK_SHORT
        clock = FakeClock(20.0)
        cfg = GpioConfig(
            debounce_ms=6,
            ok_long_press_ms=650,
            nav_repeat_delay_ms=380,
            nav_repeat_interval_ms=130,
            combo_reset_bt_ms=3000,
        )
        backend = MockGpioBackend()
        ctrl = GpioHandlebarController(cfg, backend=backend, clock=clock)
        actions: list[KeyEventAction] = []
        ctrl.on_action = actions.append
        ctrl.start(spawn_thread=False)
        ctrl.set_casting_active(True)
        ctrl.set_ok_double_click_enabled(False)

        def tick(dt: float) -> None:
            clock.advance(dt)
            ctrl.step()

        # Staggered press: UP then OK 30ms later -> hold 3.2s -> release both
        backend.set_input_level(cfg.line_up, 0)
        tick(0.000)
        tick(0.008)  # 1 initial UP
        tick(0.025)
        backend.set_input_level(cfg.line_ok, 0)
        tick(0.000)
        tick(0.008)  # now UP+OK both held
        for _ in range(32):  # 3.2s
            tick(0.100)
        backend.set_input_level(cfg.line_up, 1)
        backend.set_input_level(cfg.line_ok, 1)
        tick(0.000)
        tick(0.008)
        tick(0.300)

        self.assertEqual(actions.count(KeyEventAction.UP), 1)
        self.assertNotIn(KeyEventAction.SIRI, actions)
        self.assertNotIn(KeyEventAction.OK_SHORT, actions)
        self.assertEqual(actions.count(KeyEventAction.RESET_BT_PAIRING), 1)

        # In OEM_PASSTHROUGH, UP + OK >= 3s also triggers RESET_BT_PAIRING without entering CARPLAY_INTERCEPT
        actions.clear()
        ctrl.set_casting_active(False)
        self.assertEqual(ctrl.state, SystemState.OEM_PASSTHROUGH)
        backend.set_input_level(cfg.line_up, 0)
        backend.set_input_level(cfg.line_ok, 0)
        tick(0.000)
        tick(0.008)
        for _ in range(32):
            tick(0.100)
        self.assertEqual(ctrl.state, SystemState.OEM_PASSTHROUGH)
        self.assertEqual(actions, [KeyEventAction.RESET_BT_PAIRING])
        ctrl.stop()

        # 2. Verify unpaired BT guard, startup ghost stub cleanup, and Web Portal 450RR combo hint
        relay_dir = Path(__file__).resolve().parent.parent / "relay"
        ce_src = (relay_dir / "carplay_engine.py").read_text(encoding="utf-8")
        self.assertIn("_cleanup_unpaired_ghost_devices", ce_src)
        self.assertIn("if not paired:", ce_src)
        self.assertIn("if not bonded:", ce_src)
        wp_src = (relay_dir / "web_portal.py").read_text(encoding="utf-8")
        self.assertIn("▲+确认", wp_src)
        self.assertNotIn("▲+▼", wp_src)

    def test_v1021_h264_gop_overflow_guard_and_web_ota_button_swap(self) -> None:
        # 1. Verify RkMppVideoPipeline anti-corruption guard: 64-frame queue, no +showall,
        #    overflow gates broken-GOP P-frames and triggers phone IDR until clean IDR arrives.
        idr_requests: list[int] = []
        pipe = RkMppVideoPipeline(
            ClusterConfig(),
            on_encoded_frame=lambda _f, _k: None,
            backend_mode="ffmpeg_x264",
            on_need_input_keyframe=lambda: idr_requests.append(1),
        )
        self.assertEqual(pipe._in_queue.maxsize, 64)
        cmd = pipe._build_command("ffmpeg_x264")
        self.assertIn("+fast", cmd)
        self.assertNotIn("+fast+showall", cmd)

        # Fill all 64 slots with P-frames without starting writer thread -> next P-frame overflows
        p_frame = b"\x00\x00\x00\x01\x41\x9a\x00\x01"
        idr_frame = b"\x00\x00\x00\x01\x65\x88\x84\x00"
        for _ in range(64):
            pipe._enqueue_nonblocking(p_frame, is_keyframe=False)
        self.assertFalse(pipe._awaiting_clean_idr)
        self.assertEqual(len(idr_requests), 0)

        # 65th P-frame overflows -> sets _awaiting_clean_idr=True & requests fresh phone IDR
        pipe._enqueue_nonblocking(p_frame, is_keyframe=False)
        self.assertTrue(pipe._awaiting_clean_idr)
        self.assertEqual(len(idr_requests), 1)

        # Even if queue drains partially, subsequent broken-GOP P-frames stay gated until a clean IDR arrives!
        pipe._in_queue.get_nowait()
        self.assertEqual(pipe._in_queue.qsize(), 63)
        pipe._enqueue_nonblocking(p_frame, is_keyframe=False)
        self.assertEqual(pipe._in_queue.qsize(), 63)
        self.assertTrue(pipe._awaiting_clean_idr)

        # Clean IDR arrives -> clears _awaiting_clean_idr and enqueues cleanly!
        pipe._enqueue_nonblocking(idr_frame, is_keyframe=True, is_critical=True)
        self.assertFalse(pipe._awaiting_clean_idr)
        self.assertEqual(pipe._in_queue.qsize(), 64)

        # 2. Verify Web Portal swapped Export Logs into main btn-row and tucked Rollback into bottom text link
        wp_src = (Path(__file__).resolve().parent.parent / "relay" / "web_portal.py").read_text(encoding="utf-8")
        btn_row_start = wp_src.index('id="btnOta"')
        btn_row_end = wp_src.index('id="otaProgress"', btn_row_start)
        ota_btn_row = wp_src[btn_row_start:btn_row_end]
        self.assertIn('id="btnExportLogs"', ota_btn_row)
        self.assertNotIn('id="btnRollback"', ota_btn_row)
        footer_slice = wp_src[btn_row_end : btn_row_end + 450]
        self.assertIn('id="btnRollback"', footer_slice)

    def test_v1022_bt_anti_double_dial_switch_serialization_and_stuck_acl_kick(self) -> None:
        import threading

        from relay.carplay_engine import BluetoothIAP2Server, WirelessCarPlayEngine

        # 1. Verify _on_device_connected_fallback returns immediately (no sleep, no double-dial)
        #    when _auto_reconnect_loop is actively dialing or just finished dialing the same device!
        bt = BluetoothIAP2Server(
            config=CarPlayEngineConfig(enabled=True, bluetooth_enabled=False),
            identity=None,  # type: ignore[arg-type]
            device_id="B0:06:EC:2E:C5:1E",
            is_rtsp_connected=lambda: False,
        )
        dev_path = "/org/bluez/hci0/dev_D0_6B_78_E1_4B_DD"
        bt._dialing_devices.add(dev_path)
        t0 = time.monotonic()
        bt._on_device_connected_fallback(dev_path)
        self.assertLess(time.monotonic() - t0, 0.15)
        bt._dialing_devices.discard(dev_path)

        bt._last_dial_end_s[dev_path] = time.monotonic()
        t1 = time.monotonic()
        bt._on_device_connected_fallback(dev_path)
        self.assertLess(time.monotonic() - t1, 0.15)

        # 2. Verify disconnect_for_switch serializes old-phone BT teardown asynchronously with _bt_switching_evt
        eng = WirelessCarPlayEngine(CarPlayEngineConfig(enabled=False))
        events: list[str] = []
        done = threading.Event()

        class _FakeBt:
            def __init__(self) -> None:
                self.switching = False

            def set_bt_reconnect_mode(self, mode: str, **kw: Any) -> None:
                events.append(f"mode:{mode}:wake={kw.get('wake')}")

            def set_switching(self, active: bool) -> None:
                self.switching = active
                events.append(f"switch:{active}")

            def disconnect_devices_by_role(self, role: str) -> int:
                events.append(f"disconnect:{role}:switching={self.switching}")
                return 0

            def trigger_reconnect_now(self) -> None:
                events.append(f"wake:switching={self.switching}")
                done.set()

        eng.bt_server = _FakeBt()  # type: ignore[assignment]
        eng.disconnect_for_switch("carplay")
        self.assertTrue(done.wait(timeout=2.0))
        self.assertEqual(
            events,
            [
                "mode:carplay:wake=False",
                "switch:True",
                "disconnect:carlife:switching=True",
                "switch:False",
                "wake:switching=False",
            ],
        )

        # 3. Verify stuck-ACL watchdog & long iAP2 timeout exist in carplay_engine.py
        ce_src = (Path(__file__).resolve().parent.parent / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        self.assertIn("stuck_acl_since", ce_src)
        self.assertIn("ConnectProfile(IAP2_IPHONE_UUID, timeout=28.0)", ce_src)

    def test_v1024_custom_night_schedule_clock_sync_and_bt_reconnect_stability(self) -> None:
        import calendar
        import urllib.request

        from relay.carplay_engine import parse_ble_current_time, parse_ble_local_time_info
        from relay.state_store import resolve_night_mode, sanitize_hhmm

        # 1. Custom overnight & same-day schedules + explicit UTC+8 timezone offset
        def cst_epoch(y: int, mo: int, d: int, h: int, mi: int) -> float:
            return float(calendar.timegm((y, mo, d, h, mi, 0, 0, 0, 0)) - 480 * 60)

        self.assertEqual(sanitize_hhmm("7:5", "18:30"), "07:05")
        self.assertEqual(sanitize_hhmm("99:99", "18:30"), "18:30")
        self.assertFalse(
            resolve_night_mode("auto", night_start="19:15", night_end="05:45", utc_epoch=cst_epoch(2026, 12, 6, 19, 14), tz_offset_min=480)
        )
        self.assertTrue(
            resolve_night_mode("auto", night_start="19:15", night_end="05:45", utc_epoch=cst_epoch(2026, 12, 6, 19, 15), tz_offset_min=480)
        )
        self.assertTrue(
            resolve_night_mode("auto", night_start="19:15", night_end="05:45", utc_epoch=cst_epoch(2026, 12, 6, 5, 44), tz_offset_min=480)
        )
        self.assertFalse(
            resolve_night_mode("auto", night_start="19:15", night_end="05:45", utc_epoch=cst_epoch(2026, 12, 6, 5, 45), tz_offset_min=480)
        )
        self.assertTrue(
            resolve_night_mode("auto", night_start="09:00", night_end="17:00", utc_epoch=cst_epoch(2026, 12, 6, 12, 0), tz_offset_min=480)
        )
        self.assertFalse(
            resolve_night_mode("auto", night_start="09:00", night_end="17:00", utc_epoch=cst_epoch(2026, 12, 6, 20, 0), tz_offset_min=480)
        )

        # 2. BLE GATT Current Time (0x2A2B) & Local Time Information (0x2A0F) parsing
        raw_ct = struct.pack("<HBBBBB", 2026, 12, 6, 13, 25, 40) + b"\x07\x00\x00"
        self.assertEqual(parse_ble_current_time(raw_ct), (2026, 12, 6, 13, 25, 40))
        self.assertIsNone(parse_ble_current_time(b"\x01\x02"))
        self.assertIsNone(parse_ble_current_time(struct.pack("<HBBBBB", 2020, 12, 6, 13, 25, 40)))
        self.assertEqual(parse_ble_local_time_info(struct.pack("<bB", 32, 0)), 480)
        self.assertEqual(parse_ble_local_time_info(struct.pack("<bB", 32, 4)), 540)
        self.assertIsNone(parse_ble_local_time_info(struct.pack("<bB", -128, 0)))

        # 3. Live daemon + Web Portal /api/time & custom schedule updates push CarPlay setNightMode immediately
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(enabled=True, bind_host="127.0.0.1", port=0),
                state_file=str(root / "state.json"),
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)
            night_pushes: list[bool] = []
            switch_calls: list[str] = []
            daemon.carplay_engine.set_night_mode = lambda night: night_pushes.append(bool(night))  # type: ignore[method-assign]
            orig_disconnect = daemon.carplay_engine.disconnect_for_switch

            def _track_switch(mode: str, *, preferred_address: Optional[str] = None) -> None:
                switch_calls.append(mode)
                orig_disconnect(mode, preferred_address=preferred_address)

            daemon.carplay_engine.disconnect_for_switch = _track_switch  # type: ignore[method-assign]
            daemon.web_portal.start()
            try:
                base = f"http://127.0.0.1:{daemon.web_portal.port}"

                def _post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
                    req = urllib.request.Request(
                        base + path,
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=2.0) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                # Nighttime clock sync (22:50 CST) -> night=True
                res1 = _post("/api/time", {"epoch_ms": cst_epoch(2026, 12, 6, 22, 50) * 1000.0, "tz_offset_min": 480})
                self.assertTrue(res1["ok"])
                self.assertEqual(res1["box_time"], "22:50")
                self.assertTrue(res1["clock_synced"])
                self.assertTrue(res1["night_mode_active"])
                self.assertEqual(night_pushes[-1], True)

                # Daytime clock sync (13:15 CST) -> live flip to night=False!
                res2 = _post("/api/time", {"epoch_ms": cst_epoch(2026, 12, 6, 13, 15) * 1000.0, "tz_offset_min": 480})
                self.assertTrue(res2["ok"])
                self.assertEqual(res2["box_time"], "13:15")
                self.assertFalse(res2["night_mode_active"])
                self.assertEqual(night_pushes[-1], False)

                # Custom schedule 13:00..15:00 via /api/config -> flips live to night=True without dropping BT!
                switch_calls.clear()
                res3 = _post("/api/config", {"night_mode": "auto", "night_start": "13:00", "night_end": "15:00"})
                self.assertTrue(res3["ok"])
                self.assertEqual(night_pushes[-1], True)
                self.assertEqual(switch_calls, [])

                # Persisted in /api/status
                with urllib.request.urlopen(base + "/api/status", timeout=2.0) as resp:
                    st_resp = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(st_resp["state"]["night_start"], "13:00")
                self.assertEqual(st_resp["state"]["night_end"], "15:00")
                self.assertEqual(st_resp["runtime"]["box_time"], "13:15")
                self.assertTrue(st_resp["runtime"]["clock_synced"])

                # BT GATT CTS callback at 16:10 CST -> flips live back to night=False!
                daemon._on_local_time_synced((2026, 12, 6, 16, 10, 0), 480, "bt_cts")
                self.assertEqual(daemon._box_local_time_str(), "16:10")
                self.assertEqual(night_pushes[-1], False)

                # Changing active_mode from carplay -> carlife via Launcher state update disconnects old BT role
                switch_calls.clear()
                updated_cl = daemon.state_store.update(active_mode="carlife")
                daemon._on_launcher_state_updated(updated_cl)
                self.assertEqual(switch_calls, ["carlife"])
            finally:
                daemon.web_portal.stop()

        # 4. Verify BlueZ InProgress backoff, clean Disconnect polling, HFP 14s re-wake & Web Portal time controls
        ce_src = (Path(__file__).resolve().parent.parent / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        self.assertIn("def _disconnect_and_wait_closed", ce_src)
        self.assertIn("in_progress_since", ce_src)
        self.assertIn("ConnectProfile(HFP_AG_UUID, timeout=10.0)", ce_src)
        self.assertIn("cycling HFP once to wake Android CarLife/Jovi", ce_src)
        self.assertIn("00002a2b-0000-1000-8000-00805f9b34fb", ce_src)
        wp_src = (Path(__file__).resolve().parent.parent / "relay" / "web_portal.py").read_text(encoding="utf-8")
        self.assertIn('id="night_start"', wp_src)
        self.assertIn('id="night_end"', wp_src)
        self.assertIn("/api/time", wp_src)

    def test_v1025_p1_p2_power_loss_protection_reconnect_metrics_and_bt_adapter(self) -> None:
        import calendar
        import urllib.request

        from relay.carplay_engine import (
            HFP_REWAKE_MAX_RETRIES,
            BluetoothIAP2Server,
            sanitize_bt_adapter,
        )
        from relay.config import get_bike_profile
        from relay.ota_manager import IN_PROGRESS_MARKER, OtaManager
        from relay.state_store import resolve_night_mode

        # 1. P1: Unsynced clock in night_mode='auto' defaults to daytime (False), never bogus 22:50 night
        night_epoch = float(calendar.timegm((2026, 12, 6, 22, 50, 0, 0, 0, 0)) - 480 * 60)
        self.assertFalse(resolve_night_mode("auto", utc_epoch=night_epoch, tz_offset_min=480, clock_synced=False))
        self.assertTrue(resolve_night_mode("auto", utc_epoch=night_epoch, tz_offset_min=480, clock_synced=True))
        self.assertTrue(resolve_night_mode("night", utc_epoch=night_epoch, tz_offset_min=480, clock_synced=False))

        # 2. P1/P2: Bounded HFP re-wake retries (max 2) & CarPlay mode skips Android HFP-AG dial
        self.assertEqual(HFP_REWAKE_MAX_RETRIES, 2)
        ce_src = (Path(__file__).resolve().parent.parent / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        self.assertIn("hfp_rewake_counts", ce_src)
        self.assertIn("carlife_connected_in_cycle", ce_src)
        self.assertIn("allow_android_hfp = (not self._auto_reconnect_enabled) or self._fallback_active", ce_src)
        self.assertNotIn('"/org/bluez/hci0"', ce_src)

        # 3. P2/P3: Configurable BT adapter + Web Portal defaults to 192.168.50.1 with safe fallback
        self.assertEqual(sanitize_bt_adapter("hci1"), "hci1")
        self.assertEqual(sanitize_bt_adapter("/org/bluez/hci2"), "hci2")
        self.assertEqual(sanitize_bt_adapter("bad;cmd"), "hci0")
        bt = BluetoothIAP2Server(
            config=CarPlayEngineConfig(enabled=True, bluetooth_enabled=False, bluetooth_adapter="hci1"),
            identity=None,  # type: ignore[arg-type]
            device_id="B0:06:EC:2E:C5:1E",
            is_rtsp_connected=lambda: False,
        )
        self.assertEqual(bt._adapter_name, "hci1")
        self.assertEqual(bt._adapter_path, "/org/bluez/hci1")
        self.assertEqual(WebPortalConfig().bind_host, "192.168.50.1")
        prof = get_bike_profile("kove_450rr", bt_adapter="hci1", web_host="127.0.0.1")
        self.assertEqual(prof.carplay_engine.bluetooth_adapter, "hci1")
        self.assertEqual(prof.web_portal.bind_host, "127.0.0.1")

        # 4. Reconnect timing metrics + /api/logs export + 192.168.50.1 graceful non-Linux fallback
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cfg = RelayConfig(
                cluster=ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0),
                carlife=CarLifeConfig(bind_host="127.0.0.1", control_port=0, video_port=0, touch_control_port=0),
                carplay=CarPlayBridgeConfig(bind_host="127.0.0.1", video_ingest_port=0, control_port=0),
                carplay_engine=CarPlayEngineConfig(enabled=False),
                web_portal=WebPortalConfig(enabled=True, bind_host="192.168.50.1", port=0),
                state_file=str(root / "state.json"),
                use_mock_gpio=True,
                video_backend="passthrough",
            )
            daemon = SiQiZero3WDaemon(cfg)
            # Before clock sync, auto night mode must default to Day (False)
            self.assertFalse(daemon.get_runtime_status()["night_mode_active"])
            daemon._on_phone_connected("carplay")
            daemon._on_confirm_phone_switch("carlife")
            daemon._on_phone_connected("carlife")
            rm = daemon.get_runtime_status()["reconnect_metrics"]
            self.assertIsNotNone(rm["boot_to_first_connect_s"])
            self.assertEqual([h["trigger"] for h in rm["history"]], ["boot", "switch"])
            self.assertEqual([h["mode"] for h in rm["history"]], ["carplay", "carlife"])

            daemon.web_portal.start()
            try:
                host = daemon.web_portal._server.server_address[0]
                with urllib.request.urlopen(f"http://{host}:{daemon.web_portal.port}/api/logs", timeout=2.0) as resp:
                    log_txt = resp.read().decode("utf-8")
                self.assertIn("Reconnect Metrics:", log_txt)
                self.assertIn('"boot_to_first_connect_s"', log_txt)
            finally:
                daemon.web_portal.stop()

        # 5. Power-loss protection: interrupted OTA auto-rolls back cleanly on next startup
        with tempfile.TemporaryDirectory() as tmpdir:
            t = Path(tmpdir)
            install_dir = t / "app"
            backup_dir = t / "bak"
            (install_dir / "relay").mkdir(parents=True)
            (install_dir / "relay" / "main.py").write_text("# CORRUPTED HALF-WRITTEN\n", encoding="utf-8")
            (install_dir / "VERSION").write_text("1.0.25\n", encoding="utf-8")

            (backup_dir / "relay").mkdir(parents=True)
            (backup_dir / "relay" / "main.py").write_text("# GOOD v1.0.24\n", encoding="utf-8")
            (backup_dir / "VERSION").write_text("1.0.24\n", encoding="utf-8")
            (backup_dir / IN_PROGRESS_MARKER).write_text(
                json.dumps({"from": "1.0.24", "to": "1.0.25", "ts": 1796500000}),
                encoding="utf-8",
            )

            mgr = OtaManager(install_dir=str(install_dir), backup_dir=str(backup_dir), restart_fn=lambda: None)
            rec = mgr.recover_interrupted_upgrade()
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertTrue(rec["recovered"])
            self.assertEqual(rec["restored_version"], "1.0.24")
            self.assertEqual((install_dir / "VERSION").read_text(encoding="utf-8").strip(), "1.0.24")
            self.assertIn("GOOD v1.0.24", (install_dir / "relay" / "main.py").read_text(encoding="utf-8"))
            self.assertFalse((backup_dir / IN_PROGRESS_MARKER).exists())
            # Second startup after recovery must be a fast no-op
            self.assertIsNone(mgr.recover_interrupted_upgrade())

    def test_v1026_single_thread_bt_dial_silent_inprogress_and_clean_hci_boot(self) -> None:
        from relay.carplay_engine import BluetoothIAP2Server

        # 1. Verify DBus error formatter & InProgress detector catch all BlueZ 5.66 variants
        class _FakeDBusExc(Exception):
            def get_dbus_name(self) -> str:
                return "org.bluez.Error.InProgress"

            def get_dbus_message(self) -> str:
                return "In Progress"

        formatted = BluetoothIAP2Server._format_dbus_error(_FakeDBusExc("In Progress"))
        self.assertIn("org.bluez.Error.InProgress", formatted)
        self.assertTrue(BluetoothIAP2Server._is_in_progress_error(formatted))
        self.assertTrue(BluetoothIAP2Server._is_in_progress_error("In Progress"))
        self.assertTrue(BluetoothIAP2Server._is_in_progress_error("Operation already in progress"))
        self.assertTrue(BluetoothIAP2Server._is_in_progress_error("org.freedesktop.DBus.Error.NoReply"))
        self.assertFalse(BluetoothIAP2Server._is_in_progress_error("Host is down"))

        # 2. Verify _on_device_connected_fallback NEVER calls _dial_profile_quiet directly
        #    (all ConnectProfile calls strictly serialized inside _auto_reconnect_loop!)
        ce_src = (Path(__file__).resolve().parent.parent / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        fb_start = ce_src.index("def _on_device_connected_fallback(")
        fb_end = ce_src.index("def _dial_profile_quiet(", fb_start)
        fb_body = ce_src[fb_start:fb_end]
        self.assertNotIn("_dial_profile_quiet(", fb_body)
        self.assertIn("self._reconnect_evt.set()", fb_body)

        # 3. Verify silent ConnectProfile return check, adapter power-cycle recovery, and NO 2.56s Page Timeout
        self.assertIn("returned in %.2fs without RFCOMM (BlueZ InProgress", ce_src)
        self.assertIn("def _power_cycle_adapter(", ce_src)
        self.assertNotIn('"0x03", "0x0018"', ce_src)

        # 4. Verify main.py no longer blasts raw hcitool cmd during runtime Wi-Fi tuning
        main_src = (Path(__file__).resolve().parent.parent / "relay" / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("hcitool", main_src)

    def test_v1027_oem_hfp_first_iphone_bootstrap_and_safe_bluetoothd_recovery(self) -> None:
        ce_src = (Path(__file__).resolve().parent.parent / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        # 1. OEM HFP-AG bootstrap runs first for disconnected paired iPhones, waiting for inbound iAP2 (server)
        self.assertIn("OEM HFP-AG bootstrap", ce_src)
        self.assertIn("hfp_bootstrapped_at", ce_src)
        self.assertIn("ConnectProfile(HFP_AG_UUID, timeout=10.0)", ce_src)
        self.assertIn("inbound iAP2 (server) opened cleanly after HFP bootstrap", ce_src)
        # 2. Recovery restarts bluetooth.service cleanly instead of toggling Adapter1.Powered=False on AIC8800D80
        pc_start = ce_src.index("def _power_cycle_adapter(")
        pc_end = ce_src.index("def _on_device_connected_fallback(", pc_start)
        pc_body = ce_src[pc_start:pc_end]
        self.assertIn('"systemctl", "restart", "bluetooth.service"', pc_body)
        self.assertNotIn('dbus.Boolean(False)', pc_body)
        # 3. HFP SLC callback only wakes CarLife discovery when in carlife mode
        self.assertIn('if self._bt_reconnect_mode == "carlife" and self._on_hfp_connected is not None:', ce_src)

    def test_v1028_dbus_exit_guard_hci_uart_recovery_iap2_watchdog_and_opt1_opt3(self) -> None:
        import io
        import subprocess
        from unittest import mock

        from relay.carplay_engine import BluetoothIAP2Server, CarPlayEngineConfig
        from relay.config import ClusterConfig
        from relay.launcher_ui import ClusterLauncherUI
        from relay.ota_manager import DEFAULT_VERSION
        from relay.state_store import StateStore
        from relay.video_pipeline import RkMppVideoPipeline

        self.assertTrue(DEFAULT_VERSION.startswith("1.0."))
        ce_src = (Path(__file__).resolve().parent.parent / "relay" / "carplay_engine.py").read_text(encoding="utf-8")

        # 1. Every dbus.SystemBus(private=True) site disables libdbus exit_on_disconnect
        self.assertEqual(ce_src.count("dbus.SystemBus(private=True"), 3)
        self.assertGreaterEqual(ce_src.count("_disable_exit_on_disconnect("), 4)

        class _FakeBus:
            def __init__(self) -> None:
                self.exit_on_disconnect = True

            def set_exit_on_disconnect(self, flag: bool) -> None:
                self.exit_on_disconnect = flag

        fb = _FakeBus()
        BluetoothIAP2Server._disable_exit_on_disconnect(fb)
        self.assertFalse(fb.exit_on_disconnect)

        # 2. _is_hci_healthy catches hciconfig -a exit 1, TimeoutExpired, DOWN, and 00:00:00:00:00:00
        srv = BluetoothIAP2Server(
            config=CarPlayEngineConfig(bluetooth_adapter="hci0"),
            identity=mock.Mock(),
            device_id="B0:06:EC:2E:C5:1E",
            is_rtsp_connected=lambda: False,
        )
        with mock.patch("relay.carplay_engine.sys.platform", "linux"):
            ok_out = "hci0:\tType: Primary  Bus: UART\n\tBD Address: B0:06:EC:2E:C5:1E  ACL MTU: 1021:9\n\tUP RUNNING PSCAN ISCAN\n"
            with mock.patch("relay.carplay_engine.subprocess.run", return_value=mock.Mock(returncode=0, stdout=ok_out)):
                self.assertTrue(srv._is_hci_healthy())
            with mock.patch("relay.carplay_engine.subprocess.run", return_value=mock.Mock(returncode=1, stdout="")):
                self.assertFalse(srv._is_hci_healthy())
            bad_mac = "hci0:\tBD Address: 00:00:00:00:00:00\n\tUP RUNNING\n"
            with mock.patch("relay.carplay_engine.subprocess.run", return_value=mock.Mock(returncode=0, stdout=bad_mac)):
                self.assertFalse(srv._is_hci_healthy())
            with mock.patch(
                "relay.carplay_engine.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["hciconfig", "hci0", "-a"], 2.5),
            ):
                self.assertFalse(srv._is_hci_healthy())

            # 3. _power_cycle_adapter restarts siqi-bt-hci.service + bluetooth.service when hci0 is dead
            calls: list[list[str]] = []

            def _rec_run(cmd: list[str], **_kw: Any) -> Any:
                calls.append(list(cmd))
                return mock.Mock(returncode=0, stdout=ok_out)

            srv._last_bt_restart_s = None
            with mock.patch.object(srv, "_is_hci_healthy", return_value=False), mock.patch.object(
                srv, "_wait_hci_mac_ready", return_value=True
            ), mock.patch("relay.carplay_engine.subprocess.run", side_effect=_rec_run):
                srv._power_cycle_adapter(None)
            self.assertIn(["systemctl", "restart", "siqi-bt-hci.service"], calls)
            self.assertIn(["systemctl", "restart", "bluetooth.service"], calls)
            self.assertLess(
                calls.index(["systemctl", "restart", "siqi-bt-hci.service"]),
                calls.index(["systemctl", "restart", "bluetooth.service"]),
            )

        # 4. iAP2 handshake stall watchdog + 256B RFCOMM pacing + HFP cancel + Opt #1 timings
        self.assertIn("Bluetooth iAP2 handshake %s stalled %.1fs", ce_src)
        self.assertIn("chunk_limit = 256 if total > 256 else total", ce_src)
        self.assertIn("self._cancel_hfp_device(device_path)", ce_src)
        self.assertIn("for _ in range(2):", ce_src)
        self.assertIn("def is_bt_free_for_ble_scan(self) -> bool:", ce_src)
        self.assertIn('15.0 if d["connected"] else 22.0', ce_src)

        # 5. Opt #3a: Launcher prewarm_all_cache matches _render_state_key (idle + connected CarPlay/CarLife)
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            ui = ClusterLauncherUI(store, ClusterConfig())
            with mock.patch("relay.launcher_ui.shutil.which", return_value="/usr/bin/ffmpeg"), mock.patch.object(
                ui, "_encode_rgb_to_idr", return_value=b"\x00\x00\x00\x01\x65FAKEIDR"
            ):
                ui.prewarm_all_cache()

            # Idle Home cursors 0/1/2 hit cache
            for idx in range(3):
                ui._page = "home"
                ui._home_cursor = idx
                ui._connected_channel = None
                self.assertIsNotNone(ui.get_cached_idr(), f"Idle home cursor {idx} missed prewarm cache")
            # Connected CarPlay (cursor 0) and CarLife (cursor 1) return-to-Home frames hit cache!
            for ch, idx in (("carplay", 0), ("carlife", 1)):
                ui.set_connected_channel(ch)
                ui._page = "home"
                ui._home_cursor = idx
                self.assertIsNotNone(ui.get_cached_idr(), f"Connected home ({ch}) missed prewarm cache")
            # Guide pages & Settings rows also hit cache!
            for gp in ("guide_carplay", "guide_carlife"):
                ui._page = gp
                self.assertIsNotNone(ui.get_cached_idr(), f"Guide {gp} missed prewarm cache")
            ui._page = "settings"
            ui._settings_cursor = 0
            ui._confirm_forget = False
            ui._forget_done_notice = False
            self.assertIsNotNone(ui.get_cached_idr(), "Settings row 0 missed prewarm cache")

        # 6. Opt #3b: RkMppVideoPipeline suppresses stderr decoder errors while output_paused=True
        idr_calls: list[int] = []
        vp = RkMppVideoPipeline(
            ClusterConfig(),
            on_encoded_frame=lambda _b, _k: None,
            on_need_input_keyframe=lambda: idr_calls.append(1),
        )
        vp._running = True
        vp._cluster_active = True

        fake_proc_paused = mock.Mock()
        fake_proc_paused.stderr = io.BytesIO(b"[h264] corrupt decoded frame\n")
        fake_proc_paused.poll.return_value = 0
        vp._proc = fake_proc_paused
        vp._output_paused = True
        vp._read_stderr_loop(fake_proc_paused)
        self.assertEqual(idr_calls, [])
        self.assertEqual(vp._last_error, "")

        fake_proc_live = mock.Mock()
        fake_proc_live.stderr = io.BytesIO(b"[h264] corrupt decoded frame\n")
        fake_proc_live.poll.return_value = None
        vp._proc = fake_proc_live
        vp._output_paused = False
        vp._read_stderr_loop(fake_proc_live)
        self.assertEqual(len(idr_calls), 1)
        self.assertIn("corrupt decoded frame", vp._last_error)

    def test_v1029_iap2_time_sync_background_prewarm_fast_switch_and_clean_video(self) -> None:
        import struct
        from unittest import mock

        from relay.carplay_engine import (
            AccessoryMessages,
            CarPlayEngineConfig,
            IAP2Message,
            IAP2Parameter,
            IAP2Session,
            parse_iap2_device_time_update,
        )
        from relay.config import ClusterConfig
        from relay.launcher_ui import ClusterLauncherUI
        from relay.ota_manager import DEFAULT_VERSION
        from relay.state_store import StateStore
        from relay.video_pipeline import RkMppVideoPipeline

        self.assertTrue(DEFAULT_VERSION.startswith("1.0."))

        # 1a. AccessoryMessages.identification declares 0x4300 + 0x4E0B by default, and bare 0x4300 on fallback
        id_full = AccessoryMessages.identification("KOVE", "B0:06:EC:2E:C5:1E", include_time_update=True)
        rx_full = next(p.value for p in id_full.parameters if p.id == 7)
        self.assertEqual(rx_full, bytes([0x43, 0x00, 0x4E, 0x0B]))
        id_min = AccessoryMessages.identification("KOVE", "B0:06:EC:2E:C5:1E", include_time_update=False)
        rx_min = next(p.value for p in id_min.parameters if p.id == 7)
        self.assertEqual(rx_min, bytes([0x43, 0x00]))

        # 1b. parse_iap2_device_time_update parses epoch + timezone + DST accurately and rejects bogus epochs
        target_epoch = 1796550000  # Dec 2026
        params_cn = [
            IAP2Parameter(0, struct.pack(">Q", target_epoch)),
            IAP2Parameter(1, struct.pack(">h", 480)),
            IAP2Parameter(2, bytes([0])),
        ]
        parsed_cn = parse_iap2_device_time_update(params_cn)
        self.assertEqual(parsed_cn, (float(target_epoch), 480))

        params_us_dst = [
            IAP2Parameter(0, struct.pack(">Q", target_epoch * 1000)),
            IAP2Parameter(1, struct.pack(">h", -300)),
            IAP2Parameter(2, bytes([60])),
        ]
        parsed_us = parse_iap2_device_time_update(params_us_dst)
        self.assertEqual(parsed_us, (float(target_epoch), -240))

        self.assertIsNone(parse_iap2_device_time_update([IAP2Parameter(0, struct.pack(">Q", 12345))]))

        # 1c. IAP2Session handles 0x4E0B callback AND falls back cleanly on 0x1D03 rejection
        sent_pkts: list[bytes] = []
        time_events: list[tuple[float, Optional[int], str]] = []
        sess = IAP2Session(
            config=CarPlayEngineConfig(),
            identity=mock.Mock(),
            device_id="B0:06:EC:2E:C5:1E",
            send_bytes=sent_pkts.append,
            on_device_time_update=lambda ep, tz, src: time_events.append((ep, tz, src)),
        )
        sess._handle_message(IAP2Message(0x4E0B, params_cn))
        self.assertEqual(time_events, [(float(target_epoch), 480, "iap2_time")])

        sent_pkts.clear()
        sess._handle_message(IAP2Message(0x1D03, []))
        self.assertFalse(sess._closed)
        self.assertFalse(sess._include_time_update)
        self.assertEqual(len(sent_pkts), 1)
        self.assertNotIn(bytes([0x4E, 0x0B]), sent_pkts[0])
        sess._handle_message(IAP2Message(0x1D02, []))
        self.assertTrue(sess.identified)

        # 2. Opt #1: essential_only prewarm caches Connected Home (survives active_mode switch!) + Confirm Switch
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            store.update(active_mode="carplay")
            ui = ClusterLauncherUI(store, ClusterConfig())
            with mock.patch("relay.launcher_ui.shutil.which", return_value="/usr/bin/ffmpeg"), mock.patch.object(
                ui, "_encode_rgb_to_idr", return_value=b"\x00\x00\x00\x01\x65FAKEIDR"
            ):
                ui.prewarm_all_cache(pace_s=0.0, essential_only=True)

            # Switch active_mode to carlife (simulating dual-phone switch) -> connected Home MUST STILL HIT!
            store.update(active_mode="carlife")
            for ch, cur in (("carplay", 0), ("carplay", 1), ("carlife", 1), ("carlife", 0)):
                ui.set_connected_channel(ch)
                ui._page = "home"
                ui._home_cursor = cur
                self.assertIsNotNone(ui.get_cached_idr(), f"Connected home ({ch}, cur={cur}) missed cache")

            for sw_from, sw_target in (("carplay", "carlife"), ("carlife", "carplay")):
                ui._page = "confirm_switch"
                ui._switch_from = sw_from
                ui._switch_target = sw_target
                ui._switch_cursor = 0
                self.assertIsNotNone(ui.get_cached_idr(), f"Confirm switch {sw_from}->{sw_target} missed cache")

        main_src = (Path(__file__).resolve().parent.parent / "relay" / "main.py").read_text(encoding="utf-8")
        self.assertIn("pace_s=0.35", main_src)
        self.assertIn("essential_only=True", main_src)

        # 3. Opt #2: VideoPipeline protects real >=512B IDR from tiny placeholder & requests IDR on small seed
        idr_reqs: list[int] = []
        vp = RkMppVideoPipeline(
            ClusterConfig(),
            on_encoded_frame=lambda _b, _k: None,
            on_need_input_keyframe=lambda: idr_reqs.append(1),
        )
        sps = b"\x00\x00\x00\x01\x67\x42\x00\x1f"
        pps = b"\x00\x00\x00\x01\x68\xce\x3c\x80"
        tiny_idr = b"\x00\x00\x00\x01\x65" + (b"\x11" * 160)
        full_idr = b"\x00\x00\x00\x01\x65" + (b"\x22" * 2048)

        vp._sniff_and_cache_incoming(sps + pps + tiny_idr)
        self.assertEqual(len(vp._cached_in_idr), len(tiny_idr))
        vp._running = True
        vp._cluster_active = False
        vp.set_cluster_active(True)
        self.assertEqual(len(idr_reqs), 1, "Small <512B startup IDR should immediately request real phone IDR")

        vp._sniff_and_cache_incoming(full_idr)
        self.assertEqual(len(vp._cached_in_idr), len(full_idr))
        vp._sniff_and_cache_incoming(tiny_idr)
        self.assertEqual(len(vp._cached_in_idr), len(full_idr), "Tiny IDR must not overwrite full >=512B IDR")

        # 4. Opt #3 & #4 source guards: fast disconnect on NotConnected/Disconnected & ValueError closed-pipe guard
        ce_src = (Path(__file__).resolve().parent.parent / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        self.assertIn('"notconnected", "disconnected", "doesnotexist", "no matching connection"', ce_src)
        vp_src = (Path(__file__).resolve().parent.parent / "relay" / "video_pipeline.py").read_text(encoding="utf-8")
        self.assertIn("if proc.stdin is None or proc.stdin.closed:", vp_src)
        self.assertIn("except (OSError, ValueError) as exc:", vp_src)

    def test_v1030_carplay_carlife_zombie_session_guard_and_auto_reconnect(self) -> None:
        import socket
        import threading
        from unittest import mock

        from relay.carlife_receiver import CarLifeReceiver
        from relay.carplay_engine import (
            AirPlayCarPlayServer,
            CarPlayEngineConfig,
            CarPlayMediaSession,
            _RTSPClientState,
            _tune_tcp_keepalive,
        )
        from relay.config import ClusterConfig
        from relay.launcher_ui import ClusterLauncherUI
        from relay.ota_manager import DEFAULT_VERSION
        from relay.state_store import StateStore

        self.assertTrue(DEFAULT_VERSION.startswith("1.0."))

        # 1. _tune_tcp_keepalive enables SO_KEEPALIVE on real sockets (both CarPlay & CarLife)
        sock_a = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock_b = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            _tune_tcp_keepalive(sock_a)
            self.assertNotEqual(sock_a.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 0)
            CarLifeReceiver._tune_tcp_keepalive(sock_b)
            self.assertNotEqual(sock_b.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), 0)
        finally:
            sock_a.close()
            sock_b.close()

        # 2. When CarPlay encrypted event channel closes/RSTs, on_event_closed immediately aborts
        #    the parent RTSP + video session (never leaving event_connected=False + video_connected=True!)
        ev_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ev_srv.bind(("127.0.0.1", 0))
        ev_srv.listen(1)
        ev_port = ev_srv.getsockname()[1]

        vid_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        vid_srv.bind(("127.0.0.1", 0))
        vid_srv.listen(1)
        vid_port = vid_srv.getsockname()[1]

        rtsp_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        rtsp_srv.bind(("127.0.0.1", 0))
        rtsp_srv.listen(1)
        rtsp_port = rtsp_srv.getsockname()[1]

        aborted = threading.Event()
        video_states: list[bool] = []
        srv = AirPlayCarPlayServer(
            config=CarPlayEngineConfig(bind_host="127.0.0.1", rtsp_port=0),
            identity=mock.Mock(),
            credentials=mock.Mock(),
            device_id="B0:06:EC:2E:C5:1E",
            oem_icon_png=None,
            on_video_h264=lambda _u: None,
            on_video_state=video_states.append,
        )
        rtsp_cli = socket.create_connection(("127.0.0.1", rtsp_port), timeout=2.0)
        rtsp_peer, _ = rtsp_srv.accept()
        ev_cli = socket.create_connection(("127.0.0.1", ev_port), timeout=2.0)
        ev_peer, _ = ev_srv.accept()
        vid_cli = socket.create_connection(("127.0.0.1", vid_port), timeout=2.0)
        vid_peer, _ = vid_srv.accept()
        try:
            sid = id(rtsp_peer)

            def _on_ev_lost() -> None:
                srv._abort_session(sid)
                aborted.set()

            media = CarPlayMediaSession(
                bind_host="127.0.0.1",
                secret=b"\x01" * 32,
                peer_ip="127.0.0.1",
                on_video_h264=lambda _u: None,
                on_video_state=video_states.append,
                on_event_closed=_on_ev_lost,
            )
            media._event_sock = ev_peer
            media._event_cipher = mock.Mock()
            media._video_sock = vid_peer
            st = _RTSPClientState(
                sock=rtsp_peer,
                peer_ip="127.0.0.1",
                setup=mock.Mock(),
                verify=mock.Mock(),
                recording=True,
                media=media,
            )
            srv._sessions[sid] = st
            self.assertTrue(srv.is_control_connected())
            self.assertTrue(srv.is_video_connected())

            t_ev = threading.Thread(target=media._event_read_loop, args=(ev_peer,), daemon=True)
            t_ev.start()
            # Simulate abrupt peer close/RST on event channel
            ev_cli.close()
            self.assertTrue(aborted.wait(timeout=2.0), "Event channel drop must abort parent RTSP/video session")
            t_ev.join(timeout=1.0)
            self.assertFalse(srv.is_control_connected())
            self.assertFalse(srv.is_video_connected())
            self.assertIn(False, video_states)

            # 3. RTSP RECORD heartbeat timeout closes silent zombie RTSP session cleanly
            rtsp_cli2 = socket.create_connection(("127.0.0.1", rtsp_port), timeout=2.0)
            rtsp_peer2, _ = rtsp_srv.accept()
            srv._running = True
            srv._rtsp_heartbeat_timeout_s = 0.25
            sid2 = id(rtsp_peer2)
            st2 = _RTSPClientState(
                sock=rtsp_peer2,
                peer_ip="127.0.0.1",
                setup=mock.Mock(),
                verify=mock.Mock(),
                recording=True,
                media=None,
            )
            srv._sessions[sid2] = st2
            t_loop = threading.Thread(target=srv._client_loop, args=(sid2, st2), daemon=True)
            t_loop.start()
            t_loop.join(timeout=2.0)
            self.assertFalse(t_loop.is_alive(), "Silent recording RTSP zombie must exit on heartbeat timeout")
            self.assertFalse(srv.is_control_connected())
            rtsp_cli2.close()
        finally:
            for s in (rtsp_cli, rtsp_peer, ev_cli, ev_peer, vid_cli, vid_peer, ev_srv, vid_srv, rtsp_srv):
                try:
                    s.close()
                except OSError:
                    pass

        # 4. Connected Home cursor=2 (Settings) also prewarmed in essential_only mode, & auto-reconnect wired
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            ui = ClusterLauncherUI(store, ClusterConfig())
            with mock.patch("relay.launcher_ui.shutil.which", return_value="/usr/bin/ffmpeg"), mock.patch.object(
                ui, "_encode_rgb_to_idr", return_value=b"\x00\x00\x00\x01\x65FAKEIDR"
            ):
                ui.prewarm_all_cache(pace_s=0.0, essential_only=True)
            for ch in ("carplay", "carlife"):
                ui.set_connected_channel(ch)
                ui._page = "home"
                ui._home_cursor = 2
                self.assertIsNotNone(ui.get_cached_idr(), f"Connected home ({ch}, cur=2) missed prewarm cache")

        main_src = (Path(__file__).resolve().parent.parent / "relay" / "main.py").read_text(encoding="utf-8")
        self.assertIn("CarPlay disconnected unexpectedly -> waking Bluetooth auto-reconnect", main_src)

    def test_v1031_route_guidance_tunnel_and_cluster_navi(self) -> None:
        import json
        import urllib.request
        from relay.carplay_engine import (
            AccessoryMessages,
            CarPlayMediaSession,
            HAS_CRYPTOGRAPHY,
            IAP2Message,
            IAP2Packet,
            IAP2Parameter,
            IAP2TunnelSession,
        )
        from relay.config import CarPlayEngineConfig, ClusterConfig, WebPortalConfig
        from relay.kove_cluster import KoveClusterServer, KoveProtocol
        from relay.ota_manager import DEFAULT_VERSION
        from relay.route_guidance import (
            DataStreamChaChaDecryptor,
            RouteGuidanceSnapshot,
            RouteGuidanceState,
            parse_ap_transport_packages,
        )
        from relay.state_store import StateStore
        from relay.web_portal import WebPortalServer

        from relay.carplay_engine import BluetoothIAP2Server

        self.assertTrue(DEFAULT_VERSION.startswith("1.0.31"))
        self.assertTrue(
            BluetoothIAP2Server._is_already_connected_error(
                "org.bluez.Error.Failed: br-connection-already-connected"
            )
        )
        self.assertTrue(BluetoothIAP2Server._is_already_connected_error("org.bluez.Error.AlreadyConnected"))
        self.assertTrue(BluetoothIAP2Server._is_already_connected_error("Device already connected"))
        self.assertFalse(BluetoothIAP2Server._is_already_connected_error("Host is down"))
        ce_src = (Path(__file__).resolve().parent.parent / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        self.assertIn("ConnectProfile(HFP_AG_UUID, timeout=10.0)", ce_src)
        self.assertIn("ConnectProfile(IAP2_IPHONE_UUID, timeout=28.0)", ce_src)
        self.assertIn("hfp_skip_next", ce_src)
        self.assertIn("prev_connected", ce_src)

        # 1. RouteGuidanceState: 0x5202 maneuver + 0x5201 active + 0x5204 count + grace window + NoRouteSet clear
        fake_now = [100.0]
        rg = RouteGuidanceState(monotonic_fn=lambda: fake_now[0], stale_route_s=30.0, empty_list_hide_s=3.0)
        p5202 = b"".join(
            [
                IAP2Parameter(1, struct.pack(">H", 0)).encoded(),
                IAP2Parameter(3, bytes([1])).encoded(),  # Apple TurnLeft -> SiQi 2
                IAP2Parameter(4, b"Zhongshan Rd\x00").encoded(),
                IAP2Parameter(8, bytes([0])).encoded(),
            ]
        )
        self.assertIsNone(rg.accept_message(0x5202, p5202))
        p5201 = b"".join(
            [
                IAP2Parameter(1, bytes([1])).encoded(),  # active
                IAP2Parameter(3, b"Current St\x00").encoded(),
                IAP2Parameter(6, struct.pack(">Q", 420)).encoded(),
                IAP2Parameter(7, struct.pack(">I", 2500)).encoded(),
                IAP2Parameter(10, struct.pack(">I", 180)).encoded(),
                IAP2Parameter(13, struct.pack(">H", 0)).encoded(),
                IAP2Parameter(14, b"AutoNavi\x00").encoded(),
            ]
        )
        snap = rg.accept_message(0x5201, p5201)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertTrue(snap.active)
        self.assertEqual(snap.turn_icon, 2)
        self.assertEqual(snap.turn_dist_m, 180)
        self.assertEqual(snap.total_dist_m, 2500)
        self.assertEqual(snap.remain_time_s, 420)
        self.assertEqual(snap.next_road, "Zhongshan Rd")
        self.assertEqual(snap.source_name, "AutoNavi")

        # 0x5204 increments count cleanly without error
        self.assertIsNone(rg.accept_message(0x5204, b""))
        self.assertEqual(rg.get_diagnostics()["count_5204"], 1)

        # Transient empty maneuver list holds last maneuver within 3s grace window
        p5201_empty = b"".join(
            [
                IAP2Parameter(1, bytes([1])).encoded(),
                IAP2Parameter(13, b"").encoded(),
            ]
        )
        self.assertIsNone(rg.accept_message(0x5201, p5201_empty))
        self.assertTrue(rg.snapshot().active)
        fake_now[0] += 3.5
        self.assertFalse(rg.snapshot().active)

        # Restore active, then test NoRouteSet (state=0) clears route
        self.assertTrue(rg.accept_message(0x5201, p5201).active)
        cleared_snap = rg.accept_message(0x5201, IAP2Parameter(1, bytes([0])).encoded())
        self.assertIsNotNone(cleared_snap)
        assert cleared_snap is not None
        self.assertFalse(cleared_snap.active)

        # 2. APTransportPackage parser (valid comm, non-comm skip, partial chunk, oversized error)
        def make_pkg(msg_type: int, body: bytes) -> bytes:
            hdr = bytearray(32)
            struct.pack_into(">I", hdr, 0, 32 + len(body))
            struct.pack_into(">I", hdr, 16, msg_type)
            return bytes(hdr) + body

        stream_buf = bytearray()
        wire = make_pkg(0x68656C6F, b"ignored") + make_pkg(0x636F6D6D, b"ABCDE")
        stream_buf.extend(wire[:40])
        self.assertEqual(parse_ap_transport_packages(stream_buf), [])
        stream_buf.extend(wire[40:])
        self.assertEqual(parse_ap_transport_packages(stream_buf), [b"ABCDE"])
        self.assertEqual(len(stream_buf), 0)
        with self.assertRaises(ValueError):
            parse_ap_transport_packages(bytearray(struct.pack(">I", 12) + b"\x00" * 28))

        # 3. IAP2TunnelSession handshake + 0x1D03 retry + MFi auth + 0x5200 exact payload + 0x5201/0x5202 -> KoveClusterServer 17818
        sent_wires: list[bytes] = []

        class FakeIdentity:
            certificate_chain = b"CERT-CHAIN"

            def sign(self, challenge: bytes) -> bytes:
                return b"SIG:" + challenge[:4]

        snapshots: list[RouteGuidanceSnapshot] = []
        srv = KoveClusterServer(ClusterConfig(bind_host="127.0.0.1", control_port=0, heartbeat_port=0, video_port=0))
        srv.start()
        cli = socket.create_connection(("127.0.0.1", srv.control_port), timeout=2.0)
        try:
            def recv_until_contains(marker: bytes, timeout_s: float = 1.5) -> bytes:
                deadline = time.monotonic() + timeout_s
                buf = bytearray()
                cli.settimeout(0.2)
                while time.monotonic() < deadline:
                    try:
                        chunk = cli.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if marker in buf:
                        return bytes(buf)
                return bytes(buf)

            # Drain initial 17818 handshake + first standby keepalive from KoveClusterServer
            initial = recv_until_contains(b"Apple CarPlay")
            self.assertIn(b"\x03\x01", initial)

            tsess = IAP2TunnelSession(
                config=CarPlayEngineConfig(),
                identity=FakeIdentity(),  # type: ignore[arg-type]
                device_id="B0:06:EC:2E:C5:1E",
                send_bytes=sent_wires.append,
                on_route_guidance=lambda s: (
                    snapshots.append(s),
                    srv.update_navi_info(
                        turn_icon=s.turn_icon,
                        next_road=s.next_road or s.maneuver_desc,
                        turn_dist=s.turn_dist_m,
                        total_dist=s.total_dist_m,
                        remain_time=s.remain_time_s,
                        active=s.active,
                        source=s.source_name or "CarPlay",
                        push_now=True,
                    ),
                ),
            )
            tsess.start_handshake()
            self.assertEqual(sent_wires[0], IAP2Packet.PRESENCE)
            self.assertTrue(sent_wires[1].startswith(b"\xff\x5a"))

            # Phone SYN+ACK (session 10, maxAcks=0 zero-ack)
            syn_ack = IAP2Packet(
                control=0xC0,
                sequence=1,
                acknowledgement=tsess.sequence,
                session=0,
                payload=IAP2TunnelSession.TUNNEL_SYN_PAYLOAD,
            )
            tsess.feed(syn_ack.encoded())
            self.assertTrue(tsess.linked)
            sent_before_dup = len(sent_wires)
            # Duplicate SYN+ACK must trigger immediate re-ACK
            tsess.feed(syn_ack.encoded())
            self.assertEqual(len(sent_wires), sent_before_dup + 1)

            def feed_msg(seq: int, msg: IAP2Message) -> None:
                pkt = IAP2Packet(control=0x40, sequence=seq, acknowledgement=tsess.sequence, session=10, payload=msg.encoded())
                tsess.feed(pkt.encoded())

            # Identification request -> test 0x1D03 auto-retry omitting 0x4E0B
            feed_msg(2, IAP2Message(0x1D00))
            feed_msg(3, IAP2Message(0x1D03, [IAP2Parameter(7, struct.pack(">H", 0x4E0B))]))
            feed_msg(4, IAP2Message(0x1D02))
            self.assertTrue(tsess.identified)
            self.assertFalse(tsess.subscribed)  # still waiting for MFi 0xAA05

            # MFi challenge + response -> 0xAA05 triggers 0x5200 subscription
            feed_msg(5, IAP2Message(0xAA00))
            feed_msg(6, IAP2Message(0xAA02, [IAP2Parameter(0, b"\x01\x02\x03\x04" * 8)]))
            before_sub_idx = len(sent_wires)
            feed_msg(7, IAP2Message(0xAA05))
            self.assertTrue(tsess.authenticated)
            self.assertTrue(tsess.subscribed)
            # Exact StartRouteGuidanceUpdates payload (00060000002a0004000100040002)
            sub_pkt = sent_wires[before_sub_idx]
            sub_msg = IAP2Message.parse(sub_pkt[9:-1])
            self.assertEqual(sub_msg.id, 0x5200)
            self.assertEqual(b"".join(p.encoded() for p in sub_msg.parameters), bytes.fromhex("00060000002a0004000100040002"))

            # Receive maneuver + route update -> pushes live 0x03 0x01 binary packet over TCP 17818!
            feed_msg(
                8,
                IAP2Message(
                    0x5202,
                    [
                        IAP2Parameter(1, struct.pack(">H", 0)),
                        IAP2Parameter(3, bytes([2])),  # Apple TurnRight -> SiQi 3
                        IAP2Parameter(4, b"Kove Ave\x00"),
                    ],
                ),
            )
            feed_msg(
                9,
                IAP2Message(
                    0x5201,
                    [
                        IAP2Parameter(1, bytes([1])),
                        IAP2Parameter(6, struct.pack(">Q", 321)),
                        IAP2Parameter(7, struct.pack(">I", 4560)),
                        IAP2Parameter(10, struct.pack(">I", 150)),
                        IAP2Parameter(13, struct.pack(">H", 0)),
                        IAP2Parameter(14, b"Maps\x00"),
                    ],
                ),
            )
            self.assertTrue(snapshots and snapshots[-1].active)
            pkt_17818 = recv_until_contains(b"Kove Ave")
            idx = pkt_17818.find(b"Kove Ave")
            self.assertGreaterEqual(idx, 10)
            # Official Lt10.x layout: [0..1]=03 01, [2..5]=268, [6..9]=icon, [10..265]=next_road, [266..269]=turn_dist, [270..273]=total_dist
            pkt_start = pkt_17818.rfind(b"\x03\x01\x00\x00\x01\x0c", 0, idx)
            self.assertNotEqual(pkt_start, -1)
            # Ensure full 274-byte packet arrived
            while len(pkt_17818) < pkt_start + 274:
                pkt_17818 += cli.recv(4096)
            (icon_v,) = struct.unpack_from(">I", pkt_17818, pkt_start + 6)
            self.assertEqual(icon_v, 3)
            self.assertTrue(pkt_17818[pkt_start + 10 : pkt_start + 18].startswith(b"Kove Ave"))
            turn_d, total_d = struct.unpack_from(">II", pkt_17818, pkt_start + 266)
            self.assertEqual((turn_d, total_d), (150, 4560))

            # Web Portal /api/navi/test & /api/status integration
            with tempfile.TemporaryDirectory() as td:
                store = StateStore(Path(td) / "state.json")

                def on_test(payload: dict) -> dict:
                    act = str(payload.get("action", "push")).lower()
                    if act == "clear":
                        srv.clear_navi_info(push_now=True)
                        return {"ok": True, "cluster_navi": srv.get_navi_status()}
                    srv.update_navi_info(
                        turn_icon=int(payload.get("turn_icon", 2)),
                        next_road=str(payload.get("next_road", "测试路口")),
                        turn_dist=int(payload.get("turn_dist", 200)),
                        total_dist=3200,
                        remain_time=600,
                        active=True,
                        source="web_test",
                        push_now=True,
                    )
                    return {"ok": True, "cluster_navi": srv.get_navi_status()}

                portal = WebPortalServer(
                    WebPortalConfig(bind_host="127.0.0.1", port=0),
                    store,
                    get_runtime_status=lambda: {
                        "cluster_navi": srv.get_navi_status(),
                        "carplay_engine": {"route_guidance": tsess.get_status()},
                    },
                    on_navi_test=on_test,
                )
                portal.start()
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{portal.port}/api/navi/test",
                        data=json.dumps({"action": "push", "turn_icon": 5, "turn_dist": 88, "next_road": "天府大道"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=2.0) as resp:
                        res_json = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res_json["ok"])
                    self.assertEqual(res_json["cluster_navi"]["turn_icon"], 5)
                    self.assertEqual(res_json["cluster_navi"]["turn_dist"], 88)

                    test_pkt = recv_until_contains("天府大道".encode("utf-8"))
                    self.assertIn("天府大道".encode("utf-8"), test_pkt)

                    with urllib.request.urlopen(f"http://127.0.0.1:{portal.port}/api/status", timeout=2.0) as resp:
                        st_json = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(st_json["runtime"]["cluster_navi"]["source"], "web_test")
                    self.assertTrue(st_json["runtime"]["carplay_engine"]["route_guidance"]["subscribed"])
                finally:
                    portal.stop()
        finally:
            cli.close()
            srv.stop()

        # 4. DataStreamChaChaDecryptor & enabledFeatures verification when cryptography is installed
        if HAS_CRYPTOGRAPHY:
            from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

            key = b"\x22" * 32
            dec = DataStreamChaChaDecryptor(key)
            plain_msg = b"hello-iap-tunnel"
            aad = struct.pack("<H", len(plain_msg))
            sealed = ChaCha20Poly1305(key).encrypt(b"\x00" * 12, plain_msg, aad)
            self.assertEqual(dec.receive(aad + sealed), plain_msg)

            media = CarPlayMediaSession(
                bind_host="127.0.0.1",
                secret=b"\x33" * 32,
                peer_ip="127.0.0.1",
                on_video_h264=lambda _u: None,
                config=CarPlayEngineConfig(),
                identity=FakeIdentity(),  # type: ignore[arg-type]
                device_id="B0:06:EC:2E:C5:1E",
            )
            try:
                init_reply = plistlib.loads(media.setup(plistlib.dumps({"timingPort": 0}, fmt=plistlib.FMT_BINARY)))
                self.assertIn("iAPChannel", init_reply["enabledFeatures"])
                self.assertIn("viewAreas", init_reply["enabledFeatures"])
                ds_reply = plistlib.loads(
                    media.setup(
                        plistlib.dumps(
                            {
                                "streams": [
                                    {
                                        "type": 130,
                                        "clientTypeUUID": "E9459FD0-BCAD-4C45-820F-1E72447EF2F2",
                                        "seed": -123456789,
                                        "streamConnectionID": 77,
                                    }
                                ]
                            },
                            fmt=plistlib.FMT_BINARY,
                        )
                    )
                )
                self.assertEqual(ds_reply["streams"][0]["type"], 130)
                self.assertEqual(ds_reply["streams"][0]["streamID"], 1)
                self.assertGreater(ds_reply["streams"][0]["dataPort"], 0)
            finally:
                media.stop()

    def test_v1031_beta3_cluster_ble_navi_and_hfp_skip(self) -> None:
        from relay.ota_manager import DEFAULT_VERSION

        self.assertTrue(DEFAULT_VERSION.startswith("1.0.31"))
        from relay.cluster_ble_navi import (
            JsonStreamAssembler,
            KoveBleNaviClient,
            THINKERRIDE_BLE_SERVICE_UUID,
            build_ble_end_navi_payload,
            build_ble_handshake_payloads,
            encode_bytecat_packets,
            format_ble_navi_payload,
            is_cluster_ble_device,
            parse_thinkerride_version_kv,
        )

        # 1. ByteCat fixed 104-byte wire framing + checksum + multi-chunk seq increment
        short_obj = {"msg_id": 13}
        pkts_short, next_seq = encode_bytecat_packets(short_obj, seq_start=7)
        self.assertEqual(len(pkts_short), 1)
        self.assertEqual(next_seq, 8)
        pkt = pkts_short[0]
        self.assertEqual(len(pkt), 104)
        self.assertEqual(pkt[0], 0xFE)
        self.assertEqual(struct.unpack_from(">H", pkt, 1)[0], 7)
        raw_short = json.dumps(short_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        s8 = sum(raw_short) & 0xFF
        expected_tail = bytes((((s8 & 0xF0) >> 4) | 0x80, (s8 & 0x0F) | 0x80, 0x00, 0xFF))
        self.assertEqual(pkt[3 : 3 + len(raw_short)], raw_short)
        self.assertEqual(pkt[3 + len(raw_short) : 3 + len(raw_short) + 4], expected_tail)
        self.assertTrue(all(b == 0 for b in pkt[3 + len(raw_short) + 4 :]))

        long_obj = format_ble_navi_payload(
            turn_icon=4,
            next_road="天府大道南段高架主路出口" * 3,
            current_road="剑南大道",
            turn_dist_m=1280,
            total_dist_m=5460,
            remain_time_s=620,
            proto="new",
            now_epoch_s=1_700_000_000,
        )
        pkts_long, next_seq2 = encode_bytecat_packets(long_obj, seq_start=0xFFFE)
        self.assertGreaterEqual(len(pkts_long), 2)
        self.assertEqual(struct.unpack_from(">H", pkts_long[0], 1)[0], 0xFFFE)
        self.assertEqual(struct.unpack_from(">H", pkts_long[1], 1)[0], 0xFFFF)
        self.assertEqual(next_seq2, (0xFFFE + len(pkts_long)) & 0xFFFF)
        self.assertTrue(all(len(p) == 104 and p[0] == 0xFE for p in pkts_long))

        # Verify >100 byte boundary reassembles identically before checksum/null/0xFF
        reassembled = bytearray()
        for p in pkts_long:
            end_ff = p.rfind(b"\xff")
            self.assertGreater(end_ff, 3)
            reassembled.extend(p[3:end_ff])
        raw_long = json.dumps(long_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        s8_long = sum(raw_long) & 0xFF
        self.assertEqual(
            bytes(reassembled),
            raw_long + bytes((((s8_long & 0xF0) >> 4) | 0x80, (s8_long & 0x0F) | 0x80, 0x00)),
        )

        # 2. JsonStreamAssembler fragmented + concatenated + noisy stream
        asm = JsonStreamAssembler()
        self.assertEqual(asm.feed(b'\x82\x00{"msg_id":13,'), [])
        msgs = asm.feed(b'"version":"UC=1_CV=2.0"}{"msg_id":27,"act":"send_pairresult","result":1}')
        self.assertEqual(len(msgs), 2)
        self.assertEqual(json.loads(msgs[0])["msg_id"], 13)
        self.assertEqual(json.loads(msgs[1])["result"], 1)

        # 3. Version KV parser & new vs old navi payload formatting + end navi
        kv = parse_thinkerride_version_kv("UC=KOVE450_VE=1.2_MO=450RR_CV=3.1")
        self.assertEqual(kv["CV"], "3.1")
        self.assertEqual(kv["MO"], "450RR")

        new_m = format_ble_navi_payload(2, "前方路口", "主路", 450, 950, 120, proto="new", now_epoch_s=1000)
        self.assertEqual(new_m["msg_id"], 27)
        self.assertEqual(new_m["func"], "NAVI")
        self.assertEqual(new_m["act"], 3)
        self.assertEqual(new_m["cur_retain_distance"], "450")
        self.assertEqual(new_m["cur_unittype"], 0)
        self.assertEqual(new_m["path_retain_distance"], "950")
        self.assertEqual(new_m["path_cur_unittype"], 0)
        self.assertEqual(new_m["cur_retain_time"], 120)
        self.assertEqual(new_m["remain_time"], 1120)

        new_km = format_ble_navi_payload(3, "高速出口", "绕城高速", 1290, 2345, 300, proto="new", now_epoch_s=2000)
        self.assertEqual(new_km["cur_retain_distance"], "1.2")  # floor to 0.1km matching c11.f
        self.assertEqual(new_km["cur_unittype"], 1)
        self.assertEqual(new_km["path_retain_distance"], "2.3")
        self.assertEqual(new_km["path_cur_unittype"], 1)

        old_p = format_ble_navi_payload(5, "春熙路", "总府路", 180, 1400, 95, proto="old")
        self.assertEqual(
            old_p,
            {
                "msg_id": 1,
                "icon": 5,
                "next_road": "春熙路",
                "cur_retain_distance": 180,
                "path_retain_distance": 1400,
                "remain_time": 95,
            },
        )
        self.assertEqual(build_ble_end_navi_payload(), {"msg_id": 15})
        init_msgs = build_ble_handshake_payloads("init")
        self.assertEqual([m["msg_id"] for m in init_msgs], [13, 27, 27])
        post_no_clk = build_ble_handshake_payloads("post_version", box_name="KOVE", clock_synced=False)
        self.assertEqual([m["msg_id"] for m in post_no_clk], [24, 26])
        post_clk = build_ble_handshake_payloads("post_version", box_name="KOVE", clock_synced=True)
        self.assertEqual([m["msg_id"] for m in post_clk], [11, 24, 26])

        # 4. Cluster BLE device isolation
        self.assertTrue(is_cluster_ble_device(alias="CQKY_450RR"))
        self.assertTrue(is_cluster_ble_device(uuids=[THINKERRIDE_BLE_SERVICE_UUID]))
        self.assertTrue(is_cluster_ble_device(address="aa:bb:cc:dd:ee:ff", saved_mac="AA:BB:CC:DD:EE:FF"))
        self.assertFalse(is_cluster_ble_device(alias="WYY的15 Pro", uuids=["0000111f-0000-1000-8000-00805f9b34fb"]))
        self.assertFalse(is_cluster_ble_device(alias="vivo X300", address="80:BF:21:01:15:18"))

        # 5. RelayState persistence for cluster_ble_* settings
        with tempfile.TemporaryDirectory() as td:
            st_store = StateStore(str(Path(td) / "state.json"))
            st = st_store.update(
                cluster_ble_navi_enabled=False,
                cluster_ble_mac="f4:c1:dc:db:46:02",
                cluster_ble_proto="old",
            )
            self.assertFalse(st.cluster_ble_navi_enabled)
            self.assertEqual(st.cluster_ble_mac, "F4:C1:DC:DB:46:02")
            self.assertEqual(st.cluster_ble_proto, "old")
            reloaded = StateStore(str(Path(td) / "state.json")).snapshot()
            self.assertFalse(reloaded.cluster_ble_navi_enabled)
            self.assertEqual(reloaded.cluster_ble_mac, "F4:C1:DC:DB:46:02")
            self.assertEqual(reloaded.cluster_ble_proto, "old")

        # 6. KoveBleNaviClient idle gate & Web Portal config/test endpoint
        ble_cli = KoveBleNaviClient(enabled=True, saved_mac="F4:C1:DC:DB:46:02", proto_mode="auto")
        ble_cli.start()
        try:
            self.assertFalse(
                ble_cli.update_navi(turn_icon=2, next_road="测试路口", turn_dist_m=150, source="CarPlay")
            )
            st_ble = ble_cli.get_status()
            self.assertFalse(st_ble["allowed"])
            self.assertFalse(st_ble["connected"])
            self.assertTrue(st_ble["navi_active"])
            ble_cli.set_allowed(True)
            ble_cli.release_sync(timeout_s=1.0)
            self.assertFalse(ble_cli.get_status()["allowed"])
            ble_cli.clear_navi()
            self.assertFalse(ble_cli.get_status()["navi_active"])
        finally:
            ble_cli.stop()

        # 7. Verify HFP-AG NoReply / InProgress branch adds hfp_skip_next so it alternates to iAP2
        cp_src = (PROJECT_ROOT / "relay" / "carplay_engine.py").read_text(encoding="utf-8")
        hfp_idx = cp_src.index('dev.ConnectProfile(HFP_AG_UUID, timeout=10.0)')
        iap2_idx = cp_src.index('dev.ConnectProfile(IAP2_IPHONE_UUID, timeout=28.0)', hfp_idx)
        hfp_block = cp_src[hfp_idx:iap2_idx]
        ip_branch_idx = hfp_block.index('elif self._is_in_progress_error(err_s):')
        else_branch_idx = hfp_block.index('else:', ip_branch_idx)
        self.assertIn('hfp_skip_next.add(path)', hfp_block[ip_branch_idx:else_branch_idx])

    def test_v1031_beta4_ble_hci_l2cap_att_and_mac_config(self) -> None:
        import inspect
        import struct
        from relay.cluster_ble_navi import (
            AF_BLUETOOTH,
            ATT_CID,
            BDADDR_LE_PUBLIC,
            BDADDR_LE_RANDOM,
            KoveBleNaviClient,
            THINKERRIDE_BLE_SERVICE_UUIDS,
            is_cluster_ble_device,
            is_thinkerride_service_uuid,
            pack_hci_le_meta_filter,
            pack_sockaddr_hci,
            pack_sockaddr_l2,
            parse_att_find_info_rsp,
            parse_att_read_by_group_rsp,
            parse_att_read_by_type_chars,
            parse_ble_ad_structures,
            parse_hci_le_adv_packet,
            sanitize_cluster_ble_mac,
            uuid_bytes_le_to_str,
        )
        from relay.main import SiQiZero3WDaemon
        from relay.ota_manager import DEFAULT_VERSION
        from relay.state_store import StateStore
        from relay.web_portal import _HTML_PAGE, WebPortalServer

        self.assertTrue(DEFAULT_VERSION.startswith("1.0.31"))

        # 1. MAC sanitizer & multi-UUID ThinkerRide matcher
        self.assertEqual(sanitize_cluster_ble_mac("f4:c1:dc:db:46:02"), "F4:C1:DC:DB:46:02")
        self.assertEqual(sanitize_cluster_ble_mac("f4-c1-dc-db-46-02"), "F4:C1:DC:DB:46:02")
        self.assertEqual(sanitize_cluster_ble_mac("f4c1dcdb4602"), "F4:C1:DC:DB:46:02")
        self.assertEqual(sanitize_cluster_ble_mac("not-a-mac"), "")
        self.assertGreaterEqual(len(THINKERRIDE_BLE_SERVICE_UUIDS), 8)
        for u in (
            "0000e0ff-3c17-d293-8e48-14fe2e4da212",
            "0000e0ff-3c17-d293-8e48-14fe2e4da213",
            "0000e0ff-3d17-d293-8e48-14fe2e4da212",
            "0000e0ff-3e17-d293-8e48-14fe2e4da212",
            "0000e0ff-4017-d293-8e48-14fe2e4da212",
            "0000e0ff-5817-d293-8e48-14fe2e4da212",
            "0000e0ff-5817-d293-8e48-14fe2e4da213",
            "0000d0ff-3c17-d293-8e48-14fe2e4da212",
        ):
            self.assertTrue(is_thinkerride_service_uuid(u), u)
            self.assertTrue(is_cluster_ble_device(uuids=[u]), u)
        self.assertFalse(is_thinkerride_service_uuid("00001800-0000-1000-8000-00805f9b34fb"))

        # 2. BLE AD parser (missing Flags + 16-bit & 128-bit UUIDs + Local Name + ManufacturerData)
        e0ff_bytes_le = bytes.fromhex("12a24d2efe14488e93d2173cffe00000")
        self.assertEqual(uuid_bytes_le_to_str(e0ff_bytes_le), "0000e0ff-3c17-d293-8e48-14fe2e4da212")
        self.assertEqual(uuid_bytes_le_to_str(b"\xe1\xff"), "0000ffe1-0000-1000-8000-00805f9b34fb")
        name_b = b"CQKY_db8a5bcd0"
        ad_no_flags = (
            bytes([1 + len(name_b), 0x09]) + name_b
            + bytes([1 + 16, 0x07]) + e0ff_bytes_le
            + bytes([1 + 2, 0x03]) + b"\xe0\xff"
            + bytes([1 + 4, 0xFF, 0x4C, 0x00, 0x01, 0x02])
        )
        parsed_ad = parse_ble_ad_structures(ad_no_flags)
        self.assertIsNone(parsed_ad["flags"])
        self.assertEqual(parsed_ad["name"], "CQKY_db8a5bcd0")
        self.assertIn("0000e0ff-3c17-d293-8e48-14fe2e4da212", parsed_ad["uuids"])
        self.assertIn("0000ffe0-0000-1000-8000-00805f9b34fb", parsed_ad["uuids"])
        self.assertEqual(parsed_ad["mfg_id"], 0x004C)

        # 3. Raw HCI LE Legacy (0x02) & Extended (0x0D) Advertising Report parser
        mac_le = bytes.fromhex("0246DBDCC1F4")  # F4:C1:DC:DB:46:02
        leg_body = bytes([0x02, 0x01, 0x00, 0x00]) + mac_le + bytes([len(ad_no_flags)]) + ad_no_flags + bytes([0xC4])  # -60 dBm
        leg_pkt = bytes([0x04, 0x3E, len(leg_body)]) + leg_body
        leg_reps = parse_hci_le_adv_packet(leg_pkt)
        self.assertEqual(len(leg_reps), 1)
        self.assertEqual(leg_reps[0]["address"], "F4:C1:DC:DB:46:02")
        self.assertEqual(leg_reps[0]["addr_type"], "public")
        self.assertEqual(leg_reps[0]["rssi"], -60)
        self.assertEqual(leg_reps[0]["name"], "CQKY_db8a5bcd0")
        self.assertIsNone(leg_reps[0]["flags"])

        # Extended adv report (subevent 0x0D, random addr_type=0x01)
        ext_entry = (
            struct.pack("<HB", 0x0013, 0x01)
            + mac_le
            + bytes([0x01, 0x00, 0xFF, 0x7F, 0xC9])  # phy/sid/txp/rssi=-55
            + struct.pack("<HB", 0, 0)
            + bytes(6)
            + bytes([len(ad_no_flags)])
            + ad_no_flags
        )
        ext_body = bytes([0x0D, 0x01]) + ext_entry
        ext_pkt = bytes([0x04, 0x3E, len(ext_body)]) + ext_body
        ext_reps = parse_hci_le_adv_packet(ext_pkt)
        self.assertEqual(len(ext_reps), 1)
        self.assertEqual(ext_reps[0]["address"], "F4:C1:DC:DB:46:02")
        self.assertEqual(ext_reps[0]["addr_type"], "random")
        self.assertEqual(ext_reps[0]["rssi"], -55)
        self.assertEqual(ext_reps[0]["name"], "CQKY_db8a5bcd0")
        self.assertEqual(parse_hci_le_adv_packet(b"\x04\x3e\x02\x02"), [])

        # 4. Linux socket structs & ATT PDU parsers
        sa_l2_pub = pack_sockaddr_l2("F4:C1:DC:DB:46:02", cid=ATT_CID, bdaddr_type=BDADDR_LE_PUBLIC)
        self.assertEqual(len(sa_l2_pub), 14)
        fam, psm, bd, cid, btype, pad = struct.unpack("<HH6sHBB", sa_l2_pub)
        self.assertEqual((fam, psm, bd, cid, btype, pad), (AF_BLUETOOTH, 0, mac_le, 4, 1, 0))
        sa_l2_rnd = pack_sockaddr_l2("F4:C1:DC:DB:46:02", cid=ATT_CID, bdaddr_type=BDADDR_LE_RANDOM)
        self.assertEqual(struct.unpack("<HH6sHBB", sa_l2_rnd)[4], 2)
        self.assertEqual(len(pack_sockaddr_hci(0)), 6)
        self.assertEqual(len(pack_hci_le_meta_filter()), 16)

        grp_pdu = bytes([0x11, 20]) + struct.pack("<HH", 0x0010, 0x0018) + e0ff_bytes_le
        self.assertEqual(
            parse_att_read_by_group_rsp(grp_pdu),
            [(0x0010, 0x0018, "0000e0ff-3c17-d293-8e48-14fe2e4da212")],
        )
        chr_pdu = (
            bytes([0x09, 7])
            + struct.pack("<HBH", 0x0011, 0x0C, 0x0012) + b"\xe1\xff"
            + struct.pack("<HBH", 0x0013, 0x10, 0x0014) + b"\xe2\xff"
        )
        self.assertEqual(
            parse_att_read_by_type_chars(chr_pdu),
            [
                (0x0011, 0x0C, 0x0012, "0000ffe1-0000-1000-8000-00805f9b34fb"),
                (0x0013, 0x10, 0x0014, "0000ffe2-0000-1000-8000-00805f9b34fb"),
            ],
        )
        info_pdu = bytes([0x05, 1]) + struct.pack("<H", 0x0015) + b"\x02\x29"
        self.assertEqual(
            parse_att_find_info_rsp(info_pdu),
            [(0x0015, "00002902-0000-1000-8000-00805f9b34fb")],
        )

        # 5. KoveBleNaviClient status fields + Web Portal UI + /api/logs + saved_mac config handler
        ble_cli = KoveBleNaviClient(enabled=True, saved_mac="f4-c1-dc-db-46-02")
        st_ble = ble_cli.get_status()
        for key in ("transport", "addr_type", "last_scan_count", "nearby_devices"):
            self.assertIn(key, st_ble)
        self.assertEqual(st_ble["saved_mac"], "F4:C1:DC:DB:46:02")

        for token in ("rgBleSavedMac", "rgBleNearby", "saveBleMac", "pickBleMac"):
            self.assertIn(token, _HTML_PAGE)
        wp_src = inspect.getsource(WebPortalServer)
        self.assertIn("btmgmt info", wp_src)

        class _FakeBle:
            def __init__(self) -> None:
                self.saved_mac = ""
                self.reconn = 0

            def set_config(self, **kw: object) -> None:
                if "saved_mac" in kw:
                    self.saved_mac = str(kw["saved_mac"])

            def set_allowed(self, _a: bool) -> None:
                pass

            def request_reconnect(self) -> None:
                self.reconn += 1

            def get_status(self) -> dict[str, object]:
                return {"saved_mac": self.saved_mac}

        class _FakeCp:
            def __init__(self) -> None:
                self.mac = ""

            def is_bt_idle_for_cluster_ble(self) -> bool:
                return True

            def set_cluster_ble_mac(self, m: str) -> None:
                self.mac = m

        class _FakeCarLife:
            def is_connected(self) -> bool:
                return False

        with tempfile.TemporaryDirectory() as td:
            d_obj = SiQiZero3WDaemon.__new__(SiQiZero3WDaemon)
            d_obj.state_store = StateStore(str(Path(td) / "state.json"))
            d_obj.carplay_engine = _FakeCp()
            d_obj.carlife = _FakeCarLife()
            d_obj.cluster_ble_navi = _FakeBle()

            res_ok = d_obj._handle_web_navi_test({"action": "config", "saved_mac": "f4-c1-dc-db-46-02"})
            self.assertTrue(res_ok["ok"])
            self.assertEqual(d_obj.state_store.snapshot().cluster_ble_mac, "F4:C1:DC:DB:46:02")
            self.assertEqual(d_obj.carplay_engine.mac, "F4:C1:DC:DB:46:02")
            self.assertEqual(d_obj.cluster_ble_navi.saved_mac, "F4:C1:DC:DB:46:02")
            self.assertEqual(d_obj.cluster_ble_navi.reconn, 1)

            res_clr = d_obj._handle_web_navi_test({"action": "config", "saved_mac": ""})
            self.assertTrue(res_clr["ok"])
            self.assertEqual(d_obj.state_store.snapshot().cluster_ble_mac, "")
            self.assertEqual(d_obj.cluster_ble_navi.reconn, 2)

            with self.assertRaises(ValueError):
                d_obj._handle_web_navi_test({"action": "config", "saved_mac": "bad-mac"})

    def test_v1031_beta5_fast_l2cap_and_bike_wifi_boot_heal(self) -> None:
        import errno
        import logging
        import threading
        from unittest import mock
        from relay.cluster_ble_navi import DirectL2capAttClient, KoveBleNaviClient
        from relay.main import SiQiZero3WDaemon
        from relay.ota_manager import DEFAULT_VERSION
        from relay.web_portal import _HTML_PAGE
        from relay.wifi_manager import BikeWifiManager

        self.assertTrue(DEFAULT_VERSION.startswith("1.0.31"))
        self.assertIn("建议切回「自动识别」", _HTML_PAGE)

        # 1. BLE NAVI post-version gate, compact RX log, and msg_id=10 heartbeat suppression
        ble = KoveBleNaviClient(enabled=True, saved_mac="F4:C1:DC:DB:46:02", proto_mode="auto")
        ble.update_navi(turn_icon=2, next_road="天府大道", turn_dist_m=300, source="CarPlay", force=True)
        # Held while _post_version_sent is False
        self.assertFalse(ble._should_transmit_navi_locked(time.monotonic()))

        sent_payloads: list[dict[str, object]] = []

        def _fake_send_active(**kw: object) -> tuple[bool, str, int]:
            sent_payloads.append(kw["payload_obj"])  # type: ignore[arg-type]
            return True, "command", 1

        ble._send_json_active = _fake_send_active  # type: ignore[method-assign]
        ble._handle_rx_json(
            pbus=None,
            l2cap_client=None,
            write_path=None,
            write_mode="command",
            raw_json='{\n  "msg_id": 13,\n  "version": "UC=2023_SV=3.0.7_CV=1_TUC=abc"\n}',
        )
        self.assertTrue(ble._post_version_sent)
        self.assertEqual(ble._detected_proto, "new")
        self.assertTrue(ble._should_transmit_navi_locked(time.monotonic()))
        self.assertEqual([p.get("msg_id") for p in sent_payloads], [24, 26])

        # Heartbeat msg_id=10: first at INFO (single-line), subsequent at DEBUG only
        ble_logger = logging.getLogger("siqi.cluster_ble")
        with self.assertLogs(ble_logger, level="DEBUG") as cm:
            hb_multiline = '{\n  "msg_id":\t10,\n  "item":\t4,\n  "tag":\t1\n}'
            ble._handle_rx_json(pbus=None, l2cap_client=None, write_path=None, write_mode="command", raw_json=hb_multiline)
            ble._handle_rx_json(pbus=None, l2cap_client=None, write_path=None, write_mode="command", raw_json=hb_multiline)
            ble._handle_rx_json(pbus=None, l2cap_client=None, write_path=None, write_mode="command", raw_json=hb_multiline)
        info_lines = [r for r in cm.output if r.startswith("INFO:")]
        debug_lines = [r for r in cm.output if r.startswith("DEBUG:")]
        self.assertEqual(len(info_lines), 1)
        self.assertIn("heartbeat active", info_lines[0])
        self.assertNotIn("\n", info_lines[0])
        self.assertEqual(len(debug_lines), 2)

        # 2. L2CAP ATT prefers 'random' first when unknown, retries once on ENOSYS, remembers addr_type
        self.assertTrue(KoveBleNaviClient._is_l2cap_unsupported_error(OSError(errno.EPROTONOSUPPORT, "unsupported")))
        self.assertFalse(KoveBleNaviClient._is_l2cap_unsupported_error(TimeoutError("timeout")))

        attempts: list[str] = []
        enosys_injected = {"done": False}

        class _FakeL2cap(DirectL2capAttClient):
            def connect(self, peer_mac: str, *, addr_type: str = "public", **kw: object) -> None:
                attempts.append(addr_type)
                if addr_type == "random" and not enosys_injected["done"]:
                    enosys_injected["done"] = True
                    raise OSError(errno.ENOSYS, "Function not implemented")
                self.peer_mac = peer_mac
                self.addr_type = addr_type

            def setup_thinkerride_gatt(self, **kw: object) -> dict[str, object]:
                self.write_mode = "command"
                self.mtu = 247
                return {"write_mode": "command", "mtu": 247}

            def close(self) -> None:
                pass

        ble2 = KoveBleNaviClient(enabled=True, saved_mac="F4:C1:DC:DB:46:02")
        ble2.set_allowed(True)
        ble2._get_local_adapter_mac = lambda _p: "B0:06:EC:2E:C5:1E"  # type: ignore[method-assign]
        with mock.patch("relay.cluster_ble_navi.DirectL2capAttClient", _FakeL2cap), mock.patch("relay.cluster_ble_navi.time.sleep"):
            cli_out, gatt_out = ble2._connect_via_l2cap_att(None, "F4:C1:DC:DB:46:02")
        self.assertEqual(attempts, ["random", "random"])
        self.assertEqual(cli_out.addr_type, "random")
        self.assertEqual(gatt_out["mtu"], 247)
        self.assertEqual(ble2._last_good_addr_type, "random")

        # 3. BikeWifiManager.heal_bike_link covers all 5 states
        with tempfile.TemporaryDirectory() as td:
            conf_path = Path(td) / "wpa_supplicant.conf"
            # 3a. No saved networks -> noop
            cmds_0: list[list[str]] = []
            wm0 = BikeWifiManager(
                interface="wlan_bike",
                wpa_conf_path=str(conf_path),
                run_cmd=lambda cmd, _t: (cmds_0.append(cmd) or (0, "")),
                sleep_fn=lambda _s: None,
            )
            res0 = wm0.heal_bike_link(reason="boot_wait")
            self.assertEqual(res0["action"], "noop_no_saved")
            self.assertEqual(cmds_0, [])

            # Write a saved cluster network
            conf_path.write_text(
                'ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev\nupdate_config=1\ncountry=CN\n\n'
                'network={\n    ssid="Kove450RR"\n    psk="12345678"\n    priority=1\n}\n',
                encoding="utf-8",
            )

            # 3b. Associated WITHOUT IPv4 (exact motou-box-logs 20.txt bug) -> dhclient -1 only
            dhcp_done = {"v": False}
            cmds_1: list[list[str]] = []

            def _run_no_ip(cmd: list[str], _t: float) -> tuple[int, str]:
                cmds_1.append(cmd)
                if cmd[:3] == ["wpa_cli", "-i", "wlan_bike"] and cmd[3] == "status":
                    ip_line = "\nip_address=192.168.10.2" if dhcp_done["v"] else ""
                    return 0, f"ssid=Kove450RR\nwpa_state=COMPLETED{ip_line}\n"
                if cmd == ["dhclient", "-1", "wlan_bike"]:
                    dhcp_done["v"] = True
                    return 0, ""
                return 0, ""

            wm1 = BikeWifiManager(interface="wlan_bike", wpa_conf_path=str(conf_path), run_cmd=_run_no_ip, sleep_fn=lambda _s: None)
            res1 = wm1.heal_bike_link(reason="boot_wait")
            self.assertEqual(res1["action"], "dhcp_only")
            self.assertEqual(res1["ip"], "192.168.10.2")
            self.assertIn(["dhclient", "-1", "wlan_bike"], cmds_1)
            self.assertNotIn(["wpa_cli", "-i", "wlan_bike", "reassociate"], cmds_1)

            # 3c. Disconnected -> enable_network all + scan + reassociate + dhclient -1
            st_c = {"assoc": False, "ip": False}
            cmds_2: list[list[str]] = []

            def _run_disc(cmd: list[str], _t: float) -> tuple[int, str]:
                cmds_2.append(cmd)
                if cmd == ["wpa_cli", "-i", "wlan_bike", "reassociate"]:
                    st_c["assoc"] = True
                    return 0, "OK\n"
                if cmd == ["dhclient", "-1", "wlan_bike"]:
                    st_c["ip"] = True
                    return 0, ""
                if cmd == ["wpa_cli", "-i", "wlan_bike", "status"]:
                    if not st_c["assoc"]:
                        return 0, "wpa_state=DISCONNECTED\n"
                    ip_line = "\nip_address=192.168.10.3" if st_c["ip"] else ""
                    return 0, f"ssid=Kove450RR\nwpa_state=COMPLETED{ip_line}\n"
                return 0, ""

            wm2 = BikeWifiManager(interface="wlan_bike", wpa_conf_path=str(conf_path), run_cmd=_run_disc, sleep_fn=lambda _s: None)
            res2 = wm2.heal_bike_link(reason="boot_wait")
            self.assertEqual(res2["action"], "enable_reassociate")
            self.assertEqual(res2["ip"], "192.168.10.3")
            self.assertIn(["wpa_cli", "-i", "wlan_bike", "enable_network", "all"], cmds_2)
            self.assertIn(["wpa_cli", "-i", "wlan_bike", "reassociate"], cmds_2)
            self.assertIn(["dhclient", "-1", "wlan_bike"], cmds_2)

            # 3e. Already associated WITH IPv4 on boot_wait -> noop_connected (never drop Wi-Fi!)
            cmds_4: list[list[str]] = []
            wm4 = BikeWifiManager(
                interface="wlan_bike",
                wpa_conf_path=str(conf_path),
                run_cmd=lambda cmd, _t: (
                    cmds_4.append(cmd)
                    or (
                        (0, "ssid=Kove450RR\nwpa_state=COMPLETED\nip_address=192.168.10.2\n")
                        if cmd[:3] == ["wpa_cli", "-i", "wlan_bike"]
                        else (0, "")
                    )
                ),
                sleep_fn=lambda _s: None,
            )
            res4 = wm4.heal_bike_link(reason="boot_wait")
            self.assertEqual(res4["action"], "noop_connected")
            self.assertNotIn(["wpa_cli", "-i", "wlan_bike", "reassociate"], cmds_4)
            self.assertNotIn(["wpa_cli", "-i", "wlan_bike", "disconnect"], cmds_4)

            # 3f. Active dhclient already running on wlan_bike -> wait instead of spawning duplicate dhclient -1
            cmds_5: list[list[str]] = []

            def _run_dup_dhcp(cmd: list[str], _t: float) -> tuple[int, str]:
                cmds_5.append(cmd)
                if cmd[:3] == ["wpa_cli", "-i", "wlan_bike"] and cmd[3] == "status":
                    return 0, "ssid=Kove450RR\nwpa_state=COMPLETED\n"
                if cmd[0] == "pgrep":
                    return 0, "1057\n"
                return 0, ""

            wm5 = BikeWifiManager(interface="wlan_bike", wpa_conf_path=str(conf_path), run_cmd=_run_dup_dhcp, sleep_fn=lambda _s: None)
            wm5.heal_bike_link(reason="boot_wait")
            self.assertNotIn(["dhclient", "-1", "wlan_bike"], cmds_5)

            # 3d. wpa_cli status unavailable -> systemctl restart ifup@wlan_bike.service
            cmds_3: list[list[str]] = []
            restarted = {"v": False}

            def _run_nowpa(cmd: list[str], _t: float) -> tuple[int, str]:
                cmds_3.append(cmd)
                if cmd == ["systemctl", "restart", "ifup@wlan_bike.service"]:
                    restarted["v"] = True
                    return 0, ""
                if cmd == ["wpa_cli", "-i", "wlan_bike", "status"]:
                    if not restarted["v"]:
                        return 1, "Failed to connect to non-global ctrl_ifname"
                    return 0, "ssid=Kove450RR\nwpa_state=COMPLETED\nip_address=192.168.10.4\n"
                return 0, ""

            wm3 = BikeWifiManager(interface="wlan_bike", wpa_conf_path=str(conf_path), run_cmd=_run_nowpa, sleep_fn=lambda _s: None)
            res3 = wm3.heal_bike_link(reason="boot_wait")
            self.assertEqual(res3["action"], "restart_ifup")
            self.assertIn(["systemctl", "restart", "ifup@wlan_bike.service"], cmds_3)

        # 4. SiQiZero3WDaemon._maybe_heal_bike_cluster_link fires on initial boot after 12s grace
        heals: list[str] = []
        heal_done = threading.Event()

        class _FakeCluster:
            def is_control_connected(self) -> bool:
                return False

        class _FakeWifiMgr:
            interface = "wlan_bike"

            def __init__(self, has_saved: bool) -> None:
                self._has_saved = has_saved

            def list_saved_networks(self) -> list[dict[str, object]]:
                return [{"ssid": "Kove450RR"}] if self._has_saved else []

            def heal_bike_link(self, *, reason: str = "auto") -> dict[str, object]:
                heals.append(reason)
                heal_done.set()
                return {"action": "dhcp_only", "ssid": "Kove450RR", "ip": "192.168.10.2"}

        d = SiQiZero3WDaemon.__new__(SiQiZero3WDaemon)
        d.cluster = _FakeCluster()  # type: ignore[assignment]
        d.wifi_manager = _FakeWifiMgr(has_saved=True)  # type: ignore[assignment]
        d._cluster_ever_connected = False
        d._cluster_lost_since_s = None
        d._boot_mono_s = 3.0  # Simulate early Linux boot uptime (3s)
        d._last_bike_wifi_heal_s = 0.0
        d._bike_wifi_heal_inflight = False

        with mock.patch("relay.main.sys.platform", "linux"):
            # Too early (uptime 10s, elapsed 7s < 12s) -> no heal
            d._maybe_heal_bike_cluster_link(10.0)
            self.assertEqual(heals, [])

            # Elapsed 12.5s (uptime 15.5s < 20s!) -> MUST still trigger boot_wait heal!
            d._maybe_heal_bike_cluster_link(15.5)
            self.assertTrue(heal_done.wait(2.0))
            self.assertEqual(heals, ["boot_wait"])

            # Wait briefly for finally to clear inflight, verify 20s rate limit suppresses at 25.0s
            time.sleep(0.05)
            d._maybe_heal_bike_cluster_link(25.0)
            self.assertEqual(heals, ["boot_wait"])

            # With no saved networks, should not trigger heal
            d.wifi_manager = _FakeWifiMgr(has_saved=False)  # type: ignore[assignment]
            d._last_bike_wifi_heal_s = 0.0
            d._maybe_heal_bike_cluster_link(50.0)
            self.assertEqual(heals, ["boot_wait"])

    def test_v1_0_31_beta6_ble_smp_bonding_and_navi_fixes(self) -> None:
        """Verify beta6: Lt10.x TCP 17818 layout, BLE SMP bonding + BlueZ fallback, act=4 lane clear, msg_id=10 item=4 reply, and 1Hz dedup."""
        import errno
        from unittest import mock
        from relay.cluster_ble_navi import (
            BT_SECURITY_LOW,
            BT_SECURITY_MEDIUM,
            DirectL2capAttClient,
            KoveBleNaviClient,
            build_ble_lane_clear_payload,
            build_ble_time_payload,
            format_ble_navi_payload,
            has_stored_ble_ltk,
        )
        from relay.ota_manager import DEFAULT_VERSION
        from relay.web_portal import _HTML_PAGE

        self.assertTrue(DEFAULT_VERSION.startswith("1.0.31"))
        self.assertIn("已配对加密", _HTML_PAGE)

        # 1. Exact official Lt10.x 274-byte TCP 17818 `03 01` layout & UTF-8 safe truncation
        pkt = KoveProtocol.make_navi_info_packet(
            turn_icon=2,
            next_road="天府大道北段",
            turn_dist=250,
            total_dist=18500,
            remain_time=900,
        )
        self.assertEqual(len(pkt), 274)
        self.assertEqual(pkt[:2], b"\x03\x01")
        self.assertEqual(struct.unpack_from(">II", pkt, 2), (268, 2))
        road_raw = pkt[10:266].rstrip(b"\x00")
        self.assertEqual(road_raw.decode("utf-8"), "天府大道北段")
        self.assertEqual(struct.unpack_from(">II", pkt, 266), (250, 18500))

        long_road = "天" * 120  # 360 UTF-8 bytes -> must truncate cleanly on UTF-8 boundary <=256 bytes
        pkt_long = KoveProtocol.make_navi_info_packet(turn_icon=3, next_road=long_road, turn_dist=50, total_dist=1200)
        decoded_long = pkt_long[10:266].rstrip(b"\x00").decode("utf-8")
        self.assertLessEqual(len(decoded_long.encode("utf-8")), 256)
        self.assertTrue(decoded_long.startswith("天" * 80))
        self.assertEqual(struct.unpack_from(">II", pkt_long, 266), (50, 1200))

        # 2. Helper payloads: lane clear (wm0$d.m1 -> t.c / t.d) & time sync (c11.f0) & LTK check
        self.assertEqual(
            build_ble_lane_clear_payload("new"),
            {"msg_id": 27, "func": "NAVI", "act": 4, "list_lane": []},
        )
        self.assertEqual(build_ble_lane_clear_payload("old"), {"msg_id": 5})
        t_obj = build_ble_time_payload(tag=7, now_struct=time.struct_time((2026, 12, 7, 19, 30, 5, 0, 0, 0)))
        self.assertEqual(t_obj, {"msg_id": 11, "time": "2026-12-07 19:30:05", "tag": 7})

        with tempfile.TemporaryDirectory() as td:
            info_dir = Path(td) / "B0:06:EC:2E:C5:1E" / "F4:C1:DC:DB:46:02"
            info_dir.mkdir(parents=True)
            info_file = info_dir / "info"
            info_file.write_text("[General]\nTrusted=true\n", encoding="utf-8")
            self.assertFalse(has_stored_ble_ltk("B0:06:EC:2E:C5:1E", "F4:C1:DC:DB:46:02", bt_root=td))
            info_file.write_text("[General]\nTrusted=true\n\n[LongTermKey]\nKey=AABB\n", encoding="utf-8")
            self.assertTrue(has_stored_ble_ltk("B0:06:EC:2E:C5:1E", "F4:C1:DC:DB:46:02", bt_root=td))

        # 3. msg_id=10 item=4 -> replies msg_id=11 when clock synced (throttled to 10s)
        sent_objs: list[dict[str, object]] = []
        bonded_reasons: list[str] = []
        ble = KoveBleNaviClient(
            enabled=True,
            saved_mac="F4:C1:DC:DB:46:02",
            box_name="KOVE",
            is_clock_synced=lambda: True,
            on_bt_bonded=bonded_reasons.append,
        )
        ble._connected = True
        ble._device_mac = "F4:C1:DC:DB:46:02"
        ble._post_version_sent = True
        ble._send_json_active = lambda **kw: (sent_objs.append(kw["payload_obj"]) or (True, "command", 1))  # type: ignore[method-assign]

        ble._handle_rx_json(
            pbus=None,
            l2cap_client=None,
            write_path=None,
            write_mode="command",
            raw_json='{"msg_id": 10, "item": 4, "tag": 3}',
        )
        self.assertEqual(len(sent_objs), 1)
        self.assertEqual(sent_objs[0].get("msg_id"), 11)
        self.assertEqual(sent_objs[0].get("tag"), 3)
        # Immediate repeat within 10s must be throttled
        ble._handle_rx_json(
            pbus=None,
            l2cap_client=None,
            write_path=None,
            write_mode="command",
            raw_json='{"msg_id": 10, "item": 4, "tag": 4}',
        )
        self.assertEqual(len(sent_objs), 1)

        # 4. send_pairinfo.info=1 -> in-place SMP upgrade succeeds, persists LTK, resends msg_id=24
        class _FakeL2capUpgradeOk(DirectL2capAttClient):
            def __init__(self) -> None:
                super().__init__()
                self.peer_mac = "F4:C1:DC:DB:46:02"
                self.upgrade_calls = 0

            def upgrade_security(self, level: int = BT_SECURITY_MEDIUM, **kw: object) -> tuple[bool, int, str]:
                self.upgrade_calls += 1
                self.security_level = level
                return True, level, "encrypted"

        fake_ok = _FakeL2capUpgradeOk()
        ble._security_level = BT_SECURITY_LOW
        ble._handle_rx_json(
            pbus=None,
            l2cap_client=fake_ok,
            write_path=None,
            write_mode="command",
            raw_json='{"msg_id": 27, "func": "PAIR", "act": "send_pairinfo", "info": 1}',
        )
        self.assertEqual(fake_ok.upgrade_calls, 1)
        self.assertEqual(bonded_reasons, ["cluster_ble_smp"])
        st_ok = ble.get_status()
        self.assertTrue(st_ok["encrypted"])
        self.assertTrue(st_ok["bonded"])
        self.assertEqual(st_ok["security_level"], BT_SECURITY_MEDIUM)
        self.assertIn({"msg_id": 24, "unique_info": "KOVE"}, sent_objs)
        self.assertIn({"msg_id": 26}, sent_objs)

        # Duplicate send_pairinfo=1 on already-encrypted link must NOT re-trigger SMP upgrade
        ble._handle_rx_json(
            pbus=None,
            l2cap_client=fake_ok,
            write_path=None,
            write_mode="command",
            raw_json='{"msg_id": 27, "func": "PAIR", "act": "send_pairinfo", "info": 1}',
        )
        self.assertEqual(fake_ok.upgrade_calls, 1)

        # 5. send_pairinfo.info=1 when in-place upgrade fails -> schedules one-shot BlueZ Pair() fallback
        class _FakeL2capUpgradeFail(DirectL2capAttClient):
            def __init__(self) -> None:
                super().__init__()
                self.peer_mac = "F4:C1:DC:DB:46:02"

            def upgrade_security(self, level: int = BT_SECURITY_MEDIUM, **kw: object) -> tuple[bool, int, str]:
                return False, BT_SECURITY_LOW, "timeout"

        ble_fb = KoveBleNaviClient(enabled=True, saved_mac="F4:C1:DC:DB:46:02")
        ble_fb._connected = True
        ble_fb._device_mac = "F4:C1:DC:DB:46:02"
        ble_fb._security_level = BT_SECURITY_LOW
        ble_fb._handle_rx_json(
            pbus=None,
            l2cap_client=_FakeL2capUpgradeFail(),
            write_path=None,
            write_mode="command",
            raw_json='{"msg_id": 27, "func": "PAIR", "act": "send_pairinfo", "info": 1}',
        )
        self.assertEqual(ble_fb._needs_bluez_pair_mac, "F4:C1:DC:DB:46:02")

        # 6. _connect_via_l2cap_att tries MEDIUM when bonded, and falls back to LOW if cluster reset forgot LTK
        sec_attempts: list[tuple[str, int]] = []

        class _FakeL2capMedFallback(DirectL2capAttClient):
            def connect(
                self,
                peer_mac: str,
                *,
                addr_type: str = "public",
                security_level: int = BT_SECURITY_LOW,
                **kw: object,
            ) -> None:
                sec_attempts.append((addr_type, security_level))
                if security_level >= BT_SECURITY_MEDIUM:
                    raise OSError(errno.EACCES, "Permission denied")
                self.peer_mac = peer_mac
                self.addr_type = addr_type
                self.security_level = security_level

            def setup_thinkerride_gatt(self, **kw: object) -> dict[str, object]:
                self.write_mode = "command"
                self.mtu = 247
                return {"write_mode": "command", "mtu": 247}

            def close(self) -> None:
                pass

        ble_med = KoveBleNaviClient(enabled=True, saved_mac="F4:C1:DC:DB:46:02")
        ble_med.set_allowed(True)
        ble_med._get_local_adapter_mac = lambda _p: "B0:06:EC:2E:C5:1E"  # type: ignore[method-assign]
        ble_med._is_peer_bonded = lambda _p, _l, _m: True  # type: ignore[method-assign]
        with mock.patch("relay.cluster_ble_navi.DirectL2capAttClient", _FakeL2capMedFallback):
            cli_fb, _ = ble_med._connect_via_l2cap_att(None, "F4:C1:DC:DB:46:02")
        self.assertEqual(sec_attempts, [("random", BT_SECURITY_MEDIUM), ("random", BT_SECURITY_LOW)])
        self.assertEqual(cli_fb.security_level, BT_SECURITY_LOW)

        # 7. Stationary 1Hz deduplication ignores wall-clock remain_time churn until 30s or real field change
        p1 = format_ble_navi_payload(2, "进入 无名道路", "进入 无名道路", 4, 18000, 0, proto="new", now_epoch_s=1000)
        p2 = format_ble_navi_payload(2, "进入 无名道路", "进入 无名道路", 4, 18000, 0, proto="new", now_epoch_s=1001)
        p3 = format_ble_navi_payload(3, "进入 无名道路", "进入 无名道路", 4, 18000, 0, proto="new", now_epoch_s=1002)
        k1 = KoveBleNaviClient._build_navi_logical_key("new", p1)
        k2 = KoveBleNaviClient._build_navi_logical_key("new", p2)
        k3 = KoveBleNaviClient._build_navi_logical_key("new", p3)
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)

        ble_dedup = KoveBleNaviClient(enabled=True)
        ble_dedup._last_sent_logical_key = k1
        ble_dedup._last_navi_tx_mono = 100.0
        self.assertFalse(ble_dedup._should_send_navi_payload(logical_key=k2, force=False, now_m=101.0))
        self.assertFalse(ble_dedup._should_send_navi_payload(logical_key=k2, force=False, now_m=129.0))
        self.assertTrue(ble_dedup._should_send_navi_payload(logical_key=k2, force=False, now_m=130.0))
        self.assertTrue(ble_dedup._should_send_navi_payload(logical_key=k3, force=False, now_m=101.0))
        self.assertTrue(ble_dedup._should_send_navi_payload(logical_key=k2, force=True, now_m=101.0))

    def test_v1_0_31_release_web_ui_polish(self) -> None:
        """Verify formal v1.0.31 release version, mobile-friendly Web Portal UI polish, and 60s RG log cooldown."""
        import inspect
        import re
        from relay.main import SiQiZero3WDaemon
        from relay.ota_manager import DEFAULT_VERSION
        from relay.web_portal import _HTML_PAGE

        self.assertEqual(DEFAULT_VERSION, "1.0.31")
        self.assertNotIn("BLE Beta", _HTML_PAGE)
        self.assertNotIn("Radxa", _HTML_PAGE)

        # Mobile overflow protection, iOS-style toggle switches, overview grid & collapsible debug/preview cards
        for token in (
            "overflow-x:hidden",
            "overflow-wrap:anywhere",
            "input.switch",
            "status-grid",
            "btn-grid",
            "field-row",
            "live-banner",
            'id="stBikeWifi"',
            'id="stCluster"',
            'id="stPhone"',
            'id="stRgBle"',
            'id="stCarPlay"',
            'id="rgBleEnabled"',
            'id="rgLiveMeta"',
            'id="rgBleMeta"',
            'id="rgBleSavedMac"',
            'id="rgBleNearby"',
            'id="wifiAddDetails"',
            'id="previewDetails"',
            "function refreshAll(",
            "function setStat(",
            "/api/launcher-preview.png",
        ):
            self.assertIn(token, _HTML_PAGE)

        # Ensure exactly one well-formed <script>...</script> block with balanced braces
        scripts = re.findall(r"<script>(.*?)</script>", _HTML_PAGE, flags=re.S)
        self.assertEqual(len(scripts), 1)
        self.assertEqual(scripts[0].count("{"), scripts[0].count("}"))

        # Stationary CarPlay RouteGuidance log interval widened to 60s
        rg_src = inspect.getsource(SiQiZero3WDaemon._on_carplay_route_guidance)
        self.assertIn(">= 60.0", rg_src)

    def test_wifi_and_ble_signal_metrics_and_web_display(self) -> None:
        from relay.cluster_ble_navi import KoveBleNaviClient
        from relay.web_portal import _HTML_PAGE
        from relay.wifi_manager import BikeWifiManager

        with tempfile.TemporaryDirectory() as tmpdir:
            conf = Path(tmpdir) / "wpa_supplicant.conf"
            conf.write_text('ctrl_interface=DIR=/var/run/wpa_supplicant\nnetwork={\n  ssid="Kove450RR"\n}\n', encoding="utf-8")

            def fake_cmd(cmd: list[str], _timeout: float) -> tuple[int, str]:
                if cmd[:4] == ["wpa_cli", "-i", "wlan_bike", "status"]:
                    return 0, "wpa_state=COMPLETED\nssid=Kove450RR\nip_address=192.168.10.50\n"
                if cmd[:4] == ["wpa_cli", "-i", "wlan_bike", "signal_poll"]:
                    return 0, "RSSI=-58\nLINKSPEED=72\nFREQUENCY=2437\n"
                if cmd[:4] == ["iw", "dev", "wlan_phone", "station"]:
                    return 0, "Station da:de:e8:06:2a:8f (on wlan_phone)\n\tsignal: -44 [-44, -46] dBm\n\tsignal avg: -45 dBm\n"
                return 1, ""

            mgr = BikeWifiManager(wpa_conf_path=str(conf), run_cmd=fake_cmd)
            st = mgr.get_status()
            self.assertTrue(st["connected"])
            self.assertEqual(st["signal_dbm"], -58)
            self.assertEqual(st["signal_pct"], 82)
            self.assertEqual(st["freq_mhz"], 2437)
            self.assertEqual(st["link_speed_mbps"], 72)

            ap = mgr.get_ap_signal()
            self.assertTrue(ap["connected"])
            self.assertEqual(ap["station_count"], 1)
            self.assertEqual(ap["signal_dbm"], -45)
            self.assertEqual(ap["signal_pct"], 100)

            ble = KoveBleNaviClient()
            with ble._lock:
                ble._connected = True
                ble._rssi_dbm = -64
                ble._rssi_updated_mono = time.monotonic()
            ble_st = ble.get_status()
            self.assertEqual(ble_st["rssi_dbm"], -64)
            self.assertEqual(ble_st["signal_pct"], 68)

            for token in (
                'id="signalStrip"',
                'id="sigBikeWifi"',
                'id="sigPhoneWifi"',
                'id="sigBle"',
                'id="sigPhoneBt"',
                "function updateSignalStrip(",
            ):
                self.assertIn(token, _HTML_PAGE)

    def test_ble_late_smp_encryption_resends_post_version_and_retriggers_navi(self) -> None:
        from relay.cluster_ble_navi import KoveBleNaviClient

        ble = KoveBleNaviClient()
        sent_objs: list[dict] = []

        class FakeL2cap:
            peer_mac = "F4:C1:DC:DB:46:02"

            def upgrade_security(self, _lvl: int, timeout_s: float = 4.0, abort_check=None):
                return True, 2, "ok"

        ble._send_json_active = lambda **kw: (sent_objs.append(kw["payload_obj"]) or (0, "command", 0))  # type: ignore[assignment]
        with ble._lock:
            ble._connected = True
            ble._security_level = 1
            ble._post_version_sent = False
            ble._navi_active = True
            ble._lane_clear_sent_for_active = True
            ble._desired_gen = 1
            ble._sent_gen = 0
            ble._awaiting_smp_encrypt = True
            self.assertFalse(ble._should_transmit_navi_locked(time.monotonic()))
            ble._awaiting_smp_encrypt = False

        ble._handle_rx_json(
            pbus=None,
            l2cap_client=FakeL2cap(),  # type: ignore[arg-type]
            write_path=None,
            write_mode="command",
            raw_json='{"msg_id": 27, "func": "PAIR", "act": "send_pairinfo", "info": 1}',
        )
        msg_ids = [o.get("msg_id") for o in sent_objs]
        self.assertIn(24, msg_ids)
        self.assertIn(26, msg_ids)
        with ble._lock:
            self.assertEqual(ble._security_level, 2)
            self.assertTrue(ble._bonded)
            self.assertFalse(ble._awaiting_smp_encrypt)
            self.assertFalse(ble._lane_clear_sent_for_active)
            self.assertTrue(ble._force_push)

    def test_ble_hci_read_rssi_and_cluster_handshake_refresh(self) -> None:
        from relay.cluster_ble_navi import KoveBleNaviClient
        from relay.kove_cluster import KoveClusterServer

        con_out = (
            "Connections:\n"
            "\t< LE F4:C1:DC:DB:46:02 handle 64 state 1 lm MASTER\n"
        )
        self.assertEqual(KoveBleNaviClient._parse_hcitool_con_handle(con_out, "f4:c1:dc:db:46:02"), 64)
        cmd_out = (
            "< HCI Command: ogf 0x05, ocf 0x0005, plen 2\n"
            "  40 00 \n"
            "> HCI Event: 0x0e plen 7\n"
            "  01 05 14 00 40 00 C4 \n"
        )
        self.assertEqual(KoveBleNaviClient._parse_hci_read_rssi(cmd_out), -60)

        srv = KoveClusterServer()
        self.assertFalse(srv.is_heartbeat_connected())
        self.assertFalse(srv.send_handshake_refresh())

    def test_system_metrics_sampler_and_web_display(self) -> None:
        from relay.config import WebPortalConfig
        from relay.state_store import StateStore
        from relay.web_portal import WebPortalServer, _HTML_PAGE, _SystemMetricsSampler

        for token in ('id="sigSysCpu"', 'id="sigSysTemp"', "function pollSystem(", "setInterval(pollSystem, 5000);"):
            self.assertIn(token, _HTML_PAGE)

        now = [10.0]
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            stat_file = root / "stat"
            load_file = root / "loadavg"
            thermal = root / "thermal"
            (thermal / "thermal_zone0").mkdir(parents=True)
            (thermal / "thermal_zone1").mkdir(parents=True)

            # First snapshot: total=1000, idle=800 (750 + 50 iowait)
            stat_file.write_text("cpu  120 0 80 750 50 0 0 0 0 0\n", encoding="utf-8")
            (thermal / "thermal_zone0" / "temp").write_text("54200\n", encoding="utf-8")
            (thermal / "thermal_zone1" / "temp").write_text("58750\n", encoding="utf-8")
            load_file.write_text("1.23 0.95 0.70 1/210 1234\n", encoding="utf-8")

            sampler = _SystemMetricsSampler(
                stat_path=stat_file,
                thermal_dir=thermal,
                loadavg_path=load_file,
                clock=lambda: now[0],
            )
            store = StateStore(str(root / "state.json"))
            portal = WebPortalServer(
                WebPortalConfig(bind_host="127.0.0.1", port=0),
                store,
                get_runtime_status=lambda: {"video_pipeline": {"backend": "ffmpeg_x264"}},
                system_sampler=sampler,
            )
            portal.start()
            try:
                # Advance counters: delta total=200, delta idle=50 -> busy=150 -> 75.0%
                now[0] = 11.0
                stat_file.write_text("cpu  230 0 120 790 60 0 0 0 0 0\n", encoding="utf-8")
                with urllib.request.urlopen(f"http://127.0.0.1:{portal.port}/api/status", timeout=2.0) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["system"]["cpu_pct"], 75.0)
                self.assertEqual(body["system"]["temp_c"], 58.8)
                self.assertEqual(body["system"]["load_1m"], 1.23)

                # Within min_interval_s (0.25s), cpu_pct stays cached
                now[0] = 11.1
                stat_file.write_text("cpu  230 0 120 890 60 0 0 0 0 0\n", encoding="utf-8")
                cached = sampler.sample()
                self.assertEqual(cached["cpu_pct"], 75.0)
            finally:
                portal.stop()

    def test_easyconn_ecbtp_and_pxc_protocol_and_gst_pipeline(self) -> None:
        from relay.config import ClusterConfig
        from relay.easyconn_cluster import (
            AUX_CONFIG_CAPTURE,
            AUX_DATA_NEXT,
            AUX_DATA_START,
            CMD_CHANNEL_CONTROL,
            CMD_CHANNEL_DATA,
            CMD_CLIENT_INFO,
            CMD_ENABLE_HUD_TO_CAR,
            CMD_PROBE,
            CMD_PROBE_ACK,
            ECBTP_CMD_CLIENT_INFO,
            ECBTP_CMD_NOTIFY_CAR_NET_INFO,
            ECBTP_CMD_REQUEST_BUILD_NET,
            EasyConnClusterServer,
            EasyConnIdentity,
            EasyConnProtocol,
            EcBtpFrameAssembler,
            EcBtpProtocol,
            discover_bike_gateways,
        )
        from relay.video_pipeline import RkMppVideoPipeline

        # 1. EC-BTP framing & 20-byte chunk reassembly
        cinfo = EcBtpProtocol.client_info_frame("test-box-id", 1)
        bnet = EcBtpProtocol.request_build_net_frame()
        asm = EcBtpFrameAssembler()
        frames = []
        stream = b"\x99\x88" + cinfo + bnet
        for i in range(0, len(stream), 20):
            frames.extend(asm.append(stream[i : i + 20]))
        self.assertEqual([cmd for cmd, _ in frames], [ECBTP_CMD_CLIENT_INFO, ECBTP_CMD_REQUEST_BUILD_NET])
        parsed_ci = json.loads(frames[0][1].decode("utf-8"))
        self.assertEqual(parsed_ci["phoneType"], 1)
        self.assertEqual(len(parsed_ci["phoneID"]), 32)

        # 2. EC-BTP build-net reply, 0x53 IP extraction, and QR parser
        bn_reply = EcBtpProtocol.parse_build_net_reply(
            json.dumps({"status": 1, "carNetDeviceInfo": {"ssid": "KY_171FF0", "pwd": "88888888", "mode": 0}}).encode()
        )
        assert bn_reply is not None
        self.assertEqual(bn_reply["status"], 1)
        self.assertEqual(bn_reply["ssid"], "KY_171FF0")
        self.assertFalse(bn_reply["wifi_direct"])

        ip53 = EcBtpProtocol.parse_dash_ip_from_0x53(
            json.dumps({"data": [{"name": "lo", "ip": "127.0.0.1"}, {"name": "wlan0", "ip": "192.168.13.1"}]}).encode()
        )
        self.assertEqual(ip53, "192.168.13.1")
        qr = EcBtpProtocol.parse_easyconn_qr("https://example/?ssid=DIRECT-EC-12&pwd=12345678&action=8")
        assert qr is not None
        self.assertTrue(qr["wifi_direct"])

        # 3. RSA-1024 raw HUID signing matches Java RSA/ECB/PKCS1Padding ENCRYPT_MODE with private key
        ident = EasyConnIdentity.generate("unit-test-id")
        huid = "CARBITJ60686056F8C"
        sig = ident.sign_raw_huid(huid)
        self.assertEqual(len(sig), 128)
        recovered = pow(int.from_bytes(sig, "big"), 65537, ident._n).to_bytes(128, "big")
        self.assertTrue(recovered.startswith(b"\x00\x01"))
        self.assertTrue(recovered.endswith(b"\x00" + huid.encode("utf-8")))

        # 4. Route discovery reads Linux /proc/net/route format
        with tempfile.TemporaryDirectory() as tmpdir:
            rt = Path(tmpdir) / "route"
            rt.write_text(
                "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                "wlan_bike\t00000000\t010DA8C0\t0003\t0\t0\t100\t00000000\n"
                "wlan_phone\t00000000\t0132A8C0\t0003\t0\t0\t100\t00000000\n",
                encoding="utf-8",
            )
            self.assertEqual(discover_bike_gateways(str(rt)), ["192.168.13.1"])

        # 5. Timestamp-free GStreamer RKMPP videobox ladder (avoids compositor PTS crash and sink caps back-prop):
        #    rga_i420_box -> rga_nv12_conv_box -> scale_i420_box -> ffmpeg_x264 (after 2 failures on final stage)
        pipe_450 = RkMppVideoPipeline(ClusterConfig(viewport_top=78, viewport_height=484), lambda _d, _k: None, backend_mode="gstreamer")
        cmd_0 = " ".join(pipe_450._build_command("gstreamer"))
        self.assertIn("fdsrc fd=0 ! h264parse", cmd_0)
        self.assertNotIn("compositor", cmd_0)
        self.assertNotIn("is-live", cmd_0)
        self.assertIn("mppvideodec format=I420 width=1280 height=484 ! videobox top=-78 bottom=-78 fill=0", cmd_0)
        self.assertIn("header-mode=each-idr", cmd_0)
        self.assertNotIn("rgaconvert", cmd_0)
        self.assertEqual(pipe_450.get_stats()["gst_mode"], "rga_i420_box")

        with pipe_450._lock:
            pipe_450._record_hw_failure_locked("exited rc=1")
        self.assertEqual(pipe_450.resolved_backend, "gstreamer")
        self.assertEqual(pipe_450.get_stats()["gst_mode"], "rga_nv12_conv_box")
        cmd_1 = " ".join(pipe_450._build_command("gstreamer"))
        self.assertIn("mppvideodec format=NV12 width=1280 height=484 ! videoconvert ! video/x-raw,format=I420 ! videobox top=-78 bottom=-78 fill=0", cmd_1)
        self.assertNotIn("format=I420,width=1280", cmd_1)

        with pipe_450._lock:
            pipe_450._record_hw_failure_locked("exited rc=1")
        self.assertEqual(pipe_450.resolved_backend, "gstreamer")
        self.assertEqual(pipe_450.get_stats()["gst_mode"], "scale_i420_box")
        cmd_2 = " ".join(pipe_450._build_command("gstreamer"))
        self.assertIn("mppvideodec ! videoscale ! videoconvert ! video/x-raw,format=I420,width=1280,height=484 ! videobox top=-78 bottom=-78 fill=0", cmd_2)

        with pipe_450._lock:
            pipe_450._record_hw_failure_locked("exited rc=1")
        self.assertEqual(pipe_450.resolved_backend, "gstreamer")
        with pipe_450._lock:
            pipe_450._record_hw_failure_locked("exited rc=1")
        self.assertEqual(pipe_450.resolved_backend, "ffmpeg_x264")

        pipe_full = RkMppVideoPipeline(ClusterConfig(viewport_top=0, viewport_height=640), lambda _d, _k: None, backend_mode="gstreamer")
        cmd_full = " ".join(pipe_full._build_command("gstreamer"))
        self.assertNotIn("compositor", cmd_full)
        self.assertNotIn("videobox", cmd_full)
        self.assertIn("mppvideodec format=NV12 width=1280 height=640 ! mpph264enc", cmd_full)
        self.assertEqual(pipe_full.get_stats()["gst_mode"], "direct")

        # Odd 65/65px EasyConn perf borders snap cleanly to even 64/64px (vh=512) for YUV420/I420 chroma safety
        pipe_perf = RkMppVideoPipeline(ClusterConfig(viewport_top=65, viewport_height=510), lambda _d, _k: None, backend_mode="gstreamer")
        cmd_perf_gst = " ".join(pipe_perf._build_command("gstreamer"))
        self.assertIn("mppvideodec format=I420 width=1280 height=512 ! videobox top=-64 bottom=-64 fill=0", cmd_perf_gst)
        cmd_perf_x264 = " ".join(pipe_perf._build_command("ffmpeg_x264"))
        self.assertIn("scale=1280:512:flags=bilinear,format=yuv420p,pad=1280:640:0:64:black", cmd_perf_x264)

        from relay.web_portal import _HTML_PAGE
        self.assertIn('id="easyconnBorderRow"', _HTML_PAGE)
        self.assertIn('id="border_top"', _HTML_PAGE)
        self.assertIn('id="border_bottom"', _HTML_PAGE)
        self.assertIn("setBorderPreset(65,65)", _HTML_PAGE)
        self.assertIn("kove_450rr_perf: { cluster_protocol:'easyconn',    viewport_top:65, viewport_height:510 }", _HTML_PAGE)
        self.assertIn('<option value="kove_450rr_kove">凯越450RR 凯越机车</option>', _HTML_PAGE)
        self.assertNotIn("kove_450rr_iom2", _HTML_PAGE)
        self.assertNotIn("kove_625x", _HTML_PAGE)
        self.assertNotIn('value="yunmo"', _HTML_PAGE)
        self.assertNotIn('value="generic_6key"', _HTML_PAGE)

        # 6. Full local loopback EasyConn PXC server handshake (10930 probe -> 10922 C2P -> 10921 aux -> 10920 pull)
        probe_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe_srv.bind(("127.0.0.1", 0))
        probe_srv.listen(2)
        probe_port = probe_srv.getsockname()[1]

        def _free_port() -> int:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            p = s.getsockname()[1]
            s.close()
            return p

        cport, mport, vport = _free_port(), _free_port(), _free_port()
        ec = EasyConnClusterServer(
            ClusterConfig(bind_host="127.0.0.1"),
            identity_path=None,
            probe_port=probe_port,
            control_port=cport,
            media_port=mport,
            video_port=vport,
            hinted_ip="127.0.0.1",
        )
        ec.start()
        try:
            probe_srv.settimeout(4.0)
            psock, _ = probe_srv.accept()
            cmd, _id, payload = EasyConnProtocol.read_control(psock)
            self.assertEqual(cmd, CMD_PROBE)
            self.assertIn("easyride", payload.decode("utf-8"))
            psock.sendall(EasyConnProtocol.encode_control(CMD_PROBE_ACK, 0, b'{"status":true}'))
            psock.close()

            # Connect C2P 10922, media aux 10921, video 10920
            ctrl = socket.create_connection(("127.0.0.1", cport), timeout=3.0)
            ctrl.sendall(EasyConnProtocol.encode_control(CMD_CHANNEL_CONTROL, 1))
            r_cmd, _, _ = EasyConnProtocol.read_control(ctrl)
            self.assertEqual(r_cmd, CMD_CHANNEL_CONTROL + 1)
            ctrl.sendall(EasyConnProtocol.encode_control(CMD_CLIENT_INFO, 2, json.dumps({"HUID": huid}).encode()))
            r_cmd, _, r_pay = EasyConnProtocol.read_control(ctrl)
            self.assertEqual(r_cmd, CMD_CLIENT_INFO + 1)
            r_obj = json.loads(r_pay.decode("utf-8"))
            self.assertIn("encryptedHUID", r_obj)
            # Ensure 0x10040 gets immediate ACK
            ctrl.sendall(EasyConnProtocol.encode_control(CMD_ENABLE_HUD_TO_CAR, 3))
            r_cmd, _, _ = EasyConnProtocol.read_control(ctrl)
            self.assertEqual(r_cmd, CMD_ENABLE_HUD_TO_CAR + 1)

            vid = socket.create_connection(("127.0.0.1", vport), timeout=3.0)
            cap_req = struct.pack("<HHII", 800, 352, 25, 2)
            vid.sendall(EasyConnProtocol.encode_aux(AUX_CONFIG_CAPTURE, 1, cap_req))
            acmd, _, apay = EasyConnProtocol.read_aux(vid)
            self.assertEqual(acmd, AUX_CONFIG_CAPTURE + 1)
            self.assertEqual(struct.unpack("<IHH", apay), (2, 800, 352))
            vid.sendall(EasyConnProtocol.encode_aux(AUX_DATA_START, 2))
            acmd, _, _ = EasyConnProtocol.read_aux(vid)
            self.assertEqual(acmd, AUX_DATA_START + 1)

            # Empty queue returns 4 zero bytes
            vid.sendall(EasyConnProtocol.encode_aux(AUX_DATA_NEXT, 3))
            self.assertEqual(vid.recv(4), b"\x00\x00\x00\x00")

            # Push an Annex-B IDR (4-byte start code) and a libx264 P-frame (3-byte start code)
            sample_idr = b"\x00\x00\x00\x01\x65\x88\x84\x00\x10"
            ec.enqueue_h264_frame(sample_idr, True)
            vid.sendall(EasyConnProtocol.encode_aux(AUX_DATA_NEXT, 4))
            pkt_len = struct.unpack("<I", vid.recv(4))[0]
            self.assertEqual(pkt_len, len(sample_idr))
            self.assertEqual(vid.recv(pkt_len), sample_idr)

            sample_p3 = b"\x00\x00\x01\x41\x9a\x00\x03\x85"
            ec.enqueue_h264_frame(sample_p3, False)
            vid.sendall(EasyConnProtocol.encode_aux(AUX_DATA_NEXT, 5))
            pkt_len = struct.unpack("<I", vid.recv(4))[0]
            self.assertEqual(pkt_len, len(sample_p3) + 1)
            self.assertEqual(vid.recv(pkt_len), b"\x00" + sample_p3)

            ctrl.close()
            vid.close()
        finally:
            ec.stop()
            probe_srv.close()

    def test_easyconn_ble_candidate_selection_and_gatt_handles(self) -> None:
        from relay.easyconn_ble import (
            ECBTP_ADV_UUID_FFF0,
            ECBTP_SERVICE_UUID_B360,
            ECBTP_SERVICE_UUID_B364_SCRAMBLED,
            ECBTP_WRITE_UUID_B362,
            choose_easyconn_gatt_handles,
            clock_string_reply_frame,
            is_easyconn_ble_name,
            is_known_non_projection_ble_name,
            select_easyconn_ble_candidate,
        )
        from relay.easyconn_cluster import ECBTP_CMD_CLOCK_STRING, EcBtpFrameAssembler

        # Name filters
        self.assertTrue(is_easyconn_ble_name("KY171FF0"))
        self.assertTrue(is_easyconn_ble_name("EasyConn-Test"))
        self.assertFalse(is_easyconn_ble_name("KY_88B902_BLE"))
        self.assertTrue(is_known_non_projection_ble_name("LIFAN10-FDA1"))
        self.assertTrue(is_known_non_projection_ble_name("FSC-CARKIT"))

        # Reject ThinkerRide-only, LIFAN generic UUID, and cooled-down devices; pick Mandao 1 B360
        devs = [
            {"address": "11:22:33:44:55:01", "name": "CQKY_1234", "rssi": -40, "uuids": ["0000e0ff-3c17-d293-8e48-14fe2e4da212"]},
            {"address": "11:22:33:44:55:02", "name": "LIFAN10-FDA1", "rssi": -45, "uuids": [ECBTP_ADV_UUID_FFF0]},
            {"address": "11:22:33:44:55:03", "name": "KY171FF0", "rssi": -65, "uuids": [ECBTP_SERVICE_UUID_B360]},
            {"address": "11:22:33:44:55:04", "name": "KY171FF9", "rssi": -50, "uuids": [ECBTP_SERVICE_UUID_B360]},
        ]
        chosen = select_easyconn_ble_candidate(
            devs,
            cooldown_until={"11:22:33:44:55:04": 100.0},
            now_s=50.0,
        )
        assert chosen is not None
        self.assertEqual(chosen["address"], "11:22:33:44:55:03")

        # GATT handle selection prefers B360 + B362 write handle
        sel = choose_easyconn_gatt_handles(
            [(0x0010, 0x0020, ECBTP_SERVICE_UUID_B360)],
            {
                ECBTP_SERVICE_UUID_B360: [
                    (0x0011, 0x10, 0x0012, "0000b361-d6d8-c7ec-bdf0-eab1bfc6bcbc"),
                    (0x0014, 0x0C, 0x0015, ECBTP_WRITE_UUID_B362),
                ]
            },
        )
        self.assertEqual(sel["error"], "")
        self.assertEqual(sel["write_handle"], 0x0015)
        self.assertEqual(sel["notify_handle"], 0x0012)
        self.assertFalse(sel["using_ed_hud"])

        # Scrambled b364 returns explicit non-crash error
        scr = choose_easyconn_gatt_handles([(0x0010, 0x0020, ECBTP_SERVICE_UUID_B364_SCRAMBLED)], {})
        self.assertEqual(scr["error"], "scrambled_b364")

        # Clock string reply parses cleanly via EcBtpFrameAssembler
        asm = EcBtpFrameAssembler()
        clk_frames = asm.append(clock_string_reply_frame(1700000000.5))
        self.assertEqual(len(clk_frames), 1)
        self.assertEqual(clk_frames[0][0], ECBTP_CMD_CLOCK_STRING)
        self.assertRegex(clk_frames[0][1].decode("ascii"), r"^\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}:\d{3}$")

    def test_ios15_carplay_features_avahi_and_iap2_handshake(self) -> None:
        import plistlib
        from relay.carplay_engine import (
            CarPlayInfoBuilder,
            CarPlayMediaSession,
            IAP2Message,
            IAP2Parameter,
            IAP2Session,
            WirelessCarPlayEngine,
        )
        from relay.config import CarPlayEngineConfig

        # 1. Bit 26 (0x04000000, MFiSAP auth) must stay set when audio is disabled (prevents iOS 15/16 -71754)
        feats = CarPlayInfoBuilder.features(False)
        self.assertEqual(feats & 0x04000000, 0x04000000)
        self.assertEqual(f"0x{feats & 0xFFFFFFFF:x},0x{(feats >> 32) & 0xFFFFFFFF:x}", "0x5603a4e2,0x61")

        # 2. Avahi daemon conf patcher enforces IPv4-only on wlan_phone
        raw_conf = (
            "[server]\n"
            "use-ipv4=yes\n"
            "use-ipv6=yes\n"
            "#allow-interfaces=eth0\n"
            "[wide-area]\n"
            "enable-wide-area=yes\n"
        )
        patched = WirelessCarPlayEngine.patch_avahi_daemon_conf_text(raw_conf, allow_interface="wlan_phone")
        self.assertIn("use-ipv4=yes\n", patched)
        self.assertIn("use-ipv6=no\n", patched)
        self.assertIn("allow-interfaces=wlan_phone\n", patched)
        self.assertIn("publish-aaaa-on-ipv4=no\n", patched)
        self.assertNotIn("use-ipv6=yes", patched)
        # Idempotent on second pass
        self.assertEqual(
            WirelessCarPlayEngine.patch_avahi_daemon_conf_text(patched, allow_interface="wlan_phone"),
            patched,
        )

        # 3. Initial SETUP echoes proposed features cleanly (omits iAPChannel if iOS 15 didn't propose it)
        cfg = CarPlayEngineConfig(corner_masks=True)
        media = CarPlayMediaSession(
            bind_host="127.0.0.1",
            secret=b"\x11" * 32,
            peer_ip="127.0.0.1",
            on_video_h264=lambda _: None,
            config=cfg,
        )
        try:
            body_ios15 = plistlib.dumps({"timingPort": 0, "features": ["viewAreas", "cornerMasks"]}, fmt=plistlib.FMT_BINARY)
            reply_ios15 = plistlib.loads(media.setup(body_ios15))
            self.assertEqual(reply_ios15["enabledFeatures"], ["viewAreas", "cornerMasks"])
            self.assertNotIn("iAPChannel", reply_ios15["enabledFeatures"])
        finally:
            media.stop()

        # 4. 0x4300 duplicate debounce + immediate fire when wireless t1 flips 0 -> 1
        sent_wire: list[bytes] = []

        class _FakeId:
            certificate_chain = b"\x01"
            def sign(self, data: bytes) -> bytes:
                return b"\x02" * 64

        sess = IAP2Session(
            config=cfg,
            identity=_FakeId(),  # type: ignore[arg-type]
            device_id="B0:06:EC:2E:C5:37",
            send_bytes=sent_wire.append,
        )
        sess.linked = True
        sess.authenticated = True
        sess.identified = True
        msg_t1_0 = IAP2Message(
            0x4300,
            [
                IAP2Parameter(0, IAP2Parameter(0, b"\x00").encoded()),
                IAP2Parameter(1, IAP2Parameter(0, b"\x00").encoded()),
            ],
        )
        msg_t1_1 = IAP2Message(
            0x4300,
            [
                IAP2Parameter(0, IAP2Parameter(0, b"\x00").encoded()),
                IAP2Parameter(1, IAP2Parameter(0, b"\x01").encoded()),
            ],
        )
        sess._handle_message(msg_t1_0)
        self.assertEqual(len(sent_wire), 1)
        # Immediate duplicate t1=0 within 0.8s is debounced
        sess._handle_message(msg_t1_0)
        self.assertEqual(len(sent_wire), 1)
        # Flipping t1 0 -> 1 fires immediately without waiting for debounce
        sess._handle_message(msg_t1_1)
        self.assertEqual(len(sent_wire), 2)
        # Duplicate t1=1 within 0.8s is debounced
        sess._handle_message(msg_t1_1)
        self.assertEqual(len(sent_wire), 2)


if __name__ == "__main__":
    unittest.main()
