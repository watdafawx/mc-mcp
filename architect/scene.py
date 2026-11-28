"""Declarative scene graph IR + compiler for the architect (design: docs/SCENE_GRAPH_DESIGN.md).

A Scene is plain JSON: a site origin, a style kit (+ role overrides) and a flat list of nodes. Each node names a
generator (structure, platform, bridge, slope, spire, shape, multiblock, boxes, motif) and its params, and is placed
either absolutely (`at`, scene-local) or by attaching to a named anchor of another node:

    {"id": "dish", "kind": "shape", "params": {"shape": "dome", "r": 3, "block": "$glass"},
     "attach": {"target": "wing_create", "surface": "roof_deck", "align": "center", "offset": [0, 0, 0]}}

so the model never does world arithmetic. compile() runs the generators (pure Python, deterministic, no Minecraft),
solves the attachments, and returns one ghost spec per node ({id, origin, palette, boxes, blocks, bounds, anchors})
plus checks (floating nodes, overlaps, blocks the pack lacks, playability.py walk-in/floors/pads/lighting score) and a
compact describe() for the model.
"$role" strings in params are replaced with the resolved kit block ("$trim[axis=y]" keeps the state).
apply_patch() edits a scene with set_node / add_node / patch_node / remove_node / set_palette / set_scene ops;
CompileResult.diff() says which ghosts to redraw. `motif` nodes are the motifs.py set pieces (clock, porch, crane, ...),
oriented and sized from the anchor they attach to; from_design_spec() turns a design.py spec into a Scene;
from_campus_ghosts() turns a campus.build() ghost list into `anchor` nodes (hub, tower, wing_*, ...: their faces, no
blocks) so scene_patch can attach details to a campus that is already in the world.
"""
from __future__ import annotations

import copy
import difflib
import hashlib
import inspect
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shapes  # noqa: E402  (before massing: shapes imports massing at its end)
import massing  # noqa: E402
import interiors  # noqa: E402
import multiblocks  # noqa: E402
import palettes  # noqa: E402
import motifs  # noqa: E402
import cohesion  # noqa: E402
import playability  # noqa: E402

VERSION = 1
KINDS = ("structure", "platform", "bridge", "slope", "spire", "shape", "multiblock", "boxes", "motif", "anchor")
MASSING = {"structure": massing.structure, "platform": massing.platform, "bridge": massing.bridge,
           "slope": massing.slope, "spire": massing.spire}
DEFAULT_TAG = {"structure": "volume", "platform": "platform", "bridge": "part", "slope": "part", "spire": "part",
               "shape": "part", "multiblock": "multiblock", "boxes": "prop", "motif": "motif", "anchor": "anchor"}
# anchor nodes: blocks that already exist in the world (a campus ghost) seen as bounds + named faces. They emit no ghost.
FACE_NORMAL = {"top": (0, 1, 0), "roof_deck": (0, 1, 0), "floor": (0, 1, 0), "bottom": (0, -1, 0), "ground": (0, 0, 0),
               "center": (0, 0, 0), "interior": (0, 0, 0), "wall:north": (0, 0, -1), "wall:south": (0, 0, 1),
               "wall:east": (1, 0, 0), "wall:west": (-1, 0, 0)}
SUPPORT_FACES = ("top", "roof_deck", "floor", "bottom", "ground", "wall:north", "wall:south", "wall:east", "wall:west")
NODE_KEYS = ("id", "kind", "tag", "at", "attach", "kit", "roles", "params", "anchors", "floating")
SCENE_KEYS = ("version", "id", "origin", "kit", "roles", "ground_y", "nodes")
ATTACH_KEYS = ("target", "surface", "align", "align_y", "offset", "side", "clip")
ALIGN = ("center", "min", "max")
SIDES = {"north": (0, 0, -1), "south": (0, 0, 1), "east": (1, 0, 0), "west": (-1, 0, 0)}
SIDE_ALIAS = {"n": "north", "s": "south", "e": "east", "w": "west"}
SURFACE_ALIAS = {"roof": "roof_deck", "deck": "roof_deck", "centre": "center"}
BIG = 250_000  # boxes bigger than this are not expanded (bounds only, treated as supported)
N6 = ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))
AIR = palettes.AIR

HELP = """Scene nodes: {id, kind, params, at:[x,y,z] | attach:{target, surface, align, offset, side, clip}, kit?, roles?, tag?}.
kinds: structure | platform | bridge | slope | spire (massing styled volumes), shape (params.parts=[...] or
params.shape=<kind>), multiblock (params.kind=<crafting_cpu|controller_frame|...>), boxes (params palette/boxes/blocks),
motif (params.motif=<clock|gear|porch|blade_sign|balcony|smokestack|pipe_rack|timber_frame|pagoda|crane|water_tank|
landing_pad>, size?, pos?, level?: attach wall motifs to wall:<side> / door:<side>, roof motifs to roof_deck / top;
side, wall length and roof size come from the anchor),
anchor (existing blocks, e.g. a campus wing: params.bounds=[x0,y0,z0,x1,y1,z1] + params.faces={name: box}; emits nothing,
other nodes attach to its faces and count as supported by them; from_campus_ghosts() makes these).
"$role" in params = the kit block for that role ("$glass", "$trim[axis=y]").
Anchors on every node: top, bottom, ground, center, interior, roof_deck, floor, wall:north|south|east|west;
structures add floor[i] (per storey), door:<side>, pad[i] (ground-floor rooms of params.program[0]).
attach puts the child against the surface: on a face it sits outside it (side=inside: just inside it); on the
other axes align=center|min|max (str = x and z; dict {x,y,z} per axis; y defaults to min); offset [dx,dy,dz] last.
On a structure, `top` is what you stand on: the child rests on the highest block under it (the deck of a flat roof).
clip: true drops the child's blocks that fall inside its target (motifs clip by default: the facade wins)."""


class SceneError(ValueError):
    """A scene that cannot be parsed, patched or compiled. `node` names the node at fault when there is one."""

    def __init__(self, msg, node: str | None = None):
        super().__init__(msg)
        self.node = node


# ------------------------------------------------------------------------------------------ small helpers

def _int(v, what):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not v.is_integer()):
        raise SceneError(f"{what}: expected an integer, got {v!r}")
    return int(v)


def _vec(v, what):
    if not isinstance(v, (list, tuple)) or len(v) != 3:
        raise SceneError(f"{what}: expected [x, y, z], got {v!r}")
    return [_int(a, what) for a in v]


def _suggest(word, options):
    near = difflib.get_close_matches(str(word), list(options), n=1)
    return f" (did you mean {near[0]!r}?)" if near else ""


def _unknown_keys(d, allowed, what):
    bad = [k for k in d if k not in allowed]
    if bad:
        raise SceneError(f"{what}: unknown key {bad[0]!r}{_suggest(bad[0], allowed)}; allowed: {list(allowed)}")


def _anchor(lo, hi, normal, label=None):
    a = {"min": [int(v) for v in lo], "max": [int(v) for v in hi], "normal": [int(v) for v in normal]}
    if label:
        a["label"] = label
    return a


def _shift(a, d):
    out = dict(a)
    out["min"] = [a["min"][i] + d[i] for i in range(3)]
    out["max"] = [a["max"][i] + d[i] for i in range(3)]
    return out


def canon_surface(name: str) -> str:
    """'wall:n' -> 'wall:north', 'pad:0' -> 'pad[0]', 'roof' -> 'roof_deck'."""
    s = str(name).strip().lower().replace(" ", "")
    s = SURFACE_ALIAS.get(s, s)
    head, sep, tail = s.partition(":")
    if sep and tail.isdigit():
        return f"{head}[{tail}]"
    if sep and head in ("wall", "door"):
        return f"{head}:{SIDE_ALIAS.get(tail, tail)}"
    return s


def _merge_patch(target, patch):
    """RFC 7386 JSON merge patch: dicts merge, None deletes, anything else replaces."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = dict(target) if isinstance(target, dict) else {}
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = _merge_patch(out.get(k), v)
    return out


def _norm_attach(a, nid):
    if a is None:
        return None
    if isinstance(a, str):  # shorthand "hub.roof_deck"
        t, sep, s = a.partition(".")
        if not sep:
            raise SceneError(f"node {nid!r}: attach shorthand must be 'target.surface', got {a!r}")
        a = {"target": t, "surface": s}
    if not isinstance(a, dict):
        raise SceneError(f"node {nid!r}: attach must be an object, got {a!r}")
    _unknown_keys(a, ATTACH_KEYS, f"node {nid!r} attach")
    t, s = a.get("target"), a.get("surface")
    if not isinstance(t, str) or not t:
        raise SceneError(f"node {nid!r}: attach.target must be a node id")
    if not isinstance(s, str) or not s:
        raise SceneError(f"node {nid!r}: attach.surface must be an anchor name (e.g. roof_deck, wall:north)")
    al = a.get("align", "center")
    if isinstance(al, dict):
        _unknown_keys(al, ("x", "y", "z"), f"node {nid!r} attach.align")
        vals = list(al.values())
        al = {k: al[k] for k in ("x", "y", "z") if k in al}
    else:
        vals = [al]
    for v in vals + ([a["align_y"]] if a.get("align_y") is not None else []):
        if v not in ALIGN:
            raise SceneError(f"node {nid!r}: align {v!r} must be one of {list(ALIGN)}")
    side = a.get("side", "outside")
    if side not in ("outside", "inside"):
        raise SceneError(f"node {nid!r}: attach.side must be outside or inside, got {side!r}")
    out = {"target": t, "surface": canon_surface(s), "align": al,
           "offset": _vec(a.get("offset", [0, 0, 0]), f"node {nid!r} attach.offset"), "side": side}
    if a.get("align_y") is not None:
        out["align_y"] = a["align_y"]
    if a.get("clip") is not None:
        if not isinstance(a["clip"], bool):
            raise SceneError(f"node {nid!r}: attach.clip must be true or false, got {a['clip']!r}")
        out["clip"] = a["clip"]
    return out


def _attach_to_dict(a):
    out = {"target": a["target"], "surface": a["surface"]}
    if a["align"] != "center":
        out["align"] = copy.deepcopy(a["align"])
    if "align_y" in a:
        out["align_y"] = a["align_y"]
    if a["offset"] != [0, 0, 0]:
        out["offset"] = list(a["offset"])
    if a["side"] != "outside":
        out["side"] = a["side"]
    if "clip" in a:
        out["clip"] = a["clip"]
    return out


# ------------------------------------------------------------------------------------------ IR

@dataclass
class Node:
    id: str
    kind: str
    params: dict = field(default_factory=dict)
    at: list | None = None
    attach: dict | None = None
    kit: str | None = None
    roles: dict = field(default_factory=dict)
    tag: str | None = None
    anchors: dict = field(default_factory=dict)  # custom anchors, node-local {name: {min, max, normal}}
    floating: bool = False  # allowed to float (airship, hanging sign): skips the floating check

    @classmethod
    def from_dict(cls, d: dict) -> "Node":
        if not isinstance(d, dict):
            raise SceneError(f"node must be an object, got {d!r}")
        nid = d.get("id")
        if not isinstance(nid, str) or not nid.strip() or any(c in nid for c in "/ \t\n"):
            raise SceneError(f"node id must be a non-empty string without '/' or spaces, got {nid!r}")
        _unknown_keys(d, NODE_KEYS, f"node {nid!r}")
        kind = d.get("kind")
        if kind not in KINDS:
            raise SceneError(f"node {nid!r}: kind {kind!r}{_suggest(kind, KINDS)} must be one of {list(KINDS)}")
        params = copy.deepcopy(d.get("params") or {})
        if not isinstance(params, dict):
            raise SceneError(f"node {nid!r}: params must be an object")
        kit = d.get("kit")
        roles = copy.deepcopy(d.get("roles") or {})
        if kind in MASSING:  # kit/roles belong on the node (the palette resolver feeds them); lift them out of params
            if "kit" in params:
                pk = params.pop("kit")
                if kit is not None and pk != kit:
                    raise SceneError(f"node {nid!r}: kit given twice ({kit!r} and params.kit {pk!r})")
                kit = pk
            if isinstance(params.get("roles"), dict):
                roles = {**params.pop("roles"), **roles}
        if kit is not None and kit not in palettes.list_kits():
            raise SceneError(f"node {nid!r}: unknown kit {kit!r}{_suggest(kit, palettes.list_kits())}")
        if kind == "motif":
            _check_motif_params(params, nid)
        if not isinstance(roles, dict):
            raise SceneError(f"node {nid!r}: roles must be an object")
        at = _vec(d["at"], f"node {nid!r} at") if d.get("at") is not None else None
        attach = _norm_attach(d.get("attach"), nid)
        if at is not None and attach is not None:
            raise SceneError(f"node {nid!r}: give either at or attach (use attach.offset to nudge)")
        anchors = {}
        for name, a in (d.get("anchors") or {}).items():
            if not isinstance(a, dict):
                raise SceneError(f"node {nid!r}: anchor {name!r} must be {{min, max, normal}}")
            _unknown_keys(a, ("min", "max", "normal", "label"), f"node {nid!r} anchor {name!r}")
            lo, hi = _vec(a.get("min"), f"anchor {name} min"), _vec(a.get("max", a.get("min")), f"anchor {name} max")
            anchors[canon_surface(name)] = _anchor([min(lo[i], hi[i]) for i in range(3)],
                                                   [max(lo[i], hi[i]) for i in range(3)],
                                                   _vec(a.get("normal", [0, 0, 0]), f"anchor {name} normal"),
                                                   a.get("label"))
        tag = d.get("tag")
        if tag is not None and not isinstance(tag, str):
            raise SceneError(f"node {nid!r}: tag must be a string")
        return cls(id=nid, kind=kind, params=params, at=at, attach=attach, kit=kit, roles=roles, tag=tag,
                   anchors=anchors, floating=bool(d.get("floating", False)))

    def to_dict(self) -> dict:
        out: dict = {"id": self.id, "kind": self.kind}
        if self.tag:
            out["tag"] = self.tag
        if self.at is not None:
            out["at"] = list(self.at)
        if self.attach is not None:
            out["attach"] = _attach_to_dict(self.attach)
        if self.kit is not None:
            out["kit"] = self.kit
        if self.roles:
            out["roles"] = copy.deepcopy(self.roles)
        out["params"] = copy.deepcopy(self.params)
        if self.anchors:
            out["anchors"] = copy.deepcopy(self.anchors)
        if self.floating:
            out["floating"] = True
        return out


@dataclass
class Scene:
    id: str = "scene"
    origin: list = field(default_factory=lambda: [0, 0, 0])
    kit: str = "station_white"
    roles: dict = field(default_factory=dict)
    nodes: list = field(default_factory=list)
    ground_y: int = 0  # scene-local y of the ground: a node with a block at or below it stands on its own

    # ---- (de)serialisation

    @classmethod
    def from_dict(cls, d: dict) -> "Scene":
        if not isinstance(d, dict):
            raise SceneError("scene must be an object")
        _unknown_keys(d, SCENE_KEYS, "scene")
        if d.get("version", VERSION) != VERSION:
            raise SceneError(f"scene version {d.get('version')} not supported (this is {VERSION})")
        sid = d.get("id", "scene")
        if not isinstance(sid, str) or not sid or any(c in sid for c in "/ \t\n"):
            raise SceneError(f"scene id must be a non-empty string without '/' or spaces, got {sid!r}")
        kit = d.get("kit", "station_white")
        if kit not in palettes.list_kits():
            raise SceneError(f"scene: unknown kit {kit!r}{_suggest(kit, palettes.list_kits())}; "
                             f"one of {palettes.list_kits()}")
        roles = copy.deepcopy(d.get("roles") or {})
        if not isinstance(roles, dict):
            raise SceneError("scene: roles must be an object")
        nodes = [Node.from_dict(n) for n in (d.get("nodes") or [])]
        seen = set()
        for n in nodes:
            if n.id in seen:
                raise SceneError(f"duplicate node id {n.id!r}")
            seen.add(n.id)
        return cls(id=sid, origin=_vec(d.get("origin", [0, 0, 0]), "scene origin"), kit=kit, roles=roles,
                   nodes=nodes, ground_y=_int(d.get("ground_y", 0), "scene ground_y"))

    def to_dict(self) -> dict:
        out = {"version": VERSION, "id": self.id, "origin": list(self.origin), "kit": self.kit}
        if self.roles:
            out["roles"] = copy.deepcopy(self.roles)
        if self.ground_y:
            out["ground_y"] = self.ground_y
        out["nodes"] = [n.to_dict() for n in self.nodes]
        return out

    @classmethod
    def from_json(cls, text: str) -> "Scene":
        return cls.from_dict(json.loads(text))

    def to_json(self, indent: int | None = 1) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    def copy(self) -> "Scene":
        return Scene.from_dict(self.to_dict())

    # ---- graph

    def index(self) -> dict[str, Node]:
        return {n.id: n for n in self.nodes}

    def get(self, nid: str) -> Node:
        for n in self.nodes:
            if n.id == nid:
                return n
        ids = [n.id for n in self.nodes]
        raise SceneError(f"no node {nid!r}{_suggest(nid, ids)}; nodes: {ids}")

    def children(self, nid: str) -> list[str]:
        return [n.id for n in self.nodes if n.attach and n.attach["target"] == nid]

    def dependents(self, nid: str) -> list[str]:
        """Every node attached to nid directly or through other nodes, in scene order."""
        out, todo = set(), [nid]
        while todo:
            cur = todo.pop()
            for c in self.children(cur):
                if c not in out and c != nid:
                    out.add(c)
                    todo.append(c)
        return [n.id for n in self.nodes if n.id in out]

    def order(self) -> list[str]:
        """Node ids with every attach target before its children. Raises on a missing target or a cycle."""
        idx = self.index()
        state: dict[str, int] = {}
        out: list[str] = []

        def visit(nid, path):
            st = state.get(nid)
            if st == 2:
                return
            if st == 1:
                cyc = path[path.index(nid):] + [nid]
                raise SceneError("attach cycle: " + " -> ".join(cyc))
            state[nid] = 1
            a = idx[nid].attach
            if a:
                t = a["target"]
                if t not in idx:
                    raise SceneError(f"node {nid!r} attaches to unknown node {t!r}{_suggest(t, idx)}; "
                                     f"nodes: {list(idx)}")
                visit(t, path + [nid])
            state[nid] = 2
            out.append(nid)

        for n in self.nodes:
            visit(n.id, [])
        return out

    def validate(self) -> None:
        self.order()

    # ---- patches

    def apply_patch(self, ops) -> dict:
        """Apply edit ops atomically (all or nothing). Returns {changed, removed, dirty}: dirty = changed nodes plus
        everything attached to them (their position may move). CompileResult.diff() gives the exact redraw set.
        ops: one op or a list of
          {"op": "set_node", "node": {...}}                  add or replace a node (keeps its list position)
          {"op": "add_node", "node": {...}}                  add; error if the id exists
          {"op": "patch_node", "id": "x", "patch": {...}}    JSON merge patch on the node dict (null deletes a key)
          {"op": "remove_node", "id": "x", "orphans": "error|remove|pin"}
               nodes attached to x: error (default), remove them too, or pin them where they are now (at = origin)
          {"op": "set_palette", "kit": "gothic", "roles": {"glass": "...", "trim": null}, "id": "x"?, "replace_roles": false}
               scene palette, or one node's palette with id; roles merge (null deletes) unless replace_roles
          {"op": "set_scene", "origin": [x, y, z], "ground_y": 0}"""
        if isinstance(ops, dict):
            ops = [ops]
        if not isinstance(ops, list):
            raise SceneError("patch must be an op object or a list of ops")
        work = self.copy()
        changed: list[str] = []
        removed: list[str] = []
        for i, op in enumerate(ops):
            try:
                work._apply_one(op, changed, removed)
            except SceneError as e:
                name = op.get("op") if isinstance(op, dict) else op
                raise SceneError(f"patch op {i} ({name}): {e}") from None
        work.validate()
        self.id, self.origin, self.kit, self.roles = work.id, work.origin, work.kit, work.roles
        self.nodes, self.ground_y = work.nodes, work.ground_y
        ids = [n.id for n in self.nodes]
        dirty = set(c for c in changed if c in ids)
        for c in list(dirty):
            dirty.update(self.dependents(c))
        return {"changed": [i for i in ids if i in set(changed)], "removed": removed,
                "dirty": [i for i in ids if i in dirty]}

    def _replace(self, node: Node, must_exist: bool | None):
        for i, n in enumerate(self.nodes):
            if n.id == node.id:
                if must_exist is False:
                    raise SceneError(f"node {node.id!r} already exists (use set_node or patch_node)")
                self.nodes[i] = node
                return
        if must_exist:
            raise SceneError(f"no node {node.id!r}")
        self.nodes.append(node)

    def _apply_one(self, op, changed, removed):
        if not isinstance(op, dict) or "op" not in op:
            raise SceneError(f"op must be an object with 'op', got {op!r}")
        kind = op["op"]
        if kind in ("set_node", "add_node"):
            _unknown_keys(op, ("op", "node"), kind)
            node = Node.from_dict(op.get("node"))
            self._replace(node, False if kind == "add_node" else None)
            changed.append(node.id)
        elif kind == "patch_node":
            _unknown_keys(op, ("op", "id", "patch"), kind)
            cur = self.get(op.get("id"))
            patch = op.get("patch")
            if not isinstance(patch, dict):
                raise SceneError("patch must be an object (JSON merge patch)")
            merged = _merge_patch(cur.to_dict(), patch)
            if merged.get("id") != cur.id:
                raise SceneError("patch_node cannot change the id (remove_node + set_node)")
            if "at" in patch and patch["at"] is not None and "attach" not in patch:
                merged.pop("attach", None)  # moving to an absolute spot detaches
            if "attach" in patch and patch["attach"] is not None and "at" not in patch:
                merged.pop("at", None)
            self._replace(Node.from_dict(merged), True)
            changed.append(cur.id)
        elif kind == "remove_node":
            _unknown_keys(op, ("op", "id", "orphans"), kind)
            nid = self.get(op.get("id")).id
            orphans = op.get("orphans", "error")
            deps = self.dependents(nid)
            if deps and orphans == "error":
                raise SceneError(f"node {nid!r} has attached nodes {deps}; pass orphans: remove | pin")
            if orphans not in ("error", "remove", "pin"):
                raise SceneError(f"orphans must be error, remove or pin, got {orphans!r}")
            gone = {nid}
            if orphans == "remove":
                gone.update(deps)
            elif deps:
                res = self.compile()  # positions don't depend on the registry
                for c in self.children(nid):
                    n = self.get(c)
                    n.at, n.attach = list(res.local_origin[c]), None
                    changed.append(c)
            self.nodes = [n for n in self.nodes if n.id not in gone]
            removed.extend(i for i in [nid] + deps if i in gone)
        elif kind == "set_palette":
            _unknown_keys(op, ("op", "id", "kit", "roles", "replace_roles"), kind)
            target = self.get(op["id"]) if op.get("id") is not None else self
            if "kit" in op:
                k = op["kit"]
                if k is None and target is self:
                    raise SceneError("the scene needs a kit")
                if k is not None and k not in palettes.list_kits():
                    raise SceneError(f"unknown kit {k!r}{_suggest(k, palettes.list_kits())}")
                target.kit = k
            if "roles" in op:
                r = op["roles"] or {}
                if not isinstance(r, dict):
                    raise SceneError("roles must be an object")
                base = {} if op.get("replace_roles") else target.roles
                target.roles = {k: v for k, v in _merge_patch(base, r).items() if v is not None}
                for k, v in target.roles.items():
                    palettes.as_chain(v, f"role {k}")
            if target is self:
                changed.extend(n.id for n in self.nodes if n.kit is None)
            else:
                changed.append(target.id)
        elif kind == "set_scene":
            _unknown_keys(op, ("op", "origin", "ground_y", "id"), kind)
            if "origin" in op:
                self.origin = _vec(op["origin"], "origin")
            if "ground_y" in op:
                self.ground_y = _int(op["ground_y"], "ground_y")
            if "id" in op:
                self.id = Scene.from_dict({"id": op["id"], "kit": self.kit}).id
            changed.extend(n.id for n in self.nodes)
        else:
            raise SceneError(f"unknown op {kind!r}{_suggest(kind, OPS)}; one of {list(OPS)}")

    # ---- compile

    def compile(self, available_blocks=None, on_missing: str = "report") -> "CompileResult":
        """Run every node's generator, solve attachments, check the result.
        available_blocks: None (preferred blocks), "vanilla", a registry_blocks result, or a list of ids.
        on_missing (blocks a generator emits that the registry lacks): report | drop | error."""
        if on_missing not in ("report", "drop", "error"):
            raise SceneError(f"on_missing must be report, drop or error, got {on_missing!r}")
        avail = palettes.normalize_available(available_blocks)
        order = self.order()
        idx = self.index()
        reports: dict = {}
        missing: dict[str, int] = {}
        geo: dict[str, dict] = {}
        for nid in order:
            n = idx[nid]
            kit = n.kit or self.kit
            over = dict(self.roles) if n.kit is None else {}
            over.update(n.roles)
            key = (kit, json.dumps(over, sort_keys=True))
            if key not in reports:
                try:
                    reports[key] = palettes.resolve_report(kit, avail, over)
                except palettes.PaletteError as e:
                    raise SceneError(f"node {nid!r}: {e}") from None
            K = {r: v["block"] for r, v in reports[key].items()}
            if n.kind == "anchor":  # existing blocks: bounds + faces only, nothing to generate or send
                lo, hi, anchors, info = _gen_anchor(n)
                anchors.update(copy.deepcopy(n.anchors))
                geo[nid] = {"spec": {"palette": {}, "boxes": [], "blocks": []}, "info": info, "cells": {}, "big": [],
                            "lo": lo, "hi": hi, "anchors": anchors, "kit": kit, "fallbacks": [], "full": {},
                            "facade": None, "K": K, "anchor": True}
                continue
            if n.kind == "motif":  # sized and oriented from its target (generated earlier: order puts targets first)
                spec, info, params, extra = _gen_motif(n, kit, K, geo, avail)
            else:
                spec, info, params = _generate(n, kit, K)
                extra = {}
            full, big = _cells(spec, nid)
            if not full and not big:
                raise SceneError(f"node {nid!r} ({n.kind}) produced no blocks")
            lo, hi = _bounds(full, big)  # geometry from the full spec: positions never depend on the pack
            cells = full
            if avail is not None:
                spec = _missing(spec, avail, missing, drop=on_missing == "drop")
                if on_missing == "drop":
                    cells, big = _cells(spec, nid)
            anchors = _box_anchors(lo, hi)
            facade = None
            if n.kind == "structure":
                sa, facade = _structure_geo(params, kit)
                anchors.update(sa)
            elif n.kind == "platform":
                anchors.update(_platform_anchors(cells, K))
            anchors.update(copy.deepcopy(n.anchors))
            geo[nid] = {"spec": spec, "info": info, "cells": cells, "big": big, "lo": lo, "hi": hi,
                        "anchors": anchors, "kit": kit, "fallbacks": palettes.fallbacks(reports[key]),
                        "full": full, "facade": facade, "K": K, **extra}
        if missing and on_missing == "error":
            raise SceneError("blocks not in this pack: " + ", ".join(f"{b} ({c})" for b, c in sorted(missing.items())))
        local_origin: dict[str, list] = {}
        local_anchors: dict[str, dict] = {}
        for nid in order:
            n, g = idx[nid], geo[nid]
            if n.attach:
                a = n.attach
                tA = local_anchors[a["target"]]
                if a["surface"] not in tA:
                    raise SceneError(f"node {nid!r}: {a['target']!r} has no anchor {a['surface']!r}"
                                     f"{_suggest(a['surface'], tA)}; anchors: {anchor_names(tA)}")
                t = a["target"]
                if g.get("rel"):  # motif: generated in its target's own coordinates
                    origin = [local_origin[t][i] + a["offset"][i] for i in range(3)]
                else:
                    origin = _place(g["lo"], g["hi"], tA[a["surface"]], a)
                    if a["surface"] == "top" and idx[t].kind == "structure" and _rests(a):
                        origin = _rest_on(origin, g, geo[t], local_origin[t], a)
                if a.get("clip", g.get("clip", False)):
                    _clip(nid, g, origin, geo[t], local_origin[t], t)
            else:
                origin = list(n.at or [0, 0, 0])
            local_origin[nid] = origin
            local_anchors[nid] = {k: _shift(v, origin) for k, v in g["anchors"].items()}
        world_cells = {nid: {(x + local_origin[nid][0], y + local_origin[nid][1], z + local_origin[nid][2])
                             for (x, y, z) in geo[nid]["cells"]} for nid in order}
        floating, overlaps = _checks(self, world_cells, geo, local_origin, local_anchors)
        so = self.origin
        ghosts = []
        for n in self.nodes:
            g, o = geo[n.id], local_origin[n.id]
            wo = [so[i] + o[i] for i in range(3)]
            ghosts.append({
                "id": n.id, "ghost_id": f"{self.id}/{n.id}", "kind": n.kind, "tag": n.tag or DEFAULT_TAG[n.kind],
                "emit": not g.get("anchor"), "kit": g["kit"], "origin": wo, "palette": g["spec"]["palette"],
                "boxes": g["spec"]["boxes"],
                "blocks": g["spec"]["blocks"], "count": len(g["cells"]),
                "bounds": {"min": [wo[i] + g["lo"][i] for i in range(3)], "max": [wo[i] + g["hi"][i] for i in range(3)],
                           "size": [g["hi"][i] - g["lo"][i] + 1 for i in range(3)]},
                "anchors": {k: _shift(v, so) for k, v in local_anchors[n.id].items()},
                "attach": _attach_to_dict(n.attach) if n.attach else None, "info": g["info"],
                "fallbacks": g["fallbacks"]})
        warnings = []
        if floating:
            warnings.append(f"floating (touch nothing and not on the ground): {floating}")
        if missing:
            warnings.append(("dropped" if on_missing == "drop" else "not in this pack") + ": " +
                            ", ".join(sorted(missing)))
        scene_rep = palettes.resolve_report(self.kit, avail, self.roles)
        res = CompileResult(scene_id=self.id, origin=list(so), kit=self.kit,
                            palette={r: v["block"] for r, v in scene_rep.items()},
                            fallbacks=palettes.fallbacks(scene_rep), ghosts=ghosts, order=order,
                            floating=floating, overlaps=overlaps, missing_blocks=dict(sorted(missing.items())),
                            warnings=warnings, local_origin=local_origin, ground_y=so[1] + self.ground_y)
        try:  # walk-in / floors / pads / multiblock access / dark rooms (playability.py): advisory, never fails a compile
            res.playability = playability.check_scene(res)
        except Exception as e:  # noqa: BLE001
            res.playability = playability.PlayabilityReport(score=-1, warnings=[f"check failed: {e}"])
        try:  # 60/30/10 material discipline & facade noise (cohesion.py): advisory, emitted ghosts only
            emitted = [g for g in res.ghosts if g.get("emit", True)]
            if emitted:
                res.cohesion = cohesion.analyze_cohesion(emitted)
        except Exception as e:  # noqa: BLE001
            res.cohesion = cohesion.CohesionReport(score=-1, warnings=[f"check failed: {e}"])
        return res


OPS = ("set_node", "add_node", "patch_node", "remove_node", "set_palette", "set_scene")


# ------------------------------------------------------------------------------------------ generation

def _subst(obj, K, where):
    if isinstance(obj, str) and obj.startswith("$"):
        name, sep, rest = obj[1:].partition("[")
        if name not in K:
            raise SceneError(f"{where}: unknown role ${name}{_suggest(name, K)}; roles: {sorted(K)}")
        return palettes.with_state(K[name], rest[:-1] if sep else None)
    if isinstance(obj, dict):
        return {k: _subst(v, K, where) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_subst(v, K, where) for v in obj]
    return obj


def _check_params(fn, params, where):
    sig = inspect.signature(fn)
    valid = [p for p, v in sig.parameters.items() if v.kind is not inspect.Parameter.VAR_KEYWORD
             and p not in ("kit", "roles")]
    for k in params:
        if k not in valid:
            raise SceneError(f"{where}: unknown param {k!r}{_suggest(k, valid)}; params: {valid}")


def _kit_kw(kit, K, kind):
    """kit/roles kwargs for a massing generator: known kits keep their name (massing has per-kit behaviour)."""
    if kit in massing.KITS:
        return {"kit": kit, "roles": K}
    kw = {"kit": dict(K), "roles": None}
    if kind == "structure":
        kw["roof"] = palettes.kit_info(kit)["meta"].get("roof_default", "flat")
    return kw


def _generate(n: Node, kit: str, K: dict):
    """-> (spec {palette, boxes, blocks} in node-local coords, info, substituted params)."""
    where = f"node {n.id!r} ({n.kind})"
    params = _subst(n.params, K, where)
    try:
        if n.kind in MASSING:
            fn = MASSING[n.kind]
            _check_params(fn, params, where)
            kw = {**_kit_kw(kit, K, n.kind), **params}
            return {"palette": {}, "boxes": [], "blocks": fn(**kw)}, None, params
        if n.kind == "shape":
            if "parts" in params:
                _unknown_keys(params, ("parts",), where)
                parts = params["parts"]
            elif "shape" in params:
                p = dict(params)
                parts = [{"kind": p.pop("shape"), **p}]
            else:
                raise SceneError(f"{where}: params need parts=[{{kind, at, ...}}] or shape=<kind>")
            if not isinstance(parts, list) or not parts:
                raise SceneError(f"{where}: parts must be a non-empty list")
            fixed = []
            for i, p in enumerate(parts):
                if not isinstance(p, dict):
                    raise SceneError(f"{where}: part {i} must be an object")
                p = dict(p)
                if p.get("kind") in MASSING and p.get("kind") != "bridge":
                    _check_params(MASSING[p["kind"]], {k: v for k, v in p.items() if k not in ("kind", "at", "kit", "roles")},
                                  f"{where} part {i}")
                    if "kit" not in p and "roles" not in p:
                        p.update(_kit_kw(kit, K, p["kind"]))
                fixed.append(p)
            blocks, summary = shapes.build(fixed)
            return {"palette": {}, "boxes": [], "blocks": blocks}, {"parts": summary}, params
        if n.kind == "multiblock":
            p = dict(params)
            mk = p.pop("kind", None) or p.pop("type", None)
            if mk is None:
                raise SceneError(f"{where}: params.kind must name the multiblock; one of {sorted(multiblocks.KINDS)}")
            if mk in multiblocks.KINDS:
                _check_params(multiblocks.KINDS[mk], p, where)
            spec = multiblocks.build(mk, **p)
            return ({"palette": dict(spec.get("palette") or {}), "boxes": list(spec.get("boxes") or []),
                     "blocks": list(spec.get("blocks") or [])}, spec.get("info"), params)
        # boxes: raw ghost spec
        _unknown_keys(params, ("palette", "boxes", "blocks"), where)
        pal = params.get("palette") or {}
        if not isinstance(pal, dict):
            raise SceneError(f"{where}: palette must be an object")
        boxes, blocks = params.get("boxes") or [], params.get("blocks") or []
        for b in boxes:
            if not isinstance(b, list) or len(b) < 7 or not all(isinstance(v, int) for v in b[:6]):
                raise SceneError(f"{where}: box must be [x1, y1, z1, x2, y2, z2, key, mode?], got {b!r}")
            if len(b) > 7 and b[7] not in ("fill", "hollow", "walls", "frame"):
                raise SceneError(f"{where}: box mode {b[7]!r} must be fill | hollow | walls | frame")
        for b in blocks:
            if not isinstance(b, list) or len(b) != 4 or not all(isinstance(v, int) for v in b[:3]):
                raise SceneError(f"{where}: block must be [x, y, z, key], got {b!r}")
        return {"palette": dict(pal), "boxes": [list(b) for b in boxes], "blocks": [list(b) for b in blocks]}, None, params
    except SceneError:
        raise
    except (shapes.ShapeError, multiblocks.MultiblockError, palettes.PaletteError, TypeError, ValueError, KeyError) as e:
        raise SceneError(f"{where}: {e}") from None


def _state_of(key, pal):
    s = pal.get(key, key)
    return s if isinstance(s, str) else str(s)


def _is_air(state) -> bool:
    try:
        return palettes.base_id(state) in AIR
    except palettes.PaletteError:
        return False


def _missing(spec, avail, missing, drop):
    """Count entries whose block the registry lacks; with drop, remove them from the spec."""
    pal = spec["palette"]

    def bad(key):
        s = _state_of(key, pal)
        b = palettes.base_id(s)
        return None if b in AIR or b in avail else b

    out = {"palette": pal, "boxes": [], "blocks": []}
    for what, i in (("boxes", 6), ("blocks", 3)):
        for e in spec[what]:
            b = bad(e[i])
            if b:
                missing[b] = missing.get(b, 0) + 1
                if drop:
                    continue
            out[what].append(e)
    return out


def _cells(spec, nid):
    """Filled cells {(x, y, z): state} of a spec (boxes first, then blocks; air carves), plus boxes too big to
    expand [(lo, hi)]."""
    pal = spec["palette"]
    cells: dict = {}
    big = []
    try:
        for b in spec["boxes"]:
            x1, x2 = sorted((int(b[0]), int(b[3])))
            y1, y2 = sorted((int(b[1]), int(b[4])))
            z1, z2 = sorted((int(b[2]), int(b[5])))
            s = _state_of(b[6], pal)
            air = _is_air(s)
            mode = b[7] if len(b) > 7 else "fill"
            if (x2 - x1 + 1) * (y2 - y1 + 1) * (z2 - z1 + 1) > BIG:
                if not air:
                    big.append(((x1, y1, z1), (x2, y2, z2)))
                continue
            for x in range(x1, x2 + 1):
                for y in range(y1, y2 + 1):
                    for z in range(z1, z2 + 1):
                        on = (x in (x1, x2), y in (y1, y2), z in (z1, z2))
                        if (mode == "hollow" and not any(on)) or (mode == "walls" and not (on[0] or on[2])) \
                                or (mode == "frame" and sum(on) < 2):
                            continue
                        if air:
                            cells.pop((x, y, z), None)
                        else:
                            cells[(x, y, z)] = s
        for b in spec["blocks"]:
            s = _state_of(b[3], pal)
            p = (int(b[0]), int(b[1]), int(b[2]))
            if _is_air(s):
                cells.pop(p, None)
            else:
                cells[p] = s
    except (IndexError, TypeError, ValueError) as e:
        raise SceneError(f"node {nid!r}: bad spec entry: {e}") from None
    return cells, big


def _bounds(cells, big):
    pts = list(cells) + [p for bb in big for p in bb]
    return [min(p[i] for p in pts) for i in range(3)], [max(p[i] for p in pts) for i in range(3)]


def _vec6(v, what) -> list:
    if not isinstance(v, (list, tuple)) or len(v) != 6:
        raise SceneError(f"{what}: expected [x0, y0, z0, x1, y1, z1], got {v!r}")
    return [_int(a, what) for a in v]


def _gen_anchor(n: "Node"):
    """kind anchor: params {bounds: [x0,y0,z0,x1,y1,z1], faces?: {top|roof_deck|floor|wall:<side>|...: box}, info?}
    (node-local, like every other node). -> (lo, hi, anchors, info). The bounding-box anchors fill in whatever
    `faces` leaves out; a face box replaces the box anchor of that name (same normal)."""
    where = f"node {n.id!r} (anchor)"
    p = n.params
    _unknown_keys(p, ("bounds", "faces", "info"), where)
    b = _vec6(p.get("bounds"), f"{where} bounds")
    lo, hi = b[:3], b[3:]
    if any(lo[i] > hi[i] for i in range(3)):
        raise SceneError(f"{where}: bounds min must not exceed max, got {b}", n.id)
    anchors = _box_anchors(lo, hi)
    faces = p.get("faces") or {}
    if not isinstance(faces, dict):
        raise SceneError(f"{where}: faces must be an object {{name: [x0,y0,z0,x1,y1,z1]}}", n.id)
    for name, f in faces.items():
        cn = canon_surface(name)
        if cn not in FACE_NORMAL:
            raise SceneError(f"{where}: unknown face {name!r}{_suggest(cn, FACE_NORMAL)}; faces: {list(FACE_NORMAL)}", n.id)
        f = _vec6(f, f"{where} face {name}")
        anchors[cn] = _anchor([min(f[i], f[i + 3]) for i in range(3)], [max(f[i], f[i + 3]) for i in range(3)],
                              FACE_NORMAL[cn])
    info = p.get("info")
    return lo, hi, anchors, info if isinstance(info, str) else None


# ------------------------------------------------------------------------------------------ motifs

MOTIF_ALIAS = {"pipes": "pipe_rack"}
MOTIF_GROUND = ("smokestack",)  # stands on the ground beside a wall (or on a roof deck)
MOTIF_LINE = tuple(sorted(motifs.LINE))  # runs the whole length of a wall
MOTIF_TOP = tuple(sorted(motifs.TOP))  # sits on a roof deck
INDUSTRIAL = ("steampunk", "rust_industrial", "cyber_dark", "station_white", "ae_sky")  # porch default style (design.py)
MOTIF_COMMON = ("motif", "side", "size")
MOTIF_EXTRA = {"clock": ("pos", "level"), "gear": ("pos", "level"), "balcony": ("pos", "level"), "porch": ("pos",),
               "blade_sign": ("pos",), "smokestack": ("pos", "w", "d")}
MOTIF_NEED = {"landing_pad": ">= 13 x 13", "crane": ">= 16 x 11", "water_tank": ">= 11 x 11", "pagoda": ">= 5 x 5",
              "pipe_rack": "a wall >= 6 long", "timber_frame": "a structure wall >= 7 long with piers"}
# vanilla stand-ins for the mod blocks motifs.py hardcodes (used only when the registry lacks them)
MOTIF_SUBST = {"create:mechanical_pump": "minecraft:waxed_cut_copper", "create:industrial_iron_block": "minecraft:iron_block"}
NORMAL_SIDE = {(0, 0, 1): "s", (0, 0, -1): "n", (1, 0, 0): "e", (-1, 0, 0): "w"}


def _motif_fn(m):
    return motifs.WALL.get(m) or motifs.LINE.get(m) or motifs.TOP.get(m)


def _motif_allowed(m) -> list:
    own = [k for k, v in inspect.signature(_motif_fn(m)).parameters.items()
           if k not in ("K", "existing") and v.kind is not inspect.Parameter.VAR_KEYWORD]
    return list(MOTIF_COMMON) + [k for k in own + list(MOTIF_EXTRA.get(m, ())) if k not in MOTIF_COMMON]


def _check_motif_params(params, nid):
    """params.motif names a motifs.ALL entry; every other key is one that motif takes (did-you-mean otherwise)."""
    m = params.get("motif")
    m = MOTIF_ALIAS.get(m, m)
    if m not in motifs.ALL:
        raise SceneError(f"node {nid!r}: unknown motif {m!r}{_suggest(str(m), motifs.ALL)}; motifs: {list(motifs.ALL)}",
                         nid)
    params["motif"] = m
    _unknown_keys(params, _motif_allowed(m), f"node {nid!r} motif {m}")
    side = params.get("side")
    if side is not None and str(side).lower() not in ("n", "s", "e", "w", "north", "south", "east", "west", "top"):
        raise SceneError(f"node {nid!r}: motif side {side!r} must be n|s|e|w (or top)", nid)


def _side_letter(v):
    if v is None:
        return None
    v = str(v).lower()
    return "top" if v == "top" else v[:1]


def _spot(n, hw, pos, al):
    """Index of the motif centre along a wall of n edge cells: pos 0..1, else align center|min|max."""
    lo, hi = hw, n - 1 - hw
    if lo > hi:
        return max(0, (n - 1) // 2)
    if pos is not None:
        want = float(pos) * (n - 1)
    else:
        want = lo if al == "min" else hi if al == "max" else (n - 1) / 2
    return min(max(int(want + 0.5), lo), hi)


def _wall_ctx(tg, surface, anc):
    """Facade frame of a wall anchor: side letter, the u=0 cells in +v order, base y, top y (roof deck), floor
    heights, doorway centres. Structures use their footprint edge row; other nodes the anchor's outer face."""
    s = NORMAL_SIDE.get(tuple(anc["normal"]))
    if s is None:
        return None
    full = SIDE_ALIAS[s]
    fac = tg.get("facade")
    lo, hi = anc["min"], anc["max"]
    if fac:
        cells, y0, top, hs, depth = fac["sides"][s], 0, fac["ry"], fac["hs"], fac["depth"]
    else:
        if s in "sn":
            plane = hi[2] if s == "s" else lo[2]
            cells = [(x, plane) for x in range(lo[0], hi[0] + 1)]
            cells = cells if s == "s" else cells[::-1]
        else:
            plane = hi[0] if s == "e" else lo[0]
            cells = [(plane, z) for z in range(lo[2], hi[2] + 1)]
            cells = cells[::-1] if s == "e" else cells
        y0, top, depth = lo[1], hi[1] + 1, False
        hs = [max(3, top - y0 - 1)]
    ax = 0 if s in "sn" else 1  # which of (x, z) runs along the wall
    doors = []
    names = [surface] if surface.startswith("door:") else [k for k in tg["anchors"] if k.startswith(f"door:{full}")]
    for k in names:
        d = tg["anchors"][k]
        i = 0 if ax == 0 else 2
        mid = (d["min"][i] + d["max"][i]) // 2
        if cells:
            doors.append(min(range(len(cells)), key=lambda j: abs(cells[j][ax] - mid)))
    return {"side": s, "cells": cells, "y0": y0, "H": top - y0, "hs": hs, "depth": depth, "doors": doors}


def _framed(B, side, cell, y0, push=0):
    ax, az = cell
    if push:
        ax, az = motifs.to_world(side, ax, az, push, 0)
    return motifs.frame(B, side, ax, az, y0)


def _proud_hits(B, side, cell, y0, tf):
    """Any cell standing out of the wall (u >= 1) that lands on a block of the target (sill, hood, cornice)."""
    proud = {k: b for k, b in B.items() if k[0] >= 1}
    return any((x, y, z) in tf for x, y, z, _ in _framed(proud, side, cell, y0))


def _motif_wall(m, p, size, ctx, K, kit, al, tf):
    """-> (world-in-target [x, y, z, block], info). Tries sizes / heights until nothing proud hits the facade."""
    side, cells, y0, H, hs = ctx["side"], ctx["cells"], ctx["y0"], ctx["H"], ctx["hs"]
    n = len(cells)
    pos = p.get("pos")
    fn = motifs.WALL[m]

    def pick(cands):  # cands: [(kw, c, yb)] in preference order -> first clean fit, else the first
        first = None
        for kw, c, yb in cands:
            B = fn(K, **kw)
            if first is None:
                first = (B, kw, c, yb)
            if not _proud_hits(B, side, cells[c], y0 + yb, tf):
                return B, kw, c, yb
        return first

    if m in ("clock", "gear"):
        lo_r, hi_r = (2, 6) if m == "clock" else (3, 5)
        rs = [max(lo_r, min(hi_r, _int(p["r"], "r")))] if "r" in p else \
            list(range(max(lo_r, min(hi_r, size or 4)), lo_r - 1, -1))
        lv = p.get("level")
        f = len(hs) - 1 if lv is None else max(0, min(len(hs) - 1, _int(lv, "level")))
        ylo, yhi = 1 + sum(hs[:f]), 1 + sum(hs[:f + 1])
        cands = []
        for r in rs:
            hw, h = motifs.SIZE[m]({"r": r})
            if 2 * hw + 1 > n and r != rs[-1]:
                continue
            for y in range(2, H - h + 1):
                miss = max(ylo - y, y + h - (yhi + 1), 0)  # blocks outside the floor band
                # default (top floor): biggest face first, in the band, else highest; level given: closest to it
                key = (miss, -r, -y) if lv is not None else (-r, miss > 0, y < ylo, -y)
                cands.append((key, ({"r": r}, _spot(n, hw, pos, al), y)))
        cands = [c for _, c in sorted(cands, key=lambda t: t[0])]
        if not cands:  # wall lower than the smallest face: put it as high as it goes
            hw, h = motifs.SIZE[m]({"r": rs[-1]})
            cands = [({"r": rs[-1]}, _spot(n, hw, pos, al), max(1, H - h))]
        B, kw, c, yb = pick(cands)
        info = f"r={kw['r']}"
    elif m == "balcony":
        hws = [max(1, min(3, _int(p["hw"], "hw")))] if "hw" in p else \
            [c["hw"] for c in motifs.candidates("balcony", size)]
        lines = [sum(hs[:k]) for k in range(1, len(hs))]
        lv = p.get("level")
        if lv is not None and 1 <= _int(lv, "level") < len(hs):
            lines = [sum(hs[:_int(lv, "level")])]
        lines = lines or [max(1, hs[0] // 2)]
        B, kw, c, yb = pick([({"hw": hw}, _spot(n, hw, pos, al), yb) for hw in hws for yb in lines])
        info = f"hw={kw['hw']} floor y {yb + 1}"
    elif m == "blade_sign":
        kw0 = {"glyph": p.get("glyph", "H")}
        ys = [y for y in range(3, 9) if y + 7 <= H + 1] or [3]
        B, kw, c, yb = pick([(kw0, _spot(n, 1, pos, al), yb) for yb in ys])
        info = f"glyph {kw['glyph']}"
    elif m == "porch":
        style = p.get("style") or {1: "classic", 2: "industrial"}.get(size) or \
            ("industrial" if kit in INDUSTRIAL else "classic")
        doors = ctx["doors"]
        if doors:
            want = _spot(n, 3, pos, al)
            c = min(doors, key=lambda d: abs(d - want)) if (pos is not None or al != "center") else doors[0]
            info = f"{style}, on the doorway"
        else:
            c = _spot(n, 3, pos, al)
            info = f"{style}, no doorway on this side (add entrances)"
        B, yb = fn(K, style=style), 0
    else:  # smokestack on the ground beside the wall
        h = _int(p["h"], "h") if "h" in p else H + max(4, min(24, size or 6)) + 1
        c = _spot(n, 2, pos, al)
        B = fn(K, h=h)
        push = 1 if ctx["depth"] else 0  # stand clear of the depth pass (skirt, sills, cornice one block out)
        return _framed(B, side, cells[c], y0, push), f"{m} side {side} h={max(8, min(40, h))}"
    return _framed(B, side, cells[c], y0 + yb), f"{m} side {side} {info}"


def _glassy(b) -> bool:
    return bool(b) and ("glass" in b or "pane" in b)


def _motif_line(m, p, ctx, K, tK, tf, avail):
    side, cells, y0 = ctx["side"], ctx["cells"], ctx["y0"]
    n = _int(p["n"], "n") if "n" in p else len(cells)
    hs = [_int(h, "hs") for h in p["hs"]] if "hs" in p else list(ctx["hs"])
    if not cells or not hs or n < 1:
        return [], ""
    ax0, az0 = cells[0]

    def existing(u, vv, y):  # the target's block there (same frame as the motif)
        x, z = motifs.to_world(side, ax0, az0, u, vv)
        return tf.get((x, y0 + y, z))
    if m == "timber_frame":
        B = motifs.timber_frame(tK, n, hs, existing=existing if tf else None)
    else:
        B = motifs.pipe_rack(K, n, hs)
        if avail is not None and "create:fluid_pipe" not in avail:  # vanilla pipe: lightning rods along / up the run
            run = max(3, hs[0] - 1)
            right = motifs.to_world(side, 0, 0, 0, 1)
            facing = {(1, 0): "east", (-1, 0): "west", (0, 1): "south", (0, -1): "north"}[tuple(right)]
            B = {k: ((f"minecraft:lightning_rod[facing={facing}]" if k[2] == run else
                      "minecraft:lightning_rod[facing=up]") if palettes.base_id(b) == "create:fluid_pipe" else b)
                 for k, b in B.items()}
    out = _framed(B, side, (ax0, az0), y0)
    if m in motifs.OVERLAY:  # replace-only: never add to empty cells, never touch glass
        out = [c for c in out if (c[0], c[1], c[2]) in tf and not _glassy(tf[(c[0], c[1], c[2])])]
    return out, f"{m} side {side} n={n}"


def _motif_top(m, p, size, tg, surface, anc, K, al, where):
    """Roof motif over the target's deck rectangle (structure: its footprint bbox, like design.py)."""
    fac = tg.get("facade")
    if fac:
        xs = [x for x, _ in fac["fp"]]
        zs = [z for _, z in fac["fp"]]
        rx0, rx1, rz0, rz1 = min(xs), max(xs), min(zs), max(zs)
        deck = fac["fp"]
    else:
        rx0, rx1, rz0, rz1 = anc["min"][0], anc["max"][0], anc["min"][2], anc["max"][2]
        deck = {(x, z) for x in range(rx0, rx1 + 1) for z in range(rz0, rz1 + 1)}
    W = _int(p["w"], "w") if "w" in p else rx1 - rx0 + 1
    D = _int(p["d"], "d") if "d" in p else rz1 - rz0 + 1

    def corner(lo, hi, n, axis):
        a = al.get(axis, "center") if isinstance(al, dict) else al
        return lo if a == "min" else hi - n + 1 if a == "max" else lo + (hi - lo + 1 - n) // 2
    if m == "smokestack":
        h = _int(p["h"], "h") if "h" in p else max(8, min(40, size or 10))
        cx, cz = corner(rx0, rx1, 5, "x") + 2, corner(rz0, rz1, 5, "z") + 2
        cells = {(x, y, z): b for x, y, z, b in motifs.frame(motifs.smokestack(K, h=h), "s", cx, cz - 3, 0)}
        x0 = z0 = 0
        info = f"h={max(8, min(40, h))}"
    else:
        kw = {k: p[k] for k in ("tiers", "corner", "gap") if k in p}
        if m == "pagoda" and size and "tiers" not in kw:
            kw["tiers"] = size
        if m in ("water_tank", "crane") and size:
            kw["size"] = size
        cells = motifs.TOP[m](K, W, D, **kw)
        if not cells:
            raise SceneError(f"{where}: {m} needs a roof {MOTIF_NEED.get(m, '')}, this one is {W} x {D}")
        x0, z0 = corner(rx0, rx1, W, "x"), corner(rz0, rz1, D, "z")
        if m in motifs.ON_DECK:  # stands on the deck: nothing hangs over the edge of a round / octagon roof
            cells = {k: b for k, b in cells.items() if (x0 + k[0], z0 + k[2]) in deck}
        info = f"{W}x{D}" + "".join(f" {k}={v}" for k, v in kw.items())
    if fac and (fac["roof"] == "flat" or surface == "roof_deck"):
        y0 = fac["ry"] + 1  # first layer above the deck (parapet, vents: clipped)
    elif fac:  # rest on the highest block under the motif
        cm = _colmax(tg)
        ys = [cm[(x0 + x, z0 + z)] for (x, _, z) in cells if (x0 + x, z0 + z) in cm]
        y0 = (max(ys) if ys else anc["max"][1]) + 1
    else:
        y0 = anc["max"][1] + 1
    if fac and fac["roof"] != "flat":
        info += f" (roof {fac['roof']} under it: use roof flat)"
    return [[x0 + x, y0 + y, z0 + z, b] for (x, y, z), b in cells.items()], f"{m} on {surface} {info}"


def _gen_motif(n: Node, kit: str, K: dict, geo: dict, avail):
    """-> (spec, info, params, extra). Attached: generated in the target's node-local frame (extra.rel), so the
    placement is the target's origin (+ attach.offset) and every size / side / height comes from the target."""
    where = f"node {n.id!r} (motif)"
    p = _subst(n.params, K, where)
    _check_motif_params(p, n.id)
    m = p["motif"]
    side = _side_letter(p.get("side"))
    try:
        size = _int(p.get("size") or 0, f"{where} size")
        a = n.attach
        extra = {"clip": m not in motifs.OVERLAY}
        if a:
            t = a["target"]
            tg = geo[t]
            if a["surface"] not in tg["anchors"]:
                raise SceneError(f"node {n.id!r}: {t!r} has no anchor {a['surface']!r}"
                                 f"{_suggest(a['surface'], tg['anchors'])}; anchors: {anchor_names(tg['anchors'])}",
                                 n.id)
            if a["side"] == "inside":
                raise SceneError(f"{where}: attach.side inside is not supported for motifs (they go outside)", n.id)
            anc = tg["anchors"][a["surface"]]
            al = a.get("align", "center")
            extra["rel"] = True
            tf = tg["full"]
            on_top = tuple(anc["normal"]) == (0, 1, 0)
            if m in MOTIF_TOP or (m in MOTIF_GROUND and on_top):
                if not on_top:
                    raise SceneError(f"{where}: {m} sits on a roof: attach it to roof_deck or top, not "
                                     f"{a['surface']}", n.id)
                blocks, info = _motif_top(m, p, size, tg, a["surface"], anc, K, al, where)
            else:
                ctx = _wall_ctx(tg, a["surface"], anc)
                if ctx is None:
                    raise SceneError(f"{where}: {m} goes on a wall: attach it to wall:<side> or door:<side> "
                                     f"(not {a['surface']})", n.id)
                if side not in (None, "top", ctx["side"]):
                    raise SceneError(f"{where}: side {side!r} contradicts {a['surface']} (faces {ctx['side']}); "
                                     f"drop side, the anchor sets it", n.id)
                if not ctx["cells"]:
                    raise SceneError(f"{where}: {t!r} has no straight {SIDE_ALIAS[ctx['side']]} wall for {m}", n.id)
                al_v = al.get("x" if ctx["side"] in "sn" else "z", "center") if isinstance(al, dict) else al
                if m in MOTIF_LINE:
                    blocks, info = _motif_line(m, p, ctx, K, tg["K"], tf, avail)
                    if m in motifs.OVERLAY:
                        extra["overlay"] = t
                else:
                    blocks, info = _motif_wall(m, p, size, ctx, K, kit, al_v, tf)
        else:  # free-standing: its own frame at 0,0,0 (u=0 = the wall layer it would stand against)
            side = side if side in ("n", "s", "e", "w") else "s"
            if m in MOTIF_TOP:
                if "w" not in p or "d" not in p:
                    raise SceneError(f"{where}: {m} needs w and d (or attach it to a roof_deck)", n.id)
                fake = {"facade": None, "anchors": {}}
                anc = {"min": [0, -1, 0], "max": [_int(p["w"], "w") - 1, -1, _int(p["d"], "d") - 1],
                       "normal": [0, 1, 0]}
                blocks, info = _motif_top(m, p, size, fake, "roof_deck", anc, K, "center", where)
            elif m in MOTIF_LINE:
                if "n" not in p:
                    raise SceneError(f"{where}: {m} needs n (or attach it to a wall:<side>)", n.id)
                ctx = {"side": side, "cells": [(0, 0)], "y0": 0, "hs": p.get("hs") or [5]}
                blocks, info = _motif_line(m, p, ctx, K, K, {}, avail)
                if m in motifs.OVERLAY:
                    raise SceneError(f"{where}: {m} paints over an existing wall: attach it to a structure's "
                                     f"wall:<side>", n.id)
            else:
                ctx = {"side": side, "cells": [(0, 0)], "y0": 0, "H": _int(p.get("h", 14), "h"), "hs": [9],
                       "depth": False, "doors": []}
                blocks, info = _motif_wall(m, p, size, ctx, K, kit, "center", {})
    except SceneError as e:
        if e.node is None:
            e.node = n.id
        raise
    except (TypeError, ValueError, KeyError) as e:
        raise SceneError(f"{where}: {e}", n.id) from None
    if not blocks:
        need = MOTIF_NEED.get(m)
        raise SceneError(f"{where}: {m} produced no blocks" + (f" (needs {need})" if need else ""), n.id)
    if avail is not None:  # vanilla stand-ins for the few mod blocks motifs.py hardcodes
        for b in blocks:
            base = palettes.base_id(b[3])
            if base not in avail and base in MOTIF_SUBST:
                b[3] = MOTIF_SUBST[base]
    return {"palette": {}, "boxes": [], "blocks": blocks}, info, p, extra


# ------------------------------------------------------------------------------------------ resting + clipping

def _colmax(tg) -> dict:
    """{(x, z): highest block y} of a node's full (pack-independent) cells, cached on its geo."""
    cm = tg.get("colmax")
    if cm is None:
        cm = {}
        for (x, y, z) in tg["full"]:
            if cm.get((x, z), y - 1) < y:
                cm[(x, z)] = y
        tg["colmax"] = cm
    return cm


def _rests(a) -> bool:
    """attach on `top` with the default vertical placement (no align_y / align.y / side inside)."""
    return a["side"] == "outside" and "align_y" not in a and not (isinstance(a["align"], dict) and "y" in a["align"])


def _rest_on(origin, g, tg, torigin, a) -> list:
    """Drop a child attached to a structure's `top` onto the highest target block under its columns (deck, vents,
    a pitched roof's slope): it rests on the roof instead of hovering at the bounding-box top."""
    cm = _colmax(tg)
    dx, dz = origin[0] - torigin[0], origin[2] - torigin[2]
    ys = [cm[(x + dx, z + dz)] for (x, _, z) in g["full"] if (x + dx, z + dz) in cm]
    if not ys:
        return origin
    out = list(origin)
    out[1] = torigin[1] + max(ys) + 1 - g["lo"][1] + a["offset"][1]
    return out


def _clip(nid, g, origin, tg, torigin, t):
    """attach.clip: drop the child's `blocks` entries that land on a block of its target (the target wins).
    Box entries are never split."""
    d = [origin[i] - torigin[i] for i in range(3)]
    tf = tg["full"]
    hit = {c for c in g["full"] if (c[0] + d[0], c[1] + d[1], c[2] + d[2]) in tf}
    if not hit:
        return
    spec = g["spec"]
    if spec["boxes"]:
        hit -= set(_cells({"palette": spec["palette"], "boxes": spec["boxes"], "blocks": []}, nid)[0])
    if not hit:
        return
    spec["blocks"] = [b for b in spec["blocks"] if (int(b[0]), int(b[1]), int(b[2])) not in hit]
    for c in hit:
        g["full"].pop(c, None)
        g["cells"].pop(c, None)
    g.pop("colmax", None)
    if g["full"]:  # the box anchors follow what is left
        g["lo"], g["hi"] = _bounds(g["full"], g["big"])
        g["anchors"].update(_box_anchors(g["lo"], g["hi"]))
    if not g["full"] and not g["big"]:
        raise SceneError(f"node {nid!r}: every block is inside {t!r} (clip); move it or set attach.clip false", nid)


# ------------------------------------------------------------------------------------------ anchors

def _box_anchors(lo, hi) -> dict:
    """Anchors every node has, from its bounding box (node-local)."""
    x0, y0, z0 = lo
    x1, y1, z1 = hi
    c = [(lo[i] + hi[i]) // 2 for i in range(3)]
    return {
        "top": _anchor([x0, y1, z0], [x1, y1, z1], (0, 1, 0)),
        "roof_deck": _anchor([x0, y1, z0], [x1, y1, z1], (0, 1, 0)),
        "floor": _anchor([x0, y0, z0], [x1, y0, z1], (0, 1, 0)),
        "bottom": _anchor([x0, y0, z0], [x1, y0, z1], (0, -1, 0)),
        "ground": _anchor([x0, y0, z0], [x1, y0, z1], (0, 0, 0)),
        "center": _anchor(c, c, (0, 0, 0)),
        "interior": _anchor(lo, hi, (0, 0, 0)),
        "wall:north": _anchor([x0, y0, z0], [x1, y1, z0], SIDES["north"]),
        "wall:south": _anchor([x0, y0, z1], [x1, y1, z1], SIDES["south"]),
        "wall:west": _anchor([x0, y0, z0], [x0, y1, z1], SIDES["west"]),
        "wall:east": _anchor([x1, y0, z0], [x1, y1, z1], SIDES["east"]),
    }


def _bbox2(cells):
    xs = [p[0] for p in cells]
    zs = [p[1] for p in cells]
    return min(xs), max(xs), min(zs), max(zs)


def _eff_roof(params, kit) -> str:
    """The roof massing.structure really builds (params.roof, else the kit default)."""
    if params.get("roof"):
        return params["roof"]
    if kit in massing.KITS:
        return massing.ROOF_DEFAULT.get(kit, "flat")
    return palettes.kit_info(kit)["meta"].get("roof_default", "flat") if kit else "flat"


def _structure_anchors(params, kit=None) -> dict:
    return _structure_geo(params, kit)[0]


def _structure_geo(params, kit=None):
    """Semantic anchors of massing.structure, from the same footprint maths it uses (node-local), plus the facade
    facts motifs are placed with: {fp, ry, hs, roof, depth, sides: {s|n|e|w: edge cells in +v order}}."""
    sig = inspect.signature(massing.structure)
    b = sig.bind_partial(**{k: v for k, v in params.items() if k in sig.parameters})
    b.apply_defaults()
    p = b.arguments
    fp = massing.footprint(p["shape"], p["w"], p["d"], p["r"], p["r_in"], p["a0"], p["a1"], p["c"], p["cut_w"],
                           p["cut_d"])
    edge = massing.edge
    inner = {q for q in fp if q not in edge(fp)} if (p["ledges"] or p["pillars"]) else fp
    if len(inner) < 4:
        inner = fp
    wall_ring = edge(inner)
    ledged = inner is not fp
    icells = {q for q in inner if q not in wall_ring} or set(inner)
    hs = [max(3, int(h)) for h in p["floor_hs"]] if p["floor_hs"] else [p["floor_h"]] * p["floors"]
    y0s = [1 + sum(hs[:f]) for f in range(len(hs))]
    ry = sum(hs) + 1
    fx0, fx1, fz0, fz1 = _bbox2(fp)
    if p.get("depth"):  # depth.apply() adds outward skirt/cornice 1 block beyond the footprint
        fx0, fx1, fz0, fz1 = fx0 - 1, fx1 + 1, fz0 - 1, fz1 + 1
    ix0, ix1, iz0, iz1 = _bbox2(icells)
    deck = {q for q in inner if q not in edge(inner)} or inner
    dx0, dx1, dz0, dz1 = _bbox2(deck)
    A = {
        "roof_deck": _anchor([dx0, ry, dz0], [dx1, ry, dz1], (0, 1, 0)),
        "floor": _anchor([ix0, 0, iz0], [ix1, 0, iz1], (0, 1, 0)),
        "interior": _anchor([ix0, 1, iz0], [ix1, ry - 1, iz1], (0, 0, 0)),
        # walls span their thickness (outer ring .. inner wall line): outside = against the facade, inside = the room
        "wall:north": _anchor([fx0, 0, fz0], [fx1, ry, max(fz0, iz0 - 1)], SIDES["north"]),
        "wall:south": _anchor([fx0, 0, min(fz1, iz1 + 1)], [fx1, ry, fz1], SIDES["south"]),
        "wall:west": _anchor([fx0, 0, fz0], [max(fx0, ix0 - 1), ry, fz1], SIDES["west"]),
        "wall:east": _anchor([min(fx1, ix1 + 1), 0, fz0], [fx1, ry, fz1], SIDES["east"]),
    }
    for f in range(len(hs)):
        fy = 0 if f == 0 else y0s[f]
        A[f"floor[{f}]"] = _anchor([ix0, fy, iz0], [ix1, fy, iz1], (0, 1, 0))
    roof = _eff_roof(params, kit)
    if roof == "flat":  # standing on a flat roof = standing on the deck (not on the parapet rail or a vent)
        A["top"] = dict(A["roof_deck"])
    sides = {}
    for sd in "snew":  # the u=0 (pier / edge) row of each face, ordered like design._flat_side (+v = right)
        if sd in "sn":
            zz = max(z for _, z in fp) if sd == "s" else min(z for _, z in fp)
            row = sorted((x, z) for x, z in fp if z == zz)
            sides[sd] = row if sd == "s" else row[::-1]
        else:
            xx = max(x for x, _ in fp) if sd == "e" else min(x for x, _ in fp)
            row = sorted((x, z) for x, z in fp if x == xx)
            sides[sd] = row[::-1] if sd == "e" else row
    facade = {"fp": set(fp), "ry": ry, "hs": hs, "roof": roof, "depth": bool(p.get("depth")), "sides": sides,
              "shape": p["shape"]}
    if len(icells) < 9:
        return A, facade
    # doors: the same rows massing._fit cuts (3 wide x 3 high, through the outer ring)
    ents = p["entrances"]
    ents = [ents] if isinstance(ents, str) else list(ents or [])
    keys = {"s": lambda q: q[1], "n": lambda q: -q[1], "e": lambda q: q[0], "w": lambda q: -q[0]}
    seen: dict[str, int] = {}
    for ent in ents:
        side, _, at = str(ent).lower().partition("@")
        side = side[:1]
        if side not in keys:
            continue
        key = keys[side]
        m = max(key(q) for q in wall_ring)
        row = [q for q in wall_ring if key(q) == m]
        other = (lambda q: q[0]) if side in "sn" else (lambda q: q[1])
        mid = int(at) if at.lstrip("-").isdigit() else sorted(other(q) for q in row)[len(row) // 2]
        full = SIDE_ALIAS[side]
        nx, _, nz = SIDES[full]
        wc = m if side in "se" else -m
        outer = wc + (nx + nz if ledged else 0)
        a, b = sorted((wc, outer))  # the doorway through the wall thickness
        if side in "sn":
            lo, hi = [mid - 1, 1, a], [mid + 1, 3, b]
        else:
            lo, hi = [a, 1, mid - 1], [b, 3, mid + 1]
        k = seen.get(full, 0)
        seen[full] = k + 1
        A[f"door:{full}" if k == 0 else f"door:{full}[{k}]"] = _anchor(lo, hi, SIDES[full])
    # pads: ground-floor rooms of program[0], split exactly like interiors.fit_floor
    prog = p["program"]
    first = prog[0] if prog else None
    kinds = [first] if isinstance(first, str) else list(first or [])
    kinds = [k for k in kinds if isinstance(k, str) and k.split(":")[0] in interiors.KINDS]
    if kinds:
        ax, _ = interiors.spine_of(icells)
        for i, seg in enumerate(interiors.split(icells, ax, len(kinds))):
            if seg:
                sx0, sx1, sz0, sz1 = _bbox2(seg)
                A[f"pad[{i}]"] = _anchor([sx0, 0, sz0], [sx1, 0, sz1], (0, 1, 0), kinds[i])
    return A, facade


def _platform_anchors(cells, K) -> dict:
    rail = K.get("rail")
    deck = [p for p, s in cells.items() if s != rail]
    if not deck:
        return {}
    y = max(p[1] for p in deck)
    top = [(p[0], p[2]) for p in deck if p[1] == y]
    x0, x1, z0, z1 = _bbox2(top)
    a = _anchor([x0, y, z0], [x1, y, z1], (0, 1, 0))
    return {"roof_deck": a, "floor": dict(a)}


def _align_of(a, axis):
    al = a.get("align", "center")
    v = al.get(axis) if isinstance(al, dict) else (al if axis != "y" else None)
    if axis == "y" and v is None:
        v = a.get("align_y") or "min"
    return v or "center"


def _place(lo, hi, anc, a) -> list:
    """Origin (scene-local) that puts a child with local bounds lo..hi against anchor anc per attach a."""
    size = [hi[i] - lo[i] for i in range(3)]
    amin, amax, nrm = anc["min"], anc["max"], anc["normal"]
    inside = a.get("side") == "inside"
    want = [0, 0, 0]
    for i, axis in enumerate("xyz"):
        if nrm[i] > 0:
            want[i] = amin[i] - 1 - size[i] if inside else amax[i] + 1
        elif nrm[i] < 0:
            want[i] = amax[i] + 1 if inside else amin[i] - 1 - size[i]
        else:
            al = _align_of(a, axis)
            if al == "min":
                want[i] = amin[i]
            elif al == "max":
                want[i] = amax[i] - size[i]
            else:
                want[i] = amin[i] + (amax[i] - amin[i] - size[i]) // 2
        want[i] += a["offset"][i]
    return [want[i] - lo[i] for i in range(3)]


def anchor_names(anchors: dict) -> str:
    """Compact anchor list: 'roof_deck floor floor[0-2] wall:north|south|east|west pad[0-1] ...'."""
    groups: dict[str, list] = {}
    order: list[str] = []
    for name in anchors:
        if name.endswith("]") and "[" in name:
            head, _, idx = name[:-1].partition("[")
            g = head + "[]"
            item = idx
        elif ":" in name:
            head, _, item = name.partition(":")
            g = head + ":"
        else:
            g, item = name, None
        if g not in groups:
            groups[g] = []
            order.append(g)
        if item is not None:
            groups[g].append(item)
    out = []
    for g in order:
        items = groups[g]
        if g.endswith("[]"):
            nums = sorted(int(i) for i in items if i.isdigit())
            rng = f"{nums[0]}-{nums[-1]}" if nums and nums == list(range(nums[0], nums[-1] + 1)) and len(nums) > 1 \
                else ",".join(items)
            out.append(f"{g[:-2]}[{rng}]")
        elif g.endswith(":"):
            out.append(g + "|".join(items))
        else:
            out.append(g)
    return " ".join(out)


# ------------------------------------------------------------------------------------------ checks

def _near_box(c, lo, hi) -> bool:
    """Is cell c inside the box lo..hi or 6-face adjacent to it (Manhattan distance to the box <= 1)?"""
    return (max(lo[0] - c[0], 0, c[0] - hi[0]) + max(lo[1] - c[1], 0, c[1] - hi[1])
            + max(lo[2] - c[2], 0, c[2] - hi[2])) <= 1


def _touches_anchor(cells, boxes) -> bool:
    """Does any cell touch one of the support boxes? Boxes are first narrowed to those near the cells' bounds."""
    if not cells or not boxes:
        return False
    lo = [min(c[i] for c in cells) - 1 for i in range(3)]
    hi = [max(c[i] for c in cells) + 1 for i in range(3)]
    near = [(a, b) for a, b in boxes if all(a[i] <= hi[i] and b[i] >= lo[i] for i in range(3))]
    return bool(near) and any(_near_box(c, a, b) for c in cells for a, b in near)


def _checks(scene: Scene, world_cells, geo, local_origin, local_anchors=None):
    """floating: nodes not connected (6-face contact or overlap, through other nodes) to one that stands on the
    ground. overlaps: [{a, b, cells}] for node pairs sharing cells. `anchor` nodes (blocks already in the world) are
    supported themselves, and anything touching one of their faces (top, roof_deck, floor, walls, ground) is too."""
    owner: dict = {}
    for nid, cs in world_cells.items():
        for c in cs:
            owner.setdefault(c, []).append(nid)
    adj = {nid: set() for nid in world_cells}
    shared: dict = {}
    for c, ids in owner.items():
        if len(ids) > 1:
            for i, a in enumerate(ids):
                for b in ids[i + 1:]:
                    k = tuple(sorted((a, b)))
                    shared[k] = shared.get(k, 0) + 1
                    adj[a].add(b)
                    adj[b].add(a)
    for nid, cs in world_cells.items():
        for (x, y, z) in cs:
            for dx, dy, dz in N6:
                o = owner.get((x + dx, y + dy, z + dz))
                if o:
                    for m in o:
                        if m != nid:
                            adj[nid].add(m)
    idx = scene.index()
    faces = [(a["min"], a["max"]) for nid, g in geo.items() if g.get("anchor")
             for k, a in (local_anchors or {}).get(nid, {}).items() if k in SUPPORT_FACES]
    seeds = [nid for nid, cs in world_cells.items()
             if idx[nid].floating or geo[nid]["big"] or geo[nid].get("anchor")
             or (geo[nid]["lo"][1] + local_origin[nid][1]) <= scene.ground_y
             or (faces and not geo[nid].get("anchor") and _touches_anchor(cs, faces))]
    seen, todo = set(seeds), list(seeds)
    while todo:
        cur = todo.pop()
        for m in adj[cur]:
            if m not in seen:
                seen.add(m)
                todo.append(m)
    floating = [n.id for n in scene.nodes if n.id not in seen]
    overlay = {tuple(sorted((nid, g["overlay"]))) for nid, g in geo.items() if g.get("overlay")}  # timber_frame: on purpose
    overlaps = [{"a": a, "b": b, "cells": c} for (a, b), c in sorted(shared.items()) if (a, b) not in overlay]
    return floating, overlaps


# ------------------------------------------------------------------------------------------ result

@dataclass
class CompileResult:
    scene_id: str
    origin: list
    kit: str
    palette: dict  # the scene kit, resolved {role: block}
    fallbacks: list  # scene-kit roles that did not get their first choice
    ghosts: list  # one spec per node, in scene order (world coordinates)
    order: list  # attach order
    floating: list
    overlaps: list
    missing_blocks: dict  # block id -> spec entries (only with available_blocks)
    warnings: list
    local_origin: dict = field(default_factory=dict, repr=False)  # scene-local node origins
    ground_y: int | None = None  # world y of the ground (terrain at or below it is solid)
    playability: "playability.PlayabilityReport | None" = field(default=None, repr=False)
    cohesion: "cohesion.CohesionReport | None" = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        return not self.floating

    def ghost(self, nid: str) -> dict:
        for g in self.ghosts:
            if g["id"] == nid or g["ghost_id"] == nid:
                return g
        raise SceneError(f"no ghost {nid!r}; ghosts: {[g['id'] for g in self.ghosts]}")

    def ghost_set_args(self, compact: bool = True, mode: str = "replace") -> list[dict]:
        """One ghost_set argument dict per node. compact: block states move into the palette (short keys)."""
        out = []
        for g in self.ghosts:
            if not g.get("emit", True):  # anchor nodes are already in the world
                continue
            pal, boxes, blocks = dict(g["palette"]), [list(b) for b in g["boxes"]], [list(b) for b in g["blocks"]]
            if compact:
                keys: dict[str, str] = {v: k for k, v in pal.items()}

                def key(s):
                    if s in pal:
                        return s
                    if s not in keys:
                        k = f"_{len(keys)}"
                        while k in pal:
                            k += "_"
                        keys[s] = k
                        pal[k] = s
                    return keys[s]
                boxes = [b[:6] + [key(b[6])] + b[7:] for b in boxes]
                blocks = [b[:3] + [key(b[3])] for b in blocks]
            out.append({"id": g["ghost_id"], "origin": list(g["origin"]), "palette": pal, "boxes": boxes,
                        "blocks": blocks, "mode": mode})
        return out

    def hashes(self) -> dict[str, str]:
        return {g["ghost_id"]: hashlib.sha1(json.dumps([g["origin"], g["palette"], g["boxes"], g["blocks"]],
                                                       sort_keys=True).encode()).hexdigest()
                for g in self.ghosts if g.get("emit", True)}

    def diff(self, prev: "CompileResult | None") -> dict:
        """What to send after an edit: set = ghosts new or changed, clear = ghosts gone, keep = unchanged."""
        cur, old = self.hashes(), prev.hashes() if prev else {}
        return {"set": [g for g in cur if old.get(g) != cur[g]], "clear": [g for g in old if g not in cur],
                "keep": [g for g in cur if old.get(g) == cur[g]]}

    def to_dict(self, blocks: bool = True) -> dict:
        gs = [g if blocks else {k: v for k, v in g.items() if k not in ("palette", "boxes", "blocks")}
              for g in self.ghosts]
        return {"scene": self.scene_id, "origin": self.origin, "kit": self.kit, "palette": self.palette,
                "fallbacks": self.fallbacks, "order": self.order, "ghosts": gs, "floating": self.floating,
                "overlaps": self.overlaps, "missing_blocks": self.missing_blocks, "warnings": self.warnings,
                "playability": self.playability.to_dict() if self.playability else None,
                "cohesion": self.cohesion.to_dict() if self.cohesion else None}

    def describe(self, verbose: bool = False) -> str:
        """Compact summary for the model: node ids, placement, bounds and anchor names. No block dumps."""
        total = sum(g["count"] for g in self.ghosts)
        lines = [f"scene {self.scene_id} kit {self.kit} origin {self.origin}: {len(self.ghosts)} nodes, {total} blocks"]
        if self.fallbacks:
            lines.append("palette fallbacks: " + ", ".join(f"{f['role']} {f['wanted']} -> {f['picked']}"
                                                            for f in self.fallbacks))
        for g in self.ghosts:
            b = g["bounds"]
            size = "x".join(str(v) for v in b["size"])
            if g["attach"]:
                a = g["attach"]
                extra = "".join(f" {k} {a[k]}" for k in ("align", "align_y", "offset", "side") if k in a)
                where = f"on {a['target']}.{a['surface']}{extra}"
            else:
                where = f"at {g['origin']}"
            kit = f" kit {g['kit']}" if g["kit"] != self.kit else ""
            made = f"{g['count']} blocks" if g.get("emit", True) else "already in the world, not re-sent"
            lines.append(f"- {g['id']} [{g['kind']}/{g['tag']}]{kit} {where}: size {size}, "
                         f"bounds {b['min']}..{b['max']}, {made}")
            if g["info"] and isinstance(g["info"], str):
                lines.append(f"    {g['info']}")
            if verbose:
                for name, a in g["anchors"].items():
                    lab = f" ({a['label']})" if a.get("label") else ""
                    lines.append(f"    {name}{lab}: {a['min']}..{a['max']} n{a['normal']}")
            else:
                lines.append("    anchors: " + anchor_names(g["anchors"]))
        ov = ", ".join(f"{o['a']}~{o['b']} {o['cells']}" for o in self.overlaps) or "none"
        top = sorted(self.missing_blocks.items(), key=lambda kv: (-kv[1], kv[0]))
        miss = ", ".join(f"{k} ({v})" for k, v in top[:6]) or "none"
        if len(top) > 6:
            miss += f", +{len(top) - 6} more"
        lines.append(f"checks: floating {self.floating or 'none'}; overlaps {ov}; missing {miss}")
        if self.playability is not None:
            lines.append(self.playability.summary())
        if self.cohesion is not None:
            lines.append(self.cohesion.summary())
        return "\n".join(lines)


def compile_scene(scene: dict | Scene, available_blocks=None, on_missing: str = "report") -> CompileResult:
    s = scene if isinstance(scene, Scene) else Scene.from_dict(scene)
    return s.compile(available_blocks, on_missing)


# ------------------------------------------------------------------------------------------ design spec -> scene

def _safe_id(s, used) -> str:
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(s or "v")).strip("_") or "v"
    nid = base
    while nid in used:
        nid += "_"
    used.add(nid)
    return nid


def _pair_roles(pairs) -> dict:
    """design.py's [{role, block}] -> {role: block}. No pack filter: the scene resolver falls back per role."""
    import design
    out = {}
    for p in pairs or []:
        if isinstance(p, dict) and p.get("role") in design.ROLES and ":" in str(p.get("block") or ""):
            out[p["role"]] = str(p["block"])
    return out


def _vol_params(v, roof, ents, seed, quiet, parapet=None) -> dict:
    """massing.structure params of a placed design.Vol (the same call design._build_vol makes)."""
    s = v.s
    p = {"shape": v.shape, "floor_hs": list(v.hs), "program": [q.split("+") if "+" in q else q for q in v.prog]}
    if v.shape == "ring":
        p.update(r=v.r, r_in=v.r_in)
    elif v.shape == "round":
        p["r"] = v.r
    else:
        p.update(w=v.w, d=v.d)
        if v.shape == "L":
            p["cut_w"] = min(int(s.get("cut_w") or 0) or v.w // 2, v.w - 9)
            p["cut_d"] = min(int(s.get("cut_d") or 0) or v.d // 2, v.d - 9)
    af = int(s.get("accent_floor") if s.get("accent_floor") is not None else 0)
    p.update(roof=roof, windows=s.get("windows") or "band", rhythm=int(s.get("rhythm") or 0) % 4,
             accent_floor=af if 0 <= af < len(v.hs) else None, open_ground=bool(s.get("open_ground")),
             entrances=list(ents), seed=seed, antennas=0 if quiet else 1, roof_details=0 if quiet else 2)
    if parapet:  # something stands on this deck: no rail, no solar rows under it
        p.update(parapet=parapet, solar=False)
    return p


def _fp_shift(p) -> tuple:
    """Min corner of massing.footprint for structure params p (design positions are footprint corners)."""
    fp = massing.footprint(p["shape"], p.get("w", 15), p.get("d", 11), p.get("r", 8), p.get("r_in"),
                           cut_w=p.get("cut_w"), cut_d=p.get("cut_d"))
    return min(q[0] for q in fp), min(q[1] for q in fp)


def _exact_attach(a, child_at, lo, hi, t_anchor, clamp_normal) -> dict:
    """attach a (offset 0) + the offset that puts the child exactly at child_at (its pass-1 `at` origin).
    clamp_normal: never push the child into its target along the anchor normal (bounding boxes stay apart)."""
    want = _place(lo, hi, t_anchor, {**a, "offset": [0, 0, 0]})
    off = [child_at[i] - want[i] for i in range(3)]
    if clamp_normal:
        for i in range(3):
            if t_anchor["normal"][i] and off[i] * t_anchor["normal"][i] < 0:
                off[i] = 0
    out = dict(a)
    if off != [0, 0, 0]:
        out["offset"] = off
    return out


def from_design_spec(spec: dict, origin=(0, 0, 0), id: str = "design", notes: list | None = None,
                     seed: int = 1) -> Scene:
    """A design.py spec (the LLM architect's JSON: kit, roles, volumes with place modes, features) -> a Scene.
    Volumes are placed exactly as design.compose places them (same Vol normalisation, same fixes), then written as
    structure nodes: place at -> at, attach -> wall:<side>, stack -> roof_deck, around -> the core's ground, each
    with the offset that reproduces design's position. Features become motif / spire / bridge / platform / shape /
    boxes nodes attached to their volume's semantic anchors, so a scene_patch on a volume carries them along.
    What cannot be expressed is skipped with a line in `notes` (pass a list to collect them)."""
    import design
    spec = copy.deepcopy(spec or {})
    notes = notes if notes is not None else []
    kit = spec.get("kit") if spec.get("kit") in massing.KITS else "steampunk"
    roles = _pair_roles(spec.get("roles"))
    raw = [s for s in (spec.get("volumes") or []) if isinstance(s, dict)][:design.MAX_VOLUMES]
    if not raw:
        raise SceneError("design spec has no volumes")
    vols, seen = [], set()
    for s in raw:
        v = design.Vol(s, notes)
        while v.id in seen:
            v.id += "_"
        seen.add(v.id)
        vols.append(v)
    by_id = {v.id: v for v in vols}
    vols[0].place["mode"] = "at"
    placed: list = []  # dependency order, exactly design.compose's loop
    todo = list(vols)
    for _ in range(len(vols) + 1):
        rest = []
        for v in todo:
            t = v.place.get("to")
            if v.place.get("mode") in ("attach", "stack", "around") and t in by_id and by_id[t] not in placed \
                    and by_id[t] is not v:
                rest.append(v)
            else:
                design._place(v, by_id, placed, notes)
        if not rest or len(rest) == len(todo):
            for v in rest:
                v.place["to"] = None
                design._place(v, by_id, placed, notes)
            break
        todo = rest
    feats = []
    for f in spec.get("features") or []:
        if isinstance(f, dict):
            f = dict(f)
            f["kind"] = design.ALIAS.get(f.get("kind"), f.get("kind"))
            feats.append(f)
    plat = next((f for f in feats if f["kind"] == "platform"), None)
    lift = max(1, min(3, int(plat.get("size") or 2))) if plat else 0
    for v in vols:
        v.y0 += lift
    # how each volume hangs on its target (decided from design's result, so a fallback is honoured)
    host = {}
    for i, v in enumerate(placed):
        mode, t = v.place.get("mode"), by_id.get(v.place.get("to"))
        ok = t is not None and t is not v and t in placed[:i]
        if v.is_ring and v.around and ok:
            host[v.id] = ("around", t)
        elif ok and t.stacked_on_me and v.y0 == t.y0 + t.ry:
            host[v.id] = ("stack", t)
        elif i == 0 or mode not in ("attach", "stack", "around"):
            host[v.id] = ("at", None)
        else:  # design attaches east of the last placed volume when the target is missing
            host[v.id] = ("attach", t if ok else placed[i - 1])
    top_m = {f.get("on") for f in feats if f["kind"] in motifs.TOP or (f["kind"] == "smokestack" and f.get("side") == "top")}
    spired = {f.get("on") for f in feats if f["kind"] == "spire"}
    ids, used = {}, set()
    for v in vols:
        ids[v.id] = _safe_id(v.id, used)
    # entrances: the spec's, plus a facing pair through every gap-0 attach (design cuts a doorway there)
    ents = {v.id: [e for e in (v.s.get("entrances") or ["s"]) if e in design.SIDES] or ["s"] for v in vols}
    opp = {"e": "w", "w": "e", "n": "s", "s": "n"}
    for v in vols:
        how, t = host[v.id]
        if how == "attach" and int(v.place.get("gap") or 0) == 0 and t.y0 == v.y0:
            sd = v.place.get("side") or "e"
            if sd not in ents[t.id]:
                ents[t.id].append(sd)
            if opp[sd] not in ents[v.id]:
                ents[v.id].append(opp[sd])
    stacked = {t.id for how, t in host.values() if how == "stack"}
    nodes, params_of = [], {}
    for i, v in enumerate(vols):
        flat = v.id in top_m or v.id in stacked
        roof = "flat" if flat else v.roof
        p = _vol_params(v, roof, ents[v.id], seed + i, flat or v.id in spired, "none" if v.id in stacked else None)
        mx, mz = _fp_shift(p)
        params_of[v.id] = p
        nd = {"id": ids[v.id], "kind": "structure", "tag": "volume", "params": p,
              "at": [v.x0 - mx, v.y0, v.z0 - mz]}
        vr = _pair_roles(v.s.get("roles"))
        if vr:
            nd["roles"] = vr
        nodes.append(nd)
    base = {"version": VERSION, "id": id, "origin": [0, 0, 0], "kit": kit, "roles": roles}
    # pass 1: every volume at design's position -> bounds + anchors to turn the placements into attaches
    r1 = Scene.from_dict({**base, "nodes": nodes}).compile()
    g1 = {g["id"]: g for g in r1.ghosts}
    by_nid = {nd["id"]: nd for nd in nodes}
    for v in placed:
        how, t = host[v.id]
        if how == "at":
            continue
        nd, gt = by_nid[ids[v.id]], g1[ids[t.id]]
        at_c = nd.pop("at")
        gc = g1[nd["id"]]
        lo = [gc["bounds"]["min"][k] - at_c[k] for k in range(3)]
        hi = [gc["bounds"]["max"][k] - at_c[k] for k in range(3)]
        if how == "attach":
            sd = v.place.get("side") or "e"
            al = {"start": "min", "end": "max"}.get(v.place.get("align"), "center")
            a = {"target": ids[t.id], "surface": f"wall:{SIDE_ALIAS[sd]}", "align": al}
            nd["attach"] = _exact_attach(a, at_c, lo, hi, gt["anchors"][a["surface"]], True)
        elif how == "stack":
            a = {"target": ids[t.id], "surface": "roof_deck"}
            nd["attach"] = _exact_attach(a, at_c, lo, hi, gt["anchors"]["roof_deck"], True)
        else:
            a = {"target": ids[t.id], "surface": "ground"}
            nd["attach"] = _exact_attach(a, at_c, lo, hi, gt["anchors"]["ground"], False)
    # pass 2: the attached volumes (clamps may have moved some) -> bounds for bridges / the platform
    r2 = Scene.from_dict({**base, "nodes": nodes}).compile()
    g2 = {g["id"]: g for g in r2.ghosts}
    fnodes = []
    if plat:
        mn = [min(g["bounds"]["min"][k] for g in r2.ghosts) for k in range(3)]
        mxb = [max(g["bounds"]["max"][k] for g in r2.ghosts) for k in range(3)]
        m = lift + 2
        fnodes.append({"id": _safe_id("platform", used), "kind": "platform", "tag": "platform",
                       "at": [mn[0] - m, 0, mn[2] - m],
                       "params": {"shape": "rect", "w": mxb[0] - mn[0] + 1 + 2 * m, "d": mxb[2] - mn[2] + 1 + 2 * m,
                                  "steps": lift}})
    for i, f in enumerate(feats):
        kind = f["kind"]
        if kind == "platform":
            continue
        v = by_id.get(f.get("on"))
        if v is None:
            notes.append(f"feature {kind}: no volume {f.get('on')!r}, skipped")
            continue
        vid = ids[v.id]
        side = f.get("side") if f.get("side") in design.SIDES + ["top"] else "s"
        pos = f.get("pos")
        pos = None if pos is None else min(1.0, max(0.0, float(pos)))
        size = int(f.get("size") or 0)
        fid = _safe_id(f"{kind}_{v.id}", used)
        if kind in motifs.ALL:
            mp = {"motif": kind}
            if size:
                mp["size"] = size
            on_roof = kind in motifs.TOP or (kind == "smokestack" and side == "top")
            if on_roof:
                if v.is_ring:
                    notes.append(f"{kind} on ring {v.id}: roof motifs need a deck with a middle, skipped")
                    continue
                if v.id in stacked:
                    notes.append(f"{kind} on {v.id}: a volume is stacked on that roof, skipped")
                    continue
                surf = "roof_deck"
            else:
                side = "s" if side == "top" else side
                if pos is not None and kind not in motifs.LINE:
                    mp["pos"] = pos
                if v.is_ring and len(design._flat_side(v, side)) < 7:
                    notes.append(f"{kind} on ring {v.id} side {side}: no flat stretch of wall, skipped")
                    continue
                if kind == "porch" and side not in ents[v.id]:
                    notes.append(f"porch on {v.id} side {side}: no entrance there (add '{side}' to entrances), skipped")
                    continue
                if f.get("level") is not None and kind in ("clock", "gear", "balcony"):
                    mp["level"] = int(f["level"])
                surf = f"wall:{SIDE_ALIAS[side]}"
            fnodes.append({"id": fid, "kind": "motif", "params": mp, "attach": {"target": vid, "surface": surf}})
            continue
        if v.is_ring and kind in ("spire", "buttresses", "bridge", "chimney"):
            notes.append(f"{kind} on ring {v.id}: not for a ring, skipped")
            continue
        x0, z0, x1, z1 = v.bbox()
        if kind == "spire":
            h = max(8, min(40, size or 16))
            fnodes.append({"id": fid, "kind": "spire", "params": {"h": h, "base": 5 if min(x1 - x0, z1 - z0) >= 10 else 3},
                           "attach": {"target": vid, "surface": "top"}})
        elif kind == "chimney":
            side = "n" if side == "top" else side
            h = v.ry + max(3, min(20, size or 6))
            blocks = [[a, dy, b, "$trim" if dy % 5 == 0 else "$wall"] for dy in range(h) for a in (0, 1) for b in (0, 1)]
            blocks += [[a, h, b, "minecraft:copper_grate"] for a in (0, 1) for b in (0, 1)]
            blocks.append([0, h + 1, 0, "minecraft:campfire[lit=true]"])
            n_along = (x1 - x0 + 1) if side in "ns" else (z1 - z0 + 1)
            off = [0, 0, 0]
            if pos is not None:  # along the wall from its centre (design: pos 0..1 over the side's cells)
                off[0 if side in "ns" else 2] = int(pos * max(0, n_along - 2)) - (n_along - 2) // 2
            fnodes.append({"id": fid, "kind": "boxes", "tag": "part", "params": {"blocks": blocks},
                           "attach": {"target": vid, "surface": f"wall:{SIDE_ALIAS[side]}", "offset": off}})
        elif kind == "buttresses":
            side = "s" if side == "top" else side
            L = (x1 - x0 + 1) if side in "ns" else (z1 - z0 + 1)
            if L < 10:
                notes.append(f"buttresses on {v.id} side {side}: wall too short, skipped")
                continue
            nrm = SIDES[SIDE_ALIAS[side]]
            fnodes.append({"id": fid, "kind": "shape", "tag": "part",
                           "params": {"shape": "buttress_row", "length": L - 8, "h": max(3, sum(v.hs) - 1), "depth": 3,
                                      "spacing": 6, "axis": "x" if side in "ns" else "z", "side": SIDE_ALIAS[side],
                                      "block": "$trim"},
                           "attach": {"target": vid, "surface": f"wall:{SIDE_ALIAS[side]}",
                                      "offset": [-n for n in nrm], "clip": True}})
        elif kind == "bridge":
            w = by_id.get(f.get("to"))
            if w is None or w is v:
                notes.append(f"bridge from {v.id}: no target {f.get('to')!r}, skipped")
                continue
            if w.is_ring:
                notes.append(f"bridge {v.id}->{w.id}: not onto a ring, skipped")
                continue
            bv, bw = g2[vid]["bounds"], g2[ids[w.id]]["bounds"]
            lv = max(0, min(len(v.hs) - 1, len(w.hs) - 1, int(f.get("level") or 0)))
            y = max(r2.local_origin[vid][1] + sum(v.hs[:lv]), r2.local_origin[ids[w.id]][1] + sum(w.hs[:lv]))
            made = None
            for ax, cx in ((0, 2), (2, 0)):  # gap along x, else along z
                if bw["min"][ax] > bv["max"][ax]:
                    sd, gap = ("east" if ax == 0 else "south"), bw["min"][ax] - bv["max"][ax] - 1
                elif bv["min"][ax] > bw["max"][ax]:
                    sd, gap = ("west" if ax == 0 else "north"), bv["min"][ax] - bw["max"][ax] - 1
                else:
                    continue
                lo_c, hi_c = max(bv["min"][cx], bw["min"][cx]), min(bv["max"][cx], bw["max"][cx])
                if gap < 1 or hi_c - lo_c < 4:
                    break
                anc = g2[vid]["anchors"][f"wall:{sd}"]
                off = [0, y - anc["min"][1], 0]
                off[cx] = (lo_c + hi_c) // 2 - 2 - anc["min"][cx]
                nrm = SIDES[sd]
                off[ax] = -nrm[ax]  # starts in the wall it leaves (clipped there), ends against the other volume
                made = {"id": fid, "kind": "bridge", "tag": "part",
                        "params": {"length": gap + 1, "along": "x" if ax == 0 else "z", "width": 5, "height": 4},
                        "attach": {"target": vid, "surface": f"wall:{sd}", "align": {"x" if cx == 0 else "z": "min"},
                                   "offset": off, "clip": True}}
                break
            if made is None:
                notes.append(f"bridge {v.id}->{w.id}: no clear gap with >= 5 of facing wall, skipped")
                continue
            fnodes.append(made)
        else:
            notes.append(f"feature {kind!r} on {v.id}: unknown, skipped")
    # final: drop any feature the scene cannot build (the volumes always compile: pass 2 did)
    vol_ids = {nd["id"] for nd in nodes}
    for _ in range(len(fnodes) + 1):
        sc = Scene.from_dict({**base, "nodes": nodes + fnodes})
        try:
            sc.compile()
            break
        except SceneError as e:
            bad = e.node
            if bad is None:
                mt = re.search(r"node '([^']+)'", str(e))
                bad = mt.group(1) if mt else None
            if bad is None or bad in vol_ids or bad not in {n["id"] for n in fnodes}:
                raise
            notes.append(f"{bad}: {e} (skipped)")
            fnodes = [n for n in fnodes if n["id"] != bad]
    sc.origin = _vec(list(origin), "origin")
    return sc


# ------------------------------------------------------------------------------------------ campus ghosts -> scene

CAMPUS_KINDS = ("platform", "hub", "tower", "wing", "gallery", "airdock")


def _campus_kind(g) -> str | None:
    """What a campus ghost is: platform | hub | tower | wing | gallery | airdock, or None for scenery (halls, grounds,
    features, tiers, stairs: they get no anchors). meta.kind wins; the spine layout has no meta, so ids decide."""
    gid = str(g.get("id") or "")
    mk = (g.get("meta") or {}).get("kind")
    if mk is not None:
        return mk if mk in CAMPUS_KINDS else None
    if gid in ("platform", "hub", "airdock"):
        return gid
    if gid == "tower" or gid.startswith("tower_"):
        return "tower"
    if gid == "wing" or gid.startswith("wing_"):
        return "wing"
    if gid.startswith("gallery"):
        return "gallery"
    return None


def _largest_rect(cells) -> tuple | None:
    """Largest axis-aligned rectangle (x0, z0, x1, z1) made only of the given (x, z) cells (histogram method)."""
    if not cells:
        return None
    x0 = min(c[0] for c in cells)
    x1 = max(c[0] for c in cells)
    z0 = min(c[1] for c in cells)
    z1 = max(c[1] for c in cells)
    w = x1 - x0 + 1
    h = [0] * w
    best, area = None, 0
    for z in range(z0, z1 + 1):
        for i in range(w):
            h[i] = h[i] + 1 if (x0 + i, z) in cells else 0
        stack: list[tuple[int, int]] = []  # (start index, height), heights strictly increasing
        for i in range(w + 1):
            cur = h[i] if i < w else 0
            start = i
            while stack and stack[-1][1] >= cur:
                s_i, s_h = stack.pop()
                if s_h * (i - s_i) > area:
                    area, best = s_h * (i - s_i), (x0 + s_i, z - s_h + 1, x0 + i - 1, z)
                start = s_i
            stack.append((start, cur))
    return best


def _bbox_xz(cells) -> tuple:
    xs = [c[0] for c in cells]
    zs = [c[1] for c in cells]
    return min(xs), min(zs), max(xs), max(zs)


def _campus_faces(by_y: dict, kind: str, deck_hint) -> tuple[dict, list, list]:
    """Faces of a campus part from its real blocks (node-local): (faces {name: [x0,y0,z0,x1,y1,z1]}, lo, hi).
    top = the highest layer; roof_deck (wings and hubs) = the biggest flat rectangle with open sky above it, found
    from the roof slab (the highest layer that covers most of the footprint; campus meta.deck_y is that slab or the
    layer above it) upwards: the deck of a flat roof, the lid of a mansard, else top; floor = the ground slab;
    wall:<side> = the outermost plane within 3 of that side of the box that holds real wall (>= a quarter of the
    densest plane: the facade piers, not the thin skirt or cornice one block further out)."""
    ys = sorted(by_y)
    fl, hy = ys[0], ys[-1]
    allc = set().union(*by_y.values())
    bx0, bz0, bx1, bz1 = _bbox_xz(allc)
    top = _bbox_xz(by_y[hy])
    faces = {"top": [top[0], hy, top[1], top[2], hy, top[3]]}
    base = len(by_y[fl])
    deck = None
    if kind in ("wing", "hub", "gallery"):
        cand = [y for y in ys if y >= fl + 2 and len(by_y[y]) >= 0.75 * base]
        deck = cand[-1] if cand else (deck_hint if deck_hint in by_y and deck_hint > fl else None)
    tr = _largest_rect(by_y[hy])  # nothing flat to stand on (tower, platform, gallery, pitched roof): the top layer
    faces["roof_deck"] = [tr[0], hy, tr[1], tr[2], hy, tr[3]] if tr else list(faces["top"])
    if deck is not None and kind in ("wing", "hub"):
        # the highest flat part with open sky above it: the parapet-ringed deck of a flat roof, the lid of a mansard
        colmax = {c: y for y in ys for c in by_y[y]}
        for lay in range(hy, deck - 1, -1):
            r = _largest_rect({c for c, m in colmax.items() if m == lay})
            if r and min(r[2] - r[0], r[3] - r[1]) >= 2:  # at least 3 x 3
                faces["roof_deck"] = [r[0], lay, r[1], r[2], lay, r[3]]
                break
    if kind in ("platform", "airdock"):
        faces["floor"] = list(faces["top"])
    else:
        r = _largest_rect(by_y[fl])
        w, d = r[2] - r[0] + 1, r[3] - r[1] + 1
        k = 2 if min(w, d) >= 7 else 0  # inside the wall ring
        faces["floor"] = [r[0] + k, fl, r[1] + k, r[2] - k, fl, r[3] - k]
    y_hi = deck if deck is not None else hy
    count: dict = {}
    pts: dict = {}
    for y in ys:
        if y <= fl or y > y_hi:
            continue
        for (x, z) in by_y[y]:
            for ax, v, cand in ((0, x, (bx0, bx0 + 1, bx0 + 2, bx1, bx1 - 1, bx1 - 2)),
                                (2, z, (bz0, bz0 + 1, bz0 + 2, bz1, bz1 - 1, bz1 - 2))):
                if v in cand:
                    count[(ax, v)] = count.get((ax, v), 0) + 1
                    o = pts.setdefault((ax, v), [x, z, x, z, y, y])  # x0 z0 x1 z1 ymin ymax
                    o[0], o[1], o[2], o[3] = min(o[0], x), min(o[1], z), max(o[2], x), max(o[3], z)
                    o[4], o[5] = min(o[4], y), max(o[5], y)

    def plane(ax, order):  # outermost candidate holding a real wall (>= a quarter of the densest plane): not the skirt
        peak = max((count.get((ax, v), 0) for v in order), default=0)
        return next((v for v in order if peak and count.get((ax, v), 0) * 4 >= peak), None)
    for name, ax, order, fallback in (("wall:north", 2, (bz0, bz0 + 1, bz0 + 2), bz0),
                                      ("wall:south", 2, (bz1, bz1 - 1, bz1 - 2), bz1),
                                      ("wall:west", 0, (bx0, bx0 + 1, bx0 + 2), bx0),
                                      ("wall:east", 0, (bx1, bx1 - 1, bx1 - 2), bx1)):
        v = plane(ax, order)
        if v is None:
            faces[name] = ([bx0, fl, fallback, bx1, y_hi, fallback] if ax == 2
                           else [fallback, fl, bz0, fallback, y_hi, bz1])
            continue
        o = pts[(ax, v)]
        top_y = deck if deck is not None else o[5]
        faces[name] = [o[0], fl, v, o[2], top_y, v] if ax == 2 else [v, fl, o[1], v, top_y, o[3]]
    return faces, [bx0, fl, bz0], [bx1, hy, bz1]


def _safe_campus_roles(kit, roles) -> dict:
    """The role overrides the palette resolver accepts for this kit (campus roles may carry names or blocks a scene
    does not know: drop what fails instead of failing the whole scene)."""
    out = {}
    if not isinstance(roles, dict):
        return out
    for k, v in roles.items():
        try:
            palettes.resolve_report(kit, None, {k: v})
        except Exception:
            continue
        out[k] = copy.deepcopy(v)
    return out


def from_campus_ghosts(ghosts, *, id: str = "campus", kit: str = "station_white", origin=(0, 0, 0),
                       roles: dict | None = None) -> Scene:
    """A campus.build() ghost list -> a Scene of `anchor` nodes (hub, tower, wing_*, gallery_*, platform, airdock).

    The campus ghosts are already in the world, so the scene holds no blocks: each node is `at` its ghost origin
    (scene-local, relative to `origin`, the world position of the campus site) with `params.bounds` and the semantic
    faces measured from the real blocks, and compiles to anchors only (nothing is re-sent). A scene_patch can then
    attach motifs, spires, shapes, multiblocks, props or whole new structures to `wing_storage.roof_deck`,
    `hub.wall:south`, `tower.top`, `wing_tech.floor` ... instead of doing world arithmetic, and the floating check
    counts those faces as support. The tower's segments (tower, tower_mid*, tower_top, trim, gears) are one `tower`
    node, so `tower.top` is the very top. Scenery ghosts (halls, grounds, features, tiers, stairs) get no node.
    Ghost ids are "<id>/<node>" like the campus tool's, so a later set_node with a node's id replaces that ghost."""
    kit = kit if kit in palettes.list_kits() else "station_white"
    groups: dict[str, dict] = {}
    for g in ghosts or []:
        kind = _campus_kind(g)
        if kind is None or not g.get("blocks"):
            continue
        nid = "tower" if kind == "tower" else str(g["id"])
        gr = groups.setdefault(nid, {"kind": kind, "ghosts": []})
        gr["ghosts"].append(g)
    nodes = []
    for nid, gr in groups.items():
        prim = next((g for g in gr["ghosts"] if g["id"] == nid), gr["ghosts"][0])
        meta = prim.get("meta") or {}
        at = [int(v) for v in prim["origin"]]
        cells: dict = {}
        for g in gr["ghosts"]:
            o = g["origin"]
            for b in g["blocks"]:
                c = (int(o[0]) + int(b[0]) - at[0], int(o[1]) + int(b[1]) - at[1], int(o[2]) + int(b[2]) - at[2])
                if _is_air(_state_of(b[3], {})):
                    cells.pop(c, None)
                else:
                    cells[c] = True
        if not cells:
            continue
        by_y: dict[int, set] = {}
        for (x, y, z) in cells:
            by_y.setdefault(y, set()).add((x, z))
        hint = meta["deck_y"] - at[1] if isinstance(meta.get("deck_y"), int) else None
        faces, lo, hi = _campus_faces(by_y, gr["kind"], hint)
        bits = [f"campus {gr['kind']}"]
        if meta.get("roof"):
            bits.append(f"roof {meta['roof']}")
        if meta.get("door"):
            bits.append(f"door {meta['door']}")
        if gr["kind"] == "tower" and len(gr["ghosts"]) > 1:
            bits.append("segments " + "+".join(sorted(g["id"] for g in gr["ghosts"])))
        nodes.append({"id": nid, "kind": "anchor", "tag": gr["kind"], "at": at,
                      "params": {"bounds": lo + hi, "faces": faces, "info": ", ".join(bits)}})
    return Scene.from_dict({"version": VERSION, "id": id, "origin": [int(v) for v in origin], "kit": kit,
                            "roles": _safe_campus_roles(kit, roles), "nodes": nodes})


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(HELP)
        sys.exit(0)
    sc = Scene.from_json(Path(sys.argv[1]).read_text(encoding="utf-8"))
    res = sc.compile(sys.argv[2] if len(sys.argv) > 2 else None)
    print(res.describe(verbose="-v" in sys.argv))
