"""
Finds and launches a local Blender installation with the Secure MCP Bridge
add-on enabled. Standard library only. Never downloads anything.

Search order for blender.exe:
  1. BLENDER_EXE environment variable
  2. Steam libraries (libraryfolders.vdf) -> steamapps/common/Blender
  3. Program Files / Program Files (x86) / %LOCALAPPDATA%/Programs -> Blender Foundation/*
  4. 'blender' on PATH
"""

import glob
import os
import re
import shutil
import subprocess
import sys

ADDON_MODULE = "secure_mcp_bridge"


def _steam_roots():
    roots = []
    # Windows
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if base:
            roots.append(os.path.join(base, "Steam"))
    # macOS
    home = os.path.expanduser("~")
    roots.append(os.path.join(home, "Library", "Application Support", "Steam"))
    # Linux
    roots.append(os.path.join(home, ".local", "share", "Steam"))
    roots.append(os.path.join(home, ".steam", "steam"))

    seen, libs = set(), []
    for root in roots:
        if not os.path.isdir(root):
            continue
        vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
        if not os.path.isfile(vdf):
            continue
        libs.append(root)
        try:
            with open(vdf, "r", encoding="utf-8", errors="replace") as fh:
                for m in re.finditer(r'"path"\s+"([^"]+)"', fh.read()):
                    libs.append(m.group(1).replace("\\\\", "\\"))
        except OSError:
            pass
    out = []
    for lib in libs:
        key = os.path.normcase(os.path.abspath(lib))
        if key not in seen:
            seen.add(key)
            out.append(lib)
    return out


def _version_key(path):
    nums = re.findall(r"\d+", os.path.basename(os.path.dirname(path)))
    return tuple(int(n) for n in nums) or (0,)


def find_blender():
    env = os.environ.get("BLENDER_EXE")
    if env and os.path.isfile(env):
        return env
    exe = "blender.exe" if os.name == "nt" else "blender"
    for lib in _steam_roots():
        cand = os.path.join(lib, "steamapps", "common", "Blender", exe)
        if os.path.isfile(cand):
            return cand
    bases = [os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
             os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")]
    found = []
    for b in bases:
        if b:
            found += glob.glob(os.path.join(b, "Blender Foundation", "*", exe))
    if found:
        return sorted(found, key=_version_key)[-1]

    # Standard macOS application paths
    if sys.platform == "darwin":
        mac_candidates = [
            "/Applications/Blender.app/Contents/MacOS/Blender",
            os.path.expanduser("~/Applications/Blender.app/Contents/MacOS/Blender"),
        ]
        for mc in mac_candidates:
            if os.path.isfile(mc):
                return mc

    # Standard Linux package / snap paths
    if sys.platform.startswith("linux"):
        linux_candidates = [
            "/usr/bin/blender",
            "/usr/local/bin/blender",
            "/snap/bin/blender",
            "/var/lib/flatpak/exports/bin/org.blender.Blender",
            os.path.expanduser("~/.local/share/flatpak/exports/bin/org.blender.Blender"),
        ]
        for lc in linux_candidates:
            if os.path.isfile(lc):
                return lc

    return shutil.which("blender")


def launch(blend_file=None):
    exe = find_blender()
    if not exe:
        raise FileNotFoundError("Blender bulunamadı. BLENDER_EXE ortam değişkenine blender.exe yolunu verin.")
    args = [exe, "--addons", ADDON_MODULE]
    if blend_file:
        args.append(blend_file)
    kwargs = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
              "cwd": os.path.dirname(exe), "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(args, **kwargs)
    return exe, proc.pid


if __name__ == "__main__":
    print(find_blender() or "bulunamadı", file=sys.stderr)
