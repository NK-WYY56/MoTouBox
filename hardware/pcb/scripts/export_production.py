#!/usr/bin/env python3
"""RS-274X Gerber, Excellon 2 Drill, JLCPCB SMT BOM & Pick-and-Place CPL Exporter.

Coordinate convention:
- Bottom-left board corner = (0.000, 0.000), Top-right = (65.000, 30.000)
- X_gerber = X_kicad, Y_gerber = BOARD_H - Y_kicad
- Exact same origin shared by ALL Gerbers, Excellon Drills, and CPL_JLCPCB.csv!
"""

from __future__ import annotations

import csv
import math
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

from design_data import (
    BOARD_H,
    BOARD_OUTLINE,
    BOARD_W,
    MOUNTING_HOLES,
    Component,
    FootprintDef,
    Track,
    Via,
    build_components,
    build_footprints,
    build_routing,
    local_to_world,
)

# Minimal clean single-stroke Hershey-style uppercase/digit vector font (normalized 0..1 x 0..1, Y-up)
STROKE_FONT: Dict[str, List[List[Tuple[float, float]]]] = {
    "0": [[(0.1, 0), (0.9, 0), (0.9, 1), (0.1, 1), (0.1, 0)], [(0.15, 0.15), (0.85, 0.85)]],
    "1": [[(0.25, 0.8), (0.55, 1), (0.55, 0)], [(0.2, 0), (0.9, 0)]],
    "2": [[(0.1, 0.8), (0.3, 1), (0.75, 1), (0.9, 0.8), (0.9, 0.6), (0.1, 0), (0.9, 0)]],
    "3": [[(0.1, 0.85), (0.3, 1), (0.75, 1), (0.9, 0.8), (0.9, 0.6), (0.5, 0.5), (0.9, 0.4), (0.9, 0.15), (0.75, 0), (0.25, 0), (0.1, 0.15)]],
    "4": [[(0.75, 0), (0.75, 1), (0.1, 0.35), (0.95, 0.35)]],
    "5": [[(0.9, 1), (0.15, 1), (0.15, 0.55), (0.75, 0.55), (0.9, 0.4), (0.9, 0.15), (0.75, 0), (0.2, 0), (0.1, 0.15)]],
    "6": [[(0.85, 0.9), (0.65, 1), (0.25, 1), (0.1, 0.75), (0.1, 0.15), (0.25, 0), (0.75, 0), (0.9, 0.15), (0.9, 0.45), (0.75, 0.55), (0.1, 0.55)]],
    "7": [[(0.1, 1), (0.9, 1), (0.35, 0)]],
    "8": [[(0.25, 0.5), (0.1, 0.65), (0.1, 0.85), (0.25, 1), (0.75, 1), (0.9, 0.85), (0.9, 0.65), (0.75, 0.5), (0.25, 0.5), (0.1, 0.35), (0.1, 0.15), (0.25, 0), (0.75, 0), (0.9, 0.15), (0.9, 0.35), (0.75, 0.5)]],
    "9": [[(0.15, 0.1), (0.3, 0), (0.75, 0), (0.9, 0.25), (0.9, 0.85), (0.75, 1), (0.25, 1), (0.1, 0.85), (0.1, 0.55), (0.25, 0.45), (0.9, 0.45)]],
    "A": [[(0.05, 0), (0.5, 1), (0.95, 0)], [(0.23, 0.35), (0.77, 0.35)]],
    "B": [[(0.1, 0), (0.1, 1), (0.7, 1), (0.9, 0.85), (0.9, 0.65), (0.7, 0.52), (0.1, 0.52)], [(0.7, 0.52), (0.9, 0.38), (0.9, 0.15), (0.7, 0), (0.1, 0)]],
    "C": [[(0.9, 0.85), (0.75, 1), (0.25, 1), (0.1, 0.8), (0.1, 0.2), (0.25, 0), (0.75, 0), (0.9, 0.15)]],
    "D": [[(0.1, 0), (0.1, 1), (0.65, 1), (0.9, 0.75), (0.9, 0.25), (0.65, 0), (0.1, 0)]],
    "E": [[(0.9, 1), (0.1, 1), (0.1, 0), (0.9, 0)], [(0.1, 0.52), (0.72, 0.52)]],
    "F": [[(0.9, 1), (0.1, 1), (0.1, 0)], [(0.1, 0.52), (0.72, 0.52)]],
    "G": [[(0.9, 0.85), (0.75, 1), (0.25, 1), (0.1, 0.8), (0.1, 0.2), (0.25, 0), (0.75, 0), (0.9, 0.15), (0.9, 0.48), (0.55, 0.48)]],
    "H": [[(0.1, 0), (0.1, 1)], [(0.9, 0), (0.9, 1)], [(0.1, 0.52), (0.9, 0.52)]],
    "I": [[(0.25, 1), (0.75, 1)], [(0.5, 1), (0.5, 0)], [(0.25, 0), (0.75, 0)]],
    "J": [[(0.2, 1), (0.85, 1)], [(0.65, 1), (0.65, 0.2), (0.5, 0), (0.25, 0), (0.1, 0.15)]],
    "K": [[(0.1, 0), (0.1, 1)], [(0.9, 1), (0.1, 0.45), (0.9, 0)]],
    "L": [[(0.15, 1), (0.15, 0), (0.9, 0)]],
    "M": [[(0.05, 0), (0.05, 1), (0.5, 0.45), (0.95, 1), (0.95, 0)]],
    "N": [[(0.1, 0), (0.1, 1), (0.9, 0), (0.9, 1)]],
    "O": [[(0.25, 0), (0.75, 0), (0.9, 0.2), (0.9, 0.8), (0.75, 1), (0.25, 1), (0.1, 0.8), (0.1, 0.2), (0.25, 0)]],
    "P": [[(0.1, 0), (0.1, 1), (0.75, 1), (0.9, 0.85), (0.9, 0.6), (0.75, 0.45), (0.1, 0.45)]],
    "Q": [[(0.25, 0), (0.75, 0), (0.9, 0.2), (0.9, 0.8), (0.75, 1), (0.25, 1), (0.1, 0.8), (0.1, 0.2), (0.25, 0)], [(0.55, 0.25), (0.95, -0.05)]],
    "R": [[(0.1, 0), (0.1, 1), (0.75, 1), (0.9, 0.85), (0.9, 0.6), (0.75, 0.48), (0.1, 0.48)], [(0.55, 0.48), (0.9, 0)]],
    "S": [[(0.9, 0.85), (0.75, 1), (0.25, 1), (0.1, 0.85), (0.1, 0.65), (0.25, 0.52), (0.75, 0.48), (0.9, 0.35), (0.9, 0.15), (0.75, 0), (0.25, 0), (0.1, 0.15)]],
    "T": [[(0.05, 1), (0.95, 1)], [(0.5, 1), (0.5, 0)]],
    "U": [[(0.1, 1), (0.1, 0.2), (0.25, 0), (0.75, 0), (0.9, 0.2), (0.9, 1)]],
    "V": [[(0.1, 1), (0.5, 0), (0.9, 1)]],
    "W": [[(0.05, 1), (0.25, 0), (0.5, 0.6), (0.75, 0), (0.95, 1)]],
    "X": [[(0.1, 1), (0.9, 0)], [(0.1, 0), (0.9, 1)]],
    "Y": [[(0.1, 1), (0.5, 0.5), (0.9, 1)], [(0.5, 0.5), (0.5, 0)]],
    "Z": [[(0.1, 1), (0.9, 1), (0.1, 0), (0.9, 0)]],
    "+": [[(0.5, 0.15), (0.5, 0.85)], [(0.15, 0.5), (0.85, 0.5)]],
    "-": [[(0.15, 0.5), (0.85, 0.5)]],
    "_": [[(0.10, 0.0), (0.90, 0.0)]],
    ":": [[(0.45, 0.75), (0.55, 0.75)], [(0.45, 0.25), (0.55, 0.25)]],
    ".": [[(0.45, 0.05), (0.55, 0.05)]],
    "/": [[(0.15, 0), (0.85, 1)]],
    ">": [[(0.2, 0.85), (0.8, 0.5), (0.2, 0.15)]],
    "(": [[(0.7, 1), (0.35, 0.7), (0.35, 0.3), (0.7, 0)]],
    ")": [[(0.3, 1), (0.65, 0.7), (0.65, 0.3), (0.3, 0)]],
    " ": [],
}


def ky_to_gy(yk: float) -> float:
    return round(BOARD_H - yk, 6)


def fmt_g(val_mm: float) -> str:
    """Format mm to RS-274X 4.6 integer coordinate."""
    return str(int(round(val_mm * 1_000_000)))


class GerberWriter:
    """Clean RS-274X Gerber file generator supporting apertures, flashes, draws, regions, and LPD/LPC."""

    def __init__(self, layer_title: str, file_function: str) -> None:
        self.layer_title = layer_title
        self.file_function = file_function
        self.apertures: Dict[Tuple, int] = {}
        self.next_d = 10
        self.ops: List[str] = []
        self.cur_d: int = -1
        self.cur_pol: str = "D"

    def _ap_circle(self, dia: float) -> int:
        key = ("C", round(dia, 4))
        if key not in self.apertures:
            self.apertures[key] = self.next_d
            self.next_d += 1
        return self.apertures[key]

    def _ap_rect(self, w: float, h: float) -> int:
        key = ("R", round(w, 4), round(h, 4))
        if key not in self.apertures:
            self.apertures[key] = self.next_d
            self.next_d += 1
        return self.apertures[key]

    def set_polarity(self, pol: str) -> None:
        assert pol in ("D", "C")
        if self.cur_pol != pol:
            self.ops.append(f"%LP{pol}*%")
            self.cur_pol = pol

    def _select(self, dcode: int) -> None:
        if self.cur_d != dcode:
            self.ops.append(f"D{dcode}*")
            self.cur_d = dcode

    def flash_circle(self, xk: float, yk: float, dia: float) -> None:
        self._select(self._ap_circle(dia))
        self.ops.append(f"X{fmt_g(xk)}Y{fmt_g(ky_to_gy(yk))}D03*")

    def flash_rect(self, xk: float, yk: float, w: float, h: float) -> None:
        self._select(self._ap_rect(w, h))
        self.ops.append(f"X{fmt_g(xk)}Y{fmt_g(ky_to_gy(yk))}D03*")

    def draw_line(self, x1: float, y1: float, x2: float, y2: float, width: float) -> None:
        self._select(self._ap_circle(width))
        self.ops.append(f"X{fmt_g(x1)}Y{fmt_g(ky_to_gy(y1))}D02*")
        self.ops.append(f"X{fmt_g(x2)}Y{fmt_g(ky_to_gy(y2))}D01*")

    def draw_polyline(self, pts: List[Tuple[float, float]], width: float, closed: bool = False) -> None:
        if len(pts) < 2:
            return
        self._select(self._ap_circle(width))
        x0, y0 = pts[0]
        self.ops.append(f"X{fmt_g(x0)}Y{fmt_g(ky_to_gy(y0))}D02*")
        for x, y in pts[1:]:
            self.ops.append(f"X{fmt_g(x)}Y{fmt_g(ky_to_gy(y))}D01*")
        if closed:
            self.ops.append(f"X{fmt_g(x0)}Y{fmt_g(ky_to_gy(y0))}D01*")

    def draw_circle_outline(self, cx: float, cy: float, r: float, width: float, segs: int = 32) -> None:
        pts = [(cx + r * math.cos(2 * math.pi * i / segs), cy + r * math.sin(2 * math.pi * i / segs)) for i in range(segs)]
        self.draw_polyline(pts, width, closed=True)

    def fill_polygon(self, pts: List[Tuple[float, float]]) -> None:
        self.ops.append("G36*")
        x0, y0 = pts[0]
        self.ops.append(f"X{fmt_g(x0)}Y{fmt_g(ky_to_gy(y0))}D02*")
        for x, y in pts[1:]:
            self.ops.append(f"X{fmt_g(x)}Y{fmt_g(ky_to_gy(y))}D01*")
        self.ops.append(f"X{fmt_g(x0)}Y{fmt_g(ky_to_gy(y0))}D01*")
        self.ops.append("G37*")

    def draw_text(self, text: str, cx: float, cy: float, h: float = 0.8, stroke_w: float = 0.14, mirror_x: bool = False) -> None:
        s = text.upper()
        cw = h * 0.65
        gap = h * 0.28
        total_w = len(s) * cw + max(0, len(s) - 1) * gap
        start_x = cx - total_w / 2.0
        for idx, ch in enumerate(s):
            glyph = STROKE_FONT.get(ch, [])
            ox = start_x + idx * (cw + gap)
            for poly in glyph:
                pts = []
                for ux, uy in poly:
                    px = ox + ux * cw
                    if mirror_x:
                        px = 2 * cx - px
                    # glyph uy is Y-up (0=bottom, 1=top), KiCad Y is down!
                    py = cy + h / 2.0 - uy * h
                    pts.append((px, py))
                if len(pts) == 2 and pts[0] == pts[1]:
                    self.flash_circle(pts[0][0], pts[0][1], stroke_w * 1.4)
                else:
                    self.draw_polyline(pts, stroke_w, closed=False)

    def write(self, path: Path) -> None:
        lines = [
            f"G04 MoTouBox_V1.0 - {self.layer_title}*",
            f"%TF.FileFunction,{self.file_function}*%",
            "%TF.GenerationSoftware,MoTouBox,PCBGen,1.0*%",
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%LPD*%",
        ]
        for key, dcode in sorted(self.apertures.items(), key=lambda kv: kv[1]):
            if key[0] == "C":
                lines.append(f"%ADD{dcode}C,{key[1]:.4f}*%",)
            elif key[0] == "R":
                lines.append(f"%ADD{dcode}R,{key[1]:.4f}X{key[2]:.4f}*%",)
        lines.append("G01*")
        lines.extend(self.ops)
        lines.append("M02*")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_excellon(path: Path, holes: List[Tuple[float, float, float]], title: str) -> None:
    """Write standard Excellon 2 metric drill file matching bottom-left Gerber origin."""
    by_dia: Dict[float, List[Tuple[float, float]]] = defaultdict(list)
    for xk, yk, dia in holes:
        by_dia[round(dia, 3)].append((xk, ky_to_gy(yk)))

    lines = [
        "M48",
        f"; {title}",
        "; FORMAT={-:-/ absolute / metric / decimal}",
        "FMAT,2",
        "METRIC,TZ",
    ]
    tool_map: Dict[float, int] = {}
    for ti, dia in enumerate(sorted(by_dia.keys()), start=1):
        tool_map[dia] = ti
        lines.append(f"T{ti}C{dia:.3f}")
    lines.append("%")
    lines.append("G90")
    lines.append("G05")
    for dia in sorted(by_dia.keys()):
        lines.append(f"T{tool_map[dia]}")
        for gx, gy in by_dia[dia]:
            lines.append(f"X{gx:.4f}Y{gy:.4f}")
    lines.append("T0")
    lines.append("M30")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def export_production(pcb_dir: Path, name: str = "MoTouBox_V1.0") -> Dict[str, Path]:
    fps = build_footprints()
    comps = build_components()
    tracks, vias = build_routing(comps, fps)

    prod_dir = pcb_dir / "production"
    gerber_dir = prod_dir / "gerber"
    gerber_dir.mkdir(parents=True, exist_ok=True)

    f_cu = GerberWriter("Top Copper (F.Cu)", "Copper,L1,Top")
    b_cu = GerberWriter("Bottom Copper (B.Cu + Solid GND Plane)", "Copper,L2,Bot")
    f_mask = GerberWriter("Top Solder Mask (F.Mask)", "Soldermask,Top")
    b_mask = GerberWriter("Bottom Solder Mask (B.Mask)", "Soldermask,Bot")
    f_paste = GerberWriter("Top Solder Paste (F.Paste)", "Paste,Top")
    f_silk = GerberWriter("Top Silkscreen (F.SilkS)", "Legend,Top")
    b_silk = GerberWriter("Bottom Silkscreen (B.SilkS)", "Legend,Bot")
    edge = GerberWriter("Board Outline (Edge.Cuts)", "Profile,NP")

    pth_holes: List[Tuple[float, float, float]] = []
    npth_holes: List[Tuple[float, float, float]] = []

    MASK_EXP = 0.05  # +0.05mm per side (+0.10mm width/height)
    PLANE_CLR = 0.25 # 0.25mm clearance on B.Cu solid GND plane

    # -------------------------------------------------------------------------
    # 1. BOARD OUTLINE (Edge.Cuts)
    # -------------------------------------------------------------------------
    edge.draw_polyline(BOARD_OUTLINE, 0.15, closed=True)

    # -------------------------------------------------------------------------
    # 2. B.CU SOLID GND PLANE (RS-274X LPD base -> LPC anti-pads -> LPD pads/tracks/spokes!)
    # -------------------------------------------------------------------------
    b_cu.set_polarity("D")
    gnd_zone = [
        (0.50, 2.75), (2.75, 0.50), (62.25, 0.50), (64.50, 2.75),
        (64.50, 27.25), (62.25, 29.50), (2.75, 29.50), (0.50, 27.25),
    ]
    b_cu.fill_polygon(gnd_zone)

    # Clear mounting hole keepouts (R = 2.60mm -> D = 5.20mm) from B.Cu GND plane
    b_cu.set_polarity("C")
    for _, hx, hy, hdia, _ in MOUNTING_HOLES:
        b_cu.flash_circle(hx, hy, 5.20)
        npth_holes.append((hx, hy, hdia))

    # Clear anti-pads for ALL non-GND PTH pads, non-GND vias, and non-GND B.Cu traces,
    # PLUS thermal-relief clearance around GND PTH pads (so hand soldering J1/J2/J3 GND pins is easy!)
    for c in comps:
        fp = fps[c.footprint]
        rot_mod = int(round(c.rot)) % 180
        for p in fp.pads:
            if p.kind != "thru_hole":
                continue
            wx, wy = local_to_world(c.x, c.y, c.rot, p.x, p.y)
            pw, ph = (p.h, p.w) if rot_mod == 90 else (p.w, p.h)
            if p.shape == "circle":
                b_cu.flash_circle(wx, wy, pw + 2 * PLANE_CLR)
            else:
                b_cu.flash_rect(wx, wy, pw + 2 * PLANE_CLR, ph + 2 * PLANE_CLR)

    for v in vias:
        if v.net != "GND":
            b_cu.flash_circle(v.x, v.y, v.size + 2 * PLANE_CLR)

    for tr in tracks:
        if tr.layer == "B.Cu" and tr.net != "GND":
            b_cu.draw_polyline(list(tr.pts), tr.width + 2 * PLANE_CLR, closed=False)

    # Switch B.Cu back to Dark Polarity to draw actual pads, thermal relief spokes, vias, and B.Cu tracks!
    b_cu.set_polarity("D")

    # -------------------------------------------------------------------------
    # 3. COMPONENT PADS, MASK, PASTE, SILKSCREEN, AND DRILLS
    # -------------------------------------------------------------------------
    for c in comps:
        fp = fps[c.footprint]
        rot_mod = int(round(c.rot)) % 180

        # Component body & polarity on Silkscreen
        silk = b_silk if c.side == "B.Cu" else f_silk
        bx1, by1, bx2, by2 = fp.body_rect
        b_pts = [
            local_to_world(c.x, c.y, c.rot, bx1, by1),
            local_to_world(c.x, c.y, c.rot, bx2, by1),
            local_to_world(c.x, c.y, c.rot, bx2, by2),
            local_to_world(c.x, c.y, c.rot, bx1, by2),
        ]
        # Only draw non-pad-covering body silkscreen on large/key components (keeps silk ultra clean!)
        if c.ref in ("J1", "J2", "J3", "U1", "U2", "U3", "L1"):
            silk.draw_polyline(b_pts, 0.14, closed=True)
        elif c.ref in ("F1", "D1", "TVS1"):
            # Side rails only (IPC-7351: keep silkscreen completely off exposed gold SMD pads!)
            s1 = local_to_world(c.x, c.y, c.rot, bx1 * 0.45, by1 - 0.15)
            s2 = local_to_world(c.x, c.y, c.rot, bx2 * 0.45, by1 - 0.15)
            s3 = local_to_world(c.x, c.y, c.rot, bx1 * 0.45, by2 + 0.15)
            s4 = local_to_world(c.x, c.y, c.rot, bx2 * 0.45, by2 + 0.15)
            silk.draw_line(s1[0], s1[1], s2[0], s2[1], 0.14)
            silk.draw_line(s3[0], s3[1], s4[0], s4[1], 0.14)
        if fp.pin1_marker:
            mx, my = local_to_world(c.x, c.y, c.rot, fp.pin1_marker[0], fp.pin1_marker[1])
            silk.flash_circle(mx, my, 0.42)
        if fp.cathode_bar_x is not None:
            kx = fp.cathode_bar_x
            k1 = local_to_world(c.x, c.y, c.rot, kx, by1)
            k2 = local_to_world(c.x, c.y, c.rot, kx, by2)
            silk.draw_line(k1[0], k1[1], k2[0], k2[1], 0.24)

        for p in fp.pads:
            wx, wy = local_to_world(c.x, c.y, c.rot, p.x, p.y)
            pw, ph = (p.h, p.w) if rot_mod == 90 else (p.w, p.h)
            net_name = c.pins.get(p.num, "")

            if p.kind == "thru_hole":
                pth_holes.append((wx, wy, p.drill))
                # Draw copper on BOTH F.Cu & B.Cu
                if p.shape == "circle":
                    f_cu.flash_circle(wx, wy, pw)
                    b_cu.flash_circle(wx, wy, pw)
                    f_mask.flash_circle(wx, wy, pw + 2 * MASK_EXP)
                    b_mask.flash_circle(wx, wy, pw + 2 * MASK_EXP)
                else:
                    f_cu.flash_rect(wx, wy, pw, ph)
                    b_cu.flash_rect(wx, wy, pw, ph)
                    f_mask.flash_rect(wx, wy, pw + 2 * MASK_EXP, ph + 2 * MASK_EXP)
                    b_mask.flash_rect(wx, wy, pw + 2 * MASK_EXP, ph + 2 * MASK_EXP)
                # 4-spoke thermal relief on B.Cu for GND PTH pads!
                if net_name == "GND":
                    sp = max(pw, ph) / 2.0 + PLANE_CLR + 0.12
                    b_cu.draw_line(wx - sp, wy, wx + sp, wy, 0.35)
                    b_cu.draw_line(wx, wy - sp, wx, wy + sp, 0.35)
            else:
                # SMD on F.Cu
                if p.shape == "circle":
                    f_cu.flash_circle(wx, wy, pw)
                    if p.mask:
                        f_mask.flash_circle(wx, wy, pw + 2 * MASK_EXP)
                    if p.paste:
                        f_paste.flash_circle(wx, wy, pw)
                else:
                    f_cu.flash_rect(wx, wy, pw, ph)
                    if p.mask:
                        f_mask.flash_rect(wx, wy, pw + 2 * MASK_EXP, ph + 2 * MASK_EXP)
                    if p.paste:
                        f_paste.flash_rect(wx, wy, pw, ph)

        # Custom paste rectangles (U1 EPAD 4-quadrant paste stencil!)
        for px, py, pw, ph in fp.paste_rects:
            wx, wy = local_to_world(c.x, c.y, c.rot, px, py)
            rpw, rph = (ph, pw) if rot_mod == 90 else (pw, ph)
            f_paste.flash_rect(wx, wy, rpw, rph)

    # Mounting hole silkscreen keepout rings & mask clearance
    for _, hx, hy, hdia, krad in MOUNTING_HOLES:
        f_silk.draw_circle_outline(hx, hy, krad, 0.14)
        b_silk.draw_circle_outline(hx, hy, krad, 0.14)
        f_mask.flash_circle(hx, hy, hdia + 0.20)
        b_mask.flash_circle(hx, hy, hdia + 0.20)

    # -------------------------------------------------------------------------
    # 4. COPPER TRACKS & VIAS
    # -------------------------------------------------------------------------
    for tr in tracks:
        gw = f_cu if tr.layer == "F.Cu" else b_cu
        gw.draw_polyline(list(tr.pts), tr.width, closed=False)

    for v in vias:
        f_cu.flash_circle(v.x, v.y, v.size)
        b_cu.flash_circle(v.x, v.y, v.size)
        pth_holes.append((v.x, v.y, v.drill))

    # -------------------------------------------------------------------------
    # 5. CRISP SILKSCREEN LEGENDS (TOP & BOTTOM — ZERO OVERLAP!)
    # -------------------------------------------------------------------------
    f_silk.draw_text("MOTOUBOX_V1.0", 34.0, 29.15, h=0.68, stroke_w=0.13)
    f_silk.draw_text("12V-5V 3A", 53.5, 28.80, h=0.65, stroke_w=0.12)
    f_silk.draw_text("+12V", 51.6, 17.85, h=0.68, stroke_w=0.13)
    f_silk.draw_text("GND", 55.4, 17.85, h=0.68, stroke_w=0.13)
    f_silk.draw_text("1:UP 2:DN 3:OK 4:BH", 17.0, 27.20, h=0.55, stroke_w=0.11)
    f_silk.draw_text("5:BC 6:L  7:R  8:G", 17.0, 28.60, h=0.55, stroke_w=0.11)
    f_silk.draw_text("U1", 46.3, 17.20, h=0.72, stroke_w=0.13)
    f_silk.draw_text("L1", 40.7, 21.60, h=0.80, stroke_w=0.14)
    f_silk.draw_text("U2", 5.0, 18.20, h=0.72, stroke_w=0.13)
    f_silk.draw_text("U3", 5.0, 12.40, h=0.72, stroke_w=0.13)
    f_silk.draw_text("F1", 61.4, 19.20, h=0.68, stroke_w=0.13)
    f_silk.draw_text("D1", 61.4, 12.10, h=0.62, stroke_w=0.12)
    f_silk.draw_text("5V", 37.6, 28.05, h=0.58, stroke_w=0.11)
    f_silk.draw_text("3V3", 6.5, 7.65, h=0.52, stroke_w=0.11)
    f_silk.draw_text("GND", 47.5, 25.45, h=0.55, stroke_w=0.11)
    f_silk.draw_text("VIN", 50.3, 6.20, h=0.55, stroke_w=0.11)
    f_silk.draw_text("LED", 44.4, 25.45, h=0.52, stroke_w=0.11)
    f_silk.draw_text("P1", 8.32, 6.00, h=0.55, stroke_w=0.11)
    f_silk.draw_text("J2", 53.5, 25.40, h=0.75, stroke_w=0.13)
    f_silk.draw_text("J3", 17.0, 25.70, h=0.70, stroke_w=0.13)

    # Bottom silkscreen (mirrored X so it reads normally when looking at the bottom side!)
    b_silk.draw_text("J1 40P FEMALE ON BOTTOM", 32.5, 11.5, h=0.95, stroke_w=0.15, mirror_x=True)
    b_silk.draw_text("MOTOUBOX_V1.0", 32.5, 14.5, h=0.95, stroke_w=0.15, mirror_x=True)
    b_silk.draw_text("NO USB-C PWR WITH 12V", 32.5, 17.5, h=0.80, stroke_w=0.14, mirror_x=True)
    b_silk.draw_text("P1:3V3  P2/4:5V", 11.5, 6.90, h=0.68, stroke_w=0.13, mirror_x=True)

    # Write all Gerber & Drill files
    files: Dict[str, Path] = {
        "F.Cu": gerber_dir / f"{name}-F_Cu.gtl",
        "B.Cu": gerber_dir / f"{name}-B_Cu.gbl",
        "F.Mask": gerber_dir / f"{name}-F_Mask.gts",
        "B.Mask": gerber_dir / f"{name}-B_Mask.gbs",
        "F.Paste": gerber_dir / f"{name}-F_Paste.gtp",
        "F.SilkS": gerber_dir / f"{name}-F_Silkscreen.gto",
        "B.SilkS": gerber_dir / f"{name}-B_Silkscreen.gbo",
        "Edge.Cuts": gerber_dir / f"{name}-Edge_Cuts.gm1",
        "PTH": gerber_dir / f"{name}-PTH.drl",
        "NPTH": gerber_dir / f"{name}-NPTH.drl",
    }
    f_cu.write(files["F.Cu"])
    b_cu.write(files["B.Cu"])
    f_mask.write(files["F.Mask"])
    b_mask.write(files["B.Mask"])
    f_paste.write(files["F.Paste"])
    f_silk.write(files["F.SilkS"])
    b_silk.write(files["B.SilkS"])
    edge.write(files["Edge.Cuts"])
    write_excellon(files["PTH"], pth_holes, f"{name} Plated Through Holes")
    write_excellon(files["NPTH"], npth_holes, f"{name} Non-Plated Mounting Holes (M2.5)")

    # Pack JLCPCB Gerber ZIP
    zip_path = prod_dir / f"{name}_Gerber.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in files.values():
            zf.write(p, arcname=p.name)
    files["ZIP"] = zip_path

    # -------------------------------------------------------------------------
    # 6. JLCPCB SMT BOM (SMD Only) + FULL BOM (SMD + THT)
    # -------------------------------------------------------------------------
    # Group identical SMD parts by (value, footprint, lcsc)
    smd_groups: Dict[Tuple[str, str, str], List[Component]] = defaultdict(list)
    all_groups: Dict[Tuple[str, str, str, str], List[Component]] = defaultdict(list)
    for c in comps:
        if c.jlc_type == "DNP":
            continue
        all_groups[(c.value, c.footprint, c.lcsc, c.jlc_type)].append(c)
        if c.smt_populate:
            smd_groups[(c.value, c.footprint, c.lcsc)].append(c)

    bom_smt_path = prod_dir / "BOM_JLCPCB.csv"
    with bom_smt_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
        for (val, fp_name, lcsc), grp in sorted(smd_groups.items(), key=lambda kv: kv[1][0].ref):
            des = ",".join(c.ref for c in grp)
            w.writerow([val, des, fp_name, lcsc])
    files["BOM_SMT"] = bom_smt_path

    bom_full_path = prod_dir / "BOM_FULL_ALL_PARTS.csv"
    with bom_full_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Qty", "Value", "Footprint", "MPN", "LCSC Part #", "Assembly", "Description"])
        for (val, fp_name, lcsc, jtype), grp in sorted(all_groups.items(), key=lambda kv: (0 if kv[0][3] != "THT" else 1, kv[1][0].ref)):
            des = ", ".join(c.ref for c in grp)
            asm = "Hand-Solder THT" if jtype == "THT" else f"JLCPCB SMT ({jtype})"
            w.writerow([des, len(grp), val, fp_name, grp[0].mpn, lcsc, asm, grp[0].description])
    files["BOM_FULL"] = bom_full_path

    # -------------------------------------------------------------------------
    # 7. JLCPCB PICK-AND-PLACE CPL (Matching Bottom-Left Gerber Origin!)
    # -------------------------------------------------------------------------
    cpl_path = prod_dir / "CPL_JLCPCB.csv"
    with cpl_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        for c in comps:
            if not c.smt_populate:
                continue
            mid_x = f"{c.x:.4f}mm"
            mid_y = f"{ky_to_gy(c.y):.4f}mm"
            layer = "Top" if c.side == "F.Cu" else "Bottom"
            rot = (c.rot + c.jlc_rot_offset) % 360.0
            w.writerow([c.ref, mid_x, mid_y, layer, f"{rot:.1f}"])
    files["CPL"] = cpl_path

    return files


if __name__ == "__main__":
    pcb_root = Path(__file__).resolve().parent.parent
    out = export_production(pcb_root)
    print("Exported JLCPCB Production Package:")
    for k, p in out.items():
        print(f"  {k:10s}: {p} ({p.stat().st_size:,} bytes)")
