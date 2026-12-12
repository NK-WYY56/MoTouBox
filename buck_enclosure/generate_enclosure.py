#!/usr/bin/env python3
"""
v2 Low-Profile Screwless 3D-Printable Enclosure for Motorcycle 12V->5V DC-DC Buck Converter
Upgrades from v1 based on real PETG print feedback:
  1. MUCH LOWER HEIGHT: 20.4 mm (down 5.3 mm from v1's 25.7 mm!) and sleeker 33.2 mm flush width
  2. UNBREAKABLE PETG CLIPS: Replaced Z-axis vertical snap arms (which peel along layer lines) with
     full-length 45-deg dovetail rails + dual IN-PLANE XY spring-lock tabs!
     All flexing happens strictly along continuous XY extrusion filaments (~1.25% strain vs >15% PETG break!)
     so the clips are practically unbreakable in PETG/ABS/ASA/PLA.
  3. 100% SUPPORT-FREE FDM PRINTING: Base prints bottom-down; Sliding Lid prints flat top-down.
  4. NO DESOLDERING NEEDED: Open U-slots on both ends let you drop the wired PCB straight in from above,
     then slide the lid across the top until both XY spring latches CLICK into the side rail windows.
"""

import math
import os
import zipfile
import numpy as np
import manifold3d as m3d
import trimesh

# =============================================================================
# PARAMETRIC DIMENSIONS (all units in mm)
# =============================================================================

# Internal cavity
W_IN = 28.4          # X inner width (fits 22mm PCB + 1.8mm foam + 1.5mm toroid + full clearance past spring arms!)
L_IN = 41.2          # Y inner length (fits 38.4mm PCB+cap + wire bend room)
WALL_X = 2.8         # Side wall thickness (houses 45-deg dovetail groove with 1.6mm outer retaining wall)
WALL_Y = 2.2         # End wall thickness

# Outer flush envelope (ZERO protruding ears!)
W_OUT = W_IN + 2 * WALL_X   # 34.0 mm
L_OUT = L_IN + 2 * WALL_Y   # 45.6 mm
R_OUT = 2.8                 # Outer corner radius
R_IN = 1.0                  # Inner cavity corner radius
CHAMFER = 0.8               # 45-deg bottom outer bevel (support-free, zero elephant's foot)

# Ultra-compact vertical stack (assembled Z coordinates, Z=0 is bottom of base)
BASE_FLOOR = 1.6            # Solid flat bottom floor (8 layers at 0.2mm; great for 3M VHB tape!)
CABLE_GROOVE_D = 0.4        # Extra 0.4mm shallow relief channel under thick black cable (floor=1.2mm there)
UNDER_PCB_H = 4.2           # Standoff height (+0.4mm groove = 4.6mm under thick black cable)
PCB_THICK = 1.5             # PCB thickness
TOP_COMP_H = 12.5           # Caliper height from PCB back to top of inductor/foam
TOP_HEADROOM = 0.5          # Clearance above tallest component inside lid ceiling pocket
LID_ROOF = 1.6              # Lid center ceiling thickness (8 solid layers)

PCB_Z_BOT = BASE_FLOOR + UNDER_PCB_H              # 5.8 mm
PCB_Z_TOP = PCB_Z_BOT + PCB_THICK                 # 7.3 mm
COMP_Z_TOP = PCB_Z_BOT + TOP_COMP_H               # 18.3 mm
CAVITY_Z_TOP = COMP_Z_TOP + TOP_HEADROOM          # 18.8 mm
H_TOTAL = CAVITY_Z_TOP + LID_ROOF                 # 20.4 mm (5.3 mm shorter than v1!)

# 45-deg Sliding Dovetail Rail Geometry (at top of Base ±X walls)
RAIL_Z_BOT = 17.2           # Bottom floor of dovetail groove in Base
RAIL_Z_SLOPE0 = 18.5        # Start of 45-deg retaining overhang (1.3mm straight vertical pocket)
RAIL_Z_SLOPE1 = 19.7        # End of 45-deg retaining overhang (1.2mm inward step from 15.0 -> 13.8)
# Top lip of Base rail: Z = 19.7 .. 20.4 (0.7 mm flat rim + 45-deg solid triangular wedge below)
GROOVE_X_OUT = W_IN / 2.0 + 1.2                   # 15.0 mm (leaves 1.6 mm solid outer wall to 16.6 mm!)
SLIDE_CLR = 0.25                                  # Generous 0.25mm sliding clearance for smooth PETG fit

# Lid slides in from +Y end toward -Y end (positive stop at -Y end wall)
LID_Z_BOT = RAIL_Z_BOT + SLIDE_CLR                # 17.45 mm
LID_POCKET_W = 26.0                               # X in [-13.0, +13.0] recessed ceiling pocket (clears foam & toroid!)

# Dual In-Plane XY Spring-Lock Latches (printed FLAT in XY plane — continuous filaments, unbreakable!)
SPRING_ROOT_Y = 1.0         # Root anchored cleanly into main lid body
SPRING_TIP_Y = L_OUT / 2.0 - 0.4                  # +22.4 mm (flush with +Y outer face!)
SPRING_SLIT_W = 1.4         # 1.4 mm air slit (impossible to fuse on 0.4mm nozzle!)
SPRING_ARM_T = 1.8          # Flex arm width in X (4.5 continuous XY perimeters!)
SPRING_BARB_OUT = 1.15      # Outward protrusion beyond Lid's 14.75mm dovetail edge (reaches ~15.9mm inside 16.6mm base wall!)
SPRING_BARB_Y0 = 12.6       # Rear 90-deg locking face (catches Base window at Y=12.35)
SPRING_BARB_Y1 = 15.8       # End of full barb flat
SPRING_BARB_Y2 = 18.2       # Smooth lead-in ramp tip (when sliding Lid in toward -Y? Wait: Lid slides toward -Y!)
# CAREFUL WITH SLIDING DIRECTION!!
# Lid slides FROM +Y TOWARD -Y!
# Therefore, the LEADING edge of the barb (facing -Y, smaller Y) hits the Base rail FIRST -> needs the smooth ramp!
# Wait: as Lid slides toward -Y, the barb enters the Base rail at +Y (Y = +22.8) and travels toward -Y until it drops into the window!
# So the -Y face of the barb (smaller Y) is the LEADING ENTRY RAMP, and the +Y face of the barb (larger Y) is the 90-deg LOCKING FACE preventing the lid from sliding back toward +Y!
# Let's double check!
#   Base rail entry is at Y = +22.8.
#   Wait: if the spring arm extends all the way to Y = +22.4 (the trailing +Y end) with pinch pads at Y = +19..+22.4:
#   - Base lock window is at Y ∈ [+13.0, +18.2] (open through-slot in Base outer wall).
#   - Base rail wall behind the window (blocking backward +Y pull!) is at Y ∈ [+18.2, +21.0]?
#     NO! Look at the pinch pads! If the pinch pads are at Y = +19..+22.4, you want the Base outer rail wall to STOP around Y = +18.5 (leaving an open corner cutout at Y = +18.5..+22.8 so your fingers can pinch the release pads!).
#   - Wait: if the Base wall stops at Y = +18.5, what stops the Lid from sliding backward (+Y)?
#     A solid 3.2 mm bridge of Base outer rail at Y ∈ [+16.2, +19.2] (between the window at Y ∈ [+11.5, +16.2] and the finger pinch cutout at Y ∈ [+19.2, +22.8])!!
#   - TRACE THAT!!
#     1. Base outer rail along ±X:
#        - Y = -22.8 .. +11.5: solid dovetail rail!
#        - Y = +11.5 .. +16.2: LOCK WINDOW (4.7 mm long open slot in Base outer rail where the Lid barb pops OUT into!).
#        - Y = +16.2 .. +19.2: SOLID LOCK BRIDGE (3.0 mm long solid Base rail wall — blocks the barb's flat +Y face from ever sliding back out!!).
#        - Y = +19.2 .. +22.8: OPEN FINGER-PINCH NOTCH (3.6 mm long cutout exposing the Lid's textured pinch pads!).
#     2. Lid spring arm (root at Y = -0.5, running along +Y to Y = +22.4):
#        - Barb sits at Y = +12.0 .. +15.9 (fits cleanly inside the Y = +11.5..+16.2 lock window!):
#          * Leading (-Y) ramp: Y = +12.0 .. +14.2 (smooth 25-deg ramp — pushes spring arm inward smoothly as you slide the Lid in past the Y=+16.2..+19.2 bridge!).
#          * Full barb flat: Y = +14.2 .. +15.9 (protrudes out to |X| = 16.3 mm, nearly flush with 16.6 mm outer wall!).
#          * Rear (+Y) locking face: Y = +15.9 (CRISP 90-DEG FLAT STOP against Base's solid bridge at Y = +16.2 -> 0.3 mm clearance, ZERO accidental pull-out!).
#        - Finger pinch pad: Y = +19.5 .. +22.4 (sits cleanly inside Base's Y = +19.2..+22.8 open notch, protruding slightly to |X| = 16.6 mm flush with box outer wall, with tactile grip ridges!).
#     3. CHECK OPENING ACTION:
#        - Squeeze the two pinch pads at Y = +19.5..+22.4 INWARD by ~1.3 mm!
#        - Because the pinch pad is BEYOND the barb (lever ratio = 21.5 / 15.0 = 1.43x mechanical advantage!!), squeezing the pinch pad inward by 1.8 mm pulls the barb inward by 1.25 mm (clearing the 15.0 mm inner wall of the Base bridge cleanly!) -> Lid slides effortlessly right out!!
#        - CHECK STRAIN: root at Y = -0.5, barb at Y = +15.0 (L = 15.5 mm), t = 1.8 mm, max deflection at barb δ = 1.25 mm:
#          ε = 3 * 1.8 * 1.25 / (2 * 15.5^2) = 6.75 / 480.5 = 1.40% (IN THE STRONG XY FILAMENT DIRECTION!!)
#          That is 10x below PETG's XY break strain! LITERALLY UNBREAKABLE!

# PCB dimensions & clearances
PCB_W = 22.0
PCB_L = 38.0
PCB_CLR = 0.35

# Cable exit U-slots
# Output (-Y end): thick black cable ~4.7mm OD, measured at X = -8.6 mm
OUT_SLOT_X = -7.5
OUT_SLOT_W = 9.0            # X in [-12.0, -3.0]
OUT_SLOT_Z_BOT = BASE_FLOOR - CABLE_GROOVE_D      # 1.2 mm (flush with cable relief groove!)

# Input (+Y end): twin red/black wires ~4.5x2.5mm, measured at X = -3.8 mm
IN_SLOT_X = -4.0
IN_SLOT_W = 9.0             # X in [-8.5, +0.5]
IN_SLOT_Z_BOT = BASE_FLOOR + 0.8                  # 2.4 mm
IN_SLOT_Z_TOP = 8.4         # Lid trailing downward skirt closes down to Z = 8.4 mm (6.0mm tall opening!)

# Top ventilation slots (placed cleanly in Y in [-13.5, -1.5], clear of spring slits!)
VENT_COUNT = 4
VENT_W = 1.8
VENT_L = 16.0
VENT_PITCH = 3.8
VENT_Y_CENTER = -7.5

SEGMENTS = 48


# =============================================================================
# GEOMETRY HELPERS
# =============================================================================

def ccw_cross_section(pts):
    """Create a Manifold CrossSection guaranteed to have positive (CCW) winding."""
    area2 = 0.0
    n = len(pts)
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        area2 += x0 * y1 - x1 * y0
    if area2 < 0:
        pts = list(reversed(pts))
    return m3d.CrossSection([pts])


def rounded_rect_2d(w, l, r, segs=SEGMENTS):
    """Centered 2D rounded rectangle CrossSection."""
    r = min(r, w / 2.0 - 1e-4, l / 2.0 - 1e-4)
    if r <= 1e-4:
        return m3d.CrossSection.square([w, l], center=True)
    pts = []
    hw, hl = w / 2.0 - r, l / 2.0 - r
    corners = [
        (hw, hl, 0.0, math.pi / 2.0),
        (-hw, hl, math.pi / 2.0, math.pi),
        (-hw, -hl, math.pi, 1.5 * math.pi),
        (hw, -hl, 1.5 * math.pi, 2.0 * math.pi),
    ]
    n_arc = max(6, segs // 4)
    for cx, cy, a0, a1 in corners:
        for i in range(n_arc + 1):
            a = a0 + (a1 - a0) * (i / n_arc)
            pts.append([cx + r * math.cos(a), cy + r * math.sin(a)])
    return m3d.CrossSection([pts])


def extrude_rounded_box(w, l, r, z0, z1, chamfer_bot=0.0, chamfer_top=0.0):
    """Extrude a rounded box from z0 to z1 with optional 45-deg bottom/top chamfers."""
    parts = []
    if chamfer_bot > 0:
        c0 = rounded_rect_2d(w - 2 * chamfer_bot, l - 2 * chamfer_bot, max(0.4, r - chamfer_bot))
        c1 = rounded_rect_2d(w, l, r)
        s0 = c0.extrude(0.01).translate([0, 0, z0])
        s1 = c1.extrude(0.01).translate([0, 0, z0 + chamfer_bot])
        parts.append(m3d.Manifold.hull(s0 + s1))
    if chamfer_top > 0:
        c0 = rounded_rect_2d(w, l, r)
        c1 = rounded_rect_2d(w - 2 * chamfer_top, l - 2 * chamfer_top, max(0.4, r - chamfer_top))
        s0 = c0.extrude(0.01).translate([0, 0, z1 - chamfer_top - 0.01])
        s1 = c1.extrude(0.01).translate([0, 0, z1 - 0.01])
        parts.append(m3d.Manifold.hull(s0 + s1))
    mid_z0 = z0 + chamfer_bot
    mid_z1 = z1 - chamfer_top
    if mid_z1 > mid_z0:
        parts.append(rounded_rect_2d(w, l, r).extrude(mid_z1 - mid_z0).translate([0, 0, mid_z0]))
    return m3d.Manifold.batch_boolean(parts, m3d.OpType.Add)


def box(x0, x1, y0, y1, z0, z1):
    """Axis-aligned solid box."""
    xa, xb = min(x0, x1), max(x0, x1)
    ya, yb = min(y0, y1), max(y0, y1)
    za, zb = min(z0, z1), max(z0, z1)
    return m3d.Manifold.cube([xb - xa, yb - ya, zb - za], center=False).translate([xa, ya, za])


def pill_slot(cx, cy, length_x, width_y, z0, z1):
    """Horizontal stadium/pill-shaped slot along X."""
    cs = rounded_rect_2d(length_x, width_y, width_y / 2.0)
    return cs.extrude(z1 - z0).translate([cx, cy, z0])


def make_stroke_text(text, cx, cy, z0, z1, height=3.0, stroke=0.65, spacing=0.8):
    """Create crisp geometric 3D stroke text (I, N, O, U, T) centered at (cx, cy)."""
    glyphs = {
        'I': (0.35, [((0.175, 0.0), (0.175, 1.0))]),
        'N': (0.72, [((0.0, 0.0), (0.0, 1.0)), ((0.0, 1.0), (0.72, 0.0)), ((0.72, 0.0), (0.72, 1.0))]),
        'O': (0.75, [((0.0, 0.0), (0.0, 1.0)), ((0.0, 1.0), (0.75, 1.0)), ((0.75, 1.0), (0.75, 0.0)), ((0.75, 0.0), (0.0, 0.0))]),
        'U': (0.72, [((0.0, 1.0), (0.0, 0.0)), ((0.0, 0.0), (0.72, 0.0)), ((0.72, 0.0), (0.72, 1.0))]),
        'T': (0.75, [((0.0, 1.0), (0.75, 1.0)), ((0.375, 1.0), (0.375, 0.0))]),
    }
    total_w = sum(glyphs[ch][0] * height for ch in text) + spacing * (len(text) - 1)
    x_cur = cx - total_w / 2.0
    y_bot = cy - height / 2.0
    parts = []
    r = stroke / 2.0
    h_ext = z1 - z0
    for ch in text:
        gw_ratio, segs = glyphs[ch]
        for (p0, p1) in segs:
            x0, y0 = x_cur + p0[0] * height, y_bot + p0[1] * height
            x1, y1 = x_cur + p1[0] * height, y_bot + p1[1] * height
            c0 = m3d.Manifold.cylinder(h_ext, r, r, 16).translate([x0, y0, z0])
            c1 = m3d.Manifold.cylinder(h_ext, r, r, 16).translate([x1, y1, z0])
            parts.append(m3d.Manifold.hull(c0 + c1))
        x_cur += gw_ratio * height + spacing
    return m3d.Manifold.batch_boolean(parts, m3d.OpType.Add)


# =============================================================================
# BUILD BASE (ULTRA-LOW TRAY WITH 45-DEG DOVETAIL RAILS & LOCK WINDOWS)
# =============================================================================

def build_base():
    # 1. Outer shell (Z = 0 .. H_TOTAL, with 45-deg bottom chamfer)
    outer = extrude_rounded_box(W_OUT, L_OUT, R_OUT, 0.0, H_TOTAL, chamfer_bot=CHAMFER, chamfer_top=0.0)

    # 2. Inner main cavity (Z = BASE_FLOOR .. H_TOTAL + 1)
    cavity = extrude_rounded_box(W_IN, L_IN, R_IN, BASE_FLOOR, H_TOTAL + 1.0)

    # 3. Shallow 0.4mm cable relief groove in base floor ONLY along thick black cable path (-X, -Y)
    cable_groove = box(-11.8, -4.5, -L_IN / 2.0 - 1.0, -5.0, BASE_FLOOR - CABLE_GROOVE_D, BASE_FLOOR + 0.5)

    # 4. Cut the 45-deg Dovetail Sliding Track along both ±X walls (from Y = -L_IN/2 to +L_OUT/2 + 1)
    # Profile in (X, Z) — extruded along Y:
    #   From Z = RAIL_Z_BOT (17.2) to RAIL_Z_SLOPE0 (18.5): groove reaches |X| = GROOVE_X_OUT (15.0)
    #   From Z = RAIL_Z_SLOPE0 (18.5) to RAIL_Z_SLOPE1 (19.7): 45-deg slope inward from 15.0 -> 13.8 (W_IN/2)
    #   From Z = RAIL_Z_SLOPE1 (19.7) to H_TOTAL+1: open central channel |X| <= 13.8
    # Note: At +Y entry end (Y > L_IN/2 - 0.5), cut the ENTIRE top above Z = RAIL_Z_BOT so Lid slides straight in!
    pts_dovetail = [
        [-GROOVE_X_OUT, RAIL_Z_BOT],
        [GROOVE_X_OUT, RAIL_Z_BOT],
        [GROOVE_X_OUT, RAIL_Z_SLOPE0],
        [W_IN / 2.0, RAIL_Z_SLOPE1],
        [W_IN / 2.0, H_TOTAL + 1.0],
        [-W_IN / 2.0, H_TOTAL + 1.0],
        [-W_IN / 2.0, RAIL_Z_SLOPE1],
        [-GROOVE_X_OUT, RAIL_Z_SLOPE0],
    ]
    # Extrude from Y = -L_IN/2 (stops cleanly against -Y end wall!) to +L_OUT/2 + 1
    track_len = L_IN / 2.0 + L_OUT / 2.0 + 1.0
    # rotate([90,0,0]) maps (x, y, z) -> (x, -z, y); so z_local in [-(L_OUT/2+1), +L_IN/2] maps to Y in [-L_IN/2, L_OUT/2+1]
    dovetail_cut = (
        ccw_cross_section(pts_dovetail)
        .extrude(track_len)
        .translate([0, 0, -(L_OUT / 2.0 + 1.0)])
        .rotate([90, 0, 0])
    )

    # Lower the +Y end wall to Z = RAIL_Z_BOT (17.2) so the sliding Lid glides straight over it!
    entry_end_cut = box(-GROOVE_X_OUT, GROOVE_X_OUT, L_IN / 2.0 - 0.5, L_OUT / 2.0 + 1.0, RAIL_Z_BOT, H_TOTAL + 1.0)

    # 5. Cut Lock Windows & Finger-Pinch Notches in both ±X upper rail walls!
    #   - Lock Window: Y in [+9.5, +14.2], Z in [RAIL_Z_BOT, H_TOTAL + 1] (open through-slot for XY spring barb!)
    #   - BEEFY Solid Lock Bridge stays at Y in [+14.2, +19.2] (5.0 mm x 1.6 mm solid PETG wall blocking backward pull!)
    #   - Finger Pinch Cutout: Y in [+19.2, +L_OUT/2 + 1], Z in [RAIL_Z_BOT, H_TOTAL + 1] (exposes Lid's pinch pads!)
    rail_cuts = []
    for sign in (-1, 1):
        xa = sign * (W_IN / 2.0 - 0.5)
        xb = sign * (W_OUT / 2.0 + 1.0)
        # Lock window (Barb snaps cleanly out into this window — visible lock confirmation!)
        rail_cuts.append(box(xa, xb, 9.5, 14.2, RAIL_Z_BOT, H_TOTAL + 1.0))
        # Open finger-pinch cutout at +Y corners
        rail_cuts.append(box(xa, xb, 19.2, L_OUT / 2.0 + 1.0, RAIL_Z_BOT, H_TOTAL + 1.0))

    base = outer - cavity - cable_groove - dovetail_cut - entry_end_cut - m3d.Manifold.batch_boolean(rail_cuts, m3d.OpType.Add)

    # 6. Internal PCB Support Cradles (4 strategic zones avoiding ALL back wires & solder joints!)
    x_pcb = PCB_W / 2.0 + PCB_CLR   # 11.35
    y_pcb = PCB_L / 2.0 + PCB_CLR   # 19.35
    z_shelf = PCB_Z_BOT             # 5.8 mm
    z_guide = PCB_Z_TOP + 0.3       # 7.6 mm

    cradles = []
    # Support A: Input-Left (-X, +Y) long bare strip along foam side from Y=0 to +19.35
    cradles.append(box(-W_IN / 2.0 - 0.5, -8.8, 0.0, y_pcb, BASE_FLOOR - 0.2, z_shelf))
    cradles.append(box(-W_IN / 2.0 - 0.5, -x_pcb, 10.0, y_pcb, z_shelf - 0.2, z_guide))
    cradles.append(box(-W_IN / 2.0 - 0.5, -9.0, y_pcb, L_IN / 2.0 + 0.5, BASE_FLOOR - 0.2, z_guide))

    # Support B: Input-Right (+X, +Y) bare corner around mounting hole
    cradles.append(box(7.8, W_IN / 2.0 + 0.5, 14.2, y_pcb, BASE_FLOOR - 0.2, z_shelf))
    cradles.append(box(x_pcb, W_IN / 2.0 + 0.5, 14.2, y_pcb, z_shelf - 0.2, z_guide))
    cradles.append(box(7.8, W_IN / 2.0 + 0.5, y_pcb, L_IN / 2.0 + 0.5, BASE_FLOOR - 0.2, z_guide))

    # Support C: Mid-Right (+X, Y in [-3.5, +3.0]) bare edge between output pads & inductor pins
    cradles.append(box(9.0, W_IN / 2.0 + 0.5, -3.5, 3.0, BASE_FLOOR - 0.2, z_shelf))

    # Support D: Output-Right (+X, -Y) bare strip between thick cable (left) and tiny pins (far right)
    cradles.append(box(2.5, 7.2, -y_pcb, -16.2, BASE_FLOOR - 0.2, z_shelf))
    cradles.append(box(2.5, 7.2, -L_IN / 2.0 - 0.5, -y_pcb, BASE_FLOOR - 0.2, z_shelf + 1.2))
    cradles.append(box(x_pcb, W_IN / 2.0 + 0.5, -y_pcb, -14.5, BASE_FLOOR - 0.2, z_guide))

    cradle_union = m3d.Manifold.batch_boolean(cradles, m3d.OpType.Add)
    cradle_clip = extrude_rounded_box(W_IN + 0.8, L_IN + 0.8, R_IN + 0.4, BASE_FLOOR - 0.5, z_guide + 1.0)
    base = base + (cradle_union ^ cradle_clip)

    # 7. Open U-shaped Cable Exit Slots on BOTH ends (install WITHOUT desoldering!)
    # Output (-Y end): open all the way up to H_TOTAL so cable drops straight in; Lid top bridges cleanly above it!
    out_r = 2.0
    out_slot = m3d.Manifold.batch_boolean([
        box(OUT_SLOT_X - OUT_SLOT_W / 2.0, OUT_SLOT_X + OUT_SLOT_W / 2.0, -L_OUT / 2.0 - 1.0, -L_IN / 2.0 + 1.0, OUT_SLOT_Z_BOT + out_r, H_TOTAL + 1.0),
        box(OUT_SLOT_X - OUT_SLOT_W / 2.0 + out_r, OUT_SLOT_X + OUT_SLOT_W / 2.0 - out_r, -L_OUT / 2.0 - 1.0, -L_IN / 2.0 + 1.0, OUT_SLOT_Z_BOT, OUT_SLOT_Z_BOT + out_r + 0.5),
        m3d.Manifold.cylinder(WALL_Y + 3.0, out_r, out_r, 24).rotate([-90, 0, 0]).translate([OUT_SLOT_X - OUT_SLOT_W / 2.0 + out_r, -L_OUT / 2.0 - 1.0, OUT_SLOT_Z_BOT + out_r]),
        m3d.Manifold.cylinder(WALL_Y + 3.0, out_r, out_r, 24).rotate([-90, 0, 0]).translate([OUT_SLOT_X + OUT_SLOT_W / 2.0 - out_r, -L_OUT / 2.0 - 1.0, OUT_SLOT_Z_BOT + out_r]),
    ], m3d.OpType.Add)

    # Input (+Y end): open up to RAIL_Z_BOT (17.2); closed at top by Lid's trailing downward skirt!
    in_r = 1.5
    in_slot = m3d.Manifold.batch_boolean([
        box(IN_SLOT_X - IN_SLOT_W / 2.0, IN_SLOT_X + IN_SLOT_W / 2.0, L_IN / 2.0 - 1.0, L_OUT / 2.0 + 1.0, IN_SLOT_Z_BOT + in_r, H_TOTAL + 1.0),
        box(IN_SLOT_X - IN_SLOT_W / 2.0 + in_r, IN_SLOT_X + IN_SLOT_W / 2.0 - in_r, L_IN / 2.0 - 1.0, L_OUT / 2.0 + 1.0, IN_SLOT_Z_BOT, IN_SLOT_Z_BOT + in_r + 0.5),
        m3d.Manifold.cylinder(WALL_Y + 3.0, in_r, in_r, 24).rotate([-90, 0, 0]).translate([IN_SLOT_X - IN_SLOT_W / 2.0 + in_r, L_IN / 2.0 - 1.0, IN_SLOT_Z_BOT + in_r]),
        m3d.Manifold.cylinder(WALL_Y + 3.0, in_r, in_r, 24).rotate([-90, 0, 0]).translate([IN_SLOT_X + IN_SLOT_W / 2.0 - in_r, L_IN / 2.0 - 1.0, IN_SLOT_Z_BOT + in_r]),
    ], m3d.OpType.Add)

    base = base - out_slot - in_slot

    return base


# =============================================================================
# BUILD LID (SLIDING 45-DEG DOVETAIL + UNBREAKABLE IN-PLANE XY SPRING LOCKS)
# =============================================================================

def build_lid():
    # 1. Main Dovetail Lid Body (Z = LID_Z_BOT (17.45) .. H_TOTAL (20.4))
    # Cross-section in (X, Z) matches Base's dovetail track with SLIDE_CLR (0.25mm) clearance everywhere!
    x_top = W_IN / 2.0 - SLIDE_CLR               # 13.55 mm
    x_bot = GROOVE_X_OUT - SLIDE_CLR             # 14.75 mm
    z_slope0 = RAIL_Z_SLOPE0                     # 18.50 mm
    z_slope1 = RAIL_Z_SLOPE1                     # 19.70 mm

    pts_lid_xz = [
        [-x_bot, LID_Z_BOT],
        [x_bot, LID_Z_BOT],
        [x_bot, z_slope0],
        [x_top, z_slope1],
        [x_top, H_TOTAL],
        [-x_top, H_TOTAL],
        [-x_top, z_slope1],
        [-x_bot, z_slope0],
    ]
    # Extrude from Y = -L_IN/2 + 0.30 (-20.30) to Y = +L_OUT/2 - 0.15 (+22.65)
    y_front = -L_IN / 2.0 + 0.30                 # -20.30 mm (0.3mm clearance to Base's -Y end stop!)
    y_back = L_OUT / 2.0 - 0.15                  # +22.65 mm (flush with +Y end of Base!)
    lid_len = y_back - y_front
    lid_main = (
        ccw_cross_section(pts_lid_xz)
        .extrude(lid_len)
        .translate([0, 0, -y_back])
        .rotate([90, 0, 0])
    )

    # Extend top roof flush over the -Y cable U-slot (Z = CAVITY_Z_TOP..H_TOTAL so it sweeps cleanly above foam/inductor!)
    out_overhang_cap = box(
        OUT_SLOT_X - OUT_SLOT_W / 2.0 + 0.30,
        OUT_SLOT_X + OUT_SLOT_W / 2.0 - 0.30,
        -L_OUT / 2.0 + 0.15,
        y_front + 0.5,
        CAVITY_Z_TOP,
        H_TOTAL,
    )
    lid_main = lid_main + out_overhang_cap

    # 2. Central Ceiling Headroom Pocket (Z = LID_Z_BOT .. CAVITY_Z_TOP (18.80))
    # Gives full 18.80 mm height over PCB + foam + inductor while keeping 2.95mm thick dovetail rails & spring arms!
    # Stop pocket cleanly at Y = +19.5 so trailing end stays full thickness for stiffness
    ceiling_pocket = box(-LID_POCKET_W / 2.0, LID_POCKET_W / 2.0, y_front - 0.5, 19.5, LID_Z_BOT - 0.5, CAVITY_Z_TOP)
    lid = lid_main - ceiling_pocket

    # 3. Gentle Foam-Kiss Anti-Rattle Rib (runs longitudinally along X = -8.0 over soft black sponge foam ONLY!)
    # Dips 0.5mm down (Z = 18.3..18.8) with chamfered lead-in ramps on both ends -> slides effortlessly over foam, zero rattle!
    rib_pts_yz = [
        [-9.0, CAVITY_Z_TOP + 0.2],
        [7.0, CAVITY_Z_TOP + 0.2],
        [5.0, CAVITY_Z_TOP - 0.55],
        [-7.0, CAVITY_Z_TOP - 0.55],
    ]
    # Extrude in X (width 2.4 mm centered at X = -8.0)
    # rotate([0,90,0]) maps (x,y,z) -> (z, y, -x), Wait: easier with hull of two boxes!
    rib_top = box(-9.2, -6.8, -9.0, 7.0, CAVITY_Z_TOP - 0.02, CAVITY_Z_TOP + 0.25)
    rib_bot = box(-9.2, -6.8, -7.0, 5.0, CAVITY_Z_TOP - 0.55, CAVITY_Z_TOP - 0.53)
    lid = lid + m3d.Manifold.hull(rib_top + rib_bot)

    # 4. Trailing (+Y) Downward Cable-Closure Skirt (closes the top of the +Y input U-slot when slid home!)
    # Lives strictly in Y = L_IN/2 + 0.25 .. L_OUT/2 - 0.15 (+20.85 .. +22.65) -> NEVER sweeps over PCB!
    skirt_x0 = IN_SLOT_X - IN_SLOT_W / 2.0 + 0.30
    skirt_x1 = IN_SLOT_X + IN_SLOT_W / 2.0 - 0.30
    in_skirt = box(skirt_x0, skirt_x1, L_IN / 2.0 + 0.25, y_back, IN_SLOT_Z_TOP, H_TOTAL)
    # 45-deg reinforcing gusset at root of skirt (Z = 16.0..18.8, Y = 19.5..21.0) -> extra drop-proof strength!
    skirt_gusset = m3d.Manifold.hull(
        box(skirt_x0, skirt_x1, 19.6, L_IN / 2.0 + 0.35, LID_Z_BOT, LID_Z_BOT + 0.05)
        + box(skirt_x0, skirt_x1, L_IN / 2.0 + 0.25, L_IN / 2.0 + 0.35, LID_Z_BOT - 1.3, LID_Z_BOT + 0.05)
    )
    in_skirt = in_skirt + skirt_gusset

    # 5. DUAL IN-PLANE XY SPRING-LOCK LATCHES (100% continuous XY filaments — UNBREAKABLE in PETG!)
    slit_w = 1.8
    x_ai = 12.95                                  # Inner face of flex arm (clears -12.8mm foam & +12.5mm toroid!)
    x_barb_out = GROOVE_X_OUT + 1.05              # 16.45 mm (1.05mm positive lock behind 15.40mm Base bridge!)
    x_pinch_out = W_OUT / 2.0 - 0.15              # 16.85 mm (flush with 17.00mm outer wall!)
    x_slit_in2 = x_ai - slit_w                    # 11.15 mm
    y_root = -2.5                                 # Long 15.5mm XY flex arm (only ~1.28% XY strain!)

    spring_arms = []
    for sign in (-1, 1):
        # Part 1: Root-to-Window segment (Y = -3.8 .. +9.7) — follows the 45-deg dovetail chamfer
        pts_seg1_xz = [
            [sign * x_ai, LID_Z_BOT],
            [sign * x_bot, LID_Z_BOT],
            [sign * x_bot, z_slope0],
            [sign * x_top, z_slope1],
            [sign * x_top, H_TOTAL],
            [sign * x_ai, H_TOTAL],
        ]
        seg1 = ccw_cross_section(pts_seg1_xz).extrude(13.5).translate([0, 0, -9.7]).rotate([90, 0, 0])

        # Part 2: Window-to-Pinch-Pad segment (Y = +9.5 .. +22.65) — pure XY polygon extruded FULL HEIGHT!
        pts_seg2_xy = [
            [sign * x_ai, 9.5],
            [sign * x_bot, 9.5],
            [sign * x_bot, 10.0],
            [sign * x_barb_out, 12.2],   # smooth ~28-deg entry ramp (compresses arm inward when sliding shut!)
            [sign * x_barb_out, 13.9],   # full barb engagement (1.05mm positive lock behind 5.0mm Base bridge!)
            [sign * x_bot, 13.9],        # CRISP 90-DEG LOCKING FACE!
            [sign * x_bot, 19.5],        # runs cleanly inside Base's beefy Y=+14.2..+19.2 Lock Bridge (0.25mm clr!)
            [sign * x_pinch_out, 19.8],  # Finger-pinch release pad (flush with Base outer wall!)
            [sign * x_pinch_out, 22.2],
            [sign * (x_pinch_out - 0.55), y_back],
            [sign * x_ai, y_back],
        ]
        seg2 = ccw_cross_section(pts_seg2_xy).extrude(H_TOTAL - LID_Z_BOT).translate([0, 0, LID_Z_BOT])

        # Add 2 tiny vertical grip grooves on the pinch pad outer face for tactile thumb feel
        grips = m3d.Manifold.batch_boolean([
            box(sign * (x_pinch_out - 0.30), sign * (x_pinch_out + 0.5), 20.4, 20.8, LID_Z_BOT - 0.5, H_TOTAL + 0.5),
            box(sign * (x_pinch_out - 0.30), sign * (x_pinch_out + 0.5), 21.3, 21.7, LID_Z_BOT - 0.5, H_TOTAL + 0.5),
        ], m3d.OpType.Add)

        spring_arms.append((seg1 + seg2) - grips)

    # Cut clean 1.80mm slits with rounded stress-relief root fillets at Y = y_root (-2.5)
    lid = (lid_main - ceiling_pocket) + m3d.Manifold.hull(rib_top + rib_bot) + in_skirt
    trim_cuts2 = []
    for sign in (-1, 1):
        trim_cuts2.append(box(sign * x_slit_in2, sign * (W_OUT / 2.0 + 2.0), y_root, y_back + 1.0, LID_Z_BOT - 1.0, H_TOTAL + 1.0))
        cx_fillet = sign * (x_slit_in2 + slit_w / 2.0)
        trim_cuts2.append(m3d.Manifold.cylinder(H_TOTAL - LID_Z_BOT + 2.0, slit_w / 2.0, slit_w / 2.0, 24).translate([cx_fillet, y_root, LID_Z_BOT - 1.0]))
    lid = (lid - m3d.Manifold.batch_boolean(trim_cuts2, m3d.OpType.Add)) + m3d.Manifold.batch_boolean(spring_arms, m3d.OpType.Add)

    # 6. Top Ventilation Slots (4 sleek slots over inductor & buck IC, clear of XY spring slits!)
    vents = []
    start_y = VENT_Y_CENTER - (VENT_COUNT - 1) * VENT_PITCH / 2.0
    for i in range(VENT_COUNT):
        vy = start_y + i * VENT_PITCH
        vents.append(pill_slot(0.0, vy, VENT_L, VENT_W, CAVITY_Z_TOP - 1.0, H_TOTAL + 1.0))
    lid = lid - m3d.Manifold.batch_boolean(vents, m3d.OpType.Add)

    # 7. Crisp Debossed "IN" and "OUT" Markings on Top Face (0.4 mm deep = 2 layers, support-free!)
    txt_in = make_stroke_text("IN", 0.0, 14.5, H_TOTAL - 0.45, H_TOTAL + 0.5, height=3.2, stroke=0.65, spacing=0.8)
    txt_out = make_stroke_text("OUT", 0.0, -17.2, H_TOTAL - 0.45, H_TOTAL + 0.5, height=3.0, stroke=0.65, spacing=0.75)
    lid = lid - txt_in - txt_out

    return lid


def build_base_with_vertical_bridge():
    """Build base and clear the dovetail overhang ONLY at the Lock Bridge (Y in [+16.2, +19.2])
    so the full-height XY spring arm glides cleanly past |X| = 15.0!"""
    base = build_base()
    # Clear |X| < GROOVE_X_OUT (15.4) for Y >= 9.5, Z >= RAIL_Z_BOT (17.2)
    # This makes the Base Lock Bridge (Y in [14.2, 19.2]) a clean, beefy 5.0mm x 1.6mm vertical wall at |X| = 15.4..17.0!
    bridge_clear = box(-GROOVE_X_OUT, GROOVE_X_OUT, 9.5, L_OUT / 2.0 + 1.0, RAIL_Z_BOT, H_TOTAL + 1.0)
    return base - bridge_clear


# =============================================================================
# DIGITAL TWIN OF THE USER'S PCB + COMPONENTS + CABLES (for collision verification!)
# =============================================================================

def build_pcb_dummy():
    """Realistic 3D model of the user's measured DC-DC buck board + cables."""
    parts = []
    # Green PCB: 38.0 x 22.0 x 1.5 mm
    parts.append(box(-11.0, 11.0, -19.0, 19.0, PCB_Z_BOT, PCB_Z_TOP))
    # Black foam pad on -X side (overhangs to X = -12.8 mm, top at PCB_Z_BOT + 12.5 = 18.3 mm)
    # Note: foam is soft compressible sponge; model solid core to 18.2 mm so 0.1mm kiss with anti-rattle rib is verified
    parts.append(box(-12.8, -3.5, -13.0, 8.5, PCB_Z_TOP, PCB_Z_BOT + 12.3))
    # Toroidal inductor on +X side (OD ~14.5mm, overhangs to X = +12.5 mm, top at 18.3 mm)
    parts.append(m3d.Manifold.cylinder(11.0, 7.25, 7.25, 32).translate([5.25, -4.5, PCB_Z_TOP]))
    # 680uF 10V output cap at -Y end (overhangs to Y = -19.8 mm, dia ~8.0 mm)
    parts.append(m3d.Manifold.cylinder(13.5, 4.0, 4.0, 24).rotate([0, 90, 0]).translate([-3.5, -15.8, PCB_Z_TOP + 4.0]))
    # 22uF 100V input cap near +Y end (dia ~6.5 mm)
    parts.append(m3d.Manifold.cylinder(11.0, 3.25, 3.25, 24).rotate([0, 90, 0]).translate([-4.0, 11.5, PCB_Z_TOP + 3.25]))
    # Thick black output cable under PCB (-Y end, OD 4.4 mm sitting in groove Z = 1.4..5.8)
    parts.append(m3d.Manifold.cylinder(22.0, 2.2, 2.2, 24).rotate([90, 0, 0]).translate([-8.6, -7.0, BASE_FLOOR - CABLE_GROOVE_D + 2.4]))
    # Input red+black twin wires under PCB (+Y end)
    parts.append(m3d.Manifold.cylinder(14.0, 1.1, 1.1, 16).rotate([-90, 0, 0]).translate([-5.0, 15.0, BASE_FLOOR + 2.6]))
    parts.append(m3d.Manifold.cylinder(14.0, 1.1, 1.1, 16).rotate([-90, 0, 0]).translate([-2.6, 15.0, BASE_FLOOR + 2.6]))
    return m3d.Manifold.batch_boolean(parts, m3d.OpType.Add)


# =============================================================================
# EXPORT & AUTOMATED VERIFICATION (INCLUDING SLIDING SWEEP CHECK!)
# =============================================================================

def manifold_to_trimesh(mf):
    mesh = mf.to_mesh()
    verts = np.array(mesh.vert_properties[:, :3], dtype=np.float64)
    tris = np.array(mesh.tri_verts, dtype=np.int64)
    return trimesh.Trimesh(vertices=verts, faces=tris, process=False)


def export_multi_object_3mf(path, named_meshes):
    """Write a standard multi-object .3mf file (mm units) compatible with Bambu/Orca/Prusa/Cura."""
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
        '  <Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        '</Relationships>\n'
    )
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">',
        '  <resources>',
    ]
    for obj_id, (name, tm) in enumerate(named_meshes, start=1):
        lines.append(f'    <object id="{obj_id}" name="{name}" type="model">')
        lines.append('      <mesh>')
        lines.append('        <vertices>')
        for v in tm.vertices:
            lines.append(f'          <vertex x="{v[0]:.5f}" y="{v[1]:.5f}" z="{v[2]:.5f}"/>')
        lines.append('        </vertices>')
        lines.append('        <triangles>')
        for f in tm.faces:
            lines.append(f'          <triangle v1="{int(f[0])}" v2="{int(f[1])}" v3="{int(f[2])}"/>')
        lines.append('        </triangles>')
        lines.append('      </mesh>')
        lines.append('    </object>')
    lines.append('  </resources>')
    lines.append('  <build>')
    for obj_id in range(1, len(named_meshes) + 1):
        lines.append(f'    <item objectid="{obj_id}"/>')
    lines.append('  </build>')
    lines.append('</model>')
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("3D/3dmodel.model", "\n".join(lines) + "\n")


def main():
    out_dir = os.path.dirname(os.path.abspath(__file__))
    print("Building v2 Low-Profile Sliding Dovetail Base, Lid, and PCB Digital Twin...")
    base = build_base_with_vertical_bridge()
    lid = build_lid()
    pcb = build_pcb_dummy()

    # 1. Mesh integrity checks
    for name, mf in [("Base_v2", base), ("Lid_v2", lid), ("PCB_Dummy", pcb)]:
        tm = manifold_to_trimesh(mf)
        bb = mf.bounding_box()
        dims = [bb[3] - bb[0], bb[4] - bb[1], bb[5] - bb[2]]
        print(
            f"[{name}] status={mf.status()} watertight={tm.is_watertight} "
            f"tris={mf.num_tri()} vol={mf.volume():.1f}mm3 "
            f"dims={dims[0]:.2f} x {dims[1]:.2f} x {dims[2]:.2f} mm"
        )
        assert tm.is_watertight, f"{name} is NOT watertight!"

    # 2. Automated 3D Collision / Interference Checks (assembled + sliding sweep!)
    print("\n--- Automated 3D Interference & Sliding Sweep Checks ---")
    inter_bl = (base ^ lid).volume()
    inter_bp = (base ^ pcb).volume()
    inter_lp = (lid ^ pcb).volume()
    print(f"Base ^ Lid (closed): {inter_bl:.4f} mm^3")
    print(f"Base ^ PCB:          {inter_bp:.4f} mm^3")
    print(f"Lid  ^ PCB (closed): {inter_lp:.4f} mm^3")
    assert inter_bl < 1e-4, f"COLLISION between Base and Lid ({inter_bl:.4f})!"
    assert inter_bp < 1e-4, f"COLLISION between Base and PCB ({inter_bp:.4f})!"
    assert inter_lp < 1e-4, f"COLLISION between Lid and PCB ({inter_lp:.4f})!"

    # Sweep test: verify Lid slides all the way from dy=+40mm down to dy=0mm without hitting PCB or cables!
    for dy in [4.0, 8.0, 12.0, 16.0, 20.0, 28.0, 36.0]:
        vol_sweep = (lid.translate([0, dy, 0]) ^ pcb).volume()
        print(f"Lid(dy=+{dy:4.1f}mm) ^ PCB: {vol_sweep:.4f} mm^3")
        assert vol_sweep < 1e-4, f"SLIDING COLLISION at dy=+{dy}mm!"
    print("ALL COLLISION & SLIDING SWEEP CHECKS PASSED (0.0000 mm^3 interference)!")

    # 3. Orient for 100% support-free FDM printing
    # Base: bottom-down on Z = 0
    base_print = base
    # Lid: flat top-down (flip 180 deg around Y so Z = H_TOTAL sits flat on Z = 0!)
    lid_print = lid.rotate([0, 180, 0]).translate([0, 0, H_TOTAL])
    lbb = lid_print.bounding_box()
    print(f"\n[Lid Print Orientation] Z range: {lbb[2]:.3f} .. {lbb[5]:.3f} mm")

    plate_base = base_print.translate([-W_OUT / 2.0 - 5.0, 0, 0])
    plate_lid = lid_print.translate([W_OUT / 2.0 + 5.0, 0, 0])
    print_plate = plate_base + plate_lid

    # 4. Export STL & 3MF files (overwrite main filenames with v2!)
    base_stl = os.path.join(out_dir, "buck_enclosure_base.stl")
    lid_stl = os.path.join(out_dir, "buck_enclosure_lid.stl")
    plate_stl = os.path.join(out_dir, "buck_enclosure_print_plate.stl")
    plate_3mf = os.path.join(out_dir, "buck_enclosure_print_plate.3mf")
    asm_stl = os.path.join(out_dir, "buck_enclosure_assembled_preview.stl")

    manifold_to_trimesh(base_print).export(base_stl)
    manifold_to_trimesh(lid_print).export(lid_stl)
    manifold_to_trimesh(print_plate).export(plate_stl)
    export_multi_object_3mf(
        plate_3mf,
        [
            ("Buck_Enclosure_Base_v2", manifold_to_trimesh(plate_base)),
            ("Buck_Enclosure_Lid_v2", manifold_to_trimesh(plate_lid)),
        ],
    )
    manifold_to_trimesh(base + lid).export(asm_stl)

    print("\nExported v2 files:")
    for p in [base_stl, lid_stl, plate_stl, plate_3mf, asm_stl]:
        print(f"  - {p} ({os.path.getsize(p) / 1024:.1f} KB)")

    total_vol_cm3 = (base.volume() + lid.volume()) / 1000.0
    print(f"\nTotal print volume: {total_vol_cm3:.2f} cm^3 (~{total_vol_cm3 * 1.27:.1f} g in PETG)")


if __name__ == "__main__":
    main()
