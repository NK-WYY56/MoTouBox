#!/usr/bin/env python3
"""Generates print-ready high-resolution wiring diagrams (PNG + SVG) for:
Kove 450RR + Radxa Zero 3W + AQY412EH (NC cutoff) + PC817C (auto fullscreen) + USB 5V power.

Outputs:
- /Users/wyy/Desktop/450/SiQiZero3W/docs/wiring_diagram.png (2600x1750)
- /Users/wyy/Desktop/450/SiQiZero3W/docs/wiring_diagram.svg (vector mirror)
"""

from __future__ import annotations

import html
import os
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

W, H = 2600, 1750
DOCS_DIR = Path(__file__).resolve().parent

FONT_CANDIDATES = [
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
]


def load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


class DualCanvas:
    """Renders identical primitives onto both a PIL raster image and a scalable SVG document."""

    def __init__(self, width: int, height: int, bg: str = "#F4F7FB") -> None:
        self.width = width
        self.height = height
        self.img = Image.new("RGB", (width, height), bg)
        self.draw = ImageDraw.Draw(self.img)
        self.svg: list[str] = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}" style="background:{bg};'
            f'font-family:\'Hiragino Sans GB\',\'PingFang SC\',\'Microsoft YaHei\',sans-serif;">'
        ]
        self._fonts: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}

    def _font(self, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        if size not in self._fonts:
            self._fonts[size] = load_font(size)
        return self._fonts[size]

    def rect(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        fill: Optional[str] = None,
        outline: Optional[str] = None,
        width: int = 2,
        radius: int = 0,
        dash: Optional[str] = None,
    ) -> None:
        if radius > 0:
            self.draw.rounded_rectangle(
                [x1, y1, x2, y2], radius=radius, fill=fill, outline=outline, width=width
            )
        else:
            self.draw.rectangle([x1, y1, x2, y2], fill=fill, outline=outline, width=width)
        f_attr = fill if fill else "none"
        s_attr = outline if outline else "none"
        rx = f' rx="{radius}" ry="{radius}"' if radius > 0 else ""
        da = f' stroke-dasharray="{dash}"' if dash else ""
        self.svg.append(
            f'<rect x="{x1}" y="{y1}" width="{x2 - x1}" height="{y2 - y1}"{rx} '
            f'fill="{f_attr}" stroke="{s_attr}" stroke-width="{width}"{da}/>'
        )

    def circle(
        self,
        cx: float,
        cy: float,
        r: float,
        *,
        fill: Optional[str] = None,
        outline: Optional[str] = None,
        width: int = 2,
    ) -> None:
        self.draw.ellipse(
            [cx - r, cy - r, cx + r, cy + r], fill=fill, outline=outline, width=width
        )
        f_attr = fill if fill else "none"
        s_attr = outline if outline else "none"
        self.svg.append(
            f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{f_attr}" '
            f'stroke="{s_attr}" stroke-width="{width}"/>'
        )

    def line(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        color: str = "#1E293B",
        width: int = 3,
        dash: Optional[str] = None,
    ) -> None:
        if dash:
            # Draw crisp dashed line on PIL too
            dx, dy = x2 - x1, y2 - y1
            dist = (dx * dx + dy * dy) ** 0.5
            if dist > 0:
                step = 14
                n = max(1, int(dist / step))
                for i in range(0, n, 2):
                    t0 = i / n
                    t1 = min(1.0, (i + 1) / n)
                    self.draw.line(
                        [x1 + dx * t0, y1 + dy * t0, x1 + dx * t1, y1 + dy * t1],
                        fill=color,
                        width=width,
                    )
        else:
            self.draw.line([x1, y1, x2, y2], fill=color, width=width)
        da = f' stroke-dasharray="{dash}"' if dash else ""
        self.svg.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" '
            f'stroke-width="{width}" stroke-linecap="round"{da}/>'
        )

    def polygon(
        self,
        pts: list[tuple[float, float]],
        *,
        fill: Optional[str] = None,
        outline: Optional[str] = None,
        width: int = 2,
    ) -> None:
        self.draw.polygon(pts, fill=fill, outline=outline, width=width)
        f_attr = fill if fill else "none"
        s_attr = outline if outline else "none"
        pstr = " ".join(f"{x},{y}" for x, y in pts)
        self.svg.append(
            f'<polygon points="{pstr}" fill="{f_attr}" stroke="{s_attr}" stroke-width="{width}"/>'
        )

    def text(
        self,
        x: float,
        y: float,
        label: str,
        *,
        size: int = 18,
        color: str = "#0F172A",
        anchor: str = "lt",
        bold: bool = False,
    ) -> None:
        lines = label.split("\n")
        if len(lines) > 1:
            line_h = int(size * 1.28)
            v_align = anchor[1] if len(anchor) > 1 else "t"
            if v_align == "m":
                start_y = y - (len(lines) - 1) * line_h / 2.0
            elif v_align in ("b", "s"):
                start_y = y - (len(lines) - 1) * line_h
            else:
                start_y = y
            for i, sub in enumerate(lines):
                self.text(x, start_y + i * line_h, sub, size=size, color=color, anchor=anchor, bold=bold)
            return

        font = self._font(size)
        self.draw.text((x, y), label, fill=color, font=font, anchor=anchor)

        h_align = anchor[0]
        v_align = anchor[1] if len(anchor) > 1 else "t"
        svg_anchor = {"l": "start", "m": "middle", "r": "end"}.get(h_align, "start")
        svg_base = {"t": "hanging", "m": "central", "b": "alphabetic", "s": "alphabetic"}.get(
            v_align, "hanging"
        )
        weight = ' font-weight="700"' if bold else ""
        self.svg.append(
            f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" '
            f'text-anchor="{svg_anchor}" dominant-baseline="{svg_base}"{weight}>'
            f"{html.escape(label)}</text>"
        )

    def panel(self, x1: float, y1: float, x2: float, y2: float, title: str, accent: str) -> None:
        self.rect(x1, y1, x2, y2, fill="#FFFFFF", outline="#CBD5E1", width=2, radius=16)
        self.rect(x1, y1, x2, y1 + 48, fill=accent, outline=accent, width=1, radius=14)
        self.rect(x1, y1 + 30, x2, y1 + 48, fill=accent, outline=accent, width=1)
        self.text(x1 + 20, y1 + 24, title, size=22, color="#FFFFFF", anchor="lm", bold=True)

    def junction(self, x: float, y: float, color: str = "#0F172A", r: float = 5.5) -> None:
        self.circle(x, y, r, fill=color, outline="#FFFFFF", width=2)

    def resistor_h(self, x1: float, y: float, label: str, val_pos: str = "top", color: str = "#1E293B") -> float:
        """Draws a horizontal IEC resistor (64px wide, pins extend 14px each side -> 92px total)."""
        self.line(x1, y, x1 + 14, y, color=color, width=3)
        self.rect(x1 + 14, y - 11, x1 + 78, y + 11, fill="#FEF3C7", outline="#B45309", width=2, radius=3)
        self.line(x1 + 78, y, x1 + 92, y, color=color, width=3)
        ty = y - 18 if val_pos == "top" else y + 18
        anc = "mb" if val_pos == "top" else "mt"
        self.text(x1 + 46, ty, label, size=15, color="#92400E", anchor=anc, bold=True)
        return x1 + 92

    def resistor_v(self, x: float, y1: float, label: str, side: str = "right", color: str = "#1E293B") -> float:
        """Draws a vertical IEC resistor (72px tall)."""
        self.line(x, y1, x, y1 + 14, color=color, width=3)
        self.rect(x - 10, y1 + 14, x + 10, y1 + 58, fill="#FEF3C7", outline="#B45309", width=2, radius=3)
        self.line(x, y1 + 58, x, y1 + 72, color=color, width=3)
        tx = x + 16 if side == "right" else x - 16
        anc = "lm" if side == "right" else "rm"
        self.text(tx, y1 + 36, label, size=15, color="#92400E", anchor=anc, bold=True)
        return y1 + 72

    def diode_1n5819_h(self, x1: float, y: float) -> float:
        """1N5819 facing LEFT (Cathode silver band on LEFT toward handlebar -> Anode on RIGHT toward MCU)."""
        self.line(x1, y, x1 + 18, y, color="#1E293B", width=3)
        # Physical-style diode body with silver ring on left OR standard diode symbol pointing left
        self.rect(x1 + 18, y - 13, x1 + 88, y + 13, fill="#1E293B", outline="#0F172A", width=2, radius=3)
        # Silver cathode band on left side!
        self.rect(x1 + 22, y - 12, x1 + 32, y + 12, fill="#E2E8F0", outline="#E2E8F0", width=1)
        self.text(x1 + 26, y - 20, "K(银环)", size=13, color="#DC2626", anchor="mb", bold=True)
        self.text(x1 + 84, y - 20, "A", size=13, color="#1E293B", anchor="mb", bold=True)
        self.text(x1 + 58, y, "1N5819", size=13, color="#FFFFFF", anchor="mm", bold=True)
        self.line(x1 + 88, y, x1 + 106, y, color="#1E293B", width=3)
        return x1 + 106

    def tvs_v(self, x: float, y1: float) -> float:
        """SA5.0A TVS vertically: Cathode (silver ring) at TOP on signal line, Anode at BOTTOM to GND."""
        self.line(x, y1, x, y1 + 14, color="#1E293B", width=3)
        self.rect(x - 12, y1 + 14, x + 12, y1 + 66, fill="#1E293B", outline="#0F172A", width=2, radius=3)
        self.rect(x - 11, y1 + 17, x + 11, y1 + 25, fill="#E2E8F0", outline="#E2E8F0", width=1)
        self.text(x + 17, y1 + 20, "K(银)", size=12, color="#DC2626", anchor="lm", bold=True)
        self.text(x + 17, y1 + 44, "SA5.0A", size=14, color="#334155", anchor="lm", bold=True)
        self.line(x, y1 + 66, x, y1 + 80, color="#1E293B", width=3)
        return y1 + 80

    def cap_v(self, x: float, y1: float, label: str = "100nF (104)") -> float:
        """Ceramic 100nF non-polarized capacitor vertically."""
        self.line(x, y1, x, y1 + 16, color="#1E293B", width=3)
        self.line(x - 14, y1 + 16, x + 14, y1 + 16, color="#0284C7", width=4)
        self.line(x - 14, y1 + 25, x + 14, y1 + 25, color="#0284C7", width=4)
        self.line(x, y1 + 25, x, y1 + 42, color="#1E293B", width=3)
        self.text(x + 18, y1 + 20, label, size=14, color="#0369A1", anchor="lm", bold=True)
        return y1 + 42

    def gnd_symbol(self, x: float, y: float) -> None:
        self.line(x - 14, y, x + 14, y, color="#1E293B", width=3)
        self.line(x - 9, y + 6, x + 9, y + 6, color="#1E293B", width=3)
        self.line(x - 4, y + 12, x + 4, y + 12, color="#1E293B", width=3)

    def pill(
        self,
        x: float,
        y: float,
        text_str: str,
        *,
        fill: str = "#EFF6FF",
        outline: str = "#2563EB",
        text_color: str = "#1E40AF",
        w: int = 230,
        h: int = 32,
        anchor: str = "lm",
        size: int = 15,
        dash: Optional[str] = None,
    ) -> None:
        x1 = x if anchor == "lm" else x - w
        y1 = y - h / 2
        self.rect(x1, y1, x1 + w, y1 + h, fill=fill, outline=outline, width=2, radius=8, dash=dash)
        self.text(x1 + w / 2, y, text_str, size=size, color=text_color, anchor="mm", bold=True)

    def save(self, png_path: Path, svg_path: Path) -> None:
        self.svg.append("</svg>")
        self.img.save(str(png_path), format="PNG", optimize=True)
        svg_path.write_text("\n".join(self.svg), encoding="utf-8")


def build_diagram() -> None:
    c = DualCanvas(W, H)

    # ---- TOP HEADER ----
    c.rect(0, 0, W, 108, fill="#0F172A", outline="#0F172A", width=1)
    c.text(
        34,
        36,
        "凯越 450RR × Radxa Zero 3W 一体盒完整接线总图（PC817C + AQY412EH 版）",
        size=32,
        color="#FFFFFF",
        anchor="lm",
        bold=True,
    )
    c.text(
        34,
        78,
        "原车 USB 5V 直供 · 1N5819 防寄生倒灌 · AQY412EH 返回键常闭失效安全截断 · PC817C 自动长按 UP 进全屏 · 预留 Pin 12/22 左右键",
        size=18,
        color="#93C5FD",
        anchor="lm",
    )
    c.pill(W - 34, 54, "实车校准: 2560×1120 -> top=78, h=484", fill="#1E293B", outline="#38BDF8", text_color="#E0F2FE", w=420, h=42, anchor="rm", size=17)

    # =========================================================================
    # COLUMN 1 (LEFT): KOVE 450RR 6-PIN HARNESS (x=28..500, y=126..1260)
    # =========================================================================
    c.panel(28, 126, 500, 1260, "一、凯越 450RR 左手把 6-Pin 对插线束", "#1D4ED8")

    # Sub-label headers for harness flow
    c.text(127, 196, "手把侧 6P 公/母头", size=17, color="#1E3A8A", anchor="mm", bold=True)
    c.text(412, 196, "仪表侧 6P 公/母头", size=17, color="#1E3A8A", anchor="mm", bold=True)

    # Non-conflict pass-through tracks aligned with Center Panel rows
    passthrough_tracks = [
        (275, "左上: DOWN (下)", "#0284C7", "直通 + 旁路监听"),
        (445, "左中: UP (上)", "#7C3AED", "直通 + 监听 + PC817C"),
        (615, "右中: OK (确认)", "#0D9488", "直通 + 旁路监听"),
        (955, "左下: GND (参考地)", "#334155", "星型单点参考地"),
    ]
    for ty, tlabel, tcol, note in passthrough_tracks:
        c.rect(45, ty - 20, 210, ty + 20, fill="#F8FAFC", outline=tcol, width=2, radius=8)
        c.text(127, ty, tlabel, size=15, color="#0F172A", anchor="mm", bold=True)
        c.rect(340, ty - 20, 485, ty + 20, fill="#F8FAFC", outline=tcol, width=2, radius=8)
        c.text(412, ty, tlabel.split(":")[1].strip(), size=15, color="#0F172A", anchor="mm", bold=True)
        c.line(210, ty, 340, ty, color=tcol, width=4)
        c.line(485, ty, 520, ty, color=tcol, width=4)
        c.junction(275, ty, color=tcol)
        c.text(275, ty - 26, note, size=13, color=tcol, anchor="mb", bold=True)

    # BACK track (series break — Handlebar BACK at y=775 goes unobstructed above Cluster BACK at y=855!)
    c.rect(45, 755, 210, 795, fill="#FEF2F2", outline="#DC2626", width=2, radius=8)
    c.text(127, 775, "右上: BACK (返回)", size=15, color="#0F172A", anchor="mm", bold=True)
    c.line(210, 775, 520, 775, color="#DC2626", width=4)
    c.text(350, 752, "串联 -> 上游采样 + AQY412EH Pin3", size=12, color="#DC2626", anchor="mb", bold=True)

    c.rect(340, 835, 485, 875, fill="#FEF2F2", outline="#EF4444", width=2, radius=8)
    c.text(412, 855, "BACK (仪表侧)", size=15, color="#0F172A", anchor="mm", bold=True)
    c.line(485, 855, 520, 855, color="#EF4444", width=4, dash="10,6")
    c.text(330, 855, "<- 来自 AQY412EH Pin 4", size=13, color="#DC2626", anchor="rm", bold=True)

    # Physical 6-Pin Connector Pinout Box at bottom of Column 1
    c.rect(48, 995, 480, 1244, fill="#F8FAFC", outline="#94A3B8", width=2, radius=12)
    c.text(264, 1016, "6-Pin 正视母头正面插孔（卡扣在左·尾端焊线左右镜像）", size=15, color="#0F172A", anchor="mm", bold=True)
    pin_cells = [
        (68, 1040, "左上: DOWN (下)", "#E0F2FE", "#0284C7"),
        (272, 1040, "右上: BACK (返回*截断)", "#FEE2E2", "#DC2626"),
        (68, 1102, "左中: UP (上*自动全屏)", "#F3E8FF", "#7C3AED"),
        (272, 1102, "右中: OK (确认/Siri)", "#CCFBF1", "#0D9488"),
        (68, 1164, "左下: GND (星型地)", "#E2E8F0", "#334155"),
        (272, 1164, "右下: NC (空脚不接)", "#F1F5F9", "#94A3B8"),
    ]
    for cx, cy, clab, cf, co in pin_cells:
        c.rect(cx, cy, cx + 188, cy + 50, fill=cf, outline=co, width=2, radius=8)
        c.text(cx + 94, cy + 25, clab, size=14, color="#0F172A", anchor="mm", bold=True)
    c.text(264, 1228, "* 原车静态上拉 3.05V，按下对 GND 短接 (0V)", size=13, color="#475569", anchor="mm")

    # =========================================================================
    # COLUMN 2 (CENTER): SIGNAL ISOLATION + AQY412EH + PC817C + USB 5V POWER
    # =========================================================================
    c.panel(520, 126, 1850, 1260, "二、信号隔离、返回键截断 (AQY412EH)、自动上键 (PC817C) 与供电电路", "#0F766E")

    # Shared +3.3V bus (stops cleanly at the 4th 10k pull-up junction y=713 — NEVER touches GND at y=955!)
    c.line(835, 198, 835, 713, color="#DC2626", width=3)
    c.pill(835, 188, "+3.3V (Zero 3W Pin 1)", fill="#FEF2F2", outline="#DC2626", text_color="#B91C1C", w=210, h=26, anchor="mm", size=14)
    c.line(520, 955, 1295, 955, color="#334155", width=4)
    c.text(910, 970, "公共参考地 GND 汇流母线 (接 Zero 3W Pin 6 / 9 / 14 与 6P 左下角 GND)", size=14, color="#334155", anchor="mt", bold=True)

    # 4 Signal Isolation Rows in Center-Left (x=520..1295)
    sig_rows = [
        (275, "DOWN", "#0284C7", "Pin 13 (GPIO3_A2 / line 2)"),
        (445, "UP", "#7C3AED", "Pin 11 (GPIO3_A1 / line 1)"),
        (615, "OK", "#0D9488", "Pin 15 (GPIO3_B0 / line 8)"),
        (775, "BACK (上游)", "#DC2626", "Pin 16 (GPIO3_B1 / line 9)"),
    ]

    for y, sname, scol, gpio_target in sig_rows:
        c.line(520, y, 650, y, color=scol, width=4)

        # ESD TVS SA5.0A drop-down at x=575
        c.junction(575, y, color=scol)
        end_tvs = c.tvs_v(575, y)
        c.line(575, end_tvs, 575, y + 92, color="#334155", width=2)
        c.gnd_symbol(575, y + 92)

        # UP branch to PC817C Pin 4 (explicitly on LEFT / K-cathode / vehicle side of 1N5819!)
        if sname == "UP":
            c.junction(642, y, color="#7C3AED", r=7.0)
            c.line(642, y, 642, 542, color="#7C3AED", width=4)
            c.line(642, 542, 1320, 542, color="#7C3AED", width=4, dash="10,5")
            c.polygon([(1318, 542), (1304, 535), (1304, 549)], fill="#7C3AED", outline="#7C3AED")
            c.pill(996, 524, "★ 原车UP线(1N5819左侧) -> PC817C Pin4", fill="#EDE9FE", outline="#7C3AED", text_color="#5B21B6", w=304, h=26, anchor="lm", size=12)

        # BACK branch to AQY412EH Pin 3 + return from Pin 4 at y=855
        if sname.startswith("BACK"):
            c.junction(640, y, color="#DC2626")
            c.line(640, y, 640, 888, color="#DC2626", width=3)
            c.line(640, 888, 1330, 888, color="#DC2626", width=3)
            c.text(1155, 876, "上游 -> AQY412EH Pin 3", size=13, color="#DC2626", anchor="mb", bold=True)
            # Dashed return from AQY412EH Pin 4 cleanly back to Col 1 at y=855 (well clear of 104 cap!)
            c.line(1330, 855, 520, 855, color="#EF4444", width=3, dash="10,6")

        # 1N5819 Schottky Diode (x=650..756)
        nx = c.diode_1n5819_h(650, y)
        c.line(nx, y, 860, y, color="#1E293B", width=3)

        # 10k Pull-up branch to +3.3V bus
        px = 792
        c.junction(px, y, color="#1E293B")
        c.line(px, y, px, y - 26, color="#1E293B", width=2)
        c.rect(px - 22, y - 50, px + 22, y - 26, fill="#FEF3C7", outline="#B45309", width=2, radius=4)
        c.text(px, y - 38, "10kΩ", size=13, color="#92400E", anchor="mm", bold=True)
        c.line(px, y - 50, px, y - 62, color="#DC2626", width=2)
        c.line(px, y - 62, 835, y - 62, color="#DC2626", width=2)
        c.junction(835, y - 62, color="#DC2626")

        # 1k series resistor (x=860..952)
        rx_end = c.resistor_h(860, y, "1kΩ", val_pos="top")

        # 100nF (104) cap to GND at x=975
        cx = 975
        c.line(rx_end, y, cx, y, color="#1E293B", width=3)
        c.junction(cx, y, color="#1E293B")
        cap_end = c.cap_v(cx, y, "104")
        c.line(cx, cap_end, cx, y + 58, color="#334155", width=2)
        c.gnd_symbol(cx, y + 58)

        # Output pill to Radxa Zero 3W Pin
        c.line(cx, y, 1055, y, color=scol, width=3)
        c.pill(1055, y, gpio_target, fill="#F8FAFC", outline=scol, text_color=scol, w=222, h=34, anchor="lm", size=14)

    # ---- CENTER-RIGHT TOP: AQY412EH BACK CUTOFF BOX (x=1330..1832, y=190..668) ----
    c.rect(1330, 190, 1832, 668, fill="#FFF1F2", outline="#E11D48", width=2, radius=14)
    c.text(1581, 216, "AQY412EH (DIP-4) 返回键失效安全截断", size=19, color="#BE123C", anchor="mm", bold=True)
    c.text(1581, 242, "1 Form B 常闭 NC：断电/死机时 3-4 脚导通 (<= 2.5Ω)", size=14, color="#881337", anchor="mm")

    icx1, icy1, icx2, icy2 = 1525, 315, 1665, 475
    c.rect(icx1, icy1, icx2, icy2, fill="#1E293B", outline="#0F172A", width=3, radius=8)
    c.circle(icx1 + 20, icy1 + 22, 7, fill="#F8FAFC", outline="#F8FAFC")
    c.text((icx1 + icx2) / 2, (icy1 + icy2) / 2, "AQY412EH\n(常闭 NC)", size=16, color="#FFFFFF", anchor="mm", bold=True)

    c.text(icx1 + 14, icy1 + 40, "1 (+)", size=14, color="#FCA5A5", anchor="lm", bold=True)
    c.text(icx1 + 14, icy2 - 26, "2 (-)", size=14, color="#CBD5E1", anchor="lm", bold=True)
    c.text(icx2 - 14, icy1 + 40, "4 (仪表)", size=14, color="#93C5FD", anchor="rm", bold=True)
    c.text(icx2 - 14, icy2 - 26, "3 (手把)", size=14, color="#FCA5A5", anchor="rm", bold=True)

    c.pill(1345, 282, "Pin 18 (GPIO3_B2 / line 10) 截断控制", fill="#FFE4E6", outline="#E11D48", text_color="#9F1239", w=292, h=28, anchor="lm", size=14)
    c.line(1355, 296, 1355, icy1 + 40, color="#E11D48", width=3)
    c.line(1355, icy1 + 40, 1410, icy1 + 40, color="#E11D48", width=3)
    c.rect(1410, icy1 + 29, 1475, icy1 + 51, fill="#FEF3C7", outline="#B45309", width=2, radius=3)
    c.text(1442, icy1 + 16, "330Ω", size=14, color="#92400E", anchor="mb", bold=True)
    c.line(1475, icy1 + 40, icx1, icy1 + 40, color="#E11D48", width=3)

    c.junction(1380, icy1 + 40, color="#E11D48")
    pd_end = c.resistor_v(1380, icy1 + 40, "10kΩ", side="right")
    c.line(1380, pd_end, 1380, icy2 + 20, color="#334155", width=2)
    c.gnd_symbol(1380, icy2 + 20)

    c.line(icx1, icy2 - 26, 1465, icy2 - 26, color="#334155", width=3)
    c.line(1465, icy2 - 26, 1465, icy2 + 20, color="#334155", width=3)
    c.gnd_symbol(1465, icy2 + 20)
    c.text(1465, icy2 + 44, "Pin 14 GND", size=13, color="#334155", anchor="mm", bold=True)

    # Pin 3 -> Handlebar BACK (routes at y=585 -> x=1330 -> y=888)
    c.line(icx2, icy2 - 26, 1795, icy2 - 26, color="#DC2626", width=3)
    c.line(1795, icy2 - 26, 1795, 585, color="#DC2626", width=3)
    c.line(1795, 585, 1350, 585, color="#DC2626", width=3)
    c.line(1350, 585, 1350, 888, color="#DC2626", width=3)
    c.line(1350, 888, 1330, 888, color="#DC2626", width=3)
    c.text(1575, 574, "Pin 3 接手把侧 BACK（与 Ch4 上游采样相接）", size=12, color="#DC2626", anchor="mb", bold=True)

    # Pin 4 -> Cluster BACK (routes at y=628 -> x=1368 -> y=855 dashed)
    c.line(icx2, icy1 + 40, 1742, icy1 + 40, color="#2563EB", width=3)
    c.line(1742, icy1 + 40, 1742, 628, color="#2563EB", width=3)
    c.line(1742, 628, 1368, 628, color="#EF4444", width=3, dash="10,6")
    c.line(1368, 628, 1368, 855, color="#EF4444", width=3, dash="10,6")
    c.line(1368, 855, 1330, 855, color="#EF4444", width=3, dash="10,6")
    c.text(1585, 648, "Pin 4 回仪表侧 BACK（Pin 18=1 时断开截断）", size=13, color="#1D4ED8", anchor="mt", bold=True)

    # ---- CENTER-RIGHT BOTTOM: PC817C AUTO-FULLSCREEN BOX (x=1330..1832, y=682..1026) ----
    c.rect(1330, 682, 1832, 1026, fill="#F5F3FF", outline="#7C3AED", width=4, radius=14)
    c.text(1581, 704, "★ PC817C (¥0.5 光耦) 自动长按 UP 键进全屏", size=18, color="#5B21B6", anchor="mm", bold=True)
    c.text(1581, 727, "已记手机回连 + 车主3秒未操作 → Pin 7 拉高 1.5s 短接 UP-GND", size=13, color="#6D28D9", anchor="mm", bold=True)

    px1, py1, px2, py2 = 1525, 774, 1665, 914
    c.rect(px1, py1, px2, py2, fill="#1E293B", outline="#0F172A", width=3, radius=8)
    c.circle(px1 + 20, py1 + 22, 7, fill="#F8FAFC", outline="#F8FAFC")
    c.text((px1 + px2) / 2, (py1 + py2) / 2, "PC817C\n(光耦隔离)", size=16, color="#FFFFFF", anchor="mm", bold=True)

    c.text(px1 + 14, py1 + 36, "1 (+)", size=14, color="#DDD6FE", anchor="lm", bold=True)
    c.text(px1 + 14, py2 - 22, "2 (-)", size=14, color="#CBD5E1", anchor="lm", bold=True)
    c.text(px2 - 14, py1 + 36, "4 (C 极)", size=14, color="#FDE047", anchor="rm", bold=True)
    c.text(px2 - 14, py2 - 22, "3 (E 极)", size=14, color="#CBD5E1", anchor="rm", bold=True)

    c.pill(1345, 753, "Pin 7 (GPIO3_C4 / line 20) 触发脉冲", fill="#EDE9FE", outline="#7C3AED", text_color="#5B21B6", w=292, h=26, anchor="lm", size=14)
    c.line(1355, 766, 1355, py1 + 36, color="#7C3AED", width=3)
    c.line(1355, py1 + 36, 1410, py1 + 36, color="#7C3AED", width=3)
    c.rect(1410, py1 + 25, 1475, py1 + 47, fill="#FEF3C7", outline="#B45309", width=2, radius=3)
    c.text(1442, py1 + 12, "330Ω", size=14, color="#92400E", anchor="mb", bold=True)
    c.line(1475, py1 + 36, px1, py1 + 36, color="#7C3AED", width=3)

    c.junction(1380, py1 + 36, color="#7C3AED")
    pd2 = c.resistor_v(1380, py1 + 36, "10kΩ", side="right")
    c.line(1380, pd2, 1380, py2 + 12, color="#334155", width=2)
    c.gnd_symbol(1380, py2 + 12)

    c.line(px1, py2 - 22, 1465, py2 - 22, color="#334155", width=3)
    c.line(1465, py2 - 22, 1465, py2 + 12, color="#334155", width=3)
    c.gnd_symbol(1465, py2 + 12)
    c.text(1465, py2 + 39, "Pin 14 GND", size=12, color="#334155", anchor="mm", bold=True)

    # PC817C Pin 4 (C) -> routes cleanly up left border at x=1320 to y=542 (UP branch)
    c.line(px2, py1 + 36, 1790, py1 + 36, color="#7C3AED", width=4)
    c.line(1790, py1 + 36, 1790, 675, color="#7C3AED", width=4)
    c.line(1790, 675, 1320, 675, color="#7C3AED", width=4, dash="10,5")
    c.line(1320, 675, 1320, 542, color="#7C3AED", width=4, dash="10,5")
    c.polygon([(px2 + 2, py1 + 36), (px2 + 16, py1 + 29), (px2 + 16, py1 + 43)], fill="#7C3AED", outline="#7C3AED")
    c.text(1748, py1 + 64, "Pin 4(C)\n并接 UP 线", size=13, color="#6D28D9", anchor="mm", bold=True)

    # PC817C Pin 3 (E) -> GND cleanly inside box
    c.line(px2, py2 - 22, 1745, py2 - 22, color="#334155", width=3)
    c.line(1745, py2 - 22, 1745, py2 + 12, color="#334155", width=3)
    c.gnd_symbol(1745, py2 + 12)
    c.text(1745, py2 + 39, "Pin 3(E) -> 6P GND", size=12, color="#334155", anchor="mm", bold=True)

    # Compact 4-pin quick summary + 2N7000 fallback note at bottom of PC817C box
    c.rect(1344, 968, 1818, 1018, fill="#EDE9FE", outline="#A78BFA", width=1, radius=8)
    c.text(1581, 983, "焊接速查：1(+)经330Ω接Pin7 | 2(-)接GND | 4(C)并接UP | 3(E)接GND", size=12, color="#4C1D95", anchor="mm", bold=True)
    c.text(1581, 1004, "备选 2N7000：Pin7→1kΩ→G(中脚) + 10kΩ下拉GND，D(右脚)→UP线，S(左脚)→GND", size=11, color="#6D28D9", anchor="mm")

    # ---- CENTER BOTTOM FULL WIDTH: USB 5V POWER & DUAL WIFI MODULE ----
    c.rect(540, 1038, 1832, 1246, fill="#FFFBEB", outline="#D97706", width=2, radius=14)
    c.text(560, 1064, "三、原车 USB 5V 直供 + 稳压退耦 + 双路 Wi-Fi 接口（免 12V 降压板，发热最低）", size=18, color="#B45309", anchor="lm", bold=True)

    c.rect(560, 1092, 965, 1228, fill="#FFFFFF", outline="#F59E0B", width=2, radius=10)
    c.text(762, 1116, "① 原车 USB 5V 直插供电", size=16, color="#92400E", anchor="mm", bold=True)
    c.text(762, 1146, "凯越 450RR 原车 USB 口 (5V/2A)", size=14, color="#334155", anchor="mm")
    c.text(762, 1172, "->  短粗 USB-A 转 Type-C 线", size=14, color="#B45309", anchor="mm", bold=True)
    c.text(762, 1200, "插 Zero 3W 边角【USB 2.0 供电口】", size=14, color="#0F172A", anchor="mm", bold=True)

    c.rect(985, 1092, 1390, 1228, fill="#FFFFFF", outline="#F59E0B", width=2, radius=10)
    c.text(1187, 1116, "② 电源稳压电容（焊在排母背面）", size=16, color="#92400E", anchor="mm", bold=True)
    c.text(1187, 1146, "470uF / 10V 电解电容：", size=14, color="#334155", anchor="mm", bold=True)
    c.text(1187, 1172, "长脚(+) -> Pin 2(+5V)  |  白条(-) -> Pin 6(GND)", size=13, color="#DC2626", anchor="mm", bold=True)
    c.text(1187, 1202, "100nF (104) 退耦：跨接 Pin 1(+3.3V) - Pin 6(GND)", size=13, color="#0369A1", anchor="mm")

    c.rect(1410, 1092, 1812, 1228, fill="#FFFFFF", outline="#0284C7", width=2, radius=10)
    c.text(1611, 1116, "③ 第 2 路 2.4G 网卡（专连仪表）", size=16, color="#0369A1", anchor="mm", bold=True)
    c.text(1611, 1146, "MT7601U 迷你 USB 无线网卡", size=14, color="#334155", anchor="mm", bold=True)
    c.text(1611, 1172, "->  Type-C 公转 USB-A 母转换头", size=14, color="#0284C7", anchor="mm", bold=True)
    c.text(1611, 1200, "插 Zero 3W 内侧【USB 3.0 Host 口】", size=14, color="#0F172A", anchor="mm", bold=True)

    # =========================================================================
    # COLUMN 3 (RIGHT): RADXA ZERO 3W 40-PIN PHYSICAL HEADER MAP (x=1870..2572)
    # =========================================================================
    c.panel(1870, 126, 2572, 1260, "四、Radxa Zero 3W 40-Pin 排针图", "#334155")
    c.text(2221, 195, "正面(芯片面)竖放：排针在右侧、Type-C在左侧 · 奇左偶右(认准Pin1方焊盘)", size=13, color="#B91C1C", anchor="mm", bold=True)

    left_pins = {
        1: ("Pin 1: +3.3V (4路10k上拉)", "#FEE2E2", "#DC2626", "#991B1B", False),
        3: ("Pin 3: I2C3 [勿用:硬件上拉]", "#F1F5F9", "#94A3B8", "#94A3B8", False),
        5: ("Pin 5: I2C3 [勿用:硬件上拉]", "#F1F5F9", "#94A3B8", "#94A3B8", False),
        7: ("Pin 7: SIM_TRIGGER (PC817C)", "#EDE9FE", "#7C3AED", "#5B21B6", False),
        9: ("Pin 9: GND (滤波电容地)", "#E2E8F0", "#334155", "#0F172A", False),
        11: ("Pin 11: KEY_UP (GPIO3_A1)", "#F3E8FF", "#7C3AED", "#5B21B6", False),
        13: ("Pin 13: KEY_DOWN (GPIO3_A2)", "#E0F2FE", "#0284C7", "#075985", False),
        15: ("Pin 15: KEY_OK (GPIO3_B0)", "#CCFBF1", "#0D9488", "#115E59", False),
        17: ("Pin 17: +3.3V (空闲)", "#F8FAFC", "#CBD5E1", "#64748B", False),
        19: ("Pin 19: SPI3 (空闲)", "#F8FAFC", "#CBD5E1", "#64748B", False),
        21: ("Pin 21: SPI3 (空闲)", "#F8FAFC", "#CBD5E1", "#64748B", False),
        23: ("Pin 23: SPI3 (空闲)", "#F8FAFC", "#CBD5E1", "#64748B", False),
        25: ("Pin 25: GND", "#F8FAFC", "#CBD5E1", "#64748B", False),
        27: ("Pin 27: I2C4 [勿用:上拉]", "#F1F5F9", "#94A3B8", "#94A3B8", False),
        29: ("Pin 29: GPIO4_B5", "#F8FAFC", "#CBD5E1", "#64748B", False),
        31: ("Pin 31: GPIO4_B6", "#F8FAFC", "#CBD5E1", "#64748B", False),
        33: ("Pin 33: GPIO4_C0", "#F8FAFC", "#CBD5E1", "#64748B", False),
        35: ("Pin 35: GPIO4_C1", "#F8FAFC", "#CBD5E1", "#64748B", False),
        37: ("Pin 37: GPIO1_B1", "#F8FAFC", "#CBD5E1", "#64748B", False),
        39: ("Pin 39: GND", "#F8FAFC", "#CBD5E1", "#64748B", False),
    }

    right_pins = {
        2: ("Pin 2: +5.0V (470uF正极)", "#FEF3C7", "#D97706", "#92400E", False),
        4: ("Pin 4: +5.0V", "#F8FAFC", "#CBD5E1", "#64748B", False),
        6: ("Pin 6: GND (星型主地/470uF负)", "#E2E8F0", "#334155", "#0F172A", False),
        8: ("Pin 8: UART2 TX [勿用:调试]", "#F1F5F9", "#94A3B8", "#94A3B8", False),
        10: ("Pin 10: UART2 RX [勿用:调试]", "#F1F5F9", "#94A3B8", "#94A3B8", False),
        12: ("Pin 12: 预留 LEFT (line 3)", "#EFF6FF", "#2563EB", "#1D4ED8", True),
        14: ("Pin 14: GND (光耦/继电器地)", "#E2E8F0", "#334155", "#0F172A", False),
        16: ("Pin 16: KEY_BACK (GPIO3_B1)", "#FEE2E2", "#DC2626", "#991B1B", False),
        18: ("Pin 18: PHOTOMOS (AQY412EH)", "#FFE4E6", "#E11D48", "#9F1239", False),
        20: ("Pin 20: GND", "#F8FAFC", "#CBD5E1", "#64748B", False),
        22: ("Pin 22: 预留 RIGHT (line 17)", "#EFF6FF", "#2563EB", "#1D4ED8", True),
        24: ("Pin 24: SPI3_CS0", "#F8FAFC", "#CBD5E1", "#64748B", False),
        26: ("Pin 26: NC (空脚)", "#F8FAFC", "#CBD5E1", "#64748B", False),
        28: ("Pin 28: I2C4 [勿用:上拉]", "#F1F5F9", "#94A3B8", "#94A3B8", False),
        30: ("Pin 30: GND", "#F8FAFC", "#CBD5E1", "#64748B", False),
        32: ("Pin 32: GPIO4_B7", "#F8FAFC", "#CBD5E1", "#64748B", False),
        34: ("Pin 34: GND", "#F8FAFC", "#CBD5E1", "#64748B", False),
        36: ("Pin 36: GPIO1_B0", "#F8FAFC", "#CBD5E1", "#64748B", False),
        38: ("Pin 38: GPIO1_B2", "#F8FAFC", "#CBD5E1", "#64748B", False),
        40: ("Pin 40: GPIO1_B3", "#F8FAFC", "#CBD5E1", "#64748B", False),
    }

    # Draw central 2x20 header frame
    hx = 2221
    c.rect(hx - 34, 218, hx + 34, 1228, fill="#1E293B", outline="#0F172A", width=2, radius=8)

    for row_idx in range(20):
        odd_p = row_idx * 2 + 1
        even_p = row_idx * 2 + 2
        ry = 246 + row_idx * 50

        # Odd pin (left of center)
        lab_l, bg_l, br_l, tc_l, dash_l = left_pins[odd_p]
        px_l = hx - 14
        if odd_p == 1:
            c.rect(px_l - 10, ry - 10, px_l + 10, ry + 10, fill="#FACC15", outline="#FFFFFF", width=2)
        else:
            c.circle(px_l, ry, 9, fill=br_l, outline="#FFFFFF", width=2)
        c.text(px_l, ry, str(odd_p), size=11, color="#FFFFFF" if odd_p != 1 else "#0F172A", anchor="mm", bold=True)
        c.line(px_l - 9, ry, hx - 46, ry, color=br_l, width=2)
        c.pill(
            hx - 46,
            ry,
            lab_l,
            fill=bg_l,
            outline=br_l,
            text_color=tc_l,
            w=286,
            h=36,
            anchor="rm",
            size=13,
            dash="6,4" if dash_l else None,
        )

        # Even pin (right of center)
        lab_r, bg_r, br_r, tc_r, dash_r = right_pins[even_p]
        px_r = hx + 14
        c.circle(px_r, ry, 9, fill=br_r, outline="#FFFFFF", width=2)
        c.text(px_r, ry, str(even_p), size=11, color="#FFFFFF", anchor="mm", bold=True)
        c.line(px_r + 9, ry, hx + 46, ry, color=br_r, width=2)
        c.pill(
            hx + 46,
            ry,
            lab_r,
            fill=bg_r,
            outline=br_r,
            text_color=tc_r,
            w=286,
            h=36,
            anchor="lm",
            size=13,
            dash="6,4" if dash_r else None,
        )

    # =========================================================================
    # BOTTOM STRIP: POLARITY CARDS + PRE-POWER CHECKLIST (y=1280..1722)
    # =========================================================================
    c.panel(28, 1280, 1600, 1722, "五、焊前必看 · 器件极性防反实物对照（按标记焊接零失误）", "#B45309")

    cards = [
        ("1N5819 肖特基 (x4)", "银色环(负极 K) 朝手把侧！", "diode_1n5819"),
        ("SA5.0A TVS (x4)", "银色环(K) 接信号线，另端接地！", "tvs_sa5"),
        ("AQY412EH (x1, NC)", "圆点脚为 Pin 1，逆时针 1-2-3-4", "ic_aqy"),
        ("★ PC817C 光耦 (自动全屏)", "圆点=Pin1，Pin4 接 UP，Pin3 接地", "ic_pc817"),
        ("470uF/10V 电容 (x1)", "长脚(+) 接 Pin2，白条(-) 接地", "cap_el"),
    ]

    cw = 292
    for i, (ctitle, cnote, kind) in enumerate(cards):
        x1 = 48 + i * (cw + 16)
        y1 = 1348
        x2 = x1 + cw
        y2 = 1702
        card_bg = "#F5F3FF" if kind == "ic_pc817" else "#FFFBEB"
        card_br = "#7C3AED" if kind == "ic_pc817" else "#F59E0B"
        title_col = "#5B21B6" if kind == "ic_pc817" else "#92400E"
        c.rect(x1, y1, x2, y2, fill=card_bg, outline=card_br, width=3 if kind == "ic_pc817" else 2, radius=12)
        c.text((x1 + x2) / 2, y1 + 24, ctitle, size=16 if kind == "ic_pc817" else 17, color=title_col, anchor="mm", bold=True)

        midx = (x1 + x2) / 2
        midy = y1 + 145
        if kind == "diode_1n5819":
            c.line(midx - 102, midy, midx + 102, midy, color="#475569", width=5)
            c.rect(midx - 56, midy - 24, midx + 56, midy + 24, fill="#1E293B", outline="#0F172A", width=2, radius=4)
            c.rect(midx - 46, midy - 23, midx - 28, midy + 23, fill="#E2E8F0", outline="#E2E8F0")
            c.text(midx - 76, midy - 42, "K 银环\n(去手把)", size=13, color="#DC2626", anchor="mb", bold=True)
            c.text(midx + 76, midy - 42, "A 无环\n(去10k/MCU)", size=13, color="#0F172A", anchor="mb", bold=True)
        elif kind == "tvs_sa5":
            c.line(midx - 26, midy - 72, midx - 26, midy + 72, color="#475569", width=5)
            c.rect(midx - 52, midy - 40, midx, midy + 40, fill="#1E293B", outline="#0F172A", width=2, radius=4)
            c.rect(midx - 51, midy - 32, midx - 1, midy - 16, fill="#E2E8F0", outline="#E2E8F0")
            c.text(midx + 10, midy - 48, "K 银环->信号", size=13, color="#DC2626", anchor="lm", bold=True)
            c.text(midx + 10, midy + 48, "A 无环->GND", size=13, color="#0F172A", anchor="lm", bold=True)
        elif kind in ("ic_aqy", "ic_pc817"):
            c.rect(midx - 42, midy - 52, midx + 42, midy + 52, fill="#1E293B", outline="#0F172A", width=3, radius=8)
            c.circle(midx - 24, midy - 32, 7, fill="#FFFFFF", outline="#FFFFFF")
            c.text(midx, midy, "AQY412" if kind == "ic_aqy" else "PC817C", size=15, color="#FFFFFF", anchor="mm", bold=True)
            for lx, ly, pt in [
                (midx - 42, midy - 30, "1:+驱动"),
                (midx - 42, midy + 30, "2:GND"),
            ]:
                c.rect(lx - 12, ly - 7, lx, ly + 7, fill="#94A3B8", outline="#475569")
                c.text(lx - 16, ly, pt, size=12, color="#0F172A", anchor="rm", bold=True)
            r_labels = ("4:仪表BACK", "3:手把BACK") if kind == "ic_aqy" else ("4(C):接UP", "3(E):GND")
            for ly, pt in [(midy - 30, r_labels[0]), (midy + 30, r_labels[1])]:
                rx = midx + 42
                c.rect(rx, ly - 7, rx + 12, ly + 7, fill="#94A3B8", outline="#475569")
                c.text(rx + 16, ly, pt, size=12, color="#0F172A", anchor="lm", bold=True)
        elif kind == "cap_el":
            c.rect(midx - 36, midy - 62, midx + 36, midy + 20, fill="#1E293B", outline="#0F172A", width=2, radius=10)
            c.rect(midx + 12, midy - 60, midx + 32, midy + 18, fill="#E2E8F0", outline="#CBD5E1")
            c.text(midx + 22, midy - 20, "-", size=26, color="#0F172A", anchor="mm", bold=True)
            c.text(midx - 12, midy - 20, "470uF", size=14, color="#FFFFFF", anchor="mm", bold=True)
            c.line(midx - 16, midy + 20, midx - 16, midy + 82, color="#DC2626", width=5)
            c.line(midx + 18, midy + 20, midx + 18, midy + 62, color="#334155", width=5)
            c.text(midx - 30, midy + 76, "+ 长脚\n(Pin 2)", size=13, color="#DC2626", anchor="rm", bold=True)
            c.text(midx + 30, midy + 56, "- 短脚\n(Pin 6)", size=13, color="#0F172A", anchor="lm", bold=True)

        c.rect(x1 + 12, y2 - 64, x2 - 12, y2 - 12, fill="#FEF2F2", outline="#FECACA", width=1, radius=8)
        c.text((x1 + x2) / 2, y2 - 38, cnote, size=14, color="#B91C1C", anchor="mm", bold=True)

    # Bottom-Right Checklist Panel (x=1620..2572, y=1280..1722)
    c.panel(1620, 1280, 2572, 1722, "六、焊好先测（不上电万用表 5 项必检 & 自检命令）", "#0F172A")
    checks = [
        "1. 认准 Pin1 方焊盘，测 USB-C 外壳确认 Pin6/9/14 为 GND，且 3.3V/5V 不短路。",
        "2. 返回键失效安全：断电时手把 BACK 与仪表 BACK 必须蜂鸣导通（<= 3Ω）。",
        "3. 防倒灌 & 静态电压：外加 3.05V 时 Pin1 必须 0.0V；接车后 4 路静态应稳在 ~3.0V。",
        "4. 驱动裕量 & 共地：330Ω 压降 >=1.5V、PC817C 导通 UP<0.3V；开大灯地差 <0.15V。",
        "5. 通电逐项命令行自检（先停 siqi-relay；联调完务必开启 OverlayFS 只读保护）：",
        "   • python3 -m relay.main --test-photomos     （BACK 3-4脚应 导通/断开 交替）",
        "   • python3 -m relay.main --test-sim-trigger  （UP-GND 应短接 1.5s 后断开）",
        "   • python3 -m relay.main --test-gpio         （短接各按键到地核对触发动作）",
    ]
    cy = 1352
    for idx, line_txt in enumerate(checks):
        col = "#1D4ED8" if line_txt.startswith("   •") else "#0F172A"
        c.text(1646, cy + idx * 44, line_txt, size=17, color=col, anchor="lm", bold=not line_txt.startswith("   •"))

    png_out = DOCS_DIR / "wiring_diagram.png"
    svg_out = DOCS_DIR / "wiring_diagram.svg"
    c.save(png_out, svg_out)
    print(f"Generated:\n  PNG: {png_out} ({png_out.stat().st_size} bytes)\n  SVG: {svg_out} ({svg_out.stat().st_size} bytes)")


if __name__ == "__main__":
    build_diagram()
