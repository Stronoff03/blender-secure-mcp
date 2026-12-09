"""
Localhost TCP bridge server running inside Blender.

Security properties:
  * Binds strictly to 127.0.0.1 (loopback only).
  * Uses SO_EXCLUSIVEADDRUSE on Windows to prevent port hijacking.
  * Mutual HMAC-SHA256 challenge-response handshake per connection; shared key
    is never sent over the wire.
  * Pre-authentication frames are capped at 2 KiB and 4-byte length-prefixed,
    so HTTP/browser requests (e.g. "GET /" = 0x47455420 > 1.1 GB) are rejected
    on the first 4 bytes before any JSON parsing or command dispatch.
  * All Blender API work is marshalled to the main thread via bpy.app.timers.
"""

import collections
import queue
import socket
import threading
import time
import traceback

import bpy

from . import handlers
from . import path_jail
from . import wire


class _QueuedCall:
    __slots__ = ("cmd", "params", "done", "ok", "result", "error_msg", "error_details")

    def __init__(self, cmd, params):
        self.cmd = cmd
        self.params = params
        self.done = threading.Event()
        self.ok = False
        self.result = None
        self.error_msg = None
        self.error_details = None


class BridgeServer:
    def __init__(self, port=wire.DEFAULT_PORT, python_mode="RESTRICTED", workspace_dir=None):
        self.host = wire.HOST
        self.port = int(port)
        self.python_mode = python_mode
        self.workspace_dir = workspace_dir or path_jail.default_workspace_dir()
        self.running = False
        self._sock = None
        self._accept_thread = None
        self._conn_sem = threading.BoundedSemaphore(4)
        self._queue = queue.Queue(maxsize=32)
        self.audit_log = collections.deque(maxlen=50)
        self.total_requests = 0
        self.rejected_auth = 0
        self.last_error = ""

    def _log_event(self, cmd, status, duration_ms=0.0, detail=""):
        ts = time.strftime("%H:%M:%S")
        entry = "%s | %s | %s (%.0fms)%s" % (ts, cmd, status, duration_ms, (" - " + detail) if detail else "")
        self.audit_log.appendleft(entry)

    def start(self):
        if self.running:
            return
        # Ensure key and workspace exist on startup
        wire.load_key(create=True)
        path_jail.ensure_workspace_root(self.workspace_dir)

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        else:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        s.bind((self.host, self.port))
        s.listen(8)
        self._sock = s
        self.running = True

        if not bpy.app.timers.is_registered(self._timer_tick):
            bpy.app.timers.register(self._timer_tick, first_interval=0.02, persistent=True)

        self._accept_thread = threading.Thread(target=self._accept_loop, name="SecureMCPAccept", daemon=True)
        self._accept_thread.start()

    def stop(self):
        self.running = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if bpy.app.timers.is_registered(self._timer_tick):
            try:
                bpy.app.timers.unregister(self._timer_tick)
            except Exception:
                pass
        # Unblock any waiting calls
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            item.error_msg = "Sunucu durduruldu."
            item.done.set()

    def _accept_loop(self):
        while self.running and self._sock is not None:
            try:
                client_sock, addr = self._sock.accept()
            except OSError:
                break
            # Enforce loopback at socket peer check as well
            if addr[0] != "127.0.0.1":
                try:
                    client_sock.close()
                except OSError:
                    pass
                continue
            if not self._conn_sem.acquire(blocking=False):
                try:
                    client_sock.close()
                except OSError:
                    pass
                continue
            t = threading.Thread(target=self._handle_client, args=(client_sock,), name="SecureMCPClient", daemon=True)
            t.start()

    def _handle_client(self, sock):
        try:
            sock.settimeout(8.0)
            key = wire.load_key(create=True)
            server_nonce = wire.new_nonce()
            wire.send_frame(sock, {"type": "hello", "proto": wire.PROTO, "nonce": server_nonce})

            auth = wire.recv_frame(sock, wire.MAX_PREAUTH_FRAME)
            if auth.get("type") != "auth":
                self.rejected_auth += 1
                wire.send_frame(sock, {"type": "auth_err", "message": "auth mesajı bekleniyordu"})
                return
            client_nonce = auth.get("nonce")
            client_mac = auth.get("mac")
            if not wire.valid_nonce(client_nonce):
                self.rejected_auth += 1
                wire.send_frame(sock, {"type": "auth_err", "message": "geçersiz nonce"})
                return
            expected_client_mac = wire.compute_mac(key, "client", server_nonce, client_nonce)
            if not wire.macs_equal(client_mac, expected_client_mac):
                self.rejected_auth += 1
                self._log_event("AUTH", "REDDEDİLDİ", 0, "Geçersiz HMAC anahtarı")
                wire.send_frame(sock, {"type": "auth_err", "message": "HMAC doğrulaması başarısız"})
                return

            server_mac = wire.compute_mac(key, "server", server_nonce, client_nonce)
            wire.send_frame(sock, {"type": "auth_ok", "mac": server_mac})

            sock.settimeout(30.0)
            req = wire.recv_frame(sock, wire.MAX_REQUEST_FRAME)
            if req.get("type") != "request":
                return
            req_id = req.get("id")
            cmd = req.get("cmd")
            params = req.get("params") or {}
            timeout = min(max(float(req.get("timeout", 60.0)), 1.0), 7200.0)

            if not isinstance(cmd, str) or not isinstance(params, dict):
                wire.send_frame(sock, {
                    "type": "response", "id": req_id, "ok": False,
                    "error": {"message": "Geçersiz istek biçimi."},
                })
                return

            call = _QueuedCall(cmd, params)
            try:
                self._queue.put(call, timeout=5.0)
            except queue.Full:
                wire.send_frame(sock, {
                    "type": "response", "id": req_id, "ok": False,
                    "error": {"message": "Blender işlem kuyruğu dolu."},
                })
                return

            if not call.done.wait(timeout=timeout + 5.0):
                wire.send_frame(sock, {
                    "type": "response", "id": req_id, "ok": False,
                    "error": {"message": "Blender ana iş parçacığı zaman aşımına uğradı."},
                })
                return

            if call.ok:
                wire.send_frame(sock, {"type": "response", "id": req_id, "ok": True, "result": call.result})
            else:
                wire.send_frame(sock, {
                    "type": "response", "id": req_id, "ok": False,
                    "error": {"message": call.error_msg or "Hata", "details": call.error_details},
                })
        except (wire.WireError, socket.timeout, OSError):
            pass
        except Exception as exc:
            self.last_error = str(exc)
        finally:
            try:
                sock.close()
            except OSError:
                pass
            self._conn_sem.release()

    def process_pending_once(self):
        """Execute all currently queued commands on the calling (main) thread."""
        while not self._queue.empty():
            try:
                call = self._queue.get_nowait()
            except queue.Empty:
                break
            t0 = time.monotonic()
            self.total_requests += 1
            handler = handlers.HANDLERS.get(call.cmd)
            if handler is None:
                call.ok = False
                call.error_msg = "Bilinmeyen komut: %s" % call.cmd
                self._log_event(call.cmd, "HATA", 0, call.error_msg)
                call.done.set()
                continue

            ctx = {
                "python_mode": self.python_mode,
                "workspace_dir": self.workspace_dir,
            }
            handlers.reset_undo()
            try:
                call.result = handler(call.params, ctx)
                call.ok = True
                dt = (time.monotonic() - t0) * 1000.0
                self._log_event(call.cmd, "OK", dt)
            except (handlers.HandlerError, path_jail.PathJailError) as exc:
                call.ok = False
                call.error_msg = str(exc)
                call.error_details = getattr(exc, "details", None)
                dt = (time.monotonic() - t0) * 1000.0
                self.last_error = call.error_msg
                self._log_event(call.cmd, "HATA", dt, call.error_msg)
            except Exception as exc:
                call.ok = False
                call.error_msg = "Beklenmeyen hata: %s" % exc
                call.error_details = traceback.format_exc()
                dt = (time.monotonic() - t0) * 1000.0
                self.last_error = call.error_msg
                self._log_event(call.cmd, "İSTİSNA", dt, call.error_msg)
            finally:
                # One undo step per command, recorded AFTER it ran (also after a partial failure,
                # so whatever was changed can still be undone).
                try:
                    handlers.flush_undo()
                except Exception:
                    pass
                call.done.set()

    def _timer_tick(self):
        if not self.running:
            return None
        self.process_pending_once()
        return 0.02
