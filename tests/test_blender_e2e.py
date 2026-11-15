"""
End-to-end test inside real Blender 5.2 (--background --factory-startup).

Starts BridgeServer on 127.0.0.1, drives it from a separate thread via
BridgeClient (full TCP + mutual HMAC-SHA256 handshake), while the main Blender
thread pumps BridgeServer.process_pending_once().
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


def run_client_suite(client, srv, errors):
    try:
        # 1. status
        st = client.call("status")
        assert st["connected"] is True, st
        assert st["python_mode"] == "RESTRICTED", st

        # 2. clear_scene
        cl = client.call("clear_scene", {"keep_cameras_and_lights": False})
        assert "removed_objects" in cl, cl

        # 3. create_object (mesh, light, camera, curve, text, torus)
        c1 = client.call("create_object", {"kind": "cube", "name": "TestCube", "size": 2.0, "location": [1, 2, 3], "smooth": True})
        assert c1["name"] == "TestCube"
        sp = client.call("create_object", {"kind": "uv_sphere", "name": "TestSphere", "radius": 0.8, "location": [-2, 0, 1]})
        assert sp["name"] == "TestSphere"
        tr = client.call("create_object", {"kind": "torus", "name": "TestTorus", "major_radius": 1.2, "minor_radius": 0.3})
        assert tr["name"] == "TestTorus"
        lt = client.call("create_object", {"kind": "light", "name": "KeyLight", "light_type": "AREA", "energy": 500, "color": "#FFE8CC", "location": [3, -3, 4], "look_at": [0, 0, 0]})
        assert lt["name"] == "KeyLight"
        cv = client.call("create_object", {"kind": "curve", "name": "PipeCurve", "points": [[0, 0, 0], [0, 1, 1], [1, 2, 1]], "bevel_depth": 0.05})
        assert cv["name"] == "PipeCurve"

        # 4. get_scene_info & get_object_info
        sc = client.call("get_scene_info")
        assert sc["total_matching_objects"] == 5, sc
        oi = client.call("get_object_info", {"name": "TestCube"})
        assert oi["mesh"]["vertices"] == 8 and oi["mesh"]["polygons"] == 6, oi

        # 5. modify_object & duplicate_object
        mo = client.call("modify_object", {"name": "TestCube", "translate": [0, 0, 1], "rotate": [0, 0, 45], "scale": [1, 1, 2]})
        assert abs(mo["location"][2] - 4.0) < 1e-3, mo
        dp = client.call("duplicate_object", {"name": "TestSphere", "count": 2, "offset": [2, 0, 0], "new_name": "SphereCopy"})
        assert len(dp["created"]) == 2, dp

        # 6. set_material
        mt = client.call("set_material", {
            "material": "GoldMat",
            "objects": ["TestCube", "TestTorus"],
            "base_color": "#FFD700",
            "metallic": 0.95,
            "roughness": 0.15,
            "coat": 0.2,
        })
        assert mt["material"] == "GoldMat" and len(mt["assigned_to"]) == 2

        # 7. manage_modifier
        md = client.call("manage_modifier", {
            "object": "TestCube",
            "action": "add",
            "modifier_type": "BEVEL",
            "name": "MyBevel",
            "properties": {"width": 0.08, "segments": 3},
        })
        assert md["name"] == "MyBevel"
        ml = client.call("manage_modifier", {"object": "TestCube", "action": "list"})
        assert len(ml["modifiers"]) == 1

        # 8. object_operation
        op = client.call("object_operation", {"objects": ["TestCube"], "operation": "recalculate_normals"})
        assert op["updated"] == ["TestCube"]

        # 9. get_property & set_property (and verify blocked properties fail)
        gp = client.call("get_property", {"target_type": "object", "target": "KeyLight", "path": "data.energy"})
        assert abs(gp["value"] - 500.0) < 1e-3
        sp2 = client.call("set_property", {"target_type": "object", "target": "KeyLight", "path": "data.energy", "value": 750.0})
        assert abs(sp2["value"] - 750.0) < 1e-3
        try:
            client.call("get_property", {"target_type": "scene", "path": "render.filepath"})
            raise AssertionError("render.filepath should be blocked")
        except CommandFailed:
            pass

        # 10. animation
        an = client.call("animation", {"action": "insert_keyframe", "object": "TestCube", "data_path": "location", "frame": 1, "value": [1, 2, 4]})
        assert an["frame"] == 1

        # 11. setup_camera, set_world, render_settings
        cm = client.call("setup_camera", {"name": "MainCam", "location": [5, -5, 4], "frame_objects": ["TestCube", "TestTorus"], "lens": 50})
        assert cm["camera"] == "MainCam"
        wd = client.call("set_world", {"mode": "color", "color": "#10141A", "strength": 0.8})
        assert wd["mode"] == "color"
        rs = client.call("render_settings", {"engine": "WORKBENCH", "resolution_x": 160, "resolution_y": 120})
        assert rs["resolution"] == [160, 120]

        # 12. render & list_workspace & export & import & save_file
        rn = client.call("render", {"filename": "renders/quick_test.png", "preview_max_size": 128})
        assert rn["file"] == "renders/quick_test.png" and len(rn.get("images", [])) == 1
        ex = client.call("export", {"filename": "exports/cube.obj", "objects": ["TestCube"], "overwrite": True})
        assert ex["size_bytes"] > 0
        im = client.call("import", {"filename": "exports/cube.obj", "collection": "ImportedCol"})
        assert len(im["imported_objects"]) >= 1
        sv = client.call("save_file", {"filename": "scenes/test_scene.blend", "overwrite": True})
        assert sv["saved"] == "scenes/test_scene.blend"
        lw = client.call("list_workspace")
        paths = [f["path"] for f in lw["files"]]
        assert "renders/quick_test.png" in paths and "exports/cube.obj" in paths

        # 13. collection & delete_objects
        co = client.call("collection", {"action": "create", "name": "PropsCol"})
        assert co["collection"] == "PropsCol"
        dl = client.call("delete_objects", {"names": dp["created"]})
        assert len(dl["deleted"]) == 2

        # 14. execute_python in RESTRICTED mode (safe code succeeds, unsafe code fails, timeout works)
        py_ok = client.call("execute_python", {"code": "import math\nresult = [o.name for o in bpy.data.objects]\nprint('count=', len(result))"})
        assert "TestCube" in py_ok["result"] and "count=" in py_ok["stdout"], py_ok

        try:
            client.call("execute_python", {"code": "import os\nos.system('calc')"})
            raise AssertionError("import os should fail in RESTRICTED mode")
        except CommandFailed:
            pass

        try:
            client.call("execute_python", {"code": "while True:\n    pass", "timeout_seconds": 1})
            raise AssertionError("infinite loop should time out")
        except CommandFailed as exc:
            assert "zaman aşımı" in str(exc)

        # 15. execute_python in OFF mode
        srv.python_mode = "OFF"
        try:
            client.call("execute_python", {"code": "result = 1 + 1"})
            raise AssertionError("execute_python should fail in OFF mode")
        except CommandFailed as exc:
            assert "KAPALI" in str(exc)

    except BaseException:
        errors.append(traceback.format_exc())


def main():
    tmp_ws = tempfile.TemporaryDirectory()
    port = 19877
    srv = BridgeServer(port=port, python_mode="RESTRICTED", workspace_dir=tmp_ws.name)
    srv.start()
    client = BridgeClient(port=port)
    errors = []
    worker = threading.Thread(target=run_client_suite, args=(client, srv, errors), daemon=True)
    worker.start()

    deadline = time.monotonic() + 60.0
    while worker.is_alive() and time.monotonic() < deadline:
        srv.process_pending_once()
        time.sleep(0.01)

    srv.stop()
    tmp_ws.cleanup()

    if worker.is_alive():
        print("E2E TEST TIMED OUT")
        sys.exit(1)
    if errors:
        print("E2E TEST FAILED:\n" + "\n".join(errors))
        sys.exit(1)
    print("ALL BLENDER 5.2 E2E TESTS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    main()
