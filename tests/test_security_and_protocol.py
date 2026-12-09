"""
Unit tests for wire protocol, mutual HMAC authentication, SSRF defense,
JSON-schema validator, workspace path jail, and restricted Python code guard.

Runs with standard Python unittest (zero third-party packages).
"""

import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))
sys.path.insert(0, os.path.join(ROOT, "addon", "secure_mcp_bridge"))

import wire  # noqa: E402
from bridge_client import BridgeClient, BridgeError  # noqa: E402
from blender_mcp_server import McpServer  # noqa: E402
from schema_check import SchemaError, validate  # noqa: E402
from tool_schemas import TOOLS_BY_NAME, public_tool_list  # noqa: E402
import code_guard  # noqa: E402
import path_jail  # noqa: E402


class TestWireAndSecurity(unittest.TestCase):
    def test_wire_files_byte_identical(self):
        p1 = os.path.join(ROOT, "server", "wire.py")
        p2 = os.path.join(ROOT, "addon", "secure_mcp_bridge", "wire.py")
        with open(p1, "rb") as f1, open(p2, "rb") as f2:
            self.assertEqual(f1.read(), f2.read(), "server/wire.py ve addon/secure_mcp_bridge/wire.py birebir aynı olmalı")

    def test_http_ssrf_rejected_immediately(self):
        """An HTTP POST/GET request from a browser must fail on the 4-byte length header."""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        caught = []

        def server_side():
            conn, _ = srv.accept()
            try:
                wire.recv_frame(conn, wire.MAX_PREAUTH_FRAME)
            except wire.WireError as exc:
                caught.append(str(exc))
            finally:
                conn.close()
                srv.close()

        t = threading.Thread(target=server_side, daemon=True)
        t.start()
        cli = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        cli.sendall(b"POST / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        cli.close()
        t.join(timeout=2.0)
        self.assertEqual(len(caught), 1)
        self.assertIn("cerceve boyutu", caught[0])

    def test_rogue_server_detected_by_mutual_hmac(self):
        """If an impostor server doesn't know the key, BridgeClient rejects its auth_ok MAC."""
        wire.load_key(create=True)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def fake_server():
            conn, _ = srv.accept()
            try:
                wire.send_frame(conn, {"type": "hello", "proto": wire.PROTO, "nonce": wire.new_nonce()})
                _ = wire.recv_frame(conn, wire.MAX_PREAUTH_FRAME)
                # Send bogus server MAC
                wire.send_frame(conn, {"type": "auth_ok", "mac": "0" * 64})
            finally:
                conn.close()
                srv.close()

        t = threading.Thread(target=fake_server, daemon=True)
        t.start()
        client = BridgeClient(port=port)
        with self.assertRaises(BridgeError) as ctx:
            client.call("status")
        self.assertIn("Sunucu kimligi dogrulanamadi", str(ctx.exception))
        t.join(timeout=2.0)


class TestPathJail(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_relative_paths(self):
        abs_p, rel_p = path_jail.resolve_in_jail("renders/test_01.png", self.ws, allowed_exts=[".png"], create_parents=True)
        self.assertEqual(rel_p, "renders/test_01.png")
        self.assertTrue(abs_p.startswith(os.path.realpath(self.ws)))

    def test_rejects_traversal_and_absolute_paths(self):
        bad_paths = [
            "../secret.blend",
            "renders/../../outside.png",
            "/etc/passwd",
            "\\Windows\\System32\\cmd.exe",
            "C:\\Users\\test_user\\file.png",
            "C:file.png",
            "\\\\server\\share\\file.png",
            "CON.png",
            "renders/NUL.txt",
            "renders/bad\x00name.png",
            "renders/bad|name.png",
        ]
        for bp in bad_paths:
            with self.assertRaises(path_jail.PathJailError, msg="Should reject: %r" % bp):
                path_jail.resolve_in_jail(bp, self.ws)

    def test_rejects_disallowed_extension(self):
        with self.assertRaises(path_jail.PathJailError):
            path_jail.resolve_in_jail("script.py", self.ws, allowed_exts=[".png", ".jpg"])


class TestCodeGuard(unittest.TestCase):
    def test_allows_safe_procedural_code(self):
        code = """
import bpy
import bmesh
import math
from mathutils import Vector

v = Vector((1.0, 2.0, 3.0))
bm = bmesh.new()
bmesh.ops.create_cube(bm, size=2.0)
bm.free()
result = round(v.length * math.pi, 4)
"""
        compiled = code_guard.check_code(code)
        self.assertIsNotNone(compiled)

    def test_blocks_dangerous_constructs(self):
        bad_snippets = [
            "import os",
            "import subprocess",
            "import socket",
            "import sys",
            "from urllib import request",
            "open('C:/test.txt', 'w')",
            "eval('1+1')",
            "getattr(bpy, 'app')",
            "().__class__.__bases__[0].__subclasses__()",
            "bpy.ops.wm.save_as_mainfile(filepath='x.blend')",
            "bpy.ops.script.python_file_run()",
            "bpy.app.timers.register(lambda: None)",
            "bpy.context.preferences.filepaths.use_scripts_auto_execute = True",
            "bpy.data.filepath",
            "x = bpy; x.ops.wm.quit_blender()",
            "try:\n    pass\nexcept BaseException:\n    pass",
            "try:\n    pass\nexcept:\n    pass",
        ]
        for snippet in bad_snippets:
            with self.assertRaises(code_guard.GuardError, msg="Should block: %s" % snippet):
                code_guard.check_code(snippet)


class TestMcpStdioProtocol(unittest.TestCase):
    def test_initialize_and_tools_list(self):
        out = io.BytesIO()
        srv = McpServer(out_stream=out)
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}))
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        lines = [json.loads(line) for line in out.getvalue().decode("utf-8").splitlines()]
        self.assertEqual(lines[0]["id"], 1)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "blender-secure-mcp")
        tools = lines[1]["result"]["tools"]
        self.assertEqual(len(tools), 47)
        self.assertEqual(set(t["name"] for t in tools), set(TOOLS_BY_NAME.keys()))

    def test_schema_validation_catches_bad_args(self):
        schema = TOOLS_BY_NAME["blender_create_object"]["inputSchema"]
        validate({"kind": "cube", "size": 2.0, "location": [0, 0, 1]}, schema)
        with self.assertRaises(SchemaError):
            validate({"kind": "not_a_type"}, schema)
        with self.assertRaises(SchemaError):
            validate({"kind": "cube", "unknown_param": 123}, schema)

    def test_batch_validates_each_subcommand(self):
        ok = McpServer._prepare_batch({"commands": [
            {"tool": "create_object", "args": {"kind": "cube"}},
            {"tool": "blender_set_material", "args": {"material": "M"}},
        ]})
        self.assertEqual([c["tool"] for c in ok["commands"]], ["create_object", "set_material"])
        for bad in (
            [{"tool": "create_object", "args": {"kind": "nope"}}],
            [{"tool": "batch", "args": {"commands": []}}],
            [{"tool": "launch"}],
            [{"tool": "does_not_exist"}],
        ):
            with self.assertRaises(SchemaError):
                McpServer._prepare_batch({"commands": bad})

    def test_v32_schemas(self):
        pbr = TOOLS_BY_NAME["blender_pbr_material"]["inputSchema"]
        validate({"material": "P", "maps": {"base_color": "t/p.png"}, "seamless": True, "anti_tile": 0.7,
                  "derive": {"roughness": [0.3, 0.8], "bump": 0.4}}, pbr)
        validate({"material": "P", "maps": {"base_color": "t/p.png"}, "anti_tile": True,
                  "derive": {"roughness": True, "bump": True}}, pbr)
        for bad in ({"derive": {"normal": True}}, {"derive": {"roughness": [0.3]}}, {"anti_tile": 2},
                    {"seamless_blend": 0.9}):
            with self.assertRaises(SchemaError, msg=str(bad)):
                validate(dict({"material": "P", "maps": {"base_color": "p.png"}}, **bad), pbr)
        wall = TOOLS_BY_NAME["blender_place_on_wall"]["inputSchema"]
        validate({"object": "Tablo", "wall": "east", "center_height": 1.5, "offset": 0.3, "gap": 0.003}, wall)
        for bad in ({"object": "T"}, {"object": "T", "wall": "up"}, {"object": "T", "wall": "north", "x": 1}):
            with self.assertRaises(SchemaError, msg=str(bad)):
                validate(bad, wall)
        seam = TOOLS_BY_NAME["blender_make_seamless"]["inputSchema"]
        validate({"image": "t/p.png", "output": "t/p_tile.png", "blend": 0.3}, seam)
        for bad in ({}, {"image": "p.png", "blend": 0.6}, {"image": "p.png", "mode": "x"}):
            with self.assertRaises(SchemaError, msg=str(bad)):
                validate(bad, seam)
        validate({"fit_openings": False, "frame_color": "#FFFFFF", "door_color": "#8A6440"},
                 TOOLS_BY_NAME["blender_create_room"]["inputSchema"])

    def test_v31_schemas(self):
        validate({"material": "Parke", "maps": {"base_color": "textures/p.png", "normal": "textures/n.png"},
                  "tile_size_m": [1.2, 0.6], "projection": "BOX"}, TOOLS_BY_NAME["blender_pbr_material"]["inputSchema"])
        validate({"material": "P", "maps": {"roughness": "r.png"}, "tile_size_m": 2},
                 TOOLS_BY_NAME["blender_pbr_material"]["inputSchema"])
        for bad in ({"material": "P", "maps": {"diffuse": "x.png"}}, {"material": "P", "maps": {}, "tile_size_m": [1]},
                    {"maps": {"base_color": "x.png"}}):
            with self.assertRaises(SchemaError, msg=str(bad)):
                validate(bad, TOOLS_BY_NAME["blender_pbr_material"]["inputSchema"])
        validate({"image": "art/a.png", "height": 0.7, "frame": {"width": 0.04, "color": "#2B1D14"}},
                 TOOLS_BY_NAME["blender_image_plane"]["inputSchema"])
        with self.assertRaises(SchemaError):
            validate({"image": "a.png", "frame": {"bogus": 1}}, TOOLS_BY_NAME["blender_image_plane"]["inputSchema"])
        room = TOOLS_BY_NAME["blender_create_room"]["inputSchema"]
        validate({"size": [5, 4, 2.8], "openings": [{"wall": "north", "kind": "window", "width": 1.2}]}, room)
        with self.assertRaises(SchemaError):
            validate({"openings": [{"wall": "up"}]}, room)
        with self.assertRaises(SchemaError):
            validate({"openings": [{"kind": "door"}]}, room)
        validate({"preset": "interior", "inside": "Salon", "windows": ["Salon_Window_1"]},
                 TOOLS_BY_NAME["blender_lighting_preset"]["inputSchema"])
        validate({"inside": "Salon", "eye_height": 1.4}, TOOLS_BY_NAME["blender_setup_camera"]["inputSchema"])
        validate({"objects": ["A"], "method": "world_box", "tile_size_m": 0.5},
                 TOOLS_BY_NAME["blender_uv_unwrap"]["inputSchema"])
        for topic in ("interior", "textures"):
            self.assertIn(topic, TOOLS_BY_NAME["blender_guide"]["inputSchema"]["properties"]["topic"]["enum"])
            import guide
            self.assertTrue(guide.get_guide(topic))

    def test_batch_timeout_uses_step_timeouts(self):
        seen = {}

        class Fake:
            def call(self, cmd, params=None, timeout=60.0):
                seen["timeout"] = timeout
                return {"ok": True}
        srv = McpServer(client=Fake(), out_stream=io.BytesIO())
        srv.tool_call(1, {"name": "blender_batch", "arguments": {"commands": [
            {"tool": "render", "args": {"timeout_seconds": 3000}}, {"tool": "status"}]}})
        self.assertGreaterEqual(seen["timeout"], 3010.0)

    def test_oda_kur_prompt(self):
        import prompts
        msg = prompts.get_prompt("oda_kur", {"aciklama": "salon", "asset_klasoru": "assets"})
        text = msg["messages"][0]["content"]["text"]
        self.assertIn("salon", text)
        self.assertIn("blender_create_room", text)

    def _server_with_fake(self, result=None, delay=0.0):
        import time as _t

        class Fake:
            def call(self, cmd, params=None, timeout=60.0):
                if delay:
                    _t.sleep(delay)
                return dict(result or {"cmd": cmd})
        out = io.BytesIO()
        return McpServer(client=Fake(), out_stream=out), out

    @staticmethod
    def _lines(out):
        return [json.loads(l) for l in out.getvalue().decode("utf-8").splitlines()]

    def test_structured_content_and_prompts(self):
        srv, out = self._server_with_fake({"a": 1})
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}))
        srv._tool_call_safe(2, {"name": "blender_status", "arguments": {}})
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "prompts/list"}))
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "prompts/get",
                                    "params": {"name": "urun_cekimi", "arguments": {"nesne": "Vazo"}}}))
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 5, "method": "prompts/get",
                                    "params": {"name": "urun_cekimi", "arguments": {}}}))
        lines = {l.get("id"): l for l in self._lines(out)}
        self.assertIn("prompts", lines[1]["result"]["capabilities"])
        self.assertEqual(lines[2]["result"]["structuredContent"], {"a": 1})
        self.assertGreaterEqual(len(lines[3]["result"]["prompts"]), 4)
        self.assertIn("Vazo", lines[4]["result"]["messages"][0]["content"]["text"])
        self.assertEqual(lines[5]["error"]["code"], -32602)

    def test_no_structured_content_for_old_protocol(self):
        srv, out = self._server_with_fake({"a": 1})
        srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}))
        srv._tool_call_safe(2, {"name": "blender_status", "arguments": {}})
        res = [l for l in self._lines(out) if l.get("id") == 2][0]["result"]
        self.assertNotIn("structuredContent", res)

    def test_progress_and_cancel(self):
        srv, out = self._server_with_fake({"ok": True}, delay=2.5)
        srv._tool_call_safe(7, {"name": "blender_status", "arguments": {}, "_meta": {"progressToken": "tok"}})
        lines = self._lines(out)
        self.assertTrue(any(l.get("method") == "notifications/progress" and l["params"]["progressToken"] == "tok" for l in lines))
        self.assertTrue(any(l.get("id") == 7 for l in lines))
        srv2, out2 = self._server_with_fake({"ok": True}, delay=0.3)
        t = threading.Thread(target=srv2._tool_call_safe, args=(8, {"name": "blender_status", "arguments": {}}))
        t.start()
        srv2.handle_line(json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 8}}))
        t.join()
        self.assertFalse(any(l.get("id") == 8 for l in self._lines(out2)))

    def test_destructive_annotations(self):
        for name in ("blender_edit_mesh", "blender_batch", "blender_node_graph", "blender_delete_objects"):
            self.assertTrue(TOOLS_BY_NAME[name]["annotations"]["destructiveHint"], name)
        for t in public_tool_list():
            self.assertFalse(t["annotations"]["openWorldHint"])
            if t["annotations"]["readOnlyHint"]:
                self.assertFalse(t["annotations"]["destructiveHint"], t["name"])

    def test_guide_tool_is_local(self):
        """blender_guide answers without any Blender connection."""
        class NoBlender:
            def call(self, *a, **k):
                raise AssertionError("guide must not contact Blender")
        out = io.BytesIO()
        srv = McpServer(client=NoBlender(), out_stream=out)
        topics = TOOLS_BY_NAME["blender_guide"]["inputSchema"]["properties"]["topic"]["enum"]
        for topic in topics:
            srv._tool_call_safe(topic, {"name": "blender_guide", "arguments": {"topic": topic}})
        srv._tool_call_safe("bad", {"name": "blender_guide", "arguments": {"topic": "nope"}})
        lines = {l["id"]: l["result"] for l in self._lines(out)}
        self.assertFalse(lines["workflow"]["isError"])
        self.assertIn("blender_scene_audit", lines["workflow"]["content"][0]["text"])
        for topic in topics:
            self.assertGreater(len(lines[topic]["content"][0]["text"]), 300, topic)
        self.assertTrue(lines["bad"]["isError"])

    def test_batch_screenshot_after(self):
        cmds = [{"tool": "create_object", "args": {"kind": "cube"}}]
        self.assertEqual(McpServer._prepare_batch({"commands": cmds, "screenshot_after": True})["screenshot_after"], {})
        self.assertNotIn("screenshot_after", McpServer._prepare_batch({"commands": cmds, "screenshot_after": False}))
        ok = McpServer._prepare_batch({"commands": cmds, "screenshot_after": {"views": ["camera", "top"]}})
        self.assertEqual(ok["screenshot_after"]["views"], ["camera", "top"])
        with self.assertRaises(SchemaError):
            McpServer._prepare_batch({"commands": cmds, "screenshot_after": {"views": ["sideways"]}})
        with self.assertRaises(SchemaError):
            McpServer._prepare_batch({"commands": [{"tool": "guide", "args": {"topic": "workflow"}}]})

    def test_all_tool_schemas_are_wellformed(self):
        for t in public_tool_list():
            sch = t["inputSchema"]
            self.assertEqual(sch["type"], "object", t["name"])
            for req in sch.get("required", []):
                self.assertIn(req, sch["properties"], "%s: required '%s' tanımsız" % (t["name"], req))
            self.assertTrue(t["name"].startswith("blender_") and t["description"], t["name"])

    def test_old_addon_gets_actionable_message(self):
        """A new server talking to an older add-on must tell the agent how to fix it."""
        from bridge_client import CommandFailed

        class OldAddon:
            def call(self, cmd, params=None, timeout=60.0):
                raise CommandFailed("Bilinmeyen komut: %s" % cmd)
        out = io.BytesIO()
        srv = McpServer(client=OldAddon(), out_stream=out)
        srv._tool_call_safe(1, {"name": "blender_measure", "arguments": {"objects": ["A"]}})
        res = self._lines(out)[0]["result"]
        self.assertTrue(res["isError"])
        self.assertIn("install_addon.py", res["content"][0]["text"])

    def test_launcher_finds_blender_or_none(self):
        import blender_launcher
        path = blender_launcher.find_blender()
        self.assertTrue(path is None or os.path.isfile(path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
