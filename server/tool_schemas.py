"""
MCP tool definitions for the Secure Blender MCP server.

Each tool maps 1:1 to a command implemented by the Blender add-on
(addon/secure_mcp_bridge/handlers.py). The tool name minus the "blender_"
prefix is the command name.

Arguments are validated twice: here (JSON-schema subset, see schema_check.py)
and again inside Blender (never trust the wire).
"""

VEC3 = {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3}
COLOR = {
    "description": "[r,g,b] lineer 0-1 veya '#RRGGBB'.",
    "anyOf": [
        {"type": "array", "items": {"type": "number", "minimum": 0}, "minItems": 3, "maxItems": 4},
        {"type": "string", "pattern": "^#?[0-9a-fA-F]{6}$"},
    ],
}
NAME = {"type": "string", "minLength": 1, "maxLength": 255}
NAMES = {"type": "array", "items": NAME, "minItems": 1, "maxItems": 1000}
FILENAME = {
    "type": "string", "minLength": 1, "maxLength": 240,
    "description": "Çalışma klasörüne göreli yol (örn. 'renders/sahne.png').",
}


def _obj(props, required=None, desc=None):
    schema = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = required
    if desc:
        schema["description"] = desc
    return schema


def _tool(name, title, description, props, required=None, read_only=False,
          destructive=False, idempotent=False, timeout=60.0):
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": _obj(props, required),
        "annotations": {
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "idempotentHint": idempotent,
            "openWorldHint": False,
        },
        "_timeout": timeout,
    }


TOOLS = [
    _tool(
        "blender_status", "Blender durumu",
        "Blender köprüsünün bağlı olup olmadığını kontrol eder; Blender sürümü, açık dosya, sahne, "
        "Python çalıştırma modu ve çalışma klasörünü döndürür. Önce bunu çağırın.",
        {}, read_only=True, idempotent=True, timeout=15.0),

    _tool(
        "blender_get_scene_info", "Sahne bilgisi",
        "Aktif sahnenin özetini döndürür: tür sayıları, nesneler (ad, tür, konum, dünya uzayında bbox_min/bbox_max, "
        "materyaller), koleksiyon ağacı, kamera, render motoru. detail: 'names' (sadece adlar, en ucuz), 'brief' "
        "(varsayılan) veya 'full' (dönüş/ölçek/boyut/koleksiyon/modifier dahil).",
        {
            "detail": {"type": "string", "enum": ["names", "brief", "full"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 5000, "description": "Sayfa başına nesne (varsayılan 100)."},
            "offset": {"type": "integer", "minimum": 0, "description": "Sayfalama: önceki yanıttaki next_offset."},
            "object_type": {"type": "string", "description": "Sadece bu türdeki nesneler (MESH, CAMERA, LIGHT, EMPTY, CURVE, FONT ...)."},
            "collection": {"type": "string", "description": "Sadece bu koleksiyondaki nesneler."},
            "name_contains": {"type": "string", "description": "Ad filtresi (büyük/küçük harf duyarsız)."},
        }, read_only=True, idempotent=True),

    _tool(
        "blender_get_object_info", "Nesne ayrıntıları",
        "Tek bir nesnenin ayrıntılı bilgisini döndürür: dönüşümler, dünya bounding box, mesh istatistikleri, "
        "materyaller, modifier'lar, constraint'ler, animasyon, ışık/kamera ayarları, özel özellikler.",
        {
            "name": NAME,
            "include_geometry": {"type": "boolean", "description": "Mesh köşe koordinatlarını ve yüz indekslerini de döndür (edit_mesh select_faces için)."},
            "geometry_limit": {"type": "integer", "minimum": 1, "maximum": 50000, "description": "En fazla köşe/yüz (varsayılan 2000)."},
            "geometry_space": {"type": "string", "enum": ["local", "world"]},
        }, required=["name"], read_only=True, idempotent=True),

    _tool(
        "blender_create_object", "Nesne oluştur",
        "Yeni nesne oluşturur. Türler: cube, plane, uv_sphere, ico_sphere, cylinder, cone, torus, circle, grid, "
        "monkey (mesh); empty; camera; light; text; curve (points ile poly/bezier eğri). Açılar DERECE cinsindendir. "
        "Mesh'ler UV haritasıyla oluşturulur. Oluşan nesne seçili ve aktif yapılır.",
        {
            "kind": {"type": "string", "enum": ["cube", "plane", "uv_sphere", "ico_sphere", "cylinder", "cone", "torus",
                                                "circle", "grid", "monkey", "empty", "camera", "light", "text", "curve"]},
            "name": NAME,
            "location": VEC3, "rotation": dict(VEC3, description="Euler XYZ, derece."), "scale": VEC3,
            "size": {"type": "number", "exclusiveMinimum": 0, "description": "cube/plane/grid/monkey/empty/text boyutu (varsayılan 2 / 1)."},
            "radius": {"type": "number", "exclusiveMinimum": 0, "description": "Küre/silindir/koni/daire yarıçapı (varsayılan 1)."},
            "radius_top": {"type": "number", "minimum": 0, "description": "Koni üst yarıçapı (varsayılan 0)."},
            "depth": {"type": "number", "exclusiveMinimum": 0, "description": "Silindir/koni yüksekliği (varsayılan 2)."},
            "segments": {"type": "integer", "minimum": 3, "maximum": 1024, "description": "Çevre segment sayısı."},
            "rings": {"type": "integer", "minimum": 2, "maximum": 1024, "description": "UV küre halka sayısı / torus minör segment."},
            "subdivisions": {"type": "integer", "minimum": 1, "maximum": 8, "description": "Ico küre alt bölümleri / grid bölümleri."},
            "major_radius": {"type": "number", "exclusiveMinimum": 0}, "minor_radius": {"type": "number", "exclusiveMinimum": 0},
            "fill": {"type": "boolean", "description": "Daire/eğri için dolgu (varsayılan circle: true)."},
            "smooth": {"type": "boolean", "description": "Yumuşak gölgeleme uygula."},
            "collection": {"type": "string", "description": "Hedef koleksiyon (yoksa oluşturulur). Varsayılan: sahne kök koleksiyonu."},
            "parent": dict(NAME, description="Ebeveyn nesne; verilen konum DÜNYA uzayında kalır."),
            "light_type": {"type": "string", "enum": ["POINT", "SUN", "SPOT", "AREA"]},
            "energy": {"type": "number", "minimum": 0, "description": "Işık gücü (W, güneş için W/m²)."},
            "color": COLOR,
            "light_size": {"type": "number", "minimum": 0, "description": "Işık yarıçapı/alan ışık boyutu (yumuşak gölge)."},
            "spot_angle": {"type": "number", "minimum": 1, "maximum": 180, "description": "Spot konisi açısı (derece)."},
            "lens": {"type": "number", "minimum": 1, "maximum": 5000, "description": "Kamera odak uzunluğu (mm)."},
            "look_at": dict(VEC3, description="Nesneyi bu noktaya baktır (kamera/ışık için kullanışlı)."),
            "set_active_camera": {"type": "boolean", "description": "Kamera ise sahnenin aktif kamerası yap (varsayılan true)."},
            "text": {"type": "string", "maxLength": 10000, "description": "text türü için metin."},
            "extrude": {"type": "number", "minimum": 0, "description": "text/curve ekstrüzyon derinliği."},
            "bevel_depth": {"type": "number", "minimum": 0, "description": "curve için boru kalınlığı (yarıçap)."},
            "points": {"type": "array", "items": VEC3, "minItems": 2, "maxItems": 10000, "description": "curve noktaları."},
            "curve_type": {"type": "string", "enum": ["POLY", "BEZIER"], "description": "Eğri türü (varsayılan BEZIER, otomatik tutamaçlar)."},
            "cyclic": {"type": "boolean"},
            "empty_display": {"type": "string", "enum": ["PLAIN_AXES", "ARROWS", "SINGLE_ARROW", "CIRCLE", "CUBE", "SPHERE", "CONE", "IMAGE"]},
            "material": {"type": "string", "description": "Atanacak mevcut materyal adı."},
        }, required=["kind"]),

    _tool(
        "blender_modify_object", "Nesneyi düzenle",
        "Mevcut bir nesnenin dönüşümünü ve temel özelliklerini değiştirir: konum, dönüş (derece), ölçek, boyutlar, "
        "göreli ötelemeler, look_at, yeniden adlandırma, ebeveyn (\"\" = kaldır), görünürlük, koleksiyona taşıma.",
        {
            "name": NAME,
            "location": VEC3, "rotation": dict(VEC3, description="Euler XYZ, derece."), "scale": VEC3,
            "dimensions": dict(VEC3, description="Dünya birimlerinde boyut (ölçeği ayarlar)."),
            "translate": dict(VEC3, description="Mevcut konuma eklenecek öteleme."),
            "rotate": dict(VEC3, description="Mevcut dönüşe eklenecek derece."),
            "look_at": VEC3,
            "new_name": NAME,
            "parent": {"type": "string", "maxLength": 255, "description": "Ebeveyn nesne adı; boş dize ebeveyni kaldırır."},
            "keep_transform": {"type": "boolean", "description": "Ebeveyn değişince dünya konumunu koru (varsayılan true)."},
            "hide_viewport": {"type": "boolean"}, "hide_render": {"type": "boolean"},
            "collection": {"type": "string", "description": "Nesneyi bu koleksiyona TAŞI (yoksa oluşturulur)."},
            "select": {"type": "boolean", "description": "true: nesneyi seç ve aktif yap."},
        }, required=["name"]),

    _tool(
        "blender_delete_objects", "Nesneleri sil",
        "Adı verilen nesneleri siler. İsteğe bağlı olarak çocuklarını ve artık kullanılmayan verilerini de temizler.",
        {
            "names": NAMES,
            "include_children": {"type": "boolean", "description": "Çocuk nesneleri de sil (varsayılan false)."},
            "purge_data": {"type": "boolean", "description": "Kullanıcısı kalmayan mesh/eğri verisini de sil (varsayılan true)."},
        }, required=["names"], destructive=True, idempotent=True),

    _tool(
        "blender_duplicate_object", "Nesneyi çoğalt",
        "Bir nesneyi bir veya birden çok kez kopyalar; her kopya öncekine göre offset/rotation_offset (derece) ile kaydırılır. "
        "Çocuk nesneler (parent'lı parçalar: sandalye ayakları vb.) varsayılan olarak birlikte kopyalanır.",
        {
            "name": NAME,
            "count": {"type": "integer", "minimum": 1, "maximum": 1000},
            "offset": VEC3, "rotation_offset": VEC3, "scale_factor": {"type": "number", "exclusiveMinimum": 0},
            "linked": {"type": "boolean", "description": "Mesh verisini paylaş (bağlı kopya)."},
            "include_children": {"type": "boolean", "description": "Çocuk nesneleri de kopyala (varsayılan true)."},
            "new_name": NAME,
        }, required=["name"]),

    _tool(
        "blender_clear_scene", "Sahneyi temizle",
        "Sahnedeki nesneleri siler. Varsayılan olarak kamera ve ışıkları korur. Geri alınabilir (blender_undo).",
        {
            "keep_cameras_and_lights": {"type": "boolean"},
            "purge_orphans": {"type": "boolean", "description": "Kullanılmayan mesh/materyal verilerini de temizle (varsayılan true)."},
        }, destructive=True, idempotent=True),

    _tool(
        "blender_set_material", "Materyal ayarla",
        "Principled BSDF materyali oluşturur/günceller ve nesnelere atar. Renkler [r,g,b] (lineer 0-1) veya '#RRGGBB' (sRGB). "
        "image_texture çalışma klasöründeki bir görüntüyü Base Color'a bağlar.",
        {
            "objects": {"type": "array", "items": NAME, "maxItems": 1000, "description": "Materyalin atanacağı nesneler (boş: sadece oluştur/güncelle)."},
            "material": NAME,
            "base_color": COLOR,
            "metallic": {"type": "number", "minimum": 0, "maximum": 1},
            "roughness": {"type": "number", "minimum": 0, "maximum": 1},
            "ior": {"type": "number", "minimum": 1, "maximum": 4},
            "transmission": {"type": "number", "minimum": 0, "maximum": 1, "description": "Cam benzeri geçirgenlik."},
            "alpha": {"type": "number", "minimum": 0, "maximum": 1},
            "emission_color": COLOR,
            "emission_strength": {"type": "number", "minimum": 0},
            "subsurface": {"type": "number", "minimum": 0, "maximum": 1},
            "coat": {"type": "number", "minimum": 0, "maximum": 1},
            "sheen": {"type": "number", "minimum": 0, "maximum": 1},
            "specular": {"type": "number", "minimum": 0, "maximum": 1, "description": "Specular IOR Level."},
            "image_texture": FILENAME,
            "assign_mode": {"type": "string", "enum": ["replace_all", "append", "first_slot"],
                            "description": "replace_all: tüm slotları değiştir (varsayılan); append: yeni slot ekle; first_slot: sadece ilk slot."},
        }, required=["material"]),

    _tool(
        "blender_manage_modifier", "Modifier yönet",
        "Nesneye modifier ekler, günceller, kaldırır, uygular veya listeler. action='describe' + modifier_type: o türün "
        "ayarlanabilir tüm özelliklerini (tür, enum seçenekleri, varsayılan) döndürür - tahmin etmeyin. properties: RNA özellikleri "
        "(örn. SUBSURF {levels:2, render_levels:3}, BEVEL {width:0.05, segments:3}, ARRAY {count:5, relative_offset_displace:[1.1,0,0]}, "
        "BOOLEAN {operation:'DIFFERENCE', object:'Kesici'}, MIRROR {use_axis:[true,false,false]}). Nesne referansları ad ile verilir.",
        {
            "object": NAME,
            "action": {"type": "string", "enum": ["add", "update", "remove", "apply", "list", "describe"]},
            "modifier_type": {"type": "string", "description": "add için tür: SUBSURF, BEVEL, ARRAY, MIRROR, SOLIDIFY, BOOLEAN, DECIMATE, REMESH, "
                                                               "SMOOTH, WIREFRAME, SCREW, DISPLACE, WELD, TRIANGULATE, SKIN, SHRINKWRAP, SIMPLE_DEFORM, CURVE, LATTICE, CAST, WAVE, NODES ..."},
            "name": {"type": "string", "maxLength": 255, "description": "Modifier adı (update/remove/apply için gerekli)."},
            "properties": {"type": "object", "description": "Ayarlanacak modifier özellikleri."},
        }, required=["object", "action"]),

    _tool(
        "blender_object_operation", "Nesne işlemi",
        "Nesneler üzerinde sık kullanılan işlemler: shade_smooth, shade_flat, shade_auto_smooth (angle), apply_transforms, "
        "origin_to_geometry, origin_to_3d_cursor, recalculate_normals, merge_by_distance (distance), join (ilk nesneye birleştirir), "
        "convert_to_mesh, select (sadece bunları seç), set_active.",
        {
            "objects": NAMES,
            "operation": {"type": "string", "enum": ["shade_smooth", "shade_flat", "shade_auto_smooth", "apply_transforms",
                                                     "origin_to_geometry", "origin_to_3d_cursor", "recalculate_normals",
                                                     "merge_by_distance", "join", "convert_to_mesh", "select", "set_active"]},
            "angle": {"type": "number", "minimum": 0, "maximum": 180, "description": "shade_auto_smooth açısı (derece, varsayılan 30)."},
            "distance": {"type": "number", "minimum": 0, "description": "merge_by_distance mesafesi (varsayılan 0.0001)."},
            "location": {"type": "boolean"}, "rotation": {"type": "boolean"}, "scale": {"type": "boolean"},
        }, required=["objects", "operation"]),

    _tool(
        "blender_get_property", "Özellik oku",
        "Bir veri bloğunun RNA özelliğini güvenli şekilde okur. path bir yapıyı gösteriyorsa tüm alt özellikleri "
        "(tür, değer, enum seçenekleri) listeler — Blender API'sini keşfetmek için idealdir. "
        "Örnek: target_type='object', target='Küp', path='data' veya target_type='scene', path='render'; "
        "target_type='material', target='Mat', path=\"node_tree.nodes['Principled BSDF'].inputs['Roughness']\".",
        {
            "target_type": {"type": "string", "enum": ["object", "data", "material", "scene", "world", "camera", "light",
                                                       "collection", "mesh", "curve", "node_group", "image", "view_layer"]},
            "target": {"type": "string", "maxLength": 255, "description": "Veri bloğu adı (scene/world için boş: aktif)."},
            "path": {"type": "string", "maxLength": 500, "description": "Nokta ayrımlı RNA yolu; boş: veri bloğunun kendisi."},
        }, required=["target_type"], read_only=True, idempotent=True),

    _tool(
        "blender_set_property", "Özellik yaz",
        "Bir veri bloğunun RNA özelliğini güvenli şekilde ayarlar (yalnızca gerçek Blender özellikleri; dosya yolu/script "
        "gibi hassas özellikler engellenir). Pointer özellikleri için değer olarak veri bloğu adı verin. "
        "Örnek: target_type='scene', path='render.engine', value='CYCLES'; target_type='object', target='Küp', path='data.bevel_depth'.",
        {
            "target_type": {"type": "string", "enum": ["object", "data", "material", "scene", "world", "camera", "light",
                                                       "collection", "mesh", "curve", "node_group", "image", "view_layer"]},
            "target": {"type": "string", "maxLength": 255},
            "path": {"type": "string", "minLength": 1, "maxLength": 500},
            "value": {"description": "Yeni değer (sayı, metin, bool, liste veya veri bloğu adı)."},
        }, required=["target_type", "path", "value"], idempotent=True),

    _tool(
        "blender_animation", "Animasyon",
        "Anahtar kare ekler/siler, mevcut kareyi veya kare aralığını/FPS'i ayarlar, animasyonu temizler. "
        "data_path: 'location', 'rotation_euler' (değer derece), 'scale', 'hide_viewport', 'data.energy' vb.",
        {
            "action": {"type": "string", "enum": ["insert_keyframe", "delete_keyframe", "set_frame", "set_frame_range", "clear_animation"]},
            "object": NAME,
            "data_path": {"type": "string", "maxLength": 300},
            "frame": {"type": "integer", "minimum": -1048574, "maximum": 1048574},
            "value": {"description": "Anahtar kareden önce atanacak değer (sayı veya liste). rotation_euler için derece."},
            "index": {"type": "integer", "minimum": -1, "maximum": 63, "description": "Dizi indeksi (-1 = tümü)."},
            "interpolation": {"type": "string", "enum": ["CONSTANT", "LINEAR", "BEZIER"]},
            "frame_start": {"type": "integer", "minimum": 0}, "frame_end": {"type": "integer", "minimum": 0},
            "fps": {"type": "integer", "minimum": 1, "maximum": 240},
        }, required=["action"]),

    _tool(
        "blender_setup_camera", "Kamera kur",
        "Kamerayı konumlandırır (yoksa oluşturur), bir noktaya ya da nesneye baktırır, lens/DOF ayarlar ve aktif kamera yapar. "
        "En kolay kadraj: orbit_azimuth + orbit_elevation (+ frame_objects) - kamera nesnelerin etrafında o açıya yerleşir ve "
        "hepsini kadraja sığdırır; clip mesafeleri otomatik ayarlanır. İÇ MEKÂN: inside=<oda adı> kamerayı odanın İÇİNE, "
        "göz hizasına (eye_height), orbit_azimuth'un gösterdiği duvarın önüne yerleştirir, karşıya baktırır ve lens verilmezse "
        "odayı sığdıran geniş açıyı (14-35 mm) seçer (orbit/frame_objects odayı dışarıdan, duvarın arkasından çeker).",
        {
            "inside": dict(NAME, description="İç mekân çekimi: oda nesnesi (blender_create_room kökü veya odanın kendisi)."),
            "eye_height": {"type": "number", "exclusiveMinimum": 0, "description": "inside ile kamera yüksekliği, zeminden (varsayılan 1.5)."},
            "orbit_azimuth": {"type": "number", "description": "Nesnenin etrafındaki yatay açı (derece): 0=önden(-Y), 90=sağdan(+X), 180=arkadan, -90=soldan."},
            "orbit_elevation": {"type": "number", "minimum": -89, "maximum": 89, "description": "Yukarıdan bakış açısı (derece); 0=göz hizası."},
            "distance_factor": {"type": "number", "exclusiveMinimum": 0, "description": "Kadraj mesafesi çarpanı (varsayılan 1; <1 yakın, >1 uzak)."},
            "name": NAME,
            "location": VEC3,
            "look_at": VEC3,
            "look_at_object": NAME,
            "rotation": dict(VEC3, description="Euler XYZ derece (look_at verilmezse)."),
            "lens": {"type": "number", "minimum": 1, "maximum": 5000},
            "orthographic": {"type": "boolean"}, "ortho_scale": {"type": "number", "exclusiveMinimum": 0},
            "dof_object": NAME, "dof_distance": {"type": "number", "minimum": 0},
            "fstop": {"type": "number", "minimum": 0.1, "maximum": 128},
            "frame_objects": {"type": "array", "items": NAME, "maxItems": 1000,
                              "description": "Kamerayı mevcut yönünü koruyarak bu nesneleri kadraja alacak şekilde uzaklaştır."},
            "set_active": {"type": "boolean"},
        }),

    _tool(
        "blender_set_world", "Dünya / ortam",
        "Dünya arka planını ayarlar: düz renk, HDRI (çalışma klasöründen) veya prosedürel gökyüzü; güç ve HDRI dönüşü. "
        "strength 1.0 her modda doğru pozlanmış ortam ışığı demektir (sky modu güneşi de içerir; ek ışık gerekmez).",
        {
            "mode": {"type": "string", "enum": ["color", "hdri", "sky"]},
            "color": COLOR,
            "strength": {"type": "number", "minimum": 0},
            "hdri": FILENAME,
            "rotation": {"type": "number", "description": "HDRI Z dönüşü (derece)."},
            "sun_elevation": {"type": "number", "minimum": -90, "maximum": 90, "description": "sky: güneş yüksekliği (derece)."},
            "sun_rotation": {"type": "number", "description": "sky: güneş yönü (derece)."},
            "sun_disc": {"type": "boolean", "description": "sky: gökyüzündeki güneş diski ışık versin (varsayılan true; ayrı bir SUN ışığı kullanıyorsanız false)."},
        }, required=["mode"], idempotent=True),

    _tool(
        "blender_render_settings", "Render ayarları",
        "Render ayarlarını değiştirir ve güncel ayarları döndürür (parametresiz çağrı sadece okur): motor (CYCLES, EEVEE, WORKBENCH), "
        "çözünürlük, örnek sayısı, gürültü giderme, saydam arka plan, cihaz, renk dönüşümü, pozlama, çıktı biçimi. "
        "quality tek kelimeyle ayarlar: 'draft' (hızlı deneme, %50), 'preview' (%75), 'final' (%100, yüksek örnek + denoise).",
        {
            "quality": {"type": "string", "enum": ["draft", "preview", "final"]},
            "engine": {"type": "string", "description": "CYCLES, EEVEE veya WORKBENCH."},
            "resolution_x": {"type": "integer", "minimum": 4, "maximum": 16384},
            "resolution_y": {"type": "integer", "minimum": 4, "maximum": 16384},
            "resolution_percentage": {"type": "integer", "minimum": 1, "maximum": 100},
            "samples": {"type": "integer", "minimum": 1, "maximum": 65536},
            "denoise": {"type": "boolean"},
            "transparent_background": {"type": "boolean"},
            "device": {"type": "string", "enum": ["CPU", "GPU"]},
            "view_transform": {"type": "string", "description": "AgX, Filmic, Standard, Khronos PBR Neutral ..."},
            "look": {"type": "string"},
            "exposure": {"type": "number", "minimum": -32, "maximum": 32},
            "file_format": {"type": "string", "enum": ["PNG", "JPEG", "OPEN_EXR", "TIFF", "WEBP"]},
        }, idempotent=True),

    _tool(
        "blender_render", "Render al",
        "Aktif kameradan render alır, çalışma klasörüne kaydeder ve önizleme görüntüsünü döndürür. Sonuçtaki 'analysis' "
        "pozlamayı sayısal olarak değerlendirir (verdict: ok / overexposed / underexposed / flat / empty + düzeltme önerisi). "
        "animation=true ise kare aralığını klasöre render eder (görüntü döndürmez).",
        {
            "filename": FILENAME,
            "return_image": {"type": "boolean", "description": "Önizleme görüntüsünü döndür (varsayılan true)."},
            "preview_max_size": {"type": "integer", "minimum": 64, "maximum": 4096, "description": "Önizlemenin uzun kenarı (varsayılan 1024)."},
            "camera": NAME,
            "frame": {"type": "integer"},
            "animation": {"type": "boolean"},
            "timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 7200, "description": "Varsayılan 900."},
        }, timeout=900.0),

    _tool(
        "blender_viewport_screenshot", "Viewport görüntüsü",
        "3D görünümün görüntüsünü alır (kullanıcının görünümünü değiştirmeden). view: current, camera, front, back, left, right, "
        "top, bottom, iso. 'views' ile TEK çağrıda birden çok açı alın (örn. ['front','right','top','camera']) - modeli her "
        "yönden kontrol etmenin en ucuz yolu. Izgara/gizmo çizgileri varsayılan olarak gizlidir. Arayüzlü Blender gerektirir.",
        {
            "views": {"type": "array", "minItems": 1, "maxItems": 6, "description": "Birden çok görünüm; her biri ayrı görüntü döner.",
                      "items": {"type": "string", "enum": ["current", "camera", "front", "back", "left", "right", "top", "bottom", "iso"]}},
            "overlays": {"type": "boolean", "description": "Izgara, ışık/kamera simgeleri ve seçim çizgilerini göster (varsayılan false)."},
            "view": {"type": "string", "enum": ["current", "camera", "front", "back", "left", "right", "top", "bottom", "iso"]},
            "shading": {"type": "string", "enum": ["WIREFRAME", "SOLID", "MATERIAL", "RENDERED"]},
            "max_size": {"type": "integer", "minimum": 64, "maximum": 2048, "description": "Uzun kenar piksel (varsayılan 1024)."},
            "focus_objects": {"type": "array", "items": NAME, "maxItems": 1000, "description": "Bu nesneleri kadraja al (varsayılan: tüm sahne)."},
        }, read_only=True, timeout=60.0),

    _tool(
        "blender_collection", "Koleksiyon yönet",
        "Koleksiyon oluşturur, siler (nesneler üst koleksiyona taşınır), yeniden adlandırır, nesneleri taşır/bağlar veya görünürlüğü ayarlar.",
        {
            "action": {"type": "string", "enum": ["create", "delete", "rename", "move_objects", "link_objects", "set_visibility"]},
            "name": NAME,
            "new_name": NAME,
            "parent": {"type": "string", "description": "create için üst koleksiyon (varsayılan sahne kökü)."},
            "objects": {"type": "array", "items": NAME, "maxItems": 10000},
            "hide_viewport": {"type": "boolean"}, "hide_render": {"type": "boolean"},
        }, required=["action", "name"]),

    _tool(
        "blender_undo", "Geri al / yinele",
        "Blender'da geri alma (veya redo=true ile yineleme) yapar. MCP ile yapılan her değişiklik ayrı bir geri alma adımıdır.",
        {
            "steps": {"type": "integer", "minimum": 1, "maximum": 50},
            "redo": {"type": "boolean"},
        }, destructive=True),

    _tool(
        "blender_save_file", "Dosyayı kaydet",
        "Açık .blend dosyasını kaydeder. filename verilirse çalışma klasörüne 'farklı kaydet' yapar; verilmezse dosya "
        "zaten kayıtlıysa yerinde kaydeder.",
        {"filename": FILENAME, "overwrite": {"type": "boolean", "description": "filename mevcutsa üzerine yaz (varsayılan false)."}},
        destructive=True, timeout=300.0),

    _tool(
        "blender_export", "Dışa aktar",
        "Sahneyi veya belirli nesneleri çalışma klasörüne dışa aktarır: glb, gltf, fbx, obj, stl, ply, usd/usdc/usda.",
        {
            "filename": FILENAME,
            "objects": {"type": "array", "items": NAME, "maxItems": 10000, "description": "Sadece bu nesneler (varsayılan: tümü)."},
            "apply_modifiers": {"type": "boolean"},
            "overwrite": {"type": "boolean"},
        }, required=["filename"], timeout=600.0),

    _tool(
        "blender_import", "İçe aktar",
        "Çalışma klasöründeki bir dosyayı içe aktarır: glb, gltf, fbx, obj, stl, ply, usd/usdc/usda/usdz. Yeni nesneleri döndürür.",
        {"filename": FILENAME, "collection": {"type": "string", "description": "İçe aktarılan nesneleri bu koleksiyona taşı."}},
        required=["filename"], timeout=600.0),

    _tool(
        "blender_list_workspace", "Çalışma klasörünü listele",
        "MCP çalışma klasöründeki (dosya içe/dışa aktarma ve render çıktıları için tek izinli klasör) dosyaları listeler.",
        {
            "subdir": {"type": "string", "maxLength": 240},
            "extension": {"type": "string", "maxLength": 10, "description": "Sadece bu uzantı (örn. 'png', 'blend')."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "Varsayılan 100."},
            "offset": {"type": "integer", "minimum": 0, "description": "Sayfalama: önceki yanıttaki next_offset."},
        }, read_only=True, idempotent=True),

    _tool(
        "blender_execute_python", "Python çalıştır",
        "Blender içinde bpy Python kodu çalıştırır (diğer araçların yetmediği gelişmiş işler için). Kullanıcının Blender'daki "
        "ayarına bağlıdır: KAPALI (reddedilir), KISITLI (varsayılan; dosya/ağ/sistem erişimi, import'lar ve tehlikeli API'ler "
        "engellenir; bpy, bmesh, mathutils, math, random vb. serbest) veya TAM. bpy.ops çağrıları 3D görünüm bağlamında çalışır. "
        "Sonuç döndürmek için 'result' değişkenine atayın; print çıktısı da döner.",
        {
            "code": {"type": "string", "minLength": 1, "maxLength": 1000000},
            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 600, "description": "Varsayılan 60. Süre aşılırsa kod kesilir."},
        }, required=["code"], destructive=True, timeout=600.0),

    # ------------------------------------------------------------------ v2
    _tool(
        "blender_create_mesh", "Ham mesh oluştur",
        "Köşe ve yüz listesinden doğrudan mesh oluşturur (özel şekiller, low-poly modeller, prosedürel geometri). "
        "faces: köşe indeksleri listesi (en az 3, saat yönü tersine = dışa bakan normal). replace_object verilirse o nesnenin "
        "mesh'i değiştirilir. Varsayılan olarak kutu projeksiyonlu UV eklenir.",
        {
            "name": NAME,
            "vertices": {"type": "array", "items": VEC3, "minItems": 1, "maxItems": 200000},
            "faces": {"type": "array", "items": {"type": "array", "items": {"type": "integer", "minimum": 0}, "minItems": 3, "maxItems": 10000},
                      "maxItems": 200000},
            "edges": {"type": "array", "items": {"type": "array", "items": {"type": "integer", "minimum": 0}, "minItems": 2, "maxItems": 2},
                      "maxItems": 200000},
            "location": VEC3, "rotation": dict(VEC3, description="Euler XYZ, derece."), "scale": VEC3,
            "collection": {"type": "string"}, "parent": dict(NAME, description="Ebeveyn nesne; verilen konum DÜNYA uzayında kalır."), "material": {"type": "string"},
            "smooth": {"type": "boolean"},
            "replace_object": NAME,
            "auto_uv": {"type": "boolean", "description": "Kutu projeksiyonlu UV (varsayılan true)."},
            "uv_scale": {"type": "number", "exclusiveMinimum": 0},
        }, required=["vertices"]),

    _tool(
        "blender_edit_mesh", "Mesh düzenle (modelleme)",
        "Mesh üzerinde bmesh modelleme işlemleri: subdivide, bevel, inset, extrude, delete, triangulate, poke, flip_normals, "
        "recalculate_normals, dissolve_limited, smooth, randomize, translate, scale, bisect, solidify, spin. "
        "Hangi yüzlerin etkileneceği seçimle belirlenir (kriterler VE ile birleşir; hiçbiri yoksa tüm yüzler): "
        "select_normal (dünya yönü, örn. [0,0,1] = üst yüzler) + select_angle, select_faces (indeksler), select_box_min/max (dünya). "
        "Örnek: üst yüzü 0.5 yukarı ekstrüde et -> operation='extrude', select_normal=[0,0,1], distance=0.5. "
        "bevel varsayılan olarak yalnızca keskin (>=30°) kenarlara uygulanır (edge_angle_min).",
        {
            "object": NAME,
            "operation": {"type": "string", "enum": ["subdivide", "bevel", "inset", "extrude", "delete", "triangulate", "poke",
                                                     "flip_normals", "recalculate_normals", "dissolve_limited", "smooth",
                                                     "randomize", "translate", "scale", "bisect", "solidify", "spin"]},
            "select_normal": VEC3,
            "select_angle": {"type": "number", "minimum": 0, "maximum": 180, "description": "Varsayılan 30 derece."},
            "select_faces": {"type": "array", "items": {"type": "integer", "minimum": 0}, "maxItems": 200000},
            "select_box_min": VEC3, "select_box_max": VEC3,
            "cuts": {"type": "integer", "minimum": 1, "maximum": 100, "description": "subdivide kesim sayısı."},
            "smoothness": {"type": "number", "minimum": 0, "maximum": 1},
            "width": {"type": "number", "minimum": 0, "description": "bevel genişliği."},
            "segments": {"type": "integer", "minimum": 1, "maximum": 100},
            "profile": {"type": "number", "minimum": 0, "maximum": 1},
            "affect": {"type": "string", "enum": ["EDGES", "VERTICES"]},
            "edge_angle_min": {"type": "number", "minimum": 0, "maximum": 180, "description": "bevel: sadece bu açıdan keskin kenarlar."},
            "thickness": {"type": "number", "description": "inset/solidify kalınlığı."},
            "depth": {"type": "number", "description": "inset derinliği."},
            "individual": {"type": "boolean", "description": "inset/extrude her yüze ayrı uygulansın."},
            "distance": {"type": "number", "description": "extrude mesafesi (dünya birimi)."},
            "direction": dict(VEC3, description="extrude yönü (dünya); verilmezse yüz normali."),
            "angle": {"type": "number", "description": "dissolve_limited açı limiti / spin açısı (derece)."},
            "factor": {"type": "number", "description": "smooth faktörü veya scale çarpanı."},
            "factor_xyz": VEC3,
            "repeat": {"type": "integer", "minimum": 1, "maximum": 100},
            "amount": {"type": "number", "minimum": 0, "description": "randomize miktarı."},
            "seed": {"type": "integer"},
            "offset": dict(VEC3, description="translate ötelemesi (dünya)."),
            "plane_co": VEC3, "plane_no": VEC3,
            "clear_inner": {"type": "boolean"}, "clear_outer": {"type": "boolean"}, "fill": {"type": "boolean"},
            "axis": VEC3, "center": VEC3, "steps": {"type": "integer", "minimum": 1, "maximum": 512},
            "shade_smooth": {"type": "boolean"},
        }, required=["object", "operation"]),

    _tool(
        "blender_node_graph", "Node grafiği (shader / world / geometry nodes)",
        "Materyal, dünya veya Geometry Nodes node ağaçlarını kurar ya da inceler. action='inspect' mevcut node'ları, "
        "soketleri ve bağlantıları döndürür (önce bunu kullanın). Node adını/soketini TAHMİN ETMEYİN: action='search_nodes' "
        "(query, örn. 'noise') tür adlarını bulur; action='describe_nodes' (node_types) her türün giriş/çıkış soketlerini ve "
        "özelliklerini (enum seçenekleriyle) döndürür. action='build': nodes listesindeki her node adına göre "
        "oluşturulur/güncellenir ({name, type: bl_idname örn. ShaderNodeTexNoise, inputs: {soket: değer}, properties: {..}, location}), "
        "links ile bağlanır ({from_node, from_socket, to_node, to_socket}; soket adı veya indeksi). Konum verilmezse otomatik yerleşir. "
        "Varsayılan node adları: 'Principled BSDF', 'Material Output', 'Background', 'World Output', 'Group Input', 'Group Output'. "
        "geometry_nodes: target = nesne adı; modifier ve grup yoksa oluşturulur; interface ile grup girişleri eklenip "
        "modifier_inputs ile değerleri ayarlanır. Image Texture için properties.image çalışma klasöründeki bir görüntü yolu "
        "olabilir (yüklenir); properties.colorspace='Non-Color' veri haritaları (roughness/normal) içindir. "
        "Dosya/script node'ları engellidir.",
        {
            "target_type": {"type": "string", "enum": ["material", "world", "geometry_nodes", "node_group"]},
            "target": {"type": "string", "maxLength": 255, "description": "Materyal adı / dünya adı (boş: aktif) / nesne adı / grup adı."},
            "action": {"type": "string", "enum": ["build", "inspect", "search_nodes", "describe_nodes"]},
            "query": {"type": "string", "maxLength": 100, "description": "search_nodes: tür adında veya etiketinde aranacak metin."},
            "node_types": {"type": "array", "items": {"type": "string", "maxLength": 100}, "maxItems": 20,
                           "description": "describe_nodes: açıklanacak bl_idname listesi."},
            "modifier_name": {"type": "string", "maxLength": 255},
            "node_group_name": {"type": "string", "maxLength": 255},
            "clear": {"type": "boolean", "description": "Çıkış/grup node'ları dışındaki tüm node ve bağlantıları sil."},
            "nodes": {"type": "array", "maxItems": 500, "items": {
                "type": "object", "required": ["name"], "additionalProperties": False,
                "properties": {
                    "name": NAME, "type": {"type": "string", "maxLength": 100}, "label": {"type": "string", "maxLength": 255},
                    "location": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                    "inputs": {"type": "object", "description": "soket adı/indeksi -> değer"},
                    "properties": {"type": "object", "description": "node RNA özellikleri (örn. data_type, operation, blend_type, image)"},
                }}},
            "links": {"type": "array", "maxItems": 1000, "items": {
                "type": "object", "required": ["from_node", "to_node"], "additionalProperties": False,
                "properties": {"from_node": NAME, "from_socket": {"type": ["string", "integer"]},
                               "to_node": NAME, "to_socket": {"type": ["string", "integer"]}}}},
            "remove_links": {"type": "array", "maxItems": 1000, "items": {
                "type": "object", "required": ["from_node", "to_node"], "additionalProperties": False,
                "properties": {"from_node": NAME, "from_socket": {"type": ["string", "integer"]},
                               "to_node": NAME, "to_socket": {"type": ["string", "integer"]}}}},
            "remove_nodes": {"type": "array", "items": NAME, "maxItems": 500},
            "interface": {"type": "array", "maxItems": 100, "items": {
                "type": "object", "required": ["name"], "additionalProperties": False,
                "properties": {"name": NAME, "in_out": {"type": "string", "enum": ["INPUT", "OUTPUT"]},
                               "socket_type": {"type": "string", "description": "NodeSocketFloat, NodeSocketInt, NodeSocketVector, NodeSocketColor, NodeSocketBool, NodeSocketObject, NodeSocketMaterial, NodeSocketGeometry ..."},
                               "default_value": {}, "min_value": {"type": "number"}, "max_value": {"type": "number"}}}},
            "modifier_inputs": {"type": "object", "description": "geometry_nodes: grup giriş adı -> değer."},
            "assign_to": {"type": "array", "items": NAME, "maxItems": 1000, "description": "material: bu nesnelere ata."},
            "return_graph": {"type": "boolean", "description": "Sonuçta ağacın tamamını da döndür."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "inspect: sayfa başına node (varsayılan 200)."},
            "offset": {"type": "integer", "minimum": 0},
        }, required=["target_type"]),

    _tool(
        "blender_constraint", "Constraint yönet",
        "Nesne constraint'lerini ekler/günceller/siler/listeler/temizler. Örnek: kamerayı bir nesneye kilitle -> "
        "action='add', constraint_type='TRACK_TO', properties={target:'Küp'}. Diğerleri: COPY_LOCATION, COPY_ROTATION, "
        "LIMIT_LOCATION, CHILD_OF, FOLLOW_PATH, DAMPED_TRACK, FLOOR, CLAMP_TO ... Nesne referansları ad ile verilir.",
        {
            "object": NAME,
            "action": {"type": "string", "enum": ["add", "update", "remove", "list", "clear", "describe"],
                       "description": "describe + constraint_type: o türün ayarlanabilir özelliklerini döndürür."},
            "constraint_type": {"type": "string", "maxLength": 64},
            "name": {"type": "string", "maxLength": 255},
            "properties": {"type": "object"},
        }, required=["object", "action"]),

    _tool(
        "blender_lighting_preset", "Hazır ışıklandırma",
        "Tek çağrıda profesyonel ışık kurulumu: three_point (key/fill/rim), studio (softbox + üst ışık, gri fon), "
        "outdoor (güneş + prosedürel gökyüzü), dramatic (spot + soğuk rim, karanlık fon), night (ay ışığı + sıcak pratik ışık). "
        "Işıklar hedef nesnelerin boyutuna ve aktif kameranın yönüne göre yerleştirilir; 'MCP_Lighting' koleksiyonundaki önceki "
        "preset ışıkları değiştirilir. interior: ODA İÇİ (inside=<oda>): tavan altında yumuşak alan ışığı, windows=[pencere "
        "marker'ları/camları] için içeri bakan pencere ışığı + içeri giren güneş (Cycles'ta ışık portalı da), "
        "practicals=[lambalar] için sıcak (2700K) nokta ışıklar; diğer hazırlar iç mekânda duvarların dışında kalır.",
        {
            "preset": {"type": "string", "enum": ["three_point", "studio", "outdoor", "dramatic", "night", "interior"]},
            "inside": dict(NAME, description="interior: oda nesnesi (create_room kökü). Sahnede tek oda varsa otomatik bulunur."),
            "windows": {"type": "array", "items": NAME, "maxItems": 50,
                        "description": "interior: pencereler (create_room'un döndürdüğü opening marker'ları veya cam/çerçeve mesh'leri)."},
            "practicals": {"type": "array", "items": NAME, "maxItems": 50,
                           "description": "interior: içine sıcak nokta ışık konacak lamba nesneleri (lambader, abajur)."},
            "target_objects": {"type": "array", "items": NAME, "maxItems": 1000},
            "intensity": {"type": "number", "exclusiveMinimum": 0, "description": "Güç çarpanı (varsayılan 1)."},
            "set_world": {"type": "boolean", "description": "Uygun dünya arka planını da ayarla (varsayılan true)."},
            "remove_other_lights": {"type": "boolean"},
            "sun_elevation": {"type": "number", "minimum": -10, "maximum": 90},
            "backdrop": {"type": "boolean", "description": "Nesnenin altına ve arkasına kavisli stüdyo fonu (sonsuz fon) ekle - ürün çekimi için."},
            "backdrop_color": COLOR,
        }, required=["preset"]),

    _tool(
        "blender_scatter", "Dağıt (scatter)",
        "Bir nesnenin kopyalarını bir yüzeye (surface, alan ağırlıklı rastgele) veya bir kutu bölgesine rastgele dağıtır: "
        "ağaç, kaya, çim öbeği vb. Rastgele ölçek/dönüş, en küçük mesafe, eğim limiti ve normale hizalama desteklenir. "
        "Kopyalar ayrı bir koleksiyona konur (varsayılan bağlı/linked kopya - hafif).",
        {
            "source": NAME,
            "count": {"type": "integer", "minimum": 1, "maximum": 5000},
            "surface": NAME,
            "region_min": VEC3, "region_max": VEC3,
            "seed": {"type": "integer"},
            "scale_min": {"type": "number", "exclusiveMinimum": 0}, "scale_max": {"type": "number", "exclusiveMinimum": 0},
            "rotation_random": dict(VEC3, description="XYZ rastgele dönüş aralığı (derece); varsayılan [0,0,360]."),
            "align_to_normal": {"type": "boolean"},
            "min_distance": {"type": "number", "minimum": 0},
            "max_slope": {"type": "number", "minimum": 0, "maximum": 180, "description": "Bu açıdan dik yüzeylere koyma (derece)."},
            "offset_z": {"type": "number"},
            "linked": {"type": "boolean"},
            "include_children": {"type": "boolean", "description": "Kaynağın çocuk nesnelerini de kopyala (varsayılan true)."},
            "collection": {"type": "string", "maxLength": 255},
            "hide_source": {"type": "boolean"},
        }, required=["source"], timeout=300.0),

    _tool(
        "blender_uv_unwrap", "UV aç",
        "Mesh nesnelerinin UV haritasını oluşturur: smart_project (varsayılan), cube_project, cylinder_project, "
        "sphere_project, unwrap (açı tabanlı, dikiş gerektirir), world_box (DÜNYA koordinatından kutu projeksiyonu: "
        "1 UV birimi = tile_size_m metre, nesne ölçeğinden bağımsız - zemin, duvar, tekrar eden dokular için en iyisi). "
        "Doku kullanmadan önce önerilir.",
        {
            "objects": NAMES,
            "method": {"type": "string", "enum": ["smart_project", "cube_project", "cylinder_project", "sphere_project", "unwrap",
                                                  "world_box"]},
            "tile_size_m": {"type": "number", "exclusiveMinimum": 0, "description": "world_box: 1 UV biriminin metre karşılığı (varsayılan 1)."},
            "angle_limit": {"type": "number", "minimum": 1, "maximum": 89},
            "island_margin": {"type": "number", "minimum": 0, "maximum": 1},
            "cube_size": {"type": "number", "exclusiveMinimum": 0},
        }, required=["objects"], timeout=300.0),

    _tool(
        "blender_batch", "Toplu komut",
        "Birden çok aracı tek gidiş-dönüşte sırayla çalıştırır (hız için). commands: [{tool: 'create_object', args: {...}}, ...] "
        "('blender_' öneki isteğe bağlı). Her args ilgili aracın şemasına göre doğrulanır. stop_on_error (varsayılan true) "
        "hata olan adımda durur. screenshot_after ile sonucu aynı çağrıda görün. blender_batch, blender_launch ve "
        "blender_guide iç içe kullanılamaz.",
        {
            "commands": {"type": "array", "minItems": 1, "maxItems": 200, "items": {
                "type": "object", "required": ["tool"], "additionalProperties": False,
                "properties": {"tool": {"type": "string", "maxLength": 64}, "args": {"type": "object"}}}},
            "stop_on_error": {"type": "boolean"},
            "verbose": {"type": "boolean", "description": "Her adımın tam sonucunu döndür (varsayılan false: değiştiren adımlar için sadece adlar; okuma adımları tam)."},
            "screenshot_after": {"description": "Tüm adımlar bitince viewport görüntüsü de döndür (kur + gör tek çağrıda). true veya blender_viewport_screenshot argümanları, örn. {'views': ['camera', 'front']}.",
                                 "anyOf": [{"type": "boolean"}, {"type": "object"}]},
        }, required=["commands"], timeout=900.0),

    # ------------------------------------------------------------------ v3
    _tool(
        "blender_arrange", "Yerleştir / hizala",
        "Nesneleri koordinat hesaplamadan, İLİŞKİYLE yerleştirir (dünya sınır kutularına göre; çocuk nesneler dahil). mode: "
        "'relative' -> objects'i target'a göre koy: relation = on_top_of | below | left_of(-X) | right_of(+X) | in_front_of(-Y) | "
        "behind(+Y) | centered_on; gap boşluk bırakır; diğer eksenlerde ortalar (align='keep' ile korur); stack=true sırayla üst üste/"
        "yan yana dizer. 'drop' -> her nesneyi altındaki yüzeye (veya onto nesnesine / ground_z'ye) oturtur. 'distribute' -> eksen "
        "boyunca eşit aralık (spacing = kutular arası boşluk). 'grid' -> ızgara. 'circle' -> çember (face='center' merkeze baktırır). "
        "'align' -> bir eksende min/center/max hizalama. Örnek: vazoyu masaya koy -> mode='relative', objects=['Vazo'], "
        "target='Masa', relation='on_top_of'.",
        {
            "mode": {"type": "string", "enum": ["relative", "drop", "distribute", "grid", "circle", "align"]},
            "objects": NAMES,
            "target": NAME,
            "relation": {"type": "string", "enum": ["on_top_of", "below", "left_of", "right_of", "in_front_of", "behind", "centered_on"]},
            "gap": {"type": "number", "description": "Yüzeyler arası boşluk (varsayılan 0 = temas)."},
            "align": {"type": "string", "enum": ["center", "keep"], "description": "relative: diğer iki eksende ortala (varsayılan) veya konumu koru."},
            "axes": {"type": "string", "pattern": "^[xyz]{1,3}$", "description": "centered_on için eksenler (varsayılan 'xyz')."},
            "offset": dict(VEC3, description="relative: yerleştirdikten sonra eklenecek öteleme."),
            "stack": {"type": "boolean", "description": "relative: nesneleri sırayla, her birini bir öncekine göre yerleştir."},
            "onto": NAME,
            "ground_z": {"type": "number", "description": "drop: altta yüzey yoksa kullanılacak zemin yüksekliği (varsayılan 0)."},
            "axis": {"type": "string", "enum": ["x", "y", "z"]},
            "spacing": {"description": "distribute: kutular arası boşluk (sayı). grid: merkezler arası mesafe (sayı veya [dx, dy]).",
                        "anyOf": [{"type": "number"}, {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}]},
            "start": VEC3, "end": VEC3,
            "columns": {"type": "integer", "minimum": 1, "maximum": 1000},
            "origin": dict(VEC3, description="grid merkezi."),
            "center": VEC3,
            "radius": {"type": "number", "exclusiveMinimum": 0},
            "start_angle": {"type": "number"}, "arc_angle": {"type": "number", "minimum": 1, "maximum": 360},
            "face": {"type": "string", "enum": ["center", "outward", "keep"]},
            "align_to": {"type": "string", "enum": ["min", "center", "max"]},
        }, required=["mode", "objects"]),

    _tool(
        "blender_measure", "Ölç",
        "Nesnelerin dünya uzayındaki sınır kutusunu (min/max/merkez/boyut) ve aralarındaki ilişkiyi döndürür: merkez mesafesi, "
        "eksen bazında boşluk (negatif = iç içe), kutular kesişiyor mu, ve sözel özet ('A, B'nin üstünde; boşluk 0.02'). "
        "Yerleşimi doğrulamak için ekran görüntüsünden daha ucuz ve kesindir.",
        {"objects": {"type": "array", "items": NAME, "minItems": 1, "maxItems": 20}},
        required=["objects"], read_only=True, idempotent=True),

    _tool(
        "blender_scene_audit", "Sahne kalite denetimi",
        "Sahneyi otomatik denetler ve sorunları önem sırasıyla (error/warning/info), ilgili nesneler ve DÜZELTME aracıyla birlikte "
        "listeler: kamera yok / kadraj boş / nesne çok küçük veya kesik, ışık yok, havada duran veya zemine gömülü nesneler, "
        "iç içe geçmeler, materyalsiz nesneler, UV eksikliği, ters/tutarsız normaller, manifold olmayan mesh, uygulanmamış ölçek, "
        "kamera clip hataları, gürültülü render ayarları. Render almadan ÖNCE ve 'bitti' demeden önce çağırın.",
        {
            "objects": {"type": "array", "items": NAME, "maxItems": 2000, "description": "Sadece bu nesneler (varsayılan: tüm görünür nesneler)."},
            "max_issues": {"type": "integer", "minimum": 1, "maximum": 200},
        }, read_only=True, idempotent=True, timeout=120.0),

    _tool(
        "blender_material_preset", "Hazır materyal",
        "Ayarlanmış, fiziksel olarak doğru hazır materyal oluşturur ve nesnelere atar; set_material ile elle değer girmekten çok "
        "daha iyi görünür. Metaller: gold, silver, copper, brass, chrome, aluminum, steel_brushed, iron_rusty, mirror. Saydam: "
        "glass, glass_frosted, glass_tinted, water, ice, gem. Yüzeyler: plastic_glossy, plastic_matte, rubber, ceramic, car_paint, "
        "wax, skin, snow, fabric, velvet, leather. Prosedürel (UV gerekmez): wood, marble, concrete, stone, brick, tiles, grass, "
        "sand, dirt. Işıyan: emissive, neon. color ana rengi değiştirir (örn. car_paint + '#0A3D91'); scale desen sıklığıdır.",
        {
            "preset": {"type": "string", "enum": [
                "gold", "silver", "copper", "brass", "chrome", "aluminum", "steel_brushed", "iron_rusty", "mirror",
                "glass", "glass_frosted", "glass_tinted", "water", "ice", "gem",
                "plastic_glossy", "plastic_matte", "rubber", "ceramic", "car_paint", "wax", "skin", "snow", "fabric", "velvet", "leather",
                "wood", "marble", "concrete", "stone", "brick", "tiles", "grass", "sand", "dirt", "emissive", "neon"]},
            "objects": {"type": "array", "items": NAME, "maxItems": 1000},
            "name": dict(NAME, description="Materyal adı (varsayılan 'MCP_<preset>'; aynı ad yeniden kullanılır/güncellenir)."),
            "color": COLOR,
            "scale": {"type": "number", "exclusiveMinimum": 0, "description": "Prosedürel desen sıklığı (varsayılan 1; büyük = daha sık)."},
            "roughness": {"type": "number", "minimum": 0, "maximum": 1},
            "strength": {"type": "number", "minimum": 0, "description": "emissive/neon ışıma gücü."},
            "assign_mode": {"type": "string", "enum": ["replace_all", "append"]},
        }, required=["preset"], idempotent=True),

    _tool(
        "blender_create_shape", "Parametrik şekil",
        "Sık gereken şekilleri tek çağrıda, temiz topolojiyle üretir. kind: 'lathe' -> profile [[yarıçap, z], ...] Z ekseni "
        "etrafında döndürülür (vazo, şişe, bardak, kase, sütun, tekerlek; yarıçap 0 = kapalı uç; açık uçlar varsayılan olarak "
        "kapatılır (cap_end=false: açık). İçi boş kap için profili dıştan yukarı, sonra içten aşağı çizin: "
        "[[0,0],[0.05,0],[0.06,0.2],[0.055,0.2],[0.045,0.01],[0,0.01]]). 'prism' -> outline [[x, y], ...] çokgeni height kadar yükseltilir (duvar, zemin planı, harf, levha; "
        "içbükey olabilir). 'rounded_box' -> size + radius ile yuvarlatılmış kutu (mobilya, cihaz). 'tube' -> radius, "
        "inner_radius, depth (boru, halka). 'capsule' -> radius, depth. 'stairs' -> steps, rise, run, width. Taban z=0'dadır; rounded_box ise MERKEZLİDİR (zemine oturtmak için location z = size_z/2 veya blender_arrange mode='drop').",
        {
            "kind": {"type": "string", "enum": ["lathe", "prism", "rounded_box", "tube", "capsule", "stairs"]},
            "name": NAME,
            "profile": {"type": "array", "minItems": 2, "maxItems": 2000,
                        "items": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}},
            "closed_profile": {"type": "boolean"},
            "angle": {"type": "number", "minimum": 1, "maximum": 360, "description": "lathe dönüş açısı (varsayılan 360)."},
            "cap_start": {"type": "boolean"}, "cap_end": {"type": "boolean"},
            "outline": {"type": "array", "minItems": 3, "maxItems": 5000,
                        "items": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}},
            "height": {"type": "number", "exclusiveMinimum": 0},
            "size": VEC3,
            "radius": {"type": "number", "minimum": 0},
            "bevel_segments": {"type": "integer", "minimum": 1, "maximum": 32},
            "inner_radius": {"type": "number", "exclusiveMinimum": 0},
            "depth": {"type": "number", "exclusiveMinimum": 0},
            "steps": {"type": "integer", "minimum": 1, "maximum": 500},
            "rise": {"type": "number", "exclusiveMinimum": 0}, "run": {"type": "number", "exclusiveMinimum": 0},
            "width": {"type": "number", "exclusiveMinimum": 0},
            "segments": {"type": "integer", "minimum": 3, "maximum": 512},
            "smooth": {"type": "boolean", "description": "Yumuşak gölgeleme (keskin kenarlar korunur)."},
            "location": VEC3, "rotation": dict(VEC3, description="Euler XYZ, derece."), "scale": VEC3,
            "collection": {"type": "string"}, "parent": dict(NAME, description="Ebeveyn nesne; verilen konum DÜNYA uzayında kalır."), "material": {"type": "string"},
        }, required=["kind"]),

    _tool(
        "blender_boolean", "Boolean",
        "Bir mesh'ten başka mesh'leri çıkarır (DIFFERENCE: delik, oyuk, pencere), birleştirir (UNION) veya kesişimini alır "
        "(INTERSECT). Varsayılan olarak modifier uygulanır ve kesici nesneler silinir (apply=false: canlı modifier kalır, "
        "kesiciler tel kafes olarak gizlenir). Kesici, nesneyle gerçekten kesişmelidir.",
        {
            "object": NAME,
            "cutters": {"type": "array", "items": NAME, "minItems": 1, "maxItems": 100},
            "operation": {"type": "string", "enum": ["DIFFERENCE", "UNION", "INTERSECT"]},
            "apply": {"type": "boolean"},
            "delete_cutters": {"type": "boolean"},
            "solver": {"type": "string", "enum": ["EXACT", "FLOAT", "MANIFOLD"]},
        }, required=["object", "cutters"], destructive=True, timeout=300.0),

    _tool(
        "blender_pbr_material", "Görüntü dokulu PBR materyal",
        "Çalışma klasöründeki görüntü haritalarından (base_color, roughness, metallic, normal, height, ao, alpha, emission) "
        "doğru renk uzaylarıyla (renk haritaları sRGB, diğerleri Non-Color) tam bir PBR materyali kurar ve nesnelere atar. "
        "tile_size_m bir doku tekrarının gerçek boyudur (örn. parke dokusu 1.2 m'lik alanı gösteriyorsa 1.2). "
        "projection='UV' (varsayılan; nesnelerde blender_uv_unwrap method='world_box' olmalı) veya 'BOX' (UV gerektirmez, "
        "nesne koordinatından kutu projeksiyonu; ölçek uygulanmış olmalı). Antigravity vb. ile üretilmiş görselleri kullanmanın yolu budur.",
        {
            "material": NAME,
            "maps": _obj({k: FILENAME for k in ("base_color", "roughness", "metallic", "normal", "height", "ao", "alpha",
                                                "emission")},
                         desc="Harita adı -> çalışma klasörüne göreli görüntü yolu. En az biri gerekli."),
            "objects": {"type": "array", "items": NAME, "maxItems": 1000},
            "assign_mode": {"type": "string", "enum": ["replace_all", "append", "first_slot"]},
            "projection": {"type": "string", "enum": ["UV", "BOX"]},
            "tile_size_m": {"anyOf": [{"type": "number", "exclusiveMinimum": 0},
                                      {"type": "array", "items": {"type": "number", "exclusiveMinimum": 0},
                                       "minItems": 2, "maxItems": 2}],
                            "description": "Bir doku tekrarının metre cinsinden boyu: sayı veya [x, y]."},
            "box_blend": {"type": "number", "minimum": 0, "maximum": 1, "description": "BOX kenar yumuşatma (varsayılan 0.2)."},
            "normal_strength": {"type": "number", "minimum": 0, "maximum": 10},
            "height_strength": {"type": "number", "minimum": 0, "maximum": 10},
            "ao_strength": {"type": "number", "minimum": 0, "maximum": 1},
            "emission_strength": {"type": "number", "minimum": 0},
            "roughness": {"type": "number", "minimum": 0, "maximum": 1, "description": "roughness haritası yoksa sabit değer."},
            "metallic": {"type": "number", "minimum": 0, "maximum": 1, "description": "metallic haritası yoksa sabit değer."},
            "derive": _obj({
                "roughness": {"anyOf": [{"type": "boolean"},
                                        {"type": "array", "items": {"type": "number", "minimum": 0, "maximum": 1},
                                         "minItems": 2, "maxItems": 2}],
                              "description": "true veya [min, max]: pürüzlülüğü renkten türet (koyu = pürüzlü; varsayılan [0.35, 0.75])."},
                "bump": {"anyOf": [{"type": "boolean"}, {"type": "number", "minimum": 0, "maximum": 2}],
                         "description": "true veya güç (varsayılan 0.3): renkten kabartma türet (normal/height haritası yoksa)."},
            }, desc="TEK renk görselinden eksik haritaları türet (Antigravity tek görsel üretir). Görüntünün kendi "
                    "parlaklık aralığına göre normalize edilir."),
            "seamless": {"type": "boolean", "description": "Her haritanın dikişsiz kopyasını '<ad>_seamless.<uzantı>' olarak "
                                                           "yazıp onu kullan (üretilmiş görseller genelde kenardan eşleşmez)."},
            "seamless_blend": {"type": "number", "minimum": 0.02, "maximum": 0.45,
                               "description": "seamless geçiş bandı, kenar başına görüntü oranı (varsayılan 0.25)."},
            "anti_tile": {"anyOf": [{"type": "boolean"}, {"type": "number", "minimum": 0, "maximum": 1}],
                          "description": "Tekrar desenini kır: her harita kaydırılmış ikinci örnekle gürültü maskesiyle "
                                         "karıştırılır (true veya 0-1 güç). Büyük zemin/duvarlar için."},
        }, required=["material", "maps"], timeout=300.0),

    _tool(
        "blender_make_seamless", "Dokuyu dikişsiz yap",
        "Çalışma klasöründeki bir görüntünün kenarları eşleşen (tekrarlandığında dikiş çizgisi görünmeyen) bir kopyasını "
        "yazar: her eksende görüntü, yarım boy kaydırılmış kopyasıyla kenarlara doğru harmanlanır. Sonuçta "
        "seam_ratio_before/after döner (kenardaki renk sıçramasının görüntü içindeki en güçlü çizgiye oranı: <= ~1 = dikiş görünmez, >>1 = belirgin dikiş). Tek tek yapmak yerine blender_pbr_material seamless=true da "
        "kullanılabilir.",
        {
            "image": FILENAME,
            "output": dict(FILENAME, description="Çıktı yolu (varsayılan '<ad>_seamless.<uzantı>'); png, jpg, exr, tif, webp."),
            "blend": {"type": "number", "minimum": 0.02, "maximum": 0.45,
                      "description": "Geçiş bandı genişliği, kenar başına görüntü oranı (varsayılan 0.25)."},
        }, required=["image"], timeout=180.0),

    _tool(
        "blender_place_on_wall", "Duvara yerleştir",
        "Nesneyi odanın duvarına göre yerleştirir: önü (-Y, MCP kuralı) odanın İÇİNE bakacak şekilde döndürür ve arkasını "
        "duvarın iç yüzüne yaslar (gap). Tablo, ayna, TV, raf, dolap, yatak başlığı, kitaplık için. offset duvar ortasından "
        "uzaklıktır (north/south için +X, east/west için +Y yönünde; create_room ile aynı); center_height veya bottom_height "
        "zeminden yüksekliktir (ikisi de verilmezse yükseklik korunur). Nesnenin önü -Y değilse yaw_offset (derece) verin. "
        "Pencere/kapı boşluğunun önüne düşerse uyarır. Oda: create_room kökü (sahnede tek oda varsa otomatik).",
        {
            "object": NAME,
            "wall": {"type": "string", "enum": ["north", "south", "east", "west"]},
            "room": NAME,
            "offset": {"type": "number", "description": "Duvar ortasından uzaklık (m); verilmezse mevcut konum korunur."},
            "center_height": {"type": "number", "description": "Nesne merkezinin zeminden yüksekliği (tablo için ~1.5)."},
            "bottom_height": {"type": "number", "description": "Nesne altının zeminden yüksekliği (dolap/yatak için 0)."},
            "gap": {"type": "number", "minimum": 0, "maximum": 1, "description": "Duvarla arasındaki boşluk (varsayılan 0.005)."},
            "yaw_offset": {"type": "number", "description": "Nesnenin önü -Y değilse ek Z dönüşü (derece)."},
            "keep_rotation": {"type": "boolean", "description": "Döndürme; yalnızca duvara yasla."},
        }, required=["object", "wall"], timeout=60.0),

    _tool(
        "blender_image_plane", "Görüntüyü düzleme yerleştir",
        "Çalışma klasöründeki bir görüntüyü EN-BOY ORANI KORUNMUŞ dik bir düzleme koyar: tablo, poster, fotoğraf, TV/monitör "
        "ekranı (mode='emissive'), pencere dışı manzara (emissive). height veya width metre verilir, diğeri görüntüden hesaplanır. "
        "frame ile çerçeve (çıta genişliği, derinlik, materyal hazırı) eklenir. Düzlem -Y yönüne bakar; duvara asmak için "
        "blender_place_on_wall kullanın (yönü ve duvara yaslamayı kendisi hesaplar).",
        {
            "image": FILENAME,
            "height": {"type": "number", "exclusiveMinimum": 0},
            "width": {"type": "number", "exclusiveMinimum": 0},
            "name": NAME,
            "location": VEC3,
            "rotation": dict(VEC3, description="Euler XYZ, derece."),
            "parent": dict(NAME, description="Ebeveyn nesne; konum DÜNYA uzayında kalır."),
            "collection": {"type": "string", "maxLength": 255},
            "mode": {"type": "string", "enum": ["surface", "emissive"]},
            "strength": {"type": "number", "minimum": 0, "description": "emissive ışıma gücü (varsayılan 1)."},
            "roughness": {"type": "number", "minimum": 0, "maximum": 1},
            "use_alpha": {"type": "boolean", "description": "PNG saydamlığını kullan (sticker, logo)."},
            "thickness": {"type": "number", "minimum": 0, "maximum": 1, "description": "Tuval/pano kalınlığı (m)."},
            "material": NAME,
            "frame": _obj({
                "width": {"type": "number", "exclusiveMinimum": 0, "description": "Çıta genişliği (varsayılan 0.04)."},
                "depth": {"type": "number", "exclusiveMinimum": 0, "description": "Çerçeve derinliği (varsayılan 0.03)."},
                "preset": {"type": "string", "description": "blender_material_preset adı (varsayılan wood)."},
                "color": COLOR,
                "material": NAME,
            }),
        }, required=["image"], timeout=120.0),

    _tool(
        "blender_create_room", "Oda kur",
        "Tek çağrıda iç mekân kabuğu: zemin, kalın duvarlar (kapı/pencere boşluklarıyla), tavan. size İÇ ölçüdür "
        "[genişlik X, derinlik Y, yükseklik Z]; iç zemin z=0 (location'a göre). Duvarlar: north (+Y), south (-Y), east (+X), "
        "west (-X); opening offset'i duvar ortasından ölçülür (north/south için +X yönünde, east/west için +Y yönünde). "
        "Parçalar '<name>' empty'sine bağlı, 'Structure' koleksiyonunda; UV'ler gerçek ölçekli (world_box). Her açıklık için "
        "bir marker empty döner (lighting_preset interior windows=[...] için). fit_openings (varsayılan true) boşluklara "
        "doğrama takar: pencereye kasa + cam (ışığı geçirir) + iç denizlik, kapıya kasa + kapalı kanat + kol; parça adları "
        "openings[].parts içinde döner. Varsayılan materyaller (açık duvar, ahşap zemin) blender_pbr_material ile "
        "değiştirilebilir.",
        {
            "name": NAME,
            "size": dict(VEC3, description="İç ölçü [genişlik, derinlik, yükseklik] metre (varsayılan [5, 4, 2.8])."),
            "location": dict(VEC3, description="İç zemin merkezinin dünya konumu (varsayılan orijin)."),
            "wall_thickness": {"type": "number", "minimum": 0.02, "maximum": 2},
            "floor_thickness": {"type": "number", "minimum": 0.02, "maximum": 2},
            "ceiling": {"type": "boolean", "description": "Tavan ekle (varsayılan true)."},
            "openings": {"type": "array", "maxItems": 40, "items": _obj({
                "wall": {"type": "string", "enum": ["north", "south", "east", "west"]},
                "kind": {"type": "string", "enum": ["window", "door"]},
                "offset": {"type": "number", "description": "Duvar ortasından uzaklık (m)."},
                "width": {"type": "number", "exclusiveMinimum": 0},
                "height": {"type": "number", "exclusiveMinimum": 0},
                "sill": {"type": "number", "minimum": 0, "description": "Alt kot (pencere varsayılan 0.9, kapı 0)."},
            }, required=["wall"])},
            "wall_color": COLOR,
            "ceiling_color": COLOR,
            "floor_preset": {"type": "string", "description": "Zemin için blender_material_preset adı (varsayılan wood)."},
            "floor_color": COLOR,
            "wall_material": NAME,
            "collection": {"type": "string", "maxLength": 255},
            "fit_openings": {"type": "boolean", "description": "Boşluklara pencere/kapı doğraması tak (varsayılan true)."},
            "frame_color": dict(COLOR, description="Pencere/kapı kasası rengi (varsayılan '#F3F2EE')."),
            "door_color": dict(COLOR, description="Kapı kanadı rengi (ahşap, varsayılan '#8A6440')."),
        }, timeout=300.0),

    _tool(
        "blender_guide", "Kullanım rehberi",
        "Bu MCP ile yüksek kaliteli sonuç üretmek için kısa, uygulanabilir rehber döndürür (Blender'a bağlanmaz). Bir işe "
        "başlamadan önce ilgili konuyu okuyun: workflow (önerilen adımlar), modeling, materials, lighting, camera, rendering, "
        "geometry_nodes, dimensions (gerçek dünya ölçüleri), interior (oda/iç mekân), textures (görüntü dokuları, "
        "PBR haritaları, posterler), troubleshooting.",
        {"topic": {"type": "string", "enum": ["workflow", "modeling", "materials", "lighting", "camera", "rendering",
                                              "geometry_nodes", "dimensions", "interior", "textures", "troubleshooting"]}},
        required=["topic"], read_only=True, idempotent=True, timeout=5.0),

    _tool(
        "blender_launch", "Blender'ı başlat",
        "Blender açık değilse Secure MCP Bridge eklentisi etkin olarak başlatır ve köprü hazır olana kadar bekler. "
        "İsteğe bağlı olarak çalışma klasöründeki bir .blend dosyasını açar. Blender yolu BLENDER_EXE ortam değişkeninden, "
        "Steam kütüphanelerinden veya Program Files'tan otomatik bulunur.",
        {
            "filename": FILENAME,
            "wait_seconds": {"type": "integer", "minimum": 5, "maximum": 300, "description": "Köprü için bekleme (varsayılan 90)."},
        }, timeout=320.0),
]

# Tools handled by the MCP server process itself (not forwarded to Blender).
LOCAL_TOOLS = {"blender_launch", "blender_guide"}

# Tools whose options can delete or irreversibly overwrite data (mesh, nodes, UVs,
# constraints, lights, files) get destructiveHint so clients can ask first.
_ANNOTATION_OVERRIDES = {
    "blender_manage_modifier": {"destructiveHint": True},      # remove / apply
    "blender_object_operation": {"destructiveHint": True},     # join / apply_transforms
    "blender_animation": {"destructiveHint": True},            # delete_keyframe / clear_animation
    "blender_collection": {"destructiveHint": True},           # delete
    "blender_export": {"destructiveHint": True},               # overwrite=true
    "blender_create_mesh": {"destructiveHint": True},          # replace_object
    "blender_edit_mesh": {"destructiveHint": True},
    "blender_node_graph": {"destructiveHint": True},           # clear / remove_nodes
    "blender_constraint": {"destructiveHint": True},           # remove / clear
    "blender_lighting_preset": {"destructiveHint": True, "idempotentHint": True},
    "blender_uv_unwrap": {"destructiveHint": True, "idempotentHint": True},
    "blender_batch": {"destructiveHint": True},
    "blender_launch": {"idempotentHint": True},
    "blender_boolean": {"destructiveHint": True},
}
for _t in TOOLS:
    _t["annotations"].update(_ANNOTATION_OVERRIDES.get(_t["name"], {}))

TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}


def public_tool_list():
    """Tool list as sent to MCP clients (internal keys removed)."""
    out = []
    for t in TOOLS:
        out.append({k: v for k, v in t.items() if not k.startswith("_")})
    return out
