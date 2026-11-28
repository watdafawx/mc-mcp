"""Offline tests for cohesion.py (material discipline / anti-noise): python test_cohesion.py   (no Minecraft, no network).

1. checkerboard of 4+ unrelated blocks -> low score, facade noise flagged
2. monochrome shoebox -> monochrome warning
3. disciplined 60/30/10 build -> score >= 80, zero warnings
4. palette.texture keeps narrow piers crisp, still weathers big panels (before/after the calm-zone rule)
5. real massing.structure builds (steampunk, gothic, station_white, solarpunk), raw and textured -> clean
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import shapes  # noqa: E402,F401  imported first on purpose (massing imports shapes; avoids a circular import)
import massing  # noqa: E402
import palette as P  # noqa: E402
import cohesion as C  # noqa: E402

STONE = "minecraft:stone_bricks"


def check(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name, extra)
    if not cond:
        check.failed += 1


check.failed = 0


# ------------------------------------------------------------------------------------------------ 0. families

def test_families():
    fam = C.family
    check("family: deepslate bricks / cracked / stairs -> deepslate_brick",
          fam("minecraft:deepslate_bricks") == fam("minecraft:cracked_deepslate_bricks")
          == fam("minecraft:deepslate_brick_stairs[facing=north,half=top]") == "deepslate_brick",
          fam("minecraft:deepslate_brick_stairs"))
    check("family: cut copper / exposed / stairs -> copper",
          fam("minecraft:cut_copper") == fam("minecraft:exposed_cut_copper") == fam("minecraft:cut_copper_stairs") == "copper")
    check("family: stone ramp members fold into stone_bricks",
          fam("minecraft:mossy_stone_bricks") == fam("minecraft:stone") == fam(STONE))
    check("family: light_gray_concrete is a wall, minecraft:light is not",
          fam("minecraft:light_gray_concrete") == "light_gray_concrete" and fam("minecraft:light") is None)
    ignored = ["minecraft:air", "minecraft:orange_stained_glass", "connectedglass:borderless_glass", "minecraft:lantern",
               "minecraft:oak_leaves[persistent=true]", "luminax:cyan_luminax_block", "create:cogwheel", "minecraft:iron_bars"]
    check("family: air/glass/lights/foliage/functional ignored", all(fam(s) is None for s in ignored),
          [s for s in ignored if fam(s)])


# --------------------------------------------------------------------------------------------- 1. checkerboard

def test_noisy_checkerboard():
    mats = ["minecraft:stone_bricks", "minecraft:oak_planks", "minecraft:red_concrete", "minecraft:gold_block",
            "minecraft:blue_terracotta"]
    blocks = [[x, y, 0, mats[(x * 3 + y * 2) % len(mats)]] for x in range(24) for y in range(12)]
    r = C.analyze_cohesion([{"id": "noisy", "blocks": blocks}])
    print("     ", r.summary())
    check("noisy: cohesion score < 55", r.score < 55, r.score)
    check("noisy: facade noise flagged", any("facade noise" in w for w in r.warnings), r.warnings)
    check("noisy: transition rate > 0.55", r.metrics["transition_rate"] > 0.55, r.metrics["transition_rate"])
    check("noisy: no dominant material flagged", any("dominant" in w for w in r.warnings), r.warnings)
    check("noisy: to_dict is JSON-able and keeps the score",
          r.to_dict()["score"] == r.score and isinstance(r.to_dict()["metrics"], dict))
    # the other noise mode: many competing families on a small build
    many = [[x, 0, 0, f"minecraft:{c}_concrete"] for x, c in enumerate(
        ["white", "red", "blue", "green", "yellow", "black", "pink", "cyan", "lime"] * 6)] \
        + [[x, 1, 0, "minecraft:stone_bricks"] for x in range(54)]
    r2 = C.analyze_cohesion([many])
    check("noisy: > 6 competing families on a small build is flagged", any("competing" in w for w in r2.warnings),
          (r2.metrics["major_families"], r2.warnings))


# ----------------------------------------------------------------------------------------------- 2. monochrome

def test_monochrome():
    ghost = {"id": "box", "boxes": [[0, 0, 0, 20, 10, 14, "minecraft:stone", "hollow"]], "blocks": []}
    r = C.analyze_cohesion([ghost])
    print("     ", r.summary())
    check("monochrome: flagged", any("monochrome" in w for w in r.warnings), r.warnings)
    check("monochrome: top-1 family > 92%", r.metrics["top1_pct"] > 92, r.metrics["top1_pct"])
    check("monochrome: score docked below 80", r.score < 80, r.score)
    check("monochrome: summary names the problem", "monochrome" in r.summary())


# --------------------------------------------------------------------------------------------- 3. disciplined

def disciplined_ghost():
    """24 x 12 x 16 hall: stone-brick walls (primary), deepslate plinth + corner frames (secondary), copper trim band."""
    W, H, D = 23, 11, 15
    pal = {"wall": "minecraft:stone_bricks", "plinth": "minecraft:deepslate_bricks", "frame": "minecraft:deepslate_bricks",
           "trim": "minecraft:cut_copper", "glass": "minecraft:glass"}
    boxes = [
        [0, 0, 0, W, H, D, "wall", "walls"],
        [0, 0, 0, W, 1, D, "plinth", "walls"],                 # 2-row plinth
        [0, 2, 0, 1, H, 1, "frame"], [W - 1, 2, 0, W, H, 1, "frame"],   # corner piers
        [0, 2, D - 1, 1, H, D, "frame"], [W - 1, 2, D - 1, W, H, D, "frame"],
        [0, H, 0, W, H, D, "trim", "walls"],                   # copper cornice band
        [4, 4, 0, 9, 7, 0, "glass"], [14, 4, 0, 19, 7, 0, "glass"],  # windows (ignored by the metrics)
    ]
    return {"id": "disciplined", "palette": pal, "boxes": boxes, "blocks": []}


def test_disciplined():
    r = C.analyze_cohesion([disciplined_ghost()])
    print("     ", r.summary())
    m = r.metrics
    check("disciplined: score >= 80", r.score >= 80, r.score)
    check("disciplined: zero warnings", not r.warnings, r.warnings)
    check("disciplined: primary wall family carries 45..80%", 45 <= m["top1_pct"] <= 80, m["top1_pct"])
    check("disciplined: facade noise in the calm band (0.05..0.42)", 0.05 <= m["transition_rate"] <= 0.42,
          m["transition_rate"])
    check("disciplined: 3 structural families (wall, plinth/frame, trim)", m["families"] == 3, m["top_families"])
    # same build in raw [x,y,z,state] form and shifted by an origin gives the same verdict
    cells = [[x, y, z, s] for (x, y, z), s in C.collect([disciplined_ghost()]).items()]
    shifted = C.analyze_cohesion([{"origin": [100, 64, -30], "blocks": cells}])
    check("disciplined: raw block lists + origin shift analyse identically",
          shifted.metrics["transition_rate"] == m["transition_rate"] and shifted.score == r.score,
          (shifted.score, shifted.metrics["transition_rate"]))
    # a noisy repaint of the same shell scores far lower
    noisy = [[x, y, z, ["minecraft:stone_bricks", "minecraft:oak_planks", "minecraft:red_concrete",
                        "minecraft:gold_block", "minecraft:blue_terracotta"][(x + 2 * y + 3 * z) % 5]] for x, y, z, _ in cells]
    rn = C.analyze_cohesion(noisy)
    check("disciplined: a checkerboard repaint of the same shell scores lower by 30+", rn.score <= r.score - 30,
          f"{r.score} -> {rn.score}")


# ----------------------------------------------------------------------------------------------- 4. texture

def speckle(out_args, cells):
    return [b for b in out_args["blocks"] if (b[0], b[1], b[2]) in cells]


def test_texture_calm_zones():
    wall = [0, 0, 0, 14, 11, 10, STONE, "walls"]
    pier1 = [30, 0, 0, 30, 11, 0, STONE]        # 1-wide pier
    pier2 = [34, 0, 0, 35, 11, 0, STONE]        # 2-wide pier
    patch = [40, 0, 0, 41, 1, 0, STONE]         # tiny 2x2 patch
    args = {"id": "test/piers", "boxes": [wall, pier1, pier2, patch], "blocks": []}
    c1 = {(30, y, 0) for y in range(12)}
    c2 = {(x, y, 0) for x in (34, 35) for y in range(12)}
    c3 = {(x, y, 0) for x in (40, 41) for y in range(2)}
    small = c1 | c2 | c3
    wall_cells = {(x, y, z) for x in range(15) for y in range(12) for z in range(11) if x in (0, 14) or z in (0, 10)}

    after, n_after = P.texture(args)
    real_broad = P._broad
    try:
        P._broad = lambda *a, **k: True  # the old behaviour: every full block gets shaded
        before, n_before = P.texture(args)
    finally:
        P._broad = real_broad
    sb, sa = len(speckle(before, small)), len(speckle(after, small))
    print(f"      narrow pier/patch cells shaded: before {sb} -> after {sa}  (total shaded {n_before} -> {n_after})")
    check("texture: old behaviour speckled the narrow piers/patches", sb > 0, sb)
    check("texture: 1-wide pier stays crisp", not speckle(after, c1), speckle(after, c1)[:3])
    check("texture: 2-wide pier stays crisp", not speckle(after, c2), speckle(after, c2)[:3])
    check("texture: tiny 2x2 patch stays crisp", not speckle(after, c3), speckle(after, c3)[:3])
    ws = len(speckle(after, wall_cells))
    check("texture: the big continuous wall is still weathered (>= 15% of its 576 surface cells)",
          ws >= 0.15 * len(wall_cells), f"{ws}/{len(wall_cells)} = {ws / len(wall_cells):.1%}")
    check("texture: base block still dominates the wall (>= 55% untouched)",
          len(wall_cells) - ws >= 0.55 * len(wall_cells), f"{len(wall_cells) - ws}/{len(wall_cells)}")
    # explicit blocks follow the same rule: a lone column of blocks stays crisp, a 4x4 panel gets shaded
    col = [[0, y, 0, STONE] for y in range(12)]
    panel = [[10 + x, y, 0, STONE] for x in range(6) for y in range(6)]
    out, _ = P.texture({"id": "test/blocks", "boxes": [], "blocks": col + panel})
    got = {(b[0], b[1], b[2]): b[3] for b in out["blocks"]}
    check("texture: an explicit 1-wide column of blocks stays crisp",
          all(got.get((0, y, 0), STONE) == STONE for y in range(12)))
    check("texture: an explicit 6x6 panel of blocks is weathered",
          any(got[(10 + x, y, 0)] != STONE for x in range(6) for y in range(6)))


# ---------------------------------------------------------------------------------------------- 5. real builds

def test_real_structures():
    for kit in ("steampunk", "gothic", "station_white", "solarpunk"):
        for label, kw in (("15x11", dict(w=15, d=11, floors=2)),
                          ("21x13", dict(w=21, d=13, floor_hs=[9, 6], program=["machine_hall", "workshop"]))):
            blocks = massing.structure(shape="rect", kit=kit, **kw)
            raw = C.analyze_cohesion([{"id": f"{kit}/{label}", "blocks": blocks}])
            tex, _ = P.texture({"id": f"{kit}/{label}", "boxes": [], "blocks": blocks})
            textured = C.analyze_cohesion([tex])
            print(f"      {kit:14s} {label}: raw {raw.score} (noise {raw.metrics['transition_rate']:.2f}, "
                  f"top1 {raw.metrics['top1_pct']:.0f}%, {raw.metrics['major_families']} major) | "
                  f"textured {textured.score} (noise {textured.metrics['transition_rate']:.2f})")
            check(f"{kit} {label}: raw build scores >= 80 with no warnings", raw.score >= 80 and not raw.warnings,
                  (raw.score, raw.warnings))
            check(f"{kit} {label}: textured build scores >= 80 with no warnings",
                  textured.score >= 80 and not textured.warnings, (textured.score, textured.warnings))
            check(f"{kit} {label}: facade noise in the calm band", raw.metrics["transition_rate"] <= 0.42,
                  raw.metrics["transition_rate"])
    check("empty input -> neutral report, no crash", C.analyze_cohesion([]).metrics == {"structural": 0})


def main():
    test_families()
    test_noisy_checkerboard()
    test_monochrome()
    test_disciplined()
    test_texture_calm_zones()
    test_real_structures()
    print()
    print("FAILED" if check.failed else "ALL OK", check.failed)
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
