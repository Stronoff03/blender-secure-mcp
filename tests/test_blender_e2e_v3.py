"""
End-to-end test for the v3 tools (arrange, measure, scene_audit, material_preset,
create_shape, boolean, describe/search helpers, render analysis ...).

    blender --background --factory-startup --python tests/test_blender_e2e_v3.py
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
from secure_mcp_bridge import handlers_pro  # noqa: E402
from blender_mcp_server import McpServer  # noqa: E402
from tool_schemas import TOOLS_BY_NAME  # noqa: E402
from schema_check import validate  # noqa: E402


def call(c, tool, args=None):
    """Like the MCP server: validate against the public schema, then forward."""
    args = args or {}
    validate(args, TOOLS_BY_NAME["blender_" + tool]["inputSchema"])
    if tool == "batch":
        args = McpServer._prepare_batch(args)
    return c.call(tool, args, timeout=120)


def expect_fail(c, tool, args, contains=None):
    try:
        call(c, tool, args)
    except CommandFailed as exc:
        if contains and contains not in str(exc):
            raise AssertionError("beklenen hata metni yok: %r -> %s" % (contains, exc))
        return str(exc)
    raise AssertionError("hata bekleniyordu: %s %r" % (tool, args))


def near(a, b, tol=1e-3):
    return abs(a - b) <= tol


def codes(audit):
    return {i["code"] for i in audit["issues"]}


def suite(c, errors):
    step = "?"
    try:
        step = "schema/preset sync"
        enum = set(TOOLS_BY_NAME["blender_material_preset"]["inputSchema"]["properties"]["preset"]["enum"])
        assert enum == set(handlers_pro.PRESETS), enum ^ set(handlers_pro.PRESETS)

        step = "reset + status"
        call(c, "clear_scene", {"keep_cameras_and_lights": False})
        st = call(c, "status")
        assert st["addon_version"] == "3.0.0", st

        step = "audit on empty-ish scene"
        call(c, "create_object", {"kind": "plane", "name": "Zemin", "size": 20})
        call(c, "create_object", {"kind": "cube", "name": "Masa", "size": 1, "scale": [1.6, 0.9, 0.75], "location": [0, 0, 5]})
        a = call(c, "scene_audit")
        assert {"no_camera", "dim_light", "floating", "no_material"} <= codes(a), codes(a)
        assert a["counts"]["error"] == 1, a["counts"]

        step = "arrange drop / relative / stack"
        r = call(c, "arrange", {"mode": "drop", "objects": ["Masa"]})
        assert near(r["moved"][0]["bbox_min"][2], 0.0), r
        call(c, "create_object", {"kind": "cylinder", "name": "Vazo", "radius": 0.06, "depth": 0.3, "location": [3, 3, 3]})
        r = call(c, "arrange", {"mode": "relative", "objects": ["Vazo"], "target": "Masa", "relation": "on_top_of"})
        vz = r["moved"][0]
        assert near(vz["bbox_min"][2], 0.75) and near(vz["location"][0], 0.0) and near(vz["location"][1], 0.0), vz
        r = call(c, "arrange", {"mode": "relative", "objects": ["Vazo"], "target": "Masa", "relation": "right_of", "gap": 0.1,
                                "align": "keep"})
        assert near(r["moved"][0]["bbox_min"][0], 0.8 + 0.1) and near(r["moved"][0]["bbox_min"][2], 0.75), r
        for i in range(3):
            call(c, "create_object", {"kind": "cube", "name": "Kutu%d" % i, "size": 0.3, "location": [5 + i, 5, 2]})
        r = call(c, "arrange", {"mode": "relative", "objects": ["Kutu0", "Kutu1", "Kutu2"], "target": "Masa",
                                "relation": "on_top_of", "stack": True})
        tops = [m["bbox_max"][2] for m in r["moved"]]
        assert near(tops[0], 1.05) and near(tops[1], 1.35) and near(tops[2], 1.65), tops

        step = "measure"
        m = call(c, "measure", {"objects": ["Kutu0", "Masa"]})
        p = m["pairs"][0]
        assert near(p["gap_xyz"][2], 0.0) and not p["boxes_intersect"] and "üstünde" in p["summary"], p
        m1 = call(c, "measure", {"objects": ["Masa"]})
        assert [round(v, 3) for v in m1["objects"][0]["size"]] == [1.6, 0.9, 0.75], m1

        step = "arrange distribute / grid / circle / align"
        names = []
        for i in range(6):
            n = "Top%d" % i
            names.append(n)
            call(c, "create_object", {"kind": "uv_sphere", "name": n, "radius": 0.2, "location": [i * 0.05, -4, 0.2 + 0.3 * i]})
        r = call(c, "arrange", {"mode": "align", "objects": names, "axis": "z", "align_to": "min", "target": "Zemin"})
        assert all(near(mv["bbox_min"][2], 0.0, 2e-3) for mv in r["moved"]), r
        r = call(c, "arrange", {"mode": "distribute", "objects": names, "axis": "x", "spacing": 0.1})
        xs = [mv["bbox_min"][0] for mv in r["moved"]]
        assert all(near(xs[i + 1] - xs[i], 0.5, 2e-3) for i in range(5)), xs
        r = call(c, "arrange", {"mode": "grid", "objects": names, "columns": 3, "spacing": 1.0, "origin": [0, -5, 0]})
        locs = [mv["location"] for mv in r["moved"]]
        assert near(locs[0][0], -1.0) and near(locs[2][0], 1.0) and near(locs[3][1] - locs[0][1], -1.0), locs
        r = call(c, "arrange", {"mode": "circle", "objects": names, "center": [0, -5, 0], "radius": 2.0})
        for mv in r["moved"]:
            d = ((mv["location"][0]) ** 2 + (mv["location"][1] + 5) ** 2) ** 0.5
            assert near(d, 2.0, 5e-3), mv
        expect_fail(c, "arrange", {"mode": "relative", "objects": ["Vazo"]}, contains="target")
        e = expect_fail(c, "arrange", {"mode": "drop", "objects": ["Vaz"]}, contains="Benzer adlar")
        assert "'Vazo'" in e, e

        step = "create_shape"
        r = call(c, "create_shape", {"kind": "lathe", "name": "Vazo2", "segments": 24, "location": [2, 0, 0],
                                     "profile": [[0, 0], [0.08, 0], [0.12, 0.15], [0.05, 0.3], [0.07, 0.35]]})
        assert near(r["bbox_max"][2], 0.35) and near(r["bbox_max"][0] - r["bbox_min"][0], 0.24, 5e-3), r
        assert bpy.data.objects["Vazo2"].data.uv_layers, "lathe uv"
        r = call(c, "create_shape", {"kind": "tube", "name": "Boru", "radius": 0.5, "inner_radius": 0.4, "depth": 1.0,
                                     "location": [4, 0, 0]})
        import bmesh
        bm = bmesh.new()
        bm.from_mesh(bpy.data.objects["Boru"].data)
        assert all(len(e_.link_faces) == 2 for e_ in bm.edges), "tube must be closed"
        assert bm.calc_volume(signed=True) > 0, "tube normals outward"
        bm.free()
        r = call(c, "create_shape", {"kind": "capsule", "name": "Kapsul", "radius": 0.25, "depth": 1.0, "location": [6, 0, 0]})
        assert near(r["bbox_max"][2], 1.0, 2e-3) and near(r["bbox_min"][2], 0.0, 2e-3), r
        r = call(c, "create_shape", {"kind": "prism", "name": "LDuvar", "height": 2.5, "location": [-6, 0, 0],
                                     "outline": [[0, 0], [4, 0], [4, 0.2], [0.2, 0.2], [0.2, 3], [0, 3]]})
        assert r["faces"] == 8 and near(r["bbox_max"][2], 2.5), r
        r = call(c, "create_shape", {"kind": "rounded_box", "name": "Dolap", "size": [1, 0.5, 2], "radius": 0.05,
                                     "location": [-3, 3, 1]})
        sz = [r["bbox_max"][i] - r["bbox_min"][i] for i in range(3)]
        assert near(sz[0], 1, 2e-3) and near(sz[1], 0.5, 2e-3) and near(sz[2], 2, 2e-3) and r["faces"] > 6, r
        r = call(c, "create_shape", {"kind": "stairs", "name": "Merdiven", "steps": 5, "rise": 0.18, "run": 0.28, "width": 1.2,
                                     "location": [-6, -6, 0]})
        assert near(r["bbox_max"][2], 0.9) and near(r["bbox_max"][1] - r["bbox_min"][1], 1.4), r
        expect_fail(c, "create_shape", {"kind": "prism", "outline": [[0, 0], [1, 1], [2, 2]]}, contains="alanı sıfır")
        for n in ("Vazo2", "Boru", "Kapsul", "LDuvar", "Dolap", "Merdiven"):
            pr = handlers_pro._mesh_problems(bpy.data.objects[n].data)
            assert not ({"inconsistent_normals", "inverted_normals", "non_manifold_edges"} & set(pr)), (n, pr)

        step = "boolean"
        call(c, "create_object", {"kind": "cube", "name": "Blok", "size": 2, "location": [10, 0, 1]})
        call(c, "create_object", {"kind": "cylinder", "name": "Delik", "radius": 0.4, "depth": 3, "location": [10, 0, 1]})
        r = call(c, "boolean", {"object": "Blok", "cutters": ["Delik"]})
        assert r["faces"][1] > r["faces"][0] and r["deleted_cutters"] == ["Delik"] and "warning" not in r, r
        assert "Delik" not in bpy.data.objects
        call(c, "create_object", {"kind": "cube", "name": "Uzak", "size": 1, "location": [30, 0, 1]})
        r = call(c, "boolean", {"object": "Blok", "cutters": ["Uzak"], "delete_cutters": False})
        assert "warning" in r and "Uzak" in bpy.data.objects, r
        call(c, "delete_objects", {"names": ["Uzak"]})

        step = "material presets (all)"
        for name in sorted(handlers_pro.PRESETS):
            r = call(c, "material_preset", {"preset": name})
            assert r["material"] == "MCP_" + name, r
            nt = bpy.data.materials[r["material"]].node_tree
            bad = [l for l in nt.links if not l.is_valid]
            assert not bad, (name, len(bad))
        r = call(c, "material_preset", {"preset": "wood", "objects": ["Masa"], "color": "#5A3A1E", "scale": 2})
        assert r["assigned_to"] == ["Masa"] and r["procedural"], r
        call(c, "material_preset", {"preset": "car_paint", "name": "Boya", "color": "#0A3D91", "roughness": 0.2,
                                    "objects": ["Kutu0", "Kutu1", "Kutu2"]})
        call(c, "material_preset", {"preset": "glass", "objects": ["Vazo", "Vazo2"]})
        call(c, "material_preset", {"preset": "concrete", "objects": ["Zemin"]})
        call(c, "material_preset", {"preset": "neon", "strength": 3, "color": [1, 0.2, 0.1]})
        e = expect_fail(c, "create_object", {"kind": "cube", "material": "MCP_wod"}, contains="Benzer adlar")
        assert "MCP_wood" in e, e

        step = "describe helpers"
        r = call(c, "node_graph", {"target_type": "material", "action": "search_nodes", "query": "noise"})
        assert any(h["type"] == "ShaderNodeTexNoise" for h in r["node_types"]), r
        r = call(c, "node_graph", {"target_type": "material", "action": "describe_nodes",
                                   "node_types": ["ShaderNodeTexNoise", "ShaderNodeMix", "ShaderNodeNope"]})
        d = {n["type"]: n for n in r["nodes"]}
        assert any(i["name"] == "Scale" for i in d["ShaderNodeTexNoise"]["inputs"]), d["ShaderNodeTexNoise"]
        assert "data_type" in d["ShaderNodeMix"]["properties"] and "enum_items" in d["ShaderNodeMix"]["properties"]["data_type"]
        assert "error" in d["ShaderNodeNope"], d["ShaderNodeNope"]
        r = call(c, "node_graph", {"target_type": "geometry_nodes", "action": "search_nodes", "query": "instance on points"})
        assert any(h["type"] == "GeometryNodeInstanceOnPoints" for h in r["node_types"]), r
        r = call(c, "manage_modifier", {"object": "Masa", "action": "describe", "modifier_type": "BEVEL"})
        assert "width" in r["properties"] and "segments" in r["properties"] and not bpy.data.objects["Masa"].modifiers, r
        r = call(c, "constraint", {"object": "Masa", "action": "describe", "constraint_type": "TRACK_TO"})
        assert "target" in r["properties"] and not bpy.data.objects["Masa"].constraints, r

        step = "scene_info detail"
        r = call(c, "get_scene_info", {"detail": "names", "limit": 500})
        assert "Masa" in r["objects"] and isinstance(r["objects"][0], str), r["objects"][:3]
        r = call(c, "get_scene_info", {"name_contains": "masa"})
        o = r["objects"][0]
        assert "bbox_min" in o and "rotation" not in o and r["type_counts"]["MESH"] >= 1, o
        r = call(c, "get_scene_info", {"name_contains": "masa", "detail": "full"})
        assert "rotation" in r["objects"][0] and "dimensions" in r["objects"][0], r["objects"][0]

        step = "camera orbit + lighting backdrop"
        r = call(c, "setup_camera", {"name": "Kam", "orbit_azimuth": 35, "orbit_elevation": 20, "frame_objects": ["Masa", "Kutu2"]})
        cam = bpy.data.objects["Kam"]
        assert cam.location.x > 0 and cam.location.y < 0 and cam.location.z > 0.5, tuple(cam.location)
        r = call(c, "lighting_preset", {"preset": "studio", "target_objects": ["Masa", "Kutu0", "Kutu1", "Kutu2"], "backdrop": True})
        assert r["backdrop"] == "MCP_Backdrop", r
        r2 = call(c, "lighting_preset", {"preset": "three_point", "target_objects": ["Masa", "Kutu0", "Kutu1", "Kutu2"]})
        assert "MCP_Backdrop" not in bpy.data.objects and near(r2["target_radius"], r["target_radius"]), (r, r2)

        step = "audit after fixes"
        a = call(c, "scene_audit")
        assert a["counts"]["error"] == 0, a
        assert not ({"no_camera", "no_light", "nothing_in_frame"} & codes(a)), codes(a)
        assert a["framing"]["frame_fill_pct"] > 5, a["framing"]
        assert "floating" in codes(a), "Kutu/Top nesneleri havada bırakıldı; raporlanmalı: %s" % codes(a)
        # flipped normals + sunk object must be detected
        call(c, "create_object", {"kind": "cube", "name": "Ters", "size": 1, "location": [12, 5, 0.5]})
        call(c, "edit_mesh", {"object": "Ters", "operation": "flip_normals"})
        call(c, "create_object", {"kind": "cube", "name": "Gomuk", "size": 1, "location": [8, 8, 0.2]})
        a = call(c, "scene_audit", {"objects": ["Ters", "Gomuk", "Zemin"]})
        assert {"inverted_normals", "sunk"} <= codes(a), codes(a)
        fix = [i for i in a["issues"] if i["code"] == "sunk"][0]
        assert "arrange" in fix["fix"], fix

        step = "render quality + analysis"
        call(c, "render_settings", {"engine": "EEVEE", "resolution_x": 320, "resolution_y": 180, "quality": "draft"})
        r = call(c, "render", {"filename": "renders/v3.png", "preview_max_size": 160})
        assert r["analysis"]["verdict"] in ("ok", "overexposed", "underexposed", "flat"), r["analysis"]
        print("render analysis (lit):", r["analysis"])
        lit = r["analysis"]["mean_brightness"]
        for o in list(bpy.data.collections["MCP_Lighting"].objects):
            o.hide_render = True
        call(c, "set_world", {"mode": "color", "color": [0, 0, 0], "strength": 0})
        a = call(c, "scene_audit")
        assert "no_light" in codes(a), codes(a)
        r = call(c, "render", {"filename": "renders/v3_dark.png", "return_image": False})
        print("render analysis (dark):", r["analysis"])
        assert r["analysis"]["verdict"] == "underexposed" and r["analysis"]["mean_brightness"] < lit and "images" not in r, r

        step = "batch compact + screenshot_after in background"
        r = call(c, "batch", {"commands": [
            {"tool": "create_object", "args": {"kind": "cube", "name": "B1"}},
            {"tool": "measure", "args": {"objects": ["B1"]}},
            {"tool": "get_object_info", "args": {"name": "Yok"}},
            {"tool": "create_object", "args": {"kind": "cube", "name": "B2"}},
        ], "screenshot_after": True})
        assert r["results"][0] == {"index": 0, "tool": "create_object", "ok": True, "result": {"name": "B1"}}, r["results"][0]
        assert "objects" in r["results"][1]["result"] and "note" in r and "screenshot" not in r, r
        r = call(c, "batch", {"commands": [{"tool": "create_object", "args": {"kind": "cube", "name": "B3"}}],
                              "screenshot_after": {"views": ["front", "top"]}})
        assert "screenshot_error" in r, r  # background Blender has no viewport
    except BaseException:
        errors.append("ADIM: %s\n%s" % (step, traceback.format_exc()))


def main():
    tmp_ws = tempfile.TemporaryDirectory()
    port = 19881
    srv = BridgeServer(port=port, python_mode="RESTRICTED", workspace_dir=tmp_ws.name)
    srv.start()
    errors = []
    worker = threading.Thread(target=suite, args=(BridgeClient(port=port), errors), daemon=True)
    worker.start()
    deadline = time.monotonic() + 300.0
    while worker.is_alive() and time.monotonic() < deadline:
        srv.process_pending_once()
        time.sleep(0.005)
    srv.stop()
    if worker.is_alive():
        print("V3 E2E TEST TIMED OUT")
        sys.exit(1)
    if errors:
        print("V3 E2E TEST FAILED:\n" + "\n".join(errors))
        sys.exit(1)
    print("ALL V3 E2E TESTS PASSED")
    try:
        tmp_ws.cleanup()
    except OSError:
        pass


if __name__ == "__main__":
    main()
