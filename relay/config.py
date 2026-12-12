"""Centralized configuration dataclasses for the Radxa Zero 3W motorcycle relay."""

from dataclasses import dataclass, field, replace
from typing import Dict, Optional

# Verified reserved clean gpiochip3 lines on Radxa Zero 3W 40-pin header:
RESERVED_LINE_LEFT = 3          # Pin 12 -> GPIO3_A3 (global 99)
RESERVED_LINE_RIGHT = 17        # Pin 22 -> GPIO3_C1 (global 113)
RESERVED_LINE_SIM_TRIGGER = 20  # Pin 7  -> GPIO3_C4 (global 116)
RESERVED_LINE_PHOTOMOS_2 = RESERVED_LINE_SIM_TRIGGER


@dataclass(frozen=True)
class ClusterConfig:
    """Kove 450RR (Thinkerride/SiQi) TCP ports and verified display geometry."""

    bind_host: str = "0.0.0.0"
    control_port: int = 17818
    heartbeat_port: int = 15457
    video_port: int = 15456

    cluster_width: int = 1280
    cluster_height: int = 640
    viewport_top: int = 78
    viewport_height: int = 484
    source_width: int = 1280
    source_height: int = 560
    fps: int = 30
    bitrate_kbps: int = 1600

    max_queued_frames: int = 18
    video_sndbuf_bytes: int = 65536
    congestion_idr_cooldown_s: float = 2.0
    heartbeat_interval_s: float = 0.45
    control_keepalive_interval_s: float = 2.0


@dataclass(frozen=True)
class GpioConfig:
    """Verified Radxa Zero 3W gpiochip3 pinout and FSM timing parameters."""

    chip_path: str = "/dev/gpiochip3"
    # Official Radxa Zero 3W 40-pin assignments (all on clean gpiochip3 bank):
    # Pin 11 -> GPIO3_A1 (line 1), Pin 13 -> GPIO3_A2 (line 2),
    # Pin 15 -> GPIO3_B0 (line 8), Pin 16 -> GPIO3_B1 (line 9), Pin 18 -> GPIO3_B2 (line 10)
    # Optional 6-key expansion:
    # Pin 12 -> GPIO3_A3 (line 3) [LEFT], Pin 22 -> GPIO3_C1 (line 17) [RIGHT]
    line_up: int = 1
    line_down: int = 2
    line_ok: int = 8
    line_back: int = 9
    line_photomos_ctrl: int = 10
    line_sim_trigger: Optional[int] = RESERVED_LINE_SIM_TRIGGER
    line_left: Optional[int] = None
    line_right: Optional[int] = None

    poll_interval_s: float = 0.002
    debounce_ms: int = 6
    ok_long_press_ms: int = 650
    ok_double_click_ms: int = 200
    lr_long_press_ms: int = 650
    back_handover_ms: int = 450
    back_handover_pulse_ms: int = 150
    back_handover_max_hold_mask_ms: int = 2000
    handover_cooldown_ms: int = 150
    sim_trigger_duration_ms: int = 1500
    sim_trigger_quiet_window_s: float = 3.0
    combo_reset_bt_ms: int = 3000
    nav_repeat_delay_ms: int = 380
    nav_repeat_interval_ms: int = 130


@dataclass(frozen=True)
class CarLifeConfig:
    """Baidu CarLife / Xiaomi CarWith / OPPO Car+ / vivo Jovi InCar receiver endpoints."""

    bind_host: str = "0.0.0.0"
    control_port: int = 7240
    video_port: int = 8240
    touch_control_port: int = 9240
    width: int = 1280
    height: int = 480
    fps: int = 30
    hu_name: str = "KOVE"


@dataclass(frozen=True)
class CarPlayBridgeConfig:
    """Local IPC endpoints bridging external CarPlay workers into relay pipeline."""

    bind_host: str = "127.0.0.1"
    video_ingest_port: int = 15556
    control_port: int = 15557


@dataclass(frozen=True)
class CarPlayEngineConfig:
    """Built-in standalone Linux Wireless CarPlay (AirPlay RTSP + Bluetooth iAP2) config."""

    enabled: bool = True
    bind_host: str = "0.0.0.0"
    rtsp_port: int = 7000
    advertise_ip: str = "192.168.50.1"
    wifi_ssid: str = "KOVE"
    wifi_password: str = "12345678"
    wifi_channel: int = 36
    accessory_name: str = "KOVE"
    model_name: str = "Kove-450RR-CarPlay"
    manufacturer: str = "Kove"
    oem_icon_label: str = "KOVE"
    oem_icon_path: str = "/var/lib/siqi/kove-badge.png"
    mfi_dir: str = "/var/lib/siqi/mfi"
    credentials_file: str = "/var/lib/siqi/airplay_credentials.json"
    avahi_service_file: str = "/etc/avahi/services/siqi-carplay.service"
    width: int = 1280
    height: int = 560
    fps: int = 30
    width_physical_mm: int = 100
    safe_area_top: int = 0
    safe_area_bottom: int = 0
    corner_masks: bool = True
    audio_enabled: bool = False
    bluetooth_enabled: bool = True
    bluetooth_adapter: str = "hci0"
    device_id: Optional[str] = None


@dataclass(frozen=True)
class WebPortalConfig:
    """Lightweight mobile HTTP configuration portal on phone AP interface."""

    bind_host: str = "192.168.50.1"
    port: int = 8080
    enabled: bool = True


@dataclass(frozen=True)
class RelayConfig:
    """Aggregate runtime configuration."""

    cluster: ClusterConfig = field(default_factory=ClusterConfig)
    gpio: GpioConfig = field(default_factory=GpioConfig)
    carlife: CarLifeConfig = field(default_factory=CarLifeConfig)
    carplay: CarPlayBridgeConfig = field(default_factory=CarPlayBridgeConfig)
    carplay_engine: CarPlayEngineConfig = field(default_factory=CarPlayEngineConfig)
    web_portal: WebPortalConfig = field(default_factory=WebPortalConfig)
    state_file: Optional[str] = "/var/lib/siqi/state.json"
    profile_name: str = "kove_450rr"
    use_mock_gpio: bool = False
    video_backend: str = "auto"  # "auto", "gstreamer", "ffmpeg_rkmpp", "ffmpeg_x264", "passthrough"


@dataclass(frozen=True)
class BikeProfileMeta:
    """Display metadata & cluster viewport/overlay rules for each motorcycle trim."""

    key: str
    display_name: str
    short_label: str
    cluster_protocol: str
    viewport_top: int
    viewport_height: int
    avoid_right_gear_badge: bool


BIKE_PROFILE_META: Dict[str, BikeProfileMeta] = {
    "kove_450rr": BikeProfileMeta(
        key="kove_450rr",
        display_name="凯越 450RR · 思骑仪表（4键 / 避让右侧档位浮窗）",
        short_label="450RR 思骑",
        cluster_protocol="thinkerride",
        viewport_top=78,
        viewport_height=484,
        avoid_right_gear_badge=True,
    ),
    "kove_450rr_perf": BikeProfileMeta(
        key="kove_450rr_perf",
        display_name="凯越 450RR 性能版 · 亿联仪表（无右侧浮窗）",
        short_label="450RR 性能",
        cluster_protocol="easyconn",
        viewport_top=0,
        viewport_height=640,
        avoid_right_gear_badge=False,
    ),
    "kove_450rr_iom1": BikeProfileMeta(
        key="kove_450rr_iom1",
        display_name="凯越 450RR 曼岛版一代 · 亿联仪表（无右侧浮窗）",
        short_label="450RR 曼岛1",
        cluster_protocol="easyconn",
        viewport_top=0,
        viewport_height=640,
        avoid_right_gear_badge=False,
    ),
    "kove_450rr_iom2": BikeProfileMeta(
        key="kove_450rr_iom2",
        display_name="凯越 450RR 曼岛版二代 · 亿联仪表（无右侧浮窗）",
        short_label="450RR 曼岛2",
        cluster_protocol="easyconn",
        viewport_top=0,
        viewport_height=640,
        avoid_right_gear_badge=False,
    ),
    "kove_625x": BikeProfileMeta(
        key="kove_625x",
        display_name="凯越 625X · 云摩仪表（OTA 扩展预留）",
        short_label="凯越 625X",
        cluster_protocol="yunmo",
        viewport_top=0,
        viewport_height=640,
        avoid_right_gear_badge=False,
    ),
    "generic_6key": BikeProfileMeta(
        key="generic_6key",
        display_name="通用思骑仪表（6键 / 无右侧浮窗）",
        short_label="通用 6键",
        cluster_protocol="thinkerride",
        viewport_top=78,
        viewport_height=484,
        avoid_right_gear_badge=False,
    ),
}

BIKE_PROFILE_ORDER: tuple[str, ...] = tuple(BIKE_PROFILE_META.keys())


def get_bike_profile_meta(name: str) -> BikeProfileMeta:
    return BIKE_PROFILE_META.get(name, BIKE_PROFILE_META["kove_450rr"])


BIKE_PROFILES: Dict[str, RelayConfig] = {
    "kove_450rr": RelayConfig(
        profile_name="kove_450rr",
        cluster=ClusterConfig(viewport_top=78, viewport_height=484),
        gpio=GpioConfig(line_left=None, line_right=None),
    ),
    "kove_450rr_perf": RelayConfig(
        profile_name="kove_450rr_perf",
        cluster=ClusterConfig(viewport_top=0, viewport_height=640),
        gpio=GpioConfig(line_left=None, line_right=None),
    ),
    "kove_450rr_iom1": RelayConfig(
        profile_name="kove_450rr_iom1",
        cluster=ClusterConfig(viewport_top=0, viewport_height=640),
        gpio=GpioConfig(line_left=None, line_right=None),
    ),
    "kove_450rr_iom2": RelayConfig(
        profile_name="kove_450rr_iom2",
        cluster=ClusterConfig(viewport_top=0, viewport_height=640),
        gpio=GpioConfig(line_left=None, line_right=None),
    ),
    "kove_625x": RelayConfig(
        profile_name="kove_625x",
        cluster=ClusterConfig(viewport_top=0, viewport_height=640),
        gpio=GpioConfig(line_left=None, line_right=None),
    ),
    "generic_6key": RelayConfig(
        profile_name="generic_6key",
        cluster=ClusterConfig(viewport_top=78, viewport_height=484),
        gpio=GpioConfig(
            line_left=RESERVED_LINE_LEFT,
            line_right=RESERVED_LINE_RIGHT,
        ),
    ),
}


def get_bike_profile(
    name: str = "kove_450rr",
    *,
    gpio_chip: Optional[str] = None,
    line_left: Optional[int] = None,
    line_right: Optional[int] = None,
    use_mock_gpio: Optional[bool] = None,
    video_backend: Optional[str] = None,
    web_host: Optional[str] = None,
    web_port: Optional[int] = None,
    web_enabled: Optional[bool] = None,
    bt_adapter: Optional[str] = None,
    state_file: Optional[str] = None,
) -> RelayConfig:
    """Resolve a registered bike preset with optional CLI overrides."""
    if name not in BIKE_PROFILES:
        raise ValueError(f"Unknown bike profile '{name}'. Available: {sorted(BIKE_PROFILES)}")
    base = BIKE_PROFILES[name]
    gpio = base.gpio
    if gpio_chip is not None:
        gpio = replace(gpio, chip_path=gpio_chip)
    if line_left is not None:
        gpio = replace(gpio, line_left=line_left)
    if line_right is not None:
        gpio = replace(gpio, line_right=line_right)
    web = base.web_portal
    if web_host is not None:
        web = replace(web, bind_host=web_host)
    if web_port is not None:
        web = replace(web, port=web_port)
    if web_enabled is not None:
        web = replace(web, enabled=web_enabled)
    cp_engine = base.carplay_engine
    if bt_adapter is not None:
        cp_engine = replace(cp_engine, bluetooth_adapter=bt_adapter)
    return replace(
        base,
        gpio=gpio,
        carplay_engine=cp_engine,
        web_portal=web,
        state_file=base.state_file if state_file is None else state_file,
        use_mock_gpio=base.use_mock_gpio if use_mock_gpio is None else use_mock_gpio,
        video_backend=base.video_backend if video_backend is None else video_backend,
    )
