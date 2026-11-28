"""Offline tests for playability.py (walk-in reachability, floors/pads, multiblock access, dark interiors) and its
wiring into scene.compile(): python test_playability.py   (no Minecraft, no API; ~2 s).

Covers: a lit 2-floor structure with stairs scores >= 85 with every floor and pad reachable; core=none flags the
upper floor; a doorway walled over by a boxes node is reported blocked; an unlit hall is flagged dark; a crafting_cpu
boxed in on 4 sides has no walkable access; scene_patch core=stairs fixes the unreachable floor and lifts the score;
a campus anchor-proxy scene (from_campus_ghosts + attached details) compiles and checks without crashing; describe()
and to_dict() carry the playability line; the check is fast; block classes (stairs, ladders, doors, lights).

Prints "ok"/"FAIL" per check and exits non-zero on any failure.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import scene  # noqa: E402  (imports shapes before massing)
import playability  # noqa: E402
from scene import Scene  # noqa: E402

failed = 0


def check(name, cond, extra=""):
    global failed
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(extra)))
    if not cond:
        failed += 1


def compile_nodes(*nodes, **scene_kw):
    return Scene.from_dict({"id": "pt", "nodes": list(nodes), **scene_kw}).compile()


def reach_warnings(rep):
    return [w for w in rep.warnings if "unreachable" in w or "blocked" in w or "entrance" in w or "access" in w]


HALL = {"w": 17, "d": 13, "floors": 2, "floor_h": 5, "entrances": ["s"], "core": "stairs",
        "program": [["workshop", "storage"], ["living", "lab"]], "accent_floor": None, "glow_floors": [0, 1]}
SCORES = {}

# ------------------------------------------------------------------------------------------ block classes
print("== block classes")
C = playability._classify
check("air / doors / signs / torches / carpets / plates / ladders / buttons / banners are passable",
      all(C(b)[0] for b in ("minecraft:air", "minecraft:cave_air", "minecraft:oak_door[half=lower]",
                            "minecraft:oak_wall_sign", "minecraft:wall_torch", "minecraft:red_carpet",
                            "minecraft:stone_pressure_plate", "minecraft:ladder[facing=north]",
                            "minecraft:stone_button", "minecraft:white_banner")))
check("stone / stairs / slabs / trapdoors / glass are not passable",
      not any(C(b)[0] for b in ("minecraft:stone", "minecraft:oak_stairs[facing=east]", "minecraft:oak_slab",
                                "minecraft:oak_trapdoor", "minecraft:glass")))
check("stairs and slabs are step-up supports", C("minecraft:oak_stairs")[1] and C("minecraft:stone_slab[type=bottom]")[1])
check("ladders / vines / scaffolding climb", all(C(b)[2] for b in ("minecraft:ladder", "minecraft:vine",
                                                                   "minecraft:scaffolding")))
check("elevator blocks are elevators", C("elevatorid:elevator_white")[3])
check("light sources found (lantern, luminax, sea_lantern, shroomlight, froglight, glowstone)",
      all(C(b)[4] for b in ("minecraft:lantern[hanging=true]", "luminax:white_luminax_block", "minecraft:sea_lantern",
                            "minecraft:shroomlight", "minecraft:pearlescent_froglight", "minecraft:glowstone",
                            "mcwlights:iron_lamp", "minecraft:torch")))
check("'light' look-alikes are not lights",
      not any(C(b)[4] for b in ("minecraft:light_gray_concrete", "minecraft:daylight_detector",
                                "minecraft:lightning_rod", "minecraft:light_blue_wool")))

# ------------------------------------------------------------------------------------------ 1 well designed
print("== 1: lit 2-floor structure with stairs")
t0 = time.perf_counter()
res = compile_nodes({"id": "hall", "kind": "structure", "at": [0, 0, 0], "params": HALL})
dt = time.perf_counter() - t0
rep = res.playability
SCORES["good"] = rep.score
m = rep.metrics["nodes"]["hall"]
check("res.playability is a PlayabilityReport", isinstance(rep, playability.PlayabilityReport), type(rep))
check("score >= 85", rep.score >= 85, rep.summary())
check("0 reachability warnings", reach_warnings(rep) == [], rep.warnings)
check("floor[0] and floor[1] reached", m["floor[0]"]["reached"] > 0 and m["floor[1]"]["reached"] > 0, m)
check("pad[0] and pad[1] reached", m["pad[0]"]["reached"] > 0 and m["pad[1]"]["reached"] > 0, m)
check("playability check is fast (< 100 ms)", rep.metrics["ms"] < 100, rep.metrics["ms"])
check("compile + check < 1 s", dt < 1.0, dt)
check("describe() carries the playability line", f"playability: {rep.score}/100" in res.describe(), res.describe())
check("to_dict() carries the report", res.to_dict(blocks=False)["playability"]["score"] == rep.score)
check("existing checks untouched", res.floating == [] and res.overlaps == [] and res.missing_blocks == {})
check("summary() / to_dict() shape", rep.summary().startswith("playability: ")
      and set(rep.to_dict()) == {"score", "warnings", "metrics"})

print("== 1b: elevator core also connects the floors")
rep_e = compile_nodes({"id": "hall", "kind": "structure", "at": [0, 0, 0],
                       "params": {**HALL, "core": "elevator"}}).playability
check("elevator: floor[1] reached, no reachability warnings",
      rep_e.metrics["nodes"]["hall"]["floor[1]"]["reached"] > 0 and reach_warnings(rep_e) == [], rep_e.warnings)

# ------------------------------------------------------------------------------------------ 2 no core
print("== 2: 2 floors, core=none")
sc2 = Scene.from_dict({"id": "pt", "nodes": [{"id": "hall", "kind": "structure", "at": [0, 0, 0],
                                              "params": {**HALL, "core": "none"}}]})
res2 = sc2.compile()
rep2 = res2.playability
SCORES["no_core"] = rep2.score
check("floor[1] unreachable flagged", any("hall floor[1] unreachable" in w for w in rep2.warnings), rep2.warnings)
check("floor[0] still reachable", not any("floor[0]" in w for w in rep2.warnings), rep2.warnings)
check("score drops below the good building", rep2.score < SCORES["good"], (rep2.score, SCORES["good"]))
check("describe() shows the warning", "floor[1] unreachable" in res2.describe())

# ------------------------------------------------------------------------------------------ 3 door walled over
print("== 3: south doorway walled over")
WALL = {"id": "plug", "kind": "boxes", "attach": {"target": "hall", "surface": "door:south"},
        "params": {"palette": {"s": "minecraft:stone_bricks"}, "boxes": [[0, 0, 0, 4, 3, 0, "s"]]}}
rep3 = compile_nodes({"id": "hall", "kind": "structure", "at": [0, 0, 0], "params": HALL}, WALL).playability
SCORES["door_walled"] = rep3.score
check("door:south blocked", any("door:south" in w and "blocked" in w for w in rep3.warnings), rep3.warnings)
check("score drops", rep3.score <= SCORES["good"] - 20, rep3.score)
FILL = {"id": "fill", "kind": "boxes", "at": [0, 0, 0],
        "params": {"palette": {"s": "minecraft:stone_bricks"}, "boxes": [[6, 1, 11, 10, 3, 12, "s"]]}}
rep3b = compile_nodes({"id": "hall", "kind": "structure", "at": [0, 0, 0], "params": HALL}, FILL).playability
check("doorway filled in place: door:south blocked + ground floor unreachable",
      any("door:south" in w and "blocked" in w for w in rep3b.warnings)
      and any("floor[0] unreachable" in w for w in rep3b.warnings), rep3b.warnings)
rep3c = compile_nodes({"id": "hall", "kind": "structure", "at": [0, 0, 0],
                       "params": {**HALL, "entrances": []}}).playability
check("no entrances: 'has no exterior entrance'", any("hall has no exterior entrance" in w for w in rep3c.warnings),
      rep3c.warnings)

# ------------------------------------------------------------------------------------------ 4 dark interior
print("== 4: unlit hall")
DARK = {"w": 21, "d": 15, "floors": 1, "floor_h": 5, "entrances": ["s"], "glow_floors": [], "accent_floor": None}
rep4 = compile_nodes({"id": "barn", "kind": "structure", "at": [0, 0, 0], "params": DARK}).playability
SCORES["dark"] = rep4.score
dark = [w for w in rep4.warnings if "dark interior floor tiles" in w]
check("dark interior flagged", len(dark) == 1 and dark[0].startswith("barn: "), rep4.warnings)
check("dark tiles counted in metrics", rep4.metrics["nodes"]["barn"]["dark"] >= 6, rep4.metrics["nodes"]["barn"])
check("dark costs 10", rep4.score == 90 and reach_warnings(rep4) == [], (rep4.score, rep4.warnings))
LAMPS = {"id": "lamps", "kind": "boxes", "at": [0, 0, 0],  # chain + hanging lantern every 4 blocks
         "params": {"palette": {"l": "minecraft:lantern[hanging=true]", "c": "minecraft:chain"},
                    "blocks": [[x, y, z, k] for x in (4, 8, 12, 16) for z in (4, 8, 12) for y, k in ((4, "l"), (5, "c"))]}}
rep4b = compile_nodes({"id": "barn", "kind": "structure", "at": [0, 0, 0], "params": DARK}, LAMPS).playability
check("hanging lanterns light it", not any("dark" in w for w in rep4b.warnings) and rep4b.score == 100,
      rep4b.warnings)

# ------------------------------------------------------------------------------------------ 5 walled-in multiblock
print("== 5: crafting_cpu walled in")
CPU = {"id": "cpu", "kind": "multiblock", "at": [0, 0, 0], "params": {"kind": "crafting_cpu"}}
rep5a = compile_nodes(CPU).playability
check("open crafting_cpu is accessible", rep5a.metrics["nodes"]["cpu"]["access"] and rep5a.score == 100,
      rep5a.warnings)
RING = {"id": "ring", "kind": "boxes", "at": [-1, 0, -1],
        "params": {"palette": {"s": "minecraft:stone_bricks"}, "boxes": [[0, 0, 0, 4, 3, 4, "s", "walls"]]}}
res5 = compile_nodes(CPU, RING)
rep5 = res5.playability
SCORES["walled_cpu"] = rep5.score
check("'cpu multiblock has no walkable access'", "cpu multiblock has no walkable access" in rep5.warnings,
      rep5.warnings)
check("multiblock costs 15", rep5.score == 85, rep5.score)
GAP = {"id": "ring", "kind": "boxes", "at": [-1, 0, -1],
       "params": {"palette": {"s": "minecraft:stone_bricks", "a": "minecraft:air"},
                  "boxes": [[0, 0, 0, 4, 3, 4, "s", "walls"], [2, 1, 4, 2, 2, 4, "a"]]}}
rep5b = compile_nodes(CPU, GAP).playability
check("a 1x2 gap in the ring gives access again", rep5b.metrics["nodes"]["cpu"]["access"], rep5b.warnings)

# ------------------------------------------------------------------------------------------ 6 scene_patch fixes 2
print("== 6: scene_patch core=stairs fixes test 2")
sc6 = sc2.copy()
before = sc6.compile()
info = sc6.apply_patch({"op": "patch_node", "id": "hall", "patch": {"params": {"core": "stairs"}}})
after = sc6.compile()
SCORES["patched"] = after.playability.score
check("patch marks hall dirty", info["dirty"] == ["hall"], info)
check("score goes up", after.playability.score > before.playability.score,
      (before.playability.score, after.playability.score))
check("unreachable-floor warning gone", not any("unreachable" in w for w in after.playability.warnings),
      after.playability.warnings)
check("diff says redraw hall", after.diff(before)["set"] == ["pt/hall"], after.diff(before))

# ------------------------------------------------------------------------------------------ 7 campus anchors
print("== 7: campus anchor-proxy scene")
import campus  # noqa: E402

ghosts = campus.build("steampunk", [{"name": "storage", "rooms": ["storage"]}, {"name": "tech", "rooms": ["workshop"]}],
                      True, "tower", None, layout="spine")
sc7 = scene.from_campus_ghosts(ghosts, id="base", kit="steampunk", origin=[100, 64, -200])
try:
    res7a = sc7.compile()
    crashed = None
except Exception as e:  # noqa: BLE001
    res7a, crashed = None, e
check("anchors-only campus compiles", crashed is None, crashed)
check("anchors-only campus: empty report, score 100",
      res7a is not None and res7a.playability.score == 100 and res7a.playability.warnings == [],
      res7a and res7a.playability.to_dict())
sc7.apply_patch([
    {"op": "add_node", "node": {"id": "spire_s", "kind": "spire", "params": {"h": 12, "base": 3},
                                "attach": {"target": "wing_storage", "surface": "roof_deck"}}},
    {"op": "add_node", "node": {"id": "clock_hub", "kind": "motif", "params": {"motif": "clock", "size": 4},
                                "attach": {"target": "hub", "surface": "wall:south"}}},
    {"op": "add_node", "node": {"id": "cpu_s", "kind": "multiblock", "params": {"kind": "crafting_cpu"},
                                "attach": {"target": "wing_storage", "surface": "floor"}}},
])
t0 = time.perf_counter()
res7 = sc7.compile()
dt7 = time.perf_counter() - t0
rep7 = res7.playability
check("campus + details compiles, check ran", rep7 is not None and rep7.score >= 0, rep7 and rep7.to_dict())
check("anchor nodes are not validated", not any(w.split(" ")[0].rstrip(":") in ("hub", "tower", "wing_storage")
                                                 for w in rep7.warnings), rep7.warnings)
check("cpu on the wing floor is accessible (stands on the anchor floor face)",
      rep7.metrics["nodes"].get("cpu_s", {}).get("access") is True, rep7.metrics["nodes"])
check("campus recompile stays fast (< 0.5 s)", dt7 < 0.5, dt7)
check("existing campus checks untouched", res7.floating == [] and res7.overlaps == [], (res7.floating, res7.overlaps))

# ------------------------------------------------------------------------------------------ robustness
print("== robustness")
check("empty result -> score 100", playability.check_scene(type("R", (), {"ghosts": []})()).score == 100)
check("result without ground_y falls back to origin", playability.check_scene(
    type("R", (), {"ghosts": res.ghosts, "origin": [0, 0, 0]})()).score == SCORES["good"])
rep_off = compile_nodes({"id": "hall", "kind": "structure", "at": [0, 0, 0], "params": HALL},
                        origin=[500, 70, -300]).playability
check("same building at another world origin scores the same", rep_off.score == SCORES["good"]
      and rep_off.warnings == rep.warnings, (rep_off.score, rep_off.warnings))

print()
print("scores: " + ", ".join(f"{k} {v}" for k, v in SCORES.items()))
print(f"FAILED: {failed}" if failed else "all ok")
sys.exit(1 if failed else 0)
