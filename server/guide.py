"""
blender_guide content: short, actionable know-how for AI agents using this server.
Served locally (no Blender connection needed). Standard library only.
"""

GUIDE = {
    "workflow": """\
ÖNERİLEN İŞ AKIŞI (az çağrı, yüksek kalite)
1. blender_status -> bağlı değilse blender_launch. Mevcut sahne: blender_get_scene_info (detail='brief').
2. PLANLA: nesneleri, gerçek ölçülerini (metre; blender_guide topic='dimensions') ve adlarını önceden belirle.
   Anlamlı adlar ver (Masa, Masa_Ayak_1); sonraki çağrılar adla çalışır.
3. KUR: ilgili adımları blender_batch içinde grupla ve screenshot_after ile aynı çağrıda sonucu gör:
   {"commands": [...], "screenshot_after": {"views": ["iso", "front"]}}
4. YERLEŞTİR: koordinat hesaplama; blender_arrange kullan (relation='on_top_of', mode='drop', 'grid', 'circle').
   Şüphedeysen blender_measure ile boşluk/iç içe geçmeyi sayısal doğrula.
5. GÖRÜNÜM: blender_material_preset (hazır, ayarlı materyaller) -> gerekiyorsa blender_node_graph ile özelleştir.
   blender_lighting_preset (ürün için backdrop=true) + blender_setup_camera (orbit_azimuth/orbit_elevation + frame_objects).
6. DENETLE: blender_scene_audit -> error ve warning'leri 'fix' alanındaki araçla düzelt, tekrar denetle.
7. GÖR: blender_viewport_screenshot views=['camera'] shading='MATERIAL' (hızlı) -> sorun yoksa
   blender_render_settings quality='preview' + blender_render. 'analysis.verdict' ok değilse hint'i uygula.
8. Son render: quality='final'. İstenirse blender_save_file / blender_export.
İPUÇLARI
- Bir aracın/node'un/modifier'ın parametresini tahmin etme: node_graph action='search_nodes'/'describe_nodes',
  manage_modifier action='describe', blender_get_property ile keşfet.
- Hata mesajları benzer adları ve doğru aracı önerir; mesajı oku, aynı çağrıyı körlemesine tekrarlama.
- Her değişiklik blender_undo ile geri alınır. blender_execute_python son çaredir.""",

    "modeling": """\
MODELLEME
- Önce doğru aracı seç:
  * Basit gövde -> blender_create_object (cube, cylinder, uv_sphere, cone, torus, plane ...).
  * Dönel cisim (vazo, şişe, bardak, kase, lamba, sütun, tekerlek) -> blender_create_shape kind='lathe', profile=[[r, z], ...].
  * Düz profilden yükseltme (duvar, zemin planı, levha, harf) -> kind='prism', outline=[[x, y], ...].
  * Mobilya/cihaz gövdesi -> kind='rounded_box' (keskin köşeli küp yapay görünür).
  * Boru/halka -> 'tube'; merdiven -> 'stairs'; kablo/boru hattı -> create_object kind='curve' + bevel_depth.
  * Tamamen özel şekil -> blender_create_mesh (vertices + faces).
- Delik/oyuk/pencere -> blender_boolean (DIFFERENCE). Kesici nesne hedefi tam delip geçmeli (biraz taşır).
- Detay: blender_edit_mesh (extrude/inset/bevel; select_normal=[0,0,1] ile üst yüz). Tekrar: duplicate_object,
  manage_modifier ARRAY/MIRROR. Organik yumuşaklık: SUBSURF (levels 2) + smooth.
- GERÇEKÇİLİK: gerçek nesnelerde keskin kenar yoktur -> kenarlara küçük bevel (BEVEL modifier width 0.005-0.02, segments 2-3)
  veya rounded_box. Yuvarlak yüzeylerde smooth=true.
- Parçaları ana nesneye bağla (modify_object parent=...) ki birlikte taşınsın; arrange/measure hiyerarşiyi bütün olarak ele alır.
- Ölçek 1 kalsın: boyutu create parametreleriyle ver; scale kullandıysan object_operation apply_transforms.
- Taban z=0'da, yukarı +Z, ön taraf -Y. Nesneleri üst üste koymak için arrange relation='on_top_of'.""",

    "materials": """\
MATERYAL
- İlk tercih blender_material_preset: değerler fiziksel olarak ayarlı. color ile renk, scale ile desen sıklığı değişir.
  Örn. {"preset": "wood", "objects": ["Masa"], "color": "#5A3A1E", "scale": 2}.
- Düz renkli basit yüzey -> blender_set_material (base_color, roughness, metallic).
- PBR kuralları: metallic ya 0 ya 1 (ara değer sadece kir/pas geçişinde). Metalin rengi base_color'dan gelir.
  Roughness: ayna 0-0.05, cilalı 0.1-0.25, saten 0.3-0.5, mat 0.6-0.9. Saf siyah (0,0,0) ve saf beyaz (1,1,1) kullanma;
  0.02-0.9 aralığında kal. Cam: transmission 1, ior 1.45, roughness 0.
- Cam/su EEVEE'de sınırlı görünür; gerçekçi kırılma için render_settings engine='CYCLES'.
- Özel prosedürel materyal: blender_node_graph. Önce action='inspect' (preset'in kurduğu ağacı gör), tür adları için
  action='search_nodes', soketler için 'describe_nodes'. Çok kullanılanlar: ShaderNodeTexNoise, ShaderNodeTexVoronoi,
  ShaderNodeTexWave, ShaderNodeTexBrick, ShaderNodeValToRGB (ColorRamp), ShaderNodeBump, ShaderNodeMix, ShaderNodeMapping,
  ShaderNodeTexCoord. build sonucunda 'invalid_links' dönerse düzelt.
- Görüntü dokusu: tek görsel için set_material image_texture; çoklu harita (roughness/normal...) ve gerçek ölçekli tekrar
  için blender_pbr_material (ayrıntı: topic='textures'). Nesnede UV olmalı (blender_uv_unwrap method='world_box').
- Işıyan yüzey (ekran, lamba, neon): preset 'emissive'/'neon' + strength.""",

    "lighting": """\
IŞIK
- Hızlı ve iyi sonuç: blender_lighting_preset. three_point (genel nesne), studio (ürün; backdrop=true ile sonsuz fon),
  outdoor (güneş + gökyüzü; sun_elevation düşük = uzun gölge, sıcak hava), dramatic (tek sert ışık), night.
  Işıklar hedef nesnelerin boyutuna ve KAMERA yönüne göre yerleşir -> önce kamerayı kur, sonra preset'i çağır.
- Parlaklık: render 'analysis.verdict' overexposed ise intensity'yi yarıya indir; underexposed ise 2 katına çıkar
  (veya render_settings exposure ±1).
- Elle ışık (create_object kind='light'): AREA yumuşak gölge verir (light_size büyük = daha yumuşak). Ölçülmüş güç kuralı:
  ana (key) AREA ışık için doğru pozlama ≈ 10 × mesafe² W (1 m -> 10 W, 3 m -> 90 W, 10 m -> 1000 W); dolgu ışığı bunun
  ~1/3'ü. SUN gücü W/m²'dir: 3 = açık güneş, 1 = bulutlu. Blender'ın 1000 W gibi büyük değerleri yakın mesafede patlar.
- İç mekan: blender_lighting_preset preset='interior' inside=<oda> (tavan, pencere, güneş ve lamba ışıklarını odanın İÇİNE
  koyar; ayrıntı: topic='interior'). Diğer hazırlar nesnenin etrafına yerleşir ve odada duvarların dışında kalır.
- Dünya: set_world mode='sky' (dış mekan; güneşi içerir), 'color' (stüdyo), 'hdri' (çalışma klasöründe .hdr/.exr varsa en
  gerçekçisi). strength 1.0 her modda doğru pozlanmış ortam ışığıdır; beyaz dünya + strength 1 tek başına nesneyi düzgün aydınlatır.
- Hiç ışık yoksa ve dünya siyahsa render simsiyah çıkar: blender_scene_audit bunu 'no_light' olarak bildirir.""",

    "camera": """\
KAMERA VE KOMPOZİSYON
- En kolayı: blender_setup_camera {"orbit_azimuth": 35, "orbit_elevation": 20, "frame_objects": ["..."], "lens": 50}.
  azimuth 0 = önden (-Y), 90 = sağdan, 180 = arkadan. Üç çeyrek bakış (30-45°) ve 15-30° yükseklik çoğu nesne için en iyisidir.
- Lens: 24-35 mm geniş (iç mekan, mimari), 50 mm doğal, 85-135 mm ürün/portre (perspektif bozulması az).
- frame_objects'e yalnızca ANA nesneleri ver (zemini verme), yoksa nesne karede küçük kalır. Daha sıkı kadraj:
  distance_factor 0.8; daha geniş: 1.3.
- Alan derinliği: dof_object + fstop (1.8-4 belirgin bulanıklık; küçük nesnelerde etkili).
- Kontrol: blender_scene_audit 'framing.frame_fill_pct' (%15-70 iyi) ve 'cropped'/'out_of_frame' uyarıları;
  blender_viewport_screenshot view='camera'.
- Kamerayı nesneye kilitlemek için blender_constraint TRACK_TO (animasyonda hedefi takip eder).
- İç mekân: setup_camera inside=<oda> (+ orbit_azimuth, eye_height); orbit/frame_objects kamerayı duvarın arkasına koyar.""",

    "rendering": """\
RENDER
- Akış: viewport_screenshot (saniyenin altında) -> render_settings quality='draft' veya 'preview' + render -> beğenince
  quality='final'.
- Motor: EEVEE hızlıdır (saniyeler), önizleme ve stilize işler için iyi. CYCLES fiziksel doğrudur (cam, yansıma, yumuşak
  gölge, iç mekan) ama yavaştır; device='GPU' varsa kullan. WORKBENCH yalnızca kil/şekil kontrolü içindir.
- Çözünürlük: deneme 960x540, sunum 1920x1080. Kare ürün görseli 1080x1080.
- render sonucu 'analysis': verdict ok değilse hint'i uygula ve tekrar render al (görüntüyü görebiliyorsan ayrıca bak).
- Renk: view_transform 'AgX' (varsayılan, doğal), 'Standard' (doygun/grafik), 'Filmic'. Kontrast için 'look' ayarı;
  geçerli seçenekleri blender_get_property target_type='scene' path='view_settings' ile gör (sürüme göre adlar değişir).
- Saydam arka plan: transparent_background=true (PNG). Dosyalar yalnızca çalışma klasörüne yazılır (blender_list_workspace).
- Uzun render'da zaman aşımı: blender_render timeout_seconds değerini artır.""",

    "geometry_nodes": """\
GEOMETRY NODES
- blender_node_graph target_type='geometry_nodes', target=<nesne adı>. Modifier ve grup yoksa oluşturulur; başlangıçta
  'Group Input'.Geometry -> 'Group Output'.Geometry bağlıdır. Araya node eklerken o bağlantıyı remove_links ile kaldır.
- Tür adlarını ara: action='search_nodes', query='instance' / 'distribute' / 'curve'. Soketleri öğren: action='describe_nodes'.
  Sık kullanılanlar: GeometryNodeDistributePointsOnFaces, GeometryNodeInstanceOnPoints, GeometryNodeRealizeInstances,
  GeometryNodeMeshToPoints, GeometryNodeObjectInfo, GeometryNodeJoinGeometry, GeometryNodeSetPosition,
  GeometryNodeTransform, GeometryNodeMeshCube/Cylinder/UVSphere/Grid, GeometryNodeSubdivisionSurface, ShaderNodeMath,
  FunctionNodeRandomValue, GeometryNodeInputPosition, ShaderNodeTexNoise.
- Parametreleri dışarı aç: interface=[{"name": "Yoğunluk", "socket_type": "NodeSocketFloat", "default_value": 10}] ve
  'Group Input' çıkışından bağla; değerini modifier_inputs={"Yoğunluk": 25} ile değiştir.
- Basit dağıtım için node kurmaya gerek yok: blender_scatter (yüzeye rastgele kopya) çoğu zaman yeterli ve daha hızlıdır.
- build sonucunda 'invalid_links' varsa soket türleri uyuşmuyor demektir; describe_nodes ile kontrol et.""",

    "dimensions": """\
GERÇEK DÜNYA ÖLÇÜLERİ (metre; 1 Blender birimi = 1 m)
İnsan boyu 1.7 | göz hizası 1.6 | kapı 0.9 x 2.1 | tavan 2.6-2.8 | duvar kalınlığı 0.15-0.25 | pencere alt kotu 0.9
Yemek masası 1.6 x 0.9, yükseklik 0.75 | çalışma masası 1.4 x 0.7 x 0.75 | sehpa yükseklik 0.4-0.45 | tezgah yüksekliği 0.9
Sandalye oturma yüksekliği 0.45, toplam 0.9 | koltuk oturma 0.42, derinlik 0.9, 3'lü genişlik 2.1 | tabure 0.65-0.75
Çift kişilik yatak 1.6 x 2.0, yükseklik 0.5 | gardırop derinlik 0.6, yükseklik 2.1 | kitaplık raf arası 0.3, derinlik 0.25
Bardak çap 0.07, yükseklik 0.1-0.14 | kupa 0.08 x 0.095 | tabak çap 0.26 | şişe 0.07 x 0.3 | vazo 0.12 x 0.3 | kitap 0.15 x 0.22 x 0.03
Monitör 24" 0.54 x 0.32 | laptop 0.32 x 0.22 x 0.018 | telefon 0.072 x 0.15 x 0.008 | klavye 0.44 x 0.14
Araba 4.5 x 1.8 x 1.45, tekerlek çapı 0.65 | bisiklet 1.75 x 1.05 | sokak lambası 6-8 | yetişkin ağaç 6-15 | çalı 0.5-1.5
Merdiven basamağı: yükseklik (rise) 0.17-0.18, derinlik (run) 0.27-0.30 | korkuluk 0.9-1.0
Kural: bevel/yuvarlatma nesne boyutunun ~%1-3'ü; küçük objeler (bardak) için 0.001-0.003, mobilya için 0.005-0.02.""",

    "interior": """\
İÇ MEKÂN / ODA
1. Kabuk: blender_create_room {"name": "Salon", "size": [5, 4, 2.8], "openings": [{"wall": "north", "kind": "window",
   "width": 1.6, "height": 1.4, "offset": 0.5}, {"wall": "east", "kind": "door", "offset": -1.0}]}.
   size İÇ ölçüdür; iç zemin z=0. Dönen 'openings' marker adlarını ve 'interior_bbox' değerini sakla.
   Boşluklara doğrama otomatik takılır (pencere: kasa + ışığı geçiren cam + iç denizlik; kapı: kasa + kanat + kol);
   istemiyorsan fit_openings=false. Renk: frame_color, door_color.
2. Mobilya: gerçek ölçüler (topic='dimensions'), ÖNÜ -Y olacak şekilde modelle. Zemine oturtmak için blender_arrange
   mode='drop'. Duvara dayalı her şey (dolap, kitaplık, yatak başlığı, TV ünitesi, tablo, ayna, raf) için
   blender_place_on_wall {"object": "Dolap", "wall": "east", "offset": -0.8, "bottom_height": 0}: nesneyi odaya
   bakacak şekilde döndürür ve duvara yaslar; asılı şeyler için center_height (tablo ~1.5). Kapının önünü kapatırsa
   uyarır. Parçaları ana parçaya parent et (duplicate_object çocukları da kopyalar).
3. Kamera: blender_setup_camera {"inside": "Salon", "orbit_azimuth": 30, "eye_height": 1.5}. azimuth hangi duvarın
   önünden bakılacağını seçer (0 = güney/-Y duvarı). lens verilmezse odayı sığdıran 14-35 mm seçilir. orbit/frame_objects
   iç mekânda KULLANMA (kamera duvarın arkasına düşer).
4. Işık: kamerayı kurduktan sonra blender_lighting_preset {"preset": "interior", "inside": "Salon",
   "windows": ["Salon_Window_1"], "practicals": ["Lambader"], "sun_elevation": 25}. Akşamüstü: sun_elevation 10-20,
   gece: windows verme + practicals + intensity 0.6. Diğer hazırlar (three_point, studio...) iç mekânda duvar dışında kalır;
   scene_audit bunu 'light_outside_room' olarak bildirir.
5. Render: iç mekân için engine='CYCLES' (pencere portalı, yumuşak sekme ışığı), denoise açık, quality='preview' ile dene.
   Karanlıksa önce render_settings exposure +1, sonra lighting_preset intensity.
6. Lamba gövdesi parlasın istiyorsan abajura material_preset 'emissive' + strength 2-5 (ışığı practicals verir).""",

    "textures": """\
GÖRÜNTÜ DOKULARI (üretilmiş / indirilmiş görseller)
- Dosyalar MCP çalışma klasöründe olmalı (blender_list_workspace). Örn. textures/parke_albedo.png.
- Tekrar eden yüzey (zemin, duvar, kumaş, halı deseni):
  1. blender_uv_unwrap {"objects": [...], "method": "world_box"}: 1 UV birimi = 1 m, nesne ölçeğinden bağımsız.
  2. blender_pbr_material {"material": "Parke", "maps": {"base_color": "textures/parke.png", "roughness": "...",
     "normal": "..."}, "tile_size_m": 1.2, "objects": ["Salon_Floor"]}. tile_size_m = görselin kapsadığı gerçek alan.
  UV istemiyorsan projection='BOX' (ölçek uygulanmış olmalı: object_operation apply_transforms).
- Renk uzayı otomatik: base_color/emission sRGB, roughness/metallic/normal/height/ao/alpha Non-Color.
  node_graph ile elle kurarken properties {"image": "textures/x.png", "colorspace": "Non-Color"}.
- Üretilmiş görsel genelde TEK renk görselidir. Eksik haritaları türet:
  "derive": {"roughness": true, "bump": 0.3} (koyu yerler = derz/oluk: daha pürüzlü ve çukur). Gerçek roughness/normal
  haritası verilmişse o kullanılır.
- Üretilmiş görseller kenardan eşleşmez, döşenince DİKİŞ çizgisi çıkar: "seamless": true her haritanın
  '<ad>_seamless.png' kopyasını yazar ve kullanır (tek görsel için blender_make_seamless).
- Büyük yüzeyde tekrar deseni göze batar: "anti_tile": true (veya 0-1) aynı dokuyu kaydırılmış ikinci örnekle gürültü
  maskesine göre karıştırır. Zemin/duvar için önerilen: {"seamless": true, "anti_tile": true, "derive": {...}}.
- Tablo/poster/fotoğraf: blender_image_plane {"image": "art/tablo1.png", "height": 0.7, "frame": {"width": 0.04,
  "preset": "wood", "color": "#2B1D14"}} -> blender_place_on_wall {"object": "<ad>", "wall": "east",
  "center_height": 1.5, "offset": 0.3}: döndürmeyi ve duvara yaslamayı kendisi yapar.
- TV/monitör ekranı ve pencere dışı manzara: image_plane mode='emissive' strength 1-3; manzarayı pencerenin 0.5-1 m
  dışına, pencereye bakacak şekilde (rotation) yerleştir.
- Kitap sırtı, etiket gibi küçük baskılar: image_plane (küçük height) veya pbr_material + UV.""",

    "troubleshooting": """\
SORUN GİDERME
- Render simsiyah -> ışık yok / kamera nesnenin içinde ya da ters bakıyor. blender_scene_audit; lighting_preset; setup_camera orbit.
- Render bembeyaz (overexposed) -> ışık çok güçlü: lighting_preset intensity 0.3-0.5 veya render_settings exposure -1.5.
- Nesne karede yok/küçük -> setup_camera frame_objects (zemini dahil etme), distance_factor.
- Nesne pembe -> görüntü dokusu eksik. Düz gri -> materyal yok (material_preset). Desen esnemiş -> ölçek uygulanmamış
  (object_operation apply_transforms) veya scale parametresi.
- Yüzeyde karanlık lekeler/ters gölge -> normaller: object_operation recalculate_normals; negatif ölçek varsa apply_transforms.
- Köşeli görünen yuvarlak yüzey -> smooth=true / object_operation shade_smooth; kaba silüet için segments artır veya SUBSURF.
- Boolean işe yaramadı -> kesici hedefle kesişmiyor (blender_measure) ya da mesh manifold değil (merge_by_distance); solver='EXACT'.
- Nesneler havada/iç içe -> blender_arrange mode='drop' veya relation='on_top_of'.
- "Nesne bulunamadı" -> mesajdaki benzer adları kullan; Blender aynı adı ikinci kez 'Ad.001' yapar (dönen 'name' alanına bak).
- execute_python reddedildi -> KISITLI mod: import/dosya/sistem yok. Yapılandırılmış araçları kullan; gerçekten gerekiyorsa
  kullanıcı Blender'da N > MCP panelinden o oturum için 'Tam' modu açabilir.
- Dosya yolu reddedildi -> yalnızca çalışma klasöründe göreli yol ('renders/a.png'); blender_list_workspace.
- Viewport görüntüsü alınamıyor -> Blender arka planda (arayüzsüz) çalışıyor; blender_render kullan.
- Blender yanıt vermiyor -> uzun işlem sürüyor olabilir (render); zaman aşımını artır. Köprü kapalıysa N > MCP > Köprüyü Başlat.""",
}


def get_guide(topic):
    text = GUIDE.get(topic)
    if text is None:
        raise KeyError("Bilinmeyen konu: %s. Konular: %s" % (topic, ", ".join(GUIDE)))
    return text
