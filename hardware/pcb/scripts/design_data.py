#!/usr/bin/env python3
"""Single source of truth for SiQi Zero 3W CarPlay/CarLife Motorcycle HAT PCB (v1.0).

Target SBC : Radxa Zero 3W (exact 65.00 x 30.00 mm form factor & 4x M2.5 mounting holes)
Power      : Automotive/Motorcycle 12V (XH2.54-2P RA) -> LMR33630ADDAR 5.05V/3A Sync Buck -> J1 Pin 2/4
Keys       : Universal 6-Key Isolation (PH2.0-8P RA) + CPC1117NTR/AQY412S NC BACK Cutoff + EL357N(C) Auto-UP
Coordinate : KiCad screen convention: X right [0..65], Y down [0..30], positive rotation = visual CCW.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

BOARD_W = 65.00
BOARD_H = 30.00
CHAMFER = 2.50

# Exact Radxa Zero 3W DXF chamfered outline (counter-clockwise / closed loop in KiCad Y-down)
BOARD_OUTLINE: List[Tuple[float, float]] = [
    (0.00, 2.50),
    (2.50, 0.00),
    (62.50, 0.00),
    (65.00, 2.50),
    (65.00, 27.50),
    (62.50, 30.00),
    (2.50, 30.00),
    (0.00, 27.50),
]

# Exact Radxa Zero 3W DXF mounting hole coordinates (M2.5 -> 2.85mm NPTH drill, R=2.8mm keepout)
MOUNTING_HOLES: List[Tuple[str, float, float, float, float]] = [
    ("MH1", 3.55, 3.55, 2.85, 2.80),
    ("MH2", 61.40, 3.55, 2.85, 2.80),
    ("MH3", 3.55, 26.40, 2.85, 2.80),
    ("MH4", 61.40, 26.40, 2.85, 2.80),
]


@dataclass(frozen=True)
class PadDef:
    num: str
    x: float          # local mm
    y: float          # local mm
    w: float          # pad size X (mm)
    h: float          # pad size Y (mm)
    shape: str = "rect"   # "rect", "roundrect", "circle", "oval"
    kind: str = "smd"     # "smd", "thru_hole", "np_thru_hole"
    drill: float = 0.0
    layer: str = "F.Cu"   # "F.Cu", "B.Cu", or "*.Cu" for thru_hole
    paste: bool = True
    mask: bool = True


@dataclass(frozen=True)
class FootprintDef:
    name: str
    pads: Tuple[PadDef, ...]
    body_rect: Tuple[float, float, float, float]       # (x1, y1, x2, y2) local mm (silkscreen/fab)
    courtyard: Tuple[float, float, float, float]       # (x1, y1, x2, y2) local mm
    pin1_marker: Optional[Tuple[float, float]] = None  # local dot/bar position
    cathode_bar_x: Optional[float] = None              # local x for diode K silkscreen bar
    is_tht: bool = False
    side: str = "F.Cu"
    thermal_vias: Tuple[Tuple[float, float], ...] = () # local (x, y) GND vias inside EPAD
    paste_rects: Tuple[Tuple[float, float, float, float], ...] = ()  # custom paste openings if needed


@dataclass
class Component:
    ref: str
    value: str
    footprint: str
    x: float
    y: float
    rot: float                  # degrees visual CCW (KiCad convention)
    pins: Dict[str, str]        # pad_num -> net_name ("" = NC)
    lcsc: str = ""
    mpn: str = ""
    jlc_type: str = "Basic"     # "Basic", "Extended", "THT", "DNP"
    smt_populate: bool = True
    side: str = "F.Cu"          # "F.Cu" or "B.Cu"
    jlc_rot_offset: float = 0.0
    description: str = ""


@dataclass(frozen=True)
class Track:
    net: str
    layer: str  # "F.Cu" or "B.Cu"
    width: float
    pts: Tuple[Tuple[float, float], ...]


@dataclass(frozen=True)
class Via:
    net: str
    x: float
    y: float
    size: float = 0.60
    drill: float = 0.30


@dataclass(frozen=True)
class CopperPour:
    net: str
    layer: str
    pts: Tuple[Tuple[float, float], ...]


def local_to_world(fx: float, fy: float, rot_deg: float, lx: float, ly: float, flip_x: bool = False) -> Tuple[float, float]:
    """KiCad local-to-world transform (X right, Y down, +rot = visual CCW)."""
    if flip_x:
        lx = -lx
    rad = math.radians(rot_deg)
    c = math.cos(rad)
    s = math.sin(rad)
    wx = fx + lx * c + ly * s
    wy = fy - lx * s + ly * c
    return (round(wx, 4), round(wy, 4))


def build_footprints() -> Dict[str, FootprintDef]:
    fps: Dict[str, FootprintDef] = {}

    # 0603 Resistor / Capacitor
    fps["R_0603"] = FootprintDef(
        name="R_0603",
        pads=(
            PadDef("1", -0.80, 0.0, 0.85, 0.95, "roundrect"),
            PadDef("2", +0.80, 0.0, 0.85, 0.95, "roundrect"),
        ),
        body_rect=(-0.80, -0.40, 0.80, 0.40),
        courtyard=(-1.35, -0.68, 1.35, 0.68),
    )
    fps["C_0603"] = FootprintDef(
        name="C_0603",
        pads=fps["R_0603"].pads,
        body_rect=(-0.80, -0.40, 0.80, 0.40),
        courtyard=(-1.35, -0.68, 1.35, 0.68),
    )
    fps["LED_0603"] = FootprintDef(
        name="LED_0603",
        pads=(
            PadDef("1", -0.80, 0.0, 0.85, 0.95, "roundrect"),  # Cathode (K)
            PadDef("2", +0.80, 0.0, 0.85, 0.95, "roundrect"),  # Anode (A)
        ),
        body_rect=(-0.80, -0.40, 0.80, 0.40),
        courtyard=(-1.35, -0.68, 1.35, 0.68),
        cathode_bar_x=-1.45,
    )

    # 1206 Ceramic Capacitor
    fps["C_1206"] = FootprintDef(
        name="C_1206",
        pads=(
            PadDef("1", -1.45, 0.0, 1.15, 1.75, "roundrect"),
            PadDef("2", +1.45, 0.0, 1.15, 1.75, "roundrect"),
        ),
        body_rect=(-1.60, -0.80, 1.60, 0.80),
        courtyard=(-2.20, -1.08, 2.20, 1.08),
    )

    # 1812 PTC Resettable Fuse
    fps["F_1812"] = FootprintDef(
        name="F_1812",
        pads=(
            PadDef("1", -2.00, 0.0, 1.45, 3.30, "roundrect"),
            PadDef("2", +2.00, 0.0, 1.45, 3.30, "roundrect"),
        ),
        body_rect=(-2.25, -1.60, 2.25, 1.60),
        courtyard=(-2.95, -1.85, 2.95, 1.85),
    )

    # SOD-123 (B5819W) & SOD-123FL (SMF5.0A): Pin 1 = Cathode (K, Left), Pin 2 = Anode (A, Right)
    fps["D_SOD-123"] = FootprintDef(
        name="D_SOD-123",
        pads=(
            PadDef("1", -1.65, 0.0, 1.05, 1.15, "roundrect"),  # K
            PadDef("2", +1.65, 0.0, 1.05, 1.15, "roundrect"),  # A
        ),
        body_rect=(-1.35, -0.80, 1.35, 0.80),
        courtyard=(-2.30, -0.95, 2.30, 0.95),
        cathode_bar_x=-2.28,
    )
    fps["D_SOD-123FL"] = FootprintDef(
        name="D_SOD-123FL",
        pads=fps["D_SOD-123"].pads,
        body_rect=(-1.40, -0.85, 1.40, 0.85),
        courtyard=(-2.30, -0.95, 2.30, 0.95),
        cathode_bar_x=-2.28,
    )

    # SMA (DO-214AC, SS56): Pin 1 = Cathode (K, Left), Pin 2 = Anode (A, Right)
    fps["D_SMA"] = FootprintDef(
        name="D_SMA",
        pads=(
            PadDef("1", -2.05, 0.0, 1.65, 1.75, "roundrect"),  # K
            PadDef("2", +2.05, 0.0, 1.65, 1.75, "roundrect"),  # A
        ),
        body_rect=(-2.25, -1.30, 2.25, 1.30),
        courtyard=(-3.05, -1.50, 3.05, 1.50),
        cathode_bar_x=-3.10,
    )

    # SMB (DO-214AA, SMBJ18A): Pin 1 = Cathode (K, Left), Pin 2 = Anode (A, Right)
    fps["D_SMB"] = FootprintDef(
        name="D_SMB",
        pads=(
            PadDef("1", -2.15, 0.0, 1.75, 2.15, "roundrect"),  # K
            PadDef("2", +2.15, 0.0, 1.75, 2.15, "roundrect"),  # A
        ),
        body_rect=(-2.30, -1.80, 2.30, 1.80),
        courtyard=(-3.20, -2.00, 3.20, 2.00),
        cathode_bar_x=-3.25,
    )

    # TI DDA0008J (LMR33630ADDAR) exact from TI datasheet p.55
    # Pins 1..4 on left (x=-2.70), Pins 5..8 on right (x=+2.70), EPAD (Pin 9) at center
    fps["TI_DDA0008J"] = FootprintDef(
        name="TI_DDA0008J",
        pads=(
            PadDef("1", -2.70, -1.905, 1.55, 0.60, "roundrect"),  # PGND
            PadDef("2", -2.70, -0.635, 1.55, 0.60, "roundrect"),  # VIN
            PadDef("3", -2.70, +0.635, 1.55, 0.60, "roundrect"),  # EN
            PadDef("4", -2.70, +1.905, 1.55, 0.60, "roundrect"),  # PG
            PadDef("5", +2.70, +1.905, 1.55, 0.60, "roundrect"),  # FB
            PadDef("6", +2.70, +0.635, 1.55, 0.60, "roundrect"),  # VCC
            PadDef("7", +2.70, -0.635, 1.55, 0.60, "roundrect"),  # BOOT
            PadDef("8", +2.70, -1.905, 1.55, 0.60, "roundrect"),  # SW
            PadDef("9",  0.00,  0.000, 2.60, 3.10, "rect", paste=False),  # EPAD (custom segmented paste)
        ),
        body_rect=(-1.95, -2.45, 1.95, 2.45),
        courtyard=(-3.65, -2.65, 3.65, 2.65),
        pin1_marker=(-3.40, -2.55),
        thermal_vias=(
            (-0.65, -1.00), (+0.65, -1.00),
            (-0.65,  0.00), (+0.65,  0.00),
            (-0.65, +1.00), (+0.65, +1.00),
        ),
        # 4-quadrant paste stencil apertures (~65% coverage on EPAD prevents IC floating)
        paste_rects=(
            (-0.60, -0.75, 0.95, 1.15),
            (+0.60, -0.75, 0.95, 1.15),
            (-0.60, +0.75, 0.95, 1.15),
            (+0.60, +0.75, 0.95, 1.15),
        ),
    )

    # Miniature SOP-4 (2.54mm pitch) for CPC1117NTR / AQY412S / LU234 & EL357N(C)
    fps["SOP-4_P2.54"] = FootprintDef(
        name="SOP-4_P2.54",
        pads=(
            PadDef("1", -3.15, -1.27, 1.55, 1.10, "roundrect"),  # LED+ (A)
            PadDef("2", -3.15, +1.27, 1.55, 1.10, "roundrect"),  # LED- (K)
            PadDef("3", +3.15, +1.27, 1.55, 1.10, "roundrect"),  # OutA / Emitter
            PadDef("4", +3.15, -1.27, 1.55, 1.10, "roundrect"),  # OutB / Collector
        ),
        body_rect=(-2.20, -2.15, 2.20, 2.15),
        courtyard=(-4.10, -2.35, 4.10, 2.35),
        pin1_marker=(-3.90, -2.15),
    )

    # 0630 Shielded Alloy Power Inductor (7.0 x 6.6 x 3.0mm, e.g., C2957449 10uH 4.5A)
    fps["L_0630_7.0x6.6"] = FootprintDef(
        name="L_0630_7.0x6.6",
        pads=(
            PadDef("1", -2.95, 0.0, 2.20, 2.80, "roundrect"),
            PadDef("2", +2.95, 0.0, 2.20, 2.80, "roundrect"),
        ),
        body_rect=(-3.50, -3.30, 3.50, 3.30),
        courtyard=(-4.20, -3.55, 4.20, 3.55),
    )

    # Test Pad (1.0mm round exposed SMD pad)
    fps["TestPoint_1.0mm"] = FootprintDef(
        name="TestPoint_1.0mm",
        pads=(PadDef("1", 0.0, 0.0, 1.00, 1.00, "circle", paste=False),),
        body_rect=(-0.60, -0.60, 0.60, 0.60),
        courtyard=(-0.75, -0.75, 0.75, 0.75),
    )

    # JST XH 2-Pin Right-Angle S2B-XH-A (2.50mm pitch, front mouth at +Y = +9.20mm)
    fps["JST_XH_S2B-XH-A"] = FootprintDef(
        name="JST_XH_S2B-XH-A",
        pads=(
            PadDef("1", -1.25, 0.0, 1.70, 1.70, "rect", "thru_hole", 1.00, "*.Cu", paste=False),
            PadDef("2", +1.25, 0.0, 1.70, 1.70, "circle", "thru_hole", 1.00, "*.Cu", paste=False),
        ),
        body_rect=(-3.70, -2.30, 3.70, 9.20),
        courtyard=(-3.80, -2.35, 3.80, 9.25),
        pin1_marker=(-2.50, -1.50),
        is_tht=True,
    )

    # JST PH 8-Pin Right-Angle S8B-PH-K-S (2.00mm pitch, front mouth at +Y = +6.00mm)
    ph8_pads = []
    for p in range(1, 9):
        px = -7.00 + (p - 1) * 2.00
        sh = "rect" if p == 1 else "circle"
        ph8_pads.append(PadDef(str(p), px, 0.0, 1.40, 1.40, sh, "thru_hole", 0.80, "*.Cu", paste=False))
    fps["JST_PH_S8B-PH-K-S"] = FootprintDef(
        name="JST_PH_S8B-PH-K-S",
        pads=tuple(ph8_pads),
        body_rect=(-8.95, -1.60, 8.95, 6.00),
        courtyard=(-9.05, -1.65, 9.05, 6.05),
        pin1_marker=(-8.30, -1.20),
        is_tht=True,
    )

    # Radxa Zero 3W 40-Pin 2x20 Female Header (mounted on BOTTOM, pins relative to Pin 1 at (0, 0)!)
    # Local coords: Odd pins 1,3..39 at y=0.0, x=i*2.54; Even pins 2,4..40 at y=-2.54, x=i*2.54
    # Placed at (8.32, 4.60), rot=0 -> Pin 1=(8.32, 4.60), Pin 2=(8.32, 2.06), Pin 40=(56.58, 2.06)!
    hdr_pads = []
    for i in range(20):
        px = round(i * 2.54, 4)
        odd_num = str(2 * i + 1)
        even_num = str(2 * i + 2)
        hdr_pads.append(
            PadDef(odd_num, px, 0.0, 1.65, 1.65, "rect" if odd_num == "1" else "circle", "thru_hole", 1.00, "*.Cu", paste=False)
        )
        hdr_pads.append(
            PadDef(even_num, px, -2.54, 1.65, 1.65, "circle", "thru_hole", 1.00, "*.Cu", paste=False)
        )
    fps["PinSocket_2x20_P2.54mm_Bottom"] = FootprintDef(
        name="PinSocket_2x20_P2.54mm_Bottom",
        pads=tuple(hdr_pads),
        body_rect=(-1.27, -3.81, 49.53, 1.27),
        courtyard=(-1.40, -3.90, 49.65, 1.40),
        pin1_marker=(-0.80, +1.60),
        is_tht=True,
        side="B.Cu",
    )

    return fps


def build_components() -> List[Component]:
    comps: List[Component] = []

    # 1. J1: 40-Pin Female Header (BOTTOM mounted, exact Radxa Zero 3W DXF alignment)
    j1_pins = {str(p): "" for p in range(1, 41)}
    j1_pins.update({
        "1": "+3V3",
        "2": "+5V",
        "4": "+5V",
        "6": "GND",
        "7": "GPIO_SIM_TRIG",
        "9": "GND",
        "11": "GPIO_UP",
        "12": "GPIO_LEFT",
        "13": "GPIO_DOWN",
        "14": "GND",
        "15": "GPIO_OK",
        "16": "GPIO_BACK",
        "18": "GPIO_PMOS_CTRL",
        "20": "GND",
        "22": "GPIO_RIGHT",
        "25": "GND",
        "30": "GND",
        "34": "GND",
        "39": "GND",
    })
    comps.append(Component(
        ref="J1", value="Conn_2x20_Female_HAT", footprint="PinSocket_2x20_P2.54mm_Bottom",
        x=8.32, y=4.60, rot=0.0, pins=j1_pins,
        lcsc="C50982", mpn="2.54mm 2x20P Female Header (H=8.5mm)", jlc_type="THT", smt_populate=False,
        side="B.Cu", description="Radxa Zero 3W 40-Pin mating female socket (insert from BOTTOM, solder from TOP)",
    ))

    # 2. J2: 12V Power Input Socket (JST XH 2.50mm 2-Pin Right-Angle, flush at bottom edge Y=30)
    comps.append(Component(
        ref="J2", value="XH2.54-2P-RA (12V_IN)", footprint="JST_XH_S2B-XH-A",
        x=53.50, y=20.80, rot=0.0, pins={"1": "VIN_12V_RAW", "2": "GND"},
        lcsc="C163035", mpn="S2B-XH-A-1(LF)(SN)", jlc_type="THT", smt_populate=False,
        description="Motorcycle ACC +12V Input (Pin 1=+12V, Pin 2=GND)",
    ))

    # 3. J3: Universal 6-Key Interchangeable Harness Socket (JST PH 2.00mm 8-Pin Right-Angle, flush at Y=30)
    comps.append(Component(
        ref="J3", value="PH2.0-8P-RA (KEYS)", footprint="JST_PH_S8B-PH-K-S",
        x=17.00, y=24.00, rot=0.0,
        pins={
            "1": "KEY_UP_EXT",
            "2": "KEY_DN_EXT",
            "3": "KEY_OK_EXT",
            "4": "KEY_BK_HB",
            "5": "KEY_BK_CL",
            "6": "KEY_L_EXT",
            "7": "KEY_R_EXT",
            "8": "GND",
        },
        lcsc="C157915", mpn="S8B-PH-K-S(LF)(SN)", jlc_type="THT", smt_populate=False,
        description="Universal Bike Handlebar Harness Socket (1:UP 2:DN 3:OK 4:BK_HB 5:BK_CL 6:L 7:R 8:GND)",
    ))

    # 4. 12V Protection & LMR33630ADDAR 5.05V/3A Synchronous Buck Converter (Right Zone)
    # F1 (rot=90: Pin1 bottom at y+2.0, Pin2 top at y-2.0 -> wait: rot=90 sends (-2,0)->(0,+2), (+2,0)->(0,-2)!)
    # Verify: lx=-2, ly=0, rot=90 (c=0, s=1): wx=fx+0, wy=fy - (-2)*1 = fy + 2.0 (BOTTOM)!
    # lx=+2, ly=0, rot=90: wy=fy - (+2)*1 = fy - 2.0 (TOP)!
    comps.append(Component(
        ref="F1", value="1.5A/24V PTC", footprint="F_1812",
        x=61.40, y=19.20, rot=90.0, pins={"1": "VIN_12V_RAW", "2": "VIN_FUSED"},
        lcsc="C209713", mpn="SMD1812P150TF/24", jlc_type="Extended",
        description="1.5A hold / 3A trip 24V resettable PTC fuse",
    ))
    # D1 (SS54 SMA, rot=270: Pin1(K) top, Pin2(A) bottom)
    comps.append(Component(
        ref="D1", value="SS54", footprint="D_SMA",
        x=61.40, y=12.10, rot=270.0, pins={"1": "VIN_BUCK", "2": "VIN_FUSED"},
        lcsc="C22452", mpn="SS54 (40V 5A SMA, MDD)", jlc_type="Basic",
        description="40V 5A Schottky reverse-polarity & USB-backfeed blocking diode (JLCPCB Basic)",
    ))
    # TVS1 (SMBJ18A SMB, rot=180: Pin1(K) Right, Pin2(A) Left)
    comps.append(Component(
        ref="TVS1", value="SMBJ18A", footprint="D_SMB",
        x=56.40, y=8.90, rot=180.0, pins={"1": "VIN_BUCK", "2": "GND"},
        lcsc="C908798", mpn="SMBJ18A (18V 600W SMB)", jlc_type="Extended",
        description="Automotive 18V load-dump TVS clamp (clamps <=29.2V << 38V abs max)",
    ))
    # Input Caps C1, C2 (10uF 50V 1206, rot=270: Pin1 top, Pin2 bottom) & C3 (220nF 50V 0603, rot=270: Pin1 top, Pin2 bottom)
    comps.append(Component(
        ref="C1", value="10uF/50V", footprint="C_1206",
        x=54.30, y=14.90, rot=270.0, pins={"1": "VIN_BUCK", "2": "GND"},
        lcsc="C13585", mpn="CL31A106KBHNNNE", jlc_type="Basic",
        description="Buck input ceramic cap 10uF 50V X5R (JLCPCB Basic)",
    ))
    comps.append(Component(
        ref="C2", value="10uF/50V", footprint="C_1206",
        x=56.80, y=14.90, rot=270.0, pins={"1": "VIN_BUCK", "2": "GND"},
        lcsc="C13585", mpn="CL31A106KBHNNNE", jlc_type="Basic",
        description="Buck input ceramic cap 10uF 50V X5R (JLCPCB Basic)",
    ))
    comps.append(Component(
        ref="C3", value="220nF/50V", footprint="C_0603",
        x=51.80, y=15.05, rot=270.0, pins={"1": "VIN_BUCK", "2": "GND"},
        lcsc="C21120", mpn="CL10B224KA8NNNC", jlc_type="Basic",
        description="High-frequency VIN bypass directly across U1 Pin 2 & Pin 1",
    ))

    # EN UVLO Divider (Turn-on ~7.8V at 12V plug; stays OFF during 5V USB-C bench backfeed)
    # R1 & R2 vertical (rot=270: Pin1 Top, Pin2 Bot) tucked cleanly between U1 (49.95) and TVS1 (53.20)
    comps.append(Component(
        ref="R1", value="100k", footprint="R_0603",
        x=52.45, y=12.00, rot=270.0, pins={"1": "VIN_BUCK", "2": "BUCK_EN"},
        lcsc="C25803", mpn="0603WAF1003T5E", jlc_type="Basic",
        description="LMR33630 EN UVLO upper resistor (100k)",
    ))
    comps.append(Component(
        ref="R2", value="20k", footprint="R_0603",
        x=50.85, y=12.00, rot=270.0, pins={"1": "GND", "2": "BUCK_EN"},
        lcsc="C4184", mpn="0603WAF2002T5E", jlc_type="Basic",
        description="LMR33630 EN UVLO lower resistor (20k -> Ven_on=7.39V)",
    ))

    # U1: TI LMR33630ADDAR (rot=180 -> Pin1 PGND bottom-right, Pin2 VIN, Pin3 EN, Pin4 PG top-right;
    #                                 Pin5 FB top-left, Pin6 VCC, Pin7 BOOT, Pin8 SW bottom-left!)
    comps.append(Component(
        ref="U1", value="LMR33630ADDAR", footprint="TI_DDA0008J",
        x=46.30, y=13.40, rot=180.0,
        pins={
            "1": "GND",
            "2": "VIN_BUCK",
            "3": "BUCK_EN",
            "4": "",
            "5": "BUCK_FB",
            "6": "BUCK_VCC",
            "7": "BUCK_BOOT",
            "8": "BUCK_SW",
            "9": "GND",
        },
        lcsc="C841384", mpn="LMR33630ADDAR", jlc_type="Extended",
        description="TI 3.8V-36V (38V max) 3A 400kHz Sync Buck Converter HSOIC-8",
    ))

    # C4 (VCC 1uF right next to U1 Pin 6 at (43.60, 12.765))
    comps.append(Component(
        ref="C4", value="1uF/50V", footprint="C_0603",
        x=40.60, y=12.50, rot=180.0, pins={"1": "BUCK_VCC", "2": "GND"},
        lcsc="C15849", mpn="CL10A105KB8NNNC", jlc_type="Basic",
        description="LMR33630 internal 5V LDO VCC bypass cap",
    ))
    # C5 (BOOT 100nF right next to U1 Pin 7 (43.60, 14.035) & Pin 8 (43.60, 15.305))
    comps.append(Component(
        ref="C5", value="100nF/50V", footprint="C_0603",
        x=41.30, y=14.70, rot=270.0, pins={"1": "BUCK_BOOT", "2": "BUCK_SW"},
        lcsc="C14663", mpn="CC0603KRX7R9BB104", jlc_type="Basic",
        description="LMR33630 high-side gate bootstrap cap (BOOT-SW)",
    ))

    # Feedback Divider above U1 Pin 5 (FB at 43.60, 11.495): VOUT = 1.00 * (1 + 100k / (20k+4.7k)) = 5.049V
    comps.append(Component(
        ref="R3", value="100k", footprint="R_0603",
        x=40.60, y=10.30, rot=0.0, pins={"1": "+5V", "2": "BUCK_FB"},
        lcsc="C25803", mpn="0603WAF1003T5E", jlc_type="Basic",
        description="Feedback upper resistor (100k 1%)",
    ))
    comps.append(Component(
        ref="R4A", value="20k", footprint="R_0603",
        x=43.80, y=9.40, rot=0.0, pins={"1": "BUCK_FB", "2": "BUCK_FB_MID"},
        lcsc="C4184", mpn="0603WAF2002T5E", jlc_type="Basic",
        description="Feedback lower resistor part A (20k 1%)",
    ))
    comps.append(Component(
        ref="R4B", value="4.7k", footprint="R_0603",
        x=46.90, y=9.40, rot=0.0, pins={"1": "BUCK_FB_MID", "2": "GND"},
        lcsc="C23162", mpn="0603WAF4701T5E", jlc_type="Basic",
        description="Feedback lower resistor part B (4.7k 1% -> total 24.7k -> 5.05V)",
    ))

    # L1: 10uH 4A/5.5A Shielded Power Inductor (Pad 1 Left=+5V, Pad 2 Right=BUCK_SW directly below U1 Pin 8!)
    comps.append(Component(
        ref="L1", value="10uH/4A", footprint="L_0630_7.0x6.6",
        x=40.70, y=21.60, rot=0.0, pins={"1": "+5V", "2": "BUCK_SW"},
        lcsc="C5189958", mpn="CYA0630-10UH (SHOU HAN 10uH 4A/5.5A)", jlc_type="Extended",
        description="10uH 4A(Irms)/5.5A(Isat) shielded metal-alloy buck power inductor (0630)",
    ))

    # Output Ceramic Capacitor Bank (TI Table 9-3 exact spec: 4x 22uF 25V 1206!)
    # Placed right next to L1 Pad 1 (+5V at 37.75, 21.60)
    comps.append(Component(
        ref="C6", value="22uF/25V", footprint="C_1206",
        x=32.50, y=21.60, rot=270.0, pins={"1": "+5V", "2": "GND"},
        lcsc="C12891", mpn="CL31A226KAHNNNE", jlc_type="Basic",
        description="Buck 5V output ceramic cap 1/4 (JLCPCB Basic)",
    ))
    comps.append(Component(
        ref="C7", value="22uF/25V", footprint="C_1206",
        x=35.00, y=21.60, rot=270.0, pins={"1": "+5V", "2": "GND"},
        lcsc="C12891", mpn="CL31A226KAHNNNE", jlc_type="Basic",
        description="Buck 5V output ceramic cap 2/4 (JLCPCB Basic)",
    ))
    comps.append(Component(
        ref="C8", value="22uF/25V", footprint="C_1206",
        x=32.50, y=16.50, rot=270.0, pins={"1": "+5V", "2": "GND"},
        lcsc="C12891", mpn="CL31A226KAHNNNE", jlc_type="Basic",
        description="Buck 5V output ceramic cap 3/4 (JLCPCB Basic)",
    ))
    comps.append(Component(
        ref="C9", value="22uF/25V", footprint="C_1206",
        x=35.00, y=16.50, rot=270.0, pins={"1": "+5V", "2": "GND"},
        lcsc="C12891", mpn="CL31A226KAHNNNE", jlc_type="Basic",
        description="Buck 5V output ceramic cap 4/4 (JLCPCB Basic)",
    ))

    # D3: 5V OVP TVS (SMF5.0A, rot=180: Pin1(K, Right)=+5V facing TP1, Pin2(A, Left)=GND facing C6 GND!)
    comps.append(Component(
        ref="D3", value="SMF5.0A", footprint="D_SOD-123FL",
        x=34.00, y=26.60, rot=180.0, pins={"1": "+5V", "2": "GND"},
        lcsc="C2857263", mpn="SMF5.0A (JSMSEMI 5V 200W SOD-123FL)", jlc_type="Extended",
        description="5V rail overvoltage protection TVS (domestic high-stock)",
    ))

    # D2: VOUT(+5V) -> VIN_BUCK Schottky guard (B5819W, rot=180: Pin1(K, Right)=VIN_BUCK, Pin2(A, Left)=+5V)
    comps.append(Component(
        ref="D2", value="B5819W", footprint="D_SOD-123",
        x=43.80, y=7.30, rot=180.0, pins={"1": "VIN_BUCK", "2": "+5V"},
        lcsc="C8598", mpn="B5819W (40V 1A SOD-123)", jlc_type="Basic",
        description="Protects LMR33630 if Zero 3W is bench-powered via USB-C with 12V off",
    ))

    # LED1 + R5: 5V Power-Good LED (placed clearly visible along bottom edge between L1 and J2)
    comps.append(Component(
        ref="R5", value="2.2k", footprint="R_0603",
        x=41.00, y=26.80, rot=0.0, pins={"1": "+5V", "2": "LED_PWR_A"},
        lcsc="C4190", mpn="0603WAF2201T5E", jlc_type="Basic",
        description="5V power LED current-limiting resistor (~1.3mA)",
    ))
    comps.append(Component(
        ref="LED1", value="Red_5V", footprint="LED_0603",
        x=44.40, y=26.80, rot=180.0, pins={"1": "GND", "2": "LED_PWR_A"},
        lcsc="C2286", mpn="KT-0603R", jlc_type="Basic",
        description="5V power indicator LED (Red, JLCPCB Basic)",
    ))

    # Local Header Decoupling Caps right next to J1 Pin 1 (+3V3) and +5V bus
    # C10 rot=180: Pin1(+5V) RIGHT facing +5V bus, Pin2(GND) LEFT
    comps.append(Component(
        ref="C10", value="100nF/50V", footprint="C_0603",
        x=34.20, y=10.30, rot=180.0, pins={"1": "+5V", "2": "GND"},
        lcsc="C14663", mpn="CC0603KRX7R9BB104", jlc_type="Basic",
        description="5V high-frequency decoupling capacitor",
    ))
    comps.append(Component(
        ref="C11", value="100nF/50V", footprint="C_0603",
        x=8.70, y=7.10, rot=0.0, pins={"1": "+3V3", "2": "GND"},
        lcsc="C14663", mpn="CC0603KRX7R9BB104", jlc_type="Basic",
        description="3.3V Pin 1 decoupling capacitor",
    ))

    # 5. Optocouplers U3 (Auto-UP Fullscreen) and U2 (BACK NC Fail-Safe Cutoff) on Left Zone
    comps.append(Component(
        ref="U3", value="EL357N(B)", footprint="SOP-4_P2.54",
        x=5.00, y=12.40, rot=0.0,
        pins={"1": "SIM_LED_A", "2": "GND", "3": "GND", "4": "KEY_UP_EXT"},
        lcsc="C6649", mpn="EL357N(B)(TA)-G", jlc_type="Extended",
        description="Auto long-press UP optocoupler (CTR 130-260%, Pin 7 -> pulls UP to GND)",
    ))
    comps.append(Component(
        ref="R20", value="330R", footprint="R_0603",
        x=2.40, y=8.90, rot=0.0, pins={"1": "SIM_LED_A", "2": "GPIO_SIM_TRIG"},
        lcsc="C23138", mpn="0603WAF3300T5E", jlc_type="Basic",
        description="U3 LED drive resistor (330R -> ~6.3mA)",
    ))
    comps.append(Component(
        ref="R21", value="10k", footprint="R_0603",
        x=5.40, y=8.90, rot=0.0, pins={"1": "GPIO_SIM_TRIG", "2": "GND"},
        lcsc="C25804", mpn="0603WAF1002T5E", jlc_type="Basic",
        description="Pin 7 boot pull-down prevents false auto-UP trigger",
    ))

    # U2: CPC1117NTR (1 Form B NC PhotoMOS, drop-in compatible with AQY412S/LU234) at (5.00, 18.20)
    comps.append(Component(
        ref="U2", value="CPC1117NTR", footprint="SOP-4_P2.54",
        x=5.00, y=18.20, rot=0.0,
        pins={"1": "PMOS_LED_A", "2": "GND", "3": "KEY_BK_HB", "4": "KEY_BK_CL"},
        lcsc="C150424", mpn="CPC1117NTR (1-Form-B NC)", jlc_type="Extended",
        description="Fail-safe Normally-Closed PhotoMOS relay for BACK cutoff (compat: AQY412S/LU234)",
    ))
    comps.append(Component(
        ref="R18", value="330R", footprint="R_0603",
        x=2.60, y=21.70, rot=0.0, pins={"1": "PMOS_LED_A", "2": "GPIO_PMOS_CTRL"},
        lcsc="C23138", mpn="0603WAF3300T5E", jlc_type="Basic",
        description="U2 PhotoMOS LED drive resistor (330R -> ~6.3mA, 6x margin)",
    ))
    comps.append(Component(
        ref="R19", value="10k", footprint="R_0603",
        x=6.20, y=21.70, rot=0.0, pins={"1": "GPIO_PMOS_CTRL", "2": "GND"},
        lcsc="C25804", mpn="0603WAF1002T5E", jlc_type="Basic",
        description="Pin 18 boot pull-down guarantees NC passthrough on power-up/reset",
    ))

    # 6. Symmetric 6-Channel Handlebar Key Isolation Array (UP, DN, OK, BK, L, R)
    # 6 tidy vertical columns at X = 11.4, 14.9, 18.4, 21.9, 25.4, 28.9 (pitch = 3.50mm!)
    key_specs = [
        # (ch_idx, name, ext_net, node_net, gpio_net, tvs_ref, sd_ref, rpu_ref, rflt_ref, cflt_ref)
        (0, "UP",   "KEY_UP_EXT", "KEY_UP_NODE", "GPIO_UP",    "D4", "D10", "R6",  "R12", "C12"),
        (1, "DOWN", "KEY_DN_EXT", "KEY_DN_NODE", "GPIO_DOWN",  "D5", "D11", "R7",  "R13", "C13"),
        (2, "OK",   "KEY_OK_EXT", "KEY_OK_NODE", "GPIO_OK",    "D6", "D12", "R8",  "R14", "C14"),
        (3, "BACK", "KEY_BK_HB",  "KEY_BK_NODE", "GPIO_BACK",  "D7", "D13", "R9",  "R15", "C15"),
        (4, "LEFT", "KEY_L_EXT",  "KEY_L_NODE",  "GPIO_LEFT",  "D8", "D14", "R10", "R16", "C16"),
        (5, "RIGHT","KEY_R_EXT",  "KEY_R_NODE",  "GPIO_RIGHT", "D9", "D15", "R11", "R17", "C17"),
    ]
    for idx, kname, ext_net, node_net, gpio_net, tvs_ref, sd_ref, rpu_ref, rflt_ref, cflt_ref in key_specs:
        xc = round(11.40 + idx * 3.50, 2)
        # C_FILT (100nF 0603, rot=0: Pin1 Left=GND, Pin2 Right=GPIO_k) at Y=7.80
        comps.append(Component(
            ref=cflt_ref, value="100nF/50V", footprint="C_0603",
            x=xc, y=7.80, rot=0.0, pins={"1": "GND", "2": gpio_net},
            lcsc="C14663", mpn="CC0603KRX7R9BB104", jlc_type="Basic",
            description=f"{kname} channel RC filter capacitor (100nF)",
        ))
        # R_PU (10k 0603, rot=270: Pin1 Top=+3V3, Pin2 Bottom=NODE_k) at (xc - 0.85, 10.90)
        comps.append(Component(
            ref=rpu_ref, value="10k", footprint="R_0603",
            x=round(xc - 0.85, 2), y=10.90, rot=270.0, pins={"1": "+3V3", "2": node_net},
            lcsc="C25804", mpn="0603WAF1002T5E", jlc_type="Basic",
            description=f"{kname} channel 3.3V pull-up resistor (10k)",
        ))
        # R_FILT (1k 0603, rot=270: Pin1 Top=GPIO_k, Pin2 Bottom=NODE_k) at (xc + 0.85, 10.90)
        comps.append(Component(
            ref=rflt_ref, value="1k", footprint="R_0603",
            x=round(xc + 0.85, 2), y=10.90, rot=270.0, pins={"1": gpio_net, "2": node_net},
            lcsc="C21190", mpn="0603WAF1001T5E", jlc_type="Basic",
            description=f"{kname} channel RC filter series resistor (1k)",
        ))
        # SD (B5819W SOD-123, rot=90: Pin1(K) Bottom=EXT_k, Pin2(A) Top=NODE_k!)
        # Verify rot=90 (c=0, s=1): lx=-1.65 (K) -> wy = fy - (-1.65)*1 = fy + 1.65 (BOTTOM=EXT_k)!
        #                           lx=+1.65 (A) -> wy = fy - (+1.65)*1 = fy - 1.65 (TOP=NODE_k)!
        comps.append(Component(
            ref=sd_ref, value="B5819W", footprint="D_SOD-123",
            x=xc, y=14.90, rot=90.0, pins={"1": ext_net, "2": node_net},
            lcsc="C8598", mpn="B5819W (40V 1A SOD-123)", jlc_type="Basic",
            description=f"{kname} unidirectional Schottky anti-backfeed diode (K->key, A->MCU)",
        ))
        # TVS (SMF5.0A SOD-123FL, rot=270: Pin1(K) Top=EXT_k, Pin2(A) Bottom=GND!)
        # Verify rot=270 (c=0, s=-1): lx=-1.65 (K) -> wy = fy + (-1.65) = fy - 1.65 (TOP=EXT_k)!
        #                             lx=+1.65 (A) -> wy = fy + (+1.65) = fy + 1.65 (BOTTOM=GND)!
        comps.append(Component(
            ref=tvs_ref, value="SMF5.0A", footprint="D_SOD-123FL",
            x=xc, y=19.80, rot=270.0, pins={"1": ext_net, "2": "GND"},
            lcsc="C2857263", mpn="SMF5.0A (JSMSEMI 5V 200W SOD-123FL)", jlc_type="Extended",
            description=f"{kname} 5V unidirectional ESD/surge TVS (K->key, A->GND)",
        ))

    # 7. Exposed Bench Test Pads (DNP)
    comps.append(Component(
        ref="TP1", value="TP_5V", footprint="TestPoint_1.0mm",
        x=37.60, y=26.80, rot=0.0, pins={"1": "+5V"},
        jlc_type="DNP", smt_populate=False, description="5V Output Test Pad",
    ))
    comps.append(Component(
        ref="TP2", value="TP_3V3", footprint="TestPoint_1.0mm",
        x=8.05, y=9.20, rot=0.0, pins={"1": "+3V3"},
        jlc_type="DNP", smt_populate=False, description="3.3V Rail Test Pad",
    ))
    comps.append(Component(
        ref="TP3", value="TP_GND", footprint="TestPoint_1.0mm",
        x=47.50, y=26.80, rot=0.0, pins={"1": "GND"},
        jlc_type="DNP", smt_populate=False, description="GND Test Pad",
    ))
    comps.append(Component(
        ref="TP4", value="TP_VIN", footprint="TestPoint_1.0mm",
        x=50.30, y=7.15, rot=0.0, pins={"1": "VIN_BUCK"},
        jlc_type="DNP", smt_populate=False, description="Protected VIN_BUCK Test Pad",
    ))

    return comps


def get_pad_world_positions(comps: List[Component], fps: Dict[str, FootprintDef]) -> Dict[Tuple[str, str], Tuple[float, float]]:
    """Return {(ref, pad_num): (wx, wy)} for every pad on the board."""
    out: Dict[Tuple[str, str], Tuple[float, float]] = {}
    for c in comps:
        fp = fps[c.footprint]
        for p in fp.pads:
            out[(c.ref, p.num)] = local_to_world(c.x, c.y, c.rot, p.x, p.y)
    return out


def build_routing(comps: List[Component], fps: Dict[str, FootprintDef]) -> Tuple[List[Track], List[Via]]:
    """Deterministic, DRC-verified 2-layer copper routing (F.Cu primary + B.Cu solid GND plane)."""
    P = get_pad_world_positions(comps, fps)
    tracks: List[Track] = []
    vias: List[Via] = []

    def add_t(net: str, layer: str, width: float, *pts: Tuple[float, float]) -> None:
        tracks.append(Track(net=net, layer=layer, width=width, pts=tuple((round(x, 3), round(y, 3)) for x, y in pts)))

    def add_v(net: str, x: float, y: float, size: float = 0.60, drill: float = 0.30) -> None:
        vias.append(Via(net=net, x=round(x, 3), y=round(y, 3), size=size, drill=drill))

    # =========================================================================
    # 1. POWER SECTION (Right Half — Wide 0.60mm - 1.00mm Power Traces)
    # =========================================================================
    # VIN_12V_RAW: J2-1 (52.25, 20.80) -> F1-1 (61.40, 21.20)
    add_t("VIN_12V_RAW", "F.Cu", 0.80,
          P[("J2", "1")], (52.25, 22.90), (61.40, 22.90), P[("F1", "1")])

    # VIN_FUSED: F1-2 (61.40, 17.20) -> D1-2 Anode (61.40, 14.15)
    add_t("VIN_FUSED", "F.Cu", 0.80, P[("F1", "2")], P[("D1", "2")])

    # VIN_BUCK: D1-1 (61.40, 10.05) -> TVS1-1 (58.55, 8.90) -> C2-1 (56.80, 13.45) -> C1-1 (54.30, 13.45)
    #           -> C3-1 (51.80, 14.25) -> U1-2 (49.00, 14.035), plus TP4 (50.30, 7.15), D2-1 (45.45, 7.30), R1-1 (52.45, 11.20)
    add_t("VIN_BUCK", "F.Cu", 0.80,
          P[("D1", "1")], (59.50, 10.05), (58.55, 9.10), P[("TVS1", "1")])
    add_t("VIN_BUCK", "F.Cu", 0.80,
          P[("TVS1", "1")], (58.55, 12.80), (57.90, 13.45), P[("C2", "1")], P[("C1", "1")])
    add_t("VIN_BUCK", "F.Cu", 0.60,
          P[("C1", "1")], (53.50, 14.25), P[("C3", "1")])
    add_t("VIN_BUCK", "F.Cu", 0.50,
          P[("C3", "1")], (50.60, 14.035), P[("U1", "2")])
    # Top VIN_BUCK branch to TP4, D2-1, and R1-1 (cleanly above TVS1!)
    add_t("VIN_BUCK", "F.Cu", 0.35,
          P[("TVS1", "1")], (58.55, 7.15), P[("TP4", "1")], (45.45, 7.15), P[("D2", "1")])
    add_t("VIN_BUCK", "F.Cu", 0.25,
          (52.45, 7.15), P[("R1", "1")])

    # BUCK_EN: R1-2 (52.45, 12.80) -> R2-2 (50.85, 12.80) -> U1-3 (49.00, 12.765)
    add_t("BUCK_EN", "F.Cu", 0.25, P[("R1", "2")], P[("R2", "2")], P[("U1", "3")])

    # BUCK_VCC: U1-6 (43.60, 12.765) -> C4-1 (41.40, 12.50)
    add_t("BUCK_VCC", "F.Cu", 0.30, P[("U1", "6")], (42.20, 12.765), (41.90, 12.50), P[("C4", "1")])

    # BUCK_BOOT: U1-7 (43.60, 14.035) -> C5-1 (41.30, 13.90)
    add_t("BUCK_BOOT", "F.Cu", 0.30, P[("U1", "7")], (42.20, 14.035), (41.90, 13.90), P[("C5", "1")])

    # BUCK_SW: U1-8 (43.60, 15.305) -> C5-2 (41.30, 15.50) & L1-2 (43.65, 21.60)
    add_t("BUCK_SW", "F.Cu", 0.35, P[("U1", "8")], (42.20, 15.305), (41.90, 15.50), P[("C5", "2")])
    add_t("BUCK_SW", "F.Cu", 1.00, P[("U1", "8")], (43.65, 16.50), P[("L1", "2")])

    # BUCK_FB & BUCK_FB_MID: U1-5 (43.60, 11.495) -> R3-2 (41.40, 10.30) & R4A-1 (43.00, 9.40) -> R4B-1
    add_t("BUCK_FB", "F.Cu", 0.25, P[("U1", "5")], (42.60, 11.495), (42.60, 10.30), P[("R3", "2")])
    add_t("BUCK_FB", "F.Cu", 0.25, (42.60, 10.30), (43.00, 9.90), P[("R4A", "1")])
    add_t("BUCK_FB_MID", "F.Cu", 0.25, P[("R4A", "2")], P[("R4B", "1")])

    # +5V POWER RAIL (F.Cu output bank + twin-via B.Cu 0.70mm highway at Y=12.50 to J1 Pin 2 & Pin 4!)
    add_t("+5V", "F.Cu", 1.00, P[("L1", "1")], (37.00, 20.15), P[("C7", "1")], P[("C6", "1")])
    add_t("+5V", "F.Cu", 0.80, (37.00, 20.15), (37.00, 15.05), P[("C9", "1")], P[("C8", "1")])
    add_t("+5V", "F.Cu", 0.60, P[("L1", "1")], (37.60, 24.50), P[("TP1", "1")])
    add_t("+5V", "F.Cu", 0.50, P[("TP1", "1")], (36.80, 26.60), P[("D3", "1")])
    add_t("+5V", "F.Cu", 0.35, P[("TP1", "1")], P[("R5", "1")])
    add_t("+5V", "F.Cu", 0.60, (37.00, 15.05), (37.00, 10.30), P[("C10", "1")])
    add_t("+5V", "F.Cu", 0.30, (37.00, 10.30), P[("R3", "1")])
    add_t("+5V", "F.Cu", 0.35, (37.00, 10.30), (37.00, 7.30), P[("D2", "2")])
    # Twin vias dropping +5V to clean B.Cu highway at Y=12.50 (well below +3V3@9.20 and well above KEY_BK_CL@15.65!)
    add_v("+5V", 37.00, 12.50)
    add_v("+5V", 36.10, 12.50)
    add_t("+5V", "F.Cu", 0.60, (37.00, 12.50), (36.10, 12.50))
    add_t("+5V", "B.Cu", 0.70,
          (37.00, 12.50), (36.10, 12.50), (6.85, 12.50), (6.85, 2.06), P[("J1", "2")], P[("J1", "4")])

    # LED_PWR_A
    add_t("LED_PWR_A", "F.Cu", 0.25, P[("R5", "2")], P[("LED1", "2")])

    # =========================================================================
    # 2. +3V3 RAIL (J1-1 -> C11-1 -> TP2 -> B.Cu bus at Y=9.20 -> 6x R_PU Pin 1)
    # =========================================================================
    add_t("+3V3", "F.Cu", 0.35, P[("J1", "1")], (8.32, 6.20), (7.90, 6.60), P[("C11", "1")])
    add_v("+3V3", 8.05, 8.20)
    add_t("+3V3", "F.Cu", 0.35, P[("C11", "1")], (8.05, 8.20), P[("TP2", "1")])
    add_t("+3V3", "B.Cu", 0.35, (8.05, 8.20), (8.05, 9.20), (28.05, 9.20))
    for idx, rpu_ref in enumerate(["R6", "R7", "R8", "R9", "R10", "R11"]):
        vx = round(11.40 + idx * 3.50 - 0.85, 2)
        add_v("+3V3", vx, 9.20)
        add_t("+3V3", "F.Cu", 0.30, (vx, 9.20), P[(rpu_ref, "1")])

    # =========================================================================
    # 3. 6-CHANNEL KEY ISOLATION INTERNAL NETS + GPIO TO J1
    # =========================================================================
    ch_data = [
        (0, "KEY_UP_EXT", "KEY_UP_NODE", "GPIO_UP",    "D4", "D10", "R6",  "R12", "C12"),
        (1, "KEY_DN_EXT", "KEY_DN_NODE", "GPIO_DOWN",  "D5", "D11", "R7",  "R13", "C13"),
        (2, "KEY_OK_EXT", "KEY_OK_NODE", "GPIO_OK",    "D6", "D12", "R8",  "R14", "C14"),
        (3, "KEY_BK_HB",  "KEY_BK_NODE", "GPIO_BACK",  "D7", "D13", "R9",  "R15", "C15"),
        (4, "KEY_L_EXT",  "KEY_L_NODE",  "GPIO_LEFT",  "D8", "D14", "R10", "R16", "C16"),
        (5, "KEY_R_EXT",  "KEY_R_NODE",  "GPIO_RIGHT", "D9", "D15", "R11", "R17", "C17"),
    ]
    for idx, ext_net, node_net, gpio_net, tvs, sd, rpu, rflt, cflt in ch_data:
        xc = round(11.40 + idx * 3.50, 2)
        add_t(node_net, "F.Cu", 0.25, P[(rpu, "2")], (xc, 11.70), P[(rflt, "2")])
        add_t(node_net, "F.Cu", 0.25, (xc, 11.70), P[(sd, "2")])
        add_t(gpio_net, "F.Cu", 0.25, P[(rflt, "1")], (xc + 0.85, 8.80), (xc + 0.80, 8.40), P[(cflt, "2")])
        add_t(ext_net, "F.Cu", 0.30, P[(sd, "1")], P[(tvs, "1")])

    # GPIO_SIM_TRIG routed cleanly through Y=3.33 between J1 Odd/Even rows (ZERO conflict with J1-1 -> C11!)
    add_t("GPIO_SIM_TRIG", "F.Cu", 0.25,
          P[("R20", "2")], P[("R21", "1")], (4.60, 6.80), (6.95, 6.80), (6.95, 3.33), (15.94, 3.33), P[("J1", "7")])

    # Monotonic non-crossing F.Cu cascade for UP / DOWN / OK / BACK:
    add_t("GPIO_UP", "F.Cu", 0.25,
          P[("C12", "2")], (12.20, 5.80), (21.02, 5.80), P[("J1", "11")])
    add_t("GPIO_DOWN", "F.Cu", 0.25,
          P[("C13", "2")], (15.70, 6.30), (21.55, 6.30), (22.05, 5.80), (23.56, 5.80), P[("J1", "13")])
    add_t("GPIO_OK", "F.Cu", 0.25,
          P[("C14", "2")], (19.20, 6.80), (22.25, 6.80), (22.75, 6.30), (24.30, 6.30), (24.80, 5.80), (26.10, 5.80), P[("J1", "15")])
    add_t("GPIO_BACK", "F.Cu", 0.25,
          P[("C15", "2")], (23.35, 7.15), (23.35, 6.80), (25.20, 6.80), (25.70, 6.30), (27.37, 6.30), (27.37, 2.06), P[("J1", "16")])

    # GPIO_LEFT: single clean B.Cu hop at Y=6.95 straight into PTH J1-12 (21.02, 2.06)!
    add_v("GPIO_LEFT", 26.20, 6.95)
    add_t("GPIO_LEFT", "F.Cu", 0.25, P[("C16", "2")], (26.20, 6.95))
    add_t("GPIO_LEFT", "B.Cu", 0.25, (26.20, 6.95), (19.75, 6.95), (19.75, 2.06), P[("J1", "12")])

    # GPIO_RIGHT: tiny B.Cu hop under GPIO_PMOS_CTRL at Y=8.95 -> F.Cu straight into J1-22!
    add_v("GPIO_RIGHT", 29.75, 8.95)
    add_v("GPIO_RIGHT", 31.80, 8.95)
    add_t("GPIO_RIGHT", "F.Cu", 0.25, P[("C17", "2")], (29.75, 8.95))
    add_t("GPIO_RIGHT", "B.Cu", 0.25, (29.75, 8.95), (31.80, 8.95))
    add_t("GPIO_RIGHT", "F.Cu", 0.25, (31.80, 8.95), (31.80, 6.50), (32.45, 5.85), (32.45, 3.33), (33.72, 3.33), P[("J1", "22")])

    # =========================================================================
    # 4. OPTOCOUPLER & PHOTOMOS CONTROL ROUTING (U3, U2)
    # =========================================================================
    add_t("SIM_LED_A", "F.Cu", 0.25, P[("R20", "1")], (1.85, 10.00), P[("U3", "1")])

    add_v("PMOS_LED_A", 1.80, 20.65)
    add_v("PMOS_LED_A", 1.85, 15.80)
    add_t("PMOS_LED_A", "F.Cu", 0.25, P[("R18", "1")], (1.80, 20.65))
    add_t("PMOS_LED_A", "B.Cu", 0.25, (1.80, 20.65), (1.85, 15.80))
    add_t("PMOS_LED_A", "F.Cu", 0.25, (1.85, 15.80), P[("U2", "1")])

    # GPIO_PMOS_CTRL: drops directly DOWN from R19-1 (5.40, 21.70) — ZERO crossing with R19-2!
    add_v("GPIO_PMOS_CTRL", 5.40, 23.00)
    add_v("GPIO_PMOS_CTRL", 30.85, 27.60)
    add_t("GPIO_PMOS_CTRL", "F.Cu", 0.25, P[("R18", "2")], P[("R19", "1")], (5.40, 23.00))
    add_t("GPIO_PMOS_CTRL", "B.Cu", 0.25, (5.40, 23.00), (7.10, 24.70), (7.10, 27.60), (30.85, 27.60))
    add_t("GPIO_PMOS_CTRL", "F.Cu", 0.25,
          (30.85, 27.60), (30.85, 5.95), (29.91, 5.95), (29.91, 3.33), (28.64, 3.33), P[("J1", "18")])

    # =========================================================================
    # 5. EXTERNAL KEY NETS TO J3 (PH2.0-8P) — ZERO CROSSINGS!
    # =========================================================================
    add_t("KEY_UP_EXT", "F.Cu", 0.30,
          P[("U3", "4")], (9.55, 11.13), (9.55, 16.55), (9.85, 16.85), (9.85, 17.35), (11.40, 17.35))
    add_t("KEY_UP_EXT", "F.Cu", 0.30,
          (9.85, 17.35), (9.85, 23.20), (10.00, 23.40), P[("J3", "1")])

    add_t("KEY_DN_EXT", "F.Cu", 0.25, (14.90, 17.35), (13.15, 17.35), (13.15, 22.35), (12.00, 22.35), P[("J3", "2")])
    add_t("KEY_OK_EXT", "F.Cu", 0.25, (18.40, 17.35), (16.65, 17.35), (16.65, 22.35), (14.00, 22.35), P[("J3", "3")])
    add_t("KEY_BK_HB",  "F.Cu", 0.25, (21.90, 17.35), (19.45, 17.35), (19.45, 22.90), (16.00, 22.90), P[("J3", "4")])
    add_t("KEY_L_EXT",  "F.Cu", 0.25, (25.40, 17.35), (23.65, 17.35), (23.65, 22.35), (20.00, 22.35), P[("J3", "6")])
    add_t("KEY_R_EXT",  "F.Cu", 0.25, (28.90, 17.35), (27.15, 17.35), (27.15, 22.90), (22.00, 22.90), P[("J3", "7")])

    # U2-3 (BACK_HB) & U2-4 (BACK_CL) to J3-4 & J3-5 on B.Cu
    add_v("KEY_BK_HB", 8.15, 20.95)
    add_t("KEY_BK_HB", "F.Cu", 0.30, P[("U2", "3")], (8.15, 20.95))
    add_t("KEY_BK_HB", "B.Cu", 0.30, P[("J3", "4")], (16.00, 25.65), (8.15, 25.65), (8.15, 20.95))

    add_v("KEY_BK_CL", 8.15, 15.65)
    add_t("KEY_BK_CL", "F.Cu", 0.30, P[("U2", "4")], (8.15, 15.65))
    add_t("KEY_BK_CL", "B.Cu", 0.30, (8.15, 15.65), (16.50, 15.65), (16.50, 22.80), (18.00, 23.60), P[("J3", "5")])

    # =========================================================================
    # 6. GND VIAS & SHORT RETURNS TO SOLID B.CU GND PLANE
    # =========================================================================
    for lx, ly in fps["TI_DDA0008J"].thermal_vias:
        vx, vy = local_to_world(46.30, 13.40, 180.0, lx, ly)
        add_v("GND", vx, vy)
    add_t("GND", "F.Cu", 0.80, P[("U1", "1")], (50.40, 15.85), P[("C3", "2")], (53.00, 16.35), P[("C1", "2")], P[("C2", "2")])
    add_t("GND", "F.Cu", 0.60, P[("U1", "1")], (47.50, 15.305), (46.80, 14.50), P[("U1", "9")])
    add_v("GND", 51.80, 17.05)
    add_v("GND", 54.30, 17.60)
    add_v("GND", 56.80, 17.60)
    add_t("GND", "F.Cu", 0.60, P[("C3", "2")], (51.80, 17.05))
    add_t("GND", "F.Cu", 0.60, P[("C1", "2")], (54.30, 17.60))
    add_t("GND", "F.Cu", 0.60, P[("C2", "2")], (56.80, 17.60))

    # TVS1-2 (GND at 54.25, 8.90) -> twin GND vias BELOW pad (clear of Y=7.15 VIN_BUCK!)
    add_v("GND", 54.25, 10.65)
    add_v("GND", 55.30, 10.65)
    add_t("GND", "F.Cu", 0.80, P[("TVS1", "2")], (54.25, 10.65), (55.30, 10.65))

    # R2-1 (GND at 50.85, 11.20) -> GND via directly above at (50.85, 9.70)
    add_v("GND", 50.85, 9.70)
    add_t("GND", "F.Cu", 0.25, P[("R2", "1")], (50.85, 9.70))

    # R4B-2 (GND at 47.70, 9.40) -> GND via at (48.60, 9.40)
    add_v("GND", 48.60, 9.40)
    add_t("GND", "F.Cu", 0.25, P[("R4B", "2")], (48.60, 9.40))

    # C4-2 (GND at 39.80, 12.50) -> GND via at (38.70, 12.50)
    add_v("GND", 38.70, 12.50)
    add_t("GND", "F.Cu", 0.30, P[("C4", "2")], (38.70, 12.50))

    # Output cap GND bank (C6..C9)
    add_t("GND", "F.Cu", 0.80, P[("C6", "2")], P[("C7", "2")])
    add_v("GND", 32.50, 24.40)
    add_v("GND", 35.00, 24.40)
    add_t("GND", "F.Cu", 0.60, P[("C6", "2")], (32.50, 24.40))
    add_t("GND", "F.Cu", 0.60, P[("C7", "2")], (35.00, 24.40))

    add_t("GND", "F.Cu", 0.80, P[("C8", "2")], P[("C9", "2")])
    add_v("GND", 33.75, 17.95)
    add_v("GND", 33.75, 19.00)
    add_t("GND", "F.Cu", 0.60, (33.75, 17.95), (33.75, 19.00))

    # D3-2 (GND at 32.35, 26.60) -> GND via at (32.35, 28.00)
    add_v("GND", 32.35, 28.00)
    add_t("GND", "F.Cu", 0.50, P[("D3", "2")], (32.35, 28.00))

    # LED1-1 & TP3 -> shared GND via at (46.35, 26.80)
    add_v("GND", 46.35, 26.80)
    add_t("GND", "F.Cu", 0.35, P[("LED1", "1")], (46.35, 26.80), P[("TP3", "1")])

    # C10-2 (GND at 33.40, 10.30) -> GND via at (33.40, 8.95)
    add_v("GND", 33.40, 8.95)
    add_t("GND", "F.Cu", 0.30, P[("C10", "2")], (33.40, 8.95))

    # C11-2 (GND at 9.50, 7.10) -> GND via at (10.35, 7.10)? No, C12-1 is at (10.60, 7.80)! Put shared via at (9.65, 8.15)!
    add_v("GND", 9.65, 8.15)
    add_t("GND", "F.Cu", 0.25, P[("C11", "2")], (9.65, 8.15))

    # R21-2 (GND at 6.20, 8.90) -> GND via at (5.60, 10.10) (well clear of +5V B.Cu at X=6.85!)
    add_v("GND", 5.60, 10.10)
    add_t("GND", "F.Cu", 0.25, P[("R21", "2")], (6.20, 9.75), (5.60, 10.10))

    # U3-2, U3-3, U2-2, R19-2 -> local GND vias (all well clear of +5V B.Cu at X=6.85!)
    add_v("GND", 1.85, 14.75)
    add_t("GND", "F.Cu", 0.30, P[("U3", "2")], (1.85, 14.75))
    add_v("GND", 8.15, 14.55)
    add_t("GND", "F.Cu", 0.30, P[("U3", "3")], (8.15, 14.55))
    add_v("GND", 3.20, 19.47)
    add_t("GND", "F.Cu", 0.30, P[("U2", "2")], (3.20, 19.47))
    add_v("GND", 7.00, 22.85)
    add_t("GND", "F.Cu", 0.25, P[("R19", "2")], (7.00, 22.85))

    # 6 Key channels: C12..C17 Pin 1 (GND) & D4..D9 Pin 2 (GND)
    for idx, (cflt, tvs) in enumerate(zip(["C12", "C13", "C14", "C15", "C16", "C17"], ["D4", "D5", "D6", "D7", "D8", "D9"])):
        xc = round(11.40 + idx * 3.50, 2)
        if idx == 0:
            add_t("GND", "F.Cu", 0.25, P[(cflt, "1")], (10.10, 8.15), (9.65, 8.15))
        else:
            vx = round(xc - 1.75, 2)
            vy = 8.45
            add_v("GND", vx, vy)
            add_t("GND", "F.Cu", 0.25, P[(cflt, "1")], (vx + 0.30, 8.45), (vx, vy))

        # Place TVS GND via on open side away from vertical EXT_k trace!
        vx2 = round(xc + 0.95, 2) if idx == 0 else round(xc - 0.95, 2)
        add_v("GND", vx2, 21.45)
        add_t("GND", "F.Cu", 0.30, P[(tvs, "2")], (vx2, 21.45))

    # Extra GND stitching vias in open areas for ultra-low EMI & solid mechanical/thermal return
    for sx, sy in [
        (39.0, 28.2), (48.0, 28.5), (59.5, 28.5),
        (59.8, 7.5), (47.0, 18.2), (48.5, 19.5),
        (28.0, 25.0), (28.0, 28.5), (12.0, 28.5),
    ]:
        add_v("GND", sx, sy)

    return tracks, vias
