"""
Strict path jail for all file operations performed by the Blender MCP bridge
(render output, save-as, import, export, texture/HDRI loading, workspace listing).

Security rules:
  * Only relative paths inside the configured workspace directory are allowed.
  * Absolute paths, drive letters (C:), UNC paths (\\\\server), '..' traversal,
    null bytes, Windows reserved device names (CON, NUL, COM1, LPT1...), and
    symbolic links / junctions escaping the workspace root are strictly rejected.
  * Allowed file extensions can be enforced per operation.
"""

import os
import re

WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}
_INVALID_CHARS = re.compile(r'[\x00-\x1f<>:"|?*]')


class PathJailError(Exception):
    """Raised when a path escapes or violates the workspace jail."""


def default_workspace_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "BlenderSecureMCP", "workspace")


def ensure_workspace_root(workspace_dir=None):
    root = os.path.abspath(workspace_dir or default_workspace_dir())
    os.makedirs(root, exist_ok=True)
    real_root = os.path.realpath(root)
    return real_root


def resolve_in_jail(rel_path, workspace_dir=None, allowed_exts=None, must_exist=False, create_parents=False):
    """Validate and resolve a relative path inside the workspace directory.

    Returns (abs_real_path, normalized_rel_path).
    Raises PathJailError on any violation.
    """
    if not isinstance(rel_path, str):
        raise PathJailError("Dosya yolu metin olmalı.")
    cleaned = rel_path.strip().replace("\\", "/")
    if not cleaned:
        raise PathJailError("Dosya yolu boş olamaz.")
    if "\x00" in cleaned:
        raise PathJailError("Geçersiz karakter (NULL).")
    if cleaned.startswith("/") or cleaned.startswith("//"):
        raise PathJailError("Mutlak veya UNC dosya yollarına izin verilmez.")
    if ":" in cleaned:
        raise PathJailError("Sürücü harfi veya ':' içeren yollara izin verilmez.")

    parts = [p for p in cleaned.split("/") if p != ""]
    if not parts:
        raise PathJailError("Geçersiz dosya yolu.")
    for part in parts:
        if part in (".", ".."):
            raise PathJailError("'..' veya '.' içeren yollara izin verilmez.")
        if _INVALID_CHARS.search(part):
            raise PathJailError("Dosya adında geçersiz karakter: %r" % part)
        if part.endswith(".") or part.endswith(" "):
            raise PathJailError("Dosya/klasör adı nokta veya boşluk ile bitemez: %r" % part)
        stem = part.split(".", 1)[0].upper()
        if stem in WINDOWS_RESERVED:
            raise PathJailError("Ayrılmış sistem adı kullanılamaz: %r" % part)

    if allowed_exts is not None:
        ext = os.path.splitext(parts[-1])[1].lower()
        allowed_norm = {e.lower() if e.startswith(".") else "." + e.lower() for e in allowed_exts}
        if ext not in allowed_norm:
            raise PathJailError("Desteklenmeyen dosya uzantısı '%s'. İzin verilenler: %s"
                                % (ext or "(yok)", ", ".join(sorted(allowed_norm))))

    real_root = ensure_workspace_root(workspace_dir)
    candidate = os.path.join(real_root, *parts)
    real_candidate = os.path.realpath(candidate)

    # Verify containment via os.path.commonpath
    try:
        common = os.path.commonpath([real_root, real_candidate])
    except ValueError:
        raise PathJailError("Dosya yolu çalışma klasörünün dışında.")
    if os.path.normcase(common) != os.path.normcase(real_root) or os.path.normcase(real_candidate) == os.path.normcase(real_root):
        raise PathJailError("Dosya yolu çalışma klasörünün dışına çıkamaz.")

    # Walk each prefix to ensure no symlink/junction inside workspace points outside
    cur = real_root
    for part in parts:
        cur = os.path.join(cur, part)
        if os.path.lexists(cur):
            if os.path.islink(cur):
                raise PathJailError("Sembolik bağlantılara (symlink/junction) izin verilmez.")
            real_cur = os.path.realpath(cur)
            if os.path.normcase(os.path.commonpath([real_root, real_cur])) != os.path.normcase(real_root):
                raise PathJailError("Sembolik bağlantı çalışma klasörünün dışına çıkıyor.")

    if must_exist and not os.path.isfile(real_candidate):
        raise PathJailError("Dosya çalışma klasöründe bulunamadı: %s" % "/".join(parts))

    if create_parents:
        parent = os.path.dirname(real_candidate)
        os.makedirs(parent, exist_ok=True)

    return real_candidate, "/".join(parts)
