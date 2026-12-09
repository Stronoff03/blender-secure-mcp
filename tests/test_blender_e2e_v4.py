"""
End-to-end test for v3.1: bug-fix regressions (create_object color, render format, batch
exceptions, collection delete, keyframe interpolation, hierarchy duplicate/scatter, volume nodes,
set_property key guard) and the interior/image tools (create_room, pbr_material, uv world_box,
image_plane, setup_camera inside, lighting_preset interior, scene_audit interior checks).

    blender --background --factory-startup --python tests/test_blender_e2e_v4.py

(Undo needs a window; it is checked against a live Blender instead, see README.)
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
from secure_mcp_bridge import handlers  # noqa: E402
from blender_mcp_server import McpServer  # noqa: E402
from tool_schemas import TOOLS_BY_NAME  # noqa: E402
from schema_check import validate  # noqa: E402


def call(c, tool, args=None):
    args = args or {}
    validate(args, TOOLS_BY_NAME["blender_" + tool]["inputSchema"])
    if tool == "batch":
        args = McpServer._prepare_batch(args)
    return c.call(tool, args, timeout=180)


def expect_fail(c, tool, args, contains=None):
    try:
        call(c, tool, args)
    except CommandFailed as exc:
        if contains and contains not in str(exc):
            raise AssertionError("beklenen hata metni yok: %r -> %s" % (contains, exc))
        return str(exc)
    raise AssertionError("hata bekleniyordu: %s %r" % (tool, args))


def inside(p, mn, mx, tol=1e-3):
    return all(mn[i] - tol <= p[i] <= mx[i] + tol for i in range(3))


def suite(c, errors):
    step = "?"
    try:
        step = "clear"
        call(c, "clear_scene", {"keep_cameras_and_lights": False})

        # ---------------- Phase 1 regressions ----------------
        step = "create_object color -> material"
        r = call(c, "create_object", {"kind": "cube", "name": "Red", "color": "#FF0000"})
        info = call(c, "get_object_info", {"name": "Red"})
        assert info["materials"] == ["MCP_Color_FF0000"], info["materials"]
        call(c, "create_object", {"kind": "uv_sphere", "name": "Red2", "color": "#FF0000", "location": [3, 0, 0]})
        assert call(c, "get_object_info", {"name": "Red2"})["materials"] == ["MCP_Color_FF0000"]
        call(c, "create_object", {"kind": "cube", "name": "Brick", "color": "#A03030", "location": [6, 0, 0]})
        assert call(c, "get_object_info", {"name": "Brick"})["materials"] == ["MCP_Color_A03030"], "named by sRGB hex"
        call(c, "delete_objects", {"names": ["Brick"]})

        step = "render: extension decides format"
        call(c, "setup_camera", {"orbit_azimuth": 30, "orbit_elevation": 20, "frame_objects": ["Red"]})
        call(c, "lighting_preset", {"preset": "studio"})
        call(c, "render_settings", {"engine": "WORKBENCH", "resolution_x": 160, "resolution_y": 90,
                                    "file_format": "JPEG"})
        r = call(c, "render", {"filename": "renders/fmt.png", "return_image": False})
        assert r["file"] == "renders/fmt.png" and "analysis" in r, r
        assert call(c, "render_settings", {})["file_format"] == "JPEG", "format restored"

        step = "batch keeps results after an unexpected exception"
        r = c.call("batch", {"stop_on_error": False, "commands": [
            {"tool": "create_object", "args": {"kind": "cube", "name": "B1", "location": [0, 5, 0]}},
            {"tool": "test_boom", "args": {}},
            {"tool": "create_object", "args": {"kind": "cube", "name": "B2", "location": [0, 8, 0]}},
        ]}, timeout=60)
        oks = [x["ok"] for x in r["results"]]
        assert oks == [True, False, True], r
        assert "Beklenmeyen" in r["results"][1]["error"], r["results"][1]

        step = "collection delete keeps children"
        call(c, "collection", {"action": "create", "name": "P"})
        call(c, "collection", {"action": "create", "name": "M", "parent": "P"})
        call(c, "collection", {"action": "create", "name": "K", "parent": "M"})
        call(c, "collection", {"action": "move_objects", "name": "M", "objects": ["B1"]})
        call(c, "collection", {"action": "move_objects", "name": "K", "objects": ["B2"]})
        r = call(c, "collection", {"action": "delete", "name": "M"})
        assert r["moved_to"] == "P" and r["moved_collections"] == ["K"], r
        names = call(c, "get_scene_info", {"detail": "names"})["objects"]
        assert "B1" in names and "B2" in names, names
        assert call(c, "get_object_info", {"name": "B1"})["collections"] == ["P"]

        step = "keyframe interpolation (slotted actions)"
        r = call(c, "animation", {"action": "insert_keyframe", "object": "B1", "data_path": "location",
                                  "frame": 1, "interpolation": "LINEAR"})
        assert "warning" not in r, r

        step = "set_property key guard"
        expect_fail(c, "set_property", {"target_type": "object", "target": "B1", "path": "['_secret']", "value": 1},
                    "güvenlik")

        step = "duplicate copies children"
        call(c, "create_object", {"kind": "cube", "name": "Seat", "size": 0.5, "location": [10, 0, 0.5]})
        call(c, "create_object", {"kind": "cylinder", "name": "Leg", "radius": 0.03, "depth": 0.5,
                                  "location": [10, 0, 0.25], "parent": "Seat"})
        r = call(c, "duplicate_object", {"name": "Seat", "offset": [1, 0, 0], "new_name": "Seat2"})
        assert r.get("children_copied") == 1, r
        kids = call(c, "get_object_info", {"name": "Seat2"})["children"]
        assert len(kids) == 1 and kids[0] != "Leg", kids
        leg2 = call(c, "get_object_info", {"name": kids[0]})
        assert abs(leg2["world_location"][0] - 11.0) < 1e-4, leg2["world_location"]

        step = "scatter copies children"
        r = call(c, "scatter", {"source": "Seat", "count": 3, "region_min": [20, 0, 0], "region_max": [25, 5, 0],
                                "seed": 1})
        assert r["created"] == 3, r
        cnt = call(c, "get_scene_info", {"collection": r["collection"], "detail": "names"})["total_matching_objects"]
        assert cnt == 6, cnt

        step = "volume shader nodes allowed"
        r = call(c, "node_graph", {"target_type": "material", "target": "Fog", "nodes": [
            {"name": "Vol", "type": "ShaderNodeVolumePrincipled"}],
            "links": [{"from_node": "Vol", "from_socket": "Volume", "to_node": "Material Output", "to_socket": "Volume"}]})
        assert "Vol" in r["created_nodes"], r

        # ---------------- create_room ----------------
        step = "create_room validation"
        expect_fail(c, "create_room", {"name": "Bad", "size": [4, 3, 2.6], "openings": [
            {"wall": "north", "width": 1.0, "offset": 0.0}, {"wall": "north", "width": 1.0, "offset": 0.5}]},
            "üst üste")
        expect_fail(c, "create_room", {"name": "Bad", "size": [4, 3, 2.6], "openings": [
            {"wall": "east", "width": 3.5}]}, "taşıyor")

        step = "create_room"
        call(c, "clear_scene", {"keep_cameras_and_lights": False})
        r = call(c, "create_room", {"name": "Salon", "size": [5, 4, 2.8], "openings": [
            {"wall": "north", "kind": "window", "width": 1.6, "height": 1.4, "offset": 0.5},
            {"wall": "east", "kind": "door", "offset": -1.0}]})
        imn, imx = r["interior_bbox_min"], r["interior_bbox_max"]
        assert [round(v, 3) for v in imn] == [-2.5, -2.0, 0.0] and [round(v, 3) for v in imx] == [2.5, 2.0, 2.8], r
        assert len(r["openings"]) == 2, r["openings"]
        win = r["openings"][0]
        assert win["kind"] == "window" and win["inward"][1] < -0.9, win
        wall_n = call(c, "get_object_info", {"name": r["objects"]["wall_n"]})
        assert wall_n["mesh"]["polygons"] > 6, "window hole cut"
        assert wall_n["mesh"]["uv_layers"], "uv"
        assert not [n for n in call(c, "get_scene_info", {"detail": "names"})["objects"] if "_Cut_" in n], "cutters removed"

        # ---------------- textures ----------------
        step = "pbr_material + world_box"
        call(c, "uv_unwrap", {"objects": [r["objects"]["floor"]], "method": "world_box", "tile_size_m": 1.0})
        res = call(c, "pbr_material", {"material": "Parke", "objects": [r["objects"]["floor"]], "tile_size_m": 1.2,
                                       "maps": {"base_color": "tex/albedo.png", "roughness": "tex/rough.png",
                                                "normal": "tex/normal.png", "ao": "tex/rough.png"}})
        assert res["maps"]["base_color"]["colorspace"] == "sRGB", res
        assert res["maps"]["normal"]["colorspace"] == "Non-Color", res
        g = call(c, "node_graph", {"target_type": "material", "target": "Parke", "action": "inspect"})
        links = {(l["from_node"], l["to_node"], l["to_socket"]) for l in g["links"]}
        assert any(t[1] == "Principled BSDF" and t[2] == "Normal" for t in links), links
        assert any(t[1] == "Principled BSDF" and t[2] == "Roughness" for t in links), links
        expect_fail(c, "pbr_material", {"material": "X", "maps": {"base_color": "../outside.png"}}, "")
        expect_fail(c, "pbr_material", {"material": "X", "maps": {"base_color": "tex/missing.png"}}, "bulunamadı")

        step = "node_graph image path"
        g = call(c, "node_graph", {"target_type": "material", "target": "Manual", "nodes": [
            {"name": "T", "type": "ShaderNodeTexImage", "properties": {"image": "tex/rough.png", "colorspace": "Non-Color"}}]})
        assert "T" in g["created_nodes"], g

        step = "image_plane"
        p = call(c, "image_plane", {"image": "tex/poster.png", "height": 0.5, "name": "Poster",
                                    "frame": {"width": 0.04, "color": "#2B1D14"}, "location": [0, 1.995, 1.5]})
        assert abs(p["size_m"][0] - 1.0) < 1e-3 and abs(p["size_m"][1] - 0.5) < 1e-3, p
        assert p.get("frame"), p
        m = call(c, "measure", {"objects": ["Poster"]})["objects"][0]
        assert abs(m["size"][0] - 1.08) < 0.01, m

        # ---------------- interior camera + lights ----------------
        step = "setup_camera inside"
        cam = call(c, "setup_camera", {"inside": "Salon", "orbit_azimuth": 30})
        assert cam["mode"] == "interior", cam
        assert inside(cam["location"], imn, imx), cam
        assert abs(cam["location"][2] - 1.5) < 1e-3, cam
        assert 14.0 <= cam["lens"] <= 35.0, cam

        step = "lighting_preset interior"
        call(c, "create_object", {"kind": "cylinder", "name": "Lamp", "radius": 0.2, "depth": 1.6,
                                  "location": [-2.0, -1.5, 0.8]})
        lp = call(c, "lighting_preset", {"preset": "interior", "inside": "Salon", "windows": [win["marker"]],
                                         "practicals": ["Lamp"]})
        types = [l["type"] for l in lp["lights"]]
        assert "SUN" in types and "POINT" in types and "AREA" in types, types
        for l in lp["lights"]:
            if l["type"] != "SUN":
                assert inside(l["location"], imn, imx, tol=0.1), l

        step = "scene_audit interior"
        a = call(c, "scene_audit", {})
        assert "light_outside_room" not in {i["code"] for i in a["issues"]}, a["issues"]
        floating = [o for i in a["issues"] if i["code"] in ("floating", "sunk") for o in i.get("objects", [])]
        assert not any(o.startswith("Lamp") for o in floating), ("touching the floor is not floating", floating)
        assert not any(o.startswith("Poster") for o in floating), ("a picture on the wall is not floating", floating)
        dup = [o for i in a["issues"] if i["code"] == "duplicate_vertices" for o in i.get("objects", [])]
        assert not any(o.startswith("Poster") for o in dup), ("frame mesh is watertight", dup)
        call(c, "create_shape", {"kind": "rounded_box", "name": "FloatBox", "size": [0.6, 0.6, 0.6],
                                 "location": [0, 0, 1.2]})
        a = call(c, "scene_audit", {})
        floating = [o for i in a["issues"] if i["code"] == "floating" for o in i.get("objects", [])]
        assert any(o.startswith("FloatBox") for o in floating), ("a box in mid-air is still floating", a["issues"])
        call(c, "delete_objects", {"names": ["FloatBox"]})
        call(c, "create_object", {"kind": "light", "light_type": "POINT", "name": "Outside", "location": [0, -6, 2]})
        a = call(c, "scene_audit", {})
        assert "light_outside_room" in {i["code"] for i in a["issues"]}, a["issues"]

        step = "interior render"
        call(c, "render_settings", {"engine": "EEVEE", "resolution_x": 320, "resolution_y": 180})
        r = call(c, "render", {"filename": "renders/room.png", "return_image": False})
        assert r["analysis"]["verdict"] in ("ok", "washed_out", "flat"), r["analysis"]
    except Exception:
        errors.append("ADIM: %s\n%s" % (step, traceback.format_exc()))


def _make_images(ws):
    """Test textures inside the workspace (main thread: bpy)."""
    os.makedirs(os.path.join(ws, "tex"), exist_ok=True)
    for name, (w, h), col in (("albedo", (64, 64), (0.6, 0.4, 0.2, 1)), ("rough", (32, 32), (0.5, 0.5, 0.5, 1)),
                              ("normal", (32, 32), (0.5, 0.5, 1.0, 1)), ("poster", (200, 100), (0.2, 0.3, 0.8, 1))):
        img = bpy.data.images.new("tmp_" + name, w, h)
        img.pixels[:] = list(col) * (w * h)
        img.filepath_raw = os.path.join(ws, "tex", name + ".png")
        img.file_format = "PNG"
        img.save()
        bpy.data.images.remove(img)


def main():
    tmp_ws = tempfile.TemporaryDirectory()
    _make_images(tmp_ws.name)

    def _boom(params, ctx):
        raise ZeroDivisionError("test")
    handlers.HANDLERS["test_boom"] = _boom

    port = 19884
    srv = BridgeServer(port=port, python_mode="RESTRICTED", workspace_dir=tmp_ws.name)
    srv.start()
    errors = []
    worker = threading.Thread(target=suite, args=(BridgeClient(port=port), errors), daemon=True)
    worker.start()
    deadline = time.monotonic() + 600.0
    while worker.is_alive() and time.monotonic() < deadline:
        srv.process_pending_once()
        time.sleep(0.005)
    srv.stop()
    handlers.HANDLERS.pop("test_boom", None)
    if worker.is_alive():
        print("V4 E2E TEST TIMED OUT")
        sys.exit(1)
    if errors:
        print("V4 E2E TEST FAILED:\n" + "\n".join(errors))
        sys.exit(1)
    print("ALL V4 E2E TESTS PASSED")
    try:
        tmp_ws.cleanup()
    except OSError:
        pass


if __name__ == "__main__":
    main()
