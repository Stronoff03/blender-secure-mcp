"""
MCP prompts: ready-made, user-invoked workflows (shown as slash commands in
clients such as Claude Code: /mcp__blender__<name>). Standard library only.
"""

PROMPTS = [
    {
        "name": "sahne_kur",
        "title": "Açıklamadan sahne kur",
        "description": "Bir metin açıklamasından tam bir Blender sahnesi kurar (modelleme, materyal, ışık, kamera, render).",
        "arguments": [
            {"name": "aciklama", "description": "Sahnenin açıklaması (örn. 'sisli ormanda ahşap kulübe')", "required": True},
            {"name": "stil", "description": "low-poly, gerçekçi, stilize ... (isteğe bağlı)", "required": False},
        ],
        "template": (
            "Blender'da şu sahneyi kur: {aciklama}\nStil: {stil}\n\n"
            "Çalışma şekli:\n"
            "1. blender_status ile bağlantıyı kontrol et; bağlanamazsan blender_launch çağır.\n"
            "2. blender_get_scene_info ile mevcut sahneye bak; temizlemem gerekiyorsa önce bana sor.\n"
            "3. Önce blender_guide topic='workflow' ve 'dimensions' oku; nesneleri gerçek ölçülerle planla.\n"
            "4. Modelle: create_object / create_shape (lathe, prism, rounded_box ...) / create_mesh / edit_mesh / boolean. "
            "İlgili adımları blender_batch içinde grupla ve screenshot_after ile aynı çağrıda sonucu gör.\n"
            "5. Yerleştir: koordinat hesaplamak yerine blender_arrange (on_top_of, drop, grid, circle).\n"
            "6. Materyaller: blender_material_preset; özel görünüm gerekiyorsa node_graph (önce action='inspect').\n"
            "7. Çevre detayları için scatter; kadraj için setup_camera (orbit_azimuth/orbit_elevation + frame_objects); "
            "ardından lighting_preset.\n"
            "8. blender_scene_audit çalıştır; error ve warning'leri 'fix' alanındaki araçla düzelt.\n"
            "9. blender_viewport_screenshot (views=['camera','front','top'], shading='MATERIAL') ile sonucu GÖR ve düzelt.\n"
            "10. render_settings quality='preview' + blender_render; analysis.verdict 'ok' değilse hint'i uygula. "
            "Sonucu bana göster."
        ),
    },
    {
        "name": "oda_kur",
        "title": "İç mekân / oda kur",
        "description": "Açıklamadan mobilyalı, dokulu ve ışıklandırılmış bir oda kurar; çalışma klasöründeki üretilmiş "
                       "görselleri (doku, tablo, poster) kullanır ve render alır.",
        "arguments": [
            {"name": "aciklama", "description": "Oda tarifi (örn. 'akşamüstü ışığı alan İskandinav salon, 5x4 m')", "required": True},
            {"name": "stil", "description": "modern, rustik, endüstriyel ... (isteğe bağlı)", "required": False},
            {"name": "asset_klasoru", "description": "Çalışma klasöründe görsellerin bulunduğu alt klasör (örn. 'assets')",
             "required": False},
        ],
        "template": (
            "Blender'da şu odayı kur: {aciklama}\nStil: {stil}\nGörsel klasörü: {asset_klasoru}\n\n"
            "1. blender_status (bağlanamazsan blender_launch). Önce blender_guide topic='interior', 'textures' ve 'dimensions' oku.\n"
            "2. blender_list_workspace ile görsel klasöründeki dosyaları listele; hangisinin zemin/duvar/kumaş dokusu, "
            "hangisinin tablo/poster/manzara olduğunu adlarından ve boyutlarından çıkar.\n"
            "3. blender_get_scene_info; sahne doluysa temizlemeden önce bana sor.\n"
            "4. blender_create_room ile kabuğu kur (pencere ve kapı boşluklarıyla; doğramalar otomatik takılır); dönen "
            "marker adlarını sakla.\n"
            "5. Mobilyayı gerçek ölçülerle ve önü -Y olacak şekilde modelle (create_shape rounded_box/lathe, create_object, "
            "edit_mesh); parçaları ana parçaya parent et. Zemine blender_arrange mode='drop'; duvara dayalı her şeyi "
            "blender_place_on_wall ile yerleştir. blender_batch + screenshot_after kullan.\n"
            "6. Dokular: tekrar eden yüzeylerde blender_pbr_material (gerçekçi tile_size_m, seamless=true, anti_tile=true; "
            "yalnızca renk görseli varsa derive={{'roughness': true, 'bump': 0.3}}); tablo/poster için blender_image_plane "
            "(frame ile) + blender_place_on_wall center_height=1.5; pencere dışı manzarayı image_plane mode='emissive' "
            "ile pencerenin dışına koy. Görsel olmayan yüzeylerde blender_material_preset.\n"
            "7. Kamera: blender_setup_camera inside=<oda> (orbit_azimuth ile en iyi köşe). Işık: blender_lighting_preset "
            "preset='interior' inside=<oda> windows=[pencere marker'ları] practicals=[lambalar].\n"
            "8. blender_scene_audit; error/warning'leri 'fix' alanındaki araçla düzelt.\n"
            "9. render_settings engine='CYCLES' quality='preview' + blender_render; analysis.verdict 'ok' değilse hint'i uygula. "
            "Sonra quality='final', blender_save_file. Render'ı ve kullandığın görsellerin listesini bana göster."
        ),
    },
    {
        "name": "urun_cekimi",
        "title": "Ürün çekimi (product shot)",
        "description": "Sahnedeki bir nesne için stüdyo ürün çekimi kurar ve render alır.",
        "arguments": [
            {"name": "nesne", "description": "Çekimi yapılacak nesnenin adı", "required": True},
            {"name": "fon_rengi", "description": "Fon rengi, '#RRGGBB' (isteğe bağlı)", "required": False},
        ],
        "template": (
            "'{nesne}' nesnesi için profesyonel bir ürün çekimi hazırla. Fon rengi: {fon_rengi}.\n\n"
            "1. blender_get_object_info ile nesnenin boyutunu ve konumunu öğren.\n"
            "2. setup_camera: lens 85, orbit_azimuth 30, orbit_elevation 20, frame_objects=['{nesne}'] (isteğe göre fstop ile "
            "hafif alan derinliği).\n"
            "3. lighting_preset preset='studio', target_objects=['{nesne}'], backdrop=true, backdrop_color=fon rengi "
            "(kavisli sonsuz fon otomatik oluşur; kamerayı önce kurduğun için fon kameranın karşısına gelir).\n"
            "4. blender_scene_audit ile kadrajı ve ışığı doğrula.\n"
            "5. render_settings: engine='CYCLES', 1920x1080, quality='preview'; blender_render ile 'renders/urun_{nesne}.png' "
            "kaydet. analysis.verdict 'ok' değilse lighting_preset intensity değerini ayarlayıp tekrarla.\n"
            "6. Beğenilince quality='final' ile son render'ı al."
        ),
    },
    {
        "name": "sahne_incele",
        "title": "Sahneyi incele ve raporla",
        "description": "Açık sahneyi değiştirmeden inceler: nesneler, materyaller, olası sorunlar.",
        "arguments": [],
        "template": (
            "Açık Blender sahnesini HİÇBİR ŞEYİ DEĞİŞTİRMEDEN incele ve kısa bir Türkçe rapor ver.\n"
            "Yalnızca salt-okunur araçlar kullan: blender_status, blender_get_scene_info (has_more ise next_offset ile "
            "sayfala), blender_scene_audit (otomatik sorun listesi), blender_measure, blender_get_object_info, "
            "blender_get_property, blender_node_graph action='inspect', blender_viewport_screenshot.\n"
            "Raporda: nesne sayısı ve türleri, materyalsiz nesneler, uygulanmamış ölçekler (scale != 1), çok yüksek "
            "poligonlu nesneler, kamera/ışık durumu, render ayarları ve iyileştirme önerileri."
        ),
    },
    {
        "name": "prosedurel_materyal",
        "title": "Prosedürel materyal",
        "description": "Açıklamadan node tabanlı prosedürel materyal oluşturup nesnelere atar.",
        "arguments": [
            {"name": "materyal", "description": "Materyal tarifi (örn. 'eskimiş pirinç', 'çatlak beton')", "required": True},
            {"name": "nesneler", "description": "Virgülle ayrılmış nesne adları", "required": True},
        ],
        "template": (
            "'{materyal}' görünümünde prosedürel bir materyal oluştur ve şu nesnelere ata: {nesneler}.\n\n"
            "1. Gerekirse blender_uv_unwrap ile UV aç.\n"
            "2. blender_node_graph target_type='material' ile Noise/Voronoi/Musgrave(Noise)/Wave dokuları, ColorRamp ve "
            "Bump node'larını kur; Principled BSDF girişlerine bağla. Sonuçta invalid_links varsa düzelt.\n"
            "3. viewport_screenshot shading='MATERIAL' ile yakından bak, ölçek ve renkleri ayarla."
        ),
    },
]

_BY_NAME = {p["name"]: p for p in PROMPTS}


def list_prompts():
    return [{k: v for k, v in p.items() if k != "template"} for p in PROMPTS]


def get_prompt(name, arguments):
    p = _BY_NAME.get(name)
    if p is None:
        raise KeyError("Bilinmeyen prompt: %s" % name)
    values = {}
    for arg in p["arguments"]:
        val = arguments.get(arg["name"])
        if arg.get("required") and not val:
            raise KeyError("Eksik zorunlu argüman: %s" % arg["name"])
        values[arg["name"]] = str(val)[:2000] if val else "(belirtilmedi)"
    text = p["template"].format(**values)
    return {"description": p["description"], "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
