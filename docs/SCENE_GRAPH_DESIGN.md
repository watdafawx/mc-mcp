# Scene graph IR, semantic anchors and pack-aware palettes (Phase 1A)

Status: implemented as a standalone library (`architect/scene.py`, `architect/palettes.py`, `architect/kits.json`),
tested offline by `architect/test_scene.py`, wired into `architect.py` (`scene_set` / `scene_patch`, Phase 2A) and bridged
from `campus` (`from_campus_ghosts`, anchor nodes). Phase 1B (see the end) is what is left.

## Why

Today the model builds by calling generators and passing world coordinates (`origin`, `at`, `room_origins`). Three
problems follow:

1. **World arithmetic.** To put a dish on a wing's roof the model has to know the wing's origin, its footprint and
   its roof height (`sum(floor_hs) + 1`). It gets this wrong often, and the floating-part guard then drops the part.
2. **Iteration redraws everything.** `--iterate` regenerates the campus; a small change ("make the hub wider") moves
   nothing that depends on it, or moves everything by hand.
3. **Palettes are ATM10-only.** `massing.KITS` names chipped/luminax/connectedglass/create blocks directly, and the
   kits were patched in place (v7/v10 `.update()` calls, v15/v16 tables in `campus.py`). On another pack or pure
   vanilla, those blocks do not exist.

The fix is a declarative layer between the model and the generators: the model writes a small JSON scene graph that
names things and attaches them to each other by name; a deterministic compiler turns it into ghost specs.

## 1. The IR

A scene is plain JSON. Flat node list; hierarchy is expressed by `attach` (a node's parent is its attach target).

```json
{
  "version": 1, "id": "base1", "origin": [120, 64, -300], "kit": "steampunk",
  "roles": {"glass": "minecraft:cyan_stained_glass"},
  "ground_y": 0,
  "nodes": [
    {"id": "hub", "kind": "structure", "tag": "volume",
     "params": {"shape": "octagon", "w": 25, "d": 25, "floors": 2, "program": [["workshop", "storage"], "living"]}},
    {"id": "wing_create", "kind": "structure", "tag": "wing",
     "attach": {"target": "hub", "surface": "wall:east", "offset": [3, 0, 0]},
     "params": {"w": 17, "d": 13, "floor_hs": [8], "roof": "flat", "roof_details": 0, "antennas": 0}},
    {"id": "dish", "kind": "shape", "tag": "roof",
     "attach": {"target": "wing_create", "surface": "roof_deck", "align": "center"},
     "params": {"shape": "dome", "r": 3, "block": "$glass"}},
    {"id": "cpu", "kind": "multiblock", "tag": "multiblock",
     "attach": {"target": "hub", "surface": "pad[1]"}, "params": {"kind": "crafting_cpu", "sx": 3}},
    {"id": "crates", "kind": "boxes", "tag": "prop",
     "attach": {"target": "hub", "surface": "wall:north", "align": "min"},
     "params": {"boxes": [[0, 0, 0, 2, 1, 1, "$detail"]]}}
  ]
}
```

| Concept (design vocabulary) | How it is expressed |
|---|---|
| **Site** | the scene itself: `origin` (world position of scene-local 0,0,0), `kit`, `roles`, `ground_y` |
| **Volume / Wing** | `kind: structure` (massing facade engine). `tag` says what it is (`volume`, `wing`, ...) |
| **Room** | `params.program` on a structure (fit-out by `interiors.py`); each ground-floor room becomes an anchor `pad[i]` |
| **Roof** | `params.roof` on a structure, or a `shape` node tagged `roof` attached to `roof_deck` |
| **Part** | `kind: shape` (any `shapes.KINDS` part, or `parts: [...]`), `platform`, `bridge`, `slope`, `spire` |
| **Multiblock** | `kind: multiblock`, `params.kind` = a `multiblocks.KINDS` preset (rule-checked) |
| **Prop** | `kind: boxes`: a raw ghost spec (`palette`, `boxes`, `blocks`), the escape hatch |

Node fields: `id` (no `/` or spaces), `kind`, `params` (the generator's own arguments, checked against its
signature, so `widht` fails with a hint instead of being ignored), `at` *or* `attach`, `kit` / `roles` (node palette
override), `tag`, `anchors` (custom node-local anchors), `floating: true` (opt out of the floating check, e.g. an
airship). Unknown keys are errors with a "did you mean" hint.

`"$role"` anywhere in params is replaced with the resolved kit block (`"$glass"`, `"$trim[axis=y]"` keeps the
state). That makes classic shapes, props and multiblock surrounds follow the kit and the pack too.

## 2. Semantic anchors

Every compiled node exposes named anchors. An anchor is a box plus an outward normal:
`{"min": [x,y,z], "max": [x,y,z], "normal": [nx,ny,nz]}` (world coordinates in the output).

| Anchor | All nodes (from the bounding box) | `structure` (from the footprint maths massing uses) |
|---|---|---|
| `top` | top face, normal +y | same |
| `roof_deck` | = `top` | the deck inside the parapet at `y = sum(floor_hs) + 1` |
| `floor` | lowest layer, normal +y | ground-floor slab inside the walls (stand at y+1) |
| `floor[i]` | | slab of storey i |
| `interior` | whole box, no normal | inside of the walls, floor to deck |
| `wall:north\|south\|east\|west` | bbox faces | facade faces spanning the wall thickness (outer ring to inner wall) |
| `door:<side>` | | the 3x3 doorway massing cuts for each entrance (through the wall) |
| `pad[i]` | | ground-floor room i of `program[0]`, split exactly like `interiors.fit_floor`; `label` = room kind |
| `bottom` | bottom face, normal -y (hang below) | same |
| `ground` | footprint at the base level, no normal | same |
| `center` | centre point | same |

`platform` overrides `roof_deck`/`floor` with its top step. Custom anchors can be declared per node.

### Attachment

`attach: {target, surface, align?, align_y?, offset?, side?}` (shorthand: `"attach": "hub.roof_deck"`).

- **Normal axis**: the child sits against the surface on the outside: on top of `roof_deck`, in front of
  `wall:east`, hanging under `bottom`. `side: inside` puts it just inside instead (a sign on the inner face of
  `wall:north`).
- **Other axes**: `align` = `center` (default) | `min` | `max`. A string applies to x and z; a dict
  `{"x": "max", "z": "min", "y": "max"}` sets axes one by one. y defaults to `min` (stand on the base), or `align_y`.
- **Offset** `[dx, dy, dz]` is applied last.

The compiler generates every node at local 0,0,0 first (generation never depends on position), then places nodes in
attach order. Errors are specific: `attach cycle: hub -> dish -> wing -> hub`,
`node 'dish' attaches to unknown node 'wingg' (did you mean 'wing'?)`,
`'wing' has no anchor 'roof_dek' (did you mean 'roof_deck'?); anchors: top roof_deck floor ... pad[0-2]`.

Positions are computed from the generator output before any pack filtering, so the same scene lands in the same
place on ATM10 and on vanilla.

## 3. Compile output and checks

`Scene.compile(available_blocks=None, on_missing="report") -> CompileResult`:

- `ghosts`: one spec per node, scene order:
  `{id, ghost_id: "<scene>/<node>", kind, tag, kit, origin, palette, boxes, blocks, count, bounds{min,max,size},
  anchors, attach, info, fallbacks}`. `ghost_set_args(compact=True)` turns them into `ghost_set` calls (block states
  folded into short palette keys). The `scene/` prefix lets `ghost_clear <scene>/` remove a whole scene.
- `floating`: nodes with no 6-face contact (directly or through other nodes) to a node that touches `ground_y`.
  Attachment guarantees contact for solid children; a pinned child whose parent was removed shows up here.
- `overlaps`: `[{a, b, cells}]` node pairs sharing cells (a dish on a roof with vents, furniture under a CPU). Put
  the example's dish on `roof_deck` of a `sawtooth` wing and this reports `dish~wing_create 41`: attach to `top`
  or use a flat roof.
- `missing_blocks`: with a registry, every block a generator emits that the pack lacks (mod blocks from
  `interiors`/`services`, derived slabs such as `minecraft:cyan_stained_glass_slab`). `on_missing`: `report`,
  `drop` (remove those entries, geometry kept), `error`.
- `describe(verbose=False)`: what the model sees. One line per node with placement, size, bounds and the anchor
  *names* (`wall:north|south|west|east floor[0-1] pad[0-2]`), then the checks. No block lists. `verbose=True` adds
  each anchor box.

## 4. Patch operations (`--iterate`)

`Scene.apply_patch(ops)` is atomic (all ops or none) and returns `{changed, removed, dirty}`; `dirty` adds every
node attached to a changed node, since it may move.

| Op | Effect |
|---|---|
| `{"op": "set_node", "node": {...}}` | add or replace (keeps list position) |
| `{"op": "add_node", "node": {...}}` | add; error if the id exists |
| `{"op": "patch_node", "id": "hub", "patch": {"params": {"w": 31}}}` | RFC 7386 merge patch on the node dict; `null` deletes; setting `at` detaches, setting `attach` drops `at` |
| `{"op": "remove_node", "id": "wing", "orphans": "error\|remove\|pin"}` | dependents: refuse (default), cascade, or pin them where they are (`at` = current origin) |
| `{"op": "set_palette", "kit": "gothic", "roles": {"glass": "...", "trim": null}, "id"?: "wing"}` | scene or node palette; roles merge (`replace_roles: true` replaces) |
| `{"op": "set_scene", "origin": [x, y, z], "ground_y": 0}` | move the whole site |

Redraw set: `new_result.diff(old_result)` -> `{set, clear, keep}` by content hash of each ghost spec. That is the
authority (dirty tracking is a hint): resize the hub and only the hub and what hangs on it are re-sent; swap the kit
and the multiblock (fixed blocks) stays.

## 5. Pack-aware palettes

`architect/kits.json` holds all eight kits (`station_white`, `cyber_dark`, `ae_sky`, `hextech`, `steampunk`, `gothic`,
`solarpunk`, `rust_industrial`), with the v7 and v10 overrides folded in. There are no `.update()` patches any more:
element 0 of each chain is exactly the block `massing.KITS` holds after its patches (a test checks this). Each role
is an ordered chain, last entry vanilla:

```json
"glass": ["connectedglass:borderless_glass_light_blue", "minecraft:light_blue_stained_glass"],
"detail": ["minecraft:oak_leaves[persistent=true]"]
```

`meta` carries the per-kit layout tables that were spread over massing, interiors and campus: `roof_default`,
`wood`, `colour`, `alt_roof`, `tower_roof`, `hub_roof`, `roof_cycle` (v15), `roof_mats` (v16, chains too),
`glass_cycle`, gothic `wing_roles`, `hall_style`, `no_gold`.

Resolution (`palettes.resolve_kit(kit, available_blocks=None, overrides=None)`), per role:

1. Chain = override (a block or a chain) + the kit chain. An override the pack lacks falls back to the kit's choice
   instead of failing.
2. No registry (`None`): take element 0 (today's behaviour).
3. Registry given: take the first element whose id (state stripped) is in it. The returned block keeps its state.
4. Nothing matches: take the last element (vanilla).

`available_blocks` accepts the `registry_blocks` tool result (`{"blocks": [...]}`), a list of ids/states/`{"id"}`
dicts, a JSON file path, or `"vanilla"` (the 1.21.1 id list in `architect/knowledge/vanilla_blocks_1.21.1.json`,
taken from the client jar's blockstate files). `resolve_report` also says per role which index was used and
whether it was found; `resolve_meta` resolves the meta block tables. Every vanilla id in kits.json is checked
against the 1.21.1 list, and every mod id was checked against the ATM10 block library during authoring.

## Trade-offs

- **Flat node list + attach, not nested children.** Diffs and patches address nodes by id without walking a tree;
  re-parenting is one `patch_node`. The cost is that "children" are implicit (`Scene.dependents`).
- **Anchors from bounding boxes, plus structure-specific ones.** Footprint-exact anchors for octagon/round/L shapes
  would need polygons; bbox faces are what the model can reason about. `roof_deck` of a structure with a shaped
  roof (mansard, dome) is still the deck under it: attach to `top` to stand on the roof instead.
- **Positions ignore the pack.** Bounds come from the unfiltered generator output, so dropping missing blocks never
  moves anything. A node whose blocks are all dropped keeps its anchors.
- **massing keeps its per-kit special cases** (`kit == "gothic"` lancets, station solar panels). Known kits are
  passed by name with the resolved roles as overrides, so that behaviour stays; a kit massing does not know goes in
  as a role dict and gets `meta.roof_default`.
- **Data duplication for now.** The campus tables (`ROOF_CYCLE`, `ROOF_MATS`, ...) are copied into `kits.json`
  meta; the test compares them while campus still defines them. Phase 1B should make campus read them from here.
- **Generic `floor` on non-structure nodes is the lowest layer.** Right for bridges and decks, meaningless for a solid
  prop. The model gets the anchor list in `describe()` and can use `top`.

## Phase 2A: wired into the architect (`scene_set` / `scene_patch`)

- `massing.KITS` / `massing.ROOF_DEFAULT` are now built from `kits.json` (element 0 of each chain); the hardcoded tables and
  `.update()` patches are gone. Values are identical, so `campus.py` and every test see the same dicts.
- `architect.py` has two local tools. `scene_set {scene}` compiles a whole scene; `scene_patch {ops}` applies atomic patch
  ops to the saved scene. Both diff against the last compile and send only `ghost_set` for `diff.set` and `ghost_clear`
  for `diff.clear`; the reply is `describe()` plus a `redraw: {set, keep, clear, warnings}` line.
- The active scene is saved as `sessions/<name>/scene.json`; a new `Architect` on the same session (`--iterate`) reloads it,
  compiles it as the baseline and re-sends scene ghosts the game no longer has (checked with `ghost_list`).
- The live registry is fetched once per session (`registry_blocks`; per kit/mod namespace when the unfiltered list is
  truncated) and passed to `compile(available_blocks=...)`; no registry = preferred blocks.
- Tests: `architect/test_agent_scene.py` (mock Mcp, records every call).

## Motif nodes, `top` resting and `from_design_spec()` (Track U1)

`motifs.py` and `design.py` no longer need their own placement code to sit in a scene: both map onto scene nodes.

**`kind: "motif"`** builds any entry of `motifs.ALL` (clock, gear, porch, blade_sign, balcony, smokestack, pipe_rack,
timber_frame, pagoda, crane, water_tank, landing_pad; alias `pipes`). Params: `{motif, side?, size?, ...}` plus the
motif function's own keys (`r`, `hw`, `glyph`, `style`, `h`, `tiers`, `corner`, `gap`), `pos` (0..1 along the wall)
and `level` (floor index for clock / gear / balcony). Unknown motifs and keys get a did-you-mean.

```json
{"id": "clock", "kind": "motif", "params": {"motif": "clock", "size": 3},
 "attach": {"target": "hall", "surface": "wall:south"}}
```

- An attached motif is generated in its target's own coordinates, from the target's facts: wall motifs take `side`
  from the anchor normal (a contradicting `side` is an error), the facade edge row, floor heights and doorways
  (`porch` centres on a door; `door:<side>` picks one); line motifs take `n` (wall length) and `hs`; roof motifs
  take `w` x `d` from the footprint and stand on the deck (ON_DECK ones keep to round / octagon decks). Clocks and
  gears shrink / move until nothing proud of the wall hits a sill or hood. `attach.offset` still nudges.
- A scene_patch on the target re-generates its motifs (they are dirty with it), so widening a hall re-centres the
  clock, moves the porch to the new door and re-sizes the crane.
- Motifs default to `clip: true`: blocks that land inside the target are dropped (the facade wins).
  `timber_frame` is an overlay instead: it only replaces existing non-glass wall blocks, and its cells don't count as
  an overlap with that target.
- Blocks come from the node's resolved kit, so the same scene works on ATM10 and vanilla. The few mod ids motifs.py
  hardcodes get vanilla stand-ins when the registry lacks them (fluid pipe -> lightning rods, pump -> waxed cut
  copper, industrial iron -> iron block).
- Unattached (`at`), a motif builds in its own frame (u=0 is the wall it would stand against); roof motifs then
  need `w` and `d`, line motifs `n`.

**`top` = what you stand on.** On a flat-roof structure `top` is the deck (it used to be the parapet rail, so a spire
hovered one block up). Any child attached to a structure's `top` with the default vertical placement rests on the
highest target block under its own columns (a pitched roof's slope, a vent). `align_y` / `align.y` keep the old
bounding-box placement. `attach.clip` (bool) works on any node.

**`scene.from_design_spec(spec, origin=(0,0,0), id="design", notes=None) -> Scene`** turns a design.py spec into a
scene. Volumes go through the same `Vol` normalisation and `_place` as `design.compose` (same fixes, same ring radii,
same overlap shifts), then become structure nodes: the first / `at` volumes use `at`, `attach` -> `wall:<side>`,
`stack` -> `roof_deck` (the parent gets flat roof, no parapet, no solar rows), `around` -> the core's `ground`.
Each attach carries the offset that reproduces design's position, except that a child is never pushed into its
target's bounding box (gap 0 becomes the two depth skirts touching, plus facing entrances on both volumes).
Features become nodes on their `on` volume: motifs on `wall:<side>` / `roof_deck`, `spire` on `top`, `chimney` a
boxes node on a wall, `buttresses` a `buttress_row` shape, `bridge` a bridge node between the two facing walls,
`platform` a platform node under the site (volumes lifted by its steps). What a scene cannot express (roof motifs
on a ring, porch on a side without an entrance, features on missing volumes, a bridge with no clear gap) is skipped
with a line in `notes`; a feature node that fails to compile is dropped the same way. `design.compose` is unchanged.

Trade-offs: bridge length, platform size and chimney height are fixed when converted (patching a volume moves them
but does not re-size them); the ring-to-core doorways and gap-0 doorway cuts of `design.compose` are not reproduced
(entrances are added instead); clip only drops `blocks` entries, never box cells.

Tests: `architect/test_scene_motifs.py`.

## `kind: "anchor"` and `from_campus_ghosts()` (campus -> scene bridge)

A campus is 50-75k blocks across 12-16 ghosts and is already in the world when the model wants to add a dish to a wing.
Re-sending it as scene nodes (or even storing it in `scene.json`) would be megabytes and a full redraw. So the bridge
stores the campus as **anchor nodes**: existing blocks seen as bounds plus named faces, with nothing to draw.

```json
{"id": "wing_storage", "kind": "anchor", "tag": "wing", "at": [56, 2, 83],
 "params": {"bounds": [-1, 0, -1, 23, 17, 31],
            "faces": {"top": [11, 17, 15, 11, 17, 15], "roof_deck": [6, 15, 6, 16, 15, 14], "floor": [1, 0, 2, 21, 0, 28],
                      "wall:north": [-1, 0, 0, 23, 11, 0], "wall:south": [...], "wall:east": [...], "wall:west": [...]},
            "info": "campus wing, roof mansard, door n"}}
```

- `params.bounds` is the node-local box `[x0,y0,z0,x1,y1,z1]` of the real blocks (`at` is the ghost's site offset, so
  scene-local = campus-local; the scene `origin` is the campus world origin). `params.faces` replaces the box anchor of that
  name (same normal); whatever it leaves out (`bottom`, `ground`, `center`, `interior`) comes from the bounds. Unknown
  face names and bad boxes get did-you-mean errors. Custom `anchors` still work and win.
- An anchor node emits no ghost: the compile result marks it `emit: false`, `count` 0; `ghost_set_args()`, `hashes()` and
  `diff()` skip it, so `scene_patch` after a campus sends **only the newly attached ghosts**. `describe()` says
  "already in the world, not re-sent". `scene.json` stays about 5-7 KB per campus; compile takes about 1 ms.
- Support. An anchor node counts as grounded, and any node with a block touching (inside or 6-face adjacent to) one of its
  faces (`top`, `roof_deck`, `floor`, `bottom`, `ground`, `wall:*`) is supported by it. Faces, not the bounding box: a part
  hovering in the middle of a wing's box still shows up as floating.
- Everything attaches normally: `{"id": "dish", "kind": "shape", ..., "attach": {"target": "wing_storage", "surface":
  "roof_deck"}}`, a `motif` clock on `hub.wall:south` (sized from the face; no clipping against the real facade, the
  clock's back layer overlays the wall plane), a `multiblock` on `wing_storage.floor`, a `spire` on `tower.top`, or a whole
  new `structure` beside a wing.

`scene.from_campus_ghosts(ghosts, *, id, kit, origin, roles=None) -> Scene` takes the list `campus.build()` returns and
works for all five layouts. The spine layout has no `meta`; the node kind is inferred from the ghost id. Nodes: `platform`,
`hub`, `tower`, `wing_<name>` (incl. `wing_home`), `gallery_*` (spine), `airdock`. The tower's pieces (`tower`,
`tower_mid*`, `tower_top`, trim, gears) merge into ONE `tower` node so `tower.top` is the very top. Halls, grounds,
features, tiers and stairs are scenery and get no node. Faces are measured from the real blocks, not guessed:

| Face | Measured as |
|---|---|
| `top` | bounding box of the highest layer (a finial is 1 x 1) |
| `roof_deck` | wings and hubs: the largest flat >= 3 x 3 rectangle with open sky above it, searched from the roof slab up (the deck inside a flat roof's parapet, the lid of a mansard); otherwise the largest rectangle of the top layer. Under a pitched roof it falls back to the ridge: attach to `top` |
| `floor` | the ground slab (largest rectangle, inset 2 from the wall ring); platform / airdock: their top |
| `wall:<side>` | the outermost plane within 3 of the box that holds real wall (>= a quarter of the densest plane), i.e. the facade piers, not the skirt or cornice; spans the slab to the roof slab |

The slab is found from the blocks (highest layer covering >= 75% of the ground slab); campus `meta.deck_y` is that slab
for hubs and the layer above it for wings, so only the block geometry is trusted (`meta` is just a hint). Ring wings
(`station_white` linear) get their biggest straight strips. Roles that the palette resolver rejects are dropped and an
unknown kit falls back to `station_white`.

`architect.py`: `run_local("campus")` calls `from_campus_ghosts(ghosts, id=area, kit=kit, origin=origin, roles=roles)`
after placing the ghosts (so the surveyed-terrain origin and foundations are included), saves it to `scene.json`, makes it
the active scene (`_scene`, diff baseline) and returns `scene: {id, nodes, anchors, how}` in the campus JSON, with a note
on `scene_patch` + `attach {target: wing_..., surface: roof_deck|wall:south|top|floor}`. A second campus call replaces the
scene; if the bridge fails the campus tool still succeeds. `--iterate` on the same session reloads the anchors as the
baseline and never re-sends them. Tests: `architect/test_campus_scene.py`.

Limits: faces approximate curved facades and rings (straight strips only); attached motifs cannot clip against the real
facade (anchors carry no blocks); `door:<side>` and `pad[i]` anchors are not provided for campus nodes yet (the door side is
in `info`).

## Phase 1B (campus half done by the bridge above; the rest not in this change)

- Model tools in `architect.py`: `scene_apply(ops)` -> `compile` -> `diff` -> `ghost_set` only for `set`,
  `ghost_clear` for `clear`; `describe()` goes back to the model instead of block counts.
- `campus.py` itself still emits raw ghosts (done: the anchor bridge lets the model patch a procedural campus; not yet:
  generating the campus from scene nodes, or reading kits via `palettes` with the live `registry_blocks` list).
- Anchors for upper-floor rooms (`pad[f.i]`), bridge ends, and footprint-exact walls for non-rect shapes.
- Substitution for non-kit mod blocks emitted by `interiors`/`services` (today: reported or dropped).
