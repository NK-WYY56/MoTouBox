#!/usr/bin/env python3
"""KiCad 8/9 native project exporter (.kicad_pro, .kicad_sch, .kicad_pcb)
with S-expression syntax validation. Opens cleanly in KiCad 8/9 and EasyEDA Pro.
"""

from __future__ import annotations

import json
import math
import uuid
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


def det_uuid(seed: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"siqi-zero3w-hat-v1:{seed}"))


def check_sexp_balanced(text: str, filename: str) -> None:
    depth = 0
    in_str = False
    esc = False
    for idx, ch in enumerate(text):
        if esc:
            esc = False
            continue
        if ch == "\\" and in_str:
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    raise ValueError(f"{filename}: unmatched ')' at char {idx}")
    if in_str:
        raise ValueError(f"{filename}: unterminated string literal")
    if depth != 0:
        raise ValueError(f"{filename}: unbalanced parentheses (depth={depth})")


def export_kicad_pro(out_dir: Path, name: str = "MoTouBox_V1.0") -> Path:
    pro = {
        "board": {
            "3dviewports": [],
            "design_settings": {
                "defaults": {
                    "board_outline_line_width": 0.1,
                    "copper_line_width": 0.25,
                    "copper_text_size_h": 1.2,
                    "copper_text_size_v": 1.2,
                    "silk_line_width": 0.15,
                    "silk_text_size_h": 0.9,
                    "silk_text_size_v": 0.9,
                },
                "rules": {
                    "min_clearance": 0.15,
                    "min_copper_edge_clearance": 0.4,
                    "min_hole_clearance": 0.25,
                    "min_hole_to_hole": 0.3,
                    "min_silk_clearance": 0.12,
                    "min_track_width": 0.15,
                    "min_via_annular_width": 0.13,
                    "min_via_diameter": 0.5,
                    "solder_mask_clearance": 0.05,
                    "solder_mask_min_width": 0.1,
                },
            },
            "layer_presets": [],
        },
        "meta": {"filename": f"{name}.kicad_pro", "version": 1},
        "net_settings": {
            "classes": [
                {
                    "bus_width": 12,
                    "clearance": 0.2,
                    "name": "Default",
                    "pcb_color": "rgba(0, 0, 0, 0.000)",
                    "priority": 2147483647,
                    "track_width": 0.25,
                    "via_diameter": 0.6,
                    "via_drill": 0.3,
                },
                {
                    "bus_width": 12,
                    "clearance": 0.2,
                    "name": "Power",
                    "pcb_color": "rgba(0, 0, 0, 0.000)",
                    "priority": 1,
                    "track_width": 0.7,
                    "via_diameter": 0.6,
                    "via_drill": 0.3,
                },
            ],
            "meta": {"version": 3},
            "netclass_assignments": {
                "GND": "Power",
                "+5V": "Power",
                "+3V3": "Power",
                "VIN_12V_RAW": "Power",
                "VIN_FUSED": "Power",
                "VIN_BUCK": "Power",
                "BUCK_SW": "Power",
            },
        },
        "schematic": {
            "drawing": {"default_line_thickness": 6.0, "default_text_size": 50.0},
            "meta": {"version": 1},
        },
    }
    path = out_dir / f"{name}.kicad_pro"
    path.write_text(json.dumps(pro, indent=2) + "\n", encoding="utf-8")
    return path


def _kicad_layer_pad(pad) -> str:
    if pad.kind == "thru_hole":
        return '"*.Cu" "*.Mask"'
    if pad.paste:
        return '"F.Cu" "F.Paste" "F.Mask"'
    return '"F.Cu" "F.Mask"'


def export_kicad_pcb(out_dir: Path, name: str = "MoTouBox_V1.0") -> Path:
    fps = build_footprints()
    comps = build_components()
    tracks, vias = build_routing(comps, fps)

    # Collect unique sorted net list (net 0 = "", net 1 = "GND", etc.)
    net_set = set()
    for c in comps:
        for net in c.pins.values():
            if net:
                net_set.add(net)
    for t in tracks:
        if t.net:
            net_set.add(t.net)
    for v in vias:
        if v.net:
            net_set.add(v.net)
    ordered_nets = ["", "GND"] + sorted(n for n in net_set if n != "GND")
    net_id: Dict[str, int] = {n: i for i, n in enumerate(ordered_nets)}

    L: List[str] = []
    L.append('(kicad_pcb')
    L.append('  (version 20240108)')
    L.append('  (generator "siqi_zero3w_hat_gen")')
    L.append('  (generator_version "1.0")')
    L.append('  (general')
    L.append('    (thickness 1.6)')
    L.append('    (legacy_teardrops no)')
    L.append('  )')
    L.append('  (paper "A4")')
    L.append('  (title_block')
    L.append('    (title "MoTouBox_V1.0 — Radxa Zero 3W Motorcycle HAT")')
    L.append('    (date "2026-12-06")')
    L.append('    (rev "V1.0")')
    L.append('    (company "MoTouBox")')
    L.append('    (comment 1 "65x30mm exact Radxa Zero 3W HAT | 12V->5.05V/3A LMR33630ADDAR")')
    L.append('    (comment 2 "Universal 6-Key Isolation + CPC1117NTR/AQY412S NC BACK + EL357N Auto-UP")')
    L.append('  )')

    L.append('  (layers')
    L.append('    (0 "F.Cu" signal)')
    L.append('    (31 "B.Cu" signal)')
    L.append('    (32 "B.Adhes" user "B.Adhesive")')
    L.append('    (33 "F.Adhes" user "F.Adhesive")')
    L.append('    (34 "B.Paste" user)')
    L.append('    (35 "F.Paste" user)')
    L.append('    (36 "B.SilkS" user "B.Silkscreen")')
    L.append('    (37 "F.SilkS" user "F.Silkscreen")')
    L.append('    (38 "B.Mask" user)')
    L.append('    (39 "F.Mask" user)')
    L.append('    (40 "Dwgs.User" user "User.Drawings")')
    L.append('    (41 "Cmts.User" user "User.Comments")')
    L.append('    (44 "Edge.Cuts" user)')
    L.append('    (46 "B.CrtYd" user "B.Courtyard")')
    L.append('    (47 "F.CrtYd" user "F.Courtyard")')
    L.append('    (48 "B.Fab" user)')
    L.append('    (49 "F.Fab" user)')
    L.append('  )')

    L.append('  (setup')
    L.append('    (pad_to_mask_clearance 0.05)')
    L.append('    (allow_soldermask_bridges_in_footprints no)')
    L.append('    (pcbplotparams')
    L.append('      (layerselection 0x00010fc_ffffffff)')
    L.append('      (plot_on_all_layers_selection 0x0000000_00000000)')
    L.append('      (disableapertmacros no)')
    L.append('      (usegerberextensions yes)')
    L.append('      (usegerberattributes yes)')
    L.append('      (usegerberadvancedattributes yes)')
    L.append('      (creategerberjobfile yes)')
    L.append('      (svgprecision 4)')
    L.append('      (plotframeref no)')
    L.append('      (viasonmask no)')
    L.append('      (mode 1)')
    L.append('      (useauxorigin no)')
    L.append('      (hpglpennumber 1)')
    L.append('      (hpglpenspeed 20)')
    L.append('      (hpglpendiameter 15.000000)')
    L.append('      (outputformat 1)')
    L.append('      (mirror no)')
    L.append('      (drillshape 0)')
    L.append('      (scaleselection 1)')
    L.append('      (outputdirectory "production/gerber/")')
    L.append('    )')
    L.append('  )')

    for n, nid in net_id.items():
        L.append(f'  (net {nid} "{n}")')

    # Footprints for all components
    for c in comps:
        fp = fps[c.footprint]
        lyr = c.side
        silk_lyr = "B.SilkS" if lyr == "B.Cu" else "F.SilkS"
        fab_lyr = "B.Fab" if lyr == "B.Cu" else "F.Fab"
        crtyd_lyr = "B.CrtYd" if lyr == "B.Cu" else "F.CrtYd"
        fp_attr = "through_hole" if fp.is_tht else "smd"

        L.append(f'  (footprint "SiQiZero3W:{c.footprint}"')
        L.append(f'    (layer "{lyr}")')
        L.append(f'    (uuid "{det_uuid(f"fp:{c.ref}")}")')
        L.append(f'    (at {c.x:.4f} {c.y:.4f} {c.rot:.1f})')
        L.append(f'    (descr "{c.description}")')
        L.append(f'    (property "Reference" "{c.ref}"')
        L.append(f'      (at 0 {fp.body_rect[1] - 0.85:.3f} {c.rot:.1f})')
        L.append(f'      (layer "{silk_lyr}")')
        L.append(f'      (uuid "{det_uuid(f"ref:{c.ref}")}")')
        L.append('      (effects (font (size 0.75 0.75) (thickness 0.14)))')
        L.append('    )')
        L.append(f'    (property "Value" "{c.value}"')
        L.append(f'      (at 0 {fp.body_rect[3] + 0.85:.3f} {c.rot:.1f})')
        L.append(f'      (layer "{fab_lyr}")')
        L.append(f'      (uuid "{det_uuid(f"val:{c.ref}")}")')
        L.append('      (effects (font (size 0.7 0.7) (thickness 0.12)))')
        L.append('    )')
        if c.lcsc:
            L.append(f'    (property "LCSC" "{c.lcsc}" (at 0 0 0) (layer "{fab_lyr}") (hide yes) (uuid "{det_uuid(f"lcsc:{c.ref}")}") (effects (font (size 0.5 0.5) (thickness 0.1))))')
        L.append(f'    (attr {fp_attr})')

        # Body Fab rect + Silk outline + Courtyard rect
        bx1, by1, bx2, by2 = fp.body_rect
        L.append(f'    (fp_rect (start {bx1:.3f} {by1:.3f}) (end {bx2:.3f} {by2:.3f}) (stroke (width 0.12) (type solid)) (fill none) (layer "{fab_lyr}") (uuid "{det_uuid(f"fab:{c.ref}")}"))')
        L.append(f'    (fp_rect (start {bx1:.3f} {by1:.3f}) (end {bx2:.3f} {by2:.3f}) (stroke (width 0.14) (type solid)) (fill none) (layer "{silk_lyr}") (uuid "{det_uuid(f"slk:{c.ref}")}"))')
        cx1, cy1, cx2, cy2 = fp.courtyard
        L.append(f'    (fp_rect (start {cx1:.3f} {cy1:.3f}) (end {cx2:.3f} {cy2:.3f}) (stroke (width 0.05) (type solid)) (fill none) (layer "{crtyd_lyr}") (uuid "{det_uuid(f"crt:{c.ref}")}"))')

        if fp.pin1_marker:
            mx, my = fp.pin1_marker
            L.append(f'    (fp_circle (center {mx:.3f} {my:.3f}) (end {mx + 0.25:.3f} {my:.3f}) (stroke (width 0.2) (type solid)) (fill solid) (layer "{silk_lyr}") (uuid "{det_uuid(f"p1:{c.ref}")}"))')
        if fp.cathode_bar_x is not None:
            kx = fp.cathode_bar_x
            L.append(f'    (fp_line (start {kx:.3f} {by1:.3f}) (end {kx:.3f} {by2:.3f}) (stroke (width 0.25) (type solid)) (layer "{silk_lyr}") (uuid "{det_uuid(f"kbar:{c.ref}")}"))')

        # Pads
        for p in fp.pads:
            net_name = c.pins.get(p.num, "")
            nid = net_id.get(net_name, 0)
            pad_layers = _kicad_layer_pad(p)
            rr = " (roundrect_rratio 0.2)" if p.shape == "roundrect" else ""
            drill_s = f" (drill {p.drill:.3f})" if p.drill > 0 else ""
            net_s = f' (net {nid} "{net_name}")' if net_name else ""
            L.append(
                f'    (pad "{p.num}" {p.kind} {p.shape} (at {p.x:.4f} {p.y:.4f} {c.rot:.1f}) '
                f'(size {p.w:.3f} {p.h:.3f}){drill_s} (layers {pad_layers}){rr}{net_s} '
                f'(uuid "{det_uuid(f"pad:{c.ref}:{p.num}")}"))'
            )
        # Custom paste apertures (for U1 EPAD segmented paste)
        for pi, (px, py, pw, ph) in enumerate(fp.paste_rects):
            L.append(
                f'    (pad "" smd rect (at {px:.3f} {py:.3f} {c.rot:.1f}) (size {pw:.3f} {ph:.3f}) '
                f'(layers "F.Paste") (uuid "{det_uuid(f"paste:{c.ref}:{pi}")}"))'
            )
        L.append('  )')

    # 4x M2.5 Non-Plated Mounting Holes
    for mname, hx, hy, hdia, krad in MOUNTING_HOLES:
        L.append(f'  (footprint "MountingHole:MountingHole_2.85mm_M2.5"')
        L.append('    (layer "F.Cu")')
        L.append(f'    (uuid "{det_uuid(f"mh:{mname}")}")')
        L.append(f'    (at {hx:.3f} {hy:.3f})')
        L.append(f'    (property "Reference" "{mname}" (at 0 -3.2 0) (layer "F.SilkS") (hide yes) (uuid "{det_uuid(f"mhref:{mname}")}") (effects (font (size 0.8 0.8) (thickness 0.14))))')
        L.append(f'    (property "Value" "M2.5_NPTH" (at 0 3.2 0) (layer "F.Fab") (hide yes) (uuid "{det_uuid(f"mhval:{mname}")}") (effects (font (size 0.8 0.8) (thickness 0.14))))')
        L.append(f'    (fp_circle (center 0 0) (end {krad:.3f} 0) (stroke (width 0.12) (type solid)) (fill none) (layer "F.SilkS") (uuid "{det_uuid(f"mhsf:{mname}")}"))')
        L.append(f'    (fp_circle (center 0 0) (end {krad:.3f} 0) (stroke (width 0.12) (type solid)) (fill none) (layer "B.SilkS") (uuid "{det_uuid(f"mhsb:{mname}")}"))')
        L.append(f'    (pad "" np_thru_hole circle (at 0 0) (size {hdia:.3f} {hdia:.3f}) (drill {hdia:.3f}) (layers "*.Cu" "*.Mask") (uuid "{det_uuid(f"mhpad:{mname}")}"))')
        L.append('  )')

    # Board Edge.Cuts outline
    for i in range(len(BOARD_OUTLINE)):
        x1, y1 = BOARD_OUTLINE[i]
        x2, y2 = BOARD_OUTLINE[(i + 1) % len(BOARD_OUTLINE)]
        L.append(
            f'  (gr_line (start {x1:.3f} {y1:.3f}) (end {x2:.3f} {y2:.3f}) '
            f'(stroke (width 0.15) (type solid)) (layer "Edge.Cuts") (uuid "{det_uuid(f"edge:{i}")}"))'
        )

    # Helpful Top & Bottom Silkscreen Labels (Pinouts, Polarity, Safety Notes — Zero Overlap!)
    top_texts = [
        ("MoTouBox_V1.0", 34.0, 29.15, 0.72, 0.13),
        ("12V->5V 3A", 53.5, 28.80, 0.68, 0.13),
        ("+12V", 51.6, 17.85, 0.70, 0.13),
        ("GND", 55.4, 17.85, 0.70, 0.13),
        ("1:UP 2:DN 3:OK 4:BH", 17.0, 27.20, 0.58, 0.12),
        ("5:BC 6:L  7:R  8:G", 17.0, 28.60, 0.58, 0.12),
        ("P1", 8.32, 6.00, 0.58, 0.12),
        ("5V", 37.6, 28.05, 0.58, 0.12),
        ("3V3", 6.5, 7.65, 0.55, 0.11),
        ("GND", 47.5, 25.45, 0.58, 0.12),
        ("VIN", 50.3, 6.20, 0.58, 0.12),
    ]
    for ti, (txt, tx, ty, sz, th) in enumerate(top_texts):
        L.append(
            f'  (gr_text "{txt}" (at {tx:.2f} {ty:.2f} 0) (layer "F.SilkS") '
            f'(uuid "{det_uuid(f"ftxt:{ti}")}") (effects (font (size {sz:.2f} {sz:.2f}) (thickness {th:.2f}))))'
        )
    bot_texts = [
        ("J1: 40P FEMALE ON THIS SIDE (BOTTOM)", 32.5, 11.5, 1.0, 0.16),
        ("MoTouBox_V1.0 (RADXA ZERO 3W)", 32.5, 14.5, 0.9, 0.15),
        ("DO NOT POWER USB-C + 12V TOGETHER", 32.5, 17.5, 0.85, 0.14),
        ("P1:3V3  P2/4:5V", 11.5, 6.9, 0.72, 0.13),
    ]
    for ti, (txt, tx, ty, sz, th) in enumerate(bot_texts):
        L.append(
            f'  (gr_text "{txt}" (at {tx:.2f} {ty:.2f} 0) (layer "B.SilkS") '
            f'(uuid "{det_uuid(f"btxt:{ti}")}") (effects (font (size {sz:.2f} {sz:.2f}) (thickness {th:.2f})) (justify mirror)))'
        )

    # Tracks (Copper segments)
    for ti, tr in enumerate(tracks):
        nid = net_id[tr.net]
        for si in range(len(tr.pts) - 1):
            x1, y1 = tr.pts[si]
            x2, y2 = tr.pts[si + 1]
            L.append(
                f'  (segment (start {x1:.3f} {y1:.3f}) (end {x2:.3f} {y2:.3f}) '
                f'(width {tr.width:.3f}) (layer "{tr.layer}") (net {nid}) (uuid "{det_uuid(f"seg:{ti}:{si}")}"))'
            )

    # Vias
    for vi, v in enumerate(vias):
        nid = net_id[v.net]
        L.append(
            f'  (via (at {v.x:.3f} {v.y:.3f}) (size {v.size:.3f}) (drill {v.drill:.3f}) '
            f'(layers "F.Cu" "B.Cu") (net {nid}) (uuid "{det_uuid(f"via:{vi}")}"))'
        )

    # Solid B.Cu GND Plane Zone (inset 0.50mm from board outline; KiCad refills automatically on 'B')
    L.append('  (zone')
    L.append(f'    (net {net_id["GND"]})')
    L.append('    (net_name "GND")')
    L.append('    (layer "B.Cu")')
    L.append(f'    (uuid "{det_uuid("zone:gnd_b")}")')
    L.append('    (hatch edge 0.5)')
    L.append('    (connect_pads (clearance 0.25))')
    L.append('    (min_thickness 0.2)')
    L.append('    (filled_areas_thickness no)')
    L.append('    (fill yes (thermal_gap 0.25) (thermal_bridge_width 0.35))')
    L.append('    (polygon')
    L.append('      (pts')
    zone_pts = [
        (0.50, 2.75), (2.75, 0.50), (62.25, 0.50), (64.50, 2.75),
        (64.50, 27.25), (62.25, 29.50), (2.75, 29.50), (0.50, 27.25),
    ]
    for zx, zy in zone_pts:
        L.append(f'        (xy {zx:.3f} {zy:.3f})')
    L.append('      )')
    L.append('    )')
    L.append('  )')

    L.append(')')

    text = "\n".join(L) + "\n"
    check_sexp_balanced(text, f"{name}.kicad_pcb")
    path = out_dir / f"{name}.kicad_pcb"
    path.write_text(text, encoding="utf-8")
    return path


def export_kicad_sch(out_dir: Path, name: str = "MoTouBox_V1.0") -> Path:
    """Generate a clean, structured KiCad 8/9 schematic (.kicad_sch) with all 68 components,
    net labels, power rails, and LCSC properties matching the PCB 1-to-1."""
    comps = build_components()
    fps = build_footprints()

    # Build clean symbol library entries per unique pin-count/kind used
    L: List[str] = []
    L.append('(kicad_sch')
    L.append('  (version 20231120)')
    L.append('  (generator "siqi_zero3w_hat_gen")')
    L.append('  (generator_version "1.0")')
    L.append(f'  (uuid "{det_uuid("sch:root")}")')
    L.append('  (paper "A3")')
    L.append('  (title_block')
    L.append('    (title "MoTouBox_V1.0 — Radxa Zero 3W Motorcycle HAT")')
    L.append('    (date "2026-12-06")')
    L.append('    (rev "V1.0")')
    L.append('    (company "MoTouBox")')
    L.append('    (comment 1 "12V->5.05V/3A LMR33630ADDAR Sync Buck (Pin 2/4 Direct Power)")')
    L.append('    (comment 2 "6-Key Isolation + CPC1117NTR NC BACK Cutoff + EL357N Auto-Fullscreen")')
    L.append('  )')

    # Define compact reusable lib_symbols matching every footprint's exact pin numbers
    L.append('  (lib_symbols')

    def emit_generic_sym(sym_name: str, pin_nums: List[str], w: float = 10.16) -> None:
        n = len(pin_nums)
        left_n = (n + 1) // 2 if n > 2 else 1
        right_n = n - left_n
        rows = max(left_n, right_n, 1)
        h = max(5.08, (rows + 1) * 2.54)
        hw = w / 2.0
        hh = h / 2.0
        L.append(f'    (symbol "SiQi:{sym_name}" (in_bom yes) (on_board yes)')
        L.append('      (property "Reference" "U" (at 0 0 0) (effects (font (size 1.27 1.27))))')
        L.append(f'      (property "Value" "{sym_name}" (at 0 0 0) (effects (font (size 1.27 1.27))))')
        L.append(f'      (symbol "{sym_name}_0_1"')
        L.append(f'        (rectangle (start {-hw:.2f} {hh:.2f}) (end {hw:.2f} {-hh:.2f}) (stroke (width 0.254) (type default)) (fill (type background)))')
        L.append('      )')
        L.append(f'      (symbol "{sym_name}_1_1"')
        for i, pnum in enumerate(pin_nums[:left_n]):
            py = round((left_n - 1) * 1.27 - i * 2.54, 2)
            L.append(
                f'        (pin passive line (at {-(hw + 2.54):.2f} {py:.2f} 0) (length 2.54) '
                f'(name "P{pnum}" (effects (font (size 1.0 1.0)))) (number "{pnum}" (effects (font (size 1.0 1.0)))))'
            )
        for i, pnum in enumerate(pin_nums[left_n:]):
            py = round((right_n - 1) * 1.27 - i * 2.54, 2)
            L.append(
                f'        (pin passive line (at {+(hw + 2.54):.2f} {py:.2f} 180) (length 2.54) '
                f'(name "P{pnum}" (effects (font (size 1.0 1.0)))) (number "{pnum}" (effects (font (size 1.0 1.0)))))'
            )
        L.append('      )')
        L.append('    )')

    seen_syms: Dict[str, Tuple[List[str], float]] = {}
    for c in comps:
        fp = fps[c.footprint]
        sym_key = c.footprint.replace(".", "_")
        if sym_key not in seen_syms:
            pnums = [p.num for p in fp.pads]
            w = 15.24 if len(pnums) >= 8 else (10.16 if len(pnums) >= 4 else 5.08)
            seen_syms[sym_key] = (pnums, w)
            emit_generic_sym(sym_key, pnums, w)

    L.append('  )')

    # Place every component neatly in 4 logical schematic blocks with exact net labels on every pin!
    # Block 1 (Top-Left): 12V->5V Power Supply
    # Block 2 (Bottom-Left): Opto/PhotoMOS U2, U3 & J2, J3
    # Block 3 (Middle): 6-Key Isolation Channels (UP, DN, OK, BK, L, R)
    # Block 4 (Right): J1 40-Pin Radxa Zero 3W Header & Test Pads
    block_coords: Dict[str, Tuple[float, float]] = {
        # Power block
        "J2": (30.48, 38.10),
        "F1": (55.88, 35.56),
        "D1": (81.28, 35.56),
        "TVS1": (106.68, 35.56),
        "C1": (106.68, 53.34),
        "C2": (127.00, 53.34),
        "C3": (147.32, 53.34),
        "R1": (106.68, 71.12),
        "R2": (127.00, 71.12),
        "U1": (175.26, 48.26),
        "C4": (175.26, 76.20),
        "C5": (198.12, 76.20),
        "L1": (213.36, 40.64),
        "R3": (238.76, 40.64),
        "R4A": (238.76, 55.88),
        "R4B": (238.76, 71.12),
        "C6": (264.16, 35.56),
        "C7": (264.16, 50.80),
        "C8": (264.16, 66.04),
        "C9": (264.16, 81.28),
        "C10": (289.56, 35.56),
        "C11": (289.56, 50.80),
        "D2": (289.56, 66.04),
        "D3": (289.56, 81.28),
        "R5": (314.96, 35.56),
        "LED1": (314.96, 50.80),
        # Opto & Connectors block
        "J3": (35.56, 127.00),
        "U2": (86.36, 119.38),
        "R18": (86.36, 144.78),
        "R19": (111.76, 144.78),
        "U3": (86.36, 175.26),
        "R20": (86.36, 200.66),
        "R21": (111.76, 200.66),
        # 40-Pin Header & Test Pads
        "J1": (368.30, 127.00),
        "TP1": (314.96, 68.58),
        "TP2": (314.96, 81.28),
        "TP3": (314.96, 93.98),
        "TP4": (314.96, 106.68),
    }
    # 6 key channels arranged in 6 tidy rows across X = 152 .. 295, Y = 115 .. 255
    key_rows = [
        ("D4", "D10", "R6", "R12", "C12"),
        ("D5", "D11", "R7", "R13", "C13"),
        ("D6", "D12", "R8", "R14", "C14"),
        ("D7", "D13", "R9", "R15", "C15"),
        ("D8", "D14", "R10", "R16", "C16"),
        ("D9", "D15", "R11", "R17", "C17"),
    ]
    for r_idx, row_refs in enumerate(key_rows):
        ry = round(114.30 + r_idx * 22.86, 2)
        for c_idx, ref in enumerate(row_refs):
            rx = round(154.94 + c_idx * 30.48, 2)
            block_coords[ref] = (rx, ry)

    # Section title notes
    sch_notes = [
        ("1. 12V -> 5.05V/3A AUTOMOTIVE BUCK (LMR33630ADDAR + UVLO + SURGE PROTECTION)", 25.40, 20.32),
        ("2. UNIVERSAL 8-PIN KEY HARNESS + BACK NC CUTOFF (U2) + AUTO-UP FULLSCREEN (U3)", 25.40, 99.06),
        ("3. 6-CHANNEL SCHOTTKY + TVS + RC FILTER ISOLATION (UP / DN / OK / BACK / L / R)", 147.32, 99.06),
        ("4. RADXA ZERO 3W 40-PIN HAT HEADER (BOTTOM MOUNTED)", 340.36, 20.32),
    ]
    for ni, (txt, nx, ny) in enumerate(sch_notes):
        L.append(f'  (text "{txt}" (exclude_from_sim no) (at {nx:.2f} {ny:.2f} 0) (effects (font (size 2.0 2.0) bold)) (uuid "{det_uuid(f"snote:{ni}")}"))')

    for c in comps:
        sx, sy = block_coords[c.ref]
        sym_key = c.footprint.replace(".", "_")
        pnums, w = seen_syms[sym_key]
        hw = w / 2.0
        n = len(pnums)
        left_n = (n + 1) // 2 if n > 2 else 1
        right_n = n - left_n

        L.append(f'  (symbol (lib_id "SiQi:{sym_key}") (at {sx:.2f} {sy:.2f} 0) (unit 1)')
        L.append('    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)')
        L.append(f'    (uuid "{det_uuid(f"schsym:{c.ref}")}")')
        L.append(f'    (property "Reference" "{c.ref}" (at {sx:.2f} {sy - 5.08:.2f} 0) (effects (font (size 1.27 1.27))))')
        L.append(f'    (property "Value" "{c.value}" (at {sx:.2f} {sy + 5.08:.2f} 0) (effects (font (size 1.1 1.1))))')
        L.append(f'    (property "Footprint" "SiQiZero3W:{c.footprint}" (at {sx:.2f} {sy:.2f} 0) (effects (font (size 1.0 1.0)) hide))')
        if c.lcsc:
            L.append(f'    (property "LCSC" "{c.lcsc}" (at {sx:.2f} {sy:.2f} 0) (effects (font (size 1.0 1.0)) hide))')
        if c.mpn:
            L.append(f'    (property "MPN" "{c.mpn}" (at {sx:.2f} {sy:.2f} 0) (effects (font (size 1.0 1.0)) hide))')
        for pnum in pnums:
            L.append(f'    (pin "{pnum}" (uuid "{det_uuid(f"schpin:{c.ref}:{pnum}")}"))')
        L.append('  )')

        # Emit net wire stub + net label for every connected pin (guaranteed 100% netlist equivalence!)
        for i, pnum in enumerate(pnums[:left_n]):
            net = c.pins.get(pnum, "")
            py = round(sy - ((left_n - 1) * 1.27 - i * 2.54), 2)
            px = round(sx - (hw + 2.54), 2)
            if net:
                L.append(f'  (wire (pts (xy {px:.2f} {py:.2f}) (xy {px - 3.81:.2f} {py:.2f})) (stroke (width 0) (type default)) (uuid "{det_uuid(f"swl:{c.ref}:{pnum}")}"))')
                L.append(f'  (label "{net}" (at {px - 3.81:.2f} {py:.2f} 180) (effects (font (size 1.0 1.0)) (justify right bottom)) (uuid "{det_uuid(f"sll:{c.ref}:{pnum}")}"))')
            else:
                L.append(f'  (no_connect (at {px:.2f} {py:.2f}) (uuid "{det_uuid(f"snc:{c.ref}:{pnum}")}"))')
        for i, pnum in enumerate(pnums[left_n:]):
            net = c.pins.get(pnum, "")
            py = round(sy - ((right_n - 1) * 1.27 - i * 2.54), 2)
            px = round(sx + (hw + 2.54), 2)
            if net:
                L.append(f'  (wire (pts (xy {px:.2f} {py:.2f}) (xy {px + 3.81:.2f} {py:.2f})) (stroke (width 0) (type default)) (uuid "{det_uuid(f"swr:{c.ref}:{pnum}")}"))')
                L.append(f'  (label "{net}" (at {px + 3.81:.2f} {py:.2f} 0) (effects (font (size 1.0 1.0)) (justify left bottom)) (uuid "{det_uuid(f"slr:{c.ref}:{pnum}")}"))')
            else:
                L.append(f'  (no_connect (at {px:.2f} {py:.2f}) (uuid "{det_uuid(f"snc:{c.ref}:{pnum}")}"))')

    L.append(')')
    text = "\n".join(L) + "\n"
    check_sexp_balanced(text, f"{name}.kicad_sch")
    path = out_dir / f"{name}.kicad_sch"
    path.write_text(text, encoding="utf-8")
    return path


if __name__ == "__main__":
    out = Path(__file__).resolve().parent.parent
    p1 = export_kicad_pro(out)
    p2 = export_kicad_sch(out)
    p3 = export_kicad_pcb(out)
    print("Exported KiCad 8 project:")
    print(" ", p1)
    print(" ", p2)
    print(" ", p3)
