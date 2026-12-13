#!/usr/bin/env python3
"""Ultra-compact 100% SCREWLESS 3D-printable enclosure for MoTouBox_V1.0 + Radxa Zero 3W.

Uses RIGHT-HANDED 3D coordinates matching Bambu Studio / Gerber Y-up:
  y_3d = PCB_H - y_kicad
  - Front wall (Y = 0, facing viewer in Bambu Studio):
      * Left  (X =  7.2..26.8): J3 PH2.0-8P white key socket (upper)
      * Right (X = 35.0..60.4): Dual USB-C (lower)
      * Right (X = 49.4..57.6): J2 12V wire/plug exit (upper)
  - Back wall (Y = OUT_H): 40-Pin Header side (solid, splash-proof)
  - Left wall (X = 0): IPEX Wi-Fi antenna coax exit (near front-left) + cross-flow vents
  - Right wall (X = OUT_W): TF (microSD) card slot + cross-flow vents
  - Lid: LED1 5V red indicator hole + 4 snap-fit tabs + 4 downward clamping bosses
  - 4x printable 11.0mm middle spacers (zero screws, zero nuts, zero supports!)
"""

from __future__ import annotations

import math
import zipfile
from pathlib import Path
from typing import List, Tuple

import manifold3d as m3d
import numpy as np
import trimesh

# Exact PCB dimensions (Radxa Zero 3W & MoTouBox_V1.0)
PCB_W = 65.00
PCB_H = 30.00
HOLES_KICAD = [
    (3.55, 3.55),
    (61.40, 3.55),
    (3.55, 26.40),
    (61.40, 26.40),
]


def ky_to_y3d(yk: float) -> float:
    return PCB_H - yk


HOLES = [(hx, ky_to_y3d(hy)) for hx, hy in HOLES_KICAD]

# Ultra-compact enclosure parameters
XY_CLEAR = 0.45       # clearance around PCB per side
WALL = 2.00           # side wall thickness (allows 1.3mm blind pocket for micro-HDMI while staying 0.7mm sealed!)
FLOOR = 1.60          # bottom floor thickness
LID_T = 1.60          # top lid thickness
LIP_H = 3.20          # inner alignment lip height for snap-fit
LIP_T = 1.15          # inner lip wall thickness
LIP_CLEAR = 0.25      # lip fit clearance

IN_W = PCB_W + 2 * XY_CLEAR     # 65.90 mm
IN_H = PCB_H + 2 * XY_CLEAR     # 30.90 mm
OUT_W = IN_W + 2 * WALL         # 69.50 mm
OUT_H = IN_H + 2 * WALL         # 34.50 mm
BASE_H = 23.60                  # Z=0..23.60 mm (total assembled = 25.20 mm)
STANDOFF_H = 2.60               # Z=1.60..4.20 mm under Zero 3W
MID_SPACER_H = 11.00            # Z=5.80..16.80 mm between Zero 3W top & MoTouBox bottom
TOP_BOSS_H = 5.10               # Z=18.50..23.60 mm from Lid down onto MoTouBox top

# Board-to-case origin shift
OX = WALL + XY_CLEAR            # 2.25 mm
OY = WALL + XY_CLEAR            # 2.25 mm


def rounded_rect_2d(w: float, h: float, r: float, segs: int = 8) -> List[Tuple[float, float]]:
    pts: List[Tuple[float, float]] = []
    corners = [
        (w - r, h - r, 0.0, math.pi / 2),
        (r,     h - r, math.pi / 2, math.pi),
        (r,     r,     math.pi, 3 * math.pi / 2),
        (w - r, r,     3 * math.pi / 2, 2 * math.pi),
    ]
    for cx, cy, a0, a1 in corners:
        for i in range(segs + 1):
            a = a0 + (a1 - a0) * i / segs
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def extrude_rrect(x0: float, y0: float, w: float, h: float, r: float, z0: float, z1: float) -> m3d.Manifold:
    poly = rounded_rect_2d(w, h, min(r, w / 2 - 0.05, h / 2 - 0.05))
    cs = m3d.CrossSection([poly])
    return m3d.Manifold.extrude(cs, z1 - z0).translate([x0, y0, z0])


def box(x0: float, x1: float, y0: float, y1: float, z0: float, z1: float) -> m3d.Manifold:
    return m3d.Manifold.cube([x1 - x0, y1 - y0, z1 - z0]).translate([x0, y0, z0])


def cyl(cx: float, cy: float, r: float, z0: float, z1: float, segs: int = 32) -> m3d.Manifold:
    return m3d.Manifold.cylinder(z1 - z0, r, r, segs).translate([cx, cy, z0])


def build_snap_bead_x(x0: float, x1: float, y_inner: float, y_dir: float, z_mid: float, depth: float = 0.50, hh: float = 0.75) -> m3d.Manifold:
    """Build a 45-degree chamfered snap bead along X (support-free in Z!)."""
    b_back = box(x0, x1, min(y_inner, y_inner + y_dir * 0.05), max(y_inner, y_inner + y_dir * 0.05), z_mid - hh, z_mid + hh)
    b_tip = box(x0, x1, min(y_inner, y_inner + y_dir * depth), max(y_inner, y_inner + y_dir * depth), z_mid - 0.18, z_mid + 0.18)
    return m3d.Manifold.hull(b_back + b_tip)


def build_base() -> m3d.Manifold:
    # 1. Outer shell
    base = extrude_rrect(0.0, 0.0, OUT_W, OUT_H, 3.2, 0.0, BASE_H)

    # 2. Inner cavity
    cavity = extrude_rrect(WALL, WALL, IN_W, IN_H, 1.8, FLOOR, BASE_H + 1.0)
    base = base - cavity

    # 3. Four integrated bottom standoffs + Ø2.2mm alignment pins
    for hx, hy in HOLES:
        cx, cy = OX + hx, OY + hy
        base = base + cyl(cx, cy, 2.75, FLOOR, FLOOR + STANDOFF_H)
        base = base + cyl(cx, cy, 1.10, FLOOR + STANDOFF_H, FLOOR + STANDOFF_H + 1.30)

    # 4. FRONT WALL (Y = 0, facing viewer in Bambu Studio!)
    # 4a. Dual USB-C window (Zero 3W, Right side): board X = 35.0..60.4, Z = 5.2..10.8
    base = base - box(OX + 35.0, OX + 60.4, -1.5, WALL + 1.5, 5.2, 10.8)
    # 4a-2. micro-HDMI BLIND inner pocket (Zero 3W, Left side): board X = 8.5..16.5, Z = 5.2..9.8
    #       Recessed 1.3mm into the 2.0mm front wall (1.75mm past PCB edge) while keeping 0.7mm outer wall sealed!
    base = base - box(OX + 8.5, OX + 16.5, 0.70, WALL + 1.5, 5.2, 9.8)
    # 4b. J3 PH2.0-8P white key socket (MoTouBox, Left side): board X = 7.2..26.8, Z = 18.0..BASE_H+1
    base = base - box(OX + 7.2, OX + 26.8, -1.5, WALL + 1.5, 18.0, BASE_H + 1.0)
    # 4c. J2 12V wire/plug slot (MoTouBox, Right side): board X = 49.4..57.6, Z = 18.2..BASE_H+1
    base = base - box(OX + 49.4, OX + 57.6, -1.5, WALL + 1.5, 18.2, BASE_H + 1.0)

    # 5. RIGHT WALL (X = OUT_W): TF card slot + cross-flow vents
    #    TF slot is centered around Y_kicad = 15 -> Y_3d = 15 (range 7..23)
    base = base - box(OUT_W - WALL - 1.5, OUT_W + 1.5, OY + 7.0, OY + 23.0, 1.8, 6.2)   # TF card
    base = base - box(OUT_W - WALL - 1.5, OUT_W + 1.5, OY + 7.5, OY + 22.5, 9.0, 11.2)  # Vent 1
    base = base - box(OUT_W - WALL - 1.5, OUT_W + 1.5, OY + 7.5, OY + 22.5, 13.0, 15.2) # Vent 2

    # 6. LEFT WALL (X = 0): IPEX Wi-Fi antenna coax exit (near front-left Y_kicad=18..25.5 -> Y_3d=4.5..12.0) + vents
    base = base - box(-1.5, WALL + 1.5, OY + 4.5,  OY + 12.0, 5.5, 10.5)  # IPEX coax exit
    base = base - box(-1.5, WALL + 1.5, OY + 14.5, OY + 22.5, 8.0, 10.2)  # Vent 1 (beside coax)
    base = base - box(-1.5, WALL + 1.5, OY + 7.5,  OY + 22.5, 12.2, 14.4) # Vent 2 (cross-flow)

    # 7. Internal snap-fit groove recesses (2 on Back wall Y=WALL+IN_H, 1 on Front wall between J3 & J2)
    z_snap = BASE_H - 1.85
    for sx0, sx1 in [(14.0, 26.0), (43.5, 55.5)]:
        base = base - build_snap_bead_x(sx0, sx1, WALL + IN_H, +1.0, z_snap, depth=0.60, hh=0.85)
    base = base - build_snap_bead_x(32.0, 47.0, WALL, -1.0, z_snap, depth=0.60, hh=0.85)

    return base


def build_lid() -> m3d.Manifold:
    """Build screwless snap-fit lid in assembled coordinates, then flip 180 deg around X to print flat on Z=0."""
    z_top = BASE_H + LID_T
    z_bot = BASE_H - LIP_H

    # 1. Flat top plate
    lid = extrude_rrect(0.0, 0.0, OUT_W, OUT_H, 3.2, BASE_H, z_top)

    # 2. Inner alignment lip
    lip_outer = extrude_rrect(
        WALL + LIP_CLEAR, WALL + LIP_CLEAR,
        IN_W - 2 * LIP_CLEAR, IN_H - 2 * LIP_CLEAR,
        1.5, z_bot, BASE_H
    )
    lip_inner = extrude_rrect(
        WALL + LIP_CLEAR + LIP_T, WALL + LIP_CLEAR + LIP_T,
        IN_W - 2 * (LIP_CLEAR + LIP_T), IN_H - 2 * (LIP_CLEAR + LIP_T),
        1.0, z_bot - 0.5, BASE_H + 0.1
    )
    lip = lip_outer - lip_inner
    # Clear lip above J3 and J2 openings on Front wall (Y = 0)
    lip = lip - box(OX + 6.8, OX + 27.2, -1.0, WALL + 3.0, z_bot - 0.5, BASE_H + 0.1)
    lip = lip - box(OX + 49.0, OX + 58.0, -1.0, WALL + 3.0, z_bot - 0.5, BASE_H + 0.1)

    # Relief slots flanking snap tabs
    for rx in (13.2, 26.8, 42.7, 56.3):
        lip = lip - box(rx - 0.4, rx + 0.4, WALL + IN_H - LIP_CLEAR - LIP_T - 0.5, WALL + IN_H + 0.5, z_bot - 0.2, BASE_H - 0.5)
    for rx in (31.2, 47.8):
        lip = lip - box(rx - 0.4, rx + 0.4, WALL - 0.5, WALL + LIP_CLEAR + LIP_T + 0.5, z_bot - 0.2, BASE_H - 0.5)

    lid = lid + lip

    # 3. Matching snap-fit beads on outer face of Lid lip
    z_snap = BASE_H - 1.85
    for sx0, sx1 in [(14.2, 25.8), (43.7, 55.3)]:
        lid = lid + build_snap_bead_x(sx0, sx1, WALL + IN_H - LIP_CLEAR, +1.0, z_snap, depth=0.50, hh=0.70)
    lid = lid + build_snap_bead_x(32.2, 46.8, WALL + LIP_CLEAR, -1.0, z_snap, depth=0.50, hh=0.70)

    # 4. Four integrated downward clamping bosses pressing onto MoTouBox_V1.0 corners
    for hx, hy in HOLES:
        cx, cy = OX + hx, OY + hy
        lid = lid + cyl(cx, cy, 2.55, BASE_H - TOP_BOSS_H, BASE_H)

    # 5. LED1 (5V Red Power Indicator) viewing hole at KiCad (44.40, 26.80) -> Y_3d = 3.20
    lid = lid - cyl(OX + 44.40, OY + ky_to_y3d(26.80), 1.35, z_bot - 1.0, z_top + 1.0)

    # Flip 180 deg around X so outer top face lies flat on Z=0 for support-free printing
    lid = lid.rotate([180.0, 0.0, 0.0]).translate([0.0, OUT_H, z_top])
    return lid


def build_spacer() -> m3d.Manifold:
    """Printable 11.0mm middle spacer (flat bottom on Z=0, Ø2.2mm top locating pin for MoTouBox)."""
    body = cyl(0.0, 0.0, 2.65, 0.0, MID_SPACER_H)
    pin = cyl(0.0, 0.0, 1.10, MID_SPACER_H, MID_SPACER_H + 1.20)
    return body + pin


def manifold_to_trimesh(man: m3d.Manifold) -> trimesh.Trimesh:
    mesh = man.to_mesh()
    verts = np.asarray(mesh.vert_properties[:, :3], dtype=np.float64)
    faces = np.asarray(mesh.tri_verts, dtype=np.int64)
    return trimesh.Trimesh(vertices=verts, faces=faces, process=False)


def write_3mf(path: Path, parts: List[Tuple[str, trimesh.Trimesh]]) -> None:
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
        '</Types>\n'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        '  <Relationship Target="/3D/3dmodel.model" Id="rel0" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        '</Relationships>\n'
    )
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">',
        '  <resources>',
    ]
    for obj_id, (name, tm) in enumerate(parts, start=1):
        lines.append(f'    <object id="{obj_id}" name="{name}" type="model">')
        lines.append('      <mesh>')
        lines.append('        <vertices>')
        for v in tm.vertices:
            lines.append(f'          <vertex x="{v[0]:.4f}" y="{v[1]:.4f}" z="{v[2]:.4f}"/>')
        lines.append('        </vertices>')
        lines.append('        <triangles>')
        for f in tm.faces:
            lines.append(f'          <triangle v1="{int(f[0])}" v2="{int(f[1])}" v3="{int(f[2])}"/>')
        lines.append('        </triangles>')
        lines.append('      </mesh>')
        lines.append('    </object>')
    lines.append('  </resources>')
    lines.append('  <build>')
    for obj_id in range(1, len(parts) + 1):
        lines.append(f'    <item objectid="{obj_id}"/>')
    lines.append('  </build>')
    lines.append('</model>')
    model_xml = "\n".join(lines) + "\n"

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("3D/3dmodel.model", model_xml)


def main() -> None:
    out_dir = Path(__file__).resolve().parent
    base_m = build_base()
    lid_m = build_lid().translate([0.0, OUT_H + 8.0, 0.0])
    spacer_m = build_spacer()

    parts_m: List[Tuple[str, m3d.Manifold]] = [
        ("MoTouBox_Base", base_m),
        ("MoTouBox_Lid", lid_m),
    ]
    for idx in range(4):
        sx = OUT_W + 8.0 + (idx % 2) * 10.0
        sy = 8.0 + (idx // 2) * 10.0
        parts_m.append((f"MoTouBox_Spacer_{idx + 1}", spacer_m.translate([sx, sy, 0.0])))

    parts_tm: List[Tuple[str, trimesh.Trimesh]] = []
    for name, man in parts_m:
        tm = manifold_to_trimesh(man)
        assert tm.is_watertight, f"{name} is NOT watertight!"
        parts_tm.append((name, tm))

    out_3mf = out_dir / "MoTouBox_V1.0_Case.3mf"
    write_3mf(out_3mf, parts_tm)

    total_vol = sum(tm.volume for _, tm in parts_tm) / 1000.0
    print("=" * 68)
    print(f"Exported: {out_3mf} ({out_3mf.stat().st_size:,} bytes)")
    print(f"Outer Dimensions : {OUT_W:.1f} x {OUT_H:.1f} x {BASE_H + LID_T:.1f} mm (assembled)")
    print(f"Parts ({len(parts_tm)})       : " + ", ".join(n for n, _ in parts_tm))
    print(f"All Watertight   : True (total vol={total_vol:.2f} cm^3)")
    print("=" * 68)


if __name__ == "__main__":
    main()
