"""
v3 command handlers: tools that raise the QUALITY of what an AI agent produces
and cut the number of round trips it needs.

  arrange          - relation-based placement (on top of / next to / drop to surface / grid / circle ...)
  measure          - world-space bounds, gaps and overlaps between objects
  scene_audit      - automatic quality check: framing, lighting, floating/sunk objects, mesh & material problems
  material_preset  - tuned PBR + procedural materials (metals, glass, wood, marble, concrete ...)
  create_shape     - parametric shapes agents need all the time (lathe, prism, rounded box, tube, capsule, stairs)
  boolean          - one-call boolean (difference / union / intersect) with apply + cutter cleanup

Same rules as the other handler modules: validate inputs, push an undo step
before mutating, no file system access, bpy/bmesh/mathutils + stdlib only.
"""

import math

import bmesh
import bpy
import mathutils
from mathutils import Vector

from . import handlers as H
from . import handlers_ext as X

HandlerError = H.HandlerError

GEOM_TYPES = {"MESH", "CURVE", "SURFACE", "META", "FONT", "VOLUME", "POINTCLOUD", "CURVES"}


# --------------------------------------------------------------------------
# shared spatial helpers
# --------------------------------------------------------------------------

def _aabb(obj, include_children=True):
    """World-space bounding box of an object (and its whole hierarchy)."""
    objs = [obj] + (list(obj.children_recursive) if include_children else [])
    pts = []
    for o in objs:
        if o.type in GEOM_TYPES and o.bound_box:
            mw = o.matrix_world
            pts.extend(mw @ Vector(c) for c in o.bound_box)
    if not pts:
        p = obj.matrix_world.to_translation()
        return p.copy(), p.copy()
    return (Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts))),
            Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts))))


def _group_aabb(objs):
    boxes = [_aabb(o) for o in objs]
    return (Vector((min(b[0].x for b in boxes), min(b[0].y for b in boxes), min(b[0].z for b in boxes))),
            Vector((max(b[1].x for b in boxes), max(b[1].y for b in boxes), max(b[1].z for b in boxes))))


def _move(obj, delta):
    mw = obj.matrix_world.copy()
    mw.translation = mw.translation + delta
    obj.matrix_world = mw


def _top_level(objs):
    """Drop objects whose ancestor is also selected (they move with the parent)."""
    chosen = set(o.name for o in objs)
    out = []
    for o in objs:
        p = o.parent
        while p is not None and p.name not in chosen:
            p = p.parent
        if p is None:
            out.append(o)
    return out


def _is_flat(mn, mx):
    d = sorted(mx - mn)
    return d[2] > 0 and d[0] < 0.03 * d[2]


def _surface_z_on(target, x, y, deps):
    """Height of 'target' surface under world point (x, y), or None."""
    tmn, tmx = _aabb(target, False)
    ev = target.evaluated_get(deps)
    try:
        inv = ev.matrix_world.inverted_safe()
        origin = inv @ Vector((x, y, tmx.z + 1.0))
        direction = (inv.to_3x3() @ Vector((0.0, 0.0, -1.0))).normalized()
        ok, loc, _nor, _idx = ev.ray_cast(origin, direction)
        if ok:
            return (ev.matrix_world @ loc).z
    except RuntimeError:
        pass
    if tmn.x <= x <= tmx.x and tmn.y <= y <= tmx.y:
        return tmx.z
    return None


def _surface_below(scene, deps, obj, x, y, z, ignore=()):
    """First surface of ANOTHER object straight below (x, y, z). Returns (height, object) or (None, None).
    Hits on the object's own hierarchy (and on 'ignore' names) are skipped, so the ray may start inside the object."""
    # Cast against every OTHER object separately: a scene-wide ray that restarts below the object's own
    # bottom face skipped a surface lying exactly in that plane, so objects resting perfectly on the floor
    # were reported as floating (the hit was the floor's underside).
    own = {obj.name} | {c.name for c in obj.children_recursive} | set(ignore)
    best_z, best_obj = None, None
    for o in scene.objects:
        if o.name in own or o.type not in GEOM_TYPES or not o.visible_get():
            continue
        mn, mx = _aabb(o, False)
        if not (mn.x - 1e-6 <= x <= mx.x + 1e-6 and mn.y - 1e-6 <= y <= mx.y + 1e-6) or mn.z > z:
            continue
        if best_z is not None and mx.z <= best_z:
            continue
        ev = o.evaluated_get(deps)
        try:
            inv = ev.matrix_world.inverted_safe()
            origin = inv @ Vector((x, y, z))
            direction = (inv.to_3x3() @ Vector((0.0, 0.0, -1.0))).normalized()
            ok, loc, _nor, _idx = ev.ray_cast(origin, direction)
        except RuntimeError:
            continue
        if ok:
            hz = (ev.matrix_world @ loc).z
            if hz <= z + 1e-6 and (best_z is None or hz > best_z):
                best_z, best_obj = hz, o
    return best_z, best_obj


def _wall_mounted(scene, obj, mn, mx, max_thickness=0.15, max_gap=0.03):
    """True when a THIN object (picture, mirror, TV, shelf, wall lamp) sits flush against the side of
    another object (a wall), so hanging above the floor is intended, not 'floating'."""
    own = {obj.name} | {c.name for c in obj.children_recursive}
    for k in (0, 1):
        if mx[k] - mn[k] > max_thickness:
            continue
        other = 1 - k
        for b in scene.objects:
            if b.name in own or b.type not in GEOM_TYPES or not b.visible_get():
                continue
            bmn, bmx = _aabb(b, False)
            if bmn.z >= mx.z or bmx.z <= mn.z or bmn[other] >= mx[other] or bmx[other] <= mn[other]:
                continue
            gap = max(bmn[k] - mx[k], mn[k] - bmx[k])
            if -max_gap <= gap <= max_gap:
                return True
    return False


def _obj_report(o):
    mn, mx = _aabb(o)
    return {"name": o.name, "location": H._round_vec(o.matrix_world.to_translation(), 4),
            "bbox_min": H._round_vec(mn, 4), "bbox_max": H._round_vec(mx, 4)}


# --------------------------------------------------------------------------
# arrange
# --------------------------------------------------------------------------

_RELATIONS = {"on_top_of": (2, 1), "below": (2, -1), "right_of": (0, 1), "left_of": (0, -1),
              "behind": (1, 1), "in_front_of": (1, -1)}


def cmd_arrange(params, ctx):
    mode = params["mode"]
    objs = _top_level([H._get_object(n) for n in params["objects"]])
    H._push_undo("arrange:" + mode)
    vl = bpy.context.view_layer
    vl.update()
    notes = []
    gap = float(params.get("gap", 0.0))

    if mode == "relative":
        if not params.get("target"):
            raise HandlerError("mode='relative' için 'target' nesnesi gerekli.")
        target = H._get_object(params["target"])
        rel = params.get("relation", "on_top_of")
        keep = params.get("align", "center") == "keep"
        extra = H._vec3(params.get("offset"))

        def delta_for(gmin, gmax, tmin, tmax):
            gc, tc = (gmin + gmax) * 0.5, (tmin + tmax) * 0.5
            d = Vector((0.0, 0.0, 0.0))
            if rel == "centered_on":
                axes = params.get("axes", "xyz")
                for i, ch in enumerate("xyz"):
                    if ch in axes:
                        d[i] = tc[i] - gc[i]
                return d
            axis, sign = _RELATIONS[rel]
            d[axis] = (tmax[axis] + gap - gmin[axis]) if sign > 0 else (tmin[axis] - gap - gmax[axis])
            if not keep:
                for i in range(3):
                    if i != axis:
                        d[i] = tc[i] - gc[i]
            return d

        if params.get("stack"):
            tmin, tmax = _aabb(target)
            for o in objs:
                gmin, gmax = _aabb(o)
                _move(o, delta_for(gmin, gmax, tmin, tmax) + extra)
                vl.update()
                tmin, tmax = _aabb(o)
        else:
            tmin, tmax = _aabb(target)
            gmin, gmax = _group_aabb(objs)
            d = delta_for(gmin, gmax, tmin, tmax) + extra
            for o in objs:
                _move(o, d)

    elif mode == "drop":
        deps = bpy.context.evaluated_depsgraph_get()
        scene = bpy.context.scene
        onto = H._get_object(params["onto"]) if params.get("onto") else None
        for o in objs:
            mn, mx = _aabb(o)
            cx, cy = (mn.x + mx.x) * 0.5, (mn.y + mx.y) * 0.5
            if onto is not None:
                surf = _surface_z_on(onto, cx, cy, deps)
                if surf is None:
                    notes.append("'%s' atlandı: (x,y) konumu '%s' yüzeyinin dışında." % (o.name, onto.name))
                    continue
            else:
                surf, _hit_obj = _surface_below(scene, deps, o, cx, cy, (mn.z + mx.z) * 0.5)
                if surf is None:
                    surf = float(params.get("ground_z", 0.0))
            _move(o, Vector((0.0, 0.0, surf + gap - mn.z)))

    elif mode == "distribute":
        axis = "xyz".index(params.get("axis", "x"))
        if "spacing" in params:
            sp = float(params["spacing"])
            prev_max = None
            for o in objs:
                mn, mx = _aabb(o)
                if prev_max is None:
                    prev_max = mx[axis]
                    continue
                d = Vector((0.0, 0.0, 0.0))
                d[axis] = prev_max + sp - mn[axis]
                _move(o, d)
                prev_max = mx[axis] + d[axis]
        else:
            centers = [(b[0] + b[1]) * 0.5 for b in (_aabb(o) for o in objs)]
            a = H._vec3(params["start"]) if "start" in params else centers[0]
            b = H._vec3(params["end"]) if "end" in params else centers[-1]
            n = len(objs)
            for i, o in enumerate(objs):
                t = i / (n - 1) if n > 1 else 0.0
                want = a.lerp(b, t)
                d = Vector((0.0, 0.0, 0.0))
                if "start" in params or "end" in params:
                    d = want - centers[i]
                else:
                    d[axis] = want[axis] - centers[i][axis]
                _move(o, d)

    elif mode == "grid":
        n = len(objs)
        cols = int(params.get("columns", math.ceil(math.sqrt(n))))
        rows = int(math.ceil(n / cols))
        boxes = [_aabb(o) for o in objs]
        max_w = max(b[1].x - b[0].x for b in boxes)
        max_d = max(b[1].y - b[0].y for b in boxes)
        sp = params.get("spacing")
        if isinstance(sp, (list, tuple)):
            sx, sy = float(sp[0]), float(sp[1])
        elif sp is not None:
            sx = sy = float(sp)
        else:
            sx, sy = max_w + max(gap, 0.25 * max_w), max_d + max(gap, 0.25 * max_d)
        gmin, gmax = _group_aabb(objs)
        origin = H._vec3(params["origin"]) if "origin" in params else (gmin + gmax) * 0.5
        for i, o in enumerate(objs):
            r, c = divmod(i, cols)
            want_x = origin.x + (c - (cols - 1) * 0.5) * sx
            want_y = origin.y - (r - (rows - 1) * 0.5) * sy
            ctr = (boxes[i][0] + boxes[i][1]) * 0.5
            _move(o, Vector((want_x - ctr.x, want_y - ctr.y, 0.0)))

    elif mode == "circle":
        n = len(objs)
        boxes = [_aabb(o) for o in objs]
        gmin, gmax = _group_aabb(objs)
        center = H._vec3(params["center"]) if "center" in params else (gmin + gmax) * 0.5
        if "radius" in params:
            radius = float(params["radius"])
        else:
            radius = max(sum(max(b[1].x - b[0].x, b[1].y - b[0].y) for b in boxes) * 1.3 / (2.0 * math.pi), 0.5)
        start = math.radians(float(params.get("start_angle", 0.0)))
        arc = math.radians(float(params.get("arc_angle", 360.0)))
        face = params.get("face", "center")
        for i, o in enumerate(objs):
            div = n if abs(arc - 2.0 * math.pi) < 1e-6 else max(n - 1, 1)
            ang = start + arc * i / div
            ctr = (boxes[i][0] + boxes[i][1]) * 0.5
            want = Vector((center.x + radius * math.cos(ang), center.y + radius * math.sin(ang), ctr.z))
            _move(o, want - ctr)
            if face in ("center", "outward") and o.rotation_mode not in ("QUATERNION", "AXIS_ANGLE"):
                # local -Y is the object's "front"
                o.rotation_euler.z = ang - math.pi / 2.0 + (math.pi if face == "outward" else 0.0)

    elif mode == "align":
        axis = "xyz".index(params.get("axis", "z"))
        to = params.get("align_to", "min")
        if params.get("target"):
            rmin, rmax = _aabb(H._get_object(params["target"]))
        else:
            rmin, rmax = _group_aabb(objs)
        ref = {"min": rmin[axis], "max": rmax[axis], "center": (rmin[axis] + rmax[axis]) * 0.5}[to]
        for o in objs:
            mn, mx = _aabb(o)
            cur = {"min": mn[axis], "max": mx[axis], "center": (mn[axis] + mx[axis]) * 0.5}[to]
            d = Vector((0.0, 0.0, 0.0))
            d[axis] = ref - cur
            _move(o, d)
    else:
        raise HandlerError("Bilinmeyen yerleştirme modu: %s" % mode)

    vl.update()
    out = {"mode": mode, "moved": [_obj_report(o) for o in objs]}
    if notes:
        out["note"] = " ".join(notes)
    return out


# --------------------------------------------------------------------------
# measure
# --------------------------------------------------------------------------

def _pair_relation(a_name, amin, amax, b_name, bmin, bmax):
    gaps = [max(amin[i] - bmax[i], bmin[i] - amax[i]) for i in range(3)]
    intersect = all(g < 0 for g in gaps)
    ac, bc = (amin + amax) * 0.5, (bmin + bmax) * 0.5
    info = {"a": a_name, "b": b_name, "center_distance": round((ac - bc).length, 4),
            "gap_xyz": [round(g, 4) for g in gaps], "boxes_intersect": intersect}
    if intersect:
        info["penetration"] = round(-max(gaps), 4)
        info["summary"] = "Sınır kutuları iç içe (en az %.3f)." % -max(gaps)
    else:
        axis = max(range(3), key=lambda i: gaps[i])
        word = [("sağında (+X)", "solunda (-X)"), ("arkasında (+Y)", "önünde (-Y)"), ("üstünde (+Z)", "altında (-Z)")][axis]
        side = word[0] if ac[axis] > bc[axis] else word[1]
        info["summary"] = "'%s', '%s' nesnesinin %s; aradaki boşluk %.3f." % (a_name, b_name, side, gaps[axis])
    return info


def cmd_measure(params, ctx):
    objs = [H._get_object(n) for n in params["objects"]]
    bpy.context.view_layer.update()
    boxes = [_aabb(o) for o in objs]
    items = []
    for o, (mn, mx) in zip(objs, boxes):
        items.append({"name": o.name, "bbox_min": H._round_vec(mn, 4), "bbox_max": H._round_vec(mx, 4),
                      "center": H._round_vec((mn + mx) * 0.5, 4), "size": H._round_vec(mx - mn, 4)})
    out = {"objects": items}
    if len(objs) > 1:
        gmin, gmax = _group_aabb(objs)
        out["group"] = {"bbox_min": H._round_vec(gmin, 4), "bbox_max": H._round_vec(gmax, 4),
                        "size": H._round_vec(gmax - gmin, 4)}
        pairs = []
        if len(objs) <= 8:
            idx = [(i, j) for i in range(len(objs)) for j in range(i + 1, len(objs))]
        else:
            idx = [(i, i + 1) for i in range(len(objs) - 1)]
        for i, j in idx:
            pairs.append(_pair_relation(objs[i].name, boxes[i][0], boxes[i][1], objs[j].name, boxes[j][0], boxes[j][1]))
        out["pairs"] = pairs
    return out


# --------------------------------------------------------------------------
# scene_audit
# --------------------------------------------------------------------------

def _names(objs, limit=8):
    names = [o if isinstance(o, str) else o.name for o in objs]
    return names[:limit] + (["... (+%d)" % (len(names) - limit)] if len(names) > limit else [])


def _mesh_problems(me):
    bm = bmesh.new()
    try:
        bm.from_mesh(me)
        if not bm.faces:
            return {}
        res = {}
        loose_v = sum(1 for v in bm.verts if not v.link_edges)
        wire_e = sum(1 for e in bm.edges if e.is_wire)
        nonman = sum(1 for e in bm.edges if len(e.link_faces) > 2)
        incons = sum(1 for e in bm.edges if len(e.link_faces) == 2 and not e.is_contiguous)
        degenerate = sum(1 for f in bm.faces if f.calc_area() < 1e-12)
        doubles = len(bmesh.ops.find_doubles(bm, verts=bm.verts, dist=1e-5)["targetmap"])
        closed = all(len(e.link_faces) == 2 for e in bm.edges)
        if loose_v or wire_e:
            res["loose"] = loose_v + wire_e
        if nonman:
            res["non_manifold_edges"] = nonman
        if incons:
            res["inconsistent_normals"] = incons
        elif closed and bm.calc_volume(signed=True) < 0:
            res["inverted_normals"] = True
        if degenerate:
            res["zero_area_faces"] = degenerate
        if doubles:
            res["duplicate_vertices"] = doubles
        return res
    finally:
        bm.free()


def _world_light_level(scene):
    world = scene.world
    if world is None:
        return 0.0
    nt = world.node_tree if getattr(world, "use_nodes", True) else None
    if nt is not None:
        out = next((n for n in nt.nodes if n.type == "OUTPUT_WORLD" and n.inputs["Surface"].is_linked), None)
        if out is None:
            return 0.0
        bg = out.inputs["Surface"].links[0].from_node
        if bg.type == "BACKGROUND":
            strength = bg.inputs["Strength"].default_value
            if bg.inputs["Color"].is_linked:
                return float(strength)
            c = bg.inputs["Color"].default_value
            return float(strength) * max(c[0], c[1], c[2])
        return 1.0
    c = world.color
    return max(c[0], c[1], c[2])


def _has_emission(objs):
    seen = set()
    for o in objs:
        for slot in o.material_slots:
            mat = slot.material
            if mat is None or mat.name in seen or mat.node_tree is None:
                continue
            seen.add(mat.name)
            for n in mat.node_tree.nodes:
                if n.type == "EMISSION":
                    return True
                if n.type == "BSDF_PRINCIPLED":
                    st = n.inputs.get("Emission Strength")
                    col = n.inputs.get("Emission Color") or n.inputs.get("Emission")
                    if st is not None and (st.is_linked or st.default_value > 0) and col is not None and \
                            (col.is_linked or max(col.default_value[:3]) > 0):
                        return True
    return False


def cmd_scene_audit(params, ctx):
    from bpy_extras.object_utils import world_to_camera_view

    scene = bpy.context.scene
    bpy.context.view_layer.update()
    deps = bpy.context.evaluated_depsgraph_get()
    names = params.get("objects")
    all_geom = [o for o in scene.objects if o.type in GEOM_TYPES and o.visible_get()]
    geom = [H._get_object(n) for n in names] if names else all_geom
    geom = [o for o in geom if o.type in GEOM_TYPES]
    helper = lambda o: any(c.name == "MCP_Lighting" for c in o.users_collection)  # noqa: E731
    max_issues = int(params.get("max_issues", 40))
    issues = []

    def add(sev, code, message, objects=None, fix=None):
        it = {"severity": sev, "code": code, "message": message}
        if objects:
            it["objects"] = _names(objects)
        if fix:
            it["fix"] = fix
        issues.append(it)

    boxes = {o.name: _aabb(o, False) for o in geom}
    flat = {o.name for o in geom if _is_flat(*boxes[o.name])}
    hero = [o for o in geom if o.name not in flat and not helper(o)
            and not any(c.name.startswith("Scatter_") for c in o.users_collection)] or \
           [o for o in geom if not helper(o)]

    # ---- camera / framing --------------------------------------------------
    cam = scene.camera
    framing = None
    if cam is None:
        add("error", "no_camera", "Sahnede aktif kamera yok; render alınamaz.",
            fix="blender_setup_camera (orbit_azimuth/orbit_elevation veya frame_objects ile)")
    elif hero:
        in_frame, outside, partial = [], [], []
        umin, umax = [1e9, 1e9], [-1e9, -1e9]
        for o in hero:
            mn, mx = boxes[o.name]
            corners = [Vector((x, y, z)) for x in (mn.x, mx.x) for y in (mn.y, mx.y) for z in (mn.z, mx.z)]
            pts = [world_to_camera_view(scene, cam, c) for c in corners]
            front = [p for p in pts if p.z > 0]
            if not front:
                outside.append(o)
                continue
            x0, x1 = min(p.x for p in front), max(p.x for p in front)
            y0, y1 = min(p.y for p in front), max(p.y for p in front)
            if x1 < 0 or x0 > 1 or y1 < 0 or y0 > 1:
                outside.append(o)
                continue
            in_frame.append(o)
            if x0 < -0.02 or x1 > 1.02 or y0 < -0.02 or y1 > 1.02 or len(front) < 8:
                partial.append(o)
            umin = [min(umin[0], max(x0, 0.0)), min(umin[1], max(y0, 0.0))]
            umax = [max(umax[0], min(x1, 1.0)), max(umax[1], min(y1, 1.0))]
        if not in_frame:
            add("error", "nothing_in_frame", "Kamera hiçbir ana nesneyi görmüyor; render boş çıkar.", outside,
                "blender_setup_camera frame_objects=[...] veya orbit_azimuth/orbit_elevation")
        else:
            fill = max(0.0, (umax[0] - umin[0])) * max(0.0, (umax[1] - umin[1]))
            framing = {"objects_in_frame": len(in_frame), "frame_fill_pct": round(100 * fill, 1)}
            if fill < 0.04:
                add("warning", "subject_too_small", "Nesneler karenin yalnızca %%%.1f'ini kaplıyor (çok küçük)." % (100 * fill),
                    in_frame, "blender_setup_camera frame_objects=[...] (distance_factor < 1 ile yaklaştırın)")
            if outside:
                add("info", "out_of_frame", "Bu nesneler kadraj dışında.", outside)
            if partial:
                add("info", "cropped", "Bu nesneler karenin kenarından taşıyor (kısmen kesik).", partial,
                    "blender_setup_camera frame_objects ile yeniden kadrajlayın (distance_factor > 1)")
        hmin, hmax = _group_aabb(hero)
        hc, hr = (hmin + hmax) * 0.5, (hmax - hmin).length * 0.5
        dist = (cam.matrix_world.to_translation() - hc).length
        if cam.data.clip_end < dist + hr * 0.5:
            add("warning", "clip_end", "Kamera clip_end (%.2f) nesnelere olan uzaklıktan (%.2f) küçük; nesneler kırpılır."
                % (cam.data.clip_end, dist), fix="blender_set_property target_type='camera' path='clip_end'")
        if cam.data.clip_start > max(dist - hr, 1e-6) and dist > hr:
            add("warning", "clip_start", "Kamera clip_start (%.3f) çok büyük; yakın yüzeyler kırpılır." % cam.data.clip_start,
                fix="blender_set_property target_type='camera' path='clip_start'")

    # ---- lighting ----------------------------------------------------------
    lights = [o for o in scene.objects if o.type == "LIGHT" and not o.hide_render]
    world_level = _world_light_level(scene)
    if not lights and world_level < 0.01 and not _has_emission(all_geom):
        add("error", "no_light", "Işık yok ve dünya arka planı siyah; render simsiyah çıkar.",
            fix="blender_lighting_preset (three_point / studio / outdoor)")
    elif not lights and world_level < 0.3 and not _has_emission(all_geom):
        add("warning", "dim_light", "Işık yok; yalnızca zayıf ortam ışığı var (dünya gücü %.2f). Render karanlık ve düz çıkar."
            % world_level, fix="blender_lighting_preset (three_point / studio / outdoor)")
    dead = [o for o in lights if o.data.energy <= 0]
    if dead:
        add("info", "zero_energy_light", "Gücü 0 olan ışıklar var.", dead)

    # ---- transforms / materials -------------------------------------------
    meshes = [o for o in geom if o.type == "MESH" and o.data is not None]
    neg = [o for o in meshes if o.scale.x * o.scale.y * o.scale.z < 0]
    if neg:
        add("warning", "negative_scale", "Negatif ölçek: normaller ters görünebilir.", neg,
            "blender_object_operation operation='apply_transforms' ardından 'recalculate_normals'")
    unscaled = [o for o in meshes if o not in neg and max(abs(s - 1.0) for s in o.scale) > 1e-3
                and (o.modifiers or any(s.material and s.material.node_tree and
                                        any(n.type.startswith("TEX_") for n in s.material.node_tree.nodes)
                                        for s in o.material_slots))]
    if unscaled:
        add("info", "unapplied_scale", "Ölçek uygulanmamış; modifier (bevel vb.) ve prosedürel dokular orantısız görünebilir.",
            unscaled, "blender_object_operation operation='apply_transforms'")
    no_mat = [o for o in meshes if not helper(o) and not any(s.material for s in o.material_slots)]
    if no_mat:
        add("warning", "no_material", "Materyali olmayan nesneler (düz gri render edilir).", no_mat,
            "blender_material_preset veya blender_set_material")
    need_uv, bad_img = [], []
    for o in meshes:
        uses_uv_image = False
        for slot in o.material_slots:
            mat = slot.material
            if mat is None or mat.node_tree is None:
                continue
            for n in mat.node_tree.nodes:
                if n.type == "TEX_IMAGE":
                    if n.image is None:
                        bad_img.append(o)
                    elif not n.inputs["Vector"].is_linked:
                        uses_uv_image = True
        if uses_uv_image and not o.data.uv_layers:
            need_uv.append(o)
    if bad_img:
        add("warning", "missing_image", "Görüntü atanmamış Image Texture node'u var (pembe/siyah render).", bad_img)
    if need_uv:
        add("warning", "no_uv", "Görüntü dokusu kullanıyor ama UV haritası yok.", need_uv, "blender_uv_unwrap")

    # ---- mesh integrity ----------------------------------------------------
    seen_data, total_faces = {}, 0
    agg = {}
    for o in meshes:
        me = o.data
        total_faces += len(me.polygons)
        if me.name in seen_data or len(me.vertices) > 150000:
            continue
        seen_data[me.name] = True
        for key in _mesh_problems(me):
            agg.setdefault(key, []).append(o)
    msgs = {
        "inconsistent_normals": ("warning", "Yüz normalleri tutarsız (bazı yüzler ters; karanlık lekeler oluşur).",
                                 "blender_object_operation operation='recalculate_normals'"),
        "inverted_normals": ("warning", "Normaller içe dönük (nesne içi dışına çıkmış gibi gölgelenir).",
                             "blender_edit_mesh operation='flip_normals' veya 'recalculate_normals'"),
        "non_manifold_edges": ("warning", "Manifold olmayan kenarlar (2'den fazla yüz paylaşıyor); boolean/bevel bozulabilir.",
                               "blender_object_operation operation='merge_by_distance'"),
        "duplicate_vertices": ("info", "Üst üste binmiş köşeler var.", "blender_object_operation operation='merge_by_distance'"),
        "zero_area_faces": ("info", "Sıfır alanlı yüzler var.", "blender_edit_mesh operation='dissolve_limited'"),
        "loose": ("info", "Hiçbir yüze bağlı olmayan köşe/kenar var.", None),
    }
    for key, objs_ in agg.items():
        sev, msg, fix = msgs[key]
        add(sev, key, msg, objs_, fix)
    heavy = [o for o in meshes if len(o.data.polygons) > 500000]
    if heavy:
        add("info", "high_poly", "Çok yüksek poligonlu nesneler (yavaş viewport/render).", heavy,
            "blender_manage_modifier DECIMATE")

    # ---- physical plausibility --------------------------------------------
    roots = [o for o in geom if o.parent is None and not helper(o)][:150]
    rbox = {o.name: _aabb(o, True) for o in roots}
    solids = [o for o in roots if not _is_flat(*rbox[o.name])]
    floating, sunk = [], []
    if len(roots) > 1:
        for o in solids:
            mn, mx = rbox[o.name]
            height = max(mx.z - mn.z, 1e-6)
            cx, cy = (mn.x + mx.x) * 0.5, (mn.y + mx.y) * 0.5
            # objects resting INSIDE this one (fruit in a bowl) are contents, not the surface below it
            contents = [r.name for r in solids if r is not o
                        and all(mn[k] <= (rbox[r.name][0][k] + rbox[r.name][1][k]) * 0.5 <= mx[k] for k in range(3))
                        and (rbox[r.name][1] - rbox[r.name][0]).length < (mx - mn).length]
            surf, below = _surface_below(scene, deps, o, cx, cy, (mn.z + mx.z) * 0.5, ignore=contents)
            if surf is None:
                continue
            gap_z = mn.z - surf
            if gap_z > max(0.01, 0.02 * height):
                if _wall_mounted(scene, o, mn, mx):
                    continue
                floating.append("%s (%.3f yukarıda, altında '%s')" % (o.name, gap_z, below.name))
            elif -gap_z > max(0.02, 0.05 * height):
                sunk.append("%s (%.3f, '%s' içine)" % (o.name, -gap_z, below.name))
    if floating:
        add("warning", "floating", "Havada duran nesneler (altındaki yüzeye değmiyor). Bilerek değilse düzeltin.", floating,
            "blender_arrange mode='drop' objects=[...]")
    if sunk:
        add("warning", "sunk", "Altındaki yüzeyin içine gömülü nesneler.", sunk, "blender_arrange mode='drop' objects=[...]")
    overlaps = []
    for i in range(len(solids)):
        amin, amax = rbox[solids[i].name]
        avol = max((amax.x - amin.x) * (amax.y - amin.y) * (amax.z - amin.z), 1e-12)
        for j in range(i + 1, len(solids)):
            bmin, bmax = rbox[solids[j].name]
            ov = 1.0
            for k in range(3):
                ov *= max(0.0, min(amax[k], bmax[k]) - max(amin[k], bmin[k]))
            if ov <= 0:
                continue
            bvol = max((bmax.x - bmin.x) * (bmax.y - bmin.y) * (bmax.z - bmin.z), 1e-12)
            ratio = ov / min(avol, bvol)
            if ratio > 0.3:
                overlaps.append((ratio, "%s <-> %s (%%%d)" % (solids[i].name, solids[j].name, round(100 * ratio))))
    if overlaps:
        overlaps.sort(reverse=True)
        add("info", "overlap", "Sınır kutuları büyük oranda iç içe olan nesneler (istenmeyen çakışma olabilir).",
            [t for _, t in overlaps[:8]], "blender_measure ile kontrol edin; blender_arrange mode='relative' ile ayırın")

    # ---- interiors ---------------------------------------------------------
    from . import handlers_interior
    handlers_interior.audit_interior(scene, cam, add)

    # ---- render settings ---------------------------------------------------
    rnd = scene.render
    if rnd.engine == "CYCLES" and hasattr(scene, "cycles"):
        if scene.cycles.samples < 32 and not getattr(scene.cycles, "use_denoising", False):
            add("info", "noisy_render", "Cycles örnek sayısı düşük (%d) ve denoise kapalı; render kumlu çıkar." % scene.cycles.samples,
                fix="blender_render_settings quality='preview' veya 'final'")
    if rnd.resolution_percentage < 100:
        add("info", "resolution_scaled", "Render çözünürlüğü %%%d ölçekli (nihai çıktı için 100 yapın)." % rnd.resolution_percentage,
            fix="blender_render_settings quality='final'")
    hidden_render = [o for o in all_geom if o.hide_render and not helper(o)]
    if hidden_render:
        add("info", "hidden_in_render", "Viewport'ta görünen ama renderda gizli nesneler.", hidden_render)

    order = {"error": 0, "warning": 1, "info": 2}
    issues.sort(key=lambda it: order[it["severity"]])
    counts = {s: sum(1 for it in issues if it["severity"] == s) for s in order}
    if counts["error"]:
        verdict = "Render almadan önce hataları düzeltin."
    elif counts["warning"]:
        verdict = "Render alınabilir, ancak uyarılar kaliteyi düşürüyor."
    else:
        verdict = "Sahne temiz görünüyor; render alınabilir."
    out = {
        "verdict": verdict, "counts": counts, "issues": issues[:max_issues],
        "stats": {"geometry_objects": len(geom), "total_faces": total_faces, "lights": len(lights),
                  "world_light_level": round(world_level, 3), "engine": rnd.engine,
                  "resolution": [rnd.resolution_x, rnd.resolution_y]},
    }
    if framing:
        out["framing"] = framing
    if len(issues) > max_issues:
        out["truncated"] = len(issues) - max_issues
    return out


# --------------------------------------------------------------------------
# material_preset
# --------------------------------------------------------------------------

_BSDF = {
    "base": ("Base Color",), "metallic": ("Metallic",), "roughness": ("Roughness",), "ior": ("IOR",),
    "transmission": ("Transmission Weight", "Transmission"), "coat": ("Coat Weight", "Clearcoat"),
    "coat_roughness": ("Coat Roughness", "Clearcoat Roughness"), "sheen": ("Sheen Weight", "Sheen"),
    "sheen_roughness": ("Sheen Roughness",), "subsurface": ("Subsurface Weight", "Subsurface"),
    "subsurface_scale": ("Subsurface Scale",), "anisotropic": ("Anisotropic",),
    "specular": ("Specular IOR Level", "Specular"), "emission": ("Emission Color", "Emission"),
    "emission_strength": ("Emission Strength",), "alpha": ("Alpha",),
}

# Colors are LINEAR rgb. 'proc' names a procedural builder below.
PRESETS = {
    # metals
    "gold": dict(base=(1.0, 0.766, 0.336), metallic=1.0, roughness=0.18),
    "silver": dict(base=(0.972, 0.960, 0.915), metallic=1.0, roughness=0.12),
    "copper": dict(base=(0.955, 0.637, 0.538), metallic=1.0, roughness=0.22),
    "brass": dict(base=(0.887, 0.789, 0.434), metallic=1.0, roughness=0.25),
    "chrome": dict(base=(0.55, 0.556, 0.554), metallic=1.0, roughness=0.04),
    "aluminum": dict(base=(0.913, 0.921, 0.925), metallic=1.0, roughness=0.32),
    "steel_brushed": dict(base=(0.56, 0.57, 0.58), metallic=1.0, roughness=0.32, anisotropic=0.6, proc="brushed"),
    "iron_rusty": dict(base=(0.30, 0.30, 0.31), metallic=1.0, roughness=0.5, proc="rust"),
    "mirror": dict(base=(0.95, 0.95, 0.95), metallic=1.0, roughness=0.0),
    # transparent
    "glass": dict(base=(1.0, 1.0, 1.0), transmission=1.0, roughness=0.0, ior=1.45, refract=True),
    "glass_frosted": dict(base=(1.0, 1.0, 1.0), transmission=1.0, roughness=0.3, ior=1.45, refract=True),
    "glass_tinted": dict(base=(0.25, 0.6, 0.45), transmission=1.0, roughness=0.02, ior=1.45, refract=True),
    "water": dict(base=(0.8, 0.93, 0.97), transmission=1.0, roughness=0.02, ior=1.333, refract=True, proc="ripples"),
    "ice": dict(base=(0.85, 0.93, 1.0), transmission=0.85, roughness=0.12, ior=1.31, refract=True, proc="fine_bump"),
    "gem": dict(base=(0.8, 0.05, 0.1), transmission=1.0, roughness=0.0, ior=2.42, refract=True),
    # dielectrics
    "plastic_glossy": dict(base=(0.8, 0.05, 0.05), roughness=0.12, coat=0.3),
    "plastic_matte": dict(base=(0.2, 0.3, 0.8), roughness=0.55),
    "rubber": dict(base=(0.02, 0.02, 0.02), roughness=0.85, specular=0.3),
    "ceramic": dict(base=(0.9, 0.9, 0.88), roughness=0.08, coat=1.0, coat_roughness=0.03),
    "car_paint": dict(base=(0.6, 0.02, 0.02), metallic=0.6, roughness=0.35, coat=1.0, coat_roughness=0.03),
    "wax": dict(base=(0.9, 0.82, 0.6), roughness=0.4, subsurface=0.6, subsurface_scale=0.05),
    "skin": dict(base=(0.8, 0.55, 0.42), roughness=0.45, subsurface=0.35, subsurface_scale=0.02),
    "snow": dict(base=(0.9, 0.92, 0.95), roughness=0.55, subsurface=0.3, subsurface_scale=0.05, proc="fine_bump"),
    "fabric": dict(base=(0.25, 0.3, 0.5), roughness=0.95, sheen=0.8, sheen_roughness=0.5, proc="weave"),
    "velvet": dict(base=(0.3, 0.02, 0.06), roughness=1.0, sheen=1.0, sheen_roughness=0.3),
    "leather": dict(base=(0.18, 0.08, 0.04), roughness=0.5, proc="leather"),
    # procedural surfaces
    "wood": dict(base=(0.35, 0.18, 0.07), roughness=0.45, proc="wood"),
    "marble": dict(base=(0.9, 0.9, 0.88), roughness=0.12, coat=0.3, proc="marble"),
    "concrete": dict(base=(0.45, 0.45, 0.44), roughness=0.9, proc="concrete"),
    "stone": dict(base=(0.3, 0.28, 0.26), roughness=0.85, proc="stone"),
    "brick": dict(base=(0.45, 0.13, 0.08), roughness=0.85, proc="brick"),
    "tiles": dict(base=(0.85, 0.85, 0.82), roughness=0.08, proc="tiles"),
    "grass": dict(base=(0.05, 0.16, 0.02), roughness=0.95, proc="ground"),
    "sand": dict(base=(0.76, 0.6, 0.38), roughness=0.95, proc="ground"),
    "dirt": dict(base=(0.2, 0.13, 0.08), roughness=1.0, proc="ground"),
    # light emitting
    "emissive": dict(base=(0.0, 0.0, 0.0), emission=(1.0, 1.0, 1.0), emission_strength=5.0),
    "neon": dict(base=(0.0, 0.0, 0.0), emission=(0.1, 0.8, 1.0), emission_strength=15.0),
}


def _o(node, *names):
    for n in names:
        for s in node.outputs:
            if s.name == n and getattr(s, "enabled", True):
                return s
    for n in names:
        s = node.outputs.get(n)
        if s is not None:
            return s
    raise HandlerError("'%s' node'unda çıkış soketi yok: %s" % (node.name, "/".join(names)))


def _i(node, *names):
    for n in names:
        for s in node.inputs:
            if s.name == n and getattr(s, "enabled", True):
                return s
    for n in names:
        s = node.inputs.get(n)
        if s is not None:
            return s
    raise HandlerError("'%s' node'unda giriş soketi yok: %s" % (node.name, "/".join(names)))


class _Builder:
    """Tiny helper to build node graphs left-to-right."""

    def __init__(self, nt, scale):
        self.nt = nt
        self.scale = scale
        self.col = 0
        self.vec = None

    def node(self, type_name, **props):
        n = self.nt.nodes.new(type_name)
        self.col += 1
        n.location = (-1300 + 190 * self.col, 300 - 60 * (self.col % 4))
        for k, v in props.items():
            setattr(n, k, v)
        return n

    def link(self, out_sock, in_sock):
        self.nt.links.new(out_sock, in_sock)

    def coords(self, sx=1.0, sy=1.0, sz=1.0):
        tc = self.node("ShaderNodeTexCoord")
        mp = self.node("ShaderNodeMapping")
        _i(mp, "Scale").default_value = (self.scale * sx, self.scale * sy, self.scale * sz)
        self.link(_o(tc, "Object"), _i(mp, "Vector"))
        return _o(mp, "Vector")

    def noise(self, vec, scale, detail=6.0, roughness=0.55, distortion=0.0):
        n = self.node("ShaderNodeTexNoise")
        self.link(vec, _i(n, "Vector"))
        _i(n, "Scale").default_value = scale
        _i(n, "Detail").default_value = detail
        _i(n, "Roughness").default_value = roughness
        _i(n, "Distortion").default_value = distortion
        return _o(n, "Fac", "Factor")

    def ramp(self, fac, stops):
        n = self.node("ShaderNodeValToRGB")
        els = n.color_ramp.elements
        while len(els) < len(stops):
            els.new(0.5)
        for el, (pos, col) in zip(els, stops):
            el.position = pos
            el.color = (col[0], col[1], col[2], 1.0)
        self.link(fac, _i(n, "Fac", "Factor"))
        return _o(n, "Color")

    def bump(self, height, strength, bsdf, invert=False):
        n = self.node("ShaderNodeBump")
        n.invert = invert
        _i(n, "Strength").default_value = strength
        self.link(height, _i(n, "Height"))
        self.link(_o(n, "Normal"), _i(bsdf, "Normal"))


def _mul(c, k):
    return (min(c[0] * k, 1.0), min(c[1] * k, 1.0), min(c[2] * k, 1.0))


def _proc_wood(b, bsdf, c):
    vec = b.coords(1.0, 1.0, 0.12)
    w = b.node("ShaderNodeTexWave", wave_type="RINGS")
    b.link(vec, _i(w, "Vector"))
    _i(w, "Scale").default_value = 2.0
    _i(w, "Distortion").default_value = 9.0
    _i(w, "Detail").default_value = 4.0
    _i(w, "Detail Scale").default_value = 2.0
    _i(w, "Detail Roughness").default_value = 0.6
    fac = _o(w, "Fac", "Factor")
    b.link(b.ramp(fac, [(0.0, _mul(c, 0.72)), (0.5, c), (1.0, _mul(c, 1.22))]), _i(bsdf, "Base Color"))
    b.link(b.ramp(fac, [(0.0, (0.5, 0.5, 0.5)), (1.0, (0.38, 0.38, 0.38))]), _i(bsdf, "Roughness"))
    b.bump(fac, 0.05, bsdf)


def _proc_marble(b, bsdf, c):
    vec = b.coords()
    fac = b.noise(vec, 2.5, detail=10.0, roughness=0.6, distortion=2.2)
    vein = _mul(c, 0.22)
    b.link(b.ramp(fac, [(0.0, c), (0.42, _mul(c, 0.92)), (0.5, vein), (0.58, _mul(c, 0.95)), (1.0, c)]),
           _i(bsdf, "Base Color"))


def _proc_concrete(b, bsdf, c):
    vec = b.coords()
    fac = b.noise(vec, 4.0, detail=12.0, roughness=0.7)
    b.link(b.ramp(fac, [(0.25, _mul(c, 0.7)), (0.75, _mul(c, 1.2))]), _i(bsdf, "Base Color"))
    b.bump(b.noise(vec, 60.0, detail=4.0), 0.18, bsdf)


def _proc_stone(b, bsdf, c):
    vec = b.coords()
    fac = b.noise(vec, 2.5, detail=14.0, roughness=0.65, distortion=0.6)
    b.link(b.ramp(fac, [(0.2, _mul(c, 0.5)), (0.6, c), (1.0, _mul(c, 1.4))]), _i(bsdf, "Base Color"))
    b.bump(fac, 0.6, bsdf)


def _proc_rust(b, bsdf, c):
    vec = b.coords()
    fac = b.noise(vec, 5.0, detail=10.0, roughness=0.7, distortion=0.3)
    b.link(b.ramp(fac, [(0.42, c), (0.55, (0.28, 0.09, 0.03)), (1.0, (0.12, 0.04, 0.02))]), _i(bsdf, "Base Color"))
    b.link(b.ramp(fac, [(0.42, (1, 1, 1)), (0.55, (0, 0, 0))]), _i(bsdf, "Metallic"))
    b.link(b.ramp(fac, [(0.42, (0.35, 0.35, 0.35)), (0.6, (0.9, 0.9, 0.9))]), _i(bsdf, "Roughness"))
    b.bump(fac, 0.3, bsdf)


def _proc_brushed(b, bsdf, c):
    vec = b.coords(1.0, 120.0, 120.0)
    fac = b.noise(vec, 3.0, detail=2.0)
    b.link(b.ramp(fac, [(0.0, (0.22, 0.22, 0.22)), (1.0, (0.42, 0.42, 0.42))]), _i(bsdf, "Roughness"))
    b.bump(fac, 0.03, bsdf)


def _proc_brick(b, bsdf, c, tiles=False):
    vec = b.coords()
    t = b.node("ShaderNodeTexBrick")
    b.link(vec, _i(t, "Vector"))
    if tiles:
        t.offset = 0.0
        for name, val in (("Color1", c), ("Color2", _mul(c, 0.93)), ("Mortar", _mul(c, 0.25))):
            _i(t, name).default_value = (val[0], val[1], val[2], 1.0)
        _i(t, "Scale").default_value = 3.0
        _i(t, "Mortar Size").default_value = 0.012
        _i(t, "Brick Width").default_value = 0.5
        _i(t, "Row Height").default_value = 0.5
    else:
        for name, val in (("Color1", c), ("Color2", _mul(c, 1.35)), ("Mortar", (0.55, 0.53, 0.5))):
            _i(t, name).default_value = (val[0], val[1], val[2], 1.0)
        _i(t, "Scale").default_value = 4.0
        _i(t, "Mortar Size").default_value = 0.02
    b.link(_o(t, "Color"), _i(bsdf, "Base Color"))
    b.bump(_o(t, "Fac", "Factor"), 0.15 if tiles else 0.5, bsdf, invert=True)


def _proc_ground(b, bsdf, c):
    vec = b.coords()
    fac = b.noise(vec, 6.0, detail=10.0, roughness=0.7)
    b.link(b.ramp(fac, [(0.2, _mul(c, 0.55)), (0.8, _mul(c, 1.35))]), _i(bsdf, "Base Color"))
    b.bump(b.noise(vec, 45.0, detail=6.0), 0.3, bsdf)


def _proc_leather(b, bsdf, c):
    vec = b.coords()
    v = b.node("ShaderNodeTexVoronoi")
    b.link(vec, _i(v, "Vector"))
    _i(v, "Scale").default_value = 90.0
    b.bump(_o(v, "Distance"), 0.25, bsdf)


def _proc_weave(b, bsdf, c):
    vec = b.coords()
    w = b.node("ShaderNodeTexWave", wave_type="BANDS")
    b.link(vec, _i(w, "Vector"))
    _i(w, "Scale").default_value = 120.0
    b.bump(_o(w, "Fac", "Factor"), 0.12, bsdf)


def _proc_fine_bump(b, bsdf, c):
    b.bump(b.noise(b.coords(), 25.0, detail=8.0), 0.15, bsdf)


def _proc_ripples(b, bsdf, c):
    b.bump(b.noise(b.coords(), 3.0, detail=3.0), 0.08, bsdf)


_PROCS = {
    "wood": _proc_wood, "marble": _proc_marble, "concrete": _proc_concrete, "stone": _proc_stone,
    "rust": _proc_rust, "brushed": _proc_brushed, "brick": _proc_brick,
    "tiles": lambda b, bsdf, c: _proc_brick(b, bsdf, c, tiles=True), "ground": _proc_ground,
    "leather": _proc_leather, "weave": _proc_weave, "fine_bump": _proc_fine_bump, "ripples": _proc_ripples,
}


def cmd_material_preset(params, ctx):
    preset = params["preset"]
    spec = PRESETS.get(preset)
    if spec is None:
        raise H._not_found("Preset", preset, PRESETS.keys(), "Geçerli presetler: " + ", ".join(sorted(PRESETS)))
    H._push_undo("material_preset")
    name = params.get("name") or ("MCP_" + preset)
    mat = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (300, 300)
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (0, 300)
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    values = {k: v for k, v in spec.items() if k in _BSDF}
    color = None
    if "color" in params:
        color = H._parse_color(params["color"], with_alpha=False)
        if "emission" in values:
            values["emission"] = color
        else:
            values["base"] = color
    if "roughness" in params:
        values["roughness"] = float(params["roughness"])
    if "strength" in params and "emission" in values:
        values["emission_strength"] = float(params["strength"])
    for key, val in values.items():
        if key in ("base", "emission"):
            val = (val[0], val[1], val[2], 1.0)
        H._set_bsdf_input(bsdf, _BSDF[key], val)

    proc = spec.get("proc")
    if proc:
        main = values.get("base", spec.get("base", (0.5, 0.5, 0.5)))
        builder = _Builder(nt, float(params.get("scale", 1.0)))
        _PROCS[proc](builder, bsdf, (main[0], main[1], main[2]))
        if "roughness" in params and _i(bsdf, "Roughness").is_linked:
            for l in list(_i(bsdf, "Roughness").links):
                nt.links.remove(l)
    if spec.get("refract"):
        eevee = getattr(bpy.context.scene, "eevee", None)
        if eevee is not None and hasattr(eevee, "use_raytracing"):
            eevee.use_raytracing = True  # needed for refraction in EEVEE
        for attr in ("use_raytrace_refraction", "use_screen_refraction"):
            if hasattr(mat, attr):
                try:
                    setattr(mat, attr, True)
                except (AttributeError, TypeError):
                    pass

    assigned = []
    mode = params.get("assign_mode", "replace_all")
    for oname in params.get("objects") or []:
        o = H._get_object(oname)
        if not hasattr(o.data, "materials"):
            raise HandlerError("'%s' nesnesi materyal desteklemiyor." % oname)
        mats = o.data.materials
        if mode == "append":
            mats.append(mat)
        else:
            mats.clear()
            mats.append(mat)
        assigned.append(o.name)
    res = {"material": mat.name, "preset": preset, "procedural": bool(proc), "assigned_to": assigned}
    if spec.get("refract"):
        res["note"] = "Saydam materyal: en gerçekçi kırılma için render_settings engine='CYCLES' kullanın (EEVEE yaklaşık gösterir)."
    elif proc:
        res["note"] = ("Doku nesne koordinatlarını kullanır (UV gerekmez). Desen çok büyük/küçükse 'scale' ile ayarlayın; "
                       "nesne ölçeği uygulanmamışsa desen esner (object_operation apply_transforms).")
    return res


# --------------------------------------------------------------------------
# create_shape
# --------------------------------------------------------------------------

def _mark_sharp(bm, smooth, angle_deg=35.0):
    lim = math.radians(angle_deg)
    for f in bm.faces:
        f.smooth = smooth
    if smooth:
        for e in bm.edges:
            if len(e.link_faces) == 2:
                e.smooth = e.calc_face_angle(0.0) < lim
            else:
                e.smooth = False


def _lathe(bm, profile, segments, angle_deg=360.0, closed=False, cap_start=True, cap_end=True):
    uv = bm.loops.layers.uv.new("UVMap")
    full = angle_deg >= 359.999
    ang = math.radians(min(angle_deg, 360.0))
    ncols = segments if full else segments + 1
    rings, vlen = [], [0.0]
    for k, (r, z) in enumerate(profile):
        if k:
            pr, pz = profile[k - 1]
            vlen.append(vlen[-1] + math.hypot(r - pr, z - pz))
        if r < 1e-9:
            rings.append([bm.verts.new((0.0, 0.0, z))] * ncols)
        else:
            rings.append([bm.verts.new((r * math.cos(ang * j / segments), r * math.sin(ang * j / segments), z))
                          for j in range(ncols)])
    npts = len(profile)
    if closed:
        vlen.append(vlen[-1] + math.hypot(profile[0][0] - profile[-1][0], profile[0][1] - profile[-1][1]))
    total = vlen[-1] or 1.0
    for i in (range(npts) if closed else range(npts - 1)):
        i2 = (i + 1) % npts
        v_a, v_b = vlen[i] / total, vlen[i + 1] / total
        for j in range(segments):
            j2 = (j + 1) % ncols if full else j + 1
            quad = [(rings[i][j], (j / segments, v_a)), (rings[i][j2], ((j + 1) / segments, v_a)),
                    (rings[i2][j2], ((j + 1) / segments, v_b)), (rings[i2][j], (j / segments, v_b))]
            uniq = []
            for v, t in quad:
                if all(v is not u for u, _ in uniq):
                    uniq.append((v, t))
            if len(uniq) < 3:
                continue
            try:
                f = bm.faces.new([v for v, _ in uniq])
            except ValueError:
                continue
            for loop, (_, t) in zip(f.loops, uniq):
                loop[uv].uv = t
    if not closed and full:
        for ring, wanted, flip in ((rings[0], cap_start, True), (rings[-1], cap_end, False)):
            if wanted and ring[0] is not ring[1]:
                try:
                    bm.faces.new(list(reversed(ring)) if flip else ring)
                except ValueError:
                    pass
    is_closed = all(len(e.link_faces) == 2 for e in bm.edges)
    if is_closed:
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    return is_closed


def _extrude_outline(bm, pts, depth, to3d):
    """Prism from a 2D outline; to3d(u, v, w) maps outline coords + extrusion to xyz."""
    area = sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1] for i in range(len(pts)))
    if abs(area) < 1e-12:
        raise HandlerError("Dış hat (outline) alanı sıfır; noktaları kontrol edin.")
    if area < 0:
        pts = list(reversed(pts))
    bottom = [bm.verts.new(to3d(u, v, 0.0)) for u, v in pts]
    top = [bm.verts.new(to3d(u, v, depth)) for u, v in pts]
    bm.faces.new(list(reversed(bottom)))
    bm.faces.new(top)
    n = len(pts)
    for i in range(n):
        j = (i + 1) % n
        bm.faces.new((bottom[i], bottom[j], top[j], top[i]))
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)


def cmd_create_shape(params, ctx):
    kind = params["kind"]
    H._push_undo("create_shape:" + kind)
    segments = int(params.get("segments", 32))
    smooth_default = kind in ("lathe", "tube", "capsule", "rounded_box")
    box_uv = True
    bm = bmesh.new()
    try:
        if kind == "lathe":
            profile = [(float(p[0]), float(p[1])) for p in (params.get("profile") or [])]
            if len(profile) < 2:
                raise HandlerError("lathe için en az 2 noktalı 'profile' gerekli: [[yarıçap, z], ...].")
            if any(r < 0 for r, _ in profile):
                raise HandlerError("profile yarıçapları negatif olamaz.")
            _lathe(bm, profile, segments, float(params.get("angle", 360.0)), bool(params.get("closed_profile", False)),
                   bool(params.get("cap_start", True)), bool(params.get("cap_end", True)))
            box_uv = False
        elif kind == "tube":
            ro = float(params.get("radius", 1.0))
            ri = float(params.get("inner_radius", ro * 0.8))
            h = float(params.get("depth", 2.0))
            if not 0 < ri < ro:
                raise HandlerError("tube için 0 < inner_radius < radius olmalı.")
            _lathe(bm, [(ri, 0.0), (ro, 0.0), (ro, h), (ri, h)], segments, closed=True)
            box_uv = False
        elif kind == "capsule":
            r = float(params.get("radius", 0.5))
            h = max(float(params.get("depth", 2.0)), 2.0 * r)
            k = max(4, segments // 4)
            prof = [(0.0, 0.0)]
            prof += [(r * math.cos(-math.pi / 2 + math.pi / 2 * i / k), r + r * math.sin(-math.pi / 2 + math.pi / 2 * i / k))
                     for i in range(1, k + 1)]
            first = 0 if h - 2.0 * r > 1e-9 else 1  # a sphere: don't duplicate the equator ring
            prof += [(r * math.cos(math.pi / 2 * i / k), h - r + r * math.sin(math.pi / 2 * i / k))
                     for i in range(first, k)]
            prof.append((0.0, h))
            _lathe(bm, prof, segments)
            box_uv = False
        elif kind == "prism":
            pts = [(float(p[0]), float(p[1])) for p in (params.get("outline") or [])]
            if len(pts) < 3:
                raise HandlerError("prism için en az 3 noktalı 'outline' gerekli: [[x, y], ...].")
            _extrude_outline(bm, pts, float(params.get("height", 1.0)), lambda u, v, w: (u, v, w))
        elif kind == "stairs":
            steps = int(params.get("steps", 8))
            rise = float(params.get("rise", 0.18))
            run = float(params.get("run", 0.28))
            width = float(params.get("width", 1.0))
            pts = [(0.0, 0.0)]
            for s in range(steps):
                pts.append((s * run, (s + 1) * rise))
                pts.append(((s + 1) * run, (s + 1) * rise))
            pts.append((steps * run, 0.0))
            _extrude_outline(bm, pts, width, lambda u, v, w: (w - width * 0.5, u, v))
        elif kind == "rounded_box":
            size = H._vec3(params.get("size"), (2.0, 2.0, 2.0))
            if min(size) <= 0:
                raise HandlerError("size bileşenleri pozitif olmalı.")
            bmesh.ops.create_cube(bm, size=1.0)
            for v in bm.verts:
                v.co = Vector((v.co.x * size.x, v.co.y * size.y, v.co.z * size.z))
            rad = min(float(params.get("radius", 0.1)), min(size) * 0.499)
            if rad > 0:
                bmesh.ops.bevel(bm, geom=list(bm.verts) + list(bm.edges), offset=rad, offset_type="OFFSET",
                                segments=max(1, int(params.get("bevel_segments", 4))), profile=0.5, affect="EDGES",
                                clamp_overlap=True)
        else:
            raise HandlerError("Bilinmeyen şekil türü: %s" % kind)

        bm.normal_update()
        _mark_sharp(bm, bool(params.get("smooth", smooth_default)))
        name = params.get("name") or kind.capitalize()
        me = bpy.data.meshes.new(name)
        bm.to_mesh(me)
        me.update()
    finally:
        bm.free()

    obj = bpy.data.objects.new(name, me)
    H._ensure_collection(params.get("collection")).objects.link(obj)
    if "location" in params:
        obj.location = H._vec3(params["location"])
    if "rotation" in params:
        obj.rotation_euler = H._deg_to_rad_vec(params["rotation"])
    if "scale" in params:
        obj.scale = H._vec3(params["scale"])
    if "parent" in params:
        H._parent_keep_world(obj, H._get_object(params["parent"]))
    if params.get("material"):
        me.materials.append(H._get_material(params["material"]))
    if box_uv:
        X._box_project([obj])
    H._select_only([obj], active=obj)
    bpy.context.view_layer.update()
    mn, mx = _aabb(obj, False)
    return {"name": obj.name, "kind": kind, "vertices": len(me.vertices), "faces": len(me.polygons),
            "bbox_min": H._round_vec(mn, 4), "bbox_max": H._round_vec(mx, 4)}


# --------------------------------------------------------------------------
# boolean
# --------------------------------------------------------------------------

def cmd_boolean(params, ctx):
    obj = H._get_object(params["object"])
    if obj.type != "MESH":
        raise HandlerError("boolean yalnızca MESH nesnelerde çalışır.")
    cutters = [H._get_object(n) for n in params["cutters"]]
    for c in cutters:
        if c.type != "MESH":
            raise HandlerError("Kesici '%s' bir MESH değil (önce object_operation convert_to_mesh)." % c.name)
        if c is obj or c.name == obj.name:
            raise HandlerError("Nesne kendisiyle boolean yapılamaz.")
    H._push_undo("boolean")
    op = params.get("operation", "DIFFERENCE")
    apply = bool(params.get("apply", True))
    before = len(obj.data.polygons)
    if apply and obj.data.users > 1:
        obj.data = obj.data.copy()
    applied = []
    for c in cutters:
        mod = obj.modifiers.new("MCP_Bool", "BOOLEAN")
        mod.operation = op
        mod.object = c
        if params.get("solver"):
            try:
                mod.solver = params["solver"]
            except TypeError as exc:
                obj.modifiers.remove(mod)
                raise HandlerError("Geçersiz solver: %s" % exc)
        if apply:
            H._select_only([obj], active=obj)
            try:
                with bpy.context.temp_override(object=obj, active_object=obj, selected_objects=[obj]):
                    bpy.ops.object.modifier_apply(modifier=mod.name)
            except RuntimeError as exc:
                raise HandlerError("Boolean uygulanamadı ('%s'): %s" % (c.name, str(exc).strip().splitlines()[-1]))
        applied.append(c.name)
    removed = []
    for c in cutters:
        if apply and params.get("delete_cutters", True):
            data = c.data
            removed.append(c.name)
            bpy.data.objects.remove(c, do_unlink=True)
            if data is not None and data.users == 0:
                bpy.data.meshes.remove(data)
        else:
            c.hide_render = True
            c.display_type = "WIRE"
    bpy.context.view_layer.update()
    after = len(obj.data.polygons)
    res = {"object": obj.name, "operation": op, "applied": apply, "cutters": applied, "deleted_cutters": removed,
           "faces": [before, after], "dimensions": H._round_vec(obj.dimensions)}
    if apply and after == 0:
        res["warning"] = "Sonuç boş mesh: kesici nesneyi tamamen kaplıyor olabilir. blender_undo ile geri alın."
    elif apply and after == before and op != "UNION":
        res["warning"] = "Yüz sayısı değişmedi: kesici nesneyle kesişmiyor olabilir (blender_measure ile kontrol edin)."
    return res


HANDLERS = {
    "arrange": cmd_arrange,
    "measure": cmd_measure,
    "scene_audit": cmd_scene_audit,
    "material_preset": cmd_material_preset,
    "create_shape": cmd_create_shape,
    "boolean": cmd_boolean,
}
