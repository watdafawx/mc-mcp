"""Material discipline check (Track Q2): is a build calm and readable, or a pile of mismatched blocks?

Pure Python, deterministic, zero LLM tokens. Feed it ghost dicts ({blocks, boxes, palette, origin}) or raw
[x, y, z, state] lists; it returns a CohesionReport with a 0..100 score, actionable warnings and the raw metrics.

What it measures (structural blocks only: air, glass, lights, foliage and functional blocks are ignored):
- material families: deepslate_bricks / cracked_deepslate_bricks / deepslate_brick_stairs -> "deepslate_brick",
  cut_copper / exposed_cut_copper / cut_copper_stairs -> "copper". Variants of one ramp (palette.RAMPS, e.g. stone
  bricks -> cracked/mossy/stone) count as ONE family, so subtle weathering is never punished.
- 60/30/10 share: top-1/2/3 family %, number of distinct families.
- facade noise: among exposed surface blocks (>= 1 empty horizontal neighbour), the fraction of adjacent surface pairs
  (x/z/y neighbours) that belong to DIFFERENT families. Calm architecture (big wall panels + crisp frames) lands at
  ~0.15..0.42; checkerboards and "everything layered together" builds go above 0.55.
- monochrome: top-1 family > 92% is a flat single-block shoebox.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

AIR = "minecraft:air"

# thresholds (tuned on massing.structure output across the kits, see test_cohesion.py)
CALM_MAX = 0.42        # <= this transition rate is calm
NOISY_MIN = 0.55       # >= this is checkerboard noise
MONO_MIN = 0.92        # top-1 family above this = monochrome box
SMALL_BUILD = 3000     # structural blocks: below this, more than MAX_FAMILIES_SMALL families is too many
MAX_FAMILIES_SMALL = 6
MAX_FAMILIES = 8
MINOR_PCT = 3.0        # families below this share are trim details, not competing materials
DOMINANT_MIN = 30.0    # top-1 below this = no primary wall material
TOP3_MIN = 70.0        # top-3 families should cover at least this much
MAX_CELLS = 3_000_000  # box cells expanded per call; a bigger build is skipped (score stays neutral)

# blocks that are not wall material: ignored for every metric (matched on whole name tokens, so light_gray_concrete
# is a wall but light, sea_lantern and luminax blocks are not)
_IGNORE_TOKENS = frozenset((
    "air glass pane lantern torch campfire candle leaves vine vines carpet grass fern flower flowers azalea sapling bush "
    "rose tulip dandelion kelp lily water lava fire lever button door trapdoor ladder rail rails chest barrel furnace "
    "smoker bed sign banner painting lectern bookshelf redstone repeater comparator observer hopper dropper dispenser "
    "piston daylight detector lightning rod bars chain chains fence gate plate scaffolding cobweb shroomlight glowstone "
    "luminax lamp end conduit beacon spawner shaft cogwheel gearbox belt pipe tank motor controller cable funnel chute "
    "terminal monitor valve pump engine skull head pot cauldron anvil enchanting table stonecutter grindstone loom smithing cartography girder counter composter jukebox "
    "brewing bell lodestone").split())
_IGNORE_NS = ("luminax", "connectedglass")
_STRIP_PROPS = re.compile(r"\[.*$")
# modifiers that change shade/finish but not the material
_PREFIX = ("waxed_", "exposed_", "weathered_", "oxidized_", "cracked_", "mossy_", "chiseled_", "polished_", "smooth_",
           "cobbled_", "cut_", "infested_", "stripped_", "large_")
_SUFFIX = ("_stairs", "_slab", "_wall", "_pillar", "_block", "_vertical_slab", "_corner", "_layer")

_ALIAS: dict | None = None


def _norm(state: str) -> str:
    """minecraft:cracked_deepslate_brick_stairs[facing=north] -> deepslate_brick; keeps the namespace out of the key."""
    base = _STRIP_PROPS.sub("", state)
    if ":" in base:
        ns, name = base.split(":", 1)
    else:
        ns, name = "minecraft", base
    name = name.rsplit("/", 1)[-1]  # chisel:ornate/purpur -> purpur
    changed = True
    while changed:
        changed = False
        for p in _PREFIX:
            if name.startswith(p) and len(name) > len(p):
                name = name[len(p):]
                changed = True
        for s in _SUFFIX:
            if name.endswith(s) and len(name) > len(s):
                name = name[: -len(s)]
                changed = True
    if name.endswith("bricks") or name.endswith("tiles"):
        name = name[:-1]
    if name.endswith("planks"):
        name = name[: -len("_planks")] + "_wood" if name != "planks" else name
    return name


def _alias() -> dict:
    """Ramp members that are not a base of their own fold into the base's family (stone_bricks ~ mossy ~ stone)."""
    global _ALIAS
    if _ALIAS is None:
        _ALIAS = {}
        try:
            import palette
            bases = set(palette.RAMPS)
            for base, members in palette.RAMPS.items():
                fam = _norm(base)
                for m, _ in members:
                    if m != base and m not in bases:
                        _ALIAS.setdefault(_norm(m), fam)
        except Exception:  # palette is optional here; plain name normalisation still works
            pass
    return _ALIAS


def family(state: str) -> str | None:
    """Material family of a block state, or None when it is not a wall material (air, glass, lights, foliage...)."""
    if not state or not isinstance(state, str):
        return None
    low = state.lower()
    base = _STRIP_PROPS.sub("", low)
    ns, _, name = base.rpartition(":")
    if (ns in _IGNORE_NS or name == "light" or name == AIR.split(":")[1]
            or ns == "ae2" and not name.startswith(("sky_stone", "smooth_sky", "sky_"))
            or any(t in _IGNORE_TOKENS for t in re.split(r"[_/]", name))):
        return None
    f = _norm(low)
    return _alias().get(f, f) or None


# ---------------------------------------------------------------------------------------------------- extraction

def _box_cells(b):
    x1, y1, z1, x2, y2, z2 = (int(v) for v in b[:6])
    mode = b[7] if len(b) > 7 else "fill"
    ax, bx = sorted((x1, x2)); ay, by = sorted((y1, y2)); az, bz = sorted((z1, z2))
    for x in range(ax, bx + 1):
        ex = x == ax or x == bx
        for y in range(ay, by + 1):
            ey = y == ay or y == by
            for z in range(az, bz + 1):
                ez = z == az or z == bz
                e = ex + ey + ez
                if mode == "hollow" and e < 1 or mode == "walls" and not (ex or ez) or mode == "frame" and e < 2:
                    continue
                yield x, y, z


def _ghost_cells(g: dict, world: dict) -> None:
    ox, oy, oz = (list(g.get("origin") or [0, 0, 0]) + [0, 0, 0])[:3]
    pal = g.get("palette") if isinstance(g.get("palette"), dict) else {}

    def st(key):
        return pal.get(key, key) if isinstance(key, str) else ""

    total = 0
    for b in g.get("boxes") or []:
        if not isinstance(b, (list, tuple)) or len(b) < 7:
            continue
        try:
            vol = 1
            for k in range(3):
                vol *= abs(int(b[k + 3]) - int(b[k])) + 1
            total += vol
            if total > MAX_CELLS:
                break
            s = st(b[6])
            for x, y, z in _box_cells(b):
                world[(x + ox, y + oy, z + oz)] = s
        except (TypeError, ValueError):
            continue
    for e in g.get("blocks") or []:
        if isinstance(e, (list, tuple)) and len(e) > 3:
            try:
                world[(int(e[0]) + ox, int(e[1]) + oy, int(e[2]) + oz)] = st(e[3])
            except (TypeError, ValueError):
                continue


def _is_block(e) -> bool:
    return isinstance(e, (list, tuple)) and len(e) > 3 and not isinstance(e[0], (list, tuple, dict))


def collect(ghosts, world: dict | None = None) -> dict:
    """{(x, y, z): state} for ghost dicts, a single ghost dict, raw [x, y, z, state] lists, or lists of those.
    Later entries win."""
    world = {} if world is None else world
    if isinstance(ghosts, dict):
        _ghost_cells(ghosts, world)
        return world
    for e in ghosts or []:
        if isinstance(e, dict):
            _ghost_cells(e, world)
        elif _is_block(e):
            try:
                world[(int(e[0]), int(e[1]), int(e[2]))] = e[3]
            except (TypeError, ValueError):
                continue
        elif isinstance(e, (list, tuple)):
            collect(e, world)
    return world


# ---------------------------------------------------------------------------------------------------- report

@dataclass
class CohesionReport:
    score: int = 100
    warnings: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    def summary(self) -> str:
        m = self.metrics
        if not m.get("structural"):
            return f"cohesion {self.score}/100: no structural blocks"
        shares = "/".join(f"{m.get(k, 0):.0f}" for k in ("top1_pct", "top2_pct", "top3_pct"))
        head = (f"cohesion {self.score}/100: {m['families']} families, top3 {shares}%, "
                f"facade noise {m['transition_rate']:.2f} ({m['surface_pairs']} pairs)")
        return head + ("; " + "; ".join(self.warnings) if self.warnings else "; calm")

    def to_dict(self) -> dict:
        return {"score": self.score, "warnings": list(self.warnings), "metrics": dict(self.metrics),
                "summary": self.summary()}


def analyze_cohesion(ghosts) -> CohesionReport:
    world = collect(ghosts)
    fam_of: dict = {}
    cells: dict = {}  # structural cells -> family
    for c, s in world.items():
        f = fam_of.get(s)
        if f is None and s not in fam_of:
            f = fam_of[s] = family(s)
        if f:
            cells[c] = f
    n = len(cells)
    rep = CohesionReport()
    if not n:
        rep.metrics = {"structural": 0}
        rep.score = 100
        rep.warnings.append("no structural blocks to analyse")
        return rep

    counts: dict = {}
    for f in cells.values():
        counts[f] = counts.get(f, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    pct = [100.0 * c / n for _, c in ranked]
    top = [sum(pct[:k]) for k in (1, 2, 3)]

    # exterior surface: structural block with >= 1 empty horizontal neighbour (nothing there at all)
    hz = ((1, 0, 0), (-1, 0, 0), (0, 0, 1), (0, 0, -1))
    surf = {c: f for c, f in cells.items() if any((c[0] + a, c[1], c[2] + b) not in world for a, _, b in hz)}
    pairs = diff = 0
    for (x, y, z), f in surf.items():
        for dx, dy, dz in ((1, 0, 0), (0, 1, 0), (0, 0, 1)):  # each unordered pair once
            g = surf.get((x + dx, y + dy, z + dz))
            if g is not None:
                pairs += 1
                diff += g != f
    rate = diff / pairs if pairs else 0.0

    rep.metrics = {
        "structural": n, "families": len(counts), "top1_pct": round(top[0], 1), "top2_pct": round(top[1], 1),
        "top3_pct": round(top[2], 1), "top_families": [(f, round(100.0 * c / n, 1)) for f, c in ranked[:6]],
        "surface_blocks": len(surf), "surface_pairs": pairs, "transition_rate": round(rate, 3),
    }

    score = 100.0
    w = rep.warnings
    names = ", ".join(f"{f} {p:.0f}%" for f, p in rep.metrics["top_families"][:4])
    if top[0] > 100 * MONO_MIN:
        score -= 30
        w.append(f"monochrome box: {ranked[0][0]} is {top[0]:.0f}% of the build; add a plinth, frame and trim in "
                 f"1-2 other materials (60/30/10)")
    elif top[0] < DOMINANT_MIN and len(counts) > 2:
        score -= min(25, (DOMINANT_MIN - top[0]) * 1.2)
        w.append(f"no dominant material (top {top[0]:.0f}%: {names}); pick one primary wall block for ~60%")
    if len(counts) >= 3 and top[2] < TOP3_MIN:
        score -= min(15, (TOP3_MIN - top[2]) * 0.5)
        w.append(f"top 3 families cover only {top[2]:.0f}%; fold the minor materials into the main three")
    limit = MAX_FAMILIES_SMALL if n < SMALL_BUILD else MAX_FAMILIES
    major = sum(1 for p in pct if p >= MINOR_PCT)
    rep.metrics["major_families"] = major
    if major > limit:
        score -= min(20, 6 * (major - limit))
        w.append(f"{major} competing material families (>= {MINOR_PCT:.0f}% each, max {limit} for this size); merge the rarest")
    if pairs >= 12:
        if rate >= NOISY_MIN:
            score -= min(55, 25 + (rate - NOISY_MIN) * 150)
            w.append(f"high facade noise: {rate:.0%} of neighbouring surface blocks differ (calm is <= {CALM_MAX:.0%}); "
                     f"use big single-material wall panels with crisp frames, not mixed blocks")
        elif rate > CALM_MAX:
            score -= (rate - CALM_MAX) / (NOISY_MIN - CALM_MAX) * 25
            w.append(f"busy facade: {rate:.0%} of neighbouring surface blocks differ (calm is <= {CALM_MAX:.0%}); "
                     f"enlarge the wall panels or drop a trim material")
    rep.score = max(0, min(100, int(round(score))))
    return rep


if __name__ == "__main__":  # python cohesion.py ghosts.json
    import json
    import sys
    data = json.loads(open(sys.argv[1], encoding="utf-8").read())
    print(analyze_cohesion(data).summary())
