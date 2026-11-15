"""
End-to-end test for the v2 tools, inside real Blender (--background --factory-startup).

    blender --background --factory-startup --python tests/test_blender_e2e_v2.py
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
from blender_mcp_server import McpServer  # noqa: E402


def expect_fail(fn, *args, contains=None):
    try:
        fn(*args)
    except CommandFailed as exc:
        if contains and contains not in str(exc):
            raise AssertionError("beklenen hata metni yok: %r -> %s" % (contains, exc))
        return str(exc)
    raise AssertionError("hata bekleniyordu: %r" % (args,))


def suite(c, errors):
    step = "?"
    try:
        step = "reset"
        c.call("clear_scene", {"keep_cameras_and_lights": False})

        step = "create_mesh pyramid"
        r = c.call("create_mesh", {"name": "Pyramid", "vertices": [[-1, -1, 0], [1, -1, 0], [1, 1, 0], [-1, 1, 0], [0, 0, 1.5]],
                                   "faces": [[3, 2, 1, 0], [0, 1, 4], [1, 2, 4], [2, 3, 4], [3, 0, 4]], "location": [4, 0, 0]})
        assert r["vertices"] == 5 and r["faces"] == 5, r
        assert bpy.data.objects["Pyramid"].data.uv_layers, "auto_uv"
        expect_fail(c.call, "create_mesh", {"vertices": [[0, 0, 0]], "faces": [[0, 1, 2]]}, contains="faces[0]")

        step = "edit_mesh extrude top"
        c.call("create_object", {"kind": "cube", "name": "Box"})
        r = c.call("edit_mesh", {"object": "Box", "operation": "extrude", "select_normal": [0, 0, 1], "distance": 1.0})
        assert r["selected_faces"] == 1, r
        assert abs(r["dimensions"][2] - 3.0) < 1e-3, r
        step = "edit_mesh inset+bevel+subdivide"
        r = c.call("edit_mesh", {"object": "Box", "operation": "inset", "select_normal": [0, 0, 1], "thickness": 0.2})
        assert r["faces"][1] > r["faces"][0], r
        r = c.call("edit_mesh", {"object": "Box", "operation": "bevel", "width": 0.05, "segments": 2})
        assert r["vertices"][1] > r["vertices"][0], r
        r = c.call("edit_mesh", {"object": "Box", "operation": "bisect", "plane_co": [0, 0, 0.5], "plane_no": [0, 0, 1],
                                 "clear_outer": True, "fill": True})
        assert r["dimensions"][2] < 2.0, r
        c.call("create_object", {"kind": "plane", "name": "Ground", "size": 20})
        r = c.call("edit_mesh", {"object": "Ground", "operation": "subdivide", "cuts": 8})
        assert r["faces"][1] == 81, r
        r = c.call("edit_mesh", {"object": "Ground", "operation": "randomize", "amount": 0.1, "seed": 3})
        expect_fail(c.call, "edit_mesh", {"object": "Box", "operation": "extrude", "select_normal": [0, 0, 1],
                                          "select_box_min": [100, 100, 100]}, contains="yüz yok")
        oi = c.call("get_object_info", {"name": "Pyramid", "include_geometry": True, "geometry_space": "world"})
        assert len(oi["mesh"]["vertex_coords"]) == 5 and abs(oi["mesh"]["vertex_coords"][0][0] - 3.0) < 1e-4, oi["mesh"]

        step = "node_graph material"
        r = c.call("node_graph", {"target_type": "material", "target": "Marble", "assign_to": ["Box"],
                                  "nodes": [
                                      {"name": "Noise", "type": "ShaderNodeTexNoise", "inputs": {"Scale": 8.0, "Detail": 6.0}},
                                      {"name": "Ramp", "type": "ShaderNodeValToRGB"},
                                      {"name": "Principled BSDF", "inputs": {"Roughness": 0.2}},
                                  ],
                                  "links": [
                                      {"from_node": "Noise", "from_socket": "Fac", "to_node": "Ramp", "to_socket": "Fac"},
                                      {"from_node": "Ramp", "from_socket": "Color", "to_node": "Principled BSDF", "to_socket": "Base Color"},
                                  ]})
        assert r["created_nodes"] == ["Noise", "Ramp"] and r["assigned_to"] == ["Box"] and "invalid_links" not in r, r
        ins = c.call("node_graph", {"target_type": "material", "target": "Marble", "action": "inspect"})
        assert any(l["from_node"] == "Ramp" for l in ins["links"]), ins
        mix = c.call("node_graph", {"target_type": "material", "target": "Marble",
                                    "nodes": [{"name": "Mix", "type": "ShaderNodeMix", "properties": {"data_type": "RGBA"},
                                               "inputs": {"A": "#FF0000", "Factor": 0.3}}]})
        assert mix["created_nodes"] == ["Mix"], mix
        expect_fail(c.call, "node_graph", {"target_type": "material", "target": "Marble",
                                           "nodes": [{"name": "S", "type": "ShaderNodeScript"}]}, contains="engelli")
        expect_fail(c.call, "node_graph", {"target_type": "material", "target": "Marble",
                                           "nodes": [{"name": "Noise", "inputs": {"NoSuchSocket": 1}}]}, contains="Mevcut")

        step = "node_graph world"
        r = c.call("node_graph", {"target_type": "world", "clear": True,
                                  "nodes": [{"name": "Bg", "type": "ShaderNodeBackground", "inputs": {"Color": "#203040", "Strength": 0.5}}],
                                  "links": [{"from_node": "Bg", "to_node": "World Output", "to_socket": "Surface"}]})
        assert r["link_count"] == 1, r

        step = "node_graph geometry nodes"
        c.call("create_object", {"kind": "cube", "name": "GNHost", "location": [-4, 0, 0]})
        r = c.call("node_graph", {"target_type": "geometry_nodes", "target": "GNHost",
                                  "interface": [{"name": "Size", "socket_type": "NodeSocketFloat", "default_value": 0.3}],
                                  "nodes": [
                                      {"name": "Points", "type": "GeometryNodeMeshToPoints"},
                                      {"name": "Inst", "type": "GeometryNodeInstanceOnPoints"},
                                      {"name": "Cube", "type": "GeometryNodeMeshCube"},
                                      {"name": "Real", "type": "GeometryNodeRealizeInstances"},
                                  ],
                                  "remove_links": [{"from_node": "Group Input", "from_socket": "Geometry", "to_node": "Group Output", "to_socket": "Geometry"}],
                                  "links": [
                                      {"from_node": "Group Input", "from_socket": "Geometry", "to_node": "Points", "to_socket": "Mesh"},
                                      {"from_node": "Points", "from_socket": "Points", "to_node": "Inst", "to_socket": "Points"},
                                      {"from_node": "Cube", "from_socket": "Mesh", "to_node": "Inst", "to_socket": "Instance"},
                                      {"from_node": "Group Input", "from_socket": "Size", "to_node": "Inst", "to_socket": "Scale"},
                                      {"from_node": "Inst", "to_node": "Real"},
                                      {"from_node": "Real", "to_node": "Group Output", "to_socket": "Geometry"},
                                  ],
                                  "modifier_inputs": {"Size": 0.25}})
        assert "invalid_links" not in r, r
        bpy.context.view_layer.update()
        deps = bpy.context.evaluated_depsgraph_get()
        ev = bpy.data.objects["GNHost"].evaluated_get(deps)
        nv = len(ev.data.vertices)
        assert nv == 8 * 8, "GN çıktısı 64 köşe olmalı, %d" % nv

        step = "constraint"
        c.call("setup_camera", {"name": "Cam", "location": [8, -8, 6], "look_at": [0, 0, 0]})
        r = c.call("constraint", {"object": "Cam", "action": "add", "constraint_type": "TRACK_TO", "properties": {"target": "Box"}})
        assert r["constraints"][0]["target"] == "Box", r
        r = c.call("constraint", {"object": "Cam", "action": "remove", "name": r["constraint"]})
        assert r["constraints"] == [], r

        step = "lighting_preset"
        for p in ("three_point", "studio", "outdoor", "dramatic", "night"):
            r = c.call("lighting_preset", {"preset": p})
            assert r["lights"], r
        r = c.call("lighting_preset", {"preset": "three_point"})
        lights = [o for o in bpy.data.collections["MCP_Lighting"].objects]
        assert len(lights) == 3, [o.name for o in lights]

        step = "scatter"
        c.call("create_object", {"kind": "ico_sphere", "name": "Rock", "radius": 0.2})
        r = c.call("scatter", {"source": "Rock", "surface": "Ground", "count": 40, "seed": 1, "scale_min": 0.5,
                               "scale_max": 1.5, "min_distance": 0.5, "align_to_normal": True, "hide_source": True})
        assert r["created"] > 20, r
        r2 = c.call("scatter", {"source": "Rock", "count": 10, "region_min": [-2, -2, 0], "region_max": [2, 2, 0],
                                "collection": "BoxScatter"})
        assert r2["created"] == 10, r2

        step = "uv_unwrap"
        r = c.call("uv_unwrap", {"objects": ["Box"], "method": "smart_project"})
        print("uv method used:", r["method"])
        assert r["uv_layers"]["Box"], r
        r = c.call("uv_unwrap", {"objects": ["Pyramid"], "method": "cube_project"})
        assert r["method"] == "cube_project", r

        step = "modifier pointer security"
        expect_fail(c.call, "manage_modifier", {"object": "Box", "action": "add", "modifier_type": "BEVEL",
                                                "properties": {"_private": 1}}, contains="güvenlik")
        expect_fail(c.call, "animation", {"action": "insert_keyframe", "object": "Box", "data_path": "data.filepath",
                                          "value": "x"})

        step = "batch"
        srv_side = McpServer._prepare_batch({"commands": [
            {"tool": "create_object", "args": {"kind": "uv_sphere", "name": "B1", "location": [0, 5, 1]}},
            {"tool": "set_material", "args": {"material": "Red", "objects": ["B1"], "base_color": "#CC2222"}},
            {"tool": "edit_mesh", "args": {"object": "B1", "operation": "smooth", "factor": 0.5}},
            {"tool": "get_object_info", "args": {"name": "Missing"}},
            {"tool": "create_object", "args": {"kind": "cube", "name": "NeverMade"}},
        ]})
        r = c.call("batch", srv_side)
        assert r["completed"] == 3 and len(r["results"]) == 4 and not r["results"][3]["ok"], r
        assert "NeverMade" not in bpy.data.objects

        step = "pagination"
        p1 = c.call("get_scene_info", {"limit": 5})
        assert p1["has_more"] and p1["next_offset"] == 5 and len(p1["objects"]) == 5, p1
        p2 = c.call("get_scene_info", {"limit": 5, "offset": p1["next_offset"]})
        assert {o["name"] for o in p1["objects"]}.isdisjoint({o["name"] for o in p2["objects"]})
        assert "objects" not in p1["collection_tree"], p1["collection_tree"]
        ni = c.call("node_graph", {"target_type": "material", "target": "Marble", "action": "inspect", "limit": 2})
        assert ni["has_more"] and len(ni["nodes"]) == 2, ni

        step = "render check"
        c.call("render_settings", {"engine": "WORKBENCH", "resolution_x": 160, "resolution_y": 90})
        r = c.call("render", {"filename": "renders/v2.png", "preview_max_size": 128})
        assert r.get("images"), r
        lw = c.call("list_workspace", {"extension": "png", "limit": 1})
        assert lw["count"] == 1 and lw["files"][0]["path"].endswith(".png"), lw
    except BaseException:
        errors.append("ADIM: %s\n%s" % (step, traceback.format_exc()))


def main():
    tmp_ws = tempfile.TemporaryDirectory()
    port = 19878
    srv = BridgeServer(port=port, python_mode="RESTRICTED", workspace_dir=tmp_ws.name)
    srv.start()
    errors = []
    worker = threading.Thread(target=suite, args=(BridgeClient(port=port), errors), daemon=True)
    worker.start()
    deadline = time.monotonic() + 180.0
    while worker.is_alive() and time.monotonic() < deadline:
        srv.process_pending_once()
        time.sleep(0.01)
    srv.stop()
    if worker.is_alive():
        print("V2 E2E TEST TIMED OUT")
        sys.exit(1)
    if errors:
        print("V2 E2E TEST FAILED:\n" + "\n".join(errors))
        sys.exit(1)
    print("ALL V2 E2E TESTS PASSED")
    try:
        tmp_ws.cleanup()
    except OSError:
        pass


if __name__ == "__main__":
    main()
