"""
Secure Blender MCP - wire protocol (shared by the MCP server and the Blender add-on).

IMPORTANT: This file must stay byte-identical in
    server/wire.py
    addon/secure_mcp_bridge/wire.py
(tests/test_wire_identical.py checks this.)

Pure Python standard library. No third-party dependencies.

Framing
-------
Every message is a 4-byte big-endian unsigned length followed by that many
bytes of UTF-8 encoded JSON. Length-prefixed framing (instead of newline
framing) makes it impossible for a browser/HTTP request to be mistaken for a
valid message: "GET /" or "POST" interpreted as a length is far larger than
the pre-authentication size limit, so such connections are dropped instantly.

Authentication (mutual, challenge-response, key never sent on the wire)
-----------------------------------------------------------------------
1. server -> client : {"type": "hello", "proto": PROTO, "nonce": <server_nonce>}
2. client -> server : {"type": "auth", "nonce": <client_nonce>,
                       "mac": HMAC(key, PROTO|client|server_nonce|client_nonce)}
3. server -> client : {"type": "auth_ok",
                       "mac": HMAC(key, PROTO|server|server_nonce|client_nonce)}
   The client verifies the server MAC too, so a rogue process squatting the
   port cannot impersonate Blender.
"""

import hashlib
import hmac
import json
import os
import secrets
import struct

PROTO = "bsmcp/1"
DEFAULT_PORT = 9877
HOST = "127.0.0.1"

MAX_PREAUTH_FRAME = 2 * 1024            # bytes allowed before authentication
MAX_REQUEST_FRAME = 16 * 1024 * 1024    # client -> Blender after auth
MAX_RESPONSE_FRAME = 96 * 1024 * 1024   # Blender -> client (images can be big)

KEY_FILE_NAME = "bridge.key"
_KEY_HEX_LEN = 64


class WireError(Exception):
    """Protocol level error (bad frame, oversized frame, closed socket...)."""


def key_dir():
    """Per-user private directory that stores the shared secret."""
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "BlenderSecureMCP")


def key_path():
    return os.path.join(key_dir(), KEY_FILE_NAME)


def _valid_key_text(text):
    if len(text) != _KEY_HEX_LEN:
        return False
    try:
        bytes.fromhex(text)
    except ValueError:
        return False
    return True


def load_key(create=True):
    """Return the shared secret as bytes. Creates it (atomically) if missing.

    Never falls back to a hard-coded key.
    """
    path = key_path()
    if not os.path.exists(path):
        if not create:
            raise WireError("Anahtar dosyasi bulunamadi: " + path)
        os.makedirs(key_dir(), exist_ok=True)
        new_key = secrets.token_hex(32)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass  # someone else created it concurrently; read theirs below
        else:
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(new_key)
    with open(path, "r", encoding="ascii") as fh:
        text = fh.read().strip()
    if not _valid_key_text(text):
        raise WireError("Anahtar dosyasi bozuk (64 hex karakter bekleniyordu): " + path)
    return bytes.fromhex(text)


def regenerate_key():
    """Replace the shared secret with a fresh random one. Returns new key bytes."""
    os.makedirs(key_dir(), exist_ok=True)
    path = key_path()
    tmp = path + ".tmp"
    new_key = secrets.token_hex(32)
    if os.path.exists(tmp):
        os.remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(new_key)
    os.replace(tmp, path)
    return bytes.fromhex(new_key)


def new_nonce():
    return secrets.token_hex(32)


def compute_mac(key, role, server_nonce, client_nonce):
    msg = "|".join((PROTO, role, server_nonce, client_nonce)).encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def macs_equal(a, b):
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def valid_nonce(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def encode_frame(obj):
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return struct.pack(">I", len(data)) + data


def send_frame(sock, obj):
    sock.sendall(encode_frame(obj))


def _recv_exact(sock, n):
    chunks = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(min(remaining, 1024 * 1024))
        if not chunk:
            raise WireError("Baglanti kapandi")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def recv_frame(sock, max_size):
    header = _recv_exact(sock, 4)
    (length,) = struct.unpack(">I", header)
    if length == 0 or length > max_size:
        raise WireError("Gecersiz cerceve boyutu: %d (limit %d)" % (length, max_size))
    data = _recv_exact(sock, length)
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise WireError("Gecersiz JSON: %s" % exc)
    if not isinstance(obj, dict):
        raise WireError("Mesaj bir JSON nesnesi olmali")
    return obj
