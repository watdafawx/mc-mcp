"""Offline tests for motif nodes, `top` resting and scene.from_design_spec: python test_scene_motifs.py
(no Minecraft, no API; the scene_patch run uses a recording MCP mock like test_agent_scene.py).

Covers: every motif in motifs.ALL as a scene node attached to a structure (wall motifs flush on wall:<side>, line
motifs along a whole wall, roof motifs on roof_deck) builds, touches its target and floats nowhere, with an
ATM10-like registry and with vanilla only (every block a real 1.21.1 id); motif param validation (unknown motif /
key did-you-mean, side contradicting the anchor, roof motif on a wall, a deck too small); scene_patch widening the
parent re-sends only what moved and the clock / porch / smokestack / crane follow with 0 floaters; a spire on `top`
of a flat roof with a parapet rests on the deck (regression: it hovered on the rail); from_design_spec on a factory
and on a multi-volume compound compiles with 0 floaters, matches design.compose's placement and survives
apply_patch + diff(); design.compose itself is unchanged.

Prints "ok"/"FAIL" per check and exits non-zero on any failure.
"""
import json
import shutil
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
if "anthropic" not in sys.modules:  # architect.py imports the SDK at the top; the tests never call it
    try:
        import anthropic  # noqa: F401
    except ImportError:
        sys.modules["anthropic"] = types.ModuleType("anthropic")

import scene  # noqa: E402
import motifs  # noqa: E402
import palettes  # noqa: E402
import design  # noqa: E402
import architect  # noqa: E402
from scene import Scene, SceneError  # noqa: E402

failed = 0
VANILLA = palettes.vanilla_blocks()


def check(name, cond, extra=""):
    global failed
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(extra)))
    if not cond:
        failed += 1


def raises(name, fn, *needles):
    try:
        fn()
    except SceneError as e:
        msg = str(e)
        check(name, all(n in msg for n in needles), f"message {msg!r} lacks {needles}")
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"raised {type(e).__name__}: {e}")
        return
    check(name, False, "did not raise")


def atm10_like() -> list:
    """Every block the kits mention plus all of vanilla plus the Create blocks motifs.py uses."""
    out = set(VANILLA) | {"create:fluid_pipe", "create:mechanical_pump", "create:industrial_iron_block"}
    for kit in palettes.load_kits()["kits"].values():
        for chain in kit["roles"].values():
            out.update(palettes.base_id(b) for b in chain)
    return sorted(out)


ATM = atm10_like()


def world(g) -> dict:
    o = g["origin"]
    return {(x + o[0], y + o[1], z + o[2]): b for x, y, z, b in g["blocks"] if palettes.base_id(b) not in palettes.AIR}


def touches(a: dict, b: dict) -> bool:
    for (x, y, z) in a:
        for d in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)):
            if (x + d[0], y + d[1], z + d[2]) in b:
                return True
    return False


WALL_OF = {"clock": "wall:south", "gear": "wall:east", "porch": "wall:south", "blade_sign": "wall:west",
           "balcony": "wall:north", "smokestack": "wall:north", "pipe_rack": "wall:east", "timber_frame": "wall:south"}


def one(kit, m, surface=None, hall=None, mp=None, **attach):
    hp = {"w": 21, "d": 17, "floor_hs": [6, 5], "roof": "flat", "entrances": ["s"], **(hall or {})}
    return {"id": "t", "kit": kit, "origin": [10, 64, -30], "nodes": [
        {"id": "hall", "kind": "structure", "params": hp},
        {"id": "m", "kind": "motif", "params": {"motif": m, **(mp or {})},
         "attach": {"target": "hall", "surface": surface or WALL_OF.get(m, "roof_deck"), **attach}}]}


# ------------------------------------------------------------------------------------------ every motif

print("== every motif as a scene node")
for kit in ("steampunk", "station_white", "solarpunk"):
    for m in motifs.ALL:
        for reg, label in ((ATM, "atm10"), ("vanilla", "vanilla")):
            try:
                r = scene.compile_scene(one(kit, m), reg)
            except SceneError as e:
                check(f"{kit} {m} {label}", False, e)
                continue
            g, h = r.ghost("m"), r.ghost("hall")
            cells, hc = world(g), world(h)
            ok = g["count"] > 0 and not r.floating and not r.overlaps and touches(cells, hc)
            if m in motifs.TOP:  # flush on the deck: blocks right above deck blocks (eaves may hang lower)
                dy = h["anchors"]["roof_deck"]["min"][1]
                ok = ok and any(y == dy + 1 and (x, dy, z) in hc for (x, y, z) in cells)
            if label == "vanilla":
                ok = ok and not r.missing_blocks and all(palettes.base_id(b) in VANILLA
                                                         for b in (x[3] for x in g["blocks"]))
            check(f"{kit:13} {m:12} {label:7} {g['count']} blocks, touches the hall, 0 floaters", ok,
                  (g["count"], r.floating, r.overlaps, r.missing_blocks, g["info"]))

print("== wall motif placement")
r = scene.compile_scene(one("steampunk", "clock"))
g, h = r.ghost("m"), r.ghost("hall")
cx = (g["bounds"]["min"][0] + g["bounds"]["max"][0]) / 2
hx = (h["bounds"]["min"][0] + h["bounds"]["max"][0]) / 2
check("clock centred on the south wall", abs(cx - hx) <= 1, (g["bounds"], h["bounds"]))
check("clock is proud of the south face", g["bounds"]["max"][2] > h["anchors"]["wall:south"]["max"][2] - 1, g["bounds"])
check("clock side inferred from the anchor", "side s" in g["info"], g["info"])
r = scene.compile_scene(one("steampunk", "clock", mp={"pos": 0.0}))
check("clock pos 0 goes to the left end (seen from outside)", r.ghost("m")["bounds"]["min"][0] <= h["bounds"]["min"][0] + 2,
      r.ghost("m")["bounds"])
r = scene.compile_scene(one("steampunk", "porch"))
door = r.ghost("hall")["anchors"]["door:south"]
pc = (r.ghost("m")["bounds"]["min"][0] + r.ghost("m")["bounds"]["max"][0]) / 2
check("porch centred on the south doorway", abs(pc - (door["min"][0] + door["max"][0]) / 2) <= 1, (r.ghost("m")["bounds"], door))
r = scene.compile_scene(one("steampunk", "porch", "wall:north"))
check("porch on a wall without a doorway says so", "no doorway" in r.ghost("m")["info"], r.ghost("m")["info"])
r = scene.compile_scene(one("steampunk", "pipe_rack", hall={"w": 25}, surface="wall:south"))
check("pipe_rack runs the whole south wall", r.ghost("m")["bounds"]["size"][0] >= 23, r.ghost("m")["bounds"])
r = scene.compile_scene(one("steampunk", "pipe_rack"), "vanilla")
check("pipe_rack on vanilla: lightning-rod pipes",
      any("lightning_rod" in b for _, _, _, b in r.ghost("m")["blocks"]), r.ghost("m")["info"])
r = scene.compile_scene(one("gothic", "timber_frame"))
hc = world(r.ghost("hall"))
check("timber_frame only paints over existing wall blocks", all(c in hc for c in world(r.ghost("m"))))
check("timber_frame overlay is not an overlap", r.overlaps == [], r.overlaps)
r = scene.compile_scene(one("steampunk", "smokestack", "roof_deck"))
check("smokestack on roof_deck stands on the deck",
      r.ghost("m")["bounds"]["min"][1] == r.ghost("hall")["anchors"]["roof_deck"]["min"][1] + 1 and not r.floating)
r = scene.compile_scene(one("steampunk", "water_tank", "top", hall={"shape": "round", "r": 9}))
check("water_tank on a round flat roof keeps to the deck", not r.floating and r.ghost("m")["count"] > 0)
r = scene.compile_scene(one("steampunk", "clock", hall={"floor_hs": [6, 6, 6]}, mp={"level": 0}))
check("clock level 0 sits in the ground floor band", r.ghost("m")["bounds"]["max"][1] - 64 <= 12, r.ghost("m")["bounds"])
sp = one("steampunk", "clock")
sp["nodes"].append({"id": "g2", "kind": "motif", "params": {"motif": "gear", "side": "s"}, "at": [40, 0, 0]})
r = scene.compile_scene(sp)
check("free-standing motif (at) builds in its own frame", r.ghost("g2")["count"] > 0)

print("== motif errors")
raises("unknown motif: did-you-mean", lambda: scene.compile_scene(one("steampunk", "clokc")), "'clock'", "motifs:")
raises("unknown motif key: did-you-mean", lambda: scene.compile_scene(one("steampunk", "clock", mp={"sise": 3})),
       "sise", "'size'")
raises("side contradicting the anchor", lambda: scene.compile_scene(one("steampunk", "clock", mp={"side": "n"})),
       "contradicts", "wall:south")
raises("roof motif on a wall", lambda: scene.compile_scene(one("steampunk", "crane", "wall:east")), "roof_deck")
raises("wall motif on the roof", lambda: scene.compile_scene(one("steampunk", "gear", "roof_deck")), "wall:<side>")
raises("deck too small says how big", lambda: scene.compile_scene(one("steampunk", "landing_pad", hall={"w": 11, "d": 11})),
       ">= 13 x 13")
raises("free-standing roof motif needs w and d", lambda: scene.compile_scene(
    {"id": "t", "nodes": [{"id": "c", "kind": "motif", "params": {"motif": "crane"}}]}), "needs w and d")
raises("bad motif side", lambda: Scene.from_dict(
    {"id": "t", "nodes": [{"id": "c", "kind": "motif", "params": {"motif": "gear", "side": "up"}}]}), "n|s|e|w")
check("alias pipes -> pipe_rack", Scene.from_dict(one("steampunk", "pipes", "wall:east")).nodes[1].params["motif"]
      == "pipe_rack")
check("HELP documents motif nodes", "motif" in scene.HELP and "clip" in scene.HELP)

# ------------------------------------------------------------------------------------------ top rests on the deck

print("== spire on top of a flat roof with a parapet (regression)")
for kit, parapet in (("steampunk", "rail"), ("solarpunk", "wall"), ("gothic", "rail")):
    sp = {"id": "t", "kit": kit, "nodes": [
        {"id": "hall", "kind": "structure", "params": {"w": 21, "d": 15, "floor_hs": [6], "roof": "flat",
                                                       "parapet": parapet, "roof_details": 0, "antennas": 0}},
        {"id": "spire", "kind": "spire", "params": {"h": 12, "base": 5}, "attach": {"target": "hall", "surface": "top"}}]}
    r = scene.compile_scene(sp)
    deck = r.ghost("hall")["anchors"]["roof_deck"]["min"][1]
    check(f"{kit} parapet {parapet}: spire rests on the deck, 0 floaters",
          r.ghost("spire")["bounds"]["min"][1] == deck + 1 and not r.floating and not r.overlaps,
          (r.ghost("spire")["bounds"], deck, r.floating, r.overlaps))
sp = {"id": "t", "kit": "steampunk", "nodes": [
    {"id": "hall", "kind": "structure", "params": {"w": 21, "d": 15, "floor_hs": [6], "roof": "mansard"}},
    {"id": "spire", "kind": "spire", "params": {"h": 12, "base": 3}, "attach": {"target": "hall", "surface": "top"}}]}
r = scene.compile_scene(sp)
check("spire on a mansard rests on the roof under it (0 floaters, no overlap)",
      not r.floating and not r.overlaps and touches(world(r.ghost("spire")), world(r.ghost("hall"))),
      (r.floating, r.overlaps))
sp["nodes"][1]["attach"]["align_y"] = "max"
check("an explicit align_y keeps the old box placement",
      scene.compile_scene(sp).ghost("spire")["bounds"]["min"][1] == r.ghost("hall")["bounds"]["max"][1] + 1)

# ------------------------------------------------------------------------------------------ scene_patch follows

print("== scene_patch widening the parent (architect tool)")


class Game:
    def __init__(self):
        self.calls, self.ghosts = [], {}

    def sets(self):
        return [a["id"] for n, a in self.calls if n == "ghost_set"]


class MockMcp:
    def __init__(self, game):
        self.game = game

    def tools(self):
        return [{"name": n, "description": n, "inputSchema": {"type": "object"}} for n in architect.FORWARD]

    def json(self, name, args):
        self.game.calls.append((name, args))
        if name == "ghost_set":
            self.game.ghosts[args["id"]] = args
            return {"id": args["id"], "ok": True}
        if name == "ghost_clear":
            return {"cleared": args["id"]}
        if name == "ghost_list":
            return {"ghosts": [{"id": k} for k in self.game.ghosts]}
        if name == "registry_blocks":
            return {"blocks": ATM}
        raise RuntimeError(f"unexpected {name}")

    def call(self, name, args):
        return json.dumps(self.json(name, args)), False


GAME = Game()
architect.Mcp = lambda url, _g=None: MockMcp(GAME)
architect.llm_client.make_client = lambda: (None, {"provider": "anthropic", "local": False})
TMP = Path(tempfile.mkdtemp(prefix="test_scene_motifs_"))
architect.HERE = TMP
arch = architect.Architect("m1")
FACT = {"id": "works", "origin": [0, 64, 0], "kit": "steampunk", "nodes": [
    {"id": "hall", "kind": "structure", "params": {"w": 21, "d": 15, "floor_hs": [8, 6], "roof": "flat",
                                                   "entrances": ["s"], "antennas": 0, "roof_details": 0}},
    {"id": "clock", "kind": "motif", "params": {"motif": "clock", "size": 3},
     "attach": {"target": "hall", "surface": "wall:south"}},
    {"id": "porch", "kind": "motif", "params": {"motif": "porch"}, "attach": {"target": "hall", "surface": "door:south"}},
    {"id": "stack", "kind": "motif", "params": {"motif": "smokestack"}, "attach": {"target": "hall", "surface": "wall:north"}},
    {"id": "crane", "kind": "motif", "params": {"motif": "crane"}, "attach": {"target": "hall", "surface": "roof_deck"}},
    {"id": "shed", "kind": "structure", "at": [-30, 0, 0], "params": {"w": 9, "d": 9, "floor_hs": [5], "roof": "flat"}}]}


def redraw(out):
    last = out.strip().splitlines()[-1]
    return json.loads(last[len("redraw: "):])


out = arch.run_local("scene_set", {"scene": FACT})
c0 = arch._last_scene_compile
check("scene_set: motifs build, 0 floaters", c0.floating == [] and len(GAME.sets()) == 6, (c0.floating, GAME.sets()))
GAME.calls.clear()
out = arch.run_local("scene_patch", {"ops": [{"op": "patch_node", "id": "hall", "patch": {"params": {"w": 29, "d": 19}}}]})
rd, c1 = redraw(out), arch._last_scene_compile
check("widen: 0 floaters, 0 overlaps", c1.floating == [] and c1.overlaps == [], (c1.floating, c1.overlaps))
check("widen: only the hall and its motifs are re-sent (shed kept)",
      sorted(GAME.sets()) == sorted(f"works/{n}" for n in ("hall", "clock", "porch", "stack", "crane"))
      and rd["keep"] == 1, (GAME.sets(), rd))
h1 = c1.ghost("hall")
mid = (h1["bounds"]["min"][0] + h1["bounds"]["max"][0]) / 2
for n in ("clock", "porch", "stack"):
    g = c1.ghost(n)
    check(f"widen: {n} followed (centred on the wider hall, touching it)",
          abs((g["bounds"]["min"][0] + g["bounds"]["max"][0]) / 2 - mid) <= 1.5 and touches(world(g), world(h1)),
          (g["bounds"], h1["bounds"]))
g = c1.ghost("crane")
check("widen: crane followed (on the wider deck, inside the hall, touching it)",
      touches(world(g), world(h1)) and h1["bounds"]["min"][0] <= g["bounds"]["min"][0]
      and g["bounds"]["max"][0] <= h1["bounds"]["max"][0] and g["bounds"] != c0.ghost("crane")["bounds"],
      (g["bounds"], h1["bounds"]))
check("widen: clock still proud of the moved south wall", c1.ghost("clock")["bounds"]["max"][2] > c0.ghost("clock")["bounds"]["max"][2])
check("widen: crane re-sized to the bigger deck", c1.ghost("crane")["count"] >= c0.ghost("crane")["count"])
GAME.calls.clear()
out = arch.run_local("scene_patch", {"ops": [{"op": "patch_node", "id": "clock", "patch": {"params": {"size": 2}}}]})
check("resize the clock: only the clock re-sent", GAME.sets() == ["works/clock"], GAME.sets())

# ------------------------------------------------------------------------------------------ from_design_spec

print("== from_design_spec")
FACTORY = {"concept": "brass foundry", "kit": "steampunk",
           "roles": [{"role": "accent", "block": "minecraft:copper_block"}],
           "volumes": [
               {"id": "hall", "shape": "rect", "w": 25, "d": 17, "floor_hs": [10, 6], "program": ["machine_hall", "workshop"],
                "roof": "mansard", "entrances": ["s"], "place": {"mode": "at"}},
               {"id": "office", "shape": "rect", "w": 13, "d": 11, "floor_hs": [6, 5], "program": ["lab", "living"],
                "roof": "flat", "place": {"mode": "attach", "to": "hall", "side": "e", "gap": 0}}],
           "features": [
               {"kind": "clock", "on": "hall", "side": "s", "size": 3},
               {"kind": "smokestack", "on": "hall", "side": "n", "size": 8},
               {"kind": "pipes", "on": "hall", "side": "w"},
               {"kind": "spire", "on": "office", "size": 12}]}
COMPOUND = {"concept": "research campus", "kit": "station_white", "volumes": [
    {"id": "core", "shape": "round", "r": 9, "floor_hs": [8, 6, 6], "program": ["lab"], "roof": "dome"},
    {"id": "ring", "shape": "ring", "w": 9, "floor_hs": [6], "program": ["storage"], "roof": "flat",
     "place": {"mode": "around", "to": "core", "gap": 2}},
    {"id": "dock", "shape": "rect", "w": 17, "d": 15, "floor_hs": [9], "program": ["expansion"],
     "place": {"mode": "attach", "to": "ring", "side": "s", "gap": 5}},
    {"id": "deck", "shape": "rect", "w": 9, "d": 9, "floor_hs": [5], "program": ["living"],
     "place": {"mode": "stack", "to": "dock"}},
    {"id": "lab 2", "shape": "octagon", "w": 15, "d": 15, "floor_hs": [6, 6], "program": ["lab"],
     "place": {"mode": "attach", "to": "dock", "side": "e", "gap": 6}},
    {"id": "wing", "shape": "L", "w": 21, "d": 17, "floor_hs": [6], "program": ["workshop"],
     "place": {"mode": "attach", "to": "dock", "side": "w", "align": "start", "gap": 4}}],
    "features": [{"kind": "bridge", "on": "dock", "to": "lab 2"}, {"kind": "platform", "size": 2},
                 {"kind": "water_tank", "on": "lab 2"}, {"kind": "buttresses", "on": "dock", "side": "w"},
                 {"kind": "chimney", "on": "dock", "side": "n", "pos": 0.2}, {"kind": "porch", "on": "dock", "side": "s"},
                 {"kind": "landing_pad", "on": "ring"}, {"kind": "gear", "on": "nope"}]}

for name, sp in (("factory", FACTORY), ("compound", COMPOUND)):
    notes: list = []
    sc = scene.from_design_spec(sp, origin=(100, 64, 200), id=name, notes=notes)
    check(f"{name}: a Scene with id + origin", isinstance(sc, Scene) and sc.id == name and sc.origin == [100, 64, 200])
    for reg, label in ((ATM, "atm10"), ("vanilla", "vanilla")):
        r = sc.compile(reg)
        check(f"{name} {label}: compiles, 0 floaters, 0 overlaps", not r.floating and not r.overlaps,
              (r.floating, r.overlaps))
    d = sc.to_dict()
    check(f"{name}: round-trips through JSON", Scene.from_json(json.dumps(d)).to_dict() == d)
    if name == "factory":
        kinds = {n["id"]: n["kind"] for n in d["nodes"]}
        check("factory: clock / smokestack / pipe_rack motifs + spire node",
              kinds == {"hall": "structure", "office": "structure", "clock_hall": "motif", "smokestack_hall": "motif",
                        "pipe_rack_hall": "motif", "spire_office": "spire"}, kinds)
        nd = {n["id"]: n for n in d["nodes"]}
        check("factory: office attached to hall wall:east", nd["office"]["attach"]["target"] == "hall"
              and nd["office"]["attach"]["surface"] == "wall:east")
        check("factory: gap 0 gets facing doorways", "e" in nd["hall"]["params"]["entrances"]
              and "w" in nd["office"]["params"]["entrances"])
        check("factory: spire volume has no antennas", nd["office"]["params"]["antennas"] == 0)
        check("factory: scene roles from the pairs", sc.roles == {"accent": "minecraft:copper_block"}, sc.roles)
        r = sc.compile()
        check("factory: spire rests on the office deck",
              r.ghost("spire_office")["bounds"]["min"][1] == r.ghost("office")["anchors"]["roof_deck"]["min"][1] + 1)
        prev = r
        sc.apply_patch({"op": "patch_node", "id": "hall", "patch": {"params": {"w": 31}}})
        r2 = sc.compile()
        df = r2.diff(prev)
        check("factory patch: widen hall -> hall + its motifs + office re-sent, 0 floaters",
              set(df["set"]) >= {"factory/hall", "factory/clock_hall", "factory/office"} and not r2.floating
              and not r2.overlaps, (df, r2.floating, r2.overlaps))
        check("factory patch: office moved east with the wall",
              r2.ghost("office")["bounds"]["min"][0] == prev.ghost("office")["bounds"]["min"][0] + 6)
    else:
        nd = {n["id"]: n for n in d["nodes"]}
        check("compound: ids sanitised ('lab 2' -> lab_2)", "lab_2" in nd and nd["water_tank_lab_2"]["attach"]["target"] == "lab_2")
        check("compound: ring around the core", nd["ring"]["attach"]["target"] == "core" and nd["ring"]["params"]["shape"] == "ring")
        check("compound: deck stacked on the dock roof", nd["deck"]["attach"] == {"target": "dock", "surface": "roof_deck"}
              or (nd["deck"]["attach"]["surface"] == "roof_deck" and nd["deck"]["attach"]["target"] == "dock"), nd["deck"])
        check("compound: stacked-on dock is flat, no rail, quiet", nd["dock"]["params"]["roof"] == "flat"
              and nd["dock"]["params"]["parapet"] == "none" and nd["dock"]["params"]["antennas"] == 0)
        check("compound: bridge, platform, buttresses, chimney, porch, water_tank nodes",
              {"bridge_dock", "platform", "buttresses_dock", "chimney_dock", "porch_dock", "water_tank_lab_2"} <= set(nd),
              sorted(nd))
        check("compound: skipped features are noted", any("landing_pad" in n for n in notes)
              and any("'nope'" in n for n in notes), notes)
        r = sc.compile()
        check("compound: bridge touches both volumes", touches(world(r.ghost("bridge_dock")), world(r.ghost("dock")))
              and touches(world(r.ghost("bridge_dock")), world(r.ghost("lab_2"))))
        # placement parity with design.compose (corner differences between volumes not pushed apart by a gap < 2)
        ghosts, rep = design.compose(sp)
        dc = {v["id"]: v["corner"] for v in rep["volumes"]}
        lo = {n.id: r.local_origin[n.id] for n in sc.nodes}
        pairs = (("core", "ring"), ("ring", "dock"), ("dock", "lab_2", "lab 2"), ("dock", "wing"))
        for p in pairs:
            a, b, bd = p[0], p[1], p[2] if len(p) > 2 else p[1]
            want = [dc[bd][i] - dc[a][i] for i in range(3)]
            got = [lo[b][i] - lo[a][i] for i in range(3)]
            check(f"compound: {b} relative to {a} as design.compose places it", got == want, (got, want))
        prev = r
        sc.apply_patch({"op": "patch_node", "id": "dock", "patch": {"params": {"w": 21}}})
        r2 = sc.compile()
        df = r2.diff(prev)
        check("compound patch: widen dock -> dock + dependants re-sent, core kept, 0 floaters",
              "compound/dock" in df["set"] and "compound/core" in df["keep"] and not r2.floating,
              (df, r2.floating))

print("== design.compose still works on the same specs")
for name, sp in (("factory", FACTORY), ("compound", COMPOUND)):
    ghosts, rep = design.compose(sp)
    check(f"{name}: design.compose builds", ghosts and rep["blocks"] > 1000 and rep["volumes"], rep.get("blocks"))
raises("from_design_spec without volumes", lambda: scene.from_design_spec({"kit": "steampunk"}), "no volumes")

shutil.rmtree(TMP, ignore_errors=True)
print()
print("all ok" if not failed else f"{failed} FAILED")
sys.exit(1 if failed else 0)
