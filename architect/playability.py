"""Functional playability checks for a compiled scene (scene.CompileResult): can a player walk in, reach every floor
and room, use every multiblock, and is the interior lit? Pure Python, deterministic, no Minecraft, no LLM.

check_scene(res) builds one world block map from every emitted ghost, then:

1. Reachability: a BFS over 1x2 player positions. A cell (x, y, z) is walkable when it and the cell above are
   passable (air, doors, signs, torches, carpets, plates, ladders, buttons, banners, ...) and the block under it is
   standable (any other block, or the terrain at or below the scene ground). Moves: 4-way at the same height; up 1
   when either support is a stair / slab / carpet / path (or a block on a slab-height block); drops of 1 or 2;
   climbing ladders / vines / scaffolding; jumping between elevator blocks in one column. Seeds: the doorways of
   every structure (a doorway without a 1x2 opening, or walled off outside, is reported) plus the open ground around
   the scene. Then every structure's floor[i] and pad[i] must hold a reached cell, and every multiblock must have a
   reached cell within 2 blocks of its side.
2. Lighting: reached-or-not walkable cells under a structure's roof (its `interior`) with no light source within
   Manhattan distance 7 are dark (mob-spawn risk) when they are > 15% (and >= 6) of that interior.
3. Ground floor: < 25% of the ground floor walkable (clutter) or most of it under 2-block headroom.

Score: 100 minus 20 per blocked door / missing entrance / unreachable floor or pad, 15 per walled-in multiblock,
10 per dark interior or choked floor, clamped 0..100. `anchor` nodes (existing campus blocks) emit nothing: they
are not validated, and their solid faces (top / roof_deck / floor) count as ground to stand on.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

import palettes

AIR = palettes.AIR
BIG = 250_000  # same cap as scene.BIG: bigger boxes are bounds only
PASS_SUB = ("_door", "_sign", "torch", "carpet", "pressure_plate", "ladder", "_button", "_banner", "rail", "lever",
            "vine", "scaffolding", "short_grass", "tall_grass", "fern", "_sapling", "tripwire", "redstone_wire",
            "cobweb", "water", "flower", "tulip", "dandelion", "poppy", "orchid", "allium", "bluet", "daisy",
            "cornflower", "lily_of_the_valley", "dead_bush", "glow_lichen", "sculk_vein", "snow")
PASS_EXACT = frozenset({"minecraft:light", "minecraft:structure_void", "minecraft:barrier_air"})
NOT_PASS_SUB = ("trapdoor", "flower_pot", "snow_block", "door_frame", "sign_post_block", "sandstone")
STEP_SUB = ("_stairs", "_slab", "carpet", "dirt_path", "daylight_detector", "_trapdoor", "scaffolding", "snow")
CLIMB_SUB = ("ladder", "vine", "scaffolding")
LIGHT_SUB = ("lantern", "torch", "glowstone", "shroomlight", "sea_lantern", "luminax", "redstone_lamp", "end_rod",
             "copper_bulb", "campfire", "magma_block", "beacon", "froglight", "lamp", "glow_block", "lightblock")
LIGHT_NS = ("simplylight:", "additional_lights:", "mcwlights:", "luminax:")
LIGHT_EXACT = frozenset({"minecraft:light", "minecraft:glowstone", "minecraft:crying_obsidian"})
LIGHT_R = 14  # MC 1.21 mob-spawn threshold (block light 0): only flag truly pitch-black interiors
DARK_FRAC, DARK_MIN = 0.15, 6
CHOKE_FRAC = 0.25
PENALTY = {"door": 20, "entrance": 20, "floor": 20, "pad": 20, "multiblock": 15, "dark": 5, "choked": 10,
           "headroom": 10}
H4 = ((1, 0), (-1, 0), (0, 1), (0, -1))
SIDE_N = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}


# ------------------------------------------------------------------------------------------ block classes

_CLASS: dict[str, tuple] = {}


def _classify(state: str) -> tuple:
    """-> (passable, step, climb, elevator, light) for a block state string (cached per state string)."""
    hit = _CLASS.get(state)
    if hit is not None:
        return hit
    try:
        b = palettes.base_id(state)
    except palettes.PaletteError:
        b = str(state)
    path = b.partition(":")[2] or b
    passable = b in AIR or b in PASS_EXACT or (
        any(s in path for s in PASS_SUB) and not any(s in path for s in NOT_PASS_SUB))
    step = any(s in path for s in STEP_SUB)
    climb = any(s in path for s in CLIMB_SUB)
    elev = "elevator" in b
    light = (b in LIGHT_EXACT or any(b.startswith(n) for n in LIGHT_NS)
             or any(s in path for s in LIGHT_SUB)) and "unlit" not in path and "lit=false" not in str(state)
    out = (passable, step, climb, elev and not passable, light)
    _CLASS[state] = out
    return out


_AIR: dict[str, bool] = {}


def _air(state: str) -> bool:
    hit = _AIR.get(state)
    if hit is None:
        try:
            hit = palettes.base_id(state) in AIR
        except palettes.PaletteError:
            hit = False
        _AIR[state] = hit
    return hit


def _cells_of(ghost: dict) -> tuple[dict, list]:
    """World cells {(x, y, z): state} of one ghost spec (boxes then blocks, air carves) + oversized box bounds."""
    pal = ghost.get("palette") or {}
    ox, oy, oz = ghost.get("origin") or (0, 0, 0)
    cells: dict = {}
    big = []

    def st(k):
        s = pal.get(k, k)
        return s if isinstance(s, str) else str(s)

    for b in ghost.get("boxes") or []:
        try:
            x1, x2 = sorted((int(b[0]), int(b[3])))
            y1, y2 = sorted((int(b[1]), int(b[4])))
            z1, z2 = sorted((int(b[2]), int(b[5])))
        except (IndexError, TypeError, ValueError):
            continue
        s = st(b[6])
        air = _air(s)
        mode = b[7] if len(b) > 7 else "fill"
        if (x2 - x1 + 1) * (y2 - y1 + 1) * (z2 - z1 + 1) > BIG:
            if not air:
                big.append(((x1 + ox, y1 + oy, z1 + oz), (x2 + ox, y2 + oy, z2 + oz)))
            continue
        for x in range(x1, x2 + 1):
            for y in range(y1, y2 + 1):
                for z in range(z1, z2 + 1):
                    on = (x in (x1, x2), y in (y1, y2), z in (z1, z2))
                    if (mode == "hollow" and not any(on)) or (mode == "walls" and not (on[0] or on[2])) \
                            or (mode == "frame" and sum(on) < 2):
                        continue
                    p = (x + ox, y + oy, z + oz)
                    if air:
                        cells.pop(p, None)
                    else:
                        cells[p] = s
    for b in ghost.get("blocks") or []:
        try:
            p = (int(b[0]) + ox, int(b[1]) + oy, int(b[2]) + oz)
        except (IndexError, TypeError, ValueError):
            continue
        s = st(b[3])
        if _air(s):
            cells.pop(p, None)
        else:
            cells[p] = s
    return cells, big


# ------------------------------------------------------------------------------------------ report

@dataclass
class PlayabilityReport:
    score: int = 100
    warnings: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.warnings

    def summary(self, limit: int = 4) -> str:
        """One line: 'playability: 80/100 (a; b; +2 more)'."""
        head = f"playability: {self.score}/100"
        if not self.warnings:
            return head + " (all floors, pads and multiblocks reachable; interiors lit)"
        shown = "; ".join(self.warnings[:limit])
        more = f"; +{len(self.warnings) - limit} more" if len(self.warnings) > limit else ""
        return f"{head} ({shown}{more})"

    def to_dict(self) -> dict:
        return {"score": self.score, "warnings": list(self.warnings), "metrics": dict(self.metrics)}


class _World:
    """Block map + terrain + player-movement rules."""

    def __init__(self, blocks: dict, ground_y: int, solid_cells: set, big: list, lo, hi):
        self.b = blocks
        self.gy = ground_y
        self.cells = solid_cells  # anchor faces (existing campus decks), standable
        self.solid = big  # [(lo, hi)]: boxes too big to expand, standable
        self.lo, self.hi = lo, hi
        self._walk: dict = {}
        self.elev_cols: dict = {}
        for (x, y, z), s in blocks.items():
            if _classify(s)[3]:
                self.elev_cols.setdefault((x, z), []).append(y)
        for v in self.elev_cols.values():
            v.sort()

    def cls(self, p):
        s = self.b.get(p)
        return None if s is None else _classify(s)

    def in_solid_box(self, p) -> bool:
        if not self.solid:
            return p in self.cells
        return p in self.cells or any(a[0] <= p[0] <= b[0] and a[1] <= p[1] <= b[1] and a[2] <= p[2] <= b[2]
                                      for a, b in self.solid)

    def passable(self, p) -> bool:
        c = self.cls(p)
        if c is not None:
            return c[0]
        return p[1] > self.gy and not self.in_solid_box(p)

    def standable(self, p) -> bool:
        c = self.cls(p)
        if c is not None:
            return not c[0] or c[2]  # solid, or a scaffolding/ladder top
        return p[1] <= self.gy or self.in_solid_box(p)

    def step(self, p) -> bool:
        c = self.cls(p)
        return bool(c and c[1])

    def climb(self, p) -> bool:
        c = self.cls(p)
        return bool(c and c[2])

    def inside(self, p) -> bool:
        return self.lo[0] <= p[0] <= self.hi[0] and self.lo[1] <= p[1] <= self.hi[1] and self.lo[2] <= p[2] <= self.hi[2]

    def walkable(self, p) -> bool:
        hit = self._walk.get(p)
        if hit is None:
            x, y, z = p
            hit = self.passable(p) and self.passable((x, y + 1, z)) and (
                self.standable((x, y - 1, z)) or self.climb(p))
            self._walk[p] = hit
        return hit

    def moves(self, p):
        x, y, z = p
        here_step = self.step((x, y - 1, z)) or self.climb(p)
        for dx, dz in H4:
            nx, nz = x + dx, z + dz
            q = (nx, y, nz)
            if self.walkable(q):
                yield q
                continue
            up = (nx, y + 1, nz)
            if (here_step or self.step(q)) and self.walkable(up):
                yield up  # stair / slab climb (q under up is its support)
                continue
            if self.passable(q) and self.passable((nx, y + 1, nz)):  # walk off the edge, fall 1 or 2
                for d in (1, 2):
                    dn = (nx, y - d, nz)
                    if self.walkable(dn):
                        yield dn
                        break
                    if not self.passable(dn):
                        break
        if self.climb(p) or self.climb((x, y + 1, z)):  # ladder / vine / scaffolding
            for q in ((x, y + 1, z), (x, y - 1, z)):
                if self.walkable(q) or (self.passable(q) and self.passable((q[0], q[1] + 1, q[2]))
                                        and (self.climb(q) or self.climb((q[0], q[1] + 1, q[2])))):
                    yield q
        col = self.elev_cols.get((x, z))
        if col and (y - 1) in col:  # elevator: jump / sneak to the next elevator block in this column
            i = col.index(y - 1)
            for j in (i - 1, i + 1):
                if 0 <= j < len(col):
                    q = (x, col[j] + 1, z)
                    if self.walkable(q):
                        yield q


def _box_cells(a: dict):
    lo, hi = a["min"], a["max"]
    for x in range(lo[0], hi[0] + 1):
        for y in range(lo[1], hi[1] + 1):
            for z in range(lo[2], hi[2] + 1):
                yield (x, y, z)


def _norm_side(name: str) -> str:
    return name.partition(":")[2].partition("[")[0]


def check_scene(res) -> PlayabilityReport:
    """Playability of a scene.CompileResult (see the module doc). Never raises on odd input: problems it cannot
    judge are skipped, so a compile never fails because of this check."""
    t0 = time.perf_counter()
    rep = PlayabilityReport()
    ghosts = list(getattr(res, "ghosts", None) or [])
    ground_y = getattr(res, "ground_y", None)
    if ground_y is None:
        ground_y = (getattr(res, "origin", None) or [0, 0, 0])[1]
    blocks: dict = {}
    faces: list = []
    solid: list = []
    owner: dict = {}
    for g in ghosts:
        if not g.get("emit", True):  # anchor proxy: its faces are solid ground to stand on
            for k in ("top", "roof_deck", "floor"):
                a = (g.get("anchors") or {}).get(k)
                if a:
                    faces.append((tuple(a["min"]), tuple(a["max"])))
            continue
        cells, big = _cells_of(g)
        blocks.update(cells)
        solid.extend(big)
        owner[g["id"]] = cells
    structs = [g for g in ghosts if g.get("emit", True) and g.get("kind") == "structure"]
    mbs = [g for g in ghosts if g.get("emit", True) and g.get("kind") == "multiblock"]
    pts = list(blocks) + [p for bb in solid for p in bb]  # bounds: emitted blocks only, not anchor faces
    if not pts:
        rep.metrics = {"blocks": 0, "ms": round((time.perf_counter() - t0) * 1000, 1)}
        return rep
    lo = [min(p[i] for p in pts) - 4 for i in range(3)]
    hi = [max(p[i] for p in pts) + 4 for i in range(3)]
    lo[1] = max(lo[1], ground_y - 2)
    face_cells = set()  # anchor faces, clipped to the emitted blocks' neighbourhood (a campus can be huge)
    for a, b in faces:
        x0, x1 = max(a[0], lo[0]), min(b[0], hi[0])
        y0, y1 = max(a[1], lo[1]), min(b[1], hi[1])
        z0, z1 = max(a[2], lo[2]), min(b[2], hi[2])
        face_cells.update((x, y, z) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1) for z in range(z0, z1 + 1))
    W = _World(blocks, ground_y, face_cells, solid, lo, hi)

    # ---- seeds: doorways + open ground at the edge of the site
    seeds: list = []
    penalties: list[str] = []
    for g in structs:
        doors = {k: a for k, a in (g.get("anchors") or {}).items() if k.startswith("door:")}
        if not doors:
            rep.warnings.append(f"{g['id']} has no exterior entrance")
            penalties.append("entrance")
            continue
        for k, a in sorted(doors.items()):
            ny = a["min"][1]
            open_cells = [p for p in _box_cells(a) if p[1] == ny and W.walkable(p)]
            dx, dz = SIDE_N.get(_norm_side(k), (0, 0))
            outside = []
            for (x, y, z) in open_cells:
                if dx > 0 and x != a["max"][0] or dx < 0 and x != a["min"][0] \
                        or dz > 0 and z != a["max"][2] or dz < 0 and z != a["min"][2]:
                    continue
                q = (x + dx, y, z + dz)
                for c in (q, (q[0], y - 1, q[2]), (q[0], y + 1, q[2])):
                    if W.walkable(c):
                        outside.append(c)
                        break
            if not open_cells or not outside:
                rep.warnings.append(f"{g['id']} {k} is blocked")
                penalties.append("door")
            seeds.extend(open_cells)
            seeds.extend(outside)
    # site edge: walkable ground ring just outside every block (the player arrives from out there)
    y_edge = ground_y + 1
    for x in range(lo[0], hi[0] + 1):
        for z in (lo[2], hi[2]):
            if W.walkable((x, y_edge, z)):
                seeds.append((x, y_edge, z))
    for z in range(lo[2], hi[2] + 1):
        for x in (lo[0], hi[0]):
            if W.walkable((x, y_edge, z)):
                seeds.append((x, y_edge, z))
    for (x, y, z) in sorted(face_cells):  # anchor decks are part of the site (campus floors the player is already on)
        if W.walkable((x, y + 1, z)):
            seeds.append((x, y + 1, z))

    # ---- BFS
    seen = set()
    todo = deque()
    for s in seeds:
        if s not in seen and W.inside(s):
            seen.add(s)
            todo.append(s)
    cap = 400_000
    while todo and len(seen) < cap:
        p = todo.popleft()
        for q in W.moves(p):
            if q not in seen and W.inside(q):
                seen.add(q)
                todo.append(q)

    # ---- lights (spatial hash, bucket = LIGHT_R + 1)
    B = LIGHT_R + 1
    lights: dict = {}
    nlights = 0
    for p, s in blocks.items():
        if _classify(s)[4]:
            lights.setdefault((p[0] // B, p[1] // B, p[2] // B), []).append(p)
            nlights += 1

    def lit(p) -> bool:
        bx, by, bz = p[0] // B, p[1] // B, p[2] // B
        for i in (-1, 0, 1):
            for j in (-1, 0, 1):
                for k in (-1, 0, 1):
                    for q in lights.get((bx + i, by + j, bz + k), ()):
                        if abs(q[0] - p[0]) + abs(q[1] - p[1]) + abs(q[2] - p[2]) <= LIGHT_R:
                            return True
        return False

    # ---- per structure
    per: dict = {}
    for g in structs:
        nid = g["id"]
        A = g.get("anchors") or {}
        own = owner.get(nid, {})
        cols: dict = {}
        for (x, y, z) in own:
            cols[(x, z)] = max(cols.get((x, z), y), y)
        m: dict = {}
        for k in sorted((k for k in A if k.startswith("floor[")), key=lambda s: int(s[6:-1]) if s[6:-1].isdigit() else 0):
            a = A[k]
            fy = a["min"][1]
            cand = [(x, y, z) for x in range(a["min"][0], a["max"][0] + 1) for z in range(a["min"][2], a["max"][2] + 1)
                    for y in (fy + 1, fy + 2)]
            walk = [c for c in cand if W.walkable(c)]
            got = sum(1 for c in walk if c in seen)
            m[k] = {"walkable": len(walk), "reached": got}
            if not got:
                rep.warnings.append(f"{nid} {k} unreachable (no stairs, ladder, or elevator from ground)")
                penalties.append("floor")
        for k in sorted((k for k in A if k.startswith("pad[")), key=lambda s: int(s[4:-1]) if s[4:-1].isdigit() else 0):
            a = A[k]
            fy = a["min"][1]
            cand = [(x, y, z) for x in range(a["min"][0], a["max"][0] + 1) for z in range(a["min"][2], a["max"][2] + 1)
                    for y in (fy + 1, fy + 2)]
            got = sum(1 for c in cand if c in seen)
            m[k] = {"reached": got}
            if not got:
                lab = a.get("label") or "room"
                rep.warnings.append(f"{nid} {k} ({lab}) unreachable")
                penalties.append("pad")
        # interior: walkable cells under this structure's own roof
        ia = A.get("interior")
        if ia:
            x0, y0, z0 = ia["min"]
            x1, y1, z1 = ia["max"]
            floor_cells = []
            for x in range(x0, x1 + 1):
                for z in range(z0, z1 + 1):
                    top = cols.get((x, z))
                    if top is None:
                        continue
                    for y in range(y0, y1 + 1):
                        if y < top and W.walkable((x, y, z)):
                            floor_cells.append((x, y, z))
            dark = [c for c in floor_cells if not lit(c)]
            m["interior_walkable"] = len(floor_cells)
            m["dark"] = len(dark)
            if len(dark) >= DARK_MIN and len(dark) > DARK_FRAC * len(floor_cells):
                rep.warnings.append(f"{nid}: {len(dark)} dark interior floor tiles (mob-spawn risk; add lighting)")
                penalties.append("dark")
        # ground floor: walkable share + headroom
        f0 = A.get("floor[0]")
        if f0:
            fy = f0["min"][1]
            n = walk = low = 0
            for x in range(f0["min"][0], f0["max"][0] + 1):
                for z in range(f0["min"][2], f0["max"][2] + 1):
                    top = cols.get((x, z))
                    if top is None or top <= fy + 2:
                        continue
                    n += 1
                    feet = next((y for y in (fy + 1, fy + 2) if W.walkable((x, y, z))), None)
                    if feet is not None:
                        walk += 1
                    elif W.passable((x, fy + 1, z)) and W.standable((x, fy, z)) and not W.passable((x, fy + 2, z)):
                        low += 1
            m["ground_tiles"], m["ground_walkable"], m["low_headroom"] = n, walk, low
            if n >= 4 and walk < CHOKE_FRAC * n:
                if low > walk:
                    rep.warnings.append(f"{nid}: ground floor headroom under 2 blocks on {low}/{n} tiles")
                    penalties.append("headroom")
                else:
                    rep.warnings.append(f"{nid}: ground floor only {round(100 * walk / n)}% walkable "
                                        f"(interior choked by clutter)")
                    penalties.append("choked")
        per[nid] = m

    # ---- multiblocks: a reached cell within 2 blocks of the side, with a clear line to it
    for g in mbs:
        b = g["bounds"]
        (x0, y0, z0), (x1, _, z1) = b["min"], b["max"]
        ok = False
        for x in range(x0 - 2, x1 + 3):
            for z in range(z0 - 2, z1 + 3):
                if x0 <= x <= x1 and z0 <= z <= z1:
                    continue
                for y in range(y0 - 1, y0 + 3):
                    p = (x, y, z)
                    if p not in seen:
                        continue
                    cx, cz = min(max(x, x0), x1), min(max(z, z0), z1)
                    sx, sz = (cx > x) - (cx < x), (cz > z) - (cz < z)
                    if max(abs(cx - x), abs(cz - z)) <= 1 or W.passable((x + sx, y + 1, z + sz)) \
                            or W.passable((x + sx, y, z + sz)):
                        ok = True
                        break
                if ok:
                    break
            if ok:
                break
        per.setdefault(g["id"], {})["access"] = ok
        if not ok:
            rep.warnings.append(f"{g['id']} multiblock has no walkable access")
            penalties.append("multiblock")

    rep.score = max(0, min(100, 100 - sum(PENALTY[k] for k in penalties)))
    rep.metrics = {"blocks": len(blocks), "reachable_cells": len(seen), "lights": nlights,
                   "structures": len(structs), "multiblocks": len(mbs), "nodes": per,
                   "ms": round((time.perf_counter() - t0) * 1000, 1)}
    return rep
