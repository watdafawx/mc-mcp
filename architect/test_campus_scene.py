"""Offline tests for the campus -> Scene IR bridge: python test_campus_scene.py
(no Minecraft, no API: campus.build is pure Python and the Architect tests use a recording mock Mcp).

Covers scene.from_campus_ghosts(): all 5 layouts (spine has no ghost meta) give `anchor` nodes for hub, tower and every
wing with roof_deck / floor / top / wall:north|south|east|west measured from the real blocks (roof_deck and floor are
solid campus cells, walls are mostly wall), a tiny scene.json (no block dump), nothing to send, a clean JSON round trip;
a spire on wing_storage.roof_deck + a clock on hub.wall:south + a crafting_cpu on wing_storage.floor compile with 0
floaters and ghost_set_args() emits ONLY those 3 (never the campus ghosts); floating detection still works against the
faces (a part hovering inside a wing's box is flagged); bad anchor params get hints; and the end-to-end flow
Architect.run_local("campus") -> run_local("scene_patch") with a mock Mcp, then a fresh Architect on the same session
(--iterate) patching the same scene.

Prints "ok"/"FAIL" per check and exits non-zero on any failure.
"""
import json
import sys
import tempfile
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
if "anthropic" not in sys.modules:  # architect.py imports the SDK at the top; the tests never call it
    try:
        import anthropic  # noqa: F401
    except ImportError:
        sys.modules["anthropic"] = types.ModuleType("anthropic")

import architect  # noqa: E402
import campus  # noqa: E402
import palettes  # noqa: E402
import scene as scene_ir  # noqa: E402
from scene import Scene, SceneError  # noqa: E402

failed = 0


def check(name, cond, extra=""):
    global failed
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(extra)))
    if not cond:
        failed += 1


WINGS = [{"name": "storage", "rooms": ["storage"]}, {"name": "tech", "rooms": ["workshop"]}]
LAYOUT_KIT = {"spine": "steampunk", "radial": "hextech", "cloister": "gothic", "linear": "station_white",
              "terraces": "solarpunk"}
FACES = ("top", "roof_deck", "floor", "wall:north", "wall:south", "wall:east", "wall:west")
ORIGIN = [100, 64, -200]


def cells_of(ghost):
    """{(x, y, z)} of a campus ghost in its own local frame."""
    return {(b[0], b[1], b[2]) for b in ghost["blocks"]}


def face_fill(cells, box):
    """Fraction of a local face box [x0,y0,z0,x1,y1,z1] that is real campus blocks."""
    x0, y0, z0, x1, y1, z1 = box
    pts = [(x, y, z) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1) for z in range(z0, z1 + 1)]
    return sum(p in cells for p in pts) / len(pts)


# ------------------------------------------------------------------------------------------ every layout

BUILT = {}
for layout, kit in LAYOUT_KIT.items():
    t0 = time.time()
    ghosts = campus.build(kit, WINGS, True, "tower", None, layout=layout)
    BUILT[layout] = (kit, ghosts)
    print(f"== {layout} ({kit}): {len(ghosts)} ghosts, {sum(len(g['blocks']) for g in ghosts)} blocks "
          f"({time.time() - t0:.1f}s to build)")
    t0 = time.time()
    sc = scene_ir.from_campus_ghosts(ghosts, id="base", kit=kit, origin=ORIGIN)
    t_scene = time.time() - t0
    t0 = time.time()
    res = sc.compile()
    t_compile = time.time() - t0
    text = sc.to_json()
    ids = [n.id for n in sc.nodes]
    wings = [i for i in ids if i.startswith("wing_")]
    print(f"     scene.json {len(text)} bytes, {len(ids)} nodes {ids}; from_campus_ghosts {t_scene * 1000:.0f} ms, "
          f"compile {t_compile * 1000:.1f} ms")
    check(f"{layout}: scene.json is tiny (< 50 KB, no block dump)", len(text) < 50_000 and '"blocks"' not in text, len(text))
    check(f"{layout}: hub, tower, wing_storage, wing_tech and the home wing are nodes",
          {"hub", "tower", "wing_storage", "wing_tech", "wing_home"} <= set(ids), ids)
    check(f"{layout}: every node is an anchor", all(n.kind == "anchor" for n in sc.nodes))
    check(f"{layout}: compiles with 0 floaters, 0 overlaps, 0 missing", res.floating == [] and res.overlaps == []
          and res.missing_blocks == {}, (res.floating, res.overlaps))
    check(f"{layout}: nothing to send (anchors only)", res.ghost_set_args() == [] and res.hashes() == {}
          and all(g["emit"] is False and g["count"] == 0 for g in res.ghosts))
    check(f"{layout}: describe says anchors are already in the world",
          "already in the world" in res.describe() and "0 blocks" in res.describe())
    for nid in ["hub", "tower"] + wings:
        a = res.ghost(nid)["anchors"]
        check(f"{layout}: {nid} exposes roof_deck/floor/top/wall:*", all(f in a for f in FACES), sorted(a))
    check(f"{layout}: campus scenery (halls/grounds/features) gets no node",
          not {"halls", "grounds", "features", "tiers", "stairs"} & set(ids), ids)
    back = Scene.from_json(text)
    check(f"{layout}: JSON round trip is lossless", back.to_dict() == sc.to_dict()
          and back.compile().describe() == res.describe())
    # faces are measured from the real blocks
    by_id = {}
    for g in ghosts:
        by_id.setdefault(g["id"], []).append(g)
    ok_decks, ok_floor, ok_top, ok_walls, bad = True, True, True, True, []
    for n in sc.nodes:
        if n.id not in ("hub", "tower") and not n.id.startswith("wing_"):
            continue
        group = by_id[n.id] if n.id != "tower" else [g for gid, gs in by_id.items() if gid == "tower" or gid.startswith("tower_")
                                                     for g in gs]
        prim = next(g for g in group if g["id"] == n.id)
        cs = set()
        for g in group:
            for (x, y, z) in cells_of(g):
                cs.add((g["origin"][0] + x - prim["origin"][0], g["origin"][1] + y - prim["origin"][1],
                        g["origin"][2] + z - prim["origin"][2]))
        f = n.params["faces"]
        if n.id != "tower" and face_fill(cs, f["roof_deck"]) < 1:
            ok_decks = False
            bad.append((n.id, "roof_deck", face_fill(cs, f["roof_deck"])))
        if face_fill(cs, f["floor"]) < 0.99 and n.id != "tower":
            ok_floor = False
            bad.append((n.id, "floor", face_fill(cs, f["floor"])))
        if f["top"][1] != max(c[1] for c in cs) or face_fill(cs, f["top"]) <= 0:
            ok_top = False
            bad.append((n.id, "top"))
        for w in ("wall:north", "wall:south", "wall:east", "wall:west"):
            if face_fill(cs, f[w]) < 0.25:
                ok_walls = False
                bad.append((n.id, w, round(face_fill(cs, f[w]), 2)))
    check(f"{layout}: roof_deck is solid blocks (it stands on real cells)", ok_decks, bad)
    check(f"{layout}: floor is the ground slab, top is the highest layer", ok_floor and ok_top, bad)
    check(f"{layout}: walls sit on the real facade (>= 25% of the plane is wall blocks)", ok_walls, bad)

check("spine ghosts carry no meta (kind inferred from the ids)", not any(g.get("meta") for g in BUILT["spine"][1]))
check("spine: gallery_w / gallery_e / platform are nodes too",
      {"gallery_w", "gallery_e", "platform"} <= {g["id"] for g in BUILT["spine"][1]}
      and all(i in [n.id for n in scene_ir.from_campus_ghosts(BUILT["spine"][1], id="b", kit="steampunk").nodes]
              for i in ("gallery_w", "gallery_e", "platform")))
kit, ghosts = BUILT["radial"]
check("radial: airdock is a node (meta kind)", any(n.id == "airdock" for n in scene_ir.from_campus_ghosts(ghosts, id="b", kit=kit).nodes))
sc0 = scene_ir.from_campus_ghosts(ghosts, id="b", kit=kit)
tw = next(n for n in sc0.nodes if n.id == "tower")
check("tower is ONE node for tower + tower_mid* + tower_top + trim, and tower.top is the very top",
      "tower_top" in tw.params["info"] and tw.params["faces"]["top"][1] == tw.params["bounds"][4]
      and tw.params["bounds"][4] >= max(g["origin"][1] + max(b[1] for b in g["blocks"]) for g in ghosts
                                        if g["id"].startswith("tower")) - tw.at[1])
check("terraces: raised wings/tower sit at their own ghost origin (nodes carry `at`)",
      next(n for n in scene_ir.from_campus_ghosts(BUILT["terraces"][1], id="b", kit="solarpunk").nodes
           if n.id == "wing_tech").at[1] > 2)

# ------------------------------------------------------------------------------------------ attach details

PATCH = [
    {"op": "add_node", "node": {"id": "spire_s", "kind": "spire", "params": {"h": 14, "base": 5},
                                "attach": {"target": "wing_storage", "surface": "roof_deck"}}},
    {"op": "add_node", "node": {"id": "clock_hub", "kind": "motif", "params": {"motif": "clock", "size": 4},
                                "attach": {"target": "hub", "surface": "wall:south"}}},
    {"op": "add_node", "node": {"id": "cpu_s", "kind": "multiblock", "params": {"kind": "crafting_cpu"},
                                "attach": {"target": "wing_storage", "surface": "floor"}}},
]
NEW = ["spire_s", "clock_hub", "cpu_s"]
for layout, (kit, ghosts) in BUILT.items():
    print(f"== attach spire / clock / crafting_cpu: {layout}")
    sc = scene_ir.from_campus_ghosts(ghosts, id="base", kit=kit, origin=ORIGIN)
    base = sc.compile()
    info = sc.apply_patch(PATCH)
    t0 = time.time()
    res = sc.compile()
    dt = time.time() - t0
    args = res.ghost_set_args()
    check(f"{layout}: 0 floaters, 0 overlaps", res.floating == [] and res.overlaps == [], (res.floating, res.overlaps))
    check(f"{layout}: ghost_set_args emits ONLY the 3 new ghosts (not the {len(ghosts)} campus ghosts)",
          [a["id"] for a in args] == ["base/" + i for i in NEW] and all(a["blocks"] or a["boxes"] for a in args),
          [a["id"] for a in args])
    check(f"{layout}: diff vs the anchors-only compile sets exactly the 3", res.diff(base) ==
          {"set": ["base/" + i for i in NEW], "clear": [], "keep": []}, res.diff(base))
    check(f"{layout}: patch reports the new nodes as dirty", info["changed"] == NEW, info)
    wsa = res.ghost("wing_storage")["anchors"]
    sp = res.ghost("spire_s")["bounds"]
    rd = wsa["roof_deck"]
    check(f"{layout}: spire stands ON wing_storage.roof_deck (y + 1, inside its footprint)",
          sp["min"][1] == rd["max"][1] + 1 and rd["min"][0] <= (sp["min"][0] + sp["max"][0]) // 2 <= rd["max"][0]
          and rd["min"][2] <= (sp["min"][2] + sp["max"][2]) // 2 <= rd["max"][2], (sp, rd))
    ck = res.ghost("clock_hub")["bounds"]
    hw = res.ghost("hub")["anchors"]["wall:south"]
    check(f"{layout}: clock hangs on hub.wall:south (touches the south facade plane, within its span)",
          ck["max"][2] == hw["max"][2] + 1 and hw["min"][0] <= ck["min"][0] and ck["max"][0] <= hw["max"][0], (ck, hw))
    cp = res.ghost("cpu_s")["bounds"]
    fl = wsa["floor"]
    check(f"{layout}: crafting_cpu stands on wing_storage.floor (y + 1)",
          cp["min"][1] == fl["max"][1] + 1 and fl["min"][0] <= cp["min"][0] and cp["max"][0] <= fl["max"][0], (cp, fl))
    check(f"{layout}: re-compiling with the attached details takes < 0.5 s ({dt * 1000:.1f} ms)", dt < 0.5, dt)

print("== floating is still detected against the faces")
kit, ghosts = BUILT["radial"]
sc = scene_ir.from_campus_ghosts(ghosts, id="base", kit=kit, origin=ORIGIN)
wsb = sc.compile().ghost("wing_storage")["bounds"]
mid = [(wsb["min"][i] + wsb["max"][i]) // 2 - ORIGIN[i] for i in range(3)]
sc.apply_patch([
    {"op": "add_node", "node": {"id": "hover", "kind": "boxes", "at": [mid[0], mid[1] + 3, mid[2]],
                                "params": {"palette": {"s": "minecraft:stone"}, "boxes": [[0, 0, 0, 1, 1, 1, "s"]]}}},
    {"op": "add_node", "node": {"id": "sky", "kind": "boxes", "at": [mid[0], mid[1] + 60, mid[2]],
                                "params": {"palette": {"s": "minecraft:stone"}, "boxes": [[0, 0, 0, 1, 1, 1, "s"]]}}},
    {"op": "add_node", "node": {"id": "on_top", "kind": "boxes", "attach": {"target": "hub", "surface": "top"},
                                "params": {"palette": {"s": "minecraft:stone"}, "boxes": [[0, 0, 0, 1, 1, 1, "s"]]}}},
    {"op": "add_node", "node": {"id": "on_ground", "kind": "boxes", "at": [0, 0, 0],
                                "params": {"palette": {"s": "minecraft:stone"}, "boxes": [[0, 0, 0, 1, 1, 1, "s"]]}}},
])
res = sc.compile()
check("a part hovering in the middle of a wing's box (touching no face) is floating; so is one in the sky",
      set(res.floating) == {"hover", "sky"}, res.floating)
check("a part on hub.top and a part standing at ground_y are supported", "on_top" not in res.floating
      and "on_ground" not in res.floating)

print("== anchor node validation")
good = {"version": 1, "id": "t", "kit": "hextech",
        "nodes": [{"id": "w", "kind": "anchor", "at": [0, 0, 0], "params": {"bounds": [0, 0, 0, 9, 5, 9]}}]}
r = Scene.from_dict(good).compile()
check("bounds alone give the box anchors", {"top", "roof_deck", "floor", "wall:north", "ground", "center"}
      <= set(r.ghost("w")["anchors"]) and r.ghost("w")["bounds"]["size"] == [10, 6, 10] and r.ghost_set_args() == [])


def bad_scene(params, what, *must):
    d = json.loads(json.dumps(good))
    d["nodes"][0]["params"] = params
    try:
        Scene.from_dict(d).compile()
        check(what, False, "no error")
    except SceneError as e:
        check(what, all(m in str(e) for m in must), str(e))


bad_scene({"bounds": [0, 0, 0, 9, 5]}, "bounds of the wrong length is rejected", "x0, y0, z0, x1, y1, z1")
bad_scene({"bounds": [5, 0, 0, 1, 5, 9]}, "inverted bounds are rejected", "must not exceed")
bad_scene({"bounds": [0, 0, 0, 9, 5, 9], "faces": {"roof_dek": [0, 5, 0, 9, 5, 9]}}, "unknown face gets a hint",
          "roof_dek", "did you mean 'roof_deck'")
bad_scene({"bounds": [0, 0, 0, 9, 5, 9], "bogus": 1}, "unknown param is rejected", "bogus")
bad_scene({}, "missing bounds is rejected", "bounds")
d = json.loads(json.dumps(good))
d["nodes"].append({"id": "p", "kind": "boxes", "attach": {"target": "w", "surface": "wall:sout"},
                   "params": {"palette": {"s": "minecraft:stone"}, "boxes": [[0, 0, 0, 0, 0, 0, "s"]]}})
try:
    Scene.from_dict(d).compile()
    check("attaching to a missing face lists the anchors", False)
except SceneError as e:
    check("attaching to a missing face lists the anchors", "wall:south" in str(e) and "did you mean" in str(e), str(e))
check("campus kit the scene does not know falls back instead of failing",
      scene_ir.from_campus_ghosts(BUILT["radial"][1], id="b", kit="nonsense").kit == "station_white")
check("unusable campus roles are dropped, usable ones kept",
      scene_ir.from_campus_ghosts(BUILT["radial"][1], id="b", kit="hextech",
                                  roles={"glass": "minecraft:cyan_stained_glass", "bad": 5}).roles
      == {"glass": "minecraft:cyan_stained_glass"}
      and scene_ir.from_campus_ghosts(BUILT["radial"][1], id="b", kit="hextech", roles="junk").roles == {})

# ------------------------------------------------------------------------------------------ Architect end to end


class Game:
    def __init__(self, registry="unset"):
        self.calls: list[tuple[str, dict]] = []
        self.ghosts: dict[str, dict] = {}
        self.registry = registry

    def sets(self):
        return [a["id"] for n, a in self.calls if n == "ghost_set"]

    def clears(self):
        return [a["id"] for n, a in self.calls if n == "ghost_clear"]


class MockMcp:
    nogold = False
    swapped = 0

    def __init__(self, game):
        self.game = game

    def tools(self):
        return [{"name": n, "description": n, "inputSchema": {"type": "object"}} for n in architect.FORWARD]

    def json(self, name, args):
        g = self.game
        g.calls.append((name, args))
        if name == "ghost_set":
            g.ghosts[args["id"]] = args
            return {"id": args["id"], "ok": True}
        if name == "ghost_clear":
            g.ghosts.pop(args["id"], None)
            return {"cleared": args["id"]}
        if name == "ghost_list":
            return {"ghosts": [{"id": k} for k in g.ghosts]}
        if name == "registry_blocks":
            return {"blocks": g.registry}
        raise RuntimeError(f"unexpected {name}")

    def call(self, name, args):
        return json.dumps(self.json(name, args)), False


CURRENT = [Game()]
architect.Mcp = lambda url: MockMcp(CURRENT[0])
architect.llm_client.make_client = lambda: (None, {"provider": "anthropic", "local": False})
TMP = Path(tempfile.mkdtemp(prefix="test_campus_scene_"))
architect.HERE = TMP


def new_architect(session, game):
    CURRENT[0] = game
    return architect.Architect(session)


def atm10_like():
    out = set(palettes.vanilla_blocks()) | {"ae2:4k_crafting_storage", "ae2:crafting_accelerator", "ae2:crafting_monitor",
                                           "ae2:crafting_unit"}
    for k in palettes.load_kits()["kits"].values():
        for chain in k["roles"].values():
            out.update(palettes.base_id(b) for b in chain)
    return sorted(out)


def redraw(out):
    last = out.strip().splitlines()[-1]
    assert last.startswith("redraw: "), last
    return json.loads(last[len("redraw: "):])


print("== Architect: campus -> scene_patch")
game = Game(registry=atm10_like())
arch = new_architect("camp1", game)
out = arch.run_local("campus", {"area": "base", "kit": "hextech", "origin": ORIGIN, "wings": WINGS, "home": True})
rep = json.loads(out)
n_campus = len(game.sets())
check("campus sent every ghost once", n_campus == len(rep["ghosts"]) and n_campus >= 10, (n_campus, len(rep["ghosts"])))
check("campus reply carries the scene: id, node ids, how to attach",
      rep["scene"]["id"] == "base" and {"hub", "tower", "wing_storage", "wing_tech"} <= set(rep["scene"]["nodes"])
      and "scene_patch" in rep["scene"]["how"] and "roof_deck" in rep["scene"]["how"] and "wall:south" in rep["scene"]["how"],
      rep.get("scene"))
check("scene.json saved next to the session, tiny", arch.scene_file.exists() and arch.scene_file.stat().st_size < 50_000,
      arch.scene_file.stat().st_size if arch.scene_file.exists() else None)
check("saved scene origin is the campus origin, ground at 0", json.loads(arch.scene_file.read_text("utf-8"))["origin"] == ORIGIN)
check("the scene is active (no scene_set needed)", arch._scene is not None and arch._last_scene_compile is not None
      and all(not g["emit"] for g in arch._last_scene_compile.ghosts))
sw = next(r for r in rep["ghosts"] if r["id"] == "base/wing_storage")
check("scene anchors agree with the campus report: scene roof_deck is inside the wing's world box",
      all(sw["world_min"][i] <= arch._last_scene_compile.ghost("wing_storage")["anchors"]["roof_deck"]["min"][i]
          and arch._last_scene_compile.ghost("wing_storage")["anchors"]["roof_deck"]["max"][i] <= sw["world_max"][i]
          for i in range(3)))
game.calls.clear()
t0 = time.time()
out = arch.run_local("scene_patch", {"ops": PATCH})
dt = time.time() - t0
rd = redraw(out)
check("scene_patch sends ONLY the 3 attached ghosts", game.sets() == ["base/" + i for i in NEW] and game.clears() == [],
      (game.sets(), game.clears()))
check("redraw summary: 3 set, 0 keep (anchors are not ghosts), 0 clear, no warnings",
      rd["set"] == ["base/" + i for i in NEW] and rd["keep"] == 0 and rd["clear"] == [] and "warnings" not in rd, rd)
check("0 floaters through the live registry", arch._last_scene_compile.floating == [])
check("describe lists the campus anchors and the new nodes", all(f"- {n} [" in out for n in ["hub", "wing_storage"] + NEW)
      and "already in the world" in out and len(out) < 6000, len(out))
check(f"scene_patch round trip ({dt * 1000:.0f} ms incl. the mocked registry)", dt < 2, dt)
saved = json.loads(arch.scene_file.read_text("utf-8"))
check("saved scene now has anchors + 3 attached nodes, still tiny", [n["id"] for n in saved["nodes"]][-3:] == NEW
      and arch.scene_file.stat().st_size < 50_000, arch.scene_file.stat().st_size)
print(f"     scene.json after patch: {arch.scene_file.stat().st_size} bytes, {len(saved['nodes'])} nodes")
check("guard knows the 3 new ghosts", {"base/" + i for i in NEW} <= set(arch.guard.cells))

print("== Architect: fresh session on the same dir (--iterate)")
game2 = Game(registry=atm10_like())
game2.ghosts = dict(game.ghosts)  # the world still has everything
arch2 = new_architect("camp1", game2)
out = arch2.run_local("scene_patch", {"ops": [{"op": "patch_node", "id": "spire_s", "patch": {"params": {"h": 20}}}]})
rd = redraw(out)
check("iterate: only the spire is re-sent, no campus ghost, no anchor", game2.sets() == ["base/spire_s"]
      and game2.clears() == [], (game2.sets(), game2.clears()))
check("iterate: 0 floaters, spire grew", arch2._last_scene_compile.floating == []
      and arch2._last_scene_compile.ghost("spire_s")["bounds"]["size"][1] > 17, rd)
check("iterate: moving a campus anchor's neighbour is not needed: set == [spire]", rd["set"] == ["base/spire_s"], rd)
game3 = Game(registry=atm10_like())  # the game lost its ghosts (restart): re-send what the scene owns, nothing else
arch3 = new_architect("camp1", game3)
out = arch3.run_local("scene_patch", {"ops": [{"op": "patch_node", "id": "cpu_s", "patch": {"attach": {"align": "min"}}}]})
rd = redraw(out)
check("restart: re-sends the 3 attached ghosts (the campus ghosts are not the scene's to re-send)",
      sorted(game3.sets()) == sorted("base/" + i for i in NEW), game3.sets())
check("restart: anchors never appear in the redraw set", not any(i in rd["set"] for i in ("base/hub", "base/wing_storage")), rd)

print("== Architect: campus twice replaces the scene, bad scene never breaks the tool")
game4 = Game(registry=atm10_like())
arch4 = new_architect("camp2", game4)
arch4.run_local("campus", {"area": "a1", "kit": "gothic", "origin": [0, 64, 0], "wings": WINGS, "home": True,
                           "layout": "cloister"})
out2 = json.loads(arch4.run_local("campus", {"area": "a2", "kit": "steampunk", "origin": [500, 64, 0], "wings": WINGS,
                                             "home": True, "layout": "spine"}))
check("second campus becomes the active scene (spine: no meta)", arch4._scene.id == "a2"
      and json.loads(arch4.scene_file.read_text("utf-8"))["id"] == "a2" and out2["scene"]["id"] == "a2"
      and "replaced_scene" not in out2["scene"], out2["scene"])
orig = scene_ir.from_campus_ghosts


def boom(*a, **k):
    raise RuntimeError("boom")


scene_ir.from_campus_ghosts = boom
out3 = json.loads(arch4.run_local("campus", {"area": "a3", "kit": "hextech", "origin": [900, 64, 0], "wings": WINGS}))
scene_ir.from_campus_ghosts = orig
check("a failing scene bridge does not break the campus tool (no scene key, old scene kept)",
      "scene" not in out3 and len(out3["ghosts"]) >= 10 and arch4._scene.id == "a2")

print(f"\n{'FAILED: ' + str(failed) if failed else 'all checks passed'}")
sys.exit(1 if failed else 0)
