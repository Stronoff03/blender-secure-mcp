"""
Secure MCP Bridge - Blender Add-on.

Provides a hardened, mutually-authenticated localhost bridge (127.0.0.1:9877)
for the Secure Blender MCP server, with a 3D Viewport N-panel ('MCP' tab) to:
  * Start / stop the bridge server
  * Switch Python execution policy (OFF / RESTRICTED / FULL - session-only for FULL)
  * Inspect the live command audit log
  * Rotate the HMAC-SHA256 shared key or open the jailed workspace directory
"""

bl_info = {
    "name": "Secure MCP Bridge",
    "author": "Antigravity Secure MCP + Claude",
    "version": (3, 2, 0),
    "blender": (4, 0, 0),
    "location": "View3D > Sidebar (N) > MCP",
    "description": "Karşılıklı HMAC-SHA256 kimlik doğrulamalı, çalışma klasörü korumalı güvenli MCP köprüsü",
    "category": "System",
}

import os
import bpy
from bpy.props import BoolProperty, EnumProperty, IntProperty, StringProperty

from . import bridge_server
from . import path_jail
from . import wire

_SERVER_INSTANCE = None
# Session-only Python mode override (so FULL never persists across Blender restarts)
_SESSION_PYTHON_MODE = "RESTRICTED"


def get_server():
    return _SERVER_INSTANCE


def _prefs():
    addon = bpy.context.preferences.addons.get(__package__)
    return addon.preferences if addon else None


def get_effective_python_mode():
    return _SESSION_PYTHON_MODE


def set_effective_python_mode(mode):
    global _SESSION_PYTHON_MODE
    _SESSION_PYTHON_MODE = mode
    if _SERVER_INSTANCE is not None:
        _SERVER_INSTANCE.python_mode = mode


def start_bridge():
    global _SERVER_INSTANCE
    if _SERVER_INSTANCE is not None and _SERVER_INSTANCE.running:
        return _SERVER_INSTANCE
    p = _prefs()
    port = p.port if p else wire.DEFAULT_PORT
    ws = (p.workspace_dir.strip() if (p and p.workspace_dir.strip()) else path_jail.default_workspace_dir())
    srv = bridge_server.BridgeServer(port=port, python_mode=_SESSION_PYTHON_MODE, workspace_dir=ws)
    srv.start()
    _SERVER_INSTANCE = srv
    return srv


def stop_bridge():
    global _SERVER_INSTANCE
    if _SERVER_INSTANCE is not None:
        _SERVER_INSTANCE.stop()
        _SERVER_INSTANCE = None


# --------------------------------------------------------------------------
# Preferences & Operators
# --------------------------------------------------------------------------

def _on_mode_enum_update(self, context):
    set_effective_python_mode(self.session_python_mode)


class SECUREMCP_AddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    port: IntProperty(
        name="Port (127.0.0.1)",
        description="Yerel MCP köprü portu (varsayılan 9877)",
        default=wire.DEFAULT_PORT,
        min=1024,
        max=65535,
    )
    auto_start: BoolProperty(
        name="Blender açıldığında köprüyü otomatik başlat",
        default=True,
    )
    default_python_mode: EnumProperty(
        name="Başlangıç Python Modu",
        description="Blender her açıldığında başlayacak güvenli mod ('Tam' mod güvenlik için kalıcı kaydedilmez)",
        items=[
            ("OFF", "Kapalı (Yalnızca Yapılandırılmış Araçlar)", "blender_execute_python tamamen devre dışı"),
            ("RESTRICTED", "Kısıtlı (Önerilen)", "AST + çalışma zamanı koruması; dosya/ağ/sistem erişimi engelli"),
        ],
        default="RESTRICTED",
    )
    workspace_dir: StringProperty(
        name="Çalışma Klasörü (Jail)",
        description="Render, içe/dışa aktarma ve dosya kayıtlarının izin verildiği tek klasör",
        default=path_jail.default_workspace_dir(),
        subtype="DIR_PATH",
    )

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        col.prop(self, "port")
        col.prop(self, "auto_start")
        col.prop(self, "default_python_mode")
        col.prop(self, "workspace_dir")
        box = layout.box()
        box.label(text="Anahtar Dosyası: " + wire.key_path(), icon="KEYINGSET")


class SECUREMCP_OT_start(bpy.types.Operator):
    bl_idname = "secure_mcp.start"
    bl_label = "Köprüyü Başlat"
    bl_description = "127.0.0.1 üzerinde güvenli MCP köprüsünü başlatır"

    def execute(self, context):
        try:
            srv = start_bridge()
            self.report({"INFO"}, "Secure MCP çalışıyor: 127.0.0.1:%d" % srv.port)
            return {"FINISHED"}
        except Exception as exc:
            self.report({"ERROR"}, "Köprü başlatılamadı: %s" % exc)
            return {"CANCELLED"}


class SECUREMCP_OT_stop(bpy.types.Operator):
    bl_idname = "secure_mcp.stop"
    bl_label = "Köprüyü Durdur"
    bl_description = "Güvenli MCP köprüsünü durdurur"

    def execute(self, context):
        stop_bridge()
        self.report({"INFO"}, "Secure MCP durduruldu.")
        return {"FINISHED"}


class SECUREMCP_OT_regenerate_key(bpy.types.Operator):
    bl_idname = "secure_mcp.regenerate_key"
    bl_label = "Anahtarı Yenile (HMAC)"
    bl_description = "256-bit paylaşımlı HMAC anahtarını yeniler"

    def execute(self, context):
        try:
            wire.regenerate_key()
            self.report({"INFO"}, "Yeni 256-bit HMAC anahtarı oluşturuldu.")
            return {"FINISHED"}
        except Exception as exc:
            self.report({"ERROR"}, "Anahtar yenilenemedi: %s" % exc)
            return {"CANCELLED"}


class SECUREMCP_OT_open_workspace(bpy.types.Operator):
    bl_idname = "secure_mcp.open_workspace"
    bl_label = "Çalışma Klasörünü Aç"
    bl_description = "Korumalı MCP çalışma klasörünü dosya gezgininde açar"

    def execute(self, context):
        p = _prefs()
        ws = path_jail.ensure_workspace_root(p.workspace_dir if p else None)
        if hasattr(os, "startfile"):
            os.startfile(ws)
        self.report({"INFO"}, ws)
        return {"FINISHED"}


# --------------------------------------------------------------------------
# 3D Viewport N-Panel
# --------------------------------------------------------------------------

class SECUREMCP_PT_panel(bpy.types.Panel):
    bl_label = "Secure MCP Bridge"
    bl_idname = "SECUREMCP_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MCP"

    def draw(self, context):
        layout = self.layout
        srv = get_server()
        running = bool(srv and srv.running)

        box = layout.box()
        row = box.row(align=True)
        if running:
            row.label(text="Durum: Aktif (127.0.0.1:%d)" % srv.port, icon="CHECKMARK")
            box.operator("secure_mcp.stop", icon="PAUSE")
        else:
            row.label(text="Durum: Durduruldu", icon="ERROR")
            box.operator("secure_mcp.start", icon="PLAY")

        mode_box = layout.box()
        mode_box.label(text="Python Çalıştırma Yetkisi:", icon="LOCKED")
        wm = context.window_manager
        mode_box.prop(wm, "secure_mcp_python_mode", text="")
        if wm.secure_mcp_python_mode == "FULL":
            warn = mode_box.box()
            warn.label(text="TAM mod yalnız bu oturum içindir!", icon="ERROR")

        act_row = layout.row(align=True)
        act_row.operator("secure_mcp.open_workspace", icon="FILE_FOLDER")
        act_row.operator("secure_mcp.regenerate_key", icon="FILE_REFRESH")

        if srv:
            stat_box = layout.box()
            stat_box.label(text="İstekler: %d | Reddedilen Auth: %d" % (srv.total_requests, srv.rejected_auth))
            if srv.audit_log:
                stat_box.label(text="Son İşlemler:")
                for entry in list(srv.audit_log)[:8]:
                    stat_box.label(text=entry)


_CLASSES = (
    SECUREMCP_AddonPreferences,
    SECUREMCP_OT_start,
    SECUREMCP_OT_stop,
    SECUREMCP_OT_regenerate_key,
    SECUREMCP_OT_open_workspace,
    SECUREMCP_PT_panel,
)


def _deferred_autostart():
    try:
        p = _prefs()
        initial_mode = p.default_python_mode if p else "RESTRICTED"
        set_effective_python_mode(initial_mode)
        wm = bpy.context.window_manager
        if wm and hasattr(wm, "secure_mcp_python_mode"):
            wm.secure_mcp_python_mode = initial_mode
        if (p is None or p.auto_start) and not bpy.app.background:
            start_bridge()
    except Exception:
        pass
    return None


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.secure_mcp_python_mode = EnumProperty(
        name="Python Modu",
        items=[
            ("OFF", "Kapalı (Yalnızca Yapılandırılmış Araçlar)", "blender_execute_python devre dışı"),
            ("RESTRICTED", "Kısıtlı (Güvenli - Önerilen)", "Dosya/ağ/sistem erişimi ve tehlikeli API'ler engelli"),
            ("FULL", "Tam (Yalnızca Bu Oturum)", "Kısıtlamasız Python çalıştırma"),
        ],
        default="RESTRICTED",
        update=lambda self, ctx: set_effective_python_mode(self.secure_mcp_python_mode),
    )
    # persistent: Blender drops non-persistent timers when it loads a file, so without it the bridge never
    # auto-started when Blender was launched with a .blend on the command line (blender_launch filename=...).
    bpy.app.timers.register(_deferred_autostart, first_interval=0.2, persistent=True)


def unregister():
    stop_bridge()
    if hasattr(bpy.types.WindowManager, "secure_mcp_python_mode"):
        del bpy.types.WindowManager.secure_mcp_python_mode
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
