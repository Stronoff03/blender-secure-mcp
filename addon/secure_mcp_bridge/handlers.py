"""
Command handlers executed on Blender's main thread.

Every structured tool works without requiring `execute_python`, validates its
inputs, pushes an undo step before mutating state, and confines all file I/O to
the workspace jail (`path_jail.py`).
"""

import array
import base64
import bisect
import bmesh
import bpy
import cmath
import collections
import colorsys
import contextlib
import copy
import datetime
import decimal
import difflib
import fractions
import functools
import heapq
import io
import itertools
import json
import math
import mathutils
import os
import random
import re
import statistics
import sys
import tempfile
import time
import traceback

from . import code_guard
from . import path_jail


class HandlerError(Exception):
    """User-facing command error."""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details


class _ExecTimeout(BaseException):
    """Inherits from BaseException so user 'except Exception:' cannot swallow it."""


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _vec3(val, default=(0.0, 0.0, 0.0)):
    if val is None:
        return mathutils.Vector(default)
    if isinstance(val, mathutils.Vector) and len(val) == 3:
        return val.copy()
    if not isinstance(val, (list, tuple)) or len(val) != 3:
        raise HandlerError("3 elemanlı [x, y, z] vektörü bekleniyordu.")
    return mathutils.Vector((float(val[0]), float(val[1]), float(val[2])))


def _deg_to_rad_vec(val, default=(0.0, 0.0, 0.0)):
    v = _vec3(val, default)
    return mathutils.Euler((math.radians(v.x), math.radians(v.y), math.radians(v.z)), "XYZ")


def _rad_to_deg_list(euler):
    return [round(math.degrees(euler.x), 4), round(math.degrees(euler.y), 4), round(math.degrees(euler.z), 4)]


def _round_vec(vec, digits=4):
    return [round(float(x), digits) for x in vec]


def _srgb_to_linear(c):
    if c <= 0.04045:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def _parse_color(val, with_alpha=True):
    if isinstance(val, str):
        s = val.strip().lstrip("#")
        if len(s) != 6:
            raise HandlerError("Renk hex kodu '#RRGGBB' biçiminde olmalı.")
        r = _srgb_to_linear(int(s[0:2], 16) / 255.0)
        g = _srgb_to_linear(int(s[2:4], 16) / 255.0)
        b = _srgb_to_linear(int(s[4:6], 16) / 255.0)
        return (r, g, b, 1.0) if with_alpha else (r, g, b)
    if isinstance(val, (list, tuple)) and len(val) in (3, 4):
        r, g, b = float(val[0]), float(val[1]), float(val[2])
        a = float(val[3]) if len(val) == 4 else 1.0
        return (r, g, b, a) if with_alpha else (r, g, b)
    raise HandlerError("Geçersiz renk değeri.")


def _suggest(name, candidates, n=4):
    """Closest existing names, so a wrong name costs the agent one retry instead of a listing call."""
    names = list(candidates)
    close = difflib.get_close_matches(str(name), names, n=n, cutoff=0.5)
    if not close:
        low = str(name).lower()
        close = [c for c in names if low and (low in c.lower() or c.lower() in low)][:n]
    return close


def _not_found(kind, name, candidates, list_hint):
    sug = _suggest(name, candidates)
    if sug:
        return HandlerError("%s bulunamadı: '%s'. Benzer adlar: %s" % (kind, name, ", ".join("'%s'" % s for s in sug)))
    return HandlerError("%s bulunamadı: '%s'. %s" % (kind, name, list_hint))


def _get_object(name):
    obj = bpy.data.objects.get(name)
    if obj is None:
        raise _not_found("Nesne", name, (o.name for o in bpy.data.objects),
                         "Adları blender_get_scene_info (detail='names') ile listeleyin.")
    return obj


def _get_material(name):
    mat = bpy.data.materials.get(name)
    if mat is None:
        raise _not_found("Materyal", name, (m.name for m in bpy.data.materials),
                         "Önce blender_set_material veya blender_material_preset ile oluşturun.")
    return mat


def _ensure_collection(name, parent=None):
    if not name:
        return bpy.context.scene.collection
    col = bpy.data.collections.get(name)
    if col is None:
        col = bpy.data.collections.new(name)
        target_parent = parent or bpy.context.scene.collection
        target_parent.children.link(col)
    return col


def _link_exclusively(obj, target_col):
    for col in list(obj.users_collection):
        col.objects.unlink(obj)
    target_col.objects.link(obj)


def _select_only(objs, active=None):
    view_layer = bpy.context.view_layer
    for o in view_layer.objects:
        o.select_set(False)
    for o in objs:
        if o.name in view_layer.objects:
            o.select_set(True)
    if active is None and objs:
        active = objs[0]
    if active is not None and active.name in view_layer.objects:
        view_layer.objects.active = active


def _look_at(obj, target_pt):
    target = _vec3(target_pt)
    loc = obj.matrix_world.to_translation() if obj.parent else obj.location
    direction = target - loc
    if direction.length < 1e-7:
        return
    quat = direction.to_track_quat("-Z", "Y")
    obj.rotation_euler = quat.to_euler(obj.rotation_mode if obj.rotation_mode != "QUATERNION" else "XYZ")


def _world_bbox(obj):
    if not hasattr(obj, "bound_box") or obj.bound_box is None:
        p = obj.matrix_world.to_translation()
        return p.copy(), p.copy()
    pts = [obj.matrix_world @ mathutils.Vector(corner) for corner in obj.bound_box]
    mn = mathutils.Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
    mx = mathutils.Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
    return mn, mx


def _hero_objects(scene):
    """The scene's subject: visible geometry minus ground-like planes, scatter copies and
    lighting helpers (backdrop). Used as the default thing to look at / frame."""
    cands = [o for o in scene.objects if o.type in ("MESH", "CURVE", "SURFACE", "META", "FONT") and o.visible_get()]
    hero, plain = [], []
    for o in cands:
        if any(c.name.startswith(("Scatter_", "MCP_Lighting")) for c in o.users_collection):
            continue
        plain.append(o)
        dims = sorted(o.dimensions)
        if not (dims[2] > 0 and dims[0] < 0.03 * dims[2]):
            hero.append(o)
    return hero or plain or cands


def _parent_keep_world(obj, parent):
    """Parent without moving the child: the location an agent passed stays a WORLD position."""
    bpy.context.view_layer.update()
    obj.parent = parent
    obj.matrix_parent_inverse = parent.matrix_world.inverted_safe()


def _with_children(objs):
    """Objects plus all their descendants (an assembly is framed/lit as a whole)."""
    out, seen = [], set()
    for o in objs:
        for x in [o] + list(o.children_recursive):
            if x.name not in seen:
                seen.add(x.name)
                out.append(x)
    return out


def _combined_bbox(objs):
    mins, maxs = [], []
    for o in objs:
        mn, mx = _world_bbox(o)
        mins.append(mn)
        maxs.append(mx)
    if not mins:
        return mathutils.Vector((-1, -1, -1)), mathutils.Vector((1, 1, 1))
    mn = mathutils.Vector((min(p.x for p in mins), min(p.y for p in mins), min(p.z for p in mins)))
    mx = mathutils.Vector((max(p.x for p in maxs), max(p.y for p in maxs), max(p.z for p in maxs)))
    return mn, mx


@contextlib.contextmanager
def _view3d_override():
    wm = bpy.context.window_manager
    if wm:
        for win in wm.windows:
            scr = win.screen
            if not scr:
                continue
            for area in scr.areas:
                if area.type == "VIEW_3D":
                    region = next((r for r in area.regions if r.type == "WINDOW"), None)
                    with bpy.context.temp_override(window=win, screen=scr, area=area, region=region):
                        yield True
                        return
    yield False


# Undo: a handler only MARKS that it is about to change the scene; the bridge pushes ONE undo
# step AFTER the command has run (see bridge_server.process_pending_once). Pushing before the
# change recorded the pre-change state, so a single blender_undo reverted two commands.
_PENDING_UNDO = []


def _push_undo(label):
    _PENDING_UNDO[:] = [label]


def reset_undo():
    del _PENDING_UNDO[:]


def flush_undo(label=None):
    """Record the current (post-change) state as one undo step if the command changed anything."""
    if not _PENDING_UNDO:
        return
    text = label or _PENDING_UNDO[0]
    del _PENDING_UNDO[:]
    try:
        bpy.ops.ed.undo_push(message="MCP: " + text)
    except Exception:
        pass


def _analyze_image(img):
    """Exposure statistics of an image (display-referred), so an agent can tell an
    over/under-exposed or empty render from numbers, without relying on vision."""
    w, h = img.size[0], img.size[1]
    ch = img.channels
    n = w * h
    if n <= 0 or ch < 3:
        return None
    buf = array.array("f", bytes(4 * ch * n))
    img.pixels.foreach_get(buf)
    step = max(1, n // 20000)
    if step > 1 and w % step == 0:
        step += 1
    r, g, b = buf[0::ch * step], buf[1::ch * step], buf[2::ch * step]
    alpha = buf[3::ch * step] if ch >= 4 else None
    lum = []
    covered = 0
    for i in range(len(r)):
        if alpha is not None and alpha[i] < 0.05:
            continue
        covered += 1
        lum.append(0.2126 * r[i] + 0.7152 * g[i] + 0.0722 * b[i])
    total = len(r)
    out = {"coverage_pct": round(100.0 * covered / max(total, 1), 1)}
    if not lum:
        out.update({"verdict": "empty", "hint": "Görüntü tamamen saydam/boş: kamera hiçbir nesneyi görmüyor olabilir. "
                                                "blender_scene_audit ile kadrajı kontrol edin."})
        return out
    m = len(lum)
    mean = sum(lum) / m
    dark = sum(1 for v in lum if v < 0.03) / m
    blown = sum(1 for v in lum if v > 0.97) / m
    std = math.sqrt(sum((v - mean) ** 2 for v in lum) / m)
    out.update({"mean_brightness": round(mean, 3), "dark_pixels_pct": round(100 * dark, 1),
                "blown_pixels_pct": round(100 * blown, 1), "contrast": round(std, 3)})
    if blown > 0.25:
        out["verdict"] = "overexposed"
        out["hint"] = ("Görüntünün %%%d'i patlamış beyaz. Işık gücünü düşürün (lighting_preset intensity < 1), "
                       "render_settings exposure değerini azaltın veya dünya gücünü kısın." % round(100 * blown))
    elif mean < 0.05 or dark > 0.9:
        out["verdict"] = "underexposed"
        out["hint"] = ("Görüntü çok karanlık. Işık ekleyin (blender_lighting_preset), ışık gücünü/exposure değerini "
                       "artırın ya da kameranın nesneye baktığını blender_scene_audit ile doğrulayın.")
    elif mean > 0.82 and std < 0.12:
        out["verdict"] = "washed_out"
        out["hint"] = ("Görüntü soluk/aşırı aydınlık ve kontrastı düşük. Işık gücünü azaltın (lighting_preset intensity 0.5-0.7), "
                       "daha koyu bir fon/zemin seçin ya da render_settings exposure değerini düşürün.")
    elif std < 0.03:
        out["verdict"] = "flat"
        out["hint"] = ("Görüntü neredeyse tek renk: nesne kadrajda olmayabilir veya ışık çok düz. "
                       "blender_scene_audit çalıştırın.")
    else:
        out["verdict"] = "ok"
    return out


def _encode_image_preview(filepath, max_size=1024, analyze=False):
    """Load an image in Blender, optionally downscale it, and return base64 PNG."""
    img = bpy.data.images.load(filepath, check_existing=False)
    try:
        w, h = img.size[0], img.size[1]
        if max_size and max(w, h) > max_size and w > 0 and h > 0:
            scale = float(max_size) / float(max(w, h))
            nw = max(1, int(round(w * scale)))
            nh = max(1, int(round(h * scale)))
            img.scale(nw, nh)
            w, h = nw, nh
        analysis = None
        if analyze:
            try:
                analysis = _analyze_image(img)
            except Exception:
                analysis = None
        fd, tmp_png = tempfile.mkstemp(suffix=".png", prefix="mcp_prev_")
        os.close(fd)
        try:
            img.filepath_raw = tmp_png
            img.file_format = "PNG"
            img.save()
            with open(tmp_png, "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("ascii")
        finally:
            if os.path.exists(tmp_png):
                try:
                    os.remove(tmp_png)
                except OSError:
                    pass
        out = {"data": b64, "mimeType": "image/png", "width": w, "height": h}
        if analysis:
            out["analysis"] = analysis
        return out
    finally:
        bpy.data.images.remove(img)


# --------------------------------------------------------------------------
# 1. status & scene inspection
# --------------------------------------------------------------------------

def cmd_status(params, ctx):
    scene = bpy.context.scene
    return {
        "connected": True,
        "addon_version": ".".join(str(v) for v in getattr(sys.modules.get(__package__), "bl_info", {}).get("version", ())) or "?",
        "blender_version": bpy.app.version_string,
        "background_mode": bool(bpy.app.background),
        "blend_file": os.path.basename(bpy.data.filepath) if bpy.data.filepath else "(kaydedilmemiş)",
        "is_saved": bool(bpy.data.is_saved),
        "is_dirty": bool(bpy.data.is_dirty),
        "scene": scene.name if scene else None,
        "object_count": len(bpy.data.objects),
        "python_mode": ctx["python_mode"],
        "workspace_dir": path_jail.ensure_workspace_root(ctx["workspace_dir"]),
    }


def _collection_tree(col):
    # Object names are already listed per object ("collections"); keep the tree compact.
    node = {"name": col.name, "object_count": len(col.objects)}
    kids = [_collection_tree(c) for c in col.children]
    if kids:
        node["children"] = kids
    return node


def cmd_get_scene_info(params, ctx):
    scene = bpy.context.scene
    limit = int(params.get("limit", 100))
    offset = int(params.get("offset", 0))
    type_filter = (params.get("object_type") or "").strip().upper()
    col_filter = (params.get("collection") or "").strip()
    name_filter = (params.get("name_contains") or "").strip().lower()

    if col_filter:
        col = bpy.data.collections.get(col_filter)
        if col is None:
            raise HandlerError("Koleksiyon bulunamadı: '%s'" % col_filter)
        source_objs = list(col.all_objects)
    else:
        source_objs = list(scene.objects)

    filtered = []
    for o in source_objs:
        if type_filter and o.type != type_filter:
            continue
        if name_filter and name_filter not in o.name.lower():
            continue
        filtered.append(o)

    # detail: 'names' (cheapest) | 'brief' (default: what is where, world-space bounds) | 'full'
    detail = params.get("detail", "brief")
    type_counts = {}
    for o in filtered:
        type_counts[o.type] = type_counts.get(o.type, 0) + 1
    items = []
    for o in filtered[offset:offset + limit]:
        if detail == "names":
            items.append(o.name)
            continue
        it = {"name": o.name, "type": o.type, "location": _round_vec(o.location, 3)}
        if o.type in ("MESH", "CURVE", "SURFACE", "META", "FONT"):
            mn, mx = _world_bbox(o)
            it["bbox_min"] = _round_vec(mn, 3)
            it["bbox_max"] = _round_vec(mx, 3)
        if o.parent:
            it["parent"] = o.parent.name
        mats = [m.name for m in o.data.materials if m] if hasattr(o.data, "materials") else []
        if mats:
            it["materials"] = mats
        if o.hide_viewport or o.hide_render:
            it["hidden"] = {"viewport": bool(o.hide_viewport), "render": bool(o.hide_render)}
        if detail == "full":
            it["rotation"] = _rad_to_deg_list(o.rotation_euler)
            it["scale"] = _round_vec(o.scale)
            it["dimensions"] = _round_vec(o.dimensions)
            it["collections"] = [c.name for c in o.users_collection]
            if o.modifiers:
                it["modifiers"] = [m.type for m in o.modifiers]
        items.append(it)

    return {
        "scene": scene.name,
        "detail": detail,
        "type_counts": type_counts,
        "unit_scale_m": round(scene.unit_settings.scale_length, 6),
        "render_engine": scene.render.engine,
        "resolution": [scene.render.resolution_x, scene.render.resolution_y],
        "frame_current": scene.frame_current,
        "frame_range": [scene.frame_start, scene.frame_end],
        "fps": scene.render.fps,
        "active_camera": scene.camera.name if scene.camera else None,
        "world": scene.world.name if scene.world else None,
        "active_object": bpy.context.view_layer.objects.active.name if bpy.context.view_layer.objects.active else None,
        "selected_objects": [o.name for o in bpy.context.selected_objects],
        "total_matching_objects": len(filtered),
        "returned_objects": len(items),
        "offset": offset,
        "has_more": offset + len(items) < len(filtered),
        "next_offset": offset + len(items) if offset + len(items) < len(filtered) else None,
        "objects": items,
        "collection_tree": _collection_tree(scene.collection),
    }


def cmd_get_object_info(params, ctx):
    obj = _get_object(params["name"])
    mn, mx = _world_bbox(obj)
    info = {
        "name": obj.name,
        "type": obj.type,
        "location": _round_vec(obj.location),
        "world_location": _round_vec(obj.matrix_world.to_translation()),
        "rotation": _rad_to_deg_list(obj.rotation_euler),
        "scale": _round_vec(obj.scale),
        "dimensions": _round_vec(obj.dimensions),
        "world_bbox_min": _round_vec(mn),
        "world_bbox_max": _round_vec(mx),
        "world_bbox_center": _round_vec((mn + mx) * 0.5),
        "parent": obj.parent.name if obj.parent else None,
        "children": [c.name for c in obj.children],
        "collections": [c.name for c in obj.users_collection],
        "hide_viewport": bool(obj.hide_viewport),
        "hide_render": bool(obj.hide_render),
        "modifiers": [{"name": m.name, "type": m.type, "show_viewport": m.show_viewport, "show_render": m.show_render}
                      for m in obj.modifiers],
        "constraints": [{"name": c.name, "type": c.type, "mute": c.mute} for c in obj.constraints],
        "materials": [slot.material.name if slot.material else None for slot in obj.material_slots],
        "custom_properties": {k: obj[k] for k in obj.keys() if not k.startswith("_") and isinstance(obj[k], (int, float, str, bool))},
    }
    if obj.type == "MESH" and obj.data:
        me = obj.data
        info["mesh"] = {
            "name": me.name,
            "vertices": len(me.vertices),
            "edges": len(me.edges),
            "polygons": len(me.polygons),
            "uv_layers": [u.name for u in me.uv_layers],
            "color_attributes": [a.name for a in getattr(me, "color_attributes", [])],
        }
        if params.get("include_geometry"):
            lim = int(params.get("geometry_limit", 2000))
            space_world = params.get("geometry_space", "local") == "world"
            mw = obj.matrix_world
            verts = []
            for v in me.vertices[:lim]:
                co = (mw @ v.co) if space_world else v.co
                verts.append(_round_vec(co, 5))
            info["mesh"]["geometry_space"] = "world" if space_world else "local"
            info["mesh"]["vertex_coords"] = verts
            info["mesh"]["faces"] = [list(p.vertices) for p in me.polygons[:lim]]
            info["mesh"]["truncated"] = len(me.vertices) > lim or len(me.polygons) > lim
    elif obj.type == "LIGHT" and obj.data:
        lt = obj.data
        info["light"] = {
            "type": lt.type,
            "energy": round(float(lt.energy), 4),
            "color": _round_vec(lt.color),
        }
    elif obj.type == "CAMERA" and obj.data:
        cam = obj.data
        info["camera"] = {
            "type": cam.type,
            "lens": round(float(cam.lens), 3),
            "ortho_scale": round(float(cam.ortho_scale), 3),
            "clip_start": round(float(cam.clip_start), 5),
            "clip_end": round(float(cam.clip_end), 3),
            "use_dof": bool(cam.dof.use_dof),
            "focus_distance": round(float(cam.dof.focus_distance), 4),
            "aperture_fstop": round(float(cam.dof.aperture_fstop), 3),
        }
    if obj.animation_data and obj.animation_data.action:
        act = obj.animation_data.action
        info["animation_action"] = act.name
    return info


# --------------------------------------------------------------------------
# 2. Object creation & manipulation
# --------------------------------------------------------------------------

def _build_bmesh_primitive(kind, params):
    bm = bmesh.new()
    try:
        uv_layer = bm.loops.layers.uv.new("UVMap")  # noqa: F841
        size = float(params.get("size", 2.0))
        radius = float(params.get("radius", 1.0))
        depth = float(params.get("depth", 2.0))
        if kind == "cube":
            bmesh.ops.create_cube(bm, size=size, calc_uvs=True)
        elif kind == "plane":
            bmesh.ops.create_grid(bm, x_segments=1, y_segments=1, size=size * 0.5, calc_uvs=True)
        elif kind == "grid":
            subs = int(params.get("subdivisions", 10))
            bmesh.ops.create_grid(bm, x_segments=subs, y_segments=subs, size=size * 0.5, calc_uvs=True)
        elif kind == "uv_sphere":
            segs = int(params.get("segments", 32))
            rings = int(params.get("rings", 16))
            bmesh.ops.create_uvsphere(bm, u_segments=segs, v_segments=rings, radius=radius, calc_uvs=True)
        elif kind == "ico_sphere":
            subs = int(params.get("subdivisions", 2))
            bmesh.ops.create_icosphere(bm, subdivisions=subs, radius=radius, calc_uvs=True)
        elif kind == "cylinder":
            segs = int(params.get("segments", 32))
            bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=False, segments=segs,
                                  radius1=radius, radius2=radius, depth=depth, calc_uvs=True)
        elif kind == "cone":
            segs = int(params.get("segments", 32))
            r_top = float(params.get("radius_top", 0.0))
            bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=False, segments=segs,
                                  radius1=radius, radius2=r_top, depth=depth, calc_uvs=True)
        elif kind == "circle":
            segs = int(params.get("segments", 32))
            fill = bool(params.get("fill", True))
            bmesh.ops.create_circle(bm, cap_ends=fill, cap_tris=False, segments=segs, radius=radius, calc_uvs=True)
        elif kind == "monkey":
            bmesh.ops.create_monkey(bm)
            if size != 2.0:
                factor = size / 2.0
                bmesh.ops.scale(bm, vec=(factor, factor, factor), verts=bm.verts)
        elif kind == "torus":
            maj_r = float(params.get("major_radius", 1.0))
            min_r = float(params.get("minor_radius", 0.25))
            maj_seg = int(params.get("segments", 48))
            min_seg = int(params.get("rings", 16))
            verts_grid = []
            for i in range(maj_seg):
                u = 2.0 * math.pi * i / maj_seg
                cu, su = math.cos(u), math.sin(u)
                ring = []
                for j in range(min_seg):
                    v = 2.0 * math.pi * j / min_seg
                    cv, sv = math.cos(v), math.sin(v)
                    r = maj_r + min_r * cv
                    ring.append(bm.verts.new((r * cu, r * su, min_r * sv)))
                verts_grid.append(ring)
            for i in range(maj_seg):
                ni = (i + 1) % maj_seg
                for j in range(min_seg):
                    nj = (j + 1) % min_seg
                    f = bm.faces.new((verts_grid[i][j], verts_grid[ni][j], verts_grid[ni][nj], verts_grid[i][nj]))
                    for loop, (iu, iv) in zip(f.loops, ((i, j), (i + 1, j), (i + 1, j + 1), (i, j + 1))):
                        loop[uv_layer].uv = (iu / maj_seg, iv / min_seg)
        me = bpy.data.meshes.new(params.get("name") or kind.capitalize())
        bm.to_mesh(me)
        me.update()
        return me
    finally:
        bm.free()


def cmd_create_object(params, ctx):
    # Validate references first so a typo does not leave a half-configured object behind.
    preset_mat = _get_material(params["material"]) if "material" in params else None
    parent_obj = _get_object(params["parent"]) if "parent" in params else None
    _push_undo("create_object")
    kind = params["kind"]
    name = params.get("name") or kind.capitalize()
    col = _ensure_collection(params.get("collection"))

    if kind in ("cube", "plane", "grid", "uv_sphere", "ico_sphere", "cylinder", "cone", "circle", "monkey", "torus"):
        me = _build_bmesh_primitive(kind, params)
        if params.get("smooth"):
            for poly in me.polygons:
                poly.use_smooth = True
        obj = bpy.data.objects.new(name, me)
        col.objects.link(obj)
    elif kind == "empty":
        obj = bpy.data.objects.new(name, None)
        obj.empty_display_type = params.get("empty_display", "PLAIN_AXES")
        obj.empty_display_size = float(params.get("size", 1.0))
        col.objects.link(obj)
    elif kind == "camera":
        cam = bpy.data.cameras.new(name)
        if "lens" in params:
            cam.lens = float(params["lens"])
        obj = bpy.data.objects.new(name, cam)
        col.objects.link(obj)
        if params.get("set_active_camera", True):
            bpy.context.scene.camera = obj
    elif kind == "light":
        ltype = params.get("light_type", "POINT")
        lt = bpy.data.lights.new(name, type=ltype)
        if "energy" in params:
            lt.energy = float(params["energy"])
        if "color" in params:
            lt.color = _parse_color(params["color"], with_alpha=False)
        if "light_size" in params:
            sz = float(params["light_size"])
            for attr in ("shadow_soft_size", "size"):
                if hasattr(lt, attr):
                    setattr(lt, attr, sz)
        if ltype == "SPOT" and "spot_angle" in params and hasattr(lt, "spot_size"):
            lt.spot_size = math.radians(float(params["spot_angle"]))
        obj = bpy.data.objects.new(name, lt)
        col.objects.link(obj)
    elif kind == "text":
        cu = bpy.data.curves.new(name=name, type="FONT")
        cu.body = params.get("text", "Metin")
        cu.size = float(params.get("size", 1.0))
        if "extrude" in params:
            cu.extrude = float(params["extrude"])
        if "bevel_depth" in params:
            cu.bevel_depth = float(params["bevel_depth"])
        obj = bpy.data.objects.new(name, cu)
        col.objects.link(obj)
    elif kind == "curve":
        pts = params.get("points")
        if not pts or len(pts) < 2:
            raise HandlerError("curve için en az 2 noktalı 'points' listesi gerekli.")
        cu = bpy.data.curves.new(name=name, type="CURVE")
        cu.dimensions = "3D"
        ctype = params.get("curve_type", "BEZIER")
        spline = cu.splines.new(type=ctype)
        if ctype == "BEZIER":
            spline.bezier_points.add(len(pts) - 1)
            for i, p in enumerate(pts):
                bp = spline.bezier_points[i]
                bp.co = _vec3(p)
                bp.handle_left_type = "AUTO"
                bp.handle_right_type = "AUTO"
        else:
            spline.points.add(len(pts) - 1)
            for i, p in enumerate(pts):
                v = _vec3(p)
                spline.points[i].co = (v.x, v.y, v.z, 1.0)
        spline.use_cyclic_u = bool(params.get("cyclic", False))
        if "bevel_depth" in params:
            cu.bevel_depth = float(params["bevel_depth"])
        if "extrude" in params:
            cu.extrude = float(params["extrude"])
        if params.get("fill"):
            cu.fill_mode = "FULL"
        obj = bpy.data.objects.new(name, cu)
        col.objects.link(obj)
    else:
        raise HandlerError("Bilinmeyen nesne türü: %s" % kind)

    if "location" in params:
        obj.location = _vec3(params["location"])
    if "rotation" in params:
        obj.rotation_euler = _deg_to_rad_vec(params["rotation"])
    if "scale" in params:
        obj.scale = _vec3(params["scale"], (1.0, 1.0, 1.0))
    if parent_obj is not None:
        _parent_keep_world(obj, parent_obj)
    if "look_at" in params:
        bpy.context.view_layer.update()
        _look_at(obj, params["look_at"])
    if preset_mat is None and "color" in params and kind != "light" and hasattr(obj.data, "materials"):
        # 'color' on geometry = a simple colored material (reused for the same color).
        rgba = _parse_color(params["color"], with_alpha=True)
        # Name by the sRGB hex the user thinks in ('#A03030' -> MCP_Color_A03030), not the linear value.
        def _to_srgb(c):
            c = max(0.0, min(1.0, c))
            return c * 12.92 if c <= 0.0031308 else 1.055 * c ** (1.0 / 2.4) - 0.055
        mat_name = "MCP_Color_%02X%02X%02X" % tuple(int(round(_to_srgb(c) * 255)) for c in rgba[:3])
        preset_mat = bpy.data.materials.get(mat_name)
        if preset_mat is None:
            preset_mat = bpy.data.materials.new(mat_name)
            preset_mat.use_nodes = True
            bsdf = next((n for n in preset_mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
            if bsdf is not None:
                _set_bsdf_input(bsdf, ("Base Color",), rgba)
                _set_bsdf_input(bsdf, ("Roughness",), 0.5)
            preset_mat.diffuse_color = rgba
    if preset_mat is not None and hasattr(obj.data, "materials"):
        obj.data.materials.append(preset_mat)

    _select_only([obj], active=obj)
    bpy.context.view_layer.update()
    return {
        "name": obj.name,
        "type": obj.type,
        "location": _round_vec(obj.location),
        "rotation": _rad_to_deg_list(obj.rotation_euler),
        "scale": _round_vec(obj.scale),
        "dimensions": _round_vec(obj.dimensions),
    }


def cmd_modify_object(params, ctx):
    _push_undo("modify_object")
    obj = _get_object(params["name"])

    if "new_name" in params:
        obj.name = params["new_name"]
    if "parent" in params:
        keep = params.get("keep_transform", True)
        mw = obj.matrix_world.copy()
        parent_name = params["parent"]
        obj.parent = _get_object(parent_name) if parent_name else None
        if keep:
            obj.matrix_world = mw
    if "location" in params:
        obj.location = _vec3(params["location"])
    if "translate" in params:
        obj.location = obj.location + _vec3(params["translate"])
    if "rotation" in params:
        obj.rotation_euler = _deg_to_rad_vec(params["rotation"])
    if "rotate" in params:
        d = _vec3(params["rotate"])
        obj.rotation_euler.x += math.radians(d.x)
        obj.rotation_euler.y += math.radians(d.y)
        obj.rotation_euler.z += math.radians(d.z)
    if "scale" in params:
        obj.scale = _vec3(params["scale"])
    if "dimensions" in params:
        bpy.context.view_layer.update()
        obj.dimensions = _vec3(params["dimensions"])
    if "look_at" in params:
        bpy.context.view_layer.update()
        _look_at(obj, params["look_at"])
    if "hide_viewport" in params:
        obj.hide_viewport = bool(params["hide_viewport"])
    if "hide_render" in params:
        obj.hide_render = bool(params["hide_render"])
    if "collection" in params:
        col = _ensure_collection(params["collection"])
        _link_exclusively(obj, col)
    if params.get("select"):
        _select_only([obj], active=obj)

    bpy.context.view_layer.update()
    return {
        "name": obj.name,
        "location": _round_vec(obj.location),
        "rotation": _rad_to_deg_list(obj.rotation_euler),
        "scale": _round_vec(obj.scale),
        "dimensions": _round_vec(obj.dimensions),
    }


def cmd_delete_objects(params, ctx):
    _push_undo("delete_objects")
    include_children = bool(params.get("include_children", False))
    purge_data = bool(params.get("purge_data", True))
    to_delete = []
    seen = set()

    def collect(o):
        if o.name in seen:
            return
        seen.add(o.name)
        if include_children:
            for ch in list(o.children):
                collect(ch)
        to_delete.append(o)

    not_found = []
    for name in params["names"]:
        o = bpy.data.objects.get(name)
        if o is None:
            not_found.append(name)
        else:
            collect(o)

    deleted_names = []
    for o in to_delete:
        data = o.data
        deleted_names.append(o.name)
        bpy.data.objects.remove(o, do_unlink=True)
        if purge_data and data is not None and data.users == 0:
            for coll_name in ("meshes", "curves", "lights", "cameras", "armatures", "lattices"):
                coll = getattr(bpy.data, coll_name, None)
                if coll is not None and data.name in coll:
                    try:
                        coll.remove(data)
                    except Exception:
                        pass
                    break
    return {"deleted": deleted_names, "not_found": not_found}


def cmd_duplicate_object(params, ctx):
    _push_undo("duplicate_object")
    src = _get_object(params["name"])
    count = int(params.get("count", 1))
    offset = _vec3(params.get("offset"), (0.0, 0.0, 0.0))
    rot_off = _vec3(params.get("rotation_offset"), (0.0, 0.0, 0.0))
    scale_factor = float(params.get("scale_factor", 1.0))
    linked = bool(params.get("linked", False))
    base_name = params.get("new_name")
    with_children = bool(params.get("include_children", True))

    created = []
    child_copies = []
    for i in range(1, count + 1):
        dup, kids = _copy_hierarchy(src, linked, with_children)
        child_copies.extend(kids)
        if base_name:
            dup.name = base_name if count == 1 else "%s_%02d" % (base_name, i)
        dup.location = src.location + offset * i
        dup.rotation_euler = mathutils.Euler((
            src.rotation_euler.x + math.radians(rot_off.x * i),
            src.rotation_euler.y + math.radians(rot_off.y * i),
            src.rotation_euler.z + math.radians(rot_off.z * i),
        ), "XYZ")
        dup.scale = src.scale * (scale_factor ** i)
        created.append(dup)

    _select_only(created, active=created[-1] if created else None)
    out = {"created": [o.name for o in created]}
    if child_copies:
        out["children_copied"] = len(child_copies)
    return out


def _copy_hierarchy(src, linked=False, with_children=True):
    """Copy an object (and, by default, its whole child hierarchy) into the same collections.
    Returns (root_copy, [child_copies]). Children keep their offsets relative to the new root."""
    originals = [src] + (list(src.children_recursive) if with_children else [])
    mapping = {}
    for o in originals:
        c = o.copy()
        if not linked and o.data is not None:
            c.data = o.data.copy()
        for col in o.users_collection or [bpy.context.scene.collection]:
            col.objects.link(c)
        mapping[o.name] = c
    for o in originals[1:]:
        c = mapping[o.name]
        if o.parent is not None and o.parent.name in mapping:
            pinv = c.matrix_parent_inverse.copy()
            c.parent = mapping[o.parent.name]
            c.matrix_parent_inverse = pinv
    return mapping[src.name], [mapping[o.name] for o in originals[1:]]


def cmd_clear_scene(params, ctx):
    _push_undo("clear_scene")
    keep = bool(params.get("keep_cameras_and_lights", True))
    purge = bool(params.get("purge_orphans", True))
    removed = 0
    for obj in list(bpy.data.objects):
        if keep and obj.type in ("CAMERA", "LIGHT"):
            continue
        bpy.data.objects.remove(obj, do_unlink=True)
        removed += 1
    if purge:
        for coll in (bpy.data.meshes, bpy.data.curves, bpy.data.materials):
            for item in list(coll):
                if item.users == 0:
                    coll.remove(item)
    return {"removed_objects": removed, "remaining_objects": [o.name for o in bpy.data.objects]}


# --------------------------------------------------------------------------
# 3. Materials, Modifiers, Operations
# --------------------------------------------------------------------------

def _set_bsdf_input(bsdf, names, value):
    for n in names:
        sock = bsdf.inputs.get(n)
        if sock is not None:
            sock.default_value = value
            return True
    return False


def cmd_set_material(params, ctx):
    _push_undo("set_material")
    mat_name = params["material"]
    mat = bpy.data.materials.get(mat_name)
    if mat is None:
        mat = bpy.data.materials.new(name=mat_name)
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    out_node = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None)
    if out_node is None:
        out_node = nt.nodes.new("ShaderNodeOutputMaterial")
    if not out_node.inputs["Surface"].is_linked:
        nt.links.new(bsdf.outputs["BSDF"], out_node.inputs["Surface"])

    if "base_color" in params:
        _set_bsdf_input(bsdf, ("Base Color",), _parse_color(params["base_color"], with_alpha=True))
    if "metallic" in params:
        _set_bsdf_input(bsdf, ("Metallic",), float(params["metallic"]))
    if "roughness" in params:
        _set_bsdf_input(bsdf, ("Roughness",), float(params["roughness"]))
    if "ior" in params:
        _set_bsdf_input(bsdf, ("IOR",), float(params["ior"]))
    if "transmission" in params:
        _set_bsdf_input(bsdf, ("Transmission Weight", "Transmission"), float(params["transmission"]))
    if "alpha" in params:
        _set_bsdf_input(bsdf, ("Alpha",), float(params["alpha"]))
    if "emission_color" in params:
        _set_bsdf_input(bsdf, ("Emission Color", "Emission"), _parse_color(params["emission_color"], with_alpha=True))
    if "emission_strength" in params:
        _set_bsdf_input(bsdf, ("Emission Strength",), float(params["emission_strength"]))
    if "subsurface" in params:
        _set_bsdf_input(bsdf, ("Subsurface Weight", "Subsurface"), float(params["subsurface"]))
    if "coat" in params:
        _set_bsdf_input(bsdf, ("Coat Weight", "Clearcoat"), float(params["coat"]))
    if "sheen" in params:
        _set_bsdf_input(bsdf, ("Sheen Weight", "Sheen"), float(params["sheen"]))
    if "specular" in params:
        _set_bsdf_input(bsdf, ("Specular IOR Level", "Specular"), float(params["specular"]))

    if "image_texture" in params:
        img_path, _ = path_jail.resolve_in_jail(
            params["image_texture"], ctx["workspace_dir"],
            allowed_exts=(".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".exr", ".hdr", ".bmp"),
            must_exist=True,
        )
        tex_node = next((n for n in nt.nodes if n.type == "TEX_IMAGE"), None)
        if tex_node is None:
            tex_node = nt.nodes.new("ShaderNodeTexImage")
        tex_node.image = bpy.data.images.load(img_path, check_existing=True)
        nt.links.new(tex_node.outputs["Color"], bsdf.inputs["Base Color"])

    assigned = []
    mode = params.get("assign_mode", "replace_all")
    for obj_name in params.get("objects") or []:
        obj = _get_object(obj_name)
        if not hasattr(obj.data, "materials"):
            raise HandlerError("'%s' nesnesi materyal desteklemiyor." % obj_name)
        mats = obj.data.materials
        if mode == "replace_all":
            mats.clear()
            mats.append(mat)
        elif mode == "append":
            mats.append(mat)
        elif mode == "first_slot":
            if len(mats) == 0:
                mats.append(mat)
            else:
                mats[0] = mat
        assigned.append(obj.name)

    return {"material": mat.name, "assigned_to": assigned}


_POINTER_COLLECTIONS = {
    "Object": "objects", "Collection": "collections", "Material": "materials",
    "NodeTree": "node_groups", "GeometryNodeTree": "node_groups", "ShaderNodeTree": "node_groups",
    "Image": "images", "Texture": "textures", "Mesh": "meshes", "Curve": "curves",
    "World": "worlds", "Camera": "cameras", "Light": "lights", "VectorFont": "fonts",
}
_BLOCKED_POINTER_TYPES = {"Text", "Library", "CacheFile", "Sound", "MovieClip", "PreferencesFilePaths"}


def _resolve_pointer(fixed_type, val):
    if fixed_type in _BLOCKED_POINTER_TYPES:
        raise HandlerError("'%s' türündeki işaretçiler güvenlik nedeniyle ayarlanamaz." % fixed_type)
    coll_name = _POINTER_COLLECTIONS.get(fixed_type)
    if coll_name is None:
        raise HandlerError("'%s' türündeki işaretçi ad ile ayarlanamıyor." % fixed_type)
    if not val:
        return None
    item = getattr(bpy.data, coll_name).get(val)
    if item is None:
        raise HandlerError("%s bulunamadı: '%s'" % (fixed_type, val))
    return item


def _assign_rna_prop(holder, key, val):
    if not isinstance(key, str) or key.startswith("_") or key in _BLOCKED_RNA_PROPS:
        raise HandlerError("'%s' özelliği güvenlik nedeniyle değiştirilemez." % key)
    prop_def = holder.bl_rna.properties.get(key) if hasattr(holder, "bl_rna") else None
    if prop_def is None:
        raise HandlerError("Özellik bulunamadı: '%s' (%s)" % (key, getattr(getattr(holder, "bl_rna", None), "identifier", "?")))
    if prop_def.is_readonly:
        raise HandlerError("'%s' özelliği salt okunur." % key)
    if prop_def.type == "POINTER":
        fixed_type = prop_def.fixed_type.identifier if prop_def.fixed_type else ""
        if isinstance(val, str) or val is None:
            val = _resolve_pointer(fixed_type, val)
        elif fixed_type in _BLOCKED_POINTER_TYPES:
            raise HandlerError("'%s' türündeki işaretçiler güvenlik nedeniyle ayarlanamaz." % fixed_type)
    try:
        setattr(holder, key, val)
    except (TypeError, ValueError, AttributeError) as exc:
        raise HandlerError("'%s' ayarlanamadı: %s" % (key, exc))


def cmd_manage_modifier(params, ctx):
    obj = _get_object(params["object"])
    action = params["action"]

    if action == "list":
        return {"modifiers": [{"name": m.name, "type": m.type, "show_viewport": m.show_viewport, "show_render": m.show_render}
                              for m in obj.modifiers]}
    if action == "describe":
        # Discover a modifier type's settable properties (types, enum options, defaults)
        # without guessing: add a temporary modifier, read its RNA, remove it again.
        mtype = params.get("modifier_type")
        if not mtype:
            raise HandlerError("'describe' için 'modifier_type' gerekli.")
        try:
            tmp = obj.modifiers.new(name="_mcp_describe", type=mtype)
        except TypeError as exc:
            raise HandlerError("Geçersiz modifier_type '%s': %s" % (mtype, exc))
        if tmp is None:
            raise HandlerError("'%s' modifier'ı bu nesne türüne (%s) eklenemiyor." % (mtype, obj.type))
        try:
            base = set(bpy.types.Modifier.bl_rna.properties.keys())
            return {"modifier_type": mtype, "properties": _describe_struct(tmp, skip=base, writable_only=True)["properties"]}
        finally:
            obj.modifiers.remove(tmp)

    _push_undo("manage_modifier:" + action)
    if action == "add":
        mtype = params.get("modifier_type")
        if not mtype:
            raise HandlerError("'add' işlemi için 'modifier_type' gerekli.")
        mod_name = params.get("name") or mtype.capitalize()
        try:
            mod = obj.modifiers.new(name=mod_name, type=mtype)
        except TypeError as exc:
            raise HandlerError("Geçersiz modifier_type '%s': %s" % (mtype, exc))
        for k, v in (params.get("properties") or {}).items():
            _assign_rna_prop(mod, k, v)
        return {"name": mod.name, "type": mod.type}

    mod_name = params.get("name")
    if not mod_name:
        raise HandlerError("Modifier 'name' parametresi gerekli.")
    mod = obj.modifiers.get(mod_name)
    if mod is None:
        raise HandlerError("Modifier bulunamadı: '%s'" % mod_name)

    if action == "update":
        for k, v in (params.get("properties") or {}).items():
            _assign_rna_prop(mod, k, v)
        return {"name": mod.name, "type": mod.type}
    if action == "remove":
        obj.modifiers.remove(mod)
        return {"removed": mod_name}
    if action == "apply":
        _select_only([obj], active=obj)
        with bpy.context.temp_override(object=obj, active_object=obj, selected_objects=[obj]):
            bpy.ops.object.modifier_apply(modifier=mod.name)
        return {"applied": mod_name}
    raise HandlerError("Bilinmeyen işlem: %s" % action)


def cmd_object_operation(params, ctx):
    op = params["operation"]
    objs = [_get_object(n) for n in params["objects"]]
    if op not in ("select", "set_active"):
        _push_undo("object_operation:" + op)

    if op == "select":
        _select_only(objs, active=objs[0])
        return {"selected": [o.name for o in objs], "active": objs[0].name}
    if op == "set_active":
        _select_only([objs[0]], active=objs[0])
        return {"active": objs[0].name}
    if op in ("shade_smooth", "shade_flat"):
        smooth = (op == "shade_smooth")
        for o in objs:
            if o.type == "MESH" and o.data:
                for p in o.data.polygons:
                    p.use_smooth = smooth
        return {"updated": [o.name for o in objs], "smooth": smooth}
    if op == "shade_auto_smooth":
        angle_rad = math.radians(float(params.get("angle", 30.0)))
        _select_only(objs, active=objs[0])
        with _view3d_override():
            if hasattr(bpy.ops.object, "shade_auto_smooth"):
                bpy.ops.object.shade_auto_smooth(use_auto_smooth=True, angle=angle_rad)
            elif hasattr(bpy.ops.object, "shade_smooth_by_angle"):
                bpy.ops.object.shade_smooth_by_angle(angle=angle_rad)
            else:
                for o in objs:
                    if o.type == "MESH" and o.data:
                        for p in o.data.polygons:
                            p.use_smooth = True
        return {"updated": [o.name for o in objs]}
    if op == "apply_transforms":
        loc = bool(params.get("location", True))
        rot = bool(params.get("rotation", True))
        sca = bool(params.get("scale", True))
        _select_only(objs, active=objs[0])
        with _view3d_override():
            bpy.ops.object.transform_apply(location=loc, rotation=rot, scale=sca)
        return {"applied_to": [o.name for o in objs]}
    if op in ("origin_to_geometry", "origin_to_3d_cursor"):
        _select_only(objs, active=objs[0])
        otype = "ORIGIN_GEOMETRY" if op == "origin_to_geometry" else "ORIGIN_CURSOR"
        with _view3d_override():
            bpy.ops.object.origin_set(type=otype, center="MEDIAN")
        return {"updated": [o.name for o in objs]}
    if op in ("recalculate_normals", "merge_by_distance"):
        dist = float(params.get("distance", 0.0001))
        for o in objs:
            if o.type != "MESH" or not o.data:
                continue
            bm = bmesh.new()
            try:
                bm.from_mesh(o.data)
                if op == "recalculate_normals":
                    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
                else:
                    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=dist)
                bm.to_mesh(o.data)
                o.data.update()
            finally:
                bm.free()
        return {"updated": [o.name for o in objs]}
    if op == "join":
        mesh_objs = [o for o in objs if o.type == "MESH"]
        if len(mesh_objs) < 2:
            raise HandlerError("'join' için en az 2 MESH nesnesi gerekli.")
        _select_only(mesh_objs, active=mesh_objs[0])
        with _view3d_override():
            bpy.ops.object.join()
        return {"joined_into": mesh_objs[0].name}
    if op == "convert_to_mesh":
        _select_only(objs, active=objs[0])
        with _view3d_override():
            bpy.ops.object.convert(target="MESH")
        return {"converted": [o.name for o in objs]}
    raise HandlerError("Bilinmeyen işlem: %s" % op)


# --------------------------------------------------------------------------
# 4. Safe RNA property introspection & mutation
# --------------------------------------------------------------------------

_BLOCKED_RNA_PROPS = frozenset({
    "filepath", "filepath_raw", "directory", "cache_directory", "render_cache_directory",
    "temporary_directory", "script", "python", "expression", "use_scripts_auto_execute",
})
_PATH_TOKEN_RE = re.compile(r"""([A-Za-z_][A-Za-z0-9_]*)|\[(\d+|'[^']*'|"[^"]*")\]""")


def _resolve_target_root(target_type, target_name):
    if target_type == "scene":
        return bpy.data.scenes.get(target_name) if target_name else bpy.context.scene
    if target_type == "world":
        return bpy.data.worlds.get(target_name) if target_name else bpy.context.scene.world
    if target_type == "view_layer":
        return bpy.context.scene.view_layers.get(target_name) if target_name else bpy.context.view_layer
    mapping = {
        "object": bpy.data.objects,
        "material": bpy.data.materials,
        "camera": bpy.data.cameras,
        "light": bpy.data.lights,
        "collection": bpy.data.collections,
        "mesh": bpy.data.meshes,
        "curve": bpy.data.curves,
        "node_group": bpy.data.node_groups,
        "image": bpy.data.images,
    }
    if target_type == "data":
        obj = _get_object(target_name)
        return obj.data
    coll = mapping.get(target_type)
    if coll is None:
        raise HandlerError("Geçersiz target_type: %s" % target_type)
    if not target_name:
        raise HandlerError("'%s' için 'target' adı zorunlu." % target_type)
    item = coll.get(target_name)
    if item is None:
        raise HandlerError("%s bulunamadı: '%s'" % (target_type, target_name))
    return item


def _walk_rna_path(root, path_str, stop_before_last=False):
    if not path_str:
        return root, None
    tokens = []
    for part in path_str.split("."):
        if not part:
            continue
        pos = 0
        for m in _PATH_TOKEN_RE.finditer(part):
            if m.start() != pos:
                raise HandlerError("Geçersiz yol sözdizimi: '%s'" % path_str)
            pos = m.end()
            if m.group(1):
                tokens.append(("attr", m.group(1)))
            else:
                idx = m.group(2)
                if idx.startswith(("'", '"')):
                    tokens.append(("key", idx[1:-1]))
                else:
                    tokens.append(("index", int(idx)))
        if pos != len(part):
            raise HandlerError("Geçersiz yol sözdizimi: '%s'" % path_str)
    if not tokens:
        return root, None

    steps = tokens[:-1] if stop_before_last else tokens
    cur = root
    for kind, val in steps:
        if kind == "attr":
            if val.startswith("_") or val in _BLOCKED_RNA_PROPS:
                raise HandlerError("'%s' özelliğine erişim güvenlik nedeniyle engelli." % val)
            if not hasattr(cur, val):
                raise HandlerError("'%s' üzerinde '%s' özelliği yok." % (type(cur).__name__, val))
            cur = getattr(cur, val)
        else:
            try:
                cur = cur[val]
            except (KeyError, IndexError, TypeError) as exc:
                raise HandlerError("İndeks/anahtar bulunamadı [%r]: %s" % (val, exc))
    return (cur, tokens[-1]) if stop_before_last else (cur, None)


def _serialize_rna_value(val):
    if isinstance(val, (bool, int, str)) or val is None:
        return val
    if isinstance(val, float):
        return round(val, 6)
    if isinstance(val, (mathutils.Vector, mathutils.Color, mathutils.Euler, mathutils.Quaternion)):
        return [round(float(x), 6) for x in val]
    if hasattr(val, "bl_rna") and hasattr(val, "name"):
        return {"_type": val.bl_rna.identifier, "name": val.name}
    if hasattr(val, "__len__") and not isinstance(val, (bytes, dict)):
        try:
            if len(val) <= 32:
                return [_serialize_rna_value(x) for x in val]
        except Exception:
            pass
    return repr(val)


def cmd_get_property(params, ctx):
    root = _resolve_target_root(params["target_type"], params.get("target"))
    if root is None:
        raise HandlerError("Hedef veri bloğu mevcut değil.")
    val, _ = _walk_rna_path(root, params.get("path") or "", stop_before_last=False)

    if hasattr(val, "bl_rna"):
        return _describe_struct(val)
    return {"value": _serialize_rna_value(val)}


def _describe_struct(val, skip=(), writable_only=False):
    props = {}
    for p in val.bl_rna.properties:
        ident = p.identifier
        if ident == "rna_type" or ident in _BLOCKED_RNA_PROPS or ident in skip:
            continue
        if writable_only and p.is_readonly:
            continue
        entry = {"type": p.type}
        if not writable_only:
            entry["readonly"] = bool(p.is_readonly)
        if p.type == "ENUM":
            entry["enum_items"] = [it.identifier for it in p.enum_items][:60]
        if p.type == "POINTER" and p.fixed_type:
            entry["pointer_to"] = p.fixed_type.identifier
        if p.type != "COLLECTION":
            try:
                entry["value"] = _serialize_rna_value(getattr(val, ident))
            except Exception:
                pass
        props[ident] = entry
    return {"struct": val.bl_rna.identifier, "properties": props}


def cmd_set_property(params, ctx):
    _push_undo("set_property")
    root = _resolve_target_root(params["target_type"], params.get("target"))
    if root is None:
        raise HandlerError("Hedef veri bloğu mevcut değil.")
    holder, last = _walk_rna_path(root, params["path"], stop_before_last=True)
    kind, key = last
    val = params["value"]

    if kind == "attr":
        if key.startswith("_") or key in _BLOCKED_RNA_PROPS:
            raise HandlerError("'%s' özelliği güvenlik nedeniyle değiştirilemez." % key)
        _assign_rna_prop(holder, key, val)
        new_val = getattr(holder, key)
    else:
        if isinstance(key, str) and (key.startswith("_") or key in _BLOCKED_RNA_PROPS):
            raise HandlerError("'%s' anahtarı güvenlik nedeniyle değiştirilemez." % key)
        try:
            holder[key] = val
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            raise HandlerError("'%s' ayarlanamadı: %s" % (params["path"], exc))
        new_val = holder[key]
    return {"path": params["path"], "value": _serialize_rna_value(new_val)}


# --------------------------------------------------------------------------
# 5. Animation, Camera, World, Render, Viewport, Collections, Undo, Files
# --------------------------------------------------------------------------

def _object_fcurves(obj):
    """F-Curves of an object's action: Blender 4.4+ slotted actions (5.x has no Action.fcurves),
    falling back to the legacy API."""
    ad = obj.animation_data
    act = ad.action if ad else None
    if act is None:
        return []
    slot = getattr(ad, "action_slot", None)
    if slot is not None:
        try:
            from bpy_extras import anim_utils
            bag = anim_utils.action_get_channelbag_for_slot(act, slot)
            if bag is not None:
                return list(bag.fcurves)
        except (ImportError, AttributeError):
            pass
    return list(getattr(act, "fcurves", []) or [])


def cmd_animation(params, ctx):
    _push_undo("animation")
    scene = bpy.context.scene
    action = params["action"]

    if action == "set_frame":
        scene.frame_set(int(params.get("frame", 1)))
        return {"frame_current": scene.frame_current}
    if action == "set_frame_range":
        if "frame_start" in params:
            scene.frame_start = int(params["frame_start"])
        if "frame_end" in params:
            scene.frame_end = int(params["frame_end"])
        if "fps" in params:
            scene.render.fps = int(params["fps"])
        return {"frame_start": scene.frame_start, "frame_end": scene.frame_end, "fps": scene.render.fps}

    obj = _get_object(params.get("object") or "")
    if action == "clear_animation":
        obj.animation_data_clear()
        return {"cleared": obj.name}

    data_path = params.get("data_path")
    if not data_path:
        raise HandlerError("'data_path' parametresi gerekli.")
    frame = int(params.get("frame", scene.frame_current))
    index = int(params.get("index", -1))

    if action == "insert_keyframe":
        if "value" in params:
            v = params["value"]
            if data_path == "rotation_euler" and isinstance(v, (list, tuple)) and len(v) == 3:
                v = _deg_to_rad_vec(v)
            holder, last = _walk_rna_path(obj, data_path, stop_before_last=True)
            if last[0] == "attr":
                if last[1].startswith("_") or last[1] in _BLOCKED_RNA_PROPS:
                    raise HandlerError("'%s' özelliği güvenlik nedeniyle değiştirilemez." % last[1])
                try:
                    setattr(holder, last[1], v)
                except (TypeError, ValueError, AttributeError) as exc:
                    raise HandlerError("'%s' ayarlanamadı: %s" % (data_path, exc))
            else:
                holder[last[1]] = v
        obj.keyframe_insert(data_path=data_path, frame=frame, index=index)
        out = {"object": obj.name, "data_path": data_path, "frame": frame}
        interp = params.get("interpolation")
        if interp:
            changed = 0
            for fc in _object_fcurves(obj):
                if fc.data_path == data_path:
                    for kp in fc.keyframe_points:
                        if int(round(kp.co.x)) == frame:
                            kp.interpolation = interp
                            changed += 1
            if not changed:
                out["warning"] = "Anahtar kare eklendi ama interpolasyon ayarlanamadı (F-Curve bulunamadı)."
        return out

    if action == "delete_keyframe":
        obj.keyframe_delete(data_path=data_path, frame=frame, index=index)
        return {"deleted": True, "object": obj.name, "data_path": data_path, "frame": frame}
    raise HandlerError("Bilinmeyen işlem: %s" % action)


def cmd_setup_camera(params, ctx):
    _push_undo("setup_camera")
    scene = bpy.context.scene
    cam_name = params.get("name")
    if cam_name and bpy.data.objects.get(cam_name):
        obj = _get_object(cam_name)
        if obj.type != "CAMERA":
            raise HandlerError("'%s' bir kamera değil." % cam_name)
    elif scene.camera and not cam_name:
        obj = scene.camera
    else:
        cname = cam_name or "Camera"
        cam_data = bpy.data.cameras.new(cname)
        obj = bpy.data.objects.new(cname, cam_data)
        scene.collection.objects.link(obj)

    cam = obj.data
    if "location" in params:
        obj.location = _vec3(params["location"])
    if "rotation" in params and "look_at" not in params and "look_at_object" not in params:
        obj.rotation_euler = _deg_to_rad_vec(params["rotation"])
    if "lens" in params:
        cam.lens = float(params["lens"])
    if "orthographic" in params:
        cam.type = "ORTHO" if params["orthographic"] else "PERSP"
    if "ortho_scale" in params:
        cam.ortho_scale = float(params["ortho_scale"])

    bpy.context.view_layer.update()
    interior = None
    if params.get("inside"):
        # Interior shot: the camera stands INSIDE the room (orbit/frame would put it behind a wall).
        from . import handlers_interior
        interior = handlers_interior.setup_interior_camera(obj, cam, params)
    elif "look_at_object" in params:
        target_obj = _get_object(params["look_at_object"])
        mn, mx = _world_bbox(target_obj)
        _look_at(obj, (mn + mx) * 0.5)
    elif "look_at" in params:
        _look_at(obj, params["look_at"])

    # orbit_azimuth / orbit_elevation: describe the viewpoint as angles around the subject
    # (azimuth 0 = from the front (-Y), 90 = from the right (+X), 180 = from behind).
    orbit = interior is None and ("orbit_azimuth" in params or "orbit_elevation" in params)
    frame_names = params.get("frame_objects") if interior is None else None
    if orbit and not frame_names:
        if "look_at_object" in params:
            frame_names = [params["look_at_object"]]
        else:
            frame_names = [o.name for o in _hero_objects(scene)]
        if not frame_names:
            raise HandlerError("orbit için kadraja alınacak nesne yok; 'frame_objects' verin.")
    if frame_names:
        bpy.context.view_layer.update()
        fobjs = _with_children([_get_object(n) for n in frame_names])
        fobjs = [o for o in fobjs if o.type not in ("EMPTY", "LIGHT", "CAMERA")] or fobjs
        mn, mx = _combined_bbox(fobjs)
        center = (mn + mx) * 0.5
        radius = max((mx - mn).length * 0.5, 1e-3)
        fov = min(cam.angle_x, cam.angle_y) if hasattr(cam, "angle_x") else math.radians(40.0)
        dist = (radius / max(math.tan(fov * 0.5), 0.1)) * 1.25 * float(params.get("distance_factor", 1.0))
        if cam.type == "ORTHO":
            cam.ortho_scale = radius * 2.4 * float(params.get("distance_factor", 1.0))
        if cam.clip_end < dist + radius * 4.0:
            cam.clip_end = dist + radius * 4.0
        if cam.clip_start > max(dist - radius * 1.5, 1e-4):
            cam.clip_start = max((dist - radius * 1.5) * 0.5, 1e-4)
        if orbit:
            az = math.radians(float(params.get("orbit_azimuth", 30.0)))
            el = math.radians(float(params.get("orbit_elevation", 20.0)))
            forward = -mathutils.Vector((math.sin(az) * math.cos(el), -math.cos(az) * math.cos(el), math.sin(el)))
        elif "location" in params and "rotation" not in params and (center - obj.location).length > 1e-6:
            # Keep the requested viewing direction (from 'location' towards the objects).
            forward = (center - obj.location).normalized()
        else:
            forward = obj.matrix_world.to_quaternion() @ mathutils.Vector((0.0, 0.0, -1.0))
        if forward.length < 1e-6:
            forward = mathutils.Vector((0.0, 1.0, -0.5)).normalized()
        obj.location = center - forward.normalized() * dist
        _look_at(obj, center)

    if "dof_object" in params:
        cam.dof.use_dof = True
        cam.dof.focus_object = _get_object(params["dof_object"])
    elif "dof_distance" in params:
        cam.dof.use_dof = True
        cam.dof.focus_distance = float(params["dof_distance"])
    if "fstop" in params:
        cam.dof.use_dof = True
        cam.dof.aperture_fstop = float(params["fstop"])
    if params.get("set_active", True):
        scene.camera = obj

    bpy.context.view_layer.update()
    out = {
        "camera": obj.name,
        "location": _round_vec(obj.location),
        "rotation": _rad_to_deg_list(obj.rotation_euler),
        "lens": round(float(cam.lens), 3),
    }
    if interior:
        out.update(interior)
    return out


_SKY_EXPOSURE = 0.1


def cmd_set_world(params, ctx):
    _push_undo("set_world")
    scene = bpy.context.scene
    world = scene.world
    if world is None:
        world = bpy.data.worlds.new("World")
        scene.world = world
    world.use_nodes = True
    nt = world.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputWorld")
    bg = nt.nodes.new("ShaderNodeBackground")
    nt.links.new(bg.outputs["Background"], out.inputs["Surface"])

    strength = float(params.get("strength", 1.0))
    mode = params["mode"]
    # The physical sky texture is ~10x brighter than a correctly exposed scene; scale it so that
    # strength 1.0 means "properly exposed daylight" in every mode.
    bg.inputs["Strength"].default_value = strength * (_SKY_EXPOSURE if mode == "sky" else 1.0)
    if mode == "color":
        col = _parse_color(params.get("color", [0.05, 0.05, 0.05]), with_alpha=True)
        bg.inputs["Color"].default_value = col
    elif mode == "hdri":
        if "hdri" not in params:
            raise HandlerError("'hdri' modu için 'hdri' dosya yolu gerekli.")
        hdri_path, _ = path_jail.resolve_in_jail(
            params["hdri"], ctx["workspace_dir"],
            allowed_exts=(".hdr", ".exr", ".png", ".jpg", ".jpeg"),
            must_exist=True,
        )
        tex = nt.nodes.new("ShaderNodeTexEnvironment")
        tex.image = bpy.data.images.load(hdri_path, check_existing=True)
        coord = nt.nodes.new("ShaderNodeTexCoord")
        mapping = nt.nodes.new("ShaderNodeMapping")
        mapping.inputs["Rotation"].default_value[2] = math.radians(float(params.get("rotation", 0.0)))
        nt.links.new(coord.outputs["Generated"], mapping.inputs["Vector"])
        nt.links.new(mapping.outputs["Vector"], tex.inputs["Vector"])
        nt.links.new(tex.outputs["Color"], bg.inputs["Color"])
    elif mode == "sky":
        sky = nt.nodes.new("ShaderNodeTexSky")
        if hasattr(sky, "sun_elevation") and "sun_elevation" in params:
            sky.sun_elevation = math.radians(float(params["sun_elevation"]))
        if hasattr(sky, "sun_rotation") and "sun_rotation" in params:
            sky.sun_rotation = math.radians(float(params["sun_rotation"]))
        if hasattr(sky, "sun_disc") and "sun_disc" in params:
            sky.sun_disc = bool(params["sun_disc"])
        nt.links.new(sky.outputs["Color"], bg.inputs["Color"])
    return {"world": world.name, "mode": mode, "strength": strength}


def cmd_render_settings(params, ctx):
    scene = bpy.context.scene
    rnd = scene.render
    if params:
        _push_undo("render_settings")

    quality = params.get("quality")
    if quality:
        # One-word quality levels: fast look-dev vs. final output, for whichever engine is active.
        pct, cyc, eev = {"draft": (50, 32, 16), "preview": (75, 96, 32), "final": (100, 384, 64)}[quality]
        rnd.resolution_percentage = pct
        if hasattr(scene, "cycles"):
            scene.cycles.samples = cyc
            if hasattr(scene.cycles, "use_denoising"):
                scene.cycles.use_denoising = True
            if hasattr(scene.cycles, "use_adaptive_sampling"):
                scene.cycles.use_adaptive_sampling = True
        if hasattr(scene, "eevee") and hasattr(scene.eevee, "taa_render_samples"):
            scene.eevee.taa_render_samples = eev

    if "engine" in params:
        eng = params["engine"].upper().strip()
        candidates = [eng]
        if eng in ("EEVEE", "BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
            candidates = ["BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"]
        elif eng in ("WORKBENCH", "BLENDER_WORKBENCH"):
            candidates = ["BLENDER_WORKBENCH", "WORKBENCH"]
        last_err = None
        for cand in candidates:
            try:
                rnd.engine = cand
                last_err = None
                break
            except TypeError as exc:
                last_err = exc
        if last_err is not None:
            raise HandlerError("Desteklenmeyen render motoru '%s': %s" % (eng, last_err))
    if "resolution_x" in params:
        rnd.resolution_x = int(params["resolution_x"])
    if "resolution_y" in params:
        rnd.resolution_y = int(params["resolution_y"])
    if "resolution_percentage" in params:
        rnd.resolution_percentage = int(params["resolution_percentage"])
    if "transparent_background" in params:
        rnd.film_transparent = bool(params["transparent_background"])
    if "file_format" in params:
        rnd.image_settings.file_format = params["file_format"]
    if "samples" in params:
        s = int(params["samples"])
        if rnd.engine == "CYCLES" and hasattr(scene, "cycles"):
            scene.cycles.samples = s
        elif hasattr(scene, "eevee") and hasattr(scene.eevee, "taa_render_samples"):
            scene.eevee.taa_render_samples = s
    if "denoise" in params and hasattr(scene, "cycles") and hasattr(scene.cycles, "use_denoising"):
        scene.cycles.use_denoising = bool(params["denoise"])
    if "device" in params and hasattr(scene, "cycles"):
        scene.cycles.device = params["device"]
    if "view_transform" in params:
        scene.view_settings.view_transform = params["view_transform"]
    if "look" in params:
        scene.view_settings.look = params["look"]
    if "exposure" in params:
        scene.view_settings.exposure = float(params["exposure"])

    samples = scene.cycles.samples if (rnd.engine == "CYCLES" and hasattr(scene, "cycles")) else getattr(getattr(scene, "eevee", None), "taa_render_samples", None)
    return {
        "engine": rnd.engine,
        "resolution": [rnd.resolution_x, rnd.resolution_y],
        "resolution_percentage": rnd.resolution_percentage,
        "samples": samples,
        "transparent_background": bool(rnd.film_transparent),
        "view_transform": scene.view_settings.view_transform,
        "exposure": round(float(scene.view_settings.exposure), 3),
        "file_format": rnd.image_settings.file_format,
    }


_EXT_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".exr": "OPEN_EXR", ".tif": "TIFF",
                ".tiff": "TIFF", ".webp": "WEBP"}


def cmd_render(params, ctx):
    scene = bpy.context.scene
    old_cam = scene.camera
    if "camera" in params:
        cam_obj = _get_object(params["camera"])
        if cam_obj.type != "CAMERA":
            raise HandlerError("'%s' bir kamera değil." % params["camera"])
        scene.camera = cam_obj
    if scene.camera is None:
        raise HandlerError("Sahnede aktif kamera yok. Önce 'blender_setup_camera' çağırın.")
    if "frame" in params:
        scene.frame_set(int(params["frame"]))

    rel = params.get("filename") or ("renders/render_%d.png" % int(time.time()))
    abs_path, norm_rel = path_jail.resolve_in_jail(
        rel, ctx["workspace_dir"],
        allowed_exts=(".png", ".jpg", ".jpeg", ".exr", ".tif", ".tiff", ".webp"),
        create_parents=True,
    )

    old_filepath = scene.render.filepath
    old_format = scene.render.image_settings.file_format
    # The file extension decides the format; otherwise Blender writes e.g. 'a.png.jpg' and the
    # preview/analysis below silently finds no file.
    fmt = _EXT_FORMATS.get(os.path.splitext(abs_path)[1].lower())
    t0 = time.monotonic()
    try:
        if fmt and fmt != old_format:
            scene.render.image_settings.file_format = fmt
        scene.render.filepath = abs_path
        if params.get("animation"):
            bpy.ops.render.render(animation=True, write_still=False)
            return {
                "animation": True,
                "output_pattern": norm_rel,
                "elapsed_seconds": round(time.monotonic() - t0, 2),
            }
        bpy.ops.render.render(animation=False, write_still=True)
    finally:
        scene.render.filepath = old_filepath
        if scene.render.image_settings.file_format != old_format:
            try:
                scene.render.image_settings.file_format = old_format
            except TypeError:
                pass
        if "camera" in params:
            scene.camera = old_cam

    out = {
        "file": norm_rel,
        "absolute_path": abs_path,
        "resolution": [scene.render.resolution_x, scene.render.resolution_y],
        "engine": scene.render.engine,
        "elapsed_seconds": round(time.monotonic() - t0, 2),
    }
    if os.path.isfile(abs_path):
        prev = _encode_image_preview(abs_path, max_size=int(params.get("preview_max_size", 1024)), analyze=True)
        analysis = prev.pop("analysis", None)
        if analysis:
            out["analysis"] = analysis
        if params.get("return_image", True):
            out["images"] = [prev]
    return out


_VIEW_QUATS = {
    "front": mathutils.Euler((math.radians(90), 0, 0), "XYZ").to_quaternion(),
    "back": mathutils.Euler((math.radians(90), 0, math.radians(180)), "XYZ").to_quaternion(),
    "right": mathutils.Euler((math.radians(90), 0, math.radians(90)), "XYZ").to_quaternion(),
    "left": mathutils.Euler((math.radians(90), 0, math.radians(-90)), "XYZ").to_quaternion(),
    "top": mathutils.Euler((0, 0, 0), "XYZ").to_quaternion(),
    "bottom": mathutils.Euler((math.radians(180), 0, 0), "XYZ").to_quaternion(),
    "iso": mathutils.Euler((math.radians(60), 0, math.radians(45)), "XYZ").to_quaternion(),
}


def _find_view3d():
    wm = bpy.context.window_manager
    for w in (wm.windows if wm else []):
        for a in (w.screen.areas if w.screen else []):
            if a.type == "VIEW_3D":
                region = next((r for r in a.regions if r.type == "WINDOW"), None)
                space = a.spaces.active
                rv3d = space.region_3d if space else None
                if region and space and rv3d:
                    return w, w.screen, a, region, space, rv3d
    raise HandlerError("Açık bir 3D Görünüm alanı bulunamadı.")


def cmd_viewport_screenshot(params, ctx):
    if bpy.app.background:
        raise HandlerError("Viewport görüntüsü arayüzlü Blender gerektirir (arka plan modunda 'blender_render' kullanın).")
    win, screen, area, region, space, rv3d = _find_view3d()

    # 'views' returns several angles in ONE call (one image each) - the cheapest way
    # for an agent to check a model from all sides.
    views = list(params.get("views") or [params.get("view", "current")])
    shading = params.get("shading")
    max_size = int(params.get("max_size", 1024 if len(views) == 1 else 640))
    scene = bpy.context.scene

    saved_persp = rv3d.view_perspective
    saved_rot = rv3d.view_rotation.copy()
    saved_loc = rv3d.view_location.copy()
    saved_dist = rv3d.view_distance
    saved_shading = space.shading.type
    saved_overlays = space.overlay.show_overlays
    saved_rx, saved_ry, saved_rp = scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage
    saved_fp = scene.render.filepath
    saved_fmt = scene.render.image_settings.file_format

    focus_names = params.get("focus_objects")
    if focus_names:
        fobjs = [_get_object(n) for n in focus_names]
    else:
        fobjs = _hero_objects(scene) or list(scene.objects)

    images = []
    try:
        if shading:
            space.shading.type = shading
        # Overlays (grid, light/camera gizmos, relationship lines) clutter the picture an
        # agent judges the result by; hide them unless explicitly requested.
        space.overlay.show_overlays = bool(params.get("overlays", False))
        scene.render.resolution_percentage = 100
        scene.render.image_settings.file_format = "PNG"
        region_aspect = float(max(region.width, 1)) / float(max(region.height, 1))
        for view in views:
            rv3d.view_perspective = saved_persp
            rv3d.view_rotation = saved_rot
            rv3d.view_location = saved_loc
            rv3d.view_distance = saved_dist
            aspect = region_aspect
            if view == "camera":
                if scene.camera is None:
                    raise HandlerError("Sahnede aktif kamera yok. Önce blender_setup_camera çağırın.")
                rv3d.view_perspective = "CAMERA"
                aspect = (saved_rx * scene.render.pixel_aspect_x) / max(saved_ry * scene.render.pixel_aspect_y, 1e-6)
            elif view in _VIEW_QUATS:
                rv3d.view_perspective = "PERSP" if view == "iso" else "ORTHO"
                rv3d.view_rotation = _VIEW_QUATS[view]
                if fobjs:
                    mn, mx = _combined_bbox(fobjs)
                    rv3d.view_location = (mn + mx) * 0.5
                    rv3d.view_distance = max((mx - mn).length * 1.15, 0.05)
            elif view != "current":
                raise HandlerError("Geçersiz görünüm: %s" % view)

            if aspect >= 1.0:
                scene.render.resolution_x = max_size
                scene.render.resolution_y = max(64, int(round(max_size / aspect)))
            else:
                scene.render.resolution_y = max_size
                scene.render.resolution_x = max(64, int(round(max_size * aspect)))

            fd, tmp_png = tempfile.mkstemp(suffix=".png", prefix="mcp_vp_")
            os.close(fd)
            try:
                scene.render.filepath = tmp_png
                with bpy.context.temp_override(window=win, screen=screen, area=area, region=region):
                    bpy.ops.render.opengl(write_still=True, view_context=True)
                images.append(_encode_image_preview(tmp_png, max_size=max_size))
            finally:
                if os.path.exists(tmp_png):
                    try:
                        os.remove(tmp_png)
                    except OSError:
                        pass
        out = {"views": views, "shading": space.shading.type,
               "sizes": [[im["width"], im["height"]] for im in images], "images": images}
        if len(views) == 1:
            out.update({"view": views[0], "width": images[0]["width"], "height": images[0]["height"]})
        else:
            out["note"] = "Görüntüler 'views' sırasıyla döner."
        return out
    finally:
        rv3d.view_perspective = saved_persp
        rv3d.view_rotation = saved_rot
        rv3d.view_location = saved_loc
        rv3d.view_distance = saved_dist
        space.shading.type = saved_shading
        space.overlay.show_overlays = saved_overlays
        scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage = saved_rx, saved_ry, saved_rp
        scene.render.filepath = saved_fp
        scene.render.image_settings.file_format = saved_fmt


def cmd_collection(params, ctx):
    _push_undo("collection")
    action = params["action"]
    name = params["name"]

    if action == "create":
        parent = None
        if params.get("parent"):
            parent = bpy.data.collections.get(params["parent"])
            if parent is None:
                raise HandlerError("Üst koleksiyon bulunamadı: '%s'" % params["parent"])
        col = _ensure_collection(name, parent=parent)
        return {"collection": col.name}

    col = bpy.data.collections.get(name)
    if col is None:
        raise HandlerError("Koleksiyon bulunamadı: '%s'" % name)

    if action == "rename":
        if not params.get("new_name"):
            raise HandlerError("'new_name' gerekli.")
        col.name = params["new_name"]
        return {"collection": col.name}
    if action == "delete":
        # Objects AND child collections move up to the parent collection; removing the collection
        # alone would orphan its children (their objects vanish from the scene).
        scene_root = bpy.context.scene.collection
        parent = scene_root if col.name in scene_root.children else next(
            (c for c in bpy.data.collections if col.name in c.children), scene_root)
        moved = []
        for o in list(col.objects):
            if len(o.users_collection) <= 1 and o.name not in parent.objects:
                parent.objects.link(o)
                moved.append(o.name)
        kids = []
        for child in list(col.children):
            if child.name not in parent.children:
                parent.children.link(child)
            kids.append(child.name)
        bpy.data.collections.remove(col)
        return {"deleted": name, "moved_to": parent.name, "moved_objects": moved, "moved_collections": kids}
    if action in ("move_objects", "link_objects"):
        objs = [_get_object(n) for n in (params.get("objects") or [])]
        for o in objs:
            if action == "move_objects":
                _link_exclusively(o, col)
            elif o.name not in col.objects:
                col.objects.link(o)
        return {"collection": col.name, "objects": [o.name for o in objs]}
    if action == "set_visibility":
        if "hide_viewport" in params:
            col.hide_viewport = bool(params["hide_viewport"])
        if "hide_render" in params:
            col.hide_render = bool(params["hide_render"])
        return {"collection": col.name, "hide_viewport": col.hide_viewport, "hide_render": col.hide_render}
    raise HandlerError("Bilinmeyen işlem: %s" % action)


def cmd_undo(params, ctx):
    steps = int(params.get("steps", 1))
    redo = bool(params.get("redo", False))
    done = 0
    for _ in range(steps):
        try:
            res = bpy.ops.ed.redo() if redo else bpy.ops.ed.undo()
            if "FINISHED" in res:
                done += 1
            else:
                break
        except Exception:
            break
    return {"action": "redo" if redo else "undo", "steps_completed": done}


def cmd_save_file(params, ctx):
    if "filename" in params:
        abs_path, norm_rel = path_jail.resolve_in_jail(
            params["filename"], ctx["workspace_dir"],
            allowed_exts=(".blend",), create_parents=True,
        )
        if os.path.exists(abs_path) and not params.get("overwrite", False):
            raise HandlerError("Dosya zaten var: '%s'. Üzerine yazmak için overwrite=true verin." % norm_rel)
        bpy.ops.wm.save_as_mainfile(filepath=abs_path, copy=False)
        return {"saved": norm_rel, "absolute_path": abs_path}
    if not bpy.data.is_saved or not bpy.data.filepath:
        raise HandlerError("Dosya henüz hiç kaydedilmemiş; 'filename' parametresiyle çalışma klasörüne kaydedin.")
    bpy.ops.wm.save_mainfile()
    return {"saved": os.path.basename(bpy.data.filepath)}


def cmd_export(params, ctx):
    abs_path, norm_rel = path_jail.resolve_in_jail(
        params["filename"], ctx["workspace_dir"],
        allowed_exts=(".glb", ".gltf", ".fbx", ".obj", ".stl", ".ply", ".usd", ".usdc", ".usda"),
        create_parents=True,
    )
    if os.path.exists(abs_path) and not params.get("overwrite", False):
        raise HandlerError("Dosya zaten var: '%s'. Üzerine yazmak için overwrite=true verin." % norm_rel)

    use_sel = False
    if params.get("objects"):
        objs = [_get_object(n) for n in params["objects"]]
        _select_only(objs, active=objs[0])
        use_sel = True
    apply_mod = bool(params.get("apply_modifiers", True))
    ext = os.path.splitext(abs_path)[1].lower()

    if ext in (".glb", ".gltf"):
        fmt = "GLB" if ext == ".glb" else "GLTF_SEPARATE"
        bpy.ops.export_scene.gltf(filepath=abs_path, export_format=fmt, use_selection=use_sel, export_apply=apply_mod)
    elif ext == ".fbx":
        bpy.ops.export_scene.fbx(filepath=abs_path, use_selection=use_sel, use_mesh_modifiers=apply_mod)
    elif ext == ".obj":
        bpy.ops.wm.obj_export(filepath=abs_path, export_selected_objects=use_sel, apply_modifiers=apply_mod)
    elif ext == ".stl":
        bpy.ops.wm.stl_export(filepath=abs_path, export_selected_objects=use_sel, apply_modifiers=apply_mod)
    elif ext == ".ply":
        bpy.ops.wm.ply_export(filepath=abs_path, export_selected_objects=use_sel, apply_modifiers=apply_mod)
    elif ext in (".usd", ".usdc", ".usda"):
        bpy.ops.wm.usd_export(filepath=abs_path, selected_objects_only=use_sel)
    return {"exported": norm_rel, "absolute_path": abs_path, "size_bytes": os.path.getsize(abs_path)}


def cmd_import(params, ctx):
    _push_undo("import")
    abs_path, norm_rel = path_jail.resolve_in_jail(
        params["filename"], ctx["workspace_dir"],
        allowed_exts=(".glb", ".gltf", ".fbx", ".obj", ".stl", ".ply", ".usd", ".usdc", ".usda", ".usdz"),
        must_exist=True,
    )
    before = {o.name for o in bpy.data.objects}
    ext = os.path.splitext(abs_path)[1].lower()

    if ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=abs_path)
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=abs_path)
    elif ext == ".obj":
        bpy.ops.wm.obj_import(filepath=abs_path)
    elif ext == ".stl":
        bpy.ops.wm.stl_import(filepath=abs_path)
    elif ext == ".ply":
        bpy.ops.wm.ply_import(filepath=abs_path)
    elif ext in (".usd", ".usdc", ".usda", ".usdz"):
        bpy.ops.wm.usd_import(filepath=abs_path)

    new_objs = [o for o in bpy.data.objects if o.name not in before]
    if params.get("collection") and new_objs:
        col = _ensure_collection(params["collection"])
        for o in new_objs:
            _link_exclusively(o, col)
    return {"imported_from": norm_rel, "imported_objects": [o.name for o in new_objs]}


def cmd_list_workspace(params, ctx):
    root = path_jail.ensure_workspace_root(ctx["workspace_dir"])
    sub = (params.get("subdir") or "").strip()
    if sub:
        target_dir, _ = path_jail.resolve_in_jail(sub, ctx["workspace_dir"])
        if not os.path.isdir(target_dir):
            raise HandlerError("Klasör bulunamadı: '%s'" % sub)
    else:
        target_dir = root

    limit = int(params.get("limit", 100))
    offset = int(params.get("offset", 0))
    ext_filter = (params.get("extension") or "").lower().lstrip(".")
    entries = []
    seen = 0
    has_more = False
    for dirpath, dirnames, filenames in os.walk(target_dir):
        dirnames[:] = [d for d in sorted(dirnames) if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d))]
        for fn in sorted(filenames):
            if fn.startswith(".") or (ext_filter and not fn.lower().endswith("." + ext_filter)):
                continue
            if seen < offset:
                seen += 1
                continue
            if len(entries) >= limit:
                has_more = True
                break
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace("\\", "/")
            try:
                st = os.stat(full)
                entries.append({"path": rel, "size_bytes": st.st_size,
                                "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
            except OSError:
                pass
            seen += 1
        if has_more:
            break
    return {"workspace_dir": root, "offset": offset, "count": len(entries), "has_more": has_more,
            "next_offset": offset + len(entries) if has_more else None, "files": entries}


# --------------------------------------------------------------------------
# 6. execute_python (OFF / RESTRICTED / FULL)
# --------------------------------------------------------------------------

def _allowed_real_modules():
    return {
        "bpy": bpy, "bmesh": bmesh, "mathutils": mathutils, "math": math, "cmath": cmath,
        "random": random, "colorsys": colorsys, "itertools": itertools, "functools": functools,
        "collections": collections, "statistics": statistics, "json": json, "re": re,
        "decimal": decimal, "fractions": fractions, "heapq": heapq, "bisect": bisect,
        "copy": copy, "datetime": datetime,
    }


def cmd_execute_python(params, ctx):
    mode = ctx["python_mode"]
    if mode == "OFF":
        raise HandlerError(
            "Python çalıştırma şu anda KAPALI. Bu işlemi yapılandırılmış MCP araçlarıyla yapın veya "
            "kullanıcı Blender > 3D Görünüm > N > MCP panelinden Python modunu 'Kısıtlı' ya da 'Tam' yapabilir."
        )

    code = params["code"]
    timeout_s = float(params.get("timeout_seconds", 60))
    out_buf = io.StringIO()

    def _safe_print(*args, **kwargs):
        sep = kwargs.get("sep", " ")
        end = kwargs.get("end", "\n")
        text = sep.join(str(a) for a in args) + end
        if out_buf.tell() + len(text) <= 256 * 1024:
            out_buf.write(text)

    if mode == "RESTRICTED":
        try:
            compiled = code_guard.check_code(code)
        except code_guard.GuardError as exc:
            raise HandlerError(str(exc))
        proxies = code_guard.build_module_proxies(_allowed_real_modules())
        exec_globals = code_guard.build_restricted_globals(proxies, _safe_print)
    elif mode == "FULL":
        try:
            compiled = compile(code, "<mcp>", "exec")
        except SyntaxError as exc:
            raise HandlerError("Sözdizimi hatası (satır %s): %s" % (exc.lineno, exc.msg))
        exec_globals = {"__builtins__": __builtins__, "__name__": "__mcp__", "bpy": bpy, "bmesh": bmesh, "mathutils": mathutils, "math": math}
    else:
        raise HandlerError("Geçersiz Python modu: %s" % mode)

    _push_undo("execute_python")
    deadline = time.monotonic() + timeout_s

    def _tracer(frame, event, arg):
        if time.monotonic() > deadline:
            raise _ExecTimeout()
        return _tracer

    old_trace = sys.gettrace()
    try:
        with _view3d_override():
            if mode == "FULL":
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(out_buf):
                    sys.settrace(_tracer)
                    exec(compiled, exec_globals)
            else:
                sys.settrace(_tracer)
                exec(compiled, exec_globals)
    except _ExecTimeout:
        raise HandlerError("Python kodu %.0f saniye zaman aşımını aştı ve durduruldu." % timeout_s)
    except Exception:
        tb = traceback.format_exc()
        raise HandlerError("Python çalışma hatası", details=(out_buf.getvalue() + "\n" + tb).strip())
    finally:
        sys.settrace(old_trace)

    bpy.context.view_layer.update()
    res = {"mode": mode, "stdout": out_buf.getvalue().strip()}
    if "result" in exec_globals:
        res["result"] = _serialize_rna_value(exec_globals["result"])
    return res


HANDLERS = {
    "status": cmd_status,
    "get_scene_info": cmd_get_scene_info,
    "get_object_info": cmd_get_object_info,
    "create_object": cmd_create_object,
    "modify_object": cmd_modify_object,
    "delete_objects": cmd_delete_objects,
    "duplicate_object": cmd_duplicate_object,
    "clear_scene": cmd_clear_scene,
    "set_material": cmd_set_material,
    "manage_modifier": cmd_manage_modifier,
    "object_operation": cmd_object_operation,
    "get_property": cmd_get_property,
    "set_property": cmd_set_property,
    "animation": cmd_animation,
    "setup_camera": cmd_setup_camera,
    "set_world": cmd_set_world,
    "render_settings": cmd_render_settings,
    "render": cmd_render,
    "viewport_screenshot": cmd_viewport_screenshot,
    "collection": cmd_collection,
    "undo": cmd_undo,
    "save_file": cmd_save_file,
    "export": cmd_export,
    "import": cmd_import,
    "list_workspace": cmd_list_workspace,
    "execute_python": cmd_execute_python,
}

# v2 extensions (mesh editing, node graphs, constraints, lighting presets,
# scatter, UV unwrap, batch). Imported last: it reuses the helpers above.
from . import handlers_ext  # noqa: E402

HANDLERS.update(handlers_ext.HANDLERS)

# v3 extensions (arrange, measure, scene_audit, material_preset, create_shape, boolean).
from . import handlers_pro  # noqa: E402

HANDLERS.update(handlers_pro.HANDLERS)

# v3.1 extensions (pbr_material, image_plane, create_room + interior camera/lighting/audit helpers).
from . import handlers_interior  # noqa: E402

HANDLERS.update(handlers_interior.HANDLERS)
