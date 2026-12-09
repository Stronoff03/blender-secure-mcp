"""
Secure Blender MCP server (stdio transport).

Implements the Model Context Protocol (JSON-RPC 2.0, newline-delimited over
stdin/stdout) and forwards tool calls to the 'Secure MCP Bridge' Blender add-on
over a mutually authenticated localhost connection.

  * 100% Python standard library - no third-party packages.
  * Talks only to 127.0.0.1; never opens any other network connection.
  * Arguments are validated against each tool's JSON schema before sending.
  * stdout carries only protocol messages; diagnostics go to stderr.
"""

import json
import os
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import time  # noqa: E402

import blender_launcher  # noqa: E402
import guide  # noqa: E402
import prompts  # noqa: E402
import wire  # noqa: E402
from bridge_client import BridgeClient, BridgeError, CommandFailed  # noqa: E402
from schema_check import SchemaError, validate  # noqa: E402
from tool_schemas import LOCAL_TOOLS, TOOLS_BY_NAME, public_tool_list  # noqa: E402

SERVER_NAME = "blender-secure-mcp"
SERVER_VERSION = "3.2.0"
SUPPORTED_PROTOCOLS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
MAX_LINE_BYTES = 32 * 1024 * 1024
BATCH_FORBIDDEN = {"blender_batch", "blender_launch", "blender_guide"}

INSTRUCTIONS = (
    "Blender'ı kontrol eden güvenli MCP sunucusu. Birimler metre, açılar derece, +Z yukarı, ön taraf -Y; renkler "
    "'#RRGGBB' veya lineer [r,g,b].\n"
    "AKIŞ: blender_status (bağlanamazsa blender_launch) -> blender_get_scene_info -> KUR -> YERLEŞTİR -> GÖRÜNÜM -> "
    "DENETLE -> GÖR. Ayrıntı ve örnekler: blender_guide topic='workflow' (diğer konular: modeling, materials, lighting, "
    "camera, rendering, geometry_nodes, dimensions, troubleshooting).\n"
    "KUR: create_object (primitifler), create_shape (lathe/prism/rounded_box/tube/capsule/stairs), create_mesh (özel), "
    "edit_mesh, boolean, manage_modifier, duplicate_object, scatter; oda kabuğu için create_room. Çok adımlı işleri "
    "blender_batch ile TEK çağrıda yap; screenshot_after ile sonucu aynı çağrıda gör.\n"
    "YERLEŞTİR: koordinat hesaplamak yerine blender_arrange (on_top_of, drop, grid, circle, align); duvara dayalı/asılı "
    "her şey için place_on_wall; doğrulama için blender_measure.\n"
    "GÖRÜNÜM: blender_material_preset (hazır kaliteli materyaller) veya set_material / node_graph; görüntü dosyalarından "
    "doku: pbr_material (+ uv_unwrap method='world_box'; tek renk görselinden derive, dikiş için seamless, tekrar için "
    "anti_tile), tablo/poster/ekran: image_plane; lighting_preset; "
    "setup_camera (orbit_azimuth + orbit_elevation + frame_objects). İÇ MEKÂN: setup_camera inside=<oda> ve "
    "lighting_preset preset='interior' (blender_guide topic='interior').\n"
    "DENETLE ve GÖR: iş bitmeden önce blender_scene_audit çağır ve error/warning'leri 'fix' alanındaki araçla düzelt; "
    "blender_viewport_screenshot (views ile çok açı) veya blender_render (analysis.verdict) ile sonucu doğrula.\n"
    "Parametre TAHMİN ETME: node_graph action='search_nodes'/'describe_nodes', manage_modifier/constraint "
    "action='describe', blender_get_property ile keşfet. Hata mesajlarındaki önerileri uygula. "
    "blender_execute_python son çaredir (kısıtlı modda import/dosya/sistem erişimi yok). Dosya işlemleri yalnızca MCP "
    "çalışma klasöründe yapılır. Her değişiklik blender_undo ile geri alınabilir."
)


def log(msg):
    try:
        sys.stderr.write("[blender-secure-mcp] %s\n" % msg)
        sys.stderr.flush()
    except Exception:
        pass


class McpServer:
    def __init__(self, client=None, out_stream=None):
        port = wire.DEFAULT_PORT
        env_port = os.environ.get("BLENDER_SECURE_MCP_PORT")
        if env_port:
            try:
                port = int(env_port)
                if not 1024 <= port <= 65535:
                    raise ValueError
            except ValueError:
                log("Geçersiz BLENDER_SECURE_MCP_PORT, varsayılan kullanılıyor.")
                port = wire.DEFAULT_PORT
        self.client = client or BridgeClient(port=port)
        self.out = out_stream or sys.stdout.buffer
        self.write_lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tool")
        self.initialized = False
        self.protocol = SUPPORTED_PROTOCOLS[-1]
        self._cancel_lock = threading.Lock()
        self._cancelled = set()

    # ------------------------------------------------------------------ io
    def send(self, msg):
        data = (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self.write_lock:
            self.out.write(data)
            self.out.flush()

    def send_error(self, msg_id, code, message, data=None):
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self.send({"jsonrpc": "2.0", "id": msg_id, "error": err})

    # ------------------------------------------------------------ dispatch
    def handle_line(self, raw):
        try:
            msg = json.loads(raw)
        except ValueError:
            self.send_error(None, -32700, "Parse error")
            return
        if isinstance(msg, list):
            # JSON-RPC batches were removed from MCP (2025-06-18); handle defensively.
            if not msg:
                self.send_error(None, -32600, "Invalid Request")
            for item in msg:
                self.handle_message(item)
            return
        self.handle_message(msg)

    def handle_message(self, msg):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            self.send_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
            return
        method = msg.get("method")
        msg_id = msg.get("id")
        is_request = "id" in msg and msg_id is not None
        if not isinstance(method, str):
            if is_request:
                self.send_error(msg_id, -32600, "Invalid Request")
            return  # responses from client (we never send requests) are ignored
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            if is_request:
                self.send_error(msg_id, -32602, "params bir nesne olmalı")
            return

        if not is_request:
            # Notifications: initialized, cancelled, roots/list_changed ... nothing to do.
            if method == "notifications/initialized":
                self.initialized = True
            elif method == "notifications/cancelled":
                # Blender cannot abort a running command, but the client no longer wants
                # the answer: per spec we must not send a response for it.
                rid = params.get("requestId")
                if rid is not None:
                    with self._cancel_lock:
                        self._cancelled.add(rid)
            return

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            self.protocol = version
            self.send_result(msg_id, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}, "prompts": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": "Secure Blender MCP", "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS,
            })
        elif method == "ping":
            self.send_result(msg_id, {})
        elif method == "tools/list":
            self.send_result(msg_id, {"tools": public_tool_list()})
        elif method == "prompts/list":
            self.send_result(msg_id, {"prompts": prompts.list_prompts()})
        elif method == "prompts/get":
            try:
                self.send_result(msg_id, prompts.get_prompt(params.get("name"), params.get("arguments") or {}))
            except KeyError as exc:
                self.send_error(msg_id, -32602, str(exc.args[0]))
        elif method == "tools/call":
            self.pool.submit(self._tool_call_safe, msg_id, params)
        else:
            self.send_error(msg_id, -32601, "Method not found: %s" % method)

    # ---------------------------------------------------------- tool calls
    def _tool_call_safe(self, msg_id, params):
        token = (params.get("_meta") or {}).get("progressToken") if isinstance(params.get("_meta"), dict) else None
        done = threading.Event()
        if token is not None and isinstance(token, (str, int)):
            threading.Thread(target=self._progress_heartbeat, args=(token, params.get("name"), done),
                             daemon=True).start()
        try:
            self.tool_call(msg_id, params)
        except Exception:
            log(traceback.format_exc())
            self.send_error(msg_id, -32603, "Internal error")
        finally:
            done.set()
            with self._cancel_lock:
                self._cancelled.discard(msg_id)

    def _progress_heartbeat(self, token, name, done):
        """Send notifications/progress every 2 s while a long Blender command runs."""
        t0 = time.monotonic()
        while not done.wait(2.0):
            elapsed = round(time.monotonic() - t0, 1)
            self.send({"jsonrpc": "2.0", "method": "notifications/progress",
                       "params": {"progressToken": token, "progress": elapsed,
                                  "message": "%s çalışıyor (%.0f sn)" % (name, elapsed)}})

    def _is_cancelled(self, msg_id):
        with self._cancel_lock:
            return msg_id in self._cancelled

    def send_result(self, msg_id, result):
        if self._is_cancelled(msg_id):
            return
        self.send({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def tool_call(self, msg_id, params):
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        tool = TOOLS_BY_NAME.get(name) if isinstance(name, str) else None
        if tool is None:
            self.send_error(msg_id, -32602, "Bilinmeyen araç: %s" % name)
            return
        if not isinstance(args, dict):
            self.send_error(msg_id, -32602, "arguments bir nesne olmalı")
            return
        try:
            validate(args, tool["inputSchema"])
            if name == "blender_batch":
                args = self._prepare_batch(args)
        except SchemaError as exc:
            self._send_tool_error(msg_id, "Geçersiz parametre: %s" % exc)
            return

        if name == "blender_guide":
            self.send_result(msg_id, {"content": [{"type": "text", "text": guide.get_guide(args["topic"])}],
                                      "isError": False})
            return
        if name in LOCAL_TOOLS:
            try:
                text = self._launch(args)
            except Exception as exc:  # noqa: BLE001 - reported to the client
                self._send_tool_error(msg_id, "Blender başlatılamadı: %s" % exc)
                return
            self.send_result(msg_id, {"content": [{"type": "text", "text": text}], "isError": False})
            return

        timeout = float(tool.get("_timeout", 60.0))
        for key in ("timeout_seconds",):
            if key in args:
                timeout = float(args[key]) + 10.0
        if name == "blender_batch":
            timeout = sum(
                float(c["args"]["timeout_seconds"]) + 10.0 if "timeout_seconds" in c["args"]
                else float(TOOLS_BY_NAME["blender_" + c["tool"]].get("_timeout", 60.0))
                for c in args["commands"])
            timeout = min(max(timeout, 60.0), 7000.0)
        cmd = name[len("blender_"):]
        try:
            result = self.client.call(cmd, args, timeout=timeout)
        except BridgeError as exc:
            self._send_tool_error(msg_id, str(exc))
            return
        except CommandFailed as exc:
            text = str(exc)
            if text.startswith("Bilinmeyen komut"):
                text += (" Blender'daki 'Secure MCP Bridge' eklentisi bu sunucudan eski görünüyor: "
                         "'python install_addon.py' çalıştırıp Blender'ı yeniden başlatın.")
            if exc.details:
                text += "\n\n" + str(exc.details)
            self._send_tool_error(msg_id, text)
            return

        content = []
        images = result.pop("images", None) or []
        if result:
            # Compact JSON: noticeably fewer tokens than indent=2, still easy for models to read.
            content.append({"type": "text", "text": json.dumps(result, ensure_ascii=False, separators=(", ", ": "))})
        for img in images:
            if isinstance(img, dict) and isinstance(img.get("data"), str):
                content.append({"type": "image", "data": img["data"], "mimeType": img.get("mimeType", "image/png")})
        if not content:
            content.append({"type": "text", "text": "Tamam."})
        response = {"content": content, "isError": False}
        if result and self.protocol >= "2025-06-18":
            response["structuredContent"] = result
        self.send_result(msg_id, response)

    @staticmethod
    def _prepare_batch(args):
        """Validate every sub-command against its own tool schema; normalise tool names."""
        cmds = []
        for i, item in enumerate(args["commands"]):
            tname = item["tool"]
            if not tname.startswith("blender_"):
                tname = "blender_" + tname
            sub = TOOLS_BY_NAME.get(tname)
            if sub is None or tname in BATCH_FORBIDDEN:
                raise SchemaError("commands[%d]: '%s' toplu işte kullanılamaz veya bilinmiyor" % (i, item["tool"]))
            sub_args = item.get("args") or {}
            validate(sub_args, sub["inputSchema"], "commands[%d].args" % i)
            cmds.append({"tool": tname[len("blender_"):], "args": sub_args})
        out = dict(args)
        out["commands"] = cmds
        shot = out.get("screenshot_after")
        if isinstance(shot, dict):
            validate(shot, TOOLS_BY_NAME["blender_viewport_screenshot"]["inputSchema"], "screenshot_after")
        elif shot:
            out["screenshot_after"] = {}
        else:
            out.pop("screenshot_after", None)
        return out

    def _launch(self, args):
        try:
            st = self.client.call("status", {}, timeout=10.0)
            return "Blender zaten çalışıyor ve köprü bağlı (%s, %s)." % (st.get("blender_version"), st.get("blend_file"))
        except (BridgeError, CommandFailed):
            pass
        blend = None
        if args.get("filename"):
            addon_dir = os.path.join(os.path.dirname(HERE), "addon", "secure_mcp_bridge")
            if addon_dir not in sys.path:
                sys.path.append(addon_dir)
            import path_jail  # noqa: E402 - stdlib-only module shared with the add-on
            blend, _ = path_jail.resolve_in_jail(args["filename"], None, allowed_exts=(".blend",), must_exist=True)
        exe, pid = blender_launcher.launch(blend)
        deadline = time.monotonic() + float(args.get("wait_seconds", 90))
        last = ""
        while time.monotonic() < deadline:
            time.sleep(1.5)
            try:
                st = self.client.call("status", {}, timeout=10.0)
                return "Blender başlatıldı (pid %d, %s) ve köprü hazır: %s" % (pid, exe, json.dumps(st, ensure_ascii=False))
            except (BridgeError, CommandFailed) as exc:
                last = str(exc)
        raise BridgeError("Blender başlatıldı (pid %d) ama köprü %ss içinde yanıt vermedi. Eklentinin kurulu olduğundan "
                          "emin olun (install_addon.py). Son hata: %s" % (pid, args.get("wait_seconds", 90), last))

    def _send_tool_error(self, msg_id, text):
        self.send_result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})

    # ---------------------------------------------------------------- loop
    def serve(self, in_stream=None):
        stream = in_stream or sys.stdin.buffer
        while True:
            raw = stream.readline(MAX_LINE_BYTES + 1)
            if not raw:
                break
            if len(raw) > MAX_LINE_BYTES:
                log("Çok uzun mesaj atlandı.")
                # discard the rest of the oversized line
                while raw and not raw.endswith(b"\n"):
                    raw = stream.readline(MAX_LINE_BYTES)
                self.send_error(None, -32600, "Mesaj çok büyük")
                continue
            raw = raw.strip()
            if not raw:
                continue
            try:
                self.handle_line(raw.decode("utf-8"))
            except UnicodeDecodeError:
                self.send_error(None, -32700, "Parse error (UTF-8 değil)")
        self.pool.shutdown(wait=True)


def main():
    log("Başlatıldı (v%s). Blender köprüsü: %s" % (SERVER_VERSION, wire.HOST))
    McpServer().serve()


if __name__ == "__main__":
    main()
