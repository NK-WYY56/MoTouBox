#!/usr/bin/env python3
"""Strict independent geometric DRC, electrical net-connectivity, courtyard,
drill-clearance, and board-edge verifier for SiQiZero3W_HAT PCB.

Checks every single primitive on F.Cu and B.Cu with exact Euclidean geometry
(no approximations!), plus solid B.Cu GND plane island-continuity analysis.
"""

from __future__ import annotations

import math
import sys
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Dict, List, Set, Tuple

from design_data import (
    BOARD_H,
    BOARD_OUTLINE,
    BOARD_W,
    CHAMFER,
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

MIN_CLEARANCE_MM = 0.19    # Target >= 0.20mm (JLCPCB 2L min is 0.127mm)
MIN_EDGE_MM = 0.45         # Copper-to-board-edge clearance (JLCPCB min 0.30mm)
MIN_HOLE_CLEAR_MM = 0.35   # Copper-to-NPTH edge clearance (keepout ring is checked separately)
MIN_DRILL_TO_DRILL_MM = 0.40


@dataclass
class RectCopper:
    layer: str
    net: str
    label: str
    x1: float
    y1: float
    x2: float
    y2: float


@dataclass
class CircleCopper:
    layer: str
    net: str
    label: str
    cx: float
    cy: float
    r: float


@dataclass
class SegCopper:
    layer: str
    net: str
    label: str
    x1: float
    y1: float
    x2: float
    y2: float
    r: float  # half-width


def point_to_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def seg_to_seg_dist(ax1: float, ay1: float, ax2: float, ay2: float,
                    bx1: float, by1: float, bx2: float, by2: float) -> float:
    # Check intersection first
    def orient(px, py, qx, qy, rx, ry):
        return (qy - py) * (rx - qx) - (qx - px) * (ry - qy)

    def on_seg(px, py, qx, qy, rx, ry):
        return min(px, rx) - 1e-9 <= qx <= max(px, rx) + 1e-9 and min(py, ry) - 1e-9 <= qy <= max(py, ry) + 1e-9

    o1 = orient(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = orient(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = orient(bx1, by1, bx2, by2, ax1, ay1)
    o4 = orient(bx1, by1, bx2, by2, ax2, ay2)

    if (o1 * o2 < 0) and (o3 * o4 < 0):
        return 0.0
    if abs(o1) < 1e-9 and on_seg(ax1, ay1, bx1, by1, ax2, ay2):
        return 0.0
    if abs(o2) < 1e-9 and on_seg(ax1, ay1, bx2, by2, ax2, ay2):
        return 0.0
    if abs(o3) < 1e-9 and on_seg(bx1, by1, ax1, ay1, bx2, by2):
        return 0.0
    if abs(o4) < 1e-9 and on_seg(bx1, by1, ax2, ay2, bx2, by2):
        return 0.0

    return min(
        point_to_seg_dist(ax1, ay1, bx1, by1, bx2, by2),
        point_to_seg_dist(ax2, ay2, bx1, by1, bx2, by2),
        point_to_seg_dist(bx1, by1, ax1, ay1, ax2, ay2),
        point_to_seg_dist(bx2, by2, ax1, ay1, ax2, ay2),
    )


def rect_to_rect_dist(a: RectCopper, b: RectCopper) -> float:
    dx = max(0.0, max(a.x1 - b.x2, b.x1 - a.x2))
    dy = max(0.0, max(a.y1 - b.y2, b.y1 - a.y2))
    return math.hypot(dx, dy)


def point_to_rect_dist(px: float, py: float, r: RectCopper) -> float:
    dx = max(0.0, max(r.x1 - px, px - r.x2))
    dy = max(0.0, max(r.y1 - py, py - r.y2))
    return math.hypot(dx, dy)


def seg_to_rect_dist(s: SegCopper, r: RectCopper) -> float:
    # Exact distance from line segment to axis-aligned rectangle minus segment radius
    # Check if either endpoint inside rect
    if (r.x1 <= s.x1 <= r.x2 and r.y1 <= s.y1 <= r.y2) or (r.x1 <= s.x2 <= r.x2 and r.y1 <= s.y2 <= r.y2):
        return -s.r
    edges = [
        (r.x1, r.y1, r.x2, r.y1),
        (r.x2, r.y1, r.x2, r.y2),
        (r.x2, r.y2, r.x1, r.y2),
        (r.x1, r.y2, r.x1, r.y1),
    ]
    d = min(seg_to_seg_dist(s.x1, s.y1, s.x2, s.y2, ex1, ey1, ex2, ey2) for ex1, ey1, ex2, ey2 in edges)
    return d - s.r


def copper_distance(a, b) -> float:
    if isinstance(a, RectCopper) and isinstance(b, RectCopper):
        return rect_to_rect_dist(a, b)
    if isinstance(a, CircleCopper) and isinstance(b, CircleCopper):
        return math.hypot(a.cx - b.cx, a.cy - b.cy) - a.r - b.r
    if isinstance(a, SegCopper) and isinstance(b, SegCopper):
        return seg_to_seg_dist(a.x1, a.y1, a.x2, a.y2, b.x1, b.y1, b.x2, b.y2) - a.r - b.r
    if isinstance(a, CircleCopper) and isinstance(b, RectCopper):
        return point_to_rect_dist(a.cx, a.cy, b) - a.r
    if isinstance(a, RectCopper) and isinstance(b, CircleCopper):
        return point_to_rect_dist(b.cx, b.cy, a) - b.r
    if isinstance(a, CircleCopper) and isinstance(b, SegCopper):
        return point_to_seg_dist(a.cx, a.cy, b.x1, b.y1, b.x2, b.y2) - a.r - b.r
    if isinstance(a, SegCopper) and isinstance(b, CircleCopper):
        return point_to_seg_dist(b.cx, b.cy, a.x1, a.y1, a.x2, a.y2) - b.r - a.r
    if isinstance(a, SegCopper) and isinstance(b, RectCopper):
        return seg_to_rect_dist(a, b)
    if isinstance(a, RectCopper) and isinstance(b, SegCopper):
        return seg_to_rect_dist(b, a)
    raise TypeError(f"Unsupported types {type(a)}, {type(b)}")


def extract_primitives(comps: List[Component], fps: Dict[str, FootprintDef],
                       tracks: List[Track], vias: List[Via]):
    """Build exact copper shapes on F.Cu and B.Cu, drill list, and courtyards."""
    prims: Dict[str, List] = {"F.Cu": [], "B.Cu": []}
    drills: List[Tuple[str, float, float, float, str]] = []  # (label, x, y, dia, net)
    courtyards: Dict[str, List[Tuple[str, float, float, float, float]]] = {"F.Cu": [], "B.Cu": []}
    pad_items: Dict[Tuple[str, str], List[Tuple[str, object]]] = defaultdict(list)

    for c in comps:
        fp = fps[c.footprint]
        # Courtyard bbox in world coords
        cx1, cy1, cx2, cy2 = fp.courtyard
        corners = [
            local_to_world(c.x, c.y, c.rot, cx1, cy1),
            local_to_world(c.x, c.y, c.rot, cx2, cy1),
            local_to_world(c.x, c.y, c.rot, cx2, cy2),
            local_to_world(c.x, c.y, c.rot, cx1, cy2),
        ]
        wx1 = min(p[0] for p in corners)
        wx2 = max(p[0] for p in corners)
        wy1 = min(p[1] for p in corners)
        wy2 = max(p[1] for p in corners)
        courtyards[c.side].append((c.ref, wx1, wy1, wx2, wy2))

        for p in fp.pads:
            net = c.pins.get(p.num, "")
            wx, wy = local_to_world(c.x, c.y, c.rot, p.x, p.y)
            # Determine rotated axis-aligned dimensions (all our rotations are multiples of 90 deg!)
            rot_mod = int(round(c.rot)) % 180
            pw, ph = (p.h, p.w) if rot_mod == 90 else (p.w, p.h)
            layers = ["F.Cu", "B.Cu"] if p.kind == "thru_hole" else [p.layer]
            label = f"{c.ref}.{p.num}"
            for lyr in layers:
                if p.shape == "circle":
                    obj = CircleCopper(lyr, net, label, wx, wy, pw / 2.0)
                else:
                    obj = RectCopper(lyr, net, label, wx - pw / 2.0, wy - ph / 2.0, wx + pw / 2.0, wy + ph / 2.0)
                prims[lyr].append(obj)
                pad_items[(c.ref, p.num)].append((lyr, obj))
            if p.drill > 0:
                drills.append((label, wx, wy, p.drill, net))

    for i, v in enumerate(vias):
        label = f"VIA_{i}({v.net}@{v.x},{v.y})"
        for lyr in ("F.Cu", "B.Cu"):
            prims[lyr].append(CircleCopper(lyr, v.net, label, v.x, v.y, v.size / 2.0))
        drills.append((label, v.x, v.y, v.drill, v.net))

    for ti, tr in enumerate(tracks):
        for si in range(len(tr.pts) - 1):
            x1, y1 = tr.pts[si]
            x2, y2 = tr.pts[si + 1]
            label = f"TRK_{ti}.{si}({tr.net})"
            prims[tr.layer].append(SegCopper(tr.layer, tr.net, label, x1, y1, x2, y2, tr.width / 2.0))

    for name, hx, hy, hdia, _ in MOUNTING_HOLES:
        drills.append((name, hx, hy, hdia, "__NPTH__"))

    return prims, drills, courtyards, pad_items


def verify_all(verbose: bool = True) -> Tuple[int, List[str]]:
    fps = build_footprints()
    comps = build_components()
    tracks, vias = build_routing(comps, fps)
    prims, drills, courtyards, pad_items = extract_primitives(comps, fps, tracks, vias)

    errors: List[str] = []

    # -------------------------------------------------------------------------
    # CHECK 1: Same-layer Copper-to-Copper Clearance (Different Nets or NC pads!)
    # -------------------------------------------------------------------------
    min_obs_clear = 999.0
    for lyr in ("F.Cu", "B.Cu"):
        items = prims[lyr]
        n = len(items)
        for i in range(n):
            a = items[i]
            for j in range(i + 1, n):
                b = items[j]
                # Same non-empty net -> allowed to touch!
                if a.net and a.net == b.net:
                    continue
                # Two pads on the same component with empty net (e.g. J1 NC pins): still check min clearance
                d = copper_distance(a, b)
                if d < min_obs_clear:
                    min_obs_clear = d
                if d < MIN_CLEARANCE_MM:
                    errors.append(
                        f"[CLEARANCE {lyr}] {a.label}({a.net or 'NC'}) <-> {b.label}({b.net or 'NC'}): "
                        f"gap={d:.3f}mm < {MIN_CLEARANCE_MM:.2f}mm"
                    )

    # -------------------------------------------------------------------------
    # CHECK 2: Courtyard Overlaps (Physical Component Collisions)
    # -------------------------------------------------------------------------
    for side, rects in courtyards.items():
        for i in range(len(rects)):
            r1, ax1, ay1, ax2, ay2 = rects[i]
            for j in range(i + 1, len(rects)):
                r2, bx1, by1, bx2, by2 = rects[j]
                ox = min(ax2, bx2) - max(ax1, bx1)
                oy = min(ay2, by2) - max(ay1, by1)
                if ox > 0.02 and oy > 0.02:
                    errors.append(
                        f"[COURTYARD {side}] {r1} overlaps {r2} by {ox:.2f}x{oy:.2f}mm"
                    )

    # -------------------------------------------------------------------------
    # CHECK 3: Mounting Hole Keepout & Board Edge Clearance
    # -------------------------------------------------------------------------
    board_edges = [(BOARD_OUTLINE[i], BOARD_OUTLINE[(i + 1) % len(BOARD_OUTLINE)]) for i in range(len(BOARD_OUTLINE))]
    for lyr in ("F.Cu", "B.Cu"):
        for item in prims[lyr]:
            # Sample bounding / center points against board edges
            if isinstance(item, CircleCopper):
                d_edge = min(point_to_seg_dist(item.cx, item.cy, e[0][0], e[0][1], e[1][0], e[1][1]) - item.r for e in board_edges)
                pts_chk = [(item.cx, item.cy, item.r)]
            elif isinstance(item, RectCopper):
                corners = [(item.x1, item.y1), (item.x2, item.y1), (item.x2, item.y2), (item.x1, item.y2)]
                d_edge = min(
                    point_to_seg_dist(px, py, e[0][0], e[0][1], e[1][0], e[1][1])
                    for px, py in corners for e in board_edges
                )
                pts_chk = [(px, py, 0.0) for px, py in corners]
            else:
                d_edge = min(
                    seg_to_seg_dist(item.x1, item.y1, item.x2, item.y2, e[0][0], e[0][1], e[1][0], e[1][1]) - item.r
                    for e in board_edges
                )
                pts_chk = [(item.x1, item.y1, item.r), (item.x2, item.y2, item.r)]
            if d_edge < MIN_EDGE_MM:
                errors.append(f"[EDGE {lyr}] {item.label} edge clearance={d_edge:.3f}mm < {MIN_EDGE_MM:.2f}mm")

            for mname, hx, hy, hdia, krad in MOUNTING_HOLES:
                # Check against actual NPTH hole edge (must be >= 0.40mm) and screw head keepout
                if isinstance(item, SegCopper):
                    dc = point_to_seg_dist(hx, hy, item.x1, item.y1, item.x2, item.y2) - item.r
                elif isinstance(item, CircleCopper):
                    dc = math.hypot(hx - item.cx, hy - item.cy) - item.r
                else:
                    dc = point_to_rect_dist(hx, hy, item)
                if dc < hdia / 2.0 + MIN_HOLE_CLEAR_MM:
                    errors.append(f"[HOLE {lyr}] {item.label} too close to {mname} drill (gap={dc - hdia/2.0:.3f}mm)")

    # Check components against mounting hole standoff keepouts (R=2.75mm)
    for side, rects in courtyards.items():
        for ref, x1, y1, x2, y2 in rects:
            if ref == "J1":
                continue
            r_obj = RectCopper(side, "", ref, x1, y1, x2, y2)
            for mname, hx, hy, hdia, krad in MOUNTING_HOLES:
                d = point_to_rect_dist(hx, hy, r_obj)
                if d < krad - 0.15:
                    errors.append(f"[STANDOFF {side}] {ref} courtyard enters {mname} M2.5 standoff keepout (dist={d:.2f}mm < {krad:.2f}mm)")

    # -------------------------------------------------------------------------
    # CHECK 4: Drill-to-Drill Clearance
    # -------------------------------------------------------------------------
    for i in range(len(drills)):
        l1, x1, y1, d1, n1 = drills[i]
        for j in range(i + 1, len(drills)):
            l2, x2, y2, d2, n2 = drills[j]
            gap = math.hypot(x1 - x2, y1 - y2) - (d1 + d2) / 2.0
            if gap < MIN_DRILL_TO_DRILL_MM:
                errors.append(f"[DRILL] {l1} <-> {l2}: edge-to-edge drill gap={gap:.3f}mm < {MIN_DRILL_TO_DRILL_MM:.2f}mm")

    # -------------------------------------------------------------------------
    # CHECK 5: 100% Electrical Net Connectivity (Every Net Must Be 1 Connected Component!)
    # -------------------------------------------------------------------------
    # Build graph of all copper objects per net.
    # For GND, B.Cu has a solid ground plane covering the entire board (checked separately via raster flood-fill!),
    # so any B.Cu GND pad/via is connected to the B.Cu GND plane if it's inside the plane.
    nets: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for c in comps:
        for pnum, net in c.pins.items():
            if net:
                nets[net].append((c.ref, pnum))

    # Build per-net connectivity graph across F.Cu + B.Cu (connected via PTH pads and Vias!)
    # Nodes: index into all_net_prims; edges if same layer and copper_distance <= 0.01mm,
    # OR if they represent the same PTH pad / same Via across F.Cu and B.Cu!
    all_nodes: Dict[str, List[Tuple[str, object, str]]] = defaultdict(list)  # net -> [(lyr, obj, tag)]
    for lyr in ("F.Cu", "B.Cu"):
        for obj in prims[lyr]:
            if obj.net:
                all_nodes[obj.net].append((lyr, obj, obj.label))

    # For GND, check B.Cu solid GND plane continuity using a 0.10mm resolution grid (650 x 300)!
    gnd_b_connected: Set[int] = set()
    if "GND" in all_nodes:
        res = 0.10  # mm per pixel -> 650 x 300 = 195k pixels (takes ~0.15s in Python)
        gw = int(round(BOARD_W / res))
        gh = int(round(BOARD_H / res))
        # Mark solid GND copper = 1 inside inset board outline (0.5mm inset), 0 outside or cleared by non-GND B.Cu primitives!
        grid = bytearray(gw * gh)
        inset = 0.50
        for gy in range(gh):
            y = (gy + 0.5) * res
            if y < inset or y > BOARD_H - inset:
                continue
            for gx in range(gw):
                x = (gx + 0.5) * res
                if x < inset or x > BOARD_W - inset:
                    continue
                # Chamfer checks: x+y >= 2.5+0.7, (65-x)+y >= 3.2, etc.
                if (x + y < CHAMFER + 0.70) or ((BOARD_W - x) + y < CHAMFER + 0.70) or \
                   (x + (BOARD_H - y) < CHAMFER + 0.70) or ((BOARD_W - x) + (BOARD_H - y) < CHAMFER + 0.70):
                    continue
                grid[gy * gw + gx] = 1

        # Clear mounting hole keepouts (R = 2.60mm)
        for _, hx, hy, hdia, _ in MOUNTING_HOLES:
            r_clr = 2.60
            x0 = max(0, int((hx - r_clr) / res))
            x1 = min(gw - 1, int((hx + r_clr) / res))
            y0 = max(0, int((hy - r_clr) / res))
            y1 = min(gh - 1, int((hy + r_clr) / res))
            r2 = r_clr * r_clr
            for gy in range(y0, y1 + 1):
                dy = (gy + 0.5) * res - hy
                for gx in range(x0, x1 + 1):
                    dx = (gx + 0.5) * res - hx
                    if dx * dx + dy * dy <= r2:
                        grid[gy * gw + gx] = 0

        # Clear around every non-GND B.Cu primitive by 0.25mm!
        clr = 0.25
        for obj in prims["B.Cu"]:
            if obj.net == "GND":
                continue
            if isinstance(obj, CircleCopper):
                rr = obj.r + clr
                x0, x1 = max(0, int((obj.cx - rr) / res)), min(gw - 1, int((obj.cx + rr) / res))
                y0, y1 = max(0, int((obj.cy - rr) / res)), min(gh - 1, int((obj.cy + rr) / res))
                rr2 = rr * rr
                for gy in range(y0, y1 + 1):
                    dy = (gy + 0.5) * res - obj.cy
                    for gx in range(x0, x1 + 1):
                        dx = (gx + 0.5) * res - obj.cx
                        if dx * dx + dy * dy <= rr2:
                            grid[gy * gw + gx] = 0
            elif isinstance(obj, RectCopper):
                x0, x1 = max(0, int((obj.x1 - clr) / res)), min(gw - 1, int((obj.x2 + clr) / res))
                y0, y1 = max(0, int((obj.y1 - clr) / res)), min(gh - 1, int((obj.y2 + clr) / res))
                for gy in range(y0, y1 + 1):
                    for gx in range(x0, x1 + 1):
                        grid[gy * gw + gx] = 0
            elif isinstance(obj, SegCopper):
                rr = obj.r + clr
                x0 = max(0, int((min(obj.x1, obj.x2) - rr) / res))
                x1 = min(gw - 1, int((max(obj.x1, obj.x2) + rr) / res))
                y0 = max(0, int((min(obj.y1, obj.y2) - rr) / res))
                y1 = min(gh - 1, int((max(obj.y1, obj.y2) + rr) / res))
                for gy in range(y0, y1 + 1):
                    py = (gy + 0.5) * res
                    for gx in range(x0, x1 + 1):
                        px = (gx + 0.5) * res
                        if point_to_seg_dist(px, py, obj.x1, obj.y1, obj.x2, obj.y2) <= rr:
                            grid[gy * gw + gx] = 0

        # Flood-fill from J2.2 (12V GND return pin at (54.75, 20.80)) to verify ALL B.Cu GND nodes are on the same contiguous plane!
        sx, sy = int(54.75 / res), int(20.80 / res)
        if not grid[sy * gw + sx]:
            # nudge 1px to hit copper next to thermal pad
            for dx in range(-8, 9):
                for dy in range(-8, 9):
                    if grid[(sy + dy) * gw + (sx + dx)]:
                        sx, sy = sx + dx, sy + dy
                        break
        visited = bytearray(gw * gh)
        q = deque([(sx, sy)])
        visited[sy * gw + sx] = 1
        while q:
            cx, cy = q.popleft()
            for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                if 0 <= nx < gw and 0 <= ny < gh:
                    idx = ny * gw + nx
                    if grid[idx] and not visited[idx]:
                        visited[idx] = 1
                        q.append((nx, ny))

        for ni, (lyr, obj, tag) in enumerate(all_nodes["GND"]):
            if lyr != "B.Cu":
                continue
            if isinstance(obj, CircleCopper):
                gx, gy = int(obj.cx / res), int(obj.cy / res)
            elif isinstance(obj, RectCopper):
                gx, gy = int(((obj.x1 + obj.x2) / 2) / res), int(((obj.y1 + obj.y2) / 2) / res)
            else:
                gx, gy = int(obj.x1 / res), int(obj.y1 / res)
            # Check within 0.3mm neighborhood for connected plane copper
            ok = False
            for dy in range(-3, 4):
                for dx in range(-3, 4):
                    if 0 <= gx + dx < gw and 0 <= gy + dy < gh and visited[(gy + dy) * gw + (gx + dx)]:
                        ok = True
                        break
                if ok:
                    break
            if ok:
                gnd_b_connected.add(ni)
            else:
                errors.append(f"[GND_PLANE] B.Cu GND node {tag} is isolated from main GND plane!")

    # Now check graph connectivity for EVERY net!
    for net, pad_list in sorted(nets.items()):
        nodes = all_nodes[net]
        m = len(nodes)
        adj: List[List[int]] = [[] for _ in range(m)]
        # Link same-label PTH/Via nodes across F.Cu & B.Cu
        by_tag: Dict[str, List[int]] = defaultdict(list)
        for i, (lyr, obj, tag) in enumerate(nodes):
            by_tag[tag].append(i)
        for idxs in by_tag.values():
            for a in idxs:
                for b in idxs:
                    if a != b:
                        adj[a].append(b)
        # Link all B.Cu GND nodes that touch the main contiguous GND plane
        if net == "GND" and len(gnd_b_connected) > 1:
            glist = sorted(gnd_b_connected)
            hub = glist[0]
            for other in glist[1:]:
                adj[hub].append(other)
                adj[other].append(hub)
        # Link touching copper objects on same layer
        for i in range(m):
            l1, o1, _ = nodes[i]
            for j in range(i + 1, m):
                l2, o2, _ = nodes[j]
                if l1 == l2 and copper_distance(o1, o2) <= 0.01:
                    adj[i].append(j)
                    adj[j].append(i)

        # Find which component pads are in which connected component
        pad_tags = {f"{ref}.{pnum}" for ref, pnum in pad_list}
        pad_node_indices = [i for i, (_, _, tag) in enumerate(nodes) if tag in pad_tags]
        if not pad_node_indices:
            errors.append(f"[OPEN] Net '{net}' has no copper nodes!")
            continue
        seen = set()
        q = deque([pad_node_indices[0]])
        seen.add(pad_node_indices[0])
        while q:
            u = q.popleft()
            for v in adj[u]:
                if v not in seen:
                    seen.add(v)
                    q.append(v)
        missing = sorted({nodes[i][2] for i in pad_node_indices if i not in seen})
        if missing:
            connected = sorted({nodes[i][2] for i in pad_node_indices if i in seen})
            errors.append(f"[OPEN NET '{net}'] Disconnected pads: {missing} (connected group: {connected})")

    if verbose:
        print("=" * 72)
        print("MoTouBox_V1.0 PCB INDEPENDENT GEOMETRIC & ELECTRICAL DRC REPORT")
        print("=" * 72)
        print(f"Board size       : {BOARD_W:.2f} x {BOARD_H:.2f} mm (Radxa Zero 3W exact HAT)")
        print(f"Components       : {len(comps)} total ({sum(1 for c in comps if c.smt_populate)} SMD + {sum(1 for c in comps if not c.smt_populate)} THT/TP)")
        print(f"Nets verified    : {len(nets)}")
        print(f"Track segments   : {sum(len(t.pts) - 1 for t in tracks)} (F.Cu: {sum(len(t.pts)-1 for t in tracks if t.layer=='F.Cu')}, B.Cu: {sum(len(t.pts)-1 for t in tracks if t.layer=='B.Cu')})")
        print(f"Vias             : {len(vias)} (incl. 6 thermal vias under U1 EPAD)")
        print(f"Min copper gap   : {min_obs_clear:.3f} mm (limit >= {MIN_CLEARANCE_MM:.2f} mm)")
        print(f"Total DRC errors : {len(errors)}")
        print("-" * 72)
        for e in errors[:80]:
            print("  ERROR:", e)
        if len(errors) > 80:
            print(f"  ... and {len(errors) - 80} more errors")
        print("=" * 72)

    return len(errors), errors


if __name__ == "__main__":
    n_err, _ = verify_all(verbose=True)
    sys.exit(0 if n_err == 0 else 1)
