"""
Installs the 'secure_mcp_bridge' add-on into the user's Blender scripts/addons
directory and ensures the shared 256-bit HMAC key and workspace directory exist.

Pure Python standard library.
"""

import os
import shutil
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "server"))
sys.path.insert(0, os.path.join(ROOT, "addon", "secure_mcp_bridge"))

import path_jail  # noqa: E402
import wire  # noqa: E402


def get_blender_user_bases():
    """Finds potential Blender user configuration directories across platforms."""
    bases = []
    home = os.path.expanduser("~")

    # Windows
    appdata = os.environ.get("APPDATA")
    if appdata:
        bases.append(os.path.join(appdata, "Blender Foundation", "Blender"))

    # macOS
    bases.append(os.path.join(home, "Library", "Application Support", "Blender"))

    # Linux (XDG standard)
    xdg_config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    bases.append(os.path.join(xdg_config, "blender"))

    return [b for b in bases if os.path.isdir(b)]


def install_to_blender_addons():
    user_bases = get_blender_user_bases()
    if not user_bases:
        raise RuntimeError("Blender kullanıcı klasörü bulunamadı. Lütfen Blender'ı en az bir kez çalıştırıp kapatın.")

    src_addon = os.path.join(ROOT, "addon", "secure_mcp_bridge")
    installed = []

    for blender_base in user_bases:
        for ver in sorted(os.listdir(blender_base)):
            ver_dir = os.path.join(blender_base, ver)
            if not os.path.isdir(ver_dir):
                continue
            addons_dir = os.path.join(ver_dir, "scripts", "addons")
            os.makedirs(addons_dir, exist_ok=True)
            dst_addon = os.path.join(addons_dir, "secure_mcp_bridge")
            if os.path.exists(dst_addon):
                shutil.rmtree(dst_addon)
            shutil.copytree(src_addon, dst_addon, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            installed.append(dst_addon)

    key = wire.load_key(create=True)
    ws = path_jail.ensure_workspace_root()
    print("Eklenti kuruldu:", installed)
    print("HMAC-SHA256 anahtarı hazır (%d bayt): %s" % (len(key), wire.key_path()))
    print("Korumalı çalışma klasörü hazır:", ws)


if __name__ == "__main__":
    install_to_blender_addons()
