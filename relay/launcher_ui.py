"""Ultra-minimalist Motou Box cluster idle UI (3-card Home + handlebar Settings).

Rendered strictly inside the calibrated cluster safe viewport (default y=78..562,
1280x484) with pure black letterbox outside.

Home screen:
  Three large icon cards only — CarPlay, CarLife, and Settings (gear icon).
  - UP / DOWN (or LEFT / RIGHT): move focus between the 3 cards
  - OK_SHORT: switch active mode (CarPlay / CarLife) or enter Settings

Settings subpage (designed for 4-key motorcycle handlebar switches):
  - UP / DOWN: move highlight
  - OK_SHORT: toggle/cycle the selected setting
  - BACK_SHORT: return immediately to the 3-card home screen
"""

from __future__ import annotations

import collections
import io
import logging
import math
import os
import select
import shutil
import struct
import subprocess
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from .config import BIKE_PROFILE_ORDER, ClusterConfig, get_bike_profile_meta
from .gpio_controller import KeyEventAction
from .state_store import RelayState, StateStore

logger = logging.getLogger("siqi.launcher")

try:
    from PIL import Image, ImageDraw, ImageFont

    HAS_PIL = True
except ImportError:  # pragma: no cover
    HAS_PIL = False
    Image = ImageDraw = ImageFont = None  # type: ignore[assignment]

_CJK_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)
_LATIN_BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
)


@dataclass(frozen=True)
class HomeTab:
    key: str
    title: str


@dataclass(frozen=True)
class SettingItem:
    key: str
    title: str


HOME_TABS: tuple[HomeTab, ...] = (
    HomeTab("carplay", "CarPlay"),
    HomeTab("carlife", "CarLife"),
    HomeTab("settings", "设置"),
)

SETTINGS_ITEMS: tuple[SettingItem, ...] = (
    SettingItem("auto_full", "连上自动进全屏"),
    SettingItem("headset", "声音走头盔耳机"),
    SettingItem("night_mode", "地图深色模式"),
    SettingItem("bike_profile", "车型与仪表方案"),
    SettingItem("video_mode", "画面传输模式"),
    SettingItem("forget_phone", "清除已配对手机"),
    SettingItem("back_home", "返回主界面"),
)

# Number of sequential frames per Launcher UI push (1 IDR + 4 tiny all-skip P-frames)
# so raw Annex-B cluster parsers AND 1..4-frame hardware H.264 DPBs flush immediately.
_LAUNCHER_BURST_FRAMES = 5


def _encode_png_stdlib(width: int, height: int, rgb24: bytes) -> bytes:
    """Zero-dependency stdlib RGB24 -> PNG encoder for hosts without Pillow."""
    stride = width * 3
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        start = y * stride
        raw.extend(rgb24[start : start + stride])

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=3)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _make_gradient_squircle(
    size: int,
    top_rgb: tuple[int, int, int],
    bot_rgb: tuple[int, int, int],
    radius_ratio: float = 0.23,
) -> Any:
    """Create a smooth vertical/diagonal gradient rounded-square RGBA icon base."""
    grad = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(grad)
    for y in range(size):
        t = y / max(1, size - 1)
        r = int(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * t)
        g = int(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * t)
        b = int(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * t)
        draw.line([(0, y), (size - 1, y)], fill=(r, g, b, 255))

    mask = Image.new("L", (size, size), 0)
    mdraw = ImageDraw.Draw(mask)
    rad = int(size * radius_ratio)
    mdraw.rounded_rectangle([0, 0, size - 1, size - 1], radius=rad, fill=255)
    grad.putalpha(mask)
    return grad


def _build_carplay_icon(size: int) -> Any:
    """Official Apple CarPlay icon (4x supersampled): emerald-to-cyan-blue squircle + white C-loop & Play triangle."""
    s = size * 4
    img = _make_gradient_squircle(s, (52, 211, 102), (10, 132, 255), radius_ratio=0.225)
    draw = ImageDraw.Draw(img)

    cx = s * 0.50
    cy = s * 0.50
    r_outer = s * 0.345
    stroke = s * 0.088
    r_mid = r_outer - stroke * 0.5

    # Crisp smooth open white C-arch (from 50 deg clockwise to 310 deg) with rounded ends
    bbox = [cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer]
    draw.arc(bbox, start=50, end=310, fill=(255, 255, 255, 255), width=int(stroke))
    cap_r = stroke * 0.5
    for deg in (50, 310):
        ang = math.radians(deg)
        kx = cx + r_mid * math.cos(ang)
        ky = cy + r_mid * math.sin(ang)
        draw.ellipse([kx - cap_r, ky - cap_r, kx + cap_r, ky + cap_r], fill=(255, 255, 255, 255))

    # Centered bold smooth rounded-corner Play triangle (▶) via exact Minkowski sum
    vr = s * 0.030
    px_left = cx - s * 0.068
    px_right = cx + s * 0.188
    py_half = s * 0.142
    tri = [
        (px_left, cy - py_half),  # A (top-left)
        (px_right, cy),           # B (right tip)
        (px_left, cy + py_half),  # C (bottom-left)
    ]
    draw.polygon(tri, fill=(255, 255, 255, 255))
    for i in range(3):
        p0 = tri[i]
        p1 = tri[(i + 1) % 3]
        dx = p1[0] - p0[0]
        dy = p1[1] - p0[1]
        length = math.hypot(dx, dy)
        if length > 0:
            nx = vr * (dy / length)
            ny = vr * (-dx / length)
            draw.polygon(
                [p0, p1, (p1[0] + nx, p1[1] + ny), (p0[0] + nx, p0[1] + ny)],
                fill=(255, 255, 255, 255),
            )
    for vx, vy in tri:
        draw.ellipse([vx - vr, vy - vr, vx + vr, vy + vr], fill=(255, 255, 255, 255))

    return img.resize((size, size), Image.Resampling.LANCZOS)


def _build_carlife_icon(size: int) -> Any:
    """Official Baidu CarLife+ style icon (4x supersampled): royal-blue squircle + white steering-car/road C mark."""
    s = size * 4
    img = _make_gradient_squircle(s, (36, 138, 255), (0, 80, 214), radius_ratio=0.225)
    draw = ImageDraw.Draw(img)

    cx = s * 0.50
    cy = s * 0.50

    # Outer sleek white C-ring highway curve (open toward bottom-right)
    r_out = s * 0.345
    stroke = s * 0.072
    r_mid = r_out - stroke * 0.5
    bbox = [cx - r_out, cy - r_out, cx + r_out, cy + r_out]
    draw.arc(bbox, start=38, end=322, fill=(255, 255, 255, 255), width=int(stroke))
    cap_r = stroke * 0.5
    for deg in (38, 322):
        ang = math.radians(deg)
        kx = cx + r_mid * math.cos(ang)
        ky = cy + r_mid * math.sin(ang)
        draw.ellipse([kx - cap_r, ky - cap_r, kx + cap_r, ky + cap_r], fill=(255, 255, 255, 255))

    # Minimalist white car-cabin + navigation horizon inside the C-ring (iconic CarLife silhouette)
    # Cabin roof arch
    roof_y = cy - s * 0.03
    draw.rounded_rectangle(
        [cx - s * 0.165, roof_y - s * 0.095, cx + s * 0.165, roof_y + s * 0.035],
        radius=int(s * 0.055),
        fill=(255, 255, 255, 255),
    )
    # Windshield cutout in icon blue
    draw.rounded_rectangle(
        [cx - s * 0.115, roof_y - s * 0.062, cx + s * 0.115, roof_y + s * 0.015],
        radius=int(s * 0.03),
        fill=(18, 112, 236, 255),
    )
    # Lower body chassis bar
    body_y0 = cy - s * 0.015
    body_y1 = cy + s * 0.115
    draw.rounded_rectangle(
        [cx - s * 0.215, body_y0, cx + s * 0.215, body_y1],
        radius=int(s * 0.048),
        fill=(255, 255, 255, 255),
    )
    # Headlight accents in vivid cyan-blue
    hl_r = s * 0.030
    for hx in (cx - s * 0.13, cx + s * 0.13):
        draw.ellipse(
            [hx - hl_r, cy + s * 0.050 - hl_r, hx + hl_r, cy + s * 0.050 + hl_r],
            fill=(14, 118, 240, 255),
        )
    # Subtle wheels beneath chassis
    ww = s * 0.042
    for wx in (cx - s * 0.145, cx + s * 0.145):
        draw.rounded_rectangle(
            [wx - ww, body_y1 - s * 0.02, wx + ww, body_y1 + s * 0.055],
            radius=int(s * 0.02),
            fill=(255, 255, 255, 255),
        )

    return img.resize((size, size), Image.Resampling.LANCZOS)


def _build_settings_gear_icon(size: int) -> Any:
    """Precision 8-tooth titanium gear icon (4x supersampled) on sleek dark-slate squircle."""
    s = size * 4
    img = _make_gradient_squircle(s, (74, 85, 104), (39, 48, 63), radius_ratio=0.225)
    draw = ImageDraw.Draw(img)

    cx = s * 0.50
    cy = s * 0.50
    teeth = 8
    r_tip = s * 0.345
    r_body = s * 0.260
    r_hole = s * 0.115

    # Draw 8 symmetrical beveled gear teeth
    for i in range(teeth):
        base_ang = i * (2.0 * math.pi / teeth)
        a_root_half = 0.205
        a_tip_half = 0.130
        pts = [
            (cx + (r_body - s * 0.02) * math.cos(base_ang - a_root_half), cy + (r_body - s * 0.02) * math.sin(base_ang - a_root_half)),
            (cx + r_tip * math.cos(base_ang - a_tip_half), cy + r_tip * math.sin(base_ang - a_tip_half)),
            (cx + r_tip * math.cos(base_ang + a_tip_half), cy + r_tip * math.sin(base_ang + a_tip_half)),
            (cx + (r_body - s * 0.02) * math.cos(base_ang + a_root_half), cy + (r_body - s * 0.02) * math.sin(base_ang + a_root_half)),
        ]
        draw.polygon(pts, fill=(241, 245, 249, 255))

    # Main gear body circle
    draw.ellipse([cx - r_body, cy - r_body, cx + r_body, cy + r_body], fill=(241, 245, 249, 255))
    # Inner metallic shadow ring + center bore hole matching icon background
    r_ring = s * 0.165
    draw.ellipse([cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring], outline=(203, 213, 225, 255), width=int(s * 0.014))
    draw.ellipse([cx - r_hole, cy - r_hole, cx + r_hole, cy + r_hole], fill=(54, 64, 81, 255))

    return img.resize((size, size), Image.Resampling.LANCZOS)


class ClusterLauncherUI:
    """Minimalist 3-card Home + handlebar-friendly Settings UI for motorcycle clusters."""

    def __init__(
        self,
        state_store: StateStore,
        cluster_cfg: Optional[ClusterConfig] = None,
        on_state_updated: Optional[Callable[[RelayState], None]] = None,
        on_forget_phone: Optional[Callable[[], None]] = None,
        on_confirm_switch: Optional[Callable[[str], None]] = None,
        icon_path: str = "/var/lib/siqi/kove-badge.png",
        wifi_ssid: str = "KOVE",
        wifi_password: str = "12345678",
    ) -> None:
        self.state_store = state_store
        self.cluster_cfg = cluster_cfg or ClusterConfig()
        self.on_state_updated = on_state_updated
        self.on_forget_phone = on_forget_phone
        self.on_confirm_switch = on_confirm_switch
        self.icon_path = icon_path
        self.wifi_ssid = wifi_ssid
        self.wifi_password = wifi_password

        self._lock = threading.RLock()
        self._page = "home"  # "home" | "settings" | "guide_carplay" | "guide_carlife" | "confirm_switch"
        self._home_cursor = 0  # 0=CarPlay, 1=CarLife, 2=Settings
        self._settings_cursor = 0
        self._confirm_forget = False
        self._forget_done_notice = False
        self._switch_from: str = "carlife"
        self._switch_target: str = "carplay"
        self._switch_cursor: int = 0  # 0=confirm switch (default), 1=cancel
        self._connected_channel: Optional[str] = None  # "carplay" | "carlife" | None
        self._dirty = True
        self._cached_idr: Optional[bytes] = None
        self._idr_cache: collections.OrderedDict[tuple[Any, ...], bytes] = collections.OrderedDict()
        self._bg_cache: dict[tuple[int, int, int, int], Any] = {}
        self._enc_lock = threading.Lock()
        self._enc_cancel = threading.Event()
        self._enc_proc: Optional[subprocess.Popen[bytes]] = None
        self._has_rkmpp: Optional[bool] = None
        self._font_cache: dict[tuple[str, int], Any] = {}
        self._icon_cache: dict[tuple[str, int], Any] = {}

    @property
    def page(self) -> str:
        with self._lock:
            return self._page

    @property
    def cursor(self) -> int:
        with self._lock:
            if self._page == "home":
                return self._home_cursor
            if self._page == "confirm_switch":
                return self._switch_cursor
            return self._settings_cursor

    def set_connected_channel(self, channel: Optional[str]) -> None:
        clean = channel if channel in ("carplay", "carlife") else None
        with self._lock:
            if self._connected_channel != clean:
                self._connected_channel = clean
                self._dirty = True

    def show_confirm_switch(self, *, from_mode: str, target_mode: str) -> None:
        """Open dual-phone switch confirmation modal (default focus on 'Confirm' for 2-tap riding UX)."""
        with self._lock:
            self._switch_from = from_mode
            self._switch_target = target_mode
            self._switch_cursor = 0
            self._page = "confirm_switch"
            self._dirty = True

    def selected_item(self) -> HomeTab | SettingItem:
        with self._lock:
            if self._page == "home":
                return HOME_TABS[self._home_cursor]
            return SETTINGS_ITEMS[self._settings_cursor]

    def mark_dirty(self) -> None:
        with self._lock:
            self._dirty = True

    def show_home(self, cursor: int = 0) -> None:
        """Reset Launcher to the 3-card Home page (e.g. when returning from CarPlay KOVE icon)."""
        with self._lock:
            self._page = "home"
            self._home_cursor = cursor % len(HOME_TABS)
            self._confirm_forget = False
            self._forget_done_notice = False
            self._dirty = True

    def handle_action(self, action: KeyEventAction) -> bool:
        """Drive the 3-card Home, Connection Guide pages, Switch Confirmation & Settings subpage."""
        with self._lock:
            if self._page == "home":
                return self._handle_home_action(action)
            if self._page == "confirm_switch":
                return self._handle_confirm_switch_action(action)
            if self._page in ("guide_carplay", "guide_carlife"):
                return self._handle_guide_action(action)
            return self._handle_settings_action(action)

    def _handle_confirm_switch_action(self, action: KeyEventAction) -> bool:
        if action in (KeyEventAction.UP, KeyEventAction.DOWN, KeyEventAction.LEFT, KeyEventAction.RIGHT):
            self._switch_cursor = 1 - self._switch_cursor
            self._dirty = True
            return True
        if action == KeyEventAction.BACK_SHORT:
            self._page = "home"
            self._dirty = True
            return True
        if action == KeyEventAction.OK_SHORT:
            if self._switch_cursor == 1:
                self._page = "home"
                self._dirty = True
                return True
            target = self._switch_target
            self._page = "guide_carplay" if target == "carplay" else "guide_carlife"
            self._home_cursor = 0 if target == "carplay" else 1
            self._dirty = True
            if self.on_confirm_switch is not None:
                self.on_confirm_switch(target)
            else:
                updated = self.state_store.update(active_mode=target)
                if self.on_state_updated:
                    self.on_state_updated(updated)
            return True
        return False

    def _handle_guide_action(self, action: KeyEventAction) -> bool:
        if action in (KeyEventAction.BACK_SHORT, KeyEventAction.OK_SHORT):
            self._page = "home"
            self._dirty = True
            return True
        return False

    def _handle_home_action(self, action: KeyEventAction) -> bool:
        n = len(HOME_TABS)
        if action in (KeyEventAction.UP, KeyEventAction.LEFT):
            self._home_cursor = (self._home_cursor - 1) % n
            self._dirty = True
            return True
        if action in (KeyEventAction.DOWN, KeyEventAction.RIGHT):
            self._home_cursor = (self._home_cursor + 1) % n
            self._dirty = True
            return True
        if action == KeyEventAction.OK_SHORT:
            tab = HOME_TABS[self._home_cursor]
            if tab.key == "settings":
                self._page = "settings"
                self._settings_cursor = 0
                self._confirm_forget = False
                self._forget_done_notice = False
                self._dirty = True
                return True
            updated = self.state_store.update(active_mode=tab.key)
            self._page = "guide_carplay" if tab.key == "carplay" else "guide_carlife"
            self._dirty = True
            if self.on_state_updated:
                self.on_state_updated(updated)
            return True
        return False

    def _handle_settings_action(self, action: KeyEventAction) -> bool:
        n = len(SETTINGS_ITEMS)
        if action == KeyEventAction.BACK_SHORT:
            self._page = "home"
            self._confirm_forget = False
            self._forget_done_notice = False
            self._dirty = True
            return True
        if action in (KeyEventAction.UP, KeyEventAction.LEFT):
            self._settings_cursor = (self._settings_cursor - 1) % n
            self._confirm_forget = False
            self._forget_done_notice = False
            self._dirty = True
            return True
        if action in (KeyEventAction.DOWN, KeyEventAction.RIGHT):
            self._settings_cursor = (self._settings_cursor + 1) % n
            self._confirm_forget = False
            self._forget_done_notice = False
            self._dirty = True
            return True
        if action == KeyEventAction.OK_SHORT:
            item = SETTINGS_ITEMS[self._settings_cursor]
            st = self.state_store.snapshot()
            updated = st
            if item.key == "back_home":
                self._page = "home"
                self._confirm_forget = False
                self._forget_done_notice = False
                self._dirty = True
                return True
            if item.key == "video_mode":
                nxt_vm = "passthrough" if st.video_mode != "passthrough" else "transcode"
                updated = self.state_store.update(video_mode=nxt_vm)
            elif item.key == "auto_full":
                updated = self.state_store.update(auto_fullscreen_enabled=not st.auto_fullscreen_enabled)
            elif item.key == "headset":
                updated = self.state_store.update(headset_audio_default=not st.headset_audio_default)
            elif item.key == "night_mode":
                cycle_nm = ("auto", "night", "day")
                nxt_nm = (
                    cycle_nm[(cycle_nm.index(st.night_mode) + 1) % len(cycle_nm)]
                    if st.night_mode in cycle_nm
                    else "auto"
                )
                updated = self.state_store.update(night_mode=nxt_nm)
            elif item.key == "bike_profile":
                if st.bike_profile in BIKE_PROFILE_ORDER:
                    nxt_p = BIKE_PROFILE_ORDER[
                        (BIKE_PROFILE_ORDER.index(st.bike_profile) + 1) % len(BIKE_PROFILE_ORDER)
                    ]
                else:
                    nxt_p = BIKE_PROFILE_ORDER[0]
                meta = get_bike_profile_meta(nxt_p)
                updated = self.state_store.update(
                    bike_profile=meta.key,
                    cluster_protocol=meta.cluster_protocol,
                    viewport_top=meta.viewport_top,
                    viewport_height=meta.viewport_height,
                )
            elif item.key == "forget_phone":
                if not self._confirm_forget:
                    self._confirm_forget = True
                    self._forget_done_notice = False
                    self._dirty = True
                    return True
                updated = self.state_store.forget_phone()
                self._confirm_forget = False
                self._forget_done_notice = True
                if self.on_forget_phone:
                    self.on_forget_phone()
            self._dirty = True
            if self.on_state_updated:
                self.on_state_updated(updated)
            return True
        return False

    def render_rgb24(
        self,
        *,
        cluster_connected: bool = True,
        phone_status: str = "WAITING PHONE",
        bluetooth_ready: bool = True,
        show_bounds: bool = False,
    ) -> bytes:
        """Render exact 1280x640 RGB24 frame strictly inside viewport [top, top+vh)."""
        if HAS_PIL:
            img = self._render_pil_image(show_bounds=show_bounds)
            return img.tobytes()
        return self._render_fallback_rgb24()

    def render_png(
        self,
        *,
        cluster_connected: bool = True,
        phone_status: str = "WAITING PHONE",
        bluetooth_ready: bool = True,
        show_bounds: bool = False,
    ) -> bytes:
        """Render exact cluster idle UI as PNG (with optional preview crop lines)."""
        if HAS_PIL:
            img = self._render_pil_image(show_bounds=show_bounds)
            buf = io.BytesIO()
            img.save(buf, format="PNG", compress_level=4)
            return buf.getvalue()
        rgb = self._render_fallback_rgb24()
        return _encode_png_stdlib(
            self.cluster_cfg.cluster_width,
            self.cluster_cfg.cluster_height,
            rgb,
        )

    # ------------------------------------------------------------------
    # Minimalist High-DPI Pillow Renderer
    # ------------------------------------------------------------------

    def _get_font(self, size: int, *, latin_bold: bool = False) -> Any:
        key = ("latin" if latin_bold else "cjk", size)
        cached = self._font_cache.get(key)
        if cached is not None:
            return cached
        candidates = _LATIN_BOLD_CANDIDATES if latin_bold else _CJK_FONT_CANDIDATES
        font = None
        for path in candidates:
            if Path(path).exists():
                try:
                    font = ImageFont.truetype(path, size=size)
                    break
                except Exception:
                    continue
        if font is None:
            font = ImageFont.load_default()
        self._font_cache[key] = font
        return font

    def _get_icon(self, kind: str, size: int) -> Any:
        key = (kind, size)
        cached = self._icon_cache.get(key)
        if cached is not None:
            return cached
        if kind == "carplay":
            icon = _build_carplay_icon(size)
        elif kind == "carlife":
            icon = _build_carlife_icon(size)
        else:
            icon = _build_settings_gear_icon(size)
        self._icon_cache[key] = icon
        return icon

    def _get_backdrop(self, w: int, h: int, top: int, vh: int) -> Any:
        key = (w, h, top, vh)
        cached = self._bg_cache.get(key)
        if cached is not None:
            return cached.copy()
        bg = Image.new("RGB", (w, h), (0, 0, 0))
        draw = ImageDraw.Draw(bg)
        for dy in range(vh):
            t = dy / max(1, vh - 1)
            c = int(7 + t * 6)
            draw.line([(0, top + dy), (w - 1, top + dy)], fill=(c, c + 2, c + 7))
        self._bg_cache[key] = bg
        return bg.copy()

    @staticmethod
    def _home_cache_key(
        home_cursor: int,
        connected_channel: Optional[str],
        state: RelayState,
    ) -> tuple[Any, ...]:
        # When a phone channel is connected, _draw_home_cards ignores state.active_mode, so normalizing
        # effective_mode to connected_channel ensures instant cache HIT even after dual-phone switches!
        effective_mode = connected_channel if connected_channel is not None else state.active_mode
        return (
            "home",
            home_cursor,
            connected_channel,
            effective_mode,
            state.bike_profile,
            state.viewport_top,
            state.viewport_height,
        )

    @staticmethod
    def _confirm_switch_cache_key(
        switch_from: str,
        switch_target: str,
        switch_cursor: int,
        state: RelayState,
    ) -> tuple[Any, ...]:
        return (
            "confirm_switch",
            switch_from,
            switch_target,
            switch_cursor,
            state.bike_profile,
            state.viewport_top,
            state.viewport_height,
        )

    @staticmethod
    def _guide_cache_key(page: str, state: RelayState) -> tuple[Any, ...]:
        return (
            page,
            state.box_name,
            state.wifi_password,
            state.has_paired_phone,
            state.bike_profile,
            state.viewport_top,
            state.viewport_height,
        )

    @staticmethod
    def _settings_cache_key(
        settings_cursor: int,
        confirm_forget: bool,
        forget_done_notice: bool,
        state: RelayState,
    ) -> tuple[Any, ...]:
        return (
            "settings",
            settings_cursor,
            confirm_forget,
            forget_done_notice,
            state.active_mode,
            state.video_mode,
            state.auto_fullscreen_enabled,
            state.headset_audio_default,
            state.night_mode,
            state.night_start,
            state.night_end,
            state.bike_profile,
            state.viewport_top,
            state.viewport_height,
        )

    def _render_state_key(self, state: RelayState) -> tuple[Any, ...]:
        with self._lock:
            if self._page == "home":
                return self._home_cache_key(self._home_cursor, self._connected_channel, state)
            if self._page == "confirm_switch":
                return self._confirm_switch_cache_key(
                    self._switch_from,
                    self._switch_target,
                    self._switch_cursor,
                    state,
                )
            if self._page in ("guide_carplay", "guide_carlife"):
                return self._guide_cache_key(self._page, state)
            return self._settings_cache_key(
                self._settings_cursor,
                self._confirm_forget,
                self._forget_done_notice,
                state,
            )

    def get_cached_idr(self) -> Optional[bytes]:
        """O(1) non-blocking RAM cache lookup for instant inline cluster push on keypress."""
        state = self.state_store.snapshot()
        key = self._render_state_key(state)
        with self._lock:
            cached = self._idr_cache.get(key)
            if cached is not None:
                self._idr_cache.move_to_end(key)
                self._cached_idr = cached
                self._dirty = False
            return cached

    def _render_pil_image(self, *, show_bounds: bool) -> Any:
        state = self.state_store.snapshot()
        w = self.cluster_cfg.cluster_width
        h = self.cluster_cfg.cluster_height
        top = max(0, min(h - 200, state.viewport_top))
        vh = max(200, min(h - top, state.viewport_height))
        bottom = top + vh

        img = self._get_backdrop(w, h, top, vh)
        draw = ImageDraw.Draw(img)

        with self._lock:
            page = self._page
            home_cur = self._home_cursor
            set_cur = self._settings_cursor
            confirm_forget = self._confirm_forget
            forget_done = self._forget_done_notice
            connected_ch = self._connected_channel
            sw_from = self._switch_from
            sw_target = self._switch_target
            sw_cur = self._switch_cursor

        if page == "home":
            self._draw_home_cards(img, draw, w, top, vh, home_cur, state, connected_ch)
        elif page == "confirm_switch":
            self._draw_confirm_switch_page(img, draw, w, top, vh, sw_from, sw_target, sw_cur, state)
        elif page in ("guide_carplay", "guide_carlife"):
            self._draw_guide_page(img, draw, w, top, vh, page, state)
        else:
            self._draw_settings_page(img, draw, w, top, vh, set_cur, state, confirm_forget, forget_done)

        if show_bounds:
            f_small = self._get_font(14)
            if top > 0:
                draw.rectangle([0, 0, w - 1, top - 1], fill=(18, 12, 16))
                for sx in range(0, w, 24):
                    draw.line([(sx, top - 1), (min(w - 1, sx + 12), top - 1)], fill=(239, 68, 68), width=2)
                lbl = f"▲ 顶部仪表遮挡区 (0 ~ {top}px，实车纯黑)"
                tw = int(draw.textlength(lbl, font=f_small))
                draw.text(((w - tw) // 2, max(4, top // 2 - 8)), lbl, font=f_small, fill=(248, 113, 113))
            if bottom < h:
                draw.rectangle([0, bottom, w - 1, h - 1], fill=(18, 12, 16))
                for sx in range(0, w, 24):
                    draw.line([(sx, bottom), (min(w - 1, sx + 12), bottom)], fill=(239, 68, 68), width=2)
                lbl = f"▼ 底部仪表遮挡区 ({bottom} ~ {h}px，实车纯黑)"
                tw = int(draw.textlength(lbl, font=f_small))
                draw.text(((w - tw) // 2, bottom + max(4, (h - bottom) // 2 - 8)), lbl, font=f_small, fill=(248, 113, 113))
            # Preview guide for Kove 450RR SiQi floating ECO/Gear widget on right edge (EasyConn trims have none)
            meta = get_bike_profile_meta(state.bike_profile)
            if meta.avoid_right_gear_badge and top > 0:
                gx0, gy0, gx1, gy1 = 1012, top + 170, 1192, top + 346
                draw.rounded_rectangle([gx0, gy0, gx1, gy1], radius=14, outline=(245, 158, 11), width=2)
                glbl1 = "ECO / 档位"
                glbl2 = "思骑浮窗避让区"
                g1w = int(draw.textlength(glbl1, font=f_small))
                g2w = int(draw.textlength(glbl2, font=f_small))
                draw.text(((gx0 + gx1 - g1w) // 2, (gy0 + gy1) // 2 - 18), glbl1, font=f_small, fill=(251, 191, 36))
                draw.text(((gx0 + gx1 - g2w) // 2, (gy0 + gy1) // 2 + 4), glbl2, font=f_small, fill=(251, 191, 36))

        return img

    def _draw_home_cards(
        self,
        img: Any,
        draw: Any,
        w: int,
        top: int,
        vh: int,
        cur: int,
        state: RelayState,
        connected_channel: Optional[str] = None,
    ) -> None:
        """Draw ONLY the 3 big icon cards: CarPlay, CarLife, Settings (large riding-readable fonts)."""
        # Only SiQi Kove 450RR has the right-side floating ECO/Gear badge; EasyConn trims use full width
        meta = get_bike_profile_meta(state.bike_profile)
        if meta.avoid_right_gear_badge and top > 0:
            card_w = 304
            gap = 24
            x_start = 34
        else:
            card_w = 368
            gap = 38
            x_start = (w - (card_w * 3 + gap * 2)) // 2

        card_h = min(400, vh - 46)
        y_center = top + vh // 2

        icon_size = min(172, int(card_h * 0.44))
        f_latin = self._get_font(46, latin_bold=True)
        f_cjk = self._get_font(46)
        f_badge = self._get_font(20)

        for idx, tab in enumerate(HOME_TABS):
            is_sel = idx == cur
            is_connected = connected_channel == tab.key
            is_active = is_connected or (connected_channel is None and tab.key == state.active_mode)
            x0 = x_start + idx * (card_w + gap)
            y_lift = -8 if is_sel else 0
            y0 = y_center - card_h // 2 + y_lift
            x1 = x0 + card_w
            y1 = y0 + card_h

            if is_sel:
                draw.rounded_rectangle(
                    [x0 - 5, y0 - 5, x1 + 5, y1 + 5],
                    radius=32,
                    outline=(56, 189, 248),
                    width=3,
                )
                fill_rgb = (22, 34, 54)
                outline_rgb = (224, 242, 254)
                outline_w = 3
            else:
                fill_rgb = (15, 20, 30)
                outline_rgb = (34, 44, 62)
                outline_w = 2

            draw.rounded_rectangle(
                [x0, y0, x1, y1],
                radius=28,
                fill=fill_rgb,
                outline=outline_rgb,
                width=outline_w,
            )

            # Live connected badge or active-mode dot in top-right of CarPlay / CarLife card
            if is_connected:
                badge = "已连接"
                bw = int(draw.textlength(badge, font=f_badge)) + 28
                bx1 = x1 - 18
                bx0 = bx1 - bw
                by0 = y0 + 18
                by1 = by0 + 34
                draw.rounded_rectangle(
                    [bx0, by0, bx1, by1],
                    radius=17,
                    fill=(16, 62, 42),
                    outline=(52, 211, 102),
                    width=2,
                )
                draw.ellipse([bx0 + 10, by0 + 12, bx0 + 20, by0 + 22], fill=(52, 211, 102))
                draw.text((bx0 + 24, by0 + 5), badge, font=f_badge, fill=(134, 239, 172))
            elif is_active:
                dot_x = x1 - 28
                dot_y = y0 + 28
                dot_color = (52, 211, 102) if tab.key == "carplay" else (56, 189, 248)
                draw.ellipse([dot_x - 8, dot_y - 8, dot_x + 8, dot_y + 8], fill=dot_color)

            # Large centered official / gear icon
            icon = self._get_icon(tab.key, icon_size)
            ix = (x0 + x1 - icon_size) // 2
            iy = y0 + int((card_h - icon_size) * 0.28)
            img.paste(icon, (ix, iy), icon)

            # Bold large centered title directly beneath icon
            font = f_cjk if tab.key == "settings" else f_latin
            tw = int(draw.textlength(tab.title, font=font))
            tx = (x0 + x1 - tw) // 2
            ty = iy + icon_size + 28
            text_color = (255, 255, 255) if is_sel else (206, 216, 232)
            draw.text((tx, ty), tab.title, font=font, fill=text_color)

    def _draw_confirm_switch_page(
        self,
        img: Any,
        draw: Any,
        w: int,
        top: int,
        vh: int,
        from_mode: str,
        target_mode: str,
        cur: int,
        state: RelayState,
    ) -> None:
        """Glove-friendly modal asking to disconnect current phone and auto-connect the target phone."""
        meta = get_bike_profile_meta(state.bike_profile)
        if meta.avoid_right_gear_badge and top > 0:
            area_x0, area_x1 = 42, 994
        else:
            area_x0, area_x1 = 80, w - 80

        is_to_cp = target_mode == "carplay"
        compact = vh < 540
        card_w = min(820, area_x1 - area_x0 - 20)
        card_h = min(388 if compact else 430, vh - 36)
        cx = (area_x0 + area_x1) // 2
        cy = top + vh // 2
        x0 = cx - card_w // 2
        y0 = cy - card_h // 2
        x1 = x0 + card_w
        y1 = y0 + card_h

        accent = (52, 211, 102) if is_to_cp else (56, 189, 248)
        accent_bg = (16, 62, 42) if is_to_cp else (18, 50, 84)

        # Elevated modal card with soft accent halo
        draw.rounded_rectangle(
            [x0 - 3, y0 - 3, x1 + 3, y1 + 3],
            radius=30,
            outline=(38, 66, 98),
            width=2,
        )
        draw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=28,
            fill=(16, 24, 38),
            outline=(72, 102, 138),
            width=2,
        )

        # Top row: target icon + title + clear 2-line explanation
        icon_size = 96 if compact else 112
        icon = self._get_icon("carplay" if is_to_cp else "carlife", icon_size)
        ix = x0 + 44
        iy = y0 + (44 if compact else 56)
        img.paste(icon, (ix, iy), icon)

        f_title = self._get_font(36 if compact else 42)
        f_body = self._get_font(24 if compact else 28)
        f_btn = self._get_font(28 if compact else 32)
        f_hint = self._get_font(19 if compact else 22)

        tx = ix + icon_size + 32
        from_label = "CarLife" if from_mode == "carlife" else "CarPlay"
        to_label = "CarPlay" if is_to_cp else "CarLife"
        phone_label = "已配对的 iPhone" if is_to_cp else "已配对的安卓手机"

        draw.text((tx, iy + 2), f"切换至 {to_label}？", font=f_title, fill=(248, 250, 252))
        draw.text((tx, iy + (54 if compact else 64)), f"将主动断开当前 {from_label} 连接", font=f_body, fill=(203, 213, 225))
        draw.text((tx, iy + (90 if compact else 104)), f"并自动寻找连接{phone_label}", font=f_body, fill=accent)

        # Two large side-by-side focusable buttons: [确认切换]  [取消]
        btn_y0 = y1 - (138 if compact else 154)
        btn_y1 = btn_y0 + (72 if compact else 82)
        btn_gap = 28
        btn_w = (card_w - 88 - btn_gap) // 2
        buttons = [
            (0, f"确认切换 {to_label}"),
            (1, "取消"),
        ]
        for idx, label in buttons:
            bx0 = x0 + 44 + idx * (btn_w + btn_gap)
            bx1 = bx0 + btn_w
            is_sel = idx == cur
            if is_sel:
                fill_b = accent_bg if idx == 0 else (34, 46, 66)
                out_b = accent if idx == 0 else (186, 230, 253)
                out_w = 3
                txt_c = (255, 255, 255)
            else:
                fill_b = (22, 30, 44)
                out_b = (48, 62, 84)
                out_w = 2
                txt_c = (160, 174, 194)
            draw.rounded_rectangle([bx0, btn_y0, bx1, btn_y1], radius=20, fill=fill_b, outline=out_b, width=out_w)
            lw = int(draw.textlength(label, font=f_btn))
            draw.text(
                ((bx0 + bx1 - lw) // 2, (btn_y0 + btn_y1) // 2 - (16 if compact else 18)),
                label,
                font=f_btn,
                fill=txt_c,
            )

        # Bottom hint bar
        hint = "▲▼ 选择 · OK 确认 · 返回键取消"
        hw = int(draw.textlength(hint, font=f_hint))
        draw.text((cx - hw // 2, y1 - (42 if compact else 46)), hint, font=f_hint, fill=(140, 156, 180))

    def _draw_guide_page(
        self,
        img: Any,
        draw: Any,
        w: int,
        top: int,
        vh: int,
        page: str,
        state: RelayState,
    ) -> None:
        """Large-font minimalist connection tutorial shown when tapping CarPlay / CarLife while disconnected."""
        meta = get_bike_profile_meta(state.bike_profile)
        if meta.avoid_right_gear_badge and top > 0:
            x0 = 42
            x1 = 994
        else:
            x0 = 72
            x1 = w - 72

        is_cp = page == "guide_carplay"
        compact = vh < 540
        f_title = self._get_font(32 if compact else 36)
        f_hint = self._get_font(19 if compact else 22)
        f_step_num = self._get_font(24 if compact else 28, latin_bold=True)
        f_step = self._get_font(27 if compact else 31)
        f_sub = self._get_font(21 if compact else 24)
        f_btn = self._get_font(24 if compact else 28)

        accent = (52, 211, 102) if is_cp else (56, 189, 248)
        accent_bg = (16, 56, 40) if is_cp else (16, 46, 76)

        # Header with vector back chevron
        hdr_y = top + (12 if compact else 22)
        chev_x = x0 + 16
        chev_cy = hdr_y + (17 if compact else 19)
        draw.line(
            [(chev_x, chev_cy - 10), (chev_x - 10, chev_cy), (chev_x, chev_cy + 10)],
            fill=(148, 163, 184),
            width=3,
            joint="curve",
        )
        title = "连接 Apple CarPlay" if is_cp else "连接 CarLife"
        draw.text((x0 + 30, hdr_y), title, font=f_title, fill=(248, 250, 252))
        hint = "连上后自动跳转 · 返回键回主页"
        hw = int(draw.textlength(hint, font=f_hint))
        draw.text((x1 - hw - 4, hdr_y + 10), hint, font=f_hint, fill=(148, 163, 184))

        # Left icon badge card + right 3 large step rows
        body_y0 = top + (66 if compact else 88)
        body_y1 = top + vh - (68 if compact else 82)
        icon_col_w = 216 if compact else 250
        lx0, lx1 = x0, x0 + icon_col_w
        draw.rounded_rectangle(
            [lx0, body_y0, lx1, body_y1],
            radius=24,
            fill=(15, 22, 34),
            outline=(36, 48, 68),
            width=2,
        )
        icon_size = 128 if compact else 152
        icon = self._get_icon("carplay" if is_cp else "carlife", icon_size)
        ix = (lx0 + lx1 - icon_size) // 2
        iy = body_y0 + (28 if compact else 42)
        img.paste(icon, (ix, iy), icon)

        if state.has_paired_phone:
            badge_txt = "正在回连 iPhone" if is_cp else "正在回连安卓"
        else:
            badge_txt = "等待蓝牙连入" if is_cp else "等待 Wi-Fi 连入"
        bw = int(draw.textlength(badge_txt, font=f_sub)) + 26
        bx0 = (lx0 + lx1 - bw) // 2
        by0 = iy + icon_size + (22 if compact else 30)
        by1 = min(body_y1 - 14, by0 + (42 if compact else 48))
        draw.rounded_rectangle([bx0, by0, bx0 + bw, by1], radius=(by1 - by0) // 2, fill=accent_bg, outline=accent, width=2)
        draw.text((bx0 + 13, (by0 + by1) // 2 - (11 if compact else 13)), badge_txt, font=f_sub, fill=accent)

        rx0 = lx1 + 20
        rx1 = x1
        box_name = state.box_name or self.wifi_ssid
        wifi_pwd = state.wifi_password or self.wifi_password
        if is_cp:
            steps = [
                ("1", f"手机打开蓝牙，配对「{box_name}」", "靠近车头或确认蓝牙已开启"),
                ("2", "弹窗点击「配对」→「使用 CarPlay」", "首次配对需在 iPhone 确认一次"),
                ("3", "连接成功后自动进入 CarPlay", "后续骑行靠近即可自动回连"),
            ]
        else:
            steps = [
                ("1", f"手机连 5G Wi-Fi「{box_name}」", f"热点密码：{wifi_pwd}"),
                ("2", "打开安卓手机自带车联，选 CarLife 通道", "支持小米 CarWith / OPPO Car+ / vivo Jovi 等"),
                ("3", "点击无线连接，连上自动进画面", "后续骑行靠近即可自动回连"),
            ]

        gap = 12 if compact else 16
        step_h = (body_y1 - body_y0 - gap * 2) // 3
        for idx, (num, main_txt, sub_txt) in enumerate(steps):
            sy0 = body_y0 + idx * (step_h + gap)
            sy1 = sy0 + step_h
            draw.rounded_rectangle(
                [rx0, sy0, rx1, sy1],
                radius=18,
                fill=(18, 26, 40),
                outline=(42, 58, 84),
                width=2,
            )
            nr = 21 if compact else 24
            ncx = rx0 + 34
            ncy = (sy0 + sy1) // 2
            draw.ellipse([ncx - nr, ncy - nr, ncx + nr, ncy + nr], fill=accent_bg, outline=accent, width=2)
            nw = int(draw.textlength(num, font=f_step_num))
            draw.text((ncx - nw // 2, ncy - (13 if compact else 15)), num, font=f_step_num, fill=accent)

            tx = rx0 + 72
            draw.text((tx, sy0 + (14 if compact else 20)), main_txt, font=f_step, fill=(248, 250, 252))
            draw.text((tx, sy0 + (52 if compact else 64)), sub_txt, font=f_sub, fill=(148, 163, 184))

        # Bottom focused return pill (OK or BACK returns to Home)
        btn_y0 = body_y1 + (12 if compact else 16)
        btn_y1 = top + vh - (10 if compact else 16)
        btn_txt = "按 OK 或 返回键 回到主界面"
        btn_w = int(draw.textlength(btn_txt, font=f_btn)) + 54
        btn_x0 = (x0 + x1 - btn_w) // 2
        draw.rounded_rectangle(
            [btn_x0, btn_y0, btn_x0 + btn_w, btn_y1],
            radius=(btn_y1 - btn_y0) // 2,
            fill=(24, 52, 88),
            outline=(56, 189, 248),
            width=3,
        )
        draw.text(
            (btn_x0 + 27, (btn_y0 + btn_y1) // 2 - (13 if compact else 15)),
            btn_txt,
            font=f_btn,
            fill=(255, 255, 255),
        )

    def _draw_settings_page(
        self,
        img: Any,
        draw: Any,
        w: int,
        top: int,
        vh: int,
        cur: int,
        state: RelayState,
        confirm_forget: bool,
        forget_done: bool,
    ) -> None:
        """Large-font glove-friendly Settings list (avoids right ECO/Gear widget on SiQi 450RR only)."""
        meta = get_bike_profile_meta(state.bike_profile)
        if meta.avoid_right_gear_badge and top > 0:
            x0 = 42
            x1 = 994
        else:
            x0 = 72
            x1 = w - 72

        compact = vh < 540
        f_title = self._get_font(30 if compact else 36)
        f_row = self._get_font(25 if compact else 30)
        f_val = self._get_font(21 if compact else 25)
        f_hint = self._get_font(18 if compact else 21)

        # Clean top header with crisp vector back chevron (font-independent)
        hdr_y = top + (8 if compact else 18)
        chev_x = x0 + 16
        chev_cy = hdr_y + (16 if compact else 19)
        draw.line(
            [(chev_x, chev_cy - 10), (chev_x - 10, chev_cy), (chev_x, chev_cy + 10)],
            fill=(148, 163, 184),
            width=3,
            joint="curve",
        )
        draw.text((x0 + 30, hdr_y), "设置", font=f_title, fill=(248, 250, 252))
        hint = "▲▼ 选择 · OK 切换 · 返回退出"
        hw = int(draw.textlength(hint, font=f_hint))
        draw.text((x1 - hw - 4, hdr_y + 9), hint, font=f_hint, fill=(140, 156, 180))

        list_y0 = top + (50 if compact else 72)
        list_y1 = top + vh - (6 if compact else 18)
        n = len(SETTINGS_ITEMS)
        gap = 4 if compact else 8
        row_h = max(42, (list_y1 - list_y0 - gap * (n - 1)) // n)

        video_names = {"transcode": "1:1 矫正", "passthrough": "极速直传"}
        night_names = {
            "auto": f"自动 {state.night_start}~{state.night_end}",
            "night": "始终夜间",
            "day": "始终白天",
        }

        for idx, item in enumerate(SETTINGS_ITEMS):
            ry0 = list_y0 + idx * (row_h + gap)
            ry1 = min(list_y1, ry0 + row_h)
            is_sel = idx == cur

            if is_sel:
                fill_rgb = (24, 52, 88)
                out_rgb = (56, 189, 248)
                out_w = 3
            else:
                fill_rgb = (15, 20, 30)
                out_rgb = (32, 42, 60)
                out_w = 1

            draw.rounded_rectangle([x0, ry0, x1, ry1], radius=13, fill=fill_rgb, outline=out_rgb, width=out_w)
            if is_sel:
                draw.rounded_rectangle([x0 + 4, ry0 + 8, x0 + 11, ry1 - 8], radius=4, fill=(56, 189, 248))

            cy = (ry0 + ry1) // 2
            tx = x0 + 28
            draw.text(
                (tx, cy - (13 if compact else 16)),
                item.title,
                font=f_row,
                fill=(255, 255, 255) if is_sel else (222, 230, 242),
            )

            # Right value badge (sized for instant glance readability)
            val_txt = ""
            v_bg = (24, 34, 52)
            v_fg = (170, 186, 208)
            v_out = (58, 76, 102)

            if item.key == "video_mode":
                val_txt = video_names.get(state.video_mode, state.video_mode)
                if state.video_mode == "passthrough":
                    v_bg, v_fg, v_out = (18, 62, 44), (74, 222, 128), (34, 197, 94)
                else:
                    v_bg, v_fg, v_out = (16, 48, 72), (125, 211, 252), (56, 189, 248)
            elif item.key == "auto_full":
                on = state.auto_fullscreen_enabled
                val_txt = "已开启" if on else "已关闭"
                if on:
                    v_bg, v_fg, v_out = (18, 62, 44), (74, 222, 128), (34, 197, 94)
            elif item.key == "headset":
                on = state.headset_audio_default
                val_txt = "已开启" if on else "已关闭"
                if on:
                    v_bg, v_fg, v_out = (18, 62, 44), (74, 222, 128), (34, 197, 94)
            elif item.key == "night_mode":
                val_txt = night_names.get(state.night_mode, state.night_mode)
                if state.night_mode == "night":
                    v_bg, v_fg, v_out = (38, 32, 74), (196, 181, 253), (139, 92, 246)
                elif state.night_mode == "day":
                    v_bg, v_fg, v_out = (68, 52, 20), (253, 224, 71), (234, 179, 8)
                else:
                    v_bg, v_fg, v_out = (16, 48, 72), (125, 211, 252), (56, 189, 248)
            elif item.key == "bike_profile":
                val_txt = meta.short_label
                v_bg, v_fg, v_out = (24, 36, 56), (226, 232, 240), (78, 94, 118)
            elif item.key == "forget_phone":
                if confirm_forget:
                    val_txt = "再按 OK 确认"
                    v_bg, v_fg, v_out = (78, 24, 28), (254, 180, 180), (239, 68, 68)
                elif forget_done:
                    val_txt = "已清除"
                    v_bg, v_fg, v_out = (18, 62, 44), (74, 222, 128), (34, 197, 94)
                else:
                    val_txt = "按 OK 清除"
            elif item.key == "back_home":
                val_txt = "返回"

            vw = int(draw.textlength(val_txt, font=f_val)) + 28
            bx1 = x1 - 16
            bx0 = bx1 - vw
            pill_half = min(18 if compact else 22, max(14, (ry1 - ry0) // 2 - 4))
            by0 = cy - pill_half
            by1 = cy + pill_half
            draw.rounded_rectangle([bx0, by0, bx1, by1], radius=pill_half, fill=v_bg, outline=v_out, width=2)
            draw.text((bx0 + 14, cy - (11 if compact else 13)), val_txt, font=f_val, fill=v_fg)

    # ------------------------------------------------------------------
    # Zero-Dependency Fallback (macOS / hosts without Pillow)
    # ------------------------------------------------------------------

    def _render_fallback_rgb24(self) -> bytes:
        state = self.state_store.snapshot()
        w = self.cluster_cfg.cluster_width
        h = self.cluster_cfg.cluster_height
        top = max(0, min(h - 200, state.viewport_top))
        vh = max(200, min(h - top, state.viewport_height))
        bottom = min(h, top + vh)

        fb = bytearray(w * h * 3)
        bg_row = bytes([10, 12, 18]) * w
        for y in range(top, bottom):
            start = y * w * 3
            fb[start : start + w * 3] = bg_row

        with self._lock:
            cur = self._home_cursor

        card_w = 340
        card_h = min(300, vh - 80)
        gap = 46
        x_start = (w - (card_w * 3 + gap * 2)) // 2
        y0 = top + (vh - card_h) // 2
        colors = [(52, 211, 102), (36, 138, 255), (148, 163, 184)]

        for idx in range(3):
            x0 = x_start + idx * (card_w + gap)
            bg = (30, 50, 82) if idx == cur else (18, 24, 36)
            self._fill_rect(fb, w, x0, y0, card_w, card_h, bg)
            # Centered icon placeholder block
            self._fill_rect(fb, w, x0 + (card_w - 110) // 2, y0 + 55, 110, 110, colors[idx])
        return bytes(fb)

    def close_encoder(self) -> None:
        """Non-blocking immediate stop of persistent launcher ffmpeg (never deadlocks caller!)."""
        self._enc_cancel.set()
        proc = self._enc_proc
        self._enc_proc = None
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass

    def prewarm_home_cache(self) -> None:
        """Pre-encode Home tabs, Guide pages, and Settings rows in background (<0.1ms press response)."""
        self.prewarm_all_cache()

    def prewarm_all_cache(
        self,
        should_stop: Optional[Callable[[], bool]] = None,
        *,
        pace_s: float = 0.0,
        essential_only: bool = False,
    ) -> None:
        """Pre-warm Connected Home + Switch Confirm + Idle Home + Guides (+ Settings) bursts into RAM."""
        if not shutil.which("ffmpeg"):
            return
        state = self.state_store.snapshot()
        with self._lock:
            orig_page = self._page
            orig_home = self._home_cursor
            orig_conn = self._connected_channel
        warmed = 0

        def _pace() -> bool:
            if pace_s <= 0.0:
                return bool(should_stop and should_stop())
            rem = pace_s
            while rem > 0.0:
                if should_stop and should_stop():
                    return True
                sl = min(0.05, rem)
                time.sleep(sl)
                rem -= sl
            return bool(should_stop and should_stop())

        try:
            # 1. Highest priority: Connected Home frames (CarPlay/CarLife KOVE return + 1-tap switch cursor)
            #    plus idle Home tabs, so returning from CarPlay/CarLife to Home is ALWAYS <5ms cache=HIT!
            home_targets: list[tuple[int, Optional[str]]] = [
                (0, "carplay"),
                (1, "carplay"),
                (2, "carplay"),
                (1, "carlife"),
                (0, "carlife"),
                (2, "carlife"),
            ]
            home_targets.extend((idx, None) for idx in range(len(HOME_TABS)))
            for idx, conn_ch in home_targets:
                if should_stop and should_stop():
                    return
                key = self._home_cache_key(idx, conn_ch, state)
                with self._lock:
                    if key in self._idr_cache:
                        continue
                rgb = self._render_home_cursor_rgb24(idx, state, connected_channel=conn_ch)
                idr = self._encode_rgb_to_idr(rgb)
                if idr:
                    warmed += 1
                    with self._lock:
                        self._put_idr_cache_locked(key, idr)
                        if orig_page == "home" and idx == orig_home and conn_ch == orig_conn:
                            self._cached_idr = idr
                            self._dirty = False
                    if _pace():
                        return

            # 2. Pre-warm dual-phone confirm_switch popups (default cursor=0 'Confirm Switch')
            for sw_from, sw_target in (("carplay", "carlife"), ("carlife", "carplay")):
                if should_stop and should_stop():
                    return
                key = self._confirm_switch_cache_key(sw_from, sw_target, 0, state)
                with self._lock:
                    if key in self._idr_cache:
                        continue
                rgb = self._render_confirm_switch_rgb24(sw_from, sw_target, 0, state)
                idr = self._encode_rgb_to_idr(rgb)
                if idr:
                    warmed += 1
                    with self._lock:
                        self._put_idr_cache_locked(key, idr)
                    if _pace():
                        return

            # 3. Pre-warm CarPlay & CarLife connection guide pages (exact key match!)
            for gpage in ("guide_carplay", "guide_carlife"):
                if should_stop and should_stop():
                    return
                key = self._guide_cache_key(gpage, state)
                with self._lock:
                    if key in self._idr_cache:
                        continue
                rgb = self._render_guide_rgb24(gpage, state)
                idr = self._encode_rgb_to_idr(rgb)
                if idr:
                    warmed += 1
                    with self._lock:
                        self._put_idr_cache_locked(key, idr)
                    if _pace():
                        return

            # 4. Pre-warm all Settings rows when idle (skipped in essential_only background mode)
            if not essential_only:
                for idx in range(len(SETTINGS_ITEMS)):
                    if should_stop and should_stop():
                        return
                    key = self._settings_cache_key(idx, False, False, state)
                    with self._lock:
                        if key in self._idr_cache:
                            continue
                    rgb = self._render_settings_cursor_rgb24(idx, state)
                    idr = self._encode_rgb_to_idr(rgb)
                    if idr:
                        warmed += 1
                        with self._lock:
                            self._put_idr_cache_locked(key, idr)
                        if _pace():
                            return
            if warmed:
                logger.info(
                    "Pre-warmed %d Launcher 5-frame flush bursts (%s)",
                    warmed,
                    "Connected Home + Switch + Guides" if essential_only else "Home + Connected Home + Switch + Guides + Settings",
                )
        except Exception as exc:
            logger.debug("Launcher prewarm skipped: %s", exc)

    def _render_confirm_switch_rgb24(
        self,
        from_mode: str,
        target_mode: str,
        cur: int,
        state: RelayState,
    ) -> bytes:
        if not HAS_PIL:
            return self._render_fallback_rgb24()
        w = self.cluster_cfg.cluster_width
        h = self.cluster_cfg.cluster_height
        top = max(0, min(h - 200, state.viewport_top))
        vh = max(200, min(h - top, state.viewport_height))
        img = self._get_backdrop(w, h, top, vh)
        draw = ImageDraw.Draw(img)
        self._draw_confirm_switch_page(img, draw, w, top, vh, from_mode, target_mode, cur, state)
        return img.tobytes()

    def _render_guide_rgb24(self, page: str, state: RelayState) -> bytes:
        if not HAS_PIL:
            return self._render_fallback_rgb24()
        w = self.cluster_cfg.cluster_width
        h = self.cluster_cfg.cluster_height
        top = max(0, min(h - 200, state.viewport_top))
        vh = max(200, min(h - top, state.viewport_height))
        img = self._get_backdrop(w, h, top, vh)
        draw = ImageDraw.Draw(img)
        self._draw_guide_page(img, draw, w, top, vh, page, state)
        return img.tobytes()

    def _render_home_cursor_rgb24(
        self,
        home_cur: int,
        state: RelayState,
        *,
        connected_channel: Optional[str] = None,
    ) -> bytes:
        if not HAS_PIL:
            return self._render_fallback_rgb24()
        w = self.cluster_cfg.cluster_width
        h = self.cluster_cfg.cluster_height
        top = max(0, min(h - 200, state.viewport_top))
        vh = max(200, min(h - top, state.viewport_height))
        img = self._get_backdrop(w, h, top, vh)
        draw = ImageDraw.Draw(img)
        self._draw_home_cards(img, draw, w, top, vh, home_cur, state, connected_channel)
        return img.tobytes()

    def _render_settings_cursor_rgb24(self, set_cur: int, state: RelayState) -> bytes:
        if not HAS_PIL:
            return self._render_fallback_rgb24()
        w = self.cluster_cfg.cluster_width
        h = self.cluster_cfg.cluster_height
        top = max(0, min(h - 200, state.viewport_top))
        vh = max(200, min(h - top, state.viewport_height))
        img = self._get_backdrop(w, h, top, vh)
        draw = ImageDraw.Draw(img)
        self._draw_settings_page(img, draw, w, top, vh, set_cur, state, False, False)
        return img.tobytes()

    def _put_idr_cache_locked(self, key: tuple[Any, ...], idr: bytes) -> None:
        self._idr_cache[key] = idr
        self._idr_cache.move_to_end(key)
        while len(self._idr_cache) > 64:
            self._idr_cache.popitem(last=False)

    def _encode_via_persistent_pipe(self, ffmpeg: str, rgb: bytes) -> Optional[bytes]:
        """Encode 1 IDR + 4 tiny sequential skip P-frames via persistent pipe to flush cluster DPB immediately."""
        w = self.cluster_cfg.cluster_width
        h = self.cluster_cfg.cluster_height
        burst = _LAUNCHER_BURST_FRAMES
        with self._enc_lock:
            self._enc_cancel.clear()
            proc = self._enc_proc
            if proc is None or proc.poll() is not None:
                cmd = [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-s",
                    f"{w}x{h}",
                    "-r",
                    "30",
                    "-i",
                    "pipe:0",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:v",
                    "libx264",
                    "-profile:v",
                    "baseline",
                    "-preset",
                    "ultrafast",
                    "-tune",
                    "zerolatency",
                    "-g",
                    str(burst),
                    "-keyint_min",
                    str(burst),
                    "-threads",
                    "4",
                    "-x264-params",
                    "repeat-headers=1:rc-lookahead=0:sync-lookahead=0:bframes=0:scenecut=0:ref=1:sliced-threads=1",
                    "-crf",
                    "25",
                    "-flush_packets",
                    "1",
                    "-f",
                    "h264",
                    "pipe:1",
                ]
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        bufsize=0,
                    )
                    if proc.stdin is not None:
                        os.set_blocking(proc.stdin.fileno(), False)
                    if proc.stdout is not None:
                        os.set_blocking(proc.stdout.fileno(), False)
                    self._enc_proc = proc
                except OSError:
                    self._enc_proc = None
                    return None

            if proc.stdin is None or proc.stdout is None:
                return None

            try:
                in_fd = proc.stdin.fileno()
                out_fd = proc.stdout.fileno()
                view = memoryview(rgb)
                frame_len = len(view)
                frames_sent = 0
                offset = 0
                buf = bytearray()
                deadline = time.monotonic() + 2.5

                # Deadlock-free multiplexed write of 5 identical frames while draining stdout
                while frames_sent < burst and time.monotonic() < deadline and not self._enc_cancel.is_set():
                    rem = max(0.01, min(0.05, deadline - time.monotonic()))
                    rlist, wlist, _ = select.select([out_fd], [in_fd], [], rem)
                    if rlist:
                        try:
                            chunk = os.read(out_fd, 65536)
                            if not chunk:
                                break
                            buf.extend(chunk)
                        except BlockingIOError:
                            pass
                    if wlist:
                        try:
                            written = os.write(in_fd, view[offset : min(frame_len, offset + 131072)])
                            if written <= 0:
                                break
                            offset += written
                            if offset >= frame_len:
                                offset = 0
                                frames_sent += 1
                        except BlockingIOError:
                            pass

                if frames_sent < burst:
                    raise OSError("short write to persistent launcher pipe")

                # Drain until all 5 picture NALUs (1 IDR + 4 skip P-frames) arrive, then 4ms idle tail
                while time.monotonic() < deadline and not self._enc_cancel.is_set():
                    idr_cnt, pic_cnt = self._count_picture_nalus(buf)
                    wait_s = 0.004 if (idr_cnt >= 1 and pic_cnt >= burst) else min(0.05, max(0.02, deadline - time.monotonic()))
                    rlist, _, _ = select.select([out_fd], [], [], wait_s)
                    if not rlist:
                        if idr_cnt >= 1 and pic_cnt >= burst:
                            return bytes(buf)
                        if idr_cnt >= 1 and wait_s <= 0.01:
                            return bytes(buf)
                        break
                    try:
                        chunk = os.read(out_fd, 65536)
                        if not chunk:
                            break
                        buf.extend(chunk)
                    except BlockingIOError:
                        continue

                idr_cnt, _ = self._count_picture_nalus(buf)
                if idr_cnt >= 1:
                    return bytes(buf)
            except OSError:
                pass

            # Pipe failed or timed out; close cleanly so caller falls back to one-shot ffmpeg
            self._enc_proc = None
            try:
                proc.kill()
            except Exception:
                pass
            return None

    @staticmethod
    def _count_picture_nalus(data: bytes | bytearray) -> tuple[int, int]:
        """C-accelerated Annex-B picture NALU counter returning `(idr_count, total_pic_count)`."""
        idr = 0
        pics = 0
        pos = 0
        n = len(data)
        while True:
            idx = data.find(b"\x00\x00\x01", pos)
            if idx < 0 or idx + 3 >= n:
                break
            nt = data[idx + 3] & 0x1F
            if nt == 5:
                idr += 1
                pics += 1
            elif nt == 1:
                pics += 1
            pos = idx + 4
        return idr, pics

    @staticmethod
    def _contains_idr(data: bytes | bytearray) -> bool:
        idr, _ = ClusterLauncherUI._count_picture_nalus(data)
        return idr > 0

    def _encode_rgb_to_idr(self, rgb: bytes) -> Optional[bytes]:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return None

        # Fast path: warm persistent pipe (~35ms for 1 IDR + 4 skip P-frames)
        fast = self._encode_via_persistent_pipe(ffmpeg, rgb)
        if fast:
            return fast

        # Fallback: one-shot ffmpeg subprocess emitting same 5-frame flush burst
        w = self.cluster_cfg.cluster_width
        h = self.cluster_cfg.cluster_height
        burst = _LAUNCHER_BURST_FRAMES
        encoders = []
        if self._has_rkmpp is None:
            self._has_rkmpp = False
            if Path("/dev/mpp_service").exists() or Path("/dev/rkvdec").exists():
                try:
                    enc_list = subprocess.run(
                        [ffmpeg, "-hide_banner", "-encoders"],
                        capture_output=True,
                        text=True,
                        timeout=6.0,
                    ).stdout
                    self._has_rkmpp = "h264_rkmpp" in enc_list
                except Exception:
                    pass
        if self._has_rkmpp:
            encoders.append(["-c:v", "h264_rkmpp", "-b:v", "1500k", "-g", str(burst)])
        encoders.append(
            [
                "-c:v",
                "libx264",
                "-profile:v",
                "baseline",
                "-preset",
                "ultrafast",
                "-tune",
                "zerolatency",
                "-g",
                str(burst),
                "-keyint_min",
                str(burst),
                "-x264-params",
                "repeat-headers=1:rc-lookahead=0:sync-lookahead=0:bframes=0:scenecut=0:ref=1:sliced-threads=1",
                "-crf",
                "25",
            ]
        )

        raw_burst = rgb * burst
        for enc_flags in encoders:
            cmd = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{w}x{h}",
                "-r",
                "30",
                "-i",
                "pipe:0",
                "-frames:v",
                str(burst),
                "-pix_fmt",
                "yuv420p",
                *enc_flags,
                "-f",
                "h264",
                "pipe:1",
            ]
            try:
                res = subprocess.run(cmd, input=raw_burst, capture_output=True, timeout=8.0)
                if res.returncode == 0 and res.stdout:
                    return res.stdout
            except Exception:
                continue
        return None

    def encode_h264_idr(
        self,
        *,
        cluster_connected: bool = True,
        phone_status: str = "WAITING PHONE",
        bluetooth_ready: bool = True,
        force: bool = False,
    ) -> Optional[bytes]:
        """Return state-cached (<0.1ms) or warm-pipe-encoded (~30ms) Annex-B IDR frame."""
        state = self.state_store.snapshot()
        key = self._render_state_key(state)
        with self._lock:
            cached = self._idr_cache.get(key)
            if cached is not None:
                self._idr_cache.move_to_end(key)
                self._cached_idr = cached
                self._dirty = False
                return cached
            if not force and not self._dirty and self._cached_idr is not None:
                return self._cached_idr

        rgb = self.render_rgb24(
            cluster_connected=cluster_connected,
            phone_status=phone_status,
            bluetooth_ready=bluetooth_ready,
            show_bounds=False,
        )
        idr = self._encode_rgb_to_idr(rgb)
        if idr:
            with self._lock:
                self._put_idr_cache_locked(key, idr)
                self._cached_idr = idr
                self._dirty = False
        return idr

    @staticmethod
    def _fill_rect(
        fb: bytearray,
        stride_w: int,
        x: int,
        y: int,
        rw: int,
        rh: int,
        rgb: tuple[int, int, int],
    ) -> None:
        if x < 0:
            rw += x
            x = 0
        if y < 0:
            rh += y
            y = 0
        if rw <= 0 or rh <= 0:
            return
        max_x = min(stride_w, x + rw)
        span = max_x - x
        if span <= 0:
            return
        row_bytes = bytes(rgb) * span
        for yy in range(y, min(len(fb) // (stride_w * 3), y + rh)):
            idx = (yy * stride_w + x) * 3
            fb[idx : idx + span * 3] = row_bytes
