"""
v3.1 command handlers: interiors and image-based assets.

  pbr_material   - material from image maps (base color, roughness, metallic, normal, height, ao, alpha,
                   emission) with correct color spaces and real-world tiling (UV or box projection)
  image_plane    - an image on a correctly proportioned plane (painting, poster, screen, window view),
                   optionally framed
  create_room    - floor, thick walls with door/window openings and ceiling in one call; openings are
                   fitted with window frames/glass/sills and door casings/leaves by default
  place_on_wall  - turn an object to face into the room and push it flush against a wall (pictures,
                   TVs, shelves, wardrobes, beds), with height/offset along the wall
  make_seamless  - write a seamlessly tiling copy of a workspace image

Also the interior helpers used by setup_camera(inside=...), lighting_preset(preset='interior') and
scene_audit (rooms built by create_room carry their interior box in a custom property).

Same rules as the other handler modules: validate inputs first, mark the undo step, confine every
file to the workspace jail, bpy/bmesh/mathutils + stdlib (numpy, bundled with Blender, for pixel work).
"""

import math
import os

import bmesh
import bpy
import mathutils
from mathutils import Vector

from . import handlers as H
from . import handlers_ext as X
from . import handlers_pro as P
from . import path_jail

HandlerError = H.HandlerError

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".exr", ".hdr", ".bmp")
ROOM_PROP = "mcp_room_interior"      # on a create_room root: interior box in its LOCAL space
OPENING_PROP = "mcp_opening"         # on an opening empty: [width, height]
INWARD_PROP = "mcp_inward"           # on an opening empty: unit vector pointing into the room (world, at creation)
_COLOR_MAPS = ("base_color", "emission")


# --------------------------------------------------------------------------
# images
# --------------------------------------------------------------------------

def load_image(rel_path, ctx, non_color=False):
    """Load a workspace image (re-using an already loaded copy) and set its color space."""
    abs_path, norm_rel = path_jail.resolve_in_jail(rel_path, ctx["workspace_dir"], allowed_exts=IMAGE_EXTS,
                                                   must_exist=True)
    img = bpy.data.images.load(abs_path, check_existing=True)
    want = "Non-Color" if non_color else "sRGB"
    try:
        if img.colorspace_settings.name != want:
            img.colorspace_settings.name = want
    except TypeError:
        pass
    return img, norm_rel


def _image_info(img, rel):
    return {"file": rel, "size": [int(img.size[0]), int(img.size[1])], "colorspace": img.colorspace_settings.name}


def _sock(sockets, *keys):
    """Socket by identifier first (unambiguous on Mix nodes), then by name."""
    for k in keys:
        for s in sockets:
            if s.identifier == k:
                return s
    for k in keys:
        s = sockets.get(k)
        if s is not None:
            return s
    raise HandlerError("Soket bulunamadı: %s" % "/".join(keys))


def _assign(mat, names, mode):
    assigned = []
    for oname in names or []:
        o = H._get_object(oname)
        if not hasattr(o.data, "materials"):
            raise HandlerError("'%s' nesnesi materyal desteklemiyor." % oname)
        mats = o.data.materials
        if mode == "append":
            mats.append(mat)
        elif mode == "first_slot" and len(mats):
            mats[0] = mat
        else:
            mats.clear()
            mats.append(mat)
        assigned.append(o.name)
    return assigned


def _tile_xy(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val), float(val)
    return float(val[0]), float(val[1])


# --------------------------------------------------------------------------
# pixel helpers: seamless tiles, luminance statistics (numpy ships with Blender)
# --------------------------------------------------------------------------

_SAVE_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".exr": "OPEN_EXR", ".tif": "TIFF",
                 ".tiff": "TIFF", ".webp": "WEBP"}
_MAX_PIXELS = 4096 * 4096


def _pixels(img):
    """(h, w, 4) float32 array of an image's stored pixel values."""
    import numpy as np
    w, h, ch = int(img.size[0]), int(img.size[1]), int(img.channels)
    if w <= 0 or h <= 0:
        raise HandlerError("Görüntü okunamadı veya boyutu 0: '%s'." % img.name)
    if w * h > _MAX_PIXELS:
        raise HandlerError("Görüntü çok büyük (%dx%d); en fazla 4096x4096 desteklenir." % (w, h))
    buf = np.empty(w * h * ch, dtype=np.float32)
    img.pixels.foreach_get(buf)
    a = buf.reshape(h, w, ch)
    if ch == 4:
        return a
    out = np.ones((h, w, 4), dtype=np.float32)
    out[:, :, :min(ch, 3)] = a[:, :, :min(ch, 3)]
    if ch < 3:
        out[:, :, 1] = out[:, :, 2] = out[:, :, 0]
    return out


def _seam_ratio(a):
    """Worst colour jump across a wrap-around border relative to the strongest column/row edge already
    inside the image: <= ~1 = the tile border is no more visible than lines the texture has anyway
    (plank joints, grout), >>1 = a visible seam."""
    import numpy as np
    rgb = a[:, :, :3]
    ratios = []
    for axis in (1, 0):
        inner = np.abs(np.diff(rgb, axis=axis)).mean(axis=(0, 2) if axis == 1 else (1, 2))
        edge = np.take(rgb, 0, axis=axis) - np.take(rgb, -1, axis=axis)
        ratios.append(np.abs(edge).mean() / max(float(inner.max()), 1e-4))
    return float(max(ratios))


def _seamless_array(a, blend):
    """Make a tile wrap seamlessly: per axis, cross-fade the image with a copy shifted by half its size.
    The shifted copy is continuous across the borders and its own seam sits in the middle, where the
    weight is fully on the original, so no seam is left anywhere."""
    import numpy as np

    def ramp(n):
        idx = np.arange(n, dtype=np.float32)
        t = np.clip(np.minimum(idx, n - 1 - idx) / max(blend * n, 1.0), 0.0, 1.0)
        return t * t * (3.0 - 2.0 * t)

    h, w = a.shape[:2]
    wx = ramp(w)[None, :, None]
    a = a * wx + np.roll(a, w // 2, axis=1) * (1.0 - wx)
    wy = ramp(h)[:, None, None]
    return a * wy + np.roll(a, h // 2, axis=0) * (1.0 - wy)


def _save_pixels(arr, abs_path, like):
    import numpy as np
    ext = os.path.splitext(abs_path)[1].lower()
    h, w = arr.shape[:2]
    out = bpy.data.images.new("MCP_tmp_save", w, h, alpha=True, float_buffer=bool(like.is_float))
    try:
        try:
            out.colorspace_settings.name = like.colorspace_settings.name
        except TypeError:
            pass
        out.pixels.foreach_set(np.ascontiguousarray(arr, dtype=np.float32).ravel())
        out.filepath_raw = abs_path
        out.file_format = _SAVE_FORMATS.get(ext, "PNG")
        out.save()
    finally:
        bpy.data.images.remove(out)
    norm = os.path.normcase(os.path.abspath(abs_path))
    for im in bpy.data.images:  # a stale copy of the old file may already be loaded
        if im.filepath and os.path.normcase(os.path.abspath(bpy.path.abspath(im.filepath))) == norm:
            im.reload()


def _seamless_target(rel):
    stem, ext = os.path.splitext(rel)
    if ext.lower() not in _SAVE_FORMATS:
        ext = ".png"
    return stem + "_seamless" + ext


def make_seamless_file(rel, ctx, blend=0.25, output=None):
    """Write a seamlessly tiling copy of a workspace image; returns (output_rel, info)."""
    blend = max(0.02, min(0.45, float(blend)))
    abs_in, rel = path_jail.resolve_in_jail(rel, ctx["workspace_dir"], allowed_exts=IMAGE_EXTS, must_exist=True)
    out_rel = output or _seamless_target(rel)
    if os.path.splitext(out_rel)[1].lower() not in _SAVE_FORMATS:
        raise HandlerError("output uzantısı şunlardan biri olmalı: %s" % ", ".join(sorted(_SAVE_FORMATS)))
    abs_out, out_rel = path_jail.resolve_in_jail(out_rel, ctx["workspace_dir"], allowed_exts=tuple(_SAVE_FORMATS),
                                                 create_parents=True)
    if os.path.normcase(abs_out) == os.path.normcase(abs_in):
        raise HandlerError("output kaynak görüntüyle aynı olamaz.")
    src = bpy.data.images.load(abs_in, check_existing=True)
    a = _pixels(src)
    before = _seam_ratio(a)
    b = _seamless_array(a, blend)
    _save_pixels(b, abs_out, src)
    return out_rel, {"source": rel, "output": out_rel, "size": [int(src.size[0]), int(src.size[1])], "blend": blend,
                     "seam_ratio_before": round(before, 3), "seam_ratio_after": round(_seam_ratio(b), 3)}


def _luminance_range(img):
    """5th / 95th percentile of the image's linear luminance (on a small copy)."""
    import numpy as np
    small = img.copy()
    try:
        w, h = int(small.size[0]), int(small.size[1])
        if w * h > 256 * 256:
            k = math.sqrt(256 * 256 / float(w * h))
            small.scale(max(1, int(w * k)), max(1, int(h * k)))
        a = _pixels(small)[:, :, :3]
    finally:
        bpy.data.images.remove(small)
    if not img.is_float and img.colorspace_settings.name == "sRGB":
        a = np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)
    lum = a[:, :, 0] * 0.2126 + a[:, :, 1] * 0.7152 + a[:, :, 2] * 0.0722
    lo, hi = float(np.percentile(lum, 5)), float(np.percentile(lum, 95))
    return lo, max(hi, lo + 1e-3)


def cmd_make_seamless(params, ctx):
    out_rel, info = make_seamless_file(params["image"], ctx, params.get("blend", 0.25), params.get("output"))
    info["note"] = ("Dikişsiz kopya yazıldı; blender_pbr_material maps içinde '%s' kullanın (veya pbr_material "
                    "seamless=true her haritayı otomatik dönüştürür)." % out_rel)
    return info


# --------------------------------------------------------------------------
# pbr_material
# --------------------------------------------------------------------------

def cmd_pbr_material(params, ctx):
    maps = params.get("maps") or {}
    if not maps:
        raise HandlerError("'maps' en az bir görüntü içermeli (örn. {'base_color': 'textures/parke.png'}).")
    # Validate every file and object before changing anything.
    for key, rel in maps.items():
        path_jail.resolve_in_jail(rel, ctx["workspace_dir"], allowed_exts=IMAGE_EXTS, must_exist=True)
    objs = [H._get_object(n) for n in params.get("objects") or []]
    derive = params.get("derive") or {}
    if derive and "base_color" not in maps:
        raise HandlerError("derive, base_color haritasından türetir; maps.base_color verin.")
    H._push_undo("pbr_material")

    seamless_info = {}
    if params.get("seamless"):
        maps = dict(maps)
        for key in list(maps):
            maps[key], info = make_seamless_file(maps[key], ctx, params.get("seamless_blend", 0.25))
            seamless_info[key] = {"file": maps[key], "seam_ratio_before": info["seam_ratio_before"],
                                  "seam_ratio_after": info["seam_ratio_after"]}

    projection = params.get("projection", "UV")
    tile = _tile_xy(params.get("tile_size_m"))
    mat = bpy.data.materials.get(params["material"]) or bpy.data.materials.new(params["material"])
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (500, 300)
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (150, 300)
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    if "roughness" in params:
        H._set_bsdf_input(bsdf, ("Roughness",), float(params["roughness"]))
    if "metallic" in params:
        H._set_bsdf_input(bsdf, ("Metallic",), float(params["metallic"]))

    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1300, 300)
    mapping = nt.nodes.new("ShaderNodeMapping")
    mapping.location = (-1100, 300)
    nt.links.new(tc.outputs["Object" if projection == "BOX" else "UV"], mapping.inputs["Vector"])
    if tile:
        mapping.inputs["Scale"].default_value = (1.0 / max(tile[0], 1e-6), 1.0 / max(tile[1], 1e-6),
                                                 1.0 / max(tile[0], 1e-6))

    # anti_tile: every map is sampled a second time at an offset and the two samples are mixed by a
    # large-scale noise mask, so the repeat pattern breaks up. A pure offset (no rotation) keeps
    # tangent-space normal maps valid.
    anti = params.get("anti_tile", False)
    anti = (1.0 if anti is True else float(anti or 0.0))
    vec_b = mask = None
    if anti > 0:
        shift = nt.nodes.new("ShaderNodeVectorMath")
        shift.name = "AntiTile_Offset"
        shift.operation = "ADD"
        shift.location = (-950, 650)
        nt.links.new(mapping.outputs["Vector"], shift.inputs[0])
        shift.inputs[1].default_value = (0.37, 0.61, 0.23)
        vec_b = shift.outputs["Vector"]
        noise = nt.nodes.new("ShaderNodeTexNoise")
        noise.name = "AntiTile_Noise"
        noise.location = (-950, 900)
        nt.links.new(mapping.outputs["Vector"], noise.inputs["Vector"])
        noise.inputs["Scale"].default_value = 0.6
        noise.inputs["Detail"].default_value = 2.0
        rng = nt.nodes.new("ShaderNodeMapRange")
        rng.name = "AntiTile_Mask"
        rng.location = (-750, 900)
        nt.links.new(noise.outputs["Fac"], rng.inputs["Value"])
        rng.inputs["From Min"].default_value = 0.42
        rng.inputs["From Max"].default_value = 0.58
        rng.inputs["To Max"].default_value = max(0.0, min(1.0, anti))
        rng.clamp = True
        mask = rng.outputs["Result"]

    images, nodes, outs = {}, {}, {}
    order = ["base_color", "ao", "roughness", "metallic", "normal", "height", "alpha", "emission"]
    for i, key in enumerate(k for k in order if k in maps):
        img, rel = load_image(maps[key], ctx, non_color=key not in _COLOR_MAPS)
        samples = []
        for vec in ([mapping.outputs["Vector"]] + ([vec_b] if vec_b is not None else [])):
            tex = nt.nodes.new("ShaderNodeTexImage")
            tex.name = tex.label = "Map_" + key + ("_B" if samples else "")
            tex.image = img
            tex.location = (-800 + 120 * len(samples), 520 - 260 * i - 40 * len(samples))
            if projection == "BOX":
                tex.projection = "BOX"
                tex.projection_blend = float(params.get("box_blend", 0.2))
            nt.links.new(vec, tex.inputs["Vector"])
            samples.append(tex)
        images[key] = _image_info(img, rel)
        nodes[key] = samples[0]
        outs[key] = samples[0].outputs["Color"]
        if len(samples) > 1:
            mix = nt.nodes.new("ShaderNodeMix")
            mix.name = "AntiTile_" + key
            mix.data_type = "RGBA"
            mix.location = (-520, 520 - 260 * i)
            nt.links.new(mask, _sock(mix.inputs, "Factor_Float", "Factor"))
            nt.links.new(samples[0].outputs["Color"], _sock(mix.inputs, "A_Color"))
            nt.links.new(samples[1].outputs["Color"], _sock(mix.inputs, "B_Color"))
            outs[key] = _sock(mix.outputs, "Result_Color")

    # derive: roughness and bump from the base colour's luminance, normalised to the image's own range
    # (generated images usually come as a single colour image).
    derived = {}
    if derive and "base_color" in nodes:
        lo, hi = _luminance_range(nodes["base_color"].image)
        bw = nt.nodes.new("ShaderNodeRGBToBW")
        bw.name = "Derive_Luminance"
        bw.location = (-520, -650)
        nt.links.new(outs["base_color"], bw.inputs["Color"])
        norm = nt.nodes.new("ShaderNodeMapRange")
        norm.name = "Derive_Normalize"
        norm.location = (-350, -650)
        nt.links.new(bw.outputs["Val"], norm.inputs["Value"])
        norm.inputs["From Min"].default_value = lo
        norm.inputs["From Max"].default_value = hi
        norm.clamp = True
        derived["luminance_range"] = [round(lo, 4), round(hi, 4)]
        rough = derive.get("roughness")
        if rough is not None and "roughness" not in nodes:
            rmin, rmax = (0.35, 0.75) if rough is True else (float(rough[0]), float(rough[1]))
            rr = nt.nodes.new("ShaderNodeMapRange")
            rr.name = "Derive_Roughness"
            rr.location = (-150, -650)
            nt.links.new(norm.outputs["Result"], rr.inputs["Value"])
            rr.inputs["To Min"].default_value = rmax   # darker (grooves, grout) = rougher
            rr.inputs["To Max"].default_value = rmin
            outs["roughness"] = rr.outputs["Result"]
            derived["roughness"] = [rmin, rmax]
        bump_s = derive.get("bump")
        if bump_s is not None and not ({"normal", "height"} & set(nodes)):
            outs["height"] = norm.outputs["Result"]
            params = dict(params, height_strength=(0.3 if bump_s is True else float(bump_s)))
            derived["bump"] = params["height_strength"]

    color_out = outs.get("base_color")
    if "ao" in nodes:
        mix = nt.nodes.new("ShaderNodeMix")
        mix.name = "AO_Multiply"
        mix.location = (-400, 520)
        mix.data_type = "RGBA"
        mix.blend_type = "MULTIPLY"
        _sock(mix.inputs, "Factor_Float", "Factor").default_value = float(params.get("ao_strength", 1.0))
        if color_out is not None:
            nt.links.new(color_out, _sock(mix.inputs, "A_Color"))
        else:
            _sock(mix.inputs, "A_Color").default_value = (0.8, 0.8, 0.8, 1.0)
        nt.links.new(outs["ao"], _sock(mix.inputs, "B_Color"))
        color_out = _sock(mix.outputs, "Result_Color")
    if color_out is not None:
        nt.links.new(color_out, bsdf.inputs["Base Color"])
    if "roughness" in outs:
        nt.links.new(outs["roughness"], bsdf.inputs["Roughness"])
    if "metallic" in outs:
        nt.links.new(outs["metallic"], bsdf.inputs["Metallic"])
    if "alpha" in outs:
        nt.links.new(outs["alpha"], bsdf.inputs["Alpha"])
    if "emission" in outs:
        nt.links.new(outs["emission"], P._i(bsdf, "Emission Color", "Emission"))
        P._i(bsdf, "Emission Strength").default_value = float(params.get("emission_strength", 1.0))

    normal_out = None
    if "normal" in outs:
        nm = nt.nodes.new("ShaderNodeNormalMap")
        nm.location = (-400, -300)
        nm.inputs["Strength"].default_value = float(params.get("normal_strength", 1.0))
        nt.links.new(outs["normal"], nm.inputs["Color"])
        normal_out = nm.outputs["Normal"]
    if "height" in outs:
        bump = nt.nodes.new("ShaderNodeBump")
        bump.location = (-150, -400)
        bump.inputs["Strength"].default_value = float(params.get("height_strength", 0.3))
        if "Distance" in bump.inputs:
            bump.inputs["Distance"].default_value = 0.01
        nt.links.new(outs["height"], bump.inputs["Height"])
        if normal_out is not None:
            nt.links.new(normal_out, bump.inputs["Normal"])
        normal_out = bump.outputs["Normal"]
    if normal_out is not None:
        nt.links.new(normal_out, bsdf.inputs["Normal"])

    assigned = _assign(mat, [o.name for o in objs], params.get("assign_mode", "replace_all"))
    res = {"material": mat.name, "projection": projection, "maps": images, "assigned_to": assigned,
           "tile_size_m": list(tile) if tile else None}
    if seamless_info:
        res["seamless"] = seamless_info
    if anti > 0:
        res["anti_tile"] = anti
    if derive:
        res["derived"] = derived
    warnings = []
    if projection == "BOX":
        scaled = [o.name for o in objs if max(abs(s - 1.0) for s in o.scale) > 1e-3]
        if scaled:
            warnings.append("BOX projeksiyonu nesne koordinatı kullanır; ölçeği uygulanmamış nesnelerde doku esner: %s "
                            "(object_operation apply_transforms)." % ", ".join(scaled[:8]))
    else:
        no_uv = [o.name for o in objs if o.type == "MESH" and not o.data.uv_layers]
        if no_uv:
            warnings.append("UV haritası yok: %s. blender_uv_unwrap method='world_box' çalıştırın veya "
                            "projection='BOX' kullanın." % ", ".join(no_uv[:8]))
        if tile:
            res["note"] = ("UV projeksiyonunda tile_size_m, UV birimini metre kabul eder: nesnelerde "
                           "blender_uv_unwrap method='world_box' (varsayılan 1 UV birimi = 1 m) kullanın.")
    if warnings:
        res["warning"] = " ".join(warnings)
    return res


# --------------------------------------------------------------------------
# image_plane
# --------------------------------------------------------------------------

def _ring_mesh(name, ow, oh, iw, ih, y0, y1, bevel=0.0):
    """A closed rectangular ring in the XZ plane, centred on the origin: outer ow x oh, hole iw x ih,
    spanning y0..y1. One watertight mesh (no coincident vertices)."""
    bm = bmesh.new()
    try:
        outer = [(-ow / 2, -oh / 2), (ow / 2, -oh / 2), (ow / 2, oh / 2), (-ow / 2, oh / 2)]
        inner = [(-iw / 2, -ih / 2), (iw / 2, -ih / 2), (iw / 2, ih / 2), (-iw / 2, ih / 2)]
        of = [bm.verts.new((x, y0, z)) for x, z in outer]
        inf = [bm.verts.new((x, y0, z)) for x, z in inner]
        ob = [bm.verts.new((x, y1, z)) for x, z in outer]
        inb = [bm.verts.new((x, y1, z)) for x, z in inner]
        for i in range(4):
            j = (i + 1) % 4
            bm.faces.new((of[i], of[j], inf[j], inf[i]))      # front ring
            bm.faces.new((ob[i], inb[i], inb[j], ob[j]))      # back ring
            bm.faces.new((of[i], ob[i], ob[j], of[j]))        # outer side
            bm.faces.new((inf[i], inf[j], inb[j], inb[i]))    # inner side
        bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
        if bevel > 0:
            bmesh.ops.bevel(bm, geom=list(bm.edges), offset=bevel, segments=2, profile=0.5,
                            affect="EDGES", clamp_overlap=True)
        me = bpy.data.meshes.new(name)
        bm.to_mesh(me)
        me.update()
        return me
    finally:
        bm.free()


def _frame_mesh(w, h, fw, depth):
    """Picture frame around a w x h picture; the picture's front is at y=0 and the frame sticks out
    towards -Y by 'depth'."""
    return _ring_mesh("Frame", w + 2 * fw, h + 2 * fw, w, h, 0.002 - depth, 0.002, min(fw, depth) * 0.08)


def cmd_image_plane(params, ctx):
    img_rel = params["image"]
    path_jail.resolve_in_jail(img_rel, ctx["workspace_dir"], allowed_exts=IMAGE_EXTS, must_exist=True)
    parent = H._get_object(params["parent"]) if params.get("parent") else None
    H._push_undo("image_plane")
    img, rel = load_image(img_rel, ctx, non_color=False)
    iw, ih = int(img.size[0]), int(img.size[1])
    if iw <= 0 or ih <= 0:
        raise HandlerError("Görüntü okunamadı veya boyutu 0: '%s'." % rel)
    aspect = iw / float(ih)
    if "height" in params:
        h = float(params["height"])
        w = h * aspect
    elif "width" in params:
        w = float(params["width"])
        h = w / aspect
    else:
        h = 1.0
        w = aspect

    stem = os.path.splitext(os.path.basename(rel))[0]
    name = params.get("name") or ("Image_" + stem)
    me = bpy.data.meshes.new(name)
    hw, hh = w * 0.5, h * 0.5
    me.from_pydata([(-hw, 0.0, -hh), (hw, 0.0, -hh), (hw, 0.0, hh), (-hw, 0.0, hh)], [], [(0, 1, 2, 3)])
    uv = me.uv_layers.new(name="UVMap")
    for loop, co in zip(me.polygons[0].loop_indices, ((0, 0), (1, 0), (1, 1), (0, 1))):
        uv.data[loop].uv = co
    me.update()
    obj = bpy.data.objects.new(name, me)
    col = H._ensure_collection(params.get("collection"))
    col.objects.link(obj)

    mode = params.get("mode", "surface")
    mat = bpy.data.materials.new(params.get("material") or ("MCP_Img_" + stem))
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None) or nt.nodes.new("ShaderNodeBsdfPrincipled")
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = img
    tex.location = (-450, 300)
    tex.extension = "CLIP"
    if mode == "emissive":
        nt.links.new(tex.outputs["Color"], P._i(bsdf, "Emission Color", "Emission"))
        P._i(bsdf, "Emission Strength").default_value = float(params.get("strength", 1.0))
        H._set_bsdf_input(bsdf, ("Base Color",), (0.0, 0.0, 0.0, 1.0))
        H._set_bsdf_input(bsdf, ("Roughness",), 0.3)
    else:
        nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
        H._set_bsdf_input(bsdf, ("Roughness",), float(params.get("roughness", 0.45)))
    if params.get("use_alpha"):
        nt.links.new(tex.outputs["Alpha"], bsdf.inputs["Alpha"])
    me.materials.append(mat)

    thickness = float(params.get("thickness", 0.0))
    if thickness > 0:
        mod = obj.modifiers.new("Thickness", "SOLIDIFY")
        mod.thickness = thickness
        mod.offset = 1.0  # grow backwards (+Y): the picture surface stays at the front

    frame_obj = None
    frame = params.get("frame")
    if frame:
        fw = float(frame.get("width", 0.04))
        depth = float(frame.get("depth", 0.03)) + thickness
        fme = _frame_mesh(w, h, fw, depth)
        frame_obj = bpy.data.objects.new(name + "_Frame", fme)
        col.objects.link(frame_obj)
        for p in fme.polygons:
            p.use_smooth = False
        frame_obj.parent = obj
        frame_obj.matrix_parent_inverse = mathutils.Matrix.Identity(4)
        fparams = {"preset": frame.get("preset", "wood"), "objects": [frame_obj.name],
                   "name": frame.get("material") or (name + "_FrameMat")}
        if "color" in frame:
            fparams["color"] = frame["color"]
        P.cmd_material_preset(fparams, ctx)
        X._box_project([frame_obj], 0.2)

    if "location" in params:
        obj.location = H._vec3(params["location"])
    if "rotation" in params:
        obj.rotation_euler = H._deg_to_rad_vec(params["rotation"])
    if parent is not None:
        H._parent_keep_world(obj, parent)
    H._select_only([obj], active=obj)
    bpy.context.view_layer.update()
    mn, mx = P._aabb(obj)
    res = {"name": obj.name, "size_m": [round(w, 4), round(h, 4)], "image": _image_info(img, rel),
           "material": mat.name, "mode": mode, "bbox_min": H._round_vec(mn, 4), "bbox_max": H._round_vec(mx, 4),
           "note": "Düzlem dik durur ve -Y yönüne bakar. Duvara asmak için: blender_place_on_wall "
                   "object='%s' wall=<north|south|east|west> center_height=1.5 offset=<m>." % obj.name}
    if frame_obj is not None:
        res["frame"] = frame_obj.name
    return res


# --------------------------------------------------------------------------
# create_room
# --------------------------------------------------------------------------

_WALLS = {
    # wall: (axis along the wall, sign of the outward normal axis, outward axis)
    "north": (0, 1, 1), "south": (0, -1, 1), "east": (1, 1, 0), "west": (1, -1, 0),
}


def _box_mesh(name, mn, mx):
    me = bpy.data.meshes.new(name)
    bm = bmesh.new()
    try:
        bmesh.ops.create_cube(bm, size=1.0)
        for v in bm.verts:
            v.co = Vector((mn[0] + (v.co.x + 0.5) * (mx[0] - mn[0]), mn[1] + (v.co.y + 0.5) * (mx[1] - mn[1]),
                           mn[2] + (v.co.z + 0.5) * (mx[2] - mn[2])))
        bm.to_mesh(me)
    finally:
        bm.free()
    me.update()
    return me


def _child_of(obj, root, col):
    col.objects.link(obj)
    obj.parent = root
    obj.matrix_parent_inverse = mathutils.Matrix.Identity(4)
    return obj


# Rotation about Z that turns an object's front (-Y, the MCP convention) to face INTO the room from a wall.
_WALL_YAW = {"north": 0.0, "south": 180.0, "east": -90.0, "west": 90.0}


def _boxes_mesh(name, boxes):
    """Several separate boxes in one mesh (no shared vertices)."""
    me = bpy.data.meshes.new(name)
    bm = bmesh.new()
    try:
        for mn, mx in boxes:
            res = bmesh.ops.create_cube(bm, size=1.0)
            for v in res["verts"]:
                v.co = Vector((mn[0] + (v.co.x + 0.5) * (mx[0] - mn[0]), mn[1] + (v.co.y + 0.5) * (mx[1] - mn[1]),
                               mn[2] + (v.co.z + 0.5) * (mx[2] - mn[2])))
        bm.to_mesh(me)
    finally:
        bm.free()
    me.update()
    return me


def _glass_material():
    """Window glass that does not block light: mostly transparent, reflective at grazing angles.
    Transparent BSDF lets shadow rays (sun, sky) through in Cycles and EEVEE."""
    mat = bpy.data.materials.get("MCP_WindowGlass")
    if mat is not None:
        return mat
    mat = bpy.data.materials.new("MCP_WindowGlass")
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (400, 0)
    tr = nt.nodes.new("ShaderNodeBsdfTransparent")
    tr.location = (0, 100)
    tr.inputs["Color"].default_value = (0.96, 0.99, 0.98, 1.0)
    gl = nt.nodes.new("ShaderNodeBsdfPrincipled")
    gl.location = (0, -150)
    H._set_bsdf_input(gl, ("Base Color",), (0.9, 0.95, 0.95, 1.0))
    H._set_bsdf_input(gl, ("Roughness",), 0.03)
    lw = nt.nodes.new("ShaderNodeLayerWeight")
    lw.location = (0, 300)
    lw.inputs["Blend"].default_value = 0.15
    mix = nt.nodes.new("ShaderNodeMixShader")
    mix.location = (200, 0)
    nt.links.new(lw.outputs["Fresnel"], mix.inputs[0])
    nt.links.new(tr.outputs[0], mix.inputs[1])
    nt.links.new(gl.outputs[0], mix.inputs[2])
    nt.links.new(mix.outputs[0], out.inputs["Surface"])
    if hasattr(mat, "use_transparent_shadow"):
        mat.use_transparent_shadow = True
    mat.diffuse_color = (0.8, 0.9, 0.95, 0.3)
    return mat


def _fit_opening(name, kind, w, h, t, center, yaw_deg, root, col):
    """Window: frame ring + glass + inner sill. Door: U-shaped casing (jamb lining) + closed leaf + handles.
    Built in the opening's frame (x along the wall, +y outwards, z up, origin = opening centre, mid-wall)
    and parented to the room root. Returns {role: object}."""
    parts = {}
    fw = min(0.06, w * 0.15, h * 0.15)
    if kind == "window":
        fd = min(0.08, t * 0.8)
        parts["frame"] = _ring_mesh(name + "_Frame", w, h, w - 2 * fw, h - 2 * fw, -fd / 2, fd / 2, bevel=0.004)
        gw, gh = w / 2 - fw, h / 2 - fw
        g = bpy.data.meshes.new(name + "_Glass")
        g.from_pydata([(-gw, 0.0, -gh), (gw, 0.0, -gh), (gw, 0.0, gh), (-gw, 0.0, gh)], [], [(0, 1, 2, 3)])
        g.update()
        parts["glass"] = g
        parts["sill"] = _boxes_mesh(name + "_Sill", [((-w / 2 - 0.05, -t / 2 - 0.04, -h / 2 - 0.03),
                                                      (w / 2 + 0.05, -fd / 2, -h / 2))])
    else:
        depth = t + 0.02
        zb, zt = -h / 2, h / 2
        bm = bmesh.new()
        try:
            P._extrude_outline(bm, [(-w / 2, zb), (-w / 2 + fw, zb), (-w / 2 + fw, zt - fw), (w / 2 - fw, zt - fw),
                                    (w / 2 - fw, zb), (w / 2, zb), (w / 2, zt), (-w / 2, zt)],
                               depth, lambda u, v, d: (u, -depth / 2 + d, v))
            bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
            me = bpy.data.meshes.new(name + "_Casing")
            bm.to_mesh(me)
            me.update()
        finally:
            bm.free()
        parts["casing"] = me
        parts["leaf"] = _boxes_mesh(name + "_Leaf", [((-w / 2 + fw + 0.003, -0.02, zb + 0.008),
                                                      (w / 2 - fw - 0.003, 0.02, zt - fw - 0.003))])
        hx, hz = w / 2 - fw - 0.07, zb + min(1.0, h * 0.48)
        boxes = []
        for s in (-1.0, 1.0):  # one lever on each side of the leaf
            boxes.append(((hx - 0.012, min(s * 0.02, s * 0.052), hz - 0.012), (hx + 0.012, max(s * 0.02, s * 0.052), hz + 0.012)))
            boxes.append(((hx - 0.115, min(s * 0.045, s * 0.065), hz - 0.009), (hx + 0.008, max(s * 0.045, s * 0.065), hz + 0.009)))
        parts["handle"] = _boxes_mesh(name + "_Handle", boxes)

    out = {}
    for role, me in parts.items():
        o = _child_of(bpy.data.objects.new("%s_%s" % (name, role.capitalize()), me), root, col)
        o.location = center
        o.rotation_euler = (0.0, 0.0, math.radians(yaw_deg))
        out[role] = o
    return out


def _resolve_room(name):
    if name:
        return room_interior(name)
    rooms = scene_rooms(bpy.context.scene)
    if len(rooms) != 1:
        raise HandlerError("'room' (oda adı) verin%s." % (": " + ", ".join(r.name for r in rooms) if rooms else
                                                          " (sahnede blender_create_room ile kurulmuş oda yok)"))
    return room_interior(rooms[0])


def _local_aabb(obj, inv):
    """Bounding box of an object's hierarchy in another frame (inv = that frame's inverse world matrix)."""
    pts = []
    for o in [obj] + list(obj.children_recursive):
        if o.type in P.GEOM_TYPES and o.bound_box:
            mw = inv @ o.matrix_world
            pts.extend(mw @ Vector(c) for c in o.bound_box)
    if not pts:
        p = inv @ obj.matrix_world.to_translation()
        return p.copy(), p.copy()
    return (Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts))),
            Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts))))


def cmd_place_on_wall(params, ctx):
    obj = H._get_object(params["object"])
    wall = params["wall"]
    if wall not in _WALLS:
        raise HandlerError("wall: north/south/east/west olmalı.")
    if obj.parent is not None:
        raise HandlerError("'%s' bir ebeveyne bağlı ('%s'); kök nesneyi yerleştirin veya blender_modify_object "
                           "parent='' ile ayırın." % (obj.name, obj.parent.name))
    _mn, _mx, root = _resolve_room(params.get("room"))
    if root is not None:
        M = root.matrix_world.normalized()
        v = list(root[ROOM_PROP])
        lmn, lmx = Vector(v[:3]), Vector(v[3:])
    else:
        M = mathutils.Matrix.Identity(4)
        lmn, lmx = _mn, _mx
    inv = M.inverted_safe()
    along, sgn, ax = _WALLS[wall]
    H._push_undo("place_on_wall")

    if not params.get("keep_rotation"):
        yaw = math.radians(_WALL_YAW[wall] + float(params.get("yaw_offset", 0.0))) + M.to_euler().z
        if obj.rotation_mode in ("QUATERNION", "AXIS_ANGLE"):
            obj.rotation_mode = "XYZ"
        r = obj.rotation_euler
        obj.rotation_euler = (r.x, r.y, yaw)
    bpy.context.view_layer.update()

    bmn, bmx = _local_aabb(obj, inv)
    gap = float(params.get("gap", 0.005))
    inner = lmx[ax] if sgn > 0 else lmn[ax]
    d = Vector((0.0, 0.0, 0.0))
    d[ax] = (inner - gap - bmx[ax]) if sgn > 0 else (inner + gap - bmn[ax])
    if "offset" in params:
        d[along] = float(params["offset"]) - (bmn[along] + bmx[along]) * 0.5
    if "bottom_height" in params:
        d.z = lmn.z + float(params["bottom_height"]) - bmn.z
    elif "center_height" in params:
        d.z = lmn.z + float(params["center_height"]) - (bmn.z + bmx.z) * 0.5
    obj.location = obj.location + M.to_3x3() @ d
    bpy.context.view_layer.update()

    bmn, bmx = _local_aabb(obj, inv)
    warnings = []
    if bmn[along] < lmn[along] - 1e-3 or bmx[along] > lmx[along] + 1e-3:
        warnings.append("Nesne duvar boyunu aşıyor; offset'i değiştirin.")
    if bmn.z < lmn.z - 1e-3:
        warnings.append("Nesne zeminin altına iniyor (bottom_height/center_height).")
    if bmx.z > lmx.z + 1e-3:
        warnings.append("Nesne tavanı aşıyor.")
    thin = (bmx[ax] - bmn[ax]) <= 0.15
    if root is not None:
        for m in root.children:
            if OPENING_PROP not in m:
                continue
            ml = inv @ m.matrix_world.to_translation()
            if (ml[ax] - inner) * sgn <= 0:
                continue  # an opening in another wall
            ow, oh = m[OPENING_PROP]
            if (bmn[along] < ml[along] + ow / 2 and bmx[along] > ml[along] - ow / 2
                    and bmn.z < ml.z + oh / 2 and bmx.z > ml.z - oh / 2):
                if m.get("mcp_kind") == "door":
                    warnings.append("'%s' kapı boşluğunun önünü kapatıyor." % m.name)
                elif thin:
                    warnings.append("'%s' pencere boşluğunun üstüne denk geliyor." % m.name)
    wmn, wmx = P._aabb(obj)
    res = {"name": obj.name, "wall": wall, "room": root.name if root is not None else None,
           "location": H._round_vec(obj.matrix_world.to_translation(), 4),
           "rotation": [round(math.degrees(a), 3) for a in obj.matrix_world.to_euler()],
           "bbox_min": H._round_vec(wmn, 4), "bbox_max": H._round_vec(wmx, 4), "gap": gap}
    if warnings:
        res["warning"] = " ".join(warnings)
    return res


def cmd_create_room(params, ctx):
    size = H._vec3(params.get("size"), (5.0, 4.0, 2.8))
    W, D, HH = float(size.x), float(size.y), float(size.z)
    if min(W, D, HH) <= 0.5:
        raise HandlerError("size bileşenleri 0.5 m'den büyük olmalı.")
    t = float(params.get("wall_thickness", 0.2))
    ft = float(params.get("floor_thickness", 0.1))
    name = params.get("name") or "Room"

    # ---- validate openings before touching the scene ---------------------
    openings = []
    per_wall = {}
    for i, op in enumerate(params.get("openings") or []):
        wall = op.get("wall")
        if wall not in _WALLS:
            raise HandlerError("openings[%d].wall: north/south/east/west olmalı." % i)
        kind = op.get("kind", "window")
        width = float(op.get("width", 0.9 if kind == "door" else 1.2))
        height = float(op.get("height", 2.1 if kind == "door" else 1.3))
        sill = float(op.get("sill", 0.0 if kind == "door" else 0.9))
        offset = float(op.get("offset", 0.0))
        along, _sgn, _ax = _WALLS[wall]
        half_len = (W if along == 0 else D) * 0.5
        if width <= 0 or height <= 0 or sill < 0:
            raise HandlerError("openings[%d]: width/height pozitif, sill >= 0 olmalı." % i)
        if abs(offset) + width * 0.5 > half_len - 0.05:
            raise HandlerError("openings[%d] duvar dışına taşıyor: |offset| + width/2 <= %.2f olmalı."
                               % (i, half_len - 0.05))
        if sill + height > HH - 0.02:
            raise HandlerError("openings[%d] tavana taşıyor: sill + height <= %.2f olmalı." % (i, HH - 0.02))
        lo, hi = offset - width * 0.5, offset + width * 0.5
        for j, (plo, phi, pz0, pz1) in per_wall.get(wall, []):
            if lo < phi and plo < hi and sill < pz1 and pz0 < sill + height:
                raise HandlerError("openings[%d] ile openings[%d] aynı duvarda üst üste biniyor." % (i, j))
        per_wall.setdefault(wall, []).append((i, (lo, hi, sill, sill + height)))
        openings.append({"index": i, "wall": wall, "kind": kind, "width": width, "height": height, "sill": sill,
                         "offset": offset})

    H._push_undo("create_room")
    col = H._ensure_collection(params.get("collection") or "Structure")
    root = bpy.data.objects.new(name, None)
    root.empty_display_type = "PLAIN_AXES"
    root.empty_display_size = 0.5
    col.objects.link(root)
    root.location = H._vec3(params.get("location"))
    root[ROOM_PROP] = [-W / 2, -D / 2, 0.0, W / 2, D / 2, HH]

    hw, hd = W * 0.5, D * 0.5
    parts = {}
    parts["Floor"] = _box_mesh(name + "_Floor", (-hw - t, -hd - t, -ft), (hw + t, hd + t, 0.0))
    if params.get("ceiling", True):
        parts["Ceiling"] = _box_mesh(name + "_Ceiling", (-hw - t, -hd - t, HH), (hw + t, hd + t, HH + ft))
    walls = {
        "north": ((-hw - t, hd, 0.0), (hw + t, hd + t, HH)),
        "south": ((-hw - t, -hd - t, 0.0), (hw + t, -hd, HH)),
        "east": ((hw, -hd, 0.0), (hw + t, hd, HH)),
        "west": ((-hw - t, -hd, 0.0), (-hw, hd, HH)),
    }
    for wall, (mn, mx) in walls.items():
        parts["Wall_" + wall[0].upper()] = _box_mesh("%s_Wall_%s" % (name, wall[0].upper()), mn, mx)

    objs = {}
    for key, me in parts.items():
        objs[key] = _child_of(bpy.data.objects.new("%s_%s" % (name, key), me), root, col)
    bpy.context.view_layer.update()

    # ---- openings: boolean cutters in the room's local space -------------
    op_out = []
    fit = params.get("fit_openings", True)
    fitted_by_role = {}
    for op in openings:
        along, sgn, ax = _WALLS[op["wall"]]
        wall_obj = objs["Wall_" + op["wall"][0].upper()]
        lo, hi = op["offset"] - op["width"] * 0.5, op["offset"] + op["width"] * 0.5
        z0, z1 = op["sill"], op["sill"] + op["height"]
        inner = (hd if ax == 1 else hw) * sgn
        outer = inner + t * sgn
        mn, mx = [0.0, 0.0, z0], [0.0, 0.0, z1]
        mn[along], mx[along] = lo, hi
        mn[ax], mx[ax] = min(inner, outer) - 0.05, max(inner, outer) + 0.05
        cutter = _child_of(bpy.data.objects.new("%s_Cut_%d" % (name, op["index"]), _box_mesh("Cut", mn, mx)), root, col)
        bpy.context.view_layer.update()
        P.cmd_boolean({"object": wall_obj.name, "cutters": [cutter.name], "operation": "DIFFERENCE",
                       "solver": "EXACT"}, ctx)

        # an empty marking the opening (size = opening), used by lighting_preset interior windows=[...]
        mark = bpy.data.objects.new("%s_%s_%d" % (name, op["kind"].capitalize(), op["index"] + 1), None)
        mark.empty_display_type = "CUBE"
        mark.empty_display_size = 1.0
        _child_of(mark, root, col)
        center = [0.0, 0.0, (z0 + z1) * 0.5]
        center[along] = op["offset"]
        center[ax] = (inner + outer) * 0.5
        mark.location = center
        sc = [0.0, 0.0, op["height"] * 0.5]
        sc[along] = op["width"] * 0.5
        sc[ax] = t * 0.5
        mark.scale = sc
        inward = [0.0, 0.0, 0.0]
        inward[ax] = -float(sgn)
        mark[OPENING_PROP] = [op["width"], op["height"]]
        mark[INWARD_PROP] = list(root.matrix_world.to_3x3() @ Vector(inward))
        mark["mcp_kind"] = op["kind"]
        bpy.context.view_layer.update()
        wc = mark.matrix_world.to_translation()
        half = Vector(sc)
        rot = root.matrix_world.to_3x3()
        corners = [root.matrix_world @ Vector((center[0] + sx * half.x, center[1] + sy * half.y, center[2] + sz * half.z))
                   for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)]
        bmn = Vector((min(c.x for c in corners), min(c.y for c in corners), min(c.z for c in corners)))
        bmx = Vector((max(c.x for c in corners), max(c.y for c in corners), max(c.z for c in corners)))
        entry = {"marker": mark.name, "wall": op["wall"], "kind": op["kind"], "center": H._round_vec(wc, 4),
                 "size": [op["width"], op["height"]], "bbox_min": H._round_vec(bmn, 4),
                 "bbox_max": H._round_vec(bmx, 4), "inward": H._round_vec(rot @ Vector(inward), 3)}
        if fit:
            fitted = _fit_opening(mark.name, op["kind"], op["width"], op["height"], t, center,
                                  _WALL_YAW[op["wall"]], root, col)
            for role, o in fitted.items():
                fitted_by_role.setdefault(role, []).append(o.name)
            entry["parts"] = {role: o.name for role, o in fitted.items()}
        op_out.append(entry)

    meshes = list(objs.values())
    X._box_project(meshes, world=True, tile=1.0)
    if fitted_by_role:
        frame_objs = fitted_by_role.get("frame", []) + fitted_by_role.get("sill", []) + fitted_by_role.get("casing", [])
        if frame_objs:
            H.cmd_set_material({"material": name + "_OpeningFrameMat", "base_color": params.get("frame_color", "#F3F2EE"),
                                "roughness": 0.4, "objects": frame_objs}, ctx)
        glass = _glass_material()
        for n in fitted_by_role.get("glass", []):
            bpy.data.objects[n].data.materials.append(glass)
        if fitted_by_role.get("leaf"):
            P.cmd_material_preset({"preset": "wood", "objects": fitted_by_role["leaf"], "name": name + "_DoorMat",
                                   "color": params.get("door_color", "#8A6440")}, ctx)
        if fitted_by_role.get("handle"):
            P.cmd_material_preset({"preset": "steel_brushed", "objects": fitted_by_role["handle"],
                                   "name": name + "_HandleMat"}, ctx)

    # ---- default materials (the agent usually replaces them with pbr_material) ---------
    H.cmd_set_material({"material": params.get("wall_material") or (name + "_WallMat"),
                        "base_color": params.get("wall_color", "#E6E0D4"), "roughness": 0.85,
                        "objects": [o.name for k, o in objs.items() if k.startswith("Wall_")]}, ctx)
    if "Ceiling" in objs:
        H.cmd_set_material({"material": name + "_CeilingMat", "base_color": params.get("ceiling_color", "#F2F0EA"),
                            "roughness": 0.9, "objects": [objs["Ceiling"].name]}, ctx)
    floor_params = {"preset": params.get("floor_preset", "wood"), "objects": [objs["Floor"].name],
                    "name": name + "_FloorMat"}
    if params.get("floor_color"):
        floor_params["color"] = params["floor_color"]
    P.cmd_material_preset(floor_params, ctx)
    H._push_undo("create_room")

    bpy.context.view_layer.update()
    imn, imx = room_interior(root)[:2]
    return {"room": root.name, "objects": {k.lower(): o.name for k, o in objs.items()},
            "interior_bbox_min": H._round_vec(imn, 4), "interior_bbox_max": H._round_vec(imx, 4),
            "openings": op_out, "collection": col.name,
            "note": "İç taban z=%.3f. Mobilyayı blender_arrange mode='drop' ile zemine oturtun; kamera için "
                    "blender_setup_camera inside='%s', ışık için blender_lighting_preset preset='interior' inside='%s' "
                    "windows=[pencere marker adları]." % (imn.z, root.name, root.name)}


# --------------------------------------------------------------------------
# interior helpers (camera, lighting, audit)
# --------------------------------------------------------------------------

def room_interior(obj_or_name):
    """(min, max, root_or_None) world-space interior box. Rooms made by create_room store it exactly;
    for any other object the hierarchy's bounding box is shrunk by a wall-thickness guess."""
    obj = H._get_object(obj_or_name) if isinstance(obj_or_name, str) else obj_or_name
    root = obj
    while root is not None and ROOM_PROP not in root:
        root = root.parent
    if root is not None:
        v = list(root[ROOM_PROP])
        mw = root.matrix_world
        corners = [mw @ Vector((x, y, z)) for x in (v[0], v[3]) for y in (v[1], v[4]) for z in (v[2], v[5])]
        return (Vector((min(c.x for c in corners), min(c.y for c in corners), min(c.z for c in corners))),
                Vector((max(c.x for c in corners), max(c.y for c in corners), max(c.z for c in corners))), root)
    mn, mx = P._aabb(obj)
    inset = min(0.2, (mx.x - mn.x) * 0.1, (mx.y - mn.y) * 0.1)
    return Vector((mn.x + inset, mn.y + inset, mn.z)), Vector((mx.x - inset, mx.y - inset, mx.z - inset)), None


def scene_rooms(scene):
    return [o for o in scene.objects if ROOM_PROP in o]


def setup_interior_camera(obj, cam, params):
    """Place a camera INSIDE a room: eye height, near the wall picked by orbit_azimuth, looking across."""
    mn, mx, _root = room_interior(params["inside"])
    size = mx - mn
    margin = max(0.05, min(0.3, size.x * 0.2, size.y * 0.2))
    imn = Vector((mn.x + margin, mn.y + margin, mn.z))
    imx = Vector((mx.x - margin, mx.y - margin, mx.z))
    center = (mn + mx) * 0.5
    eye = min(float(params.get("eye_height", 1.5)), size.z - 0.15)
    z = mn.z + max(eye, 0.2)

    az = math.radians(float(params.get("orbit_azimuth", 30.0)))
    d = Vector((math.sin(az), -math.cos(az), 0.0))  # azimuth 0 = from the front (-Y) side
    ts = []
    for i in range(2):
        if abs(d[i]) > 1e-9:
            ts.append(((imx[i] if d[i] > 0 else imn[i]) - center[i]) / d[i])
    tmax = min(ts) if ts else 0.0
    pos = Vector((center.x + d.x * tmax, center.y + d.y * tmax, z))

    if params.get("look_at_object"):
        tmn, tmx = P._aabb(H._get_object(params["look_at_object"]))
        target = (tmn + tmx) * 0.5
    elif params.get("look_at"):
        target = H._vec3(params["look_at"])
    else:
        target = Vector((center.x, center.y, z - 0.15))  # nearly level: verticals stay vertical
    obj.location = pos
    bpy.context.view_layer.update()
    H._look_at(obj, target)

    if "lens" not in params:
        fwd = Vector((target.x - pos.x, target.y - pos.y))
        if fwd.length < 1e-6:
            fwd = Vector((-d.x, -d.y))
        fwd.normalize()
        worst = 0.0
        for cx in (mn.x, mx.x):
            for cy in (mn.y, mx.y):
                v = Vector((cx - pos.x, cy - pos.y))
                if v.length < 1e-6:
                    continue
                ang = math.acos(max(-1.0, min(1.0, v.normalized().dot(fwd))))
                if ang < math.radians(80):
                    worst = max(worst, ang)
        half = max(worst * 1.05, math.radians(20))
        sensor = cam.sensor_width if cam.sensor_fit != "VERTICAL" else cam.sensor_height
        lens = (sensor * 0.5) / math.tan(half)
        cam.lens = max(14.0, min(35.0, lens))
    cam.clip_start = 0.05
    cam.clip_end = max(cam.clip_end, (mx - mn).length * 3.0)
    return {"mode": "interior", "room_interior_min": H._round_vec(mn, 3), "room_interior_max": H._round_vec(mx, 3)}


def _area(name, col, loc, target, energy, sx, sy, color):
    lt = bpy.data.lights.new(name, type="AREA")
    lt.shape = "RECTANGLE"
    lt.size = max(sx, 0.01)
    lt.size_y = max(sy, 0.01)
    lt.energy = energy
    lt.color = color
    o = bpy.data.objects.new(name, lt)
    col.objects.link(o)
    o.location = loc
    H._look_at(o, target)
    return o


def _opening_info(obj, room_center):
    """(center, width, height, inward, half_depth) of a window: a create_room opening marker or any mesh
    (glass, frame). half_depth = half the wall thickness, so lights can sit on the INNER face."""
    if OPENING_PROP in obj:
        w, h = obj[OPENING_PROP]
        inward = Vector(obj[INWARD_PROP]) if INWARD_PROP in obj else None
        center = obj.matrix_world.to_translation()
        sc = obj.matrix_world.to_scale()
        half_depth = min(abs(sc.x), abs(sc.y))
    else:
        mn, mx = P._aabb(obj)
        center = (mn + mx) * 0.5
        dims = mx - mn
        thin = 0 if dims.x < dims.y else 1
        w, h = (dims.y if thin == 0 else dims.x), dims.z
        half_depth = dims[thin] * 0.5
        axis_vec = Vector((1.0, 0.0, 0.0)) if thin == 0 else Vector((0.0, 1.0, 0.0))
        inward = axis_vec if (room_center - center).dot(axis_vec) > 0 else -axis_vec
    if inward is None or inward.length < 1e-6:
        inward = Vector((room_center.x - center.x, room_center.y - center.y, 0.0))
    inward = Vector((inward.x, inward.y, 0.0)).normalized()
    return center, float(w), float(h), inward, float(half_depth)


def interior_lighting(params, ctx, col, mult):
    scene = bpy.context.scene
    room_name = params.get("inside")
    if not room_name:
        rooms = scene_rooms(scene)
        if len(rooms) != 1:
            raise HandlerError("preset='interior' için 'inside' (oda adı) verin%s." %
                               (": " + ", ".join(r.name for r in rooms) if rooms else ""))
        room_name = rooms[0].name
    mn, mx, _root = room_interior(room_name)
    center = (mn + mx) * 0.5
    size = mx - mn
    windows = [H._get_object(n) for n in params.get("windows") or []]
    lamps = [H._get_object(n) for n in params.get("practicals") or []]
    made, notes = [], []
    floor_area = max(size.x * size.y, 1.0)

    ceiling_w = (3.0 if windows else 6.0) * floor_area * mult
    made.append(_area("MCP_Ceiling", col, Vector((center.x, center.y, mx.z - 0.05)),
                      Vector((center.x, center.y, mn.z)), ceiling_w, size.x * 0.6, size.y * 0.6, (1.0, 0.95, 0.9)))

    cycles = scene.render.engine == "CYCLES"
    el = math.radians(float(params.get("sun_elevation", 35.0)))
    sun_done = False
    for i, wobj in enumerate(windows):
        c, w, h, inward, half_depth = _opening_info(wobj, center)
        inner = c + inward * half_depth  # the opening on the room side of the wall
        loc = inner + inward * 0.03
        made.append(_area("MCP_Window_%d" % (i + 1), col, loc, loc + inward, 60.0 * w * h * mult, w, h,
                          (0.85, 0.92, 1.0)))
        if cycles:
            portal = _area("MCP_Portal_%d" % (i + 1), col, inner + inward * 0.01, inner + inward, 1.0, w, h, (1, 1, 1))
            if hasattr(portal.data, "cycles") and hasattr(portal.data.cycles, "is_portal"):
                portal.data.cycles.is_portal = True
                made.append(portal)
            else:
                bpy.data.objects.remove(portal, do_unlink=True)
                notes.append("Bu Blender sürümünde ışık portalı desteklenmiyor; portal eklenmedi.")
        if not sun_done:
            travel = Vector((inward.x * math.cos(el), inward.y * math.cos(el), -math.sin(el)))
            sun = bpy.data.lights.new("MCP_Sun", type="SUN")
            sun.energy = 3.0 * mult
            sun.angle = math.radians(1.0)
            sun.color = (1.0, 0.88, 0.72)
            so = bpy.data.objects.new("MCP_Sun", sun)
            col.objects.link(so)
            so.location = c - travel * 5.0
            H._look_at(so, c)
            made.append(so)
            sun_done = True

    for i, lamp in enumerate(lamps):
        lmn, lmx = P._aabb(lamp)
        pos = Vector(((lmn.x + lmx.x) * 0.5, (lmn.y + lmx.y) * 0.5, lmn.z + 0.8 * (lmx.z - lmn.z)))
        pl = bpy.data.lights.new("MCP_Practical_%d" % (i + 1), type="POINT")
        pl.energy = 25.0 * mult
        pl.color = (1.0, 0.72, 0.42)  # ~2700 K
        pl.shadow_soft_size = 0.05
        po = bpy.data.objects.new(pl.name, pl)
        col.objects.link(po)
        po.location = pos
        made.append(po)

    if windows:
        world = {"mode": "sky", "strength": 0.4, "sun_disc": False, "sun_elevation": math.degrees(el)}
    else:
        world = {"mode": "color", "color": [0.03, 0.03, 0.035], "strength": 1.0}
    return made, world, {"room": room_name, "interior_min": H._round_vec(mn, 3), "interior_max": H._round_vec(mx, 3),
                         "note": " ".join(notes) if notes else None}


def audit_interior(scene, cam, add):
    """Interior checks for scene_audit: lights outside the room the camera is in, camera inside furniture."""
    if cam is None:
        return
    cpos = cam.matrix_world.to_translation()
    for room in scene_rooms(scene):
        mn, mx, _ = room_interior(room)
        inside = all(mn[k] - 1e-3 <= cpos[k] <= mx[k] + 1e-3 for k in range(3))
        if not inside:
            continue
        outside = []
        for o in scene.objects:
            if o.type != "LIGHT" or o.hide_render or o.data.type == "SUN":
                continue
            if getattr(getattr(o.data, "cycles", None), "is_portal", False):
                continue
            p = o.matrix_world.to_translation()
            if not all(mn[k] - 0.1 <= p[k] <= mx[k] + 0.1 for k in range(3)):
                outside.append(o)
        if outside:
            add("warning", "light_outside_room",
                "Kamera '%s' odasının içinde ama bu ışıklar odanın dışında (duvarlar ışığı keser)." % room.name, outside,
                "blender_lighting_preset preset='interior' inside='%s'" % room.name)
    blockers = []
    for o in scene.objects:
        if o.type not in P.GEOM_TYPES or not o.visible_get() or o.hide_render:
            continue
        mn, mx = P._aabb(o, False)
        vol = (mx.x - mn.x) * (mx.y - mn.y) * (mx.z - mn.z)
        if 0 < vol < 30.0 and not P._is_flat(mn, mx) and all(mn[k] < cpos[k] < mx[k] for k in range(3)):
            blockers.append(o)
    if blockers:
        add("warning", "camera_inside_object", "Kamera bu nesnelerin içinde; görüntüyü kapatabilir.", blockers,
            "blender_setup_camera (orbit_azimuth ile başka köşe) veya blender_modify_object ile kamerayı taşıyın")


HANDLERS = {
    "pbr_material": cmd_pbr_material,
    "image_plane": cmd_image_plane,
    "create_room": cmd_create_room,
    "place_on_wall": cmd_place_on_wall,
    "make_seamless": cmd_make_seamless,
}
