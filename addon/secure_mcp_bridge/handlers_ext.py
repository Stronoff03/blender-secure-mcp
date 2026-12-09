"""
v2 command handlers (executed on Blender's main thread).

  create_mesh      - build a mesh directly from vertices / faces
  edit_mesh        - bmesh modelling ops on a face selection (bevel, extrude, inset ...)
  node_graph       - build / inspect shader, world and geometry-node graphs
  constraint       - add / update / remove object constraints
  lighting_preset  - one-call three-point / studio / outdoor / dramatic lighting
  scatter          - scatter copies of an object on a surface or in a box
  uv_unwrap        - smart / cube / cylinder / sphere / angle-based UV unwrap
  batch            - run several commands in one round trip

Same rules as handlers.py: validate inputs, push an undo step before mutating,
never touch the file system, standard library + bpy/bmesh/mathutils only.
"""

import bisect
import math
import random
import traceback

import bmesh
import bpy
import mathutils

from . import handlers as H
from . import path_jail

HandlerError = H.HandlerError


# --------------------------------------------------------------------------
# create_mesh
# --------------------------------------------------------------------------

def cmd_create_mesh(params, ctx):
    H._push_undo("create_mesh")
    verts = [tuple(float(c) for c in v) for v in params["vertices"]]
    nverts = len(verts)
    faces = []
    for i, f in enumerate(params.get("faces") or []):
        f = [int(x) for x in f]
        if len(f) < 3:
            raise HandlerError("faces[%d]: bir yüz en az 3 köşe içermeli." % i)
        if len(set(f)) != len(f):
            raise HandlerError("faces[%d]: aynı köşe tekrar ediyor." % i)
        if min(f) < 0 or max(f) >= nverts:
            raise HandlerError("faces[%d]: köşe indeksi 0..%d aralığında olmalı." % (i, nverts - 1))
        faces.append(f)
    edges = []
    for i, e in enumerate(params.get("edges") or []):
        a, b = int(e[0]), int(e[1])
        if not (0 <= a < nverts and 0 <= b < nverts) or a == b:
            raise HandlerError("edges[%d]: geçersiz kenar." % i)
        edges.append((a, b))

    name = params.get("name") or "Mesh"
    me = bpy.data.meshes.new(name)
    me.from_pydata(verts, edges, faces)
    me.validate(clean_customdata=False)
    me.update()
    if params.get("smooth"):
        for p in me.polygons:
            p.use_smooth = True

    replace = params.get("replace_object")
    if replace:
        obj = H._get_object(replace)
        if obj.type != "MESH":
            raise HandlerError("'%s' bir MESH değil." % replace)
        old = obj.data
        obj.data = me
        if old is not None and old.users == 0:
            bpy.data.meshes.remove(old)
    else:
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
        mat = H._get_material(params["material"])
        me.materials.clear()
        me.materials.append(mat)
    if params.get("auto_uv", True) and faces:
        _box_project([obj], cube_size=float(params.get("uv_scale", 1.0)))

    H._select_only([obj], active=obj)
    bpy.context.view_layer.update()
    return {
        "name": obj.name, "vertices": len(me.vertices), "edges": len(me.edges),
        "faces": len(me.polygons), "dimensions": H._round_vec(obj.dimensions),
    }


# --------------------------------------------------------------------------
# edit_mesh
# --------------------------------------------------------------------------

def _select_faces(bm, obj, params):
    mw = obj.matrix_world
    nmat = mw.to_3x3().inverted_safe().transposed()
    faces = list(bm.faces)
    idx = params.get("select_faces")
    if idx is not None:
        bm.faces.ensure_lookup_table()
        wanted = set(int(i) for i in idx)
        bad = [i for i in wanted if i < 0 or i >= len(bm.faces)]
        if bad:
            raise HandlerError("Geçersiz yüz indeksleri: %s (yüz sayısı %d)" % (bad[:10], len(bm.faces)))
        faces = [bm.faces[i] for i in sorted(wanted)]
    if params.get("select_normal") is not None:
        d = H._vec3(params["select_normal"])
        if d.length < 1e-9:
            raise HandlerError("select_normal sıfır vektör olamaz.")
        d.normalize()
        cos_lim = math.cos(math.radians(float(params.get("select_angle", 30.0))))
        faces = [f for f in faces if (nmat @ f.normal).normalized().dot(d) >= cos_lim]
    if params.get("select_box_min") is not None or params.get("select_box_max") is not None:
        mn = H._vec3(params.get("select_box_min"), (-1e30, -1e30, -1e30))
        mx = H._vec3(params.get("select_box_max"), (1e30, 1e30, 1e30))

        def inside(f):
            c = mw @ f.calc_center_median()
            return mn.x <= c.x <= mx.x and mn.y <= c.y <= mx.y and mn.z <= c.z <= mx.z
        faces = [f for f in faces if inside(f)]
    return faces


def _edges_of(faces, min_angle_deg=None):
    edges = {e for f in faces for e in f.edges}
    if min_angle_deg is not None:
        lim = math.radians(float(min_angle_deg))
        out = set()
        for e in edges:
            if len(e.link_faces) != 2:
                out.add(e)  # boundary edges count as sharp
            elif e.calc_face_angle(0.0) >= lim - 1e-6:
                out.add(e)
        edges = out
    return list(edges)


def _verts_of(faces):
    return list({v for f in faces for v in f.verts})


def cmd_edit_mesh(params, ctx):
    obj = H._get_object(params["object"])
    if obj.type != "MESH":
        raise HandlerError("edit_mesh yalnızca MESH nesnelerde çalışır.")
    if obj.mode != "OBJECT":
        raise HandlerError("Nesne Edit/Sculpt modunda; önce Object moduna geçin.")
    op = params["operation"]
    H._push_undo("edit_mesh:" + op)
    me = obj.data
    before = (len(me.vertices), len(me.polygons))
    mw = obj.matrix_world
    mw3_inv = mw.to_3x3().inverted_safe()

    bm = bmesh.new()
    try:
        bm.from_mesh(me)
        bm.normal_update()
        faces = _select_faces(bm, obj, params)
        if not faces and op not in ("bisect", "randomize", "smooth", "dissolve_limited"):
            raise HandlerError("Seçim kriterlerine uyan yüz yok.")
        n_sel = len(faces)
        extra = {}

        if op == "subdivide":
            edges = _edges_of(faces)
            bmesh.ops.subdivide_edges(bm, edges=edges, cuts=int(params.get("cuts", 1)), use_grid_fill=True,
                                      smooth=float(params.get("smoothness", 0.0)))
        elif op == "bevel":
            geom_edges = _edges_of(faces, params.get("edge_angle_min", 30.0 if params.get("select_faces") is None else None))
            if params.get("affect", "EDGES") == "VERTICES":
                geom = _verts_of(faces)
            else:
                geom = list({v for e in geom_edges for v in e.verts}) + geom_edges
            bmesh.ops.bevel(bm, geom=geom, offset=float(params.get("width", 0.05)), offset_type="OFFSET",
                            segments=int(params.get("segments", 2)), profile=float(params.get("profile", 0.5)),
                            affect=params.get("affect", "EDGES"), clamp_overlap=True)
        elif op == "inset":
            thick = float(params.get("thickness", 0.05))
            depth = float(params.get("depth", 0.0))
            if params.get("individual"):
                bmesh.ops.inset_individual(bm, faces=faces, thickness=thick, depth=depth, use_even_offset=True)
            else:
                bmesh.ops.inset_region(bm, faces=faces, thickness=thick, depth=depth, use_even_offset=True)
        elif op == "extrude":
            dist = float(params.get("distance", 0.5))
            direction = params.get("direction")
            if params.get("individual"):
                nm = mw.to_3x3().inverted_safe().transposed()
                res = bmesh.ops.extrude_discrete_faces(bm, faces=faces)
                for f in res["faces"]:
                    wdir = H._vec3(direction) if direction is not None else (nm @ f.normal)
                    if wdir.length < 1e-9:
                        continue
                    bmesh.ops.translate(bm, verts=list(f.verts), vec=mw3_inv @ (wdir.normalized() * dist))
            else:
                # Direction must be computed BEFORE extruding: the original faces get flipped.
                if direction is not None:
                    wdir = H._vec3(direction)
                else:
                    nm = mw.to_3x3().inverted_safe().transposed()
                    wdir = mathutils.Vector((0, 0, 0))
                    for f in faces:
                        wdir += (nm @ f.normal) * f.calc_area()
                res = bmesh.ops.extrude_face_region(bm, geom=faces)
                new_verts = [g for g in res["geom"] if isinstance(g, bmesh.types.BMVert)]
                if wdir.length < 1e-9:
                    raise HandlerError("Ekstrüzyon yönü hesaplanamadı; 'direction' verin.")
                vec = mw3_inv @ (wdir.normalized() * dist)
                bmesh.ops.translate(bm, verts=new_verts, vec=vec)
                old_faces = [f for f in faces if f.is_valid]
                if old_faces:
                    bmesh.ops.delete(bm, geom=old_faces, context="FACES_ONLY")
            bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
        elif op == "delete":
            bmesh.ops.delete(bm, geom=faces, context="FACES")
        elif op == "triangulate":
            bmesh.ops.triangulate(bm, faces=faces)
        elif op == "poke":
            bmesh.ops.poke(bm, faces=faces)
        elif op == "flip_normals":
            bmesh.ops.reverse_faces(bm, faces=faces)
        elif op == "recalculate_normals":
            bmesh.ops.recalc_face_normals(bm, faces=faces)
        elif op == "dissolve_limited":
            bmesh.ops.dissolve_limit(bm, angle_limit=math.radians(float(params.get("angle", 5.0))),
                                     verts=list(bm.verts), edges=list(bm.edges))
        elif op == "smooth":
            verts = _verts_of(faces) if faces else list(bm.verts)
            for _ in range(int(params.get("repeat", 1))):
                bmesh.ops.smooth_vert(bm, verts=verts, factor=float(params.get("factor", 0.5)),
                                      use_axis_x=True, use_axis_y=True, use_axis_z=True)
        elif op == "randomize":
            rng = random.Random(int(params.get("seed", 0)))
            amt = float(params.get("amount", 0.05))
            verts = _verts_of(faces) if faces else list(bm.verts)
            for v in verts:
                off = mathutils.Vector((rng.uniform(-1, 1), rng.uniform(-1, 1), rng.uniform(-1, 1))) * amt
                v.co += mw3_inv @ off
        elif op == "translate":
            vec = mw3_inv @ H._vec3(params.get("offset"))
            bmesh.ops.translate(bm, verts=_verts_of(faces), vec=vec)
        elif op == "scale":
            verts = _verts_of(faces)
            center = sum((v.co for v in verts), mathutils.Vector()) / len(verts)
            f = H._vec3(params.get("factor_xyz"), (1.0, 1.0, 1.0)) if params.get("factor_xyz") is not None else None
            k = float(params.get("factor", 1.0))
            for v in verts:
                d = v.co - center
                if f is not None:
                    d = mathutils.Vector((d.x * f.x, d.y * f.y, d.z * f.z))
                else:
                    d = d * k
                v.co = center + d
        elif op == "bisect":
            co = mw.inverted_safe() @ H._vec3(params.get("plane_co"))
            no = (mw.to_3x3().transposed() @ H._vec3(params.get("plane_no"), (0, 0, 1))).normalized()
            geom = list(bm.verts) + list(bm.edges) + list(bm.faces)
            res = bmesh.ops.bisect_plane(bm, geom=geom, plane_co=co, plane_no=no, dist=1e-5,
                                         clear_inner=bool(params.get("clear_inner", False)),
                                         clear_outer=bool(params.get("clear_outer", False)))
            if params.get("fill"):
                cut_edges = [g for g in res["geom_cut"] if isinstance(g, bmesh.types.BMEdge)]
                if cut_edges:
                    bmesh.ops.holes_fill(bm, edges=cut_edges, sides=0)
        elif op == "solidify":
            res = bmesh.ops.solidify(bm, geom=faces, thickness=float(params.get("thickness", 0.05)))
        elif op == "spin":
            axis = H._vec3(params.get("axis"), (0, 0, 1))
            cent = mw.inverted_safe() @ H._vec3(params.get("center"))
            geom = _verts_of(faces) + _edges_of(faces) + faces
            bmesh.ops.spin(bm, geom=geom, cent=cent, axis=(mw.to_3x3().transposed() @ axis).normalized(),
                           angle=math.radians(float(params.get("angle", 360.0))), steps=int(params.get("steps", 12)),
                           use_duplicate=False)
        else:
            raise HandlerError("Bilinmeyen mesh işlemi: %s" % op)

        bm.normal_update()
        bm.to_mesh(me)
        me.update()
    finally:
        bm.free()
    if params.get("shade_smooth") is not None:
        for p in me.polygons:
            p.use_smooth = bool(params["shade_smooth"])
    bpy.context.view_layer.update()
    out = {"object": obj.name, "operation": op, "selected_faces": n_sel,
           "vertices": [before[0], len(me.vertices)], "faces": [before[1], len(me.polygons)],
           "dimensions": H._round_vec(obj.dimensions)}
    out.update(extra)
    return out


# --------------------------------------------------------------------------
# node_graph
# --------------------------------------------------------------------------

# File/script backed node types. Shader volume nodes (Principled Volume, Volume Scatter ...) are
# harmless and needed for light shafts; VDB file import is already caught by "import".
_BLOCKED_NODE_SUBSTRINGS = ("script", "import", "file", "python", "cache")
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".exr", ".hdr", ".bmp")
_KEEP_TYPES = {"OUTPUT_MATERIAL", "OUTPUT_WORLD", "GROUP_INPUT", "GROUP_OUTPUT", "OUTPUT_LIGHT"}


def _check_node_type(t):
    low = t.lower()
    for bad in _BLOCKED_NODE_SUBSTRINGS:
        if bad in low:
            raise HandlerError("'%s' node türü güvenlik nedeniyle engelli (dosya/script erişimi)." % t)


def _find_socket(sockets, key, node, side):
    if isinstance(key, int):
        if 0 <= key < len(sockets):
            return sockets[key]
        raise HandlerError("'%s' node'unda %s soket indeksi %d yok." % (node.name, side, key))
    for s in sockets:
        if s.name == key and getattr(s, "enabled", True):
            return s
    for s in sockets:
        if s.identifier == key:
            return s
    for s in sockets:
        if s.name.lower() == str(key).lower():
            return s
    avail = ["%s%s" % (s.name, "" if getattr(s, "enabled", True) else "(kapalı)") for s in sockets]
    raise HandlerError("'%s' node'unda '%s' %s soketi yok. Mevcut: %s" % (node.name, key, side, ", ".join(avail)))


def _set_socket_value(sock, val, node):
    if not hasattr(sock, "default_value"):
        raise HandlerError("'%s.%s' soketi değer almaz (yalnızca bağlantı)." % (node.name, sock.name))
    stype = sock.type
    try:
        if stype == "RGBA":
            sock.default_value = H._parse_color(val, with_alpha=True)
        elif stype in ("OBJECT", "MATERIAL", "COLLECTION", "IMAGE", "TEXTURE"):
            fixed = {"OBJECT": "Object", "MATERIAL": "Material", "COLLECTION": "Collection",
                     "IMAGE": "Image", "TEXTURE": "Texture"}[stype]
            sock.default_value = H._resolve_pointer(fixed, val)
        elif stype == "STRING" and sock.name.lower() in ("path", "file path", "filepath", "directory"):
            raise HandlerError("Dosya yolu soketleri engelli.")
        else:
            sock.default_value = val
    except HandlerError:
        raise
    except (TypeError, ValueError, AttributeError) as exc:
        raise HandlerError("'%s.%s' değeri ayarlanamadı: %s" % (node.name, sock.name, exc))


def _socket_info(s):
    d = {"name": s.name, "identifier": s.identifier, "type": s.type, "linked": bool(s.is_linked)}
    if not getattr(s, "enabled", True):
        d["enabled"] = False
    if hasattr(s, "default_value") and not s.is_linked:
        try:
            d["value"] = H._serialize_rna_value(s.default_value)
        except Exception:
            pass
    return d


def _inspect_tree(nt, limit=200, offset=0):
    all_nodes = list(nt.nodes)
    page = all_nodes[offset:offset + limit]
    nodes = []
    for n in page:
        entry = {
            "name": n.name, "type": n.bl_idname, "location": H._round_vec(n.location, 1),
            "inputs": [_socket_info(s) for s in n.inputs if getattr(s, "enabled", True)],
            "outputs": [s.name for s in n.outputs if getattr(s, "enabled", True)],
        }
        if n.label:
            entry["label"] = n.label
        nodes.append(entry)
    links = [{"from_node": l.from_node.name, "from_socket": l.from_socket.name,
              "to_node": l.to_node.name, "to_socket": l.to_socket.name} for l in nt.links]
    more = offset + len(page) < len(all_nodes)
    return {"tree": nt.name, "tree_type": nt.bl_idname, "node_count": len(all_nodes), "offset": offset,
            "has_more": more, "next_offset": offset + len(page) if more else None, "nodes": nodes, "links": links}


def _new_geometry_group(name):
    ng = bpy.data.node_groups.new(name, "GeometryNodeTree")
    if hasattr(ng, "is_modifier"):
        ng.is_modifier = True
    ng.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    ng.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    gin = ng.nodes.new("NodeGroupInput")
    gin.location = (-400, 0)
    gout = ng.nodes.new("NodeGroupOutput")
    gout.location = (400, 0)
    ng.links.new(gin.outputs[0], gout.inputs[0])
    return ng


def _resolve_tree(params):
    ttype = params["target_type"]
    target = params.get("target") or ""
    holder = {}
    if ttype == "material":
        if not target:
            raise HandlerError("material için 'target' (materyal adı) gerekli.")
        mat = bpy.data.materials.get(target)
        if mat is None:
            if params.get("action", "build") == "inspect":
                raise HandlerError("Materyal bulunamadı: '%s'" % target)
            mat = bpy.data.materials.new(target)
        mat.use_nodes = True
        holder["material"] = mat
        return mat.node_tree, holder
    if ttype == "world":
        scene = bpy.context.scene
        world = bpy.data.worlds.get(target) if target else scene.world
        if world is None:
            world = bpy.data.worlds.new(target or "World")
            scene.world = world
        world.use_nodes = True
        return world.node_tree, holder
    if ttype == "geometry_nodes":
        obj = H._get_object(target)
        mod_name = params.get("modifier_name") or "GeometryNodes"
        mod = obj.modifiers.get(mod_name)
        if mod is None:
            if params.get("action", "build") == "inspect":
                raise HandlerError("'%s' nesnesinde '%s' modifier'ı yok." % (obj.name, mod_name))
            mod = obj.modifiers.new(mod_name, "NODES")
        if mod.type != "NODES":
            raise HandlerError("'%s' bir Geometry Nodes modifier'ı değil." % mod_name)
        if mod.node_group is None:
            gname = params.get("node_group_name") or (obj.name + "_GN")
            ng = bpy.data.node_groups.get(gname)
            mod.node_group = ng if ng is not None else _new_geometry_group(gname)
        holder["object"] = obj
        holder["modifier"] = mod
        return mod.node_group, holder
    if ttype == "node_group":
        ng = bpy.data.node_groups.get(target)
        if ng is None:
            raise HandlerError("Node grubu bulunamadı: '%s'" % target)
        return ng, holder
    raise HandlerError("Geçersiz target_type: %s" % ttype)


def _auto_layout(nt, new_nodes):
    """Place nodes without explicit location in columns by distance to the output."""
    if not new_nodes:
        return
    downstream = {}
    for l in nt.links:
        downstream.setdefault(l.from_node.name, set()).add(l.to_node.name)
    depth_cache = {}

    def depth(name, stack=()):
        if name in depth_cache:
            return depth_cache[name]
        if name in stack:
            return 0
        outs = downstream.get(name)
        d = 0 if not outs else 1 + max(depth(o, stack + (name,)) for o in outs)
        depth_cache[name] = d
        return d

    anchor = None
    for n in nt.nodes:
        if n.type in _KEEP_TYPES and n.type != "GROUP_INPUT":
            anchor = n
            break
    ax = anchor.location.x if anchor else 300.0
    ay = anchor.location.y if anchor else 0.0
    columns = {}
    for n in new_nodes:
        columns.setdefault(depth(n.name), []).append(n)
    for d, col in columns.items():
        for i, n in enumerate(col):
            n.location = (ax - 280.0 * max(d, 1), ay - 220.0 * i + 110.0 * (len(col) - 1))


def _set_gn_modifier_input(mod, identifier, value):
    """Blender 5.x: mod.properties.inputs.<id>.value ; Blender 4.x: mod[id] (ID property)."""
    props = getattr(mod, "properties", None)
    inputs = getattr(props, "inputs", None) if props is not None else None
    if inputs is not None and hasattr(inputs, identifier):
        getattr(inputs, identifier).value = value
        return
    mod[identifier] = value


_NODE_PREFIXES = {
    "material": ("ShaderNode",), "world": ("ShaderNode",),
    "geometry_nodes": ("GeometryNode", "FunctionNode", "ShaderNode"), "node_group": ("ShaderNode", "GeometryNode", "FunctionNode"),
}
_TREE_IDNAME = {"material": "ShaderNodeTree", "world": "ShaderNodeTree", "geometry_nodes": "GeometryNodeTree",
                "node_group": "ShaderNodeTree"}


def _search_node_types(target_type, query, limit=60):
    """Find node bl_idnames by (part of) their identifier or UI label - no guessing."""
    q = (query or "").lower().replace(" ", "")
    hits = []
    for ident in dir(bpy.types):
        if not ident.startswith(_NODE_PREFIXES[target_type]):
            continue
        cls = getattr(bpy.types, ident, None)
        rna = getattr(cls, "bl_rna", None)
        if rna is None or not hasattr(cls, "bl_rna") or ident in ("ShaderNode", "GeometryNode", "FunctionNode",
                                                                   "ShaderNodeTree", "GeometryNodeTree"):
            continue
        low = ident.lower()
        if any(bad in low for bad in _BLOCKED_NODE_SUBSTRINGS):
            continue
        label = rna.name or ""
        if q and q not in low and q not in label.lower().replace(" ", ""):
            continue
        hits.append({"type": ident, "label": label})
    hits.sort(key=lambda h: (not h["type"].lower().endswith(q) if q else False, len(h["type"])))
    return {"query": query or "", "count": len(hits), "node_types": hits[:limit], "truncated": len(hits) > limit}


def _describe_node_types(target_type, type_names):
    """Create each node in a throw-away tree and report its sockets and settable properties."""
    tmp = bpy.data.node_groups.new("_mcp_describe", _TREE_IDNAME[target_type])
    base = set(bpy.types.Node.bl_rna.properties.keys())
    out = []
    try:
        for tname in type_names:
            try:
                _check_node_type(tname)
                node = tmp.nodes.new(tname)
            except (RuntimeError, HandlerError) as exc:
                sug = H._suggest(tname, [h["type"] for h in _search_node_types(target_type, "", 5000)["node_types"]])
                out.append({"type": tname, "error": str(exc).splitlines()[0][:160], "similar": sug})
                continue
            props = H._describe_struct(node, skip=base, writable_only=True)["properties"]
            out.append({
                "type": tname, "label": node.bl_rna.name, "default_name": node.name,
                "inputs": [_socket_info(s) for s in node.inputs],
                "outputs": [{"name": s.name, "type": s.type} for s in node.outputs],
                "properties": props,
            })
    finally:
        bpy.data.node_groups.remove(tmp)
    return {"nodes": out}


def cmd_node_graph(params, ctx):
    action = params.get("action", "build")
    if action == "search_nodes":
        return _search_node_types(params["target_type"], params.get("query", ""), int(params.get("limit", 60)))
    if action == "describe_nodes":
        names = params.get("node_types") or []
        if not names:
            raise HandlerError("'describe_nodes' için 'node_types' listesi gerekli (örn. ['ShaderNodeTexNoise']).")
        return _describe_node_types(params["target_type"], names)
    nt, holder = _resolve_tree(params)
    if action == "inspect":
        return _inspect_tree(nt, int(params.get("limit", 200)), int(params.get("offset", 0)))

    H._push_undo("node_graph")
    if params.get("clear"):
        for n in list(nt.nodes):
            if n.type not in _KEEP_TYPES:
                nt.nodes.remove(n)
        for l in list(nt.links):
            nt.links.remove(l)

    for name in params.get("remove_nodes") or []:
        n = nt.nodes.get(name)
        if n is None:
            raise HandlerError("Silinecek node bulunamadı: '%s'" % name)
        nt.nodes.remove(n)

    if params.get("interface"):
        if not hasattr(nt, "interface"):
            raise HandlerError("Bu ağaç türü arayüz soketlerini desteklemiyor.")
        existing = {(it.name, it.in_out) for it in nt.interface.items_tree if getattr(it, "item_type", "") == "SOCKET"}
        for spec in params["interface"]:
            key = (spec["name"], spec.get("in_out", "INPUT"))
            if key in existing:
                continue
            item = nt.interface.new_socket(spec["name"], in_out=key[1],
                                           socket_type=spec.get("socket_type", "NodeSocketFloat"))
            for attr in ("default_value", "min_value", "max_value"):
                if attr in spec and hasattr(item, attr):
                    try:
                        setattr(item, attr, spec[attr])
                    except (TypeError, ValueError) as exc:
                        raise HandlerError("Arayüz soketi '%s.%s': %s" % (spec["name"], attr, exc))

    created, placed = [], []
    for spec in params.get("nodes") or []:
        nname = spec["name"]
        node = nt.nodes.get(nname)
        ntype = spec.get("type")
        if node is None:
            if not ntype:
                raise HandlerError("Yeni node '%s' için 'type' gerekli (örn. ShaderNodeTexNoise)." % nname)
            _check_node_type(ntype)
            try:
                node = nt.nodes.new(ntype)
            except RuntimeError as exc:
                raise HandlerError("Node türü oluşturulamadı '%s': %s" % (ntype, exc))
            node.name = nname
            created.append(node)
        elif ntype and node.bl_idname != ntype:
            raise HandlerError("'%s' zaten var ve türü %s (istenen %s)." % (nname, node.bl_idname, ntype))
        _check_node_type(node.bl_idname)
        if "label" in spec:
            node.label = spec["label"]
        if "location" in spec:
            node.location = (float(spec["location"][0]), float(spec["location"][1]))
            placed.append(node)
        props = dict(spec.get("properties") or {})
        colorspace = props.pop("colorspace", None)
        for k, v in props.items():
            if k == "image" and isinstance(v, str) and v.lower().endswith(_IMAGE_EXTS):
                # a workspace image path: load it (jail-checked) instead of requiring a loaded image name
                from . import handlers_interior
                img, _rel = handlers_interior.load_image(v, ctx, non_color=(colorspace == "Non-Color"))
                node.image = img
            elif k in ("node_tree",) and isinstance(v, str):
                ng = bpy.data.node_groups.get(v)
                if ng is None:
                    raise HandlerError("Node grubu bulunamadı: '%s'" % v)
                node.node_tree = ng
            else:
                H._assign_rna_prop(node, k, v)
        if colorspace and getattr(node, "image", None) is not None:
            try:
                node.image.colorspace_settings.name = colorspace
            except TypeError as exc:
                raise HandlerError("Geçersiz colorspace '%s': %s" % (colorspace, exc))
        for k, v in (spec.get("inputs") or {}).items():
            key = int(k) if isinstance(k, str) and k.isdigit() else k
            _set_socket_value(_find_socket(node.inputs, key, node, "giriş"), v, node)

    for name, specs in (("remove_links", params.get("remove_links") or []), ("links", params.get("links") or [])):
        for spec in specs:
            fn = nt.nodes.get(spec["from_node"])
            tn = nt.nodes.get(spec["to_node"])
            if fn is None or tn is None:
                raise HandlerError("Bağlantı node'u bulunamadı: %s -> %s" % (spec["from_node"], spec["to_node"]))
            fs = _find_socket(fn.outputs, spec.get("from_socket", 0), fn, "çıkış")
            ts = _find_socket(tn.inputs, spec.get("to_socket", 0), tn, "giriş")
            if name == "links":
                nt.links.new(fs, ts)
            else:
                for l in list(nt.links):
                    if l.from_socket == fs and l.to_socket == ts:
                        nt.links.remove(l)

    _auto_layout(nt, [n for n in created if n not in placed])

    mod = holder.get("modifier")
    set_inputs = {}
    if mod is not None and params.get("modifier_inputs"):
        items = {it.name: it for it in nt.interface.items_tree
                 if getattr(it, "item_type", "") == "SOCKET" and it.in_out == "INPUT"}
        for k, v in params["modifier_inputs"].items():
            it = items.get(k)
            if it is None:
                raise HandlerError("Node grubunda '%s' girişi yok. Mevcut: %s" % (k, ", ".join(items)))
            if isinstance(v, str) and it.socket_type in ("NodeSocketObject", "NodeSocketMaterial",
                                                         "NodeSocketCollection", "NodeSocketImage"):
                v = H._resolve_pointer(it.socket_type.replace("NodeSocket", ""), v)
            elif it.socket_type == "NodeSocketColor":
                v = H._parse_color(v, with_alpha=True)
            try:
                _set_gn_modifier_input(mod, it.identifier, v)
            except (TypeError, ValueError, AttributeError) as exc:
                raise HandlerError("Modifier girişi '%s' ayarlanamadı: %s" % (k, exc))
            set_inputs[k] = H._serialize_rna_value(v)
        holder["object"].update_tag()

    assigned = []
    mat = holder.get("material")
    if mat is not None:
        for oname in params.get("assign_to") or []:
            o = H._get_object(oname)
            if not hasattr(o.data, "materials"):
                raise HandlerError("'%s' materyal desteklemiyor." % oname)
            o.data.materials.clear()
            o.data.materials.append(mat)
            assigned.append(o.name)

    bpy.context.view_layer.update()
    out = {"tree": nt.name, "created_nodes": [n.name for n in created], "node_count": len(nt.nodes),
           "link_count": len(nt.links)}
    if assigned:
        out["assigned_to"] = assigned
    if set_inputs:
        out["modifier_inputs"] = set_inputs
    if params.get("return_graph"):
        out["graph"] = _inspect_tree(nt)
    # Warn about invalid links (type mismatch etc.)
    bad = [("%s.%s -> %s.%s" % (l.from_node.name, l.from_socket.name, l.to_node.name, l.to_socket.name))
           for l in nt.links if not l.is_valid]
    if bad:
        out["invalid_links"] = bad
    return out


# --------------------------------------------------------------------------
# constraint
# --------------------------------------------------------------------------

def cmd_constraint(params, ctx):
    obj = H._get_object(params["object"])
    action = params["action"]

    def listing():
        return [{"name": c.name, "type": c.type, "mute": c.mute,
                 "target": c.target.name if getattr(c, "target", None) else None} for c in obj.constraints]

    if action == "list":
        return {"object": obj.name, "constraints": listing()}
    if action == "describe":
        ctype = params.get("constraint_type")
        if not ctype:
            raise HandlerError("'describe' için 'constraint_type' gerekli.")
        try:
            tmp = obj.constraints.new(ctype)
        except TypeError as exc:
            raise HandlerError("Geçersiz constraint_type '%s': %s" % (ctype, exc))
        try:
            base = set(bpy.types.Constraint.bl_rna.properties.keys())
            return {"constraint_type": ctype,
                    "properties": H._describe_struct(tmp, skip=base, writable_only=True)["properties"]}
        finally:
            obj.constraints.remove(tmp)
    H._push_undo("constraint:" + action)
    if action == "clear":
        for c in list(obj.constraints):
            obj.constraints.remove(c)
        return {"object": obj.name, "constraints": []}
    if action == "add":
        ctype = params.get("constraint_type")
        if not ctype:
            raise HandlerError("'add' için 'constraint_type' gerekli (TRACK_TO, COPY_LOCATION, CHILD_OF ...).")
        try:
            con = obj.constraints.new(ctype)
        except TypeError as exc:
            raise HandlerError("Geçersiz constraint_type '%s': %s" % (ctype, exc))
        if params.get("name"):
            con.name = params["name"]
        if ctype in ("TRACK_TO",) and "properties" not in params:
            con.track_axis, con.up_axis = "TRACK_NEGATIVE_Z", "UP_Y"
    else:
        con = obj.constraints.get(params.get("name") or "")
        if con is None:
            raise HandlerError("Constraint bulunamadı: '%s'" % params.get("name"))
        if action == "remove":
            obj.constraints.remove(con)
            return {"object": obj.name, "constraints": listing()}
        if action != "update":
            raise HandlerError("Bilinmeyen işlem: %s" % action)
    props = dict(params.get("properties") or {})
    if "target" in props and con.type == "TRACK_TO" and action == "add":
        con.track_axis, con.up_axis = "TRACK_NEGATIVE_Z", "UP_Y"
    for k, v in props.items():
        H._assign_rna_prop(con, k, v)
    bpy.context.view_layer.update()
    return {"object": obj.name, "constraint": con.name, "type": con.type, "constraints": listing()}


# --------------------------------------------------------------------------
# lighting_preset
# --------------------------------------------------------------------------

def _make_area(name, col, loc, target, energy, size, color=(1, 1, 1), shape="DISK"):
    lt = bpy.data.lights.new(name, type="AREA")
    lt.energy = energy
    lt.size = size
    if hasattr(lt, "shape"):
        lt.shape = shape
    lt.color = color
    obj = bpy.data.objects.new(name, lt)
    col.objects.link(obj)
    obj.location = loc
    H._look_at(obj, target)
    return obj


def _auto_light_targets(scene):
    """Visible geometry minus 'ground-like' objects (flat planes) and scatter copies,
    so a big floor does not blow up the light rig."""
    cands = [o for o in scene.objects if o.type in ("MESH", "CURVE", "FONT", "META", "SURFACE")
             and o.visible_get() and not o.hide_render]
    hero = []
    for o in cands:
        dims = sorted(o.dimensions)
        flat = dims[2] > 0 and dims[0] < 0.03 * dims[2]
        helper = any(c.name.startswith(("Scatter_", "MCP_Lighting")) for c in o.users_collection)
        if not flat and not helper:
            hero.append(o)
    return hero or [o for o in cands if not any(c.name == "MCP_Lighting" for c in o.users_collection)] or cands


def cmd_lighting_preset(params, ctx):
    H._push_undo("lighting_preset")
    scene = bpy.context.scene
    preset = params["preset"]
    mult = float(params.get("intensity", 1.0))
    names = params.get("target_objects")
    bpy.context.view_layer.update()
    if names:
        objs = H._with_children([H._get_object(n) for n in names])
        objs = [o for o in objs if o.type not in ("EMPTY", "LIGHT", "CAMERA")] or objs
    else:
        objs = _auto_light_targets(scene)
    mn, mx = H._combined_bbox(objs) if objs else (mathutils.Vector((-1, -1, 0)), mathutils.Vector((1, 1, 2)))
    center = (mn + mx) * 0.5
    radius = max((mx - mn).length * 0.5, 0.5)

    col = bpy.data.collections.get("MCP_Lighting")
    if col is None:
        col = bpy.data.collections.new("MCP_Lighting")
        scene.collection.children.link(col)
    for o in list(col.objects):
        data = o.data
        bpy.data.objects.remove(o, do_unlink=True)
        if data is not None and data.users == 0:
            if isinstance(data, bpy.types.Light):
                bpy.data.lights.remove(data)
            elif isinstance(data, bpy.types.Mesh):
                bpy.data.meshes.remove(data)
    if params.get("remove_other_lights"):
        for o in list(scene.objects):
            if o.type == "LIGHT":
                bpy.data.objects.remove(o, do_unlink=True)

    if preset == "interior":
        # Lights go INSIDE the room (the other presets orbit the subject and would end up behind the walls).
        from . import handlers_interior
        made, world_params, info = handlers_interior.interior_lighting(params, ctx, col, mult)
        if params.get("set_world", True):
            H.cmd_set_world(world_params, ctx)
        bpy.context.view_layer.update()
        out = {"preset": preset, "lights": [{"name": o.name, "type": o.data.type, "energy": round(o.data.energy, 2),
                                             "location": H._round_vec(o.location, 3)} for o in made],
               "world": world_params["mode"] if params.get("set_world", True) else None}
        out.update({k: v for k, v in info.items() if v is not None})
        return out

    if scene.camera is not None:
        c = scene.camera.matrix_world.to_translation() - center
        az0 = math.atan2(c.y, c.x)
    else:
        az0 = math.radians(-90.0)

    def at(az_deg, el_deg, dist):
        az = az0 + math.radians(az_deg)
        el = math.radians(el_deg)
        return center + mathutils.Vector((math.cos(el) * math.cos(az), math.cos(el) * math.sin(az), math.sin(el))) * dist

    d = radius * 3.0
    k = (d / 3.0) ** 2 * mult  # inverse-square compensation
    made = []
    warm, cool = (1.0, 0.93, 0.85), (0.85, 0.92, 1.0)
    world_params = None

    if preset == "three_point":
        made.append(_make_area("MCP_Key", col, at(45, 35, d), center, 85 * k, radius * 1.5, warm))
        made.append(_make_area("MCP_Fill", col, at(-60, 15, d * 1.2), center, 25 * k, radius * 2.5, cool))
        made.append(_make_area("MCP_Rim", col, at(160, 45, d), center, 65 * k, radius * 1.0))
        world_params = {"mode": "color", "color": [0.02, 0.02, 0.025], "strength": 1.0}
    elif preset == "studio":
        made.append(_make_area("MCP_Softbox_L", col, at(50, 30, d), center, 80 * k, radius * 3.0, shape="SQUARE"))
        made.append(_make_area("MCP_Softbox_R", col, at(-50, 25, d), center, 30 * k, radius * 3.0, shape="SQUARE"))
        made.append(_make_area("MCP_Top", col, center + mathutils.Vector((0, 0, d)), center, 35 * k, radius * 4.0, shape="SQUARE"))
        world_params = {"mode": "color", "color": [0.18, 0.18, 0.19], "strength": 0.3}
    elif preset == "outdoor":
        sun = bpy.data.lights.new("MCP_Sun", type="SUN")
        sun.energy = 3.0 * mult
        sun.angle = math.radians(2.0)
        sun.color = (1.0, 0.95, 0.88)
        so = bpy.data.objects.new("MCP_Sun", sun)
        col.objects.link(so)
        so.location = at(30, float(params.get("sun_elevation", 40.0)), d)
        H._look_at(so, center)
        made.append(so)
        # the Sun lamp provides the direct light, so the sky only adds soft ambient (its own sun disc is turned off)
        world_params = {"mode": "sky", "strength": 0.8, "sun_disc": False,
                        "sun_elevation": float(params.get("sun_elevation", 40.0)),
                        "sun_rotation": math.degrees(az0 + math.radians(30))}
    elif preset == "dramatic":
        sp = bpy.data.lights.new("MCP_Spot", type="SPOT")
        sp.energy = 750 * k
        sp.spot_size = math.radians(40)
        sp.spot_blend = 0.4
        sp.shadow_soft_size = radius * 0.1
        sp.color = warm
        so = bpy.data.objects.new("MCP_Spot", sp)
        col.objects.link(so)
        so.location = at(80, 55, d)
        H._look_at(so, center)
        made.append(so)
        made.append(_make_area("MCP_Rim", col, at(190, 30, d), center, 120 * k, radius * 0.6, (0.6, 0.75, 1.0)))
        world_params = {"mode": "color", "color": [0.003, 0.003, 0.005], "strength": 1.0}
    elif preset == "night":
        moon = bpy.data.lights.new("MCP_Moon", type="SUN")
        moon.energy = 0.25 * mult
        moon.color = (0.6, 0.7, 1.0)
        mo = bpy.data.objects.new("MCP_Moon", moon)
        col.objects.link(mo)
        mo.location = at(-30, 50, d)
        H._look_at(mo, center)
        made.append(mo)
        made.append(_make_area("MCP_Practical", col, at(40, 10, d * 0.6), center, 20 * k, radius * 0.4, (1.0, 0.7, 0.4)))
        world_params = {"mode": "color", "color": [0.005, 0.008, 0.02], "strength": 1.0}
    else:
        raise HandlerError("Bilinmeyen preset: %s" % preset)

    if params.get("set_world", True) and world_params:
        H.cmd_set_world(world_params, ctx)
    backdrop = None
    if params.get("backdrop"):
        backdrop = _make_backdrop(col, mn, mx, center, radius, az0, params.get("backdrop_color"))
    bpy.context.view_layer.update()
    out = {"preset": preset, "lights": [{"name": o.name, "type": o.data.type, "energy": round(o.data.energy, 2),
                                         "location": H._round_vec(o.location, 3)} for o in made],
           "target_center": H._round_vec(center, 3), "target_radius": round(radius, 3),
           "world": world_params["mode"] if (world_params and params.get("set_world", True)) else None}
    if backdrop is not None:
        out["backdrop"] = backdrop.name
    return out


def _make_backdrop(col, mn, mx, center, radius, az0, color):
    """Seamless studio backdrop (cyclorama): floor that curves up into a back wall,
    placed under the subject and behind it as seen from the camera."""
    r = radius
    depth_front, depth_back, height, half_w = r * 5.0, r * 2.5, r * 5.0, r * 7.0
    curve_r = min(r * 1.5, depth_back * 0.9)
    profile = [(-depth_front, 0.0), (depth_back - curve_r, 0.0)]
    steps = 12
    for i in range(1, steps + 1):
        a = (math.pi / 2.0) * i / steps
        profile.append((depth_back - curve_r + curve_r * math.sin(a), curve_r - curve_r * math.cos(a)))
    profile.append((depth_back, height))
    verts, faces = [], []
    for (d, z) in profile:
        verts.append((-half_w, d, z))
        verts.append((half_w, d, z))
    for i in range(len(profile) - 1):
        a = i * 2
        faces.append((a, a + 1, a + 3, a + 2))
    me = bpy.data.meshes.new("MCP_Backdrop")
    me.from_pydata(verts, [], faces)
    me.update()
    for p in me.polygons:
        p.use_smooth = True
    obj = bpy.data.objects.new("MCP_Backdrop", me)
    col.objects.link(obj)
    # local +Y is "away from the camera": rotate so the wall is opposite the camera azimuth
    obj.rotation_euler = (0.0, 0.0, az0 + math.pi / 2.0)
    obj.location = (center.x, center.y, mn.z - 1e-4)
    mat = bpy.data.materials.get("MCP_Backdrop") or bpy.data.materials.new("MCP_Backdrop")
    mat.use_nodes = True
    bsdf = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is not None:
        H._set_bsdf_input(bsdf, ("Base Color",), H._parse_color(color if color is not None else [0.8, 0.8, 0.8]))
        H._set_bsdf_input(bsdf, ("Roughness",), 0.6)
    me.materials.append(mat)
    return obj


# --------------------------------------------------------------------------
# scatter
# --------------------------------------------------------------------------

def _surface_sampler(obj):
    deps = bpy.context.evaluated_depsgraph_get()
    ev = obj.evaluated_get(deps)
    me = ev.to_mesh()
    try:
        mw = obj.matrix_world
        nm = mw.to_3x3().inverted_safe().transposed()
        me.calc_loop_triangles()
        tris, cum, total = [], [], 0.0
        for t in me.loop_triangles:
            a, b, c = (mw @ me.vertices[i].co for i in t.vertices)
            area = ((b - a).cross(c - a)).length * 0.5
            if area <= 1e-12:
                continue
            n = (nm @ t.normal).normalized()
            total += area
            tris.append((a, b, c, n))
            cum.append(total)
    finally:
        ev.to_mesh_clear()
    if not tris:
        raise HandlerError("'%s' yüzeyinde örneklenecek üçgen yok." % obj.name)
    return tris, cum, total


def cmd_scatter(params, ctx):
    src = H._get_object(params["source"])
    count = int(params.get("count", 50))
    rng = random.Random(int(params.get("seed", 0)))
    smin = float(params.get("scale_min", 1.0))
    smax = float(params.get("scale_max", 1.0))
    if smax < smin:
        smin, smax = smax, smin
    rot_rand = H._vec3(params.get("rotation_random"), (0.0, 0.0, 360.0))
    min_dist = float(params.get("min_distance", 0.0))
    align = bool(params.get("align_to_normal", False))
    max_slope = params.get("max_slope")
    H._push_undo("scatter")

    sampler = None
    if params.get("surface"):
        surf = H._get_object(params["surface"])
        if surf.type not in ("MESH", "CURVE", "FONT", "SURFACE", "META"):
            raise HandlerError("Yüzey nesnesi geometri içermeli.")
        tris, cum, total = _surface_sampler(surf)

        def sampler():
            r = rng.uniform(0.0, total)
            a, b, c, n = tris[min(bisect.bisect_left(cum, r), len(tris) - 1)]
            u, v = rng.random(), rng.random()
            if u + v > 1.0:
                u, v = 1.0 - u, 1.0 - v
            return a + (b - a) * u + (c - a) * v, n
    else:
        mn = H._vec3(params.get("region_min"), (-5.0, -5.0, 0.0))
        mx = H._vec3(params.get("region_max"), (5.0, 5.0, 0.0))

        def sampler():
            return mathutils.Vector((rng.uniform(mn.x, mx.x), rng.uniform(mn.y, mx.y), rng.uniform(mn.z, mx.z))), \
                mathutils.Vector((0.0, 0.0, 1.0))

    col_name = params.get("collection") or ("Scatter_" + src.name)
    col = H._ensure_collection(col_name)
    linked = bool(params.get("linked", True))
    cell = min_dist if min_dist > 0 else None
    grid = {}
    points = []
    tries = 0
    max_tries = count * 40
    while len(points) < count and tries < max_tries:
        tries += 1
        p, n = sampler()
        if max_slope is not None and math.degrees(math.acos(max(-1.0, min(1.0, n.z)))) > float(max_slope):
            continue
        if cell:
            key = (int(math.floor(p.x / cell)), int(math.floor(p.y / cell)), int(math.floor(p.z / cell)))
            ok = True
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        for q in grid.get((key[0] + dx, key[1] + dy, key[2] + dz), ()):
                            if (q - p).length < min_dist:
                                ok = False
                                break
                        if not ok:
                            break
                    if not ok:
                        break
                if not ok:
                    break
            if not ok:
                continue
            grid.setdefault(key, []).append(p)
        points.append((p, n))

    offset_z = float(params.get("offset_z", 0.0))
    with_children = bool(params.get("include_children", True))
    created = []
    for i, (p, n) in enumerate(points):
        o, kids = H._copy_hierarchy(src, linked, with_children)
        for c in [o] + kids:
            for uc in list(c.users_collection):
                uc.objects.unlink(c)
            col.objects.link(c)
        o.animation_data_clear()
        o.parent = None
        o.name = "%s_sc%03d" % (src.name, i + 1)
        s = rng.uniform(smin, smax)
        o.scale = src.scale * s
        spin = mathutils.Euler((math.radians(rng.uniform(-rot_rand.x, rot_rand.x) * 0.5),
                                math.radians(rng.uniform(-rot_rand.y, rot_rand.y) * 0.5),
                                math.radians(rng.uniform(0.0, rot_rand.z))), "XYZ").to_quaternion()
        base = mathutils.Vector((0, 0, 1)).rotation_difference(n) if align else mathutils.Quaternion()
        q = base @ spin @ src.rotation_euler.to_quaternion()
        o.rotation_mode = "XYZ"
        o.rotation_euler = q.to_euler("XYZ")
        o.location = p + (n if align else mathutils.Vector((0, 0, 1))) * offset_z
        created.append(o)
    if params.get("hide_source"):
        for s in [src] + (list(src.children_recursive) if with_children else []):
            s.hide_viewport = True
            s.hide_render = True
    bpy.context.view_layer.update()
    return {"source": src.name, "collection": col.name, "created": len(created), "requested": count,
            "note": None if len(created) == count else "min_distance/max_slope nedeniyle daha az nokta yerleşti."}


# --------------------------------------------------------------------------
# uv_unwrap
# --------------------------------------------------------------------------

def _box_project(objs, cube_size=1.0, world=False, tile=1.0):
    """Box (cube) UV projection. world=True projects WORLD coordinates so 1 UV unit = 'tile' metres on
    every object regardless of its scale/rotation: image textures tile at real-world size."""
    for o in objs:
        if o.type != "MESH":
            continue
        me = o.data
        bm = bmesh.new()
        try:
            bm.from_mesh(me)
            uv = bm.loops.layers.uv.active or bm.loops.layers.uv.new("UVMap")
            s = 1.0 / max(cube_size, 1e-6)
            mw = o.matrix_world
            nmat = mw.to_3x3().inverted_safe().transposed()
            ws = 1.0 / max(tile, 1e-6)
            for f in bm.faces:
                n = (nmat @ f.normal) if world else f.normal
                ax = max(range(3), key=lambda i: abs(n[i]))
                for loop in f.loops:
                    co = (mw @ loop.vert.co) if world else loop.vert.co
                    if ax == 0:
                        u, v = co.y, co.z
                    elif ax == 1:
                        u, v = co.x, co.z
                    else:
                        u, v = co.x, co.y
                    if world:
                        # mirror on the negative-facing side so text/patterns are not reversed
                        if (ax == 0 and n[0] < 0) or (ax == 1 and n[1] > 0):
                            u = -u
                        loop[uv].uv = (u * ws, v * ws)
                    else:
                        loop[uv].uv = (u * s * 0.5 + 0.5, v * s * 0.5 + 0.5)
            bm.to_mesh(me)
            me.update()
        finally:
            bm.free()


def _uv_ops(objs, method, params):
    """Use Blender's own unwrap operators inside a temporary Edit Mode."""
    view_layer = bpy.context.view_layer
    prev_active = view_layer.objects.active
    prev_sel = [o for o in view_layer.objects if o.select_get()]
    H._select_only(objs, active=objs[0])
    win = bpy.context.window_manager.windows[0] if (bpy.context.window_manager and bpy.context.window_manager.windows) else None
    override = {"active_object": objs[0], "object": objs[0], "selected_objects": objs,
                "selected_editable_objects": objs, "edit_object": objs[0]}
    if win is not None:
        override["window"] = win
    try:
        with bpy.context.temp_override(**override):
            bpy.ops.object.mode_set(mode="EDIT")
            try:
                bpy.ops.mesh.reveal()
                bpy.ops.mesh.select_all(action="SELECT")
                margin = float(params.get("island_margin", 0.02))
                if method == "smart_project":
                    bpy.ops.uv.smart_project(angle_limit=math.radians(float(params.get("angle_limit", 66.0))),
                                             island_margin=margin)
                elif method == "unwrap":
                    bpy.ops.uv.unwrap(method="ANGLE_BASED", margin=margin)
                elif method == "cylinder_project":
                    bpy.ops.uv.cylinder_project()
                elif method == "sphere_project":
                    bpy.ops.uv.sphere_project()
            finally:
                bpy.ops.object.mode_set(mode="OBJECT")
    finally:
        H._select_only(prev_sel, active=prev_active)


def cmd_uv_unwrap(params, ctx):
    objs = [H._get_object(n) for n in params["objects"]]
    objs = [o for o in objs if o.type == "MESH"]
    if not objs:
        raise HandlerError("UV açmak için en az bir MESH nesnesi gerekli.")
    H._push_undo("uv_unwrap")
    method = params.get("method", "smart_project")
    used = method
    if method == "cube_project":
        _box_project(objs, float(params.get("cube_size", 1.0)))
    elif method == "world_box":
        tile = float(params.get("tile_size_m", 1.0))
        _box_project(objs, world=True, tile=tile)
        used = "world_box (1 UV birimi = %g m)" % tile
    else:
        try:
            _uv_ops(objs, method, params)
        except (RuntimeError, AttributeError) as exc:
            if method != "smart_project":
                raise HandlerError("UV açma başarısız (%s): %s" % (method, exc))
            _box_project(objs, float(params.get("cube_size", 1.0)))
            used = "cube_project (yedek: %s)" % str(exc).splitlines()[0][:120]
    return {"objects": [o.name for o in objs], "method": used,
            "uv_layers": {o.name: [u.name for u in o.data.uv_layers] for o in objs}}


# --------------------------------------------------------------------------
# batch
# --------------------------------------------------------------------------

_BATCH_FORBIDDEN = {"batch"}


_BATCH_KEEP_RESULT = {"status", "get_scene_info", "get_object_info", "get_property", "list_workspace", "measure",
                      "scene_audit", "render", "render_settings"}
_BATCH_KEEP_ACTIONS = {"inspect", "list", "describe", "describe_nodes", "search_nodes"}


def _compact_result(cmd, args, res):
    """Keep batch answers small: full results only for read/inspect steps; for mutating
    steps just the names the agent needs for follow-up calls."""
    if cmd in _BATCH_KEEP_RESULT or args.get("action") in _BATCH_KEEP_ACTIONS or not isinstance(res, dict):
        return res
    keep = {}
    for key in ("name", "created", "deleted", "not_found", "material", "camera", "collection", "note", "invalid_links",
                "warning", "moved"):
        if key in res and res[key] not in (None, [], ""):
            keep[key] = res[key]
    return keep


def cmd_batch(params, ctx):
    commands = params["commands"]
    stop = bool(params.get("stop_on_error", True))
    verbose = bool(params.get("verbose", False))
    results, images = [], []
    ok_count = 0
    for i, item in enumerate(commands):
        cmd = item.get("tool", "")
        if cmd.startswith("blender_"):
            cmd = cmd[len("blender_"):]
        args = item.get("args") or {}
        handler = H.HANDLERS.get(cmd)
        if handler is None or cmd in _BATCH_FORBIDDEN:
            entry = {"index": i, "tool": cmd, "ok": False, "error": "Bilinmeyen veya toplu işte izin verilmeyen araç."}
        else:
            try:
                res = handler(args, ctx)
                if isinstance(res, dict) and res.get("images"):
                    images.extend(res.pop("images"))
                entry = {"index": i, "tool": cmd, "ok": True}
                shown = res if verbose else _compact_result(cmd, args, res)
                if shown:
                    entry["result"] = shown
                ok_count += 1
            except (HandlerError, path_jail.PathJailError) as exc:
                entry = {"index": i, "tool": cmd, "ok": False, "error": str(exc)}
                if getattr(exc, "details", None):
                    entry["details"] = exc.details
            except Exception as exc:  # noqa: BLE001 - keep the results of the steps already applied
                tb = traceback.format_exc().strip().splitlines()
                entry = {"index": i, "tool": cmd, "ok": False, "error": "Beklenmeyen hata: %s" % exc,
                         "details": "\n".join(tb[-6:])}
        results.append(entry)
        if not entry["ok"] and stop:
            break
    if H._PENDING_UNDO:
        H._push_undo("batch (%d adım)" % len(results))  # the whole batch is ONE undo step
    out = {"completed": ok_count, "total": len(commands), "results": results}
    failed = bool(results) and not results[-1]["ok"]
    if failed and stop and len(results) < len(commands):
        out["note"] = ("Adım %d başarısız oldu; sonraki %d adım ÇALIŞTIRILMADI. Önceki adımlar uygulandı - "
                       "hatayı düzeltip yalnızca kalan adımları gönderin."
                       % (len(results) - 1, len(commands) - len(results)))
    shot = params.get("screenshot_after")
    if shot and not (failed and stop):
        # Build + look in ONE round trip.
        shot_args = dict(shot) if isinstance(shot, dict) else {}
        try:
            res = H.cmd_viewport_screenshot(shot_args, ctx)
            images.extend(res.pop("images", []))
            out["screenshot"] = {k: res[k] for k in ("views", "shading", "sizes") if k in res}
        except HandlerError as exc:
            out["screenshot_error"] = str(exc)
    if images:
        out["images"] = images[:6]
    return out


HANDLERS = {
    "create_mesh": cmd_create_mesh,
    "edit_mesh": cmd_edit_mesh,
    "node_graph": cmd_node_graph,
    "constraint": cmd_constraint,
    "lighting_preset": cmd_lighting_preset,
    "scatter": cmd_scatter,
    "uv_unwrap": cmd_uv_unwrap,
    "batch": cmd_batch,
}
