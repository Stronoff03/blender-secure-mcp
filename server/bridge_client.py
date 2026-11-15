"""
TCP client that talks to the Blender add-on (secure_mcp_bridge).

One short-lived, mutually authenticated connection per command. This keeps
things robust when Blender is restarted and avoids any long-lived state.
Pure standard library.
"""

import socket

import wire


class BridgeError(Exception):
    """Raised when Blender cannot be reached or the handshake fails."""


class CommandFailed(Exception):
    """Raised when Blender executed the command but reported an error."""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details


NOT_RUNNING_MSG = (
    "Blender'a bağlanılamadı. Blender kapalıysa 'blender_launch' aracını çağırın. Blender açıksa "
    "'Secure MCP Bridge' eklentisinin etkin olduğundan ve köprünün çalıştığından emin olun "
    "(3D Görünüm > N paneli > 'MCP' sekmesi > 'Köprüyü Başlat')."
)


class BridgeClient:
    def __init__(self, host=wire.HOST, port=wire.DEFAULT_PORT, connect_timeout=5.0):
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self._req_id = 0

    def _handshake(self, sock, key):
        hello = wire.recv_frame(sock, wire.MAX_PREAUTH_FRAME)
        if hello.get("type") != "hello" or hello.get("proto") != wire.PROTO:
            raise BridgeError("Beklenmeyen karsilama mesaji (protokol uyusmazligi).")
        server_nonce = hello.get("nonce")
        if not wire.valid_nonce(server_nonce):
            raise BridgeError("Gecersiz sunucu nonce degeri.")
        client_nonce = wire.new_nonce()
        wire.send_frame(sock, {
            "type": "auth",
            "nonce": client_nonce,
            "mac": wire.compute_mac(key, "client", server_nonce, client_nonce),
        })
        reply = wire.recv_frame(sock, wire.MAX_PREAUTH_FRAME)
        if reply.get("type") != "auth_ok":
            raise BridgeError("Kimlik dogrulama reddedildi: %s" % reply.get("message", "bilinmeyen neden"))
        expected = wire.compute_mac(key, "server", server_nonce, client_nonce)
        if not wire.macs_equal(reply.get("mac"), expected):
            # Someone else is listening on the port and does not know the key.
            raise BridgeError("Sunucu kimligi dogrulanamadi! Port baska bir program tarafindan kullaniliyor olabilir.")

    def call(self, cmd, params=None, timeout=60.0):
        """Run a command in Blender. Returns the result dict or raises."""
        try:
            key = wire.load_key(create=True)
        except (OSError, wire.WireError) as exc:
            raise BridgeError("Anahtar okunamadi: %s" % exc)

        self._req_id += 1
        req_id = self._req_id
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        except (ConnectionRefusedError, socket.timeout, OSError):
            raise BridgeError(NOT_RUNNING_MSG)

        try:
            sock.settimeout(10.0)
            self._handshake(sock, key)
            # Allow some slack on top of the command timeout for transfer time.
            sock.settimeout(float(timeout) + 15.0)
            wire.send_frame(sock, {
                "type": "request",
                "id": req_id,
                "cmd": cmd,
                "params": params or {},
                "timeout": float(timeout),
            })
            resp = wire.recv_frame(sock, wire.MAX_RESPONSE_FRAME)
        except socket.timeout:
            raise BridgeError("Blender %.0f saniye icinde yanit vermedi." % timeout)
        except wire.WireError as exc:
            raise BridgeError("Iletisim hatasi: %s" % exc)
        except OSError as exc:
            raise BridgeError("Baglanti hatasi: %s" % exc)
        finally:
            try:
                sock.close()
            except OSError:
                pass

        if resp.get("type") != "response" or resp.get("id") != req_id:
            raise BridgeError("Beklenmeyen yanit bicimi.")
        if not resp.get("ok"):
            err = resp.get("error") or {}
            raise CommandFailed(err.get("message", "Bilinmeyen hata"), err.get("details"))
        result = resp.get("result")
        return result if isinstance(result, dict) else {"value": result}
