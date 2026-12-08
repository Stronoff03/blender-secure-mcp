"""
v3.1 command handlers: interiors and image-based assets.

  pbr_material   - material from image maps (base color, roughness, metallic, normal, height, ao, alpha,
                   emission) with correct color spaces and real-world tiling (UV or box projection)
  image_plane    - an image on a correctly proportioned plane (painting, poster, screen, window view),
                   optionally framed
  create_room    - floor, thick walls with door/window openings and ceiling in one call

Also the interior helpers used by setup_camera(inside=...), lighting_preset(preset='interior') and
scene_audit (rooms built by create_room carry their interior box in a custom property).

Same rules as the other handler modules: validate inputs first, mark the undo step, confine every
file to the workspace jail, bpy/bmesh/mathutils + stdlib only.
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
    H._push_undo("pbr_material")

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

    images, nodes = {}, {}
    order = ["base_color", "ao", "roughness", "metallic", "normal", "height", "alpha", "emission"]
    for i, key in enumerate(k for k in order if k in maps):
        img, rel = load_image(maps[key], ctx, non_color=key not in _COLOR_MAPS)
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.name = tex.label = "Map_" + key
        tex.image = img
        tex.location = (-800, 520 - 260 * i)
        if projection == "BOX":
            tex.projection = "BOX"
            tex.projection_blend = float(params.get("box_blend", 0.2))
        nt.links.new(mapping.outputs["Vector"], tex.inputs["Vector"])
        images[key] = _image_info(img, rel)
        nodes[key] = tex

    color_out = nodes["base_color"].outputs["Color"] if "base_color" in nodes else None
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
        nt.links.new(nodes["ao"].outputs["Color"], _sock(mix.inputs, "B_Color"))
        color_out = _sock(mix.outputs, "Result_Color")
    if color_out is not None:
        nt.links.new(color_out, bsdf.inputs["Base Color"])
    if "roughness" in nodes:
        nt.links.new(nodes["roughness"].outputs["Color"], bsdf.inputs["Roughness"])
    if "metallic" in nodes:
        nt.links.new(nodes["metallic"].outputs["Color"], bsdf.inputs["Metallic"])
    if "alpha" in nodes:
        nt.links.new(nodes["alpha"].outputs["Color"], bsdf.inputs["Alpha"])
    if "emission" in nodes:
        nt.links.new(nodes["emission"].outputs["Color"], P._i(bsdf, "Emission Color", "Emission"))
        P._i(bsdf, "Emission Strength").default_value = float(params.get("emission_strength", 1.0))

    normal_out = None
    if "normal" in nodes:
        nm = nt.nodes.new("ShaderNodeNormalMap")
        nm.location = (-400, -300)
        nm.inputs["Strength"].default_value = float(params.get("normal_strength", 1.0))
        nt.links.new(nodes["normal"].outputs["Color"], nm.inputs["Color"])
        normal_out = nm.outputs["Normal"]
    if "height" in nodes:
        bump = nt.nodes.new("ShaderNodeBump")
        bump.location = (-150, -400)
        bump.inputs["Strength"].default_value = float(params.get("height_strength", 0.3))
        if "Distance" in bump.inputs:
            bump.inputs["Distance"].default_value = 0.01
        nt.links.new(nodes["height"].outputs["Color"], bump.inputs["Height"])
        if normal_out is not None:
            nt.links.new(normal_out, bump.inputs["Normal"])
        normal_out = bump.outputs["Normal"]
    if normal_out is not None:
        nt.links.new(normal_out, bsdf.inputs["Normal"])

    assigned = _assign(mat, [o.name for o in objs], params.get("assign_mode", "replace_all"))
    res = {"material": mat.name, "projection": projection, "maps": images, "assigned_to": assigned,
           "tile_size_m": list(tile) if tile else None}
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

def _frame_mesh(w, h, fw, depth):
    """A closed rectangular ring around a w x h picture in the XZ plane; the picture's front is at y=0
    and the frame sticks out towards -Y by 'depth'. One watertight mesh (no coincident vertices)."""
    bm = bmesh.new()
    try:
        hw, hh = w * 0.5, h * 0.5
        outer = [(-hw - fw, -hh - fw), (hw + fw, -hh - fw), (hw + fw, hh + fw), (-hw - fw, hh + fw)]
        inner = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
        y_back, y_front = 0.002, 0.002 - depth
        of = [bm.verts.new((x, y_front, z)) for x, z in outer]
        inf = [bm.verts.new((x, y_front, z)) for x, z in inner]
        ob = [bm.verts.new((x, y_back, z)) for x, z in outer]
        inb = [bm.verts.new((x, y_back, z)) for x, z in inner]
        for i in range(4):
            j = (i + 1) % 4
            bm.faces.new((of[i], of[j], inf[j], inf[i]))      # front ring
            bm.faces.new((ob[i], inb[i], inb[j], ob[j]))      # back ring
            bm.faces.new((of[i], ob[i], ob[j], of[j]))        # outer side
            bm.faces.new((inf[i], inf[j], inb[j], inb[i]))    # inner side
        bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
        bmesh.ops.bevel(bm, geom=list(bm.edges), offset=min(fw, depth) * 0.08, segments=2, profile=0.5,
                        affect="EDGES", clamp_overlap=True)
        me = bpy.data.meshes.new("Frame")
        bm.to_mesh(me)
        me.update()
        return me
    finally:
        bm.free()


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
           "note": "Düzlem dik durur ve -Y yönüne bakar. Duvara asmak için: blender_arrange mode='relative' "
                   "relation='in_front_of' target=<duvar> gap=0.005 (veya rotation ile döndürün)."}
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
        op_out.append({"marker": mark.name, "wall": op["wall"], "kind": op["kind"], "center": H._round_vec(wc, 4),
                       "size": [op["width"], op["height"]], "bbox_min": H._round_vec(bmn, 4),
                       "bbox_max": H._round_vec(bmx, 4), "inward": H._round_vec(rot @ Vector(inward), 3)})

    meshes = list(objs.values())
    X._box_project(meshes, world=True, tile=1.0)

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
}
