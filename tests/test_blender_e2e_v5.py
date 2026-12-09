"""
End-to-end test for v3.2: place_on_wall, make_seamless, pbr_material derive/seamless/anti_tile and the
window/door fittings of create_room.

    blender --background --factory-startup --python tests/test_blender_e2e_v5.py
"""

import os
import sys
import tempfile
import threading
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "addon"))
sys.path.insert(0, os.path.join(ROOT, "server"))

import bpy  # noqa: E402
from bridge_client import BridgeClient, CommandFailed  # noqa: E402
from secure_mcp_bridge.bridge_server import BridgeServer  # noqa: E402
from tool_schemas import TOOLS_BY_NAME  # noqa: E402
from schema_check import validate  # noqa: E402


def call(c, tool, args=None):
    args = args or {}
    validate(args, TOOLS_BY_NAME["blender_" + tool]["inputSchema"])
    return c.call(tool, args, timeout=180)


def expect_fail(c, tool, args, contains=None):
    try:
        call(c, tool, args)
    except CommandFailed as exc:
        if contains and contains not in str(exc):
            raise AssertionError("beklenen hata metni yok: %r -> %s" % (contains, exc))
        return str(exc)
    raise AssertionError("hata bekleniyordu: %s %r" % (tool, args))


def near(a, b, tol=0.01):
    return abs(a - b) <= tol


def box(c, name):
    return call(c, "measure", {"objects": [name]})["objects"][0]


def within(inner, outer, tol=0.01):
    return all(outer["bbox_min"][k] - tol <= inner["bbox_min"][k] and inner["bbox_max"][k] <= outer["bbox_max"][k] + tol
               for k in range(3))


def issues_for(audit, prefix, codes=None):
    return [(i["code"], o) for i in audit["issues"] if codes is None or i["code"] in codes
            for o in i.get("objects", []) if o.startswith(prefix)]


def suite(c, errors, ws):
    step = "?"
    try:
        call(c, "clear_scene", {"keep_cameras_and_lights": False})

        # ---------------- make_seamless ----------------
        step = "make_seamless"
        s = call(c, "make_seamless", {"image": "tex/grad.png"})
        assert s["output"] == "tex/grad_seamless.png", s
        assert os.path.isfile(os.path.join(ws, "tex", "grad_seamless.png")), "file written"
        assert s["seam_ratio_before"] > 10, s
        assert s["seam_ratio_after"] < 1.2, s
        # the untouched centre of the saved file must equal the source byte for byte (no colour-space
        # double conversion on save)
        src, out = _read_png(os.path.join(ws, "tex", "grad.png")), _read_png(os.path.join(ws, "tex", "grad_seamless.png"))
        diff = max(abs(src[y][x] - out[y][x]) for y in range(24, 40) for x in range(40 * 3, 88 * 3))
        assert diff <= 1, ("centre unchanged", diff)
        assert max(abs(src[y][x] - out[y][x]) for y in range(64) for x in (0, 1, 2)) > 20, "borders changed"
        expect_fail(c, "make_seamless", {"image": "tex/grad.png", "output": "tex/grad.png"}, "aynı")
        expect_fail(c, "make_seamless", {"image": "tex/grad.png", "output": "tex/grad.gif"}, "uzantı")
        expect_fail(c, "make_seamless", {"image": "../grad.png"})
        expect_fail(c, "make_seamless", {"image": "tex/missing.png"}, "bulunamadı")

        # ---------------- create_room with fittings ----------------
        step = "create_room fit_openings"
        r = call(c, "create_room", {"name": "Ev", "size": [5, 4, 2.8], "openings": [
            {"wall": "north", "kind": "window", "width": 1.4, "height": 1.3, "offset": 1.0},
            {"wall": "south", "kind": "door", "offset": 1.2}]})
        win, door = r["openings"]
        assert set(win["parts"]) == {"frame", "glass", "sill"}, win
        assert set(door["parts"]) == {"casing", "leaf", "handle"}, door
        info = call(c, "get_object_info", {"name": win["parts"]["glass"]})
        assert info["materials"] == ["MCP_WindowGlass"], info["materials"]
        opening_box = {"bbox_min": win["bbox_min"], "bbox_max": win["bbox_max"]}
        assert within(box(c, win["parts"]["frame"]), opening_box), (box(c, win["parts"]["frame"]), opening_box)
        assert within(box(c, win["parts"]["glass"]), opening_box), "glass inside the opening"
        sill = box(c, win["parts"]["sill"])
        assert near(sill["bbox_max"][2], win["bbox_min"][2], 0.002), ("sill top = window bottom", sill, win)
        assert sill["bbox_min"][1] < 2.0 - 0.02, ("sill sticks out of the wall into the room", sill)
        door_box = {"bbox_min": door["bbox_min"], "bbox_max": door["bbox_max"]}
        assert within(box(c, door["parts"]["leaf"]), door_box), "leaf inside the door opening"
        casing = box(c, door["parts"]["casing"])
        assert near(casing["bbox_min"][2], 0.0, 0.002) and near(casing["bbox_max"][2], 2.1, 0.002), casing
        a = call(c, "scene_audit", {})
        bad = [x for p in ("Ev_Window", "Ev_Door") for x in
               issues_for(a, p, {"duplicate_vertices", "non_manifold_edges", "inconsistent_normals", "inverted_normals"})]
        assert not bad, ("fittings are clean meshes", bad)

        step = "create_room without fittings"
        r2 = call(c, "create_room", {"name": "Bos", "size": [3, 3, 2.5], "location": [20, 0, 0], "fit_openings": False,
                                     "openings": [{"wall": "west", "kind": "window"}]})
        assert "parts" not in r2["openings"][0], r2["openings"][0]

        # ---------------- pbr_material: seamless + anti_tile + derive ----------------
        step = "pbr_material derive/seamless/anti_tile"
        res = call(c, "pbr_material", {"material": "Parke", "objects": ["Ev_Floor"], "tile_size_m": 1.2,
                                       "maps": {"base_color": "tex/planks.png"}, "seamless": True, "anti_tile": True,
                                       "derive": {"roughness": True, "bump": 0.3}})
        assert res["maps"]["base_color"]["file"] == "tex/planks_seamless.png", res
        assert res["seamless"]["base_color"]["seam_ratio_after"] < 1.2, res["seamless"]
        assert res["anti_tile"] == 1.0, res
        lo, hi = res["derived"]["luminance_range"]
        assert 0.0 <= lo < hi <= 1.0, res["derived"]
        assert res["derived"]["roughness"] == [0.35, 0.75] and res["derived"]["bump"] == 0.3, res["derived"]
        g = call(c, "node_graph", {"target_type": "material", "target": "Parke", "action": "inspect"})
        links = {(l["from_node"], l["to_node"], l["to_socket"]) for l in g["links"]}
        assert ("Derive_Roughness", "Principled BSDF", "Roughness") in links, links
        assert ("AntiTile_base_color", "Principled BSDF", "Base Color") in links, links
        assert any(t[1] == "Principled BSDF" and t[2] == "Normal" for t in links), links
        assert any(t[0] == "Map_base_color_B" for t in links), "second (offset) sample"
        # a real roughness map wins over the derived one
        res = call(c, "pbr_material", {"material": "Parke2", "maps": {"base_color": "tex/planks.png",
                                                                      "roughness": "tex/planks.png"},
                                       "derive": {"roughness": [0.2, 0.9]}})
        assert "roughness" not in res["derived"], res["derived"]
        expect_fail(c, "pbr_material", {"material": "X", "maps": {"roughness": "tex/planks.png"},
                                        "derive": {"bump": True}}, "base_color")

        # ---------------- place_on_wall ----------------
        step = "place_on_wall picture"
        call(c, "image_plane", {"image": "tex/grad.png", "height": 0.5, "name": "Tablo",
                                "frame": {"width": 0.03, "color": "#222222"}})
        p = call(c, "place_on_wall", {"room": "Ev", "object": "Tablo", "wall": "east", "center_height": 1.5, "offset": 0.3})
        assert "warning" not in p, p
        assert near(p["rotation"][2], -90.0, 0.01), p
        t = box(c, "Tablo")
        assert near(t["bbox_max"][0], 2.5 - 0.005, 0.002), ("flush against the east wall", t)
        assert near(t["center"][2], 1.5, 0.002) and near(t["center"][1], 0.3, 0.002), t
        a = call(c, "scene_audit", {})
        assert not issues_for(a, "Tablo", {"floating", "sunk"}), a["issues"]

        step = "place_on_wall furniture"
        call(c, "create_shape", {"kind": "rounded_box", "name": "Dolap", "size": [1.0, 0.6, 2.0], "radius": 0.02,
                                 "location": [0, 0, 3]})
        p = call(c, "place_on_wall", {"room": "Ev", "object": "Dolap", "wall": "north", "offset": -1.5, "bottom_height": 0})
        assert "warning" not in p, p
        d = box(c, "Dolap")
        assert near(d["bbox_max"][1], 2.0 - 0.005, 0.002) and near(d["bbox_min"][2], 0.0, 0.002), d
        assert near(d["center"][0], -1.5, 0.002) and near(d["size"][0], 1.0, 0.002), ("not turned", d)
        p = call(c, "place_on_wall", {"room": "Ev", "object": "Dolap", "wall": "west", "offset": 0.0, "bottom_height": 0})
        d = box(c, "Dolap")
        assert near(p["rotation"][2], 90.0, 0.01) and near(d["bbox_min"][0], -2.5 + 0.005, 0.002), (p, d)
        assert near(d["size"][1], 1.0, 0.002), ("wardrobe now runs along the west wall", d)

        step = "place_on_wall warnings"
        call(c, "create_shape", {"kind": "rounded_box", "name": "Sandik", "size": [0.8, 0.5, 0.6], "location": [0, 0, 3]})
        p = call(c, "place_on_wall", {"room": "Ev", "object": "Sandik", "wall": "south", "offset": 1.2, "bottom_height": 0})
        assert "kapı" in p.get("warning", ""), p
        call(c, "image_plane", {"image": "tex/grad.png", "height": 0.4, "name": "Afis"})
        p = call(c, "place_on_wall", {"room": "Ev", "object": "Afis", "wall": "north", "offset": 1.0, "center_height": 1.5})
        assert "pencere" in p.get("warning", ""), p
        p = call(c, "place_on_wall", {"room": "Ev", "object": "Afis", "wall": "north", "offset": 3.0, "center_height": 1.5})
        assert "boyunu" in p.get("warning", ""), p
        expect_fail(c, "place_on_wall", {"room": "Ev", "object": "Tablo_Frame", "wall": "east"}, "ebeveyn")
        expect_fail(c, "place_on_wall", {"object": "Sandik", "wall": "east", "room": "Yok"})

        step = "place_on_wall keep_rotation / room required"
        call(c, "modify_object", {"name": "Sandik", "rotation": [0, 0, 30]})
        p = call(c, "place_on_wall", {"room": "Ev", "object": "Sandik", "wall": "east", "keep_rotation": True, "bottom_height": 0})
        assert near(p["rotation"][2], 30.0, 0.01), p
        msg = expect_fail(c, "place_on_wall", {"object": "Sandik", "wall": "east"}, "room")
        assert "Ev" in msg and "Bos" in msg, msg

        step = "render with fittings"
        call(c, "delete_objects", {"names": ["Bos"], "include_children": True})
        call(c, "setup_camera", {"inside": "Ev", "orbit_azimuth": 200})
        call(c, "lighting_preset", {"preset": "interior", "inside": "Ev", "windows": [win["marker"]]})
        call(c, "render_settings", {"engine": "EEVEE", "resolution_x": 320, "resolution_y": 180})
        rr = call(c, "render", {"filename": "renders/v5.png", "return_image": False})
        assert rr["analysis"]["verdict"] in ("ok", "washed_out", "flat"), rr["analysis"]
    except Exception:
        errors.append("ADIM: %s\n%s" % (step, traceback.format_exc()))


def _read_png(path):
    """8-bit RGB/RGBA PNG -> rows of R,G,B values (stdlib only)."""
    import struct
    import zlib
    with open(path, "rb") as f:
        data = f.read()
    pos, idat, w, h, ctype = 8, b"", 0, 0, 0
    while pos < len(data):
        n, typ = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        if typ == b"IHDR":
            w, h, depth, ctype = struct.unpack(">IIBB", body[:10])
            assert depth == 8 and ctype in (2, 6), (depth, ctype)
        elif typ == b"IDAT":
            idat += body
        pos += 12 + n
    bpp = 4 if ctype == 6 else 3
    raw, stride, rows, prev = zlib.decompress(idat), w * bpp, [], bytearray(w * bpp)
    for y in range(h):
        ft, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b, cc = prev[i], (prev[i - bpp] if i >= bpp else 0)
            if ft == 1:
                line[i] = (line[i] + a) & 255
            elif ft == 2:
                line[i] = (line[i] + b) & 255
            elif ft == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif ft == 4:
                pa, pb, pc = abs(b - cc), abs(a - cc), abs(a + b - 2 * cc)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else cc)) & 255
        rows.append([line[i * bpp + k] for i in range(w) for k in range(3)])  # RGB only
        prev = line
    return rows


def _make_images(ws):
    """Non-tiling test textures inside the workspace (main thread: bpy + numpy)."""
    import numpy as np
    os.makedirs(os.path.join(ws, "tex"), exist_ok=True)
    h, w = 64, 128
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    grad = np.stack([x / (w - 1), y / (h - 1), np.full_like(x, 0.3), np.ones_like(x)], axis=-1)
    plank = ((x // 32) % 2) * 0.15 + 0.45 + 0.1 * np.sin(y * 0.3)
    seam = np.where(x % 32 == 0, 0.5, 1.0)
    planks = np.stack([plank * seam, plank * 0.7 * seam, plank * 0.45 * seam, np.ones_like(x)], axis=-1)
    for name, arr in (("grad", grad), ("planks", planks)):
        img = bpy.data.images.new("tmp_" + name, w, h)
        img.pixels.foreach_set(arr.astype(np.float32).ravel())
        img.filepath_raw = os.path.join(ws, "tex", name + ".png")
        img.file_format = "PNG"
        img.save()
        bpy.data.images.remove(img)


def main():
    tmp_ws = tempfile.TemporaryDirectory()
    _make_images(tmp_ws.name)
    port = 19885
    srv = BridgeServer(port=port, python_mode="RESTRICTED", workspace_dir=tmp_ws.name)
    srv.start()
    errors = []
    worker = threading.Thread(target=suite, args=(BridgeClient(port=port), errors, tmp_ws.name), daemon=True)
    worker.start()
    deadline = time.monotonic() + 600.0
    while worker.is_alive() and time.monotonic() < deadline:
        srv.process_pending_once()
        time.sleep(0.005)
    srv.stop()
    if worker.is_alive():
        errors.append("ZAMAN AŞIMI")
    if errors:
        print("\n".join(errors))
        print("V5 E2E TESTS FAILED")
        sys.stdout.flush()
        os._exit(1)
    print("ALL V5 E2E TESTS PASSED")
    sys.stdout.flush()
    os._exit(0)


main()
