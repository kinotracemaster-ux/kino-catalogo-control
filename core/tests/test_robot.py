"""Pruebas del robot por nombre de archivo, la entrada de agotados y el mapa de álbumes."""
import json
from unittest import mock

from django.conf import settings

from django.test import TestCase

from core.executor import gphotos, worker
from core.executor.gphotos import PhotoInfo, RobotError
from core.executor.photos import PlaywrightExecutor, Result
from core.management.commands.import_album_map import load_rows
from core.models import Album, AlbumImage, Command, PhotoBlock, Product, Visibility
from core.services import agotados, decisions

PANEL = """Información
Añadir una descripción
Álbumes
CURREN DAMA
49 elementos · Compartido · 7 sept
PRUEBA ROBOT KINO
9 elementos · Compartido · 7 sept
Detalles
7 sept
C9102L-1.png
"""


class HelperTests(TestCase):
    def test_busqueda_sin_extension(self):
        self.assertEqual(gphotos.search_term("C9102L-1.png"), "C9102L-1")
        self.assertEqual(gphotos.search_term(" CJ-447.5.webp "), "CJ-447.5")

    def test_lee_nombre_y_albumes(self):
        self.assertEqual(gphotos.parse_filename("Nombre del archivo: C9102L-1.png"), "C9102L-1.png")
        self.assertEqual(gphotos.parse_albums(PANEL), ["CURREN DAMA", "PRUEBA ROBOT KINO"])
        self.assertEqual(gphotos.parse_albums("Detalles\nx.png"), [])

    def test_coincidencia_exacta_de_archivo(self):
        infos = [PhotoInfo("h1", "l", "C9110L-5.png", []), PhotoInfo("h2", "l", "C9110L-5.jpg", [])]
        self.assertEqual([i.href for i in gphotos.pick_exact(infos, "C9110L-5.jpg")], ["h2"])

    def test_papelera_prohibida(self):
        gphotos.check_menu_item("Eliminar del álbum")
        for bad in ("Mover a la papelera", "Eliminar álbum", "Eliminar"):
            with self.assertRaises(RobotError):
                gphotos.check_menu_item(bad)


class FakeRobot:
    def __init__(self, albums_by_file):
        self.albums = albums_by_file
        self.calls = []

    def remove(self, filename, album, url, dry_run=True):
        self.calls.append(("remove", filename, album, dry_run))
        if dry_run:
            raise RobotError("DRY_RUN", "sim")
        self.albums[filename].discard(album)
        return "HIDDEN"

    def add(self, filename, album, dry_run=True):
        self.calls.append(("add", filename, album, dry_run))
        self.albums[filename].add(album)
        return "VISIBLE"

    def check_album_link(self, url):
        self.calls.append(("link", url))


class FlowTests(TestCase):
    def setUp(self):
        self.album = Album.objects.create(
            name="PRUEBA ROBOT KINO", share_url="https://photos.app.goo.gl/test", owner_account="ventas", authorized=True
        )
        rows = [
            {"Álbum": "PRUEBA ROBOT KINO", "SKU": "C9102L", "Archivo": f"C9102L-{n}.png"} for n in range(1, 6)
        ] + [
            {"Álbum": "PRUEBA ROBOT KINO", "SKU": "", "Archivo": "x.webp"},
            {"Álbum": "OTRO", "SKU": "A1", "Archivo": "A1-1.png"},
        ]
        self.stats = load_rows(rows)
        self.product = Product.objects.get(sku="C9102L")

    def test_mapa_importado(self):
        self.assertEqual(self.stats["nuevas"], 7)  # 5 + x.webp sin SKU + la de «OTRO» (álbum nuevo sin enlace)
        self.assertEqual(self.stats["sin_sku"], 1)
        self.assertEqual(self.stats["albumes_creados"], {"OTRO"})
        otro = Album.objects.get(name="OTRO")
        self.assertEqual((otro.share_url, otro.authorized), (None, False))  # el robot no lo toca
        self.assertEqual(load_rows([{"Álbum": "PRUEBA ROBOT KINO", "SKU": "C9102L", "Archivo": "C9102L-1.png"}])["nuevas"], 0)
        ai = AlbumImage.objects.first()
        self.assertTrue(ai.mapping_verified)
        self.assertTrue(ai.photos_item_locator.startswith("C9102L-"))

    def _run(self, robot, dry_run=False):
        with mock.patch.dict(settings.KINO, PHOTOS_DRY_RUN=dry_run):
            ex = PlaywrightExecutor(robot_factory=lambda: robot)
            with mock.patch.object(worker, "get_executor", return_value=ex):
                return worker.run_once()

    def test_agotado_quita_las_5_fotos_y_restaura(self):
        robot = FakeRobot({f"C9102L-{n}.png": {"PRUEBA ROBOT KINO"} for n in range(1, 6)})
        decisions.block_product(self.product, None, "Agotado desde la app")
        self.assertEqual(self._run(robot), 5)
        self.assertEqual(Command.objects.filter(status="CONFIRMED", action="REMOVE").count(), 5)
        self.assertTrue(all(not a for a in robot.albums.values()))
        self.assertEqual(AlbumImage.objects.filter(observed_state=Visibility.HIDDEN).count(), 5)

        decisions.release_block(self.product, None)  # sin inventario cargado: queda sin recalcular
        self.assertEqual(Command.objects.filter(action="ADD").count(), 0)

    def test_simulacion_no_cambia_nada(self):
        robot = FakeRobot({f"C9102L-{n}.png": {"PRUEBA ROBOT KINO"} for n in range(1, 6)})
        decisions.block_product(self.product, None, "x")
        self._run(robot, dry_run=True)
        self.assertEqual(Command.objects.filter(status="NEEDS_HUMAN", error_code="DRY_RUN").count(), 5)
        self.assertTrue(all(a for a in robot.albums.values()))


class ApiTests(TestCase):
    def setUp(self):
        patcher = mock.patch.dict(settings.KINO, API_TOKEN="secreto-123")
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("A", "B"):
            Album.objects.create(name=name, share_url=f"https://photos.app.goo.gl/{name}", owner_account="v", authorized=True)
        load_rows([{"Álbum": a, "SKU": "C9102L", "Archivo": f"C9102L-{n}.png"} for a in ("A", "B") for n in (1, 2)])
        self.product = Product.objects.get(sku="C9102L")

    def post(self, body, token="secreto-123"):
        return self.client.post(
            "/api/agotados/", json.dumps(body), content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {token}"
        )

    def test_sin_clave_rechaza(self):
        self.assertEqual(self.post({"agotados": ["C9102L"]}, token="malo").status_code, 401)

    def test_agotado_en_un_album_y_restaurar(self):
        r = self.post({"agotados": ["c9102l", "NOEXISTE"], "album": "a"}).json()
        self.assertEqual(r["retiros"], 2)
        self.assertEqual(r["no_encontrados"], ["NOEXISTE"])
        self.assertEqual(PhotoBlock.objects.filter(active=True).count(), 2)
        r = self.post({"disponibles": ["C9102L"]}).json()
        self.assertEqual(r["restauraciones"], 0)  # nunca salieron del álbum: se cancela el retiro pendiente
        self.assertEqual(PhotoBlock.objects.filter(active=True).count(), 0)
        self.assertEqual(Command.objects.filter(status="CANCELED").count(), 2)

    def test_album_inexistente(self):
        self.assertEqual(self.post({"agotados": ["C9102L"], "album": "ZZ"}).status_code, 400)


class AgotadosTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User

        for name in ("A", "B"):
            Album.objects.create(name=name, share_url=f"https://photos.app.goo.gl/{name}", owner_account="v", authorized=True)
        load_rows([{"Álbum": a, "SKU": "C9102L", "Archivo": f"C9102L-{n}.png"} for a in ("A", "B") for n in (1, 2, 3)])
        self.user = User.objects.create_superuser("jefe", "", "x" * 12)
        self.client.force_login(self.user)

    def test_codigos(self):
        self.assertEqual(agotados.parse_codes("c9102l, C9102L-3\n  x1;x1"), ["C9102L", "C9102L-3", "X1"])
        res = agotados.resolve(["C9102L-3", "C9102L", "NADA"], Album.objects.get(name="B"))
        self.assertEqual([ai.drive_image.filename for ai in res.found["C9102L-3"]], ["C9102L-3.png"])
        self.assertEqual(len(res.found["C9102L"]), 3)
        self.assertEqual(res.not_found, ["NADA"])

    def test_prefijo_con_dos_puntos_y_guion_bajo(self):
        load_rows(
            [
                {"Álbum": "A", "SKU": "M8225", "Archivo": "M_8225-1.jpg"},
                {"Álbum": "A", "SKU": "M8225", "Archivo": "8225-2.jpg"},
                {"Álbum": "A", "SKU": "M8225", "Archivo": "M8225-3.png"},
            ]
        )
        res = agotados.resolve(["M:8225-1", "M:8225-2", "M:8225-3", "M:8225-9", "M:8225"])
        self.assertEqual([ai.drive_image.filename for ai in res.found["M:8225-1"]], ["M_8225-1.jpg"])
        self.assertEqual([ai.drive_image.filename for ai in res.found["M:8225-2"]], ["8225-2.jpg"])
        self.assertEqual([ai.drive_image.filename for ai in res.found["M:8225-3"]], ["M8225-3.png"])
        self.assertEqual(len(res.found["M:8225"]), 3)
        self.assertEqual(res.not_found, ["M:8225-9"])

    def test_resultado_en_cuatro_grupos_y_en_vivo(self):
        b = Album.objects.get(name="B").pk
        r = self.client.post("/agotados/", {"codes": "C9102L-1\nC9102L-2\nNADA-1", "album": b, "action": "agotar"}, follow=True)
        self.assertContains(r, "Por salir")  # en cola
        self.assertContains(r, "No se encuentran (no están en los álbumes mapeados)")
        self.assertNotContains(r, "Ya salieron del álbum")
        self.assertContains(r, 'data-activo="1"')  # la página se refresca sola
        # el robot empieza con una: «En proceso de salida»
        cmd1 = Command.objects.get(album_image__drive_image__filename="C9102L-1.png", album_image__album_id=b)
        Command.objects.filter(pk=cmd1.pk).update(status="RUNNING")
        r = self.client.get("/agotados/estado/")
        self.assertContains(r, "En proceso de salida")
        self.assertContains(r, "Por salir")
        # el robot las quita: «Ya salieron del álbum» y se deja de refrescar
        AlbumImage.objects.filter(album_id=b, drive_image__filename__in=["C9102L-1.png", "C9102L-2.png"]).update(observed_state=Visibility.HIDDEN)
        Command.objects.update(status="CONFIRMED")
        r = self.client.get("/agotados/estado/")
        self.assertContains(r, "Ya salieron del álbum")
        self.assertNotContains(r, "est-proceso")
        self.assertNotContains(r, "est-por_salir")
        # una lista repetida no encola de nuevo y las muestra como ya salidas; la nueva queda por salir
        r = self.client.post("/agotados/", {"codes": "C9102L-1, C9102L-2, C9102L-3", "album": b, "action": "agotar"}, follow=True)
        self.assertContains(r, "Órdenes nuevas para quitar del álbum: 1")
        self.assertContains(r, "Ya agotados antes")  # estaban agotados y fuera del álbum
        self.assertContains(r, "Por salir")
        self.assertEqual(Command.objects.filter(action="REMOVE").count(), 3)

    def test_ya_agotado_antes_quitada_a_mano_y_pedido_antes(self):
        from django.utils import timezone

        b = Album.objects.get(name="B").pk
        hoy = timezone.localtime().strftime("%d/%m/%Y")
        # una foto la quitaron a mano (el robot lo vio al leer el álbum); otra ya se agotó antes
        AlbumImage.objects.filter(album_id=b, drive_image__filename="C9102L-2.png").update(observed_state=Visibility.HIDDEN, observed_at=timezone.now())
        self.client.post("/agotados/", {"codes": "C9102L-1", "album": b, "action": "agotar"})
        AlbumImage.objects.filter(album_id=b, drive_image__filename="C9102L-1.png").update(observed_state=Visibility.HIDDEN)
        Command.objects.update(status="CONFIRMED")
        r = self.client.post("/agotados/", {"codes": "C9102L-1\nC9102L-2\nC9102L-3\nNADA-1", "album": b, "action": "agotar"}, follow=True)
        self.assertContains(r, "Ya agotados antes")
        self.assertContains(r, f"Agotado el {hoy}")
        self.assertContains(r, "Ya no están en el álbum")
        self.assertContains(r, f"Se quitó a mano (visto el {hoy})")
        self.assertContains(r, "Por salir")  # la nueva
        self.assertNotContains(r, "Ya lo habías pedido")  # NADA-1 se pide por primera vez
        # el mismo código sin encontrar, pedido otra vez: avisa que ya se había pedido
        r = self.client.post("/agotados/", {"codes": "NADA-1", "album": b, "action": "agotar"}, follow=True)
        self.assertContains(r, f"Ya lo habías pedido el {hoy}")

    def test_codigo_parcial_y_sin_lista(self):
        self.assertContains(self.client.get("/agotados/"), "Agotar o restaurar")
        self.assertNotContains(self.client.get("/agotados/"), "Resultado de tu última lista")
        b = Album.objects.get(name="B").pk
        self.client.post("/agotados/", {"codes": "C9102L", "album": b, "action": "agotar"})
        AlbumImage.objects.filter(album_id=b, drive_image__filename="C9102L-1.png").update(observed_state=Visibility.HIDDEN)
        r = self.client.get("/agotados/estado/")
        self.assertContains(r, "1 de 3 ya salieron")  # parcial: sigue «Por salir»
        self.assertContains(r, "Por salir")

    def test_no_encontrados_dicen_el_motivo(self):
        load_rows(
            [
                {"Álbum": "A", "SKU": "M8225", "Archivo": "M8225-1.jpg"},
                {"Álbum": "A", "SKU": "M8225", "Archivo": "M8225-2.jpg"},
                {"Álbum": "A", "SKU": "SOLO-B", "Archivo": "SOLO-B-1.jpg"},
            ]
        )
        a, b = Album.objects.get(name="A"), Album.objects.get(name="B")
        codes = ["M:8225-9", "ZZ9999-1", "3.jpg"]
        res = agotados.resolve(codes, a)
        self.assertEqual(res.not_found, codes)
        todo = "\n".join(agotados.resumen_no_encontrados(res.not_found, a))
        # SOLO-B solo existe en A: pedido acotado al álbum B
        res_b = agotados.resolve(["SOLO-B-1"], b)
        todo += "\n" + "\n".join(agotados.resumen_no_encontrados(res_b.not_found, b))
        self.assertIn("sí está en el mapa, pero esa foto no (1): M:8225-9 (el mapa tiene M8225: 1, 2)", todo)
        self.assertIn("no está en ningún álbum del mapa (puede estar en un álbum sin mapear o ser un SKU nuevo) (1): ZZ9999-1", todo)
        self.assertIn("está en otro álbum, no en «B» (1): SOLO-B-1 (está en A)", todo)
        self.assertIn("foto sin SKU con ese nombre de archivo exacto (1): 3.jpg", todo)
        # en la pantalla: un solo grupo «No se encuentran», con el motivo de cada código en el detalle
        r = self.client.post("/agotados/", {"codes": "M:8225-9\nZZ9999-1", "album": a.pk, "action": "agotar"}, follow=True)
        self.assertContains(r, "No se encuentran (no están en los álbumes mapeados)")
        self.assertContains(r, "M:8225-9</td><td>esa foto no está en el mapa (el mapa tiene M8225: 1, 2)")
        self.assertContains(r, "ZZ9999-1</td><td>no está en ningún álbum mapeado")

    def test_buscar_dice_donde_esta_y_si_esta_agotada(self):
        b = Album.objects.get(name="B")
        # sin verificar todavía: en el álbum, con el enlace del álbum en Google Fotos
        r = self.client.get("/buscar/", {"q": "C9102L-1"})
        self.assertContains(r, "https://photos.app.goo.gl/A")
        self.assertContains(r, "https://photos.app.goo.gl/B")
        self.assertContains(r, "En el álbum")
        self.assertContains(r, "https://photos.google.com/search/%22C9102L-1.png%22")  # búsqueda exacta, con comillas
        # una agotada (en cola → ya fuera) y una quitada a mano
        self.client.post("/agotados/", {"codes": "C9102L-1", "album": b.pk, "action": "agotar"})
        r = self.client.get("/buscar/", {"q": "C9102L-1"})
        self.assertContains(r, "Agotada · por salir del álbum")
        self.assertContains(r, "En el álbum")  # la copia del álbum A sigue
        AlbumImage.objects.filter(album=b, drive_image__filename="C9102L-1.png").update(observed_state=Visibility.HIDDEN)
        AlbumImage.objects.filter(album=b, drive_image__filename="C9102L-2.png").update(observed_state=Visibility.HIDDEN)
        Command.objects.update(status="CONFIRMED")
        r = self.client.get("/buscar/", {"q": "C9102L-1, C9102L-2, NADA-1"})
        self.assertContains(r, "Agotada · ya está fuera del álbum")
        self.assertContains(r, "Ya no está en el álbum (se quitó a mano)")
        self.assertContains(r, "NADA-1</b></td><td>no está en ningún álbum mapeado")
        # por nombre de archivo y por referencia parecida
        self.assertContains(self.client.get("/buscar/", {"q": "c9102l-3.png"}), "C9102L-3.png")
        self.assertContains(self.client.get("/buscar/", {"q": "C910"}), "Referencias parecidas")
        self.assertContains(self.client.get("/buscar/"), "Escribe un código")

    def test_enlace_privado_del_album_avisa_que_necesita_la_cuenta_de_ventas(self):
        load_rows([{"Álbum": "ACCESORIOS", "SKU": "AC1", "Archivo": "AC1-1.jpg"}])
        Album.objects.filter(name="ACCESORIOS").update(share_url="https://photos.google.com/album/AF1QipPRIVADO")
        self.assertTrue(Album.objects.get(name="ACCESORIOS").enlace_privado)
        self.assertFalse(Album.objects.get(name="A").enlace_privado)
        for url in ("/buscar/?q=AC1", "/albumes/", "/"):
            r = self.client.get(url)
            self.assertContains(r, "https://photos.google.com/album/AF1QipPRIVADO")
            self.assertContains(r, "solo con la cuenta de ventas")
        # los álbumes con enlace para compartir no llevan el aviso
        self.assertNotContains(self.client.get("/buscar/?q=C9102L-1"), "solo con la cuenta de ventas")

    def test_codigo_con_extension(self):
        self.assertEqual(agotados.parse_codes("H3941G-B.JPG, c9102l-2.png"), ["H3941G-B.JPG", "c9102l-2.png"])
        r = self.client.post("/agotados/", {"codes": "C9102L-2.JPG", "action": "agotar"}, follow=True)
        self.assertContains(r, "Agotados 1 código(s), 2 foto(s)")
        self.assertNotContains(r, "No encontrados")

    def test_cargar_mapa_desde_el_panel(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        csv_text = (
            "\ufeffÁlbum,SKU,N° foto,Archivo (carpeta local = álbum),Observación\n"
            "T5,H3941G-B,,H3941G-B.jpg,variante B\n"
            "T5,H3941G-B,1,H3941G-B-1.png,\n"
            "T5,SIN SKU CLARO,,raro.jpg,\n"
        )
        f = SimpleUploadedFile("mapa.csv", csv_text.encode("utf-8"), content_type="text/csv")
        r = self.client.post("/albumes/", {"mapa": f}, follow=True)
        self.assertContains(r, "fotos-en-álbum nuevas: 3")
        self.assertContains(r, "sin enlace")
        r = self.client.post("/agotados/", {"codes": "H3941G-B.JPG", "action": "agotar"}, follow=True)
        self.assertContains(r, "Agotados 1 código(s), 2 foto(s)")
        self.assertContains(r, "H3941G-B-1.png")
        # álbum sin enlace: la orden queda, pero el robot no actúa
        cmd = Command.objects.filter(album_image__album__name="T5").first()
        self.assertEqual(PlaywrightExecutor(robot_factory=lambda: None).run(cmd).error_code, "ALBUM_NOT_AUTHORIZED")

    def test_aviso_sin_mapa(self):
        from core.models import AlbumImage

        AlbumImage.objects.all().delete()
        self.assertContains(self.client.get("/agotados/"), "Todavía no hay fotos cargadas")

    def test_pantalla_agotar_una_foto_en_un_album(self):
        b = Album.objects.get(name="B")
        r = self.client.post("/agotados/", {"codes": "C9102L-2", "album": b.pk, "action": "agotar"}, follow=True)
        self.assertContains(r, "Agotados 1 código(s), 1 foto(s)")
        self.assertContains(r, "C9102L-2.png")
        cmd = Command.objects.get()
        self.assertEqual((cmd.action, cmd.album_image.album.name), ("REMOVE", "B"))

        # el robot la quita; luego se restaura desde la fila
        worker.apply_result(cmd, Result("CONFIRMED", observed="HIDDEN"))
        self.assertContains(self.client.get("/agotados/"), "Fuera del álbum")
        pb = PhotoBlock.objects.get()
        self.client.post("/agotados/", {"block": pb.pk})
        self.assertTrue(Command.objects.filter(action="ADD", album_image__album=b).exists())

    def test_excel_con_stock_no_devuelve_foto_agotada(self):
        res = agotados.resolve(["C9102L-1"])
        agotados.agotar(res, self.user)
        decisions.recalculate(Product.objects.get(sku="C9102L"), Command.Source.INVENTORY, "x")
        self.assertEqual(AlbumImage.objects.filter(desired_state="HIDDEN").count(), 2)

class BatchRobotFake(FakeRobot):
    def __init__(self, albums_by_file):
        super().__init__(albums_by_file)
        self.batches = []

    def remove_many(self, album, url, filenames, dry_run=True):
        self.batches.append((album, sorted(filenames), dry_run))
        out = {}
        for fn in filenames:
            if dry_run:
                out[fn] = RobotError("DRY_RUN", "sim")
            else:
                self.albums[fn].discard(album)
                out[fn] = "HIDDEN"
        return out


class BatchTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User

        for name in ("A", "B"):
            Album.objects.create(name=name, share_url=f"https://photos.app.goo.gl/{name}", owner_account="v", authorized=True)
        load_rows([{"Álbum": a, "SKU": "C9102L", "Archivo": f"C9102L-{n}.png"} for a in ("A", "B") for n in (1, 2, 3)])
        self.user = User.objects.create_superuser("jefe", "", "x" * 12)
        self.client.force_login(self.user)

    def _run(self, robot, dry_run=False):
        with mock.patch.dict(settings.KINO, PHOTOS_DRY_RUN=dry_run):
            ex = PlaywrightExecutor(robot_factory=lambda: robot)
            with mock.patch.object(worker, "get_executor", return_value=ex):
                return worker.run_once()

    def test_un_lote_por_album_y_resumen(self):
        from core.models import AuditEvent

        robot = BatchRobotFake({f"C9102L-{n}.png": {"A", "B"} for n in (1, 2, 3)})
        agotados.agotar(agotados.resolve(["C9102L"]), self.user)
        self.assertEqual(self._run(robot), 6)
        self.assertEqual(sorted(b[0] for b in robot.batches), ["A", "B"])  # 2 pasadas, no 6
        self.assertTrue(all(len(b[1]) == 3 for b in robot.batches))
        self.assertEqual(Command.objects.filter(status="CONFIRMED").count(), 6)
        self.assertEqual(AlbumImage.objects.filter(observed_state=Visibility.HIDDEN).count(), 6)
        ev = AuditEvent.objects.get(event_type="ROBOT_RUN")
        self.assertIn("quitadas 3", worker.summary_lines(ev)[0])
        r = self.client.get("/agotados/")
        self.assertContains(r, "Última pasada del robot")
        self.assertContains(r, "Fuera del álbum")

    def test_lote_en_simulacion_no_cambia_nada(self):
        robot = BatchRobotFake({f"C9102L-{n}.png": {"A", "B"} for n in (1, 2, 3)})
        agotados.agotar(agotados.resolve(["C9102L"]), self.user)
        self._run(robot, dry_run=True)
        self.assertEqual(Command.objects.filter(status="NEEDS_HUMAN", error_code="DRY_RUN").count(), 6)
        self.assertTrue(all(a == {"A", "B"} for a in robot.albums.values()))

    def test_sin_ordenes_no_abre_navegador(self):
        opened = []
        self.assertEqual(self._run_factory(lambda: opened.append(1)), 0)
        self.assertEqual(opened, [])

    def _run_factory(self, factory):
        ex = PlaywrightExecutor(robot_factory=factory)
        with mock.patch.object(worker, "get_executor", return_value=ex):
            return worker.run_once()


class AlbumBatchHelperTests(TestCase):
    def test_id_y_busqueda_en_indice(self):
        from core.executor import album_batch as ab

        href = "https://photos.google.com/share/X/photo/AF1QipABC?key=k"
        self.assertEqual(ab.photo_id(href), "AF1QipABC")
        self.assertEqual(ab.photo_id("https://photos.google.com/share/X"), "")
        idx = {"a": "C9102L-1.png", "b": "C9102L-2.png", "c": "C9102L-1.png"}
        self.assertEqual(ab.ids_for(idx, "C9102L-1.png"), ["a", "c"])

    def test_indice_en_disco(self):
        import tempfile, os
        from core.executor.album_batch import IndexCache

        path = os.path.join(tempfile.mkdtemp(), "i.json")
        c = IndexCache(path)
        c.get("u")["id1"] = "F.png"
        c.save()
        self.assertEqual(IndexCache(path).get("u"), {"id1": "F.png"})

class BatchRetryTests(BatchTests):
    def test_fallo_del_lote_no_se_repite_una_por_una(self):
        class Falla(BatchRobotFake):
            def remove_many(self, album, url, filenames, dry_run=True):
                self.batches.append(album)
                return {fn: RobotError("TILE_NOT_FOUND", "x", retryable=True) for fn in filenames}

        robot = Falla({f"C9102L-{n}.png": {"A", "B"} for n in (1, 2, 3)})
        agotados.agotar(agotados.resolve(["C9102L"]), self.user)
        self._run(robot)
        self.assertEqual([c for c in robot.calls if c[0] == "remove"], [])  # nunca el camino de una en una
        self.assertEqual(Command.objects.filter(status="RETRYABLE_ERROR").count(), 6)


class QuickLocateTests(TestCase):
    """Camino rápido: el buscador con comillas da la fecha y se ubica la miniatura en el álbum."""

    def _robot(self, quick, tiles, index=None):
        from core.executor.album_batch import BatchRobot

        class Cache:
            def __init__(s): s.d = {"A": dict(index or {})}
            def get(s, url): return s.d.setdefault(url, {})
            def save(s): pass
            def labels(s): return {}
        b = BatchRobot.__new__(BatchRobot)
        b.cache = Cache()
        b.quick_find = lambda album, fns: {k: v for k, v in quick.items() if k in fns}
        b.scan_album = lambda url: tiles
        b.build_index = lambda url, wanted: ("LENTO", "LENTO")
        return b

    def test_usa_el_buscador_si_la_fecha_es_unica(self):
        tiles = {"p1": ("F - 1 jun", "h1"), "p2": ("F - 2 jun", "h2")}
        b = self._robot({"X.jpg": ["F - 2 jun"]}, tiles)
        index, got = b._locate("ALB", "A", ["X.jpg"])
        self.assertEqual(index, {"p2": "X.jpg"})
        self.assertEqual(got, tiles)

    def test_fecha_repetida_en_el_album_va_a_lectura_completa(self):
        tiles = {"p1": ("F - 2 jun", "h1"), "p2": ("F - 2 jun", "h2")}
        b = self._robot({"X.jpg": ["F - 2 jun"]}, tiles)
        self.assertEqual(b._locate("ALB", "A", ["X.jpg"]), ("LENTO", "LENTO"))

    def test_buscador_sin_resultado_va_a_lectura_completa(self):
        b = self._robot({}, {"p1": ("F - 1 jun", "h1")})
        self.assertEqual(b._locate("ALB", "A", ["X.jpg"]), ("LENTO", "LENTO"))


class AddViaSearchTests(TestCase):
    """Volver a poner: primero el buscador de «Añadir fotos»; el respaldo solo para lo que falle."""

    def _robot(self, search_ok, present_after):
        from core.executor.album_batch import BatchRobot

        class Cache:
            def get(s, url): return {}
            def save(s): pass
            def labels(s): return {"A.jpg": "F - 1", "B.jpg": "F - 2"}
        b = BatchRobot.__new__(BatchRobot)
        b.cache = Cache()
        b.calls = {"scroll": []}
        state = {"n": 0}

        def build_index(url, wanted):
            state["n"] += 1
            if state["n"] == 1:
                return {}, {}
            return {f"p{i}": fn for i, fn in enumerate(present_after)}, {f"p{i}": ("", "") for i in range(len(present_after))}
        b.build_index = build_index
        b._add_via_search = lambda url, fn, labels: fn in search_ok
        b._add_by_scrolling = lambda url, todo, out: b.calls["scroll"].append(sorted(todo))
        return b

    def test_buscador_ok_no_baja_por_la_biblioteca(self):
        b = self._robot({"A.jpg", "B.jpg"}, ["A.jpg", "B.jpg"])
        out = b.add_many("ALB", "u", ["A.jpg", "B.jpg"], dry_run=False)
        self.assertEqual(out, {"A.jpg": "VISIBLE", "B.jpg": "VISIBLE"})
        self.assertEqual(b.calls["scroll"], [])

    def test_solo_lo_que_falla_va_al_respaldo(self):
        b = self._robot({"A.jpg"}, ["A.jpg", "B.jpg"])
        out = b.add_many("ALB", "u", ["A.jpg", "B.jpg"], dry_run=False)
        self.assertEqual(b.calls["scroll"], [["B.jpg"]])
        self.assertEqual(out["A.jpg"], "VISIBLE")


class PartialLocateTests(QuickLocateTests):
    def test_solo_lo_que_no_encuentra_el_buscador_se_lee(self):
        tiles = {"p1": ("F - 1 jun", "h1"), "p2": ("F - 2 jun", "h2")}
        b = self._robot({"X.jpg": ["F - 2 jun"]}, tiles)
        pedidos = []
        b.build_index = lambda url, wanted: (pedidos.append(sorted(wanted)) or ("LENTO", "LENTO"))
        b._locate("ALB", "A", ["X.jpg", "Y.jpg"])
        self.assertEqual(pedidos, [["Y.jpg"]])


class AgotarPorArchivoTests(TestCase):
    """Fotos del mapa sin SKU: se agotan con el nombre de archivo exacto."""

    def setUp(self):
        Album.objects.create(name="JUGUETES", share_url="https://photos.app.goo.gl/J", owner_account="v", authorized=True)
        self.stats = load_rows([
            {"Álbum": "JUGUETES", "SKU": "", "Archivo": "3.jpg"},
            {"Álbum": "JUGUETES", "SKU": "", "Archivo": "3.jpeg"},
            {"Álbum": "JUGUETES", "SKU": "SIN SKU CLARO", "Archivo": "Sin título-1.jpg"},
            {"Álbum": "JUGUETES", "SKU": "2328", "Archivo": "2328-1.jpg"},
        ])

    def test_se_cargan_sin_producto(self):
        self.assertEqual((self.stats["nuevas"], self.stats["sin_sku"]), (4, 3))

    def test_nombre_exacto_sin_confundir_extension(self):
        album = Album.objects.get(name="JUGUETES")
        codes = agotados.parse_codes("3.jpg\nSin título-1.jpg\n3")
        self.assertEqual(codes, ["3.jpg", "Sin título-1.jpg", "3"])
        res = agotados.resolve(codes, album)
        self.assertEqual([a.drive_image.filename for a in res.found["3.jpg"]], ["3.jpg"])
        self.assertEqual([a.drive_image.filename for a in res.found["Sin título-1.jpg"]], ["Sin título-1.jpg"])
        self.assertEqual(res.not_found, ["3"])  # sin extensión no toca fotos sin SKU

    def test_agotar_crea_orden_de_retiro(self):
        res = agotados.resolve(["3.JPEG"])
        cmds = agotados.agotar(res, None, "prueba")
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].album_image.photos_item_locator, "3.jpeg")
        self.assertIsNone(cmds[0].product)

    def test_ordenes_muestra_foto_sin_sku(self):
        from django.contrib.auth.models import User

        agotados.agotar(agotados.resolve(["3.jpg"]), None)
        self.client.force_login(User.objects.create_superuser("j2", "", "x" * 12))
        self.assertContains(self.client.get("/ordenes/"), "3.jpg")


from core.models import DiscoveredAlbum, PendingCode, PhotoToMap  # noqa: E402
from core.services import aprender  # noqa: E402


class AprenderTests(TestCase):
    """El robot aprende el mapa con lo que ve; nunca quita nada por sí mismo."""

    def setUp(self):
        self.album = Album.objects.create(name="CURREN HOMBRE", share_url="https://photos.app.goo.gl/C", owner_account="v", authorized=True)
        load_rows([
            {"Álbum": "CURREN HOMBRE", "SKU": "M8496", "Archivo": "M8496-1.jpg"},
            {"Álbum": "CURREN HOMBRE", "SKU": "M8314", "Archivo": "M8314-1.jpg"},
            {"Álbum": "CURREN HOMBRE", "SKU": "M8225", "Archivo": "M8225-3.jpg"},
            {"Álbum": "CURREN HOMBRE", "SKU": "1203", "Archivo": "1203-25(1).jpg"},
        ])

    def test_sugerencias(self):
        self.assertEqual(aprender.suggest("M8496-6.jpg")[:2], ("M8496", True))
        self.assertEqual(aprender.suggest("M_8496-7.png")[:2], ("M8496", True))
        self.assertEqual(aprender.suggest("8496-8.jpg")[:2], ("M8496", True))
        self.assertEqual(aprender.suggest("PC8314-5.jpg")[:2], ("M8314", False))  # otras letras: no adivina
        self.assertEqual(aprender.suggest("C9999L-2.jpg")[:2], ("C9999L", True))  # SKU nuevo con forma clara
        for fn in ("IMG_1939.jpg", "Video de WhatsApp 2025.mp4", "22.mp4", "Sin título-1.jpg", "3.jpg", "M8496-6(1).jpg"):
            self.assertFalse(aprender.suggest(fn)[1], fn)

    def test_aprende_lo_claro_y_deja_lo_dudoso(self):
        index = {"a": "M8496-1.jpg", "b": "M8496-6.jpg", "c": "PC8314-5.jpg", "d": "IMG_1.jpg", "e": "M8314-1.jpg",
                 "f": "M8225-3.jpg", "g": "1203-25.jpg"}
        stats = aprender.learn_from_index(self.album, index)
        self.assertEqual((stats["aprendidas"], stats["por_revisar"], stats["quitadas_a_mano"]), (2, 2, 0))
        ai = AlbumImage.objects.get(album=self.album, drive_image__filename="M8496-6.jpg")
        self.assertTrue(ai.mapping_verified)
        self.assertEqual(ai.observed_state, Visibility.VISIBLE)
        self.assertEqual(list(ai.drive_image.products.values_list("product__sku", flat=True)), ["M8496"])
        self.assertEqual(
            sorted(PhotoToMap.objects.filter(status="PENDIENTE").values_list("filename", flat=True)), ["IMG_1.jpg", "PC8314-5.jpg"]
        )
        # «1203-25(1).jpg» del mapa es la copia de «1203-25.jpg»: no se marca como quitada
        self.assertEqual(AlbumImage.objects.filter(observed_state=Visibility.HIDDEN).count(), 0)
        # una segunda lectura no duplica nada
        self.assertEqual(aprender.learn_from_index(self.album, index), {"aprendidas": 0, "por_revisar": 0, "quitadas_a_mano": 0})
        self.assertFalse(Command.objects.exists())

    def test_quitada_a_mano_sin_orden(self):
        stats = aprender.learn_from_index(self.album, {"a": "M8496-1.jpg", "g": "1203-25.jpg", "f": "M8225-3.jpg"})
        self.assertEqual(stats["quitadas_a_mano"], 1)  # M8314-1.jpg ya no está
        ai = AlbumImage.objects.get(drive_image__filename="M8314-1.jpg")
        self.assertEqual(ai.observed_state, Visibility.HIDDEN)
        self.assertFalse(Command.objects.exists() or PhotoBlock.objects.exists())

    def test_lectura_incompleta_no_marca_quitadas(self):
        stats = aprender.learn_from_index(self.album, {"a": "M8496-1.jpg"}, complete=False)
        self.assertEqual(stats["quitadas_a_mano"], 0)
        stats = aprender.learn_from_index(self.album, {"a": "M8496-1.jpg", "x": ""})  # foto sin nombre leído
        self.assertEqual(stats["quitadas_a_mano"], 0)

    def test_codigo_pendiente_se_agota_al_aprenderlo(self):
        res = agotados.resolve(["M8496-6"], self.album)
        self.assertEqual(res.not_found, ["M8496-6"])
        aprender.register_not_found(res.not_found, self.album, None, "app")
        aprender.register_not_found(["M8496-6"], self.album)  # repetido: no duplica
        self.assertEqual(PendingCode.objects.count(), 1)
        self.assertEqual(aprender.retry_pending(mark_not_found=True)["siguen"], 1)
        self.assertEqual(PendingCode.objects.get().status, "NO_ENCONTRADO")
        self.assertFalse(Command.objects.exists())
        aprender.learn_from_index(self.album, {"a": "M8496-1.jpg", "b": "M8496-6.jpg", "e": "M8314-1.jpg", "f": "M8225-3.jpg", "g": "1203-25.jpg"})
        self.assertEqual(aprender.retry_pending()["agotados"], 1)
        pc = PendingCode.objects.get()
        self.assertEqual((pc.status, pc.photos), ("APRENDIDO", 1))
        cmd = Command.objects.get()
        self.assertEqual((cmd.action, cmd.album_image.drive_image.filename), ("REMOVE", "M8496-6.jpg"))

    def test_asignar_desde_el_panel_y_albumes_nuevos(self):
        from django.contrib.auth.models import User

        aprender.learn_from_index(self.album, {"c": "PC8314-5.jpg"}, complete=False)
        self.client.force_login(User.objects.create_superuser("jefe3", "", "x" * 12))
        ptm = PhotoToMap.objects.get()
        r = self.client.post("/por-mapear/", {"action": "assign", "pk": ptm.pk, "sku": "m8314"}, follow=True)
        self.assertContains(r, "PC8314-5.jpg quedó en el mapa como M8314")
        self.assertTrue(AlbumImage.objects.filter(drive_image__filename="PC8314-5.jpg", drive_image__products__product__sku="M8314").exists())

        self.assertEqual(aprender.register_discovered([("CHAXIGO", "https://photos.google.com/share/X?key=1", 318),
                                                       ("CURREN HOMBRE", "https://photos.app.goo.gl/C", 335)]), 1)
        da = DiscoveredAlbum.objects.get()
        self.assertContains(self.client.get("/por-mapear/"), "CHAXIGO")
        self.assertFalse(Album.objects.filter(name="CHAXIGO").exists())  # el robot no lo agrega solo
        self.client.post("/por-mapear/", {"action": "add_album", "pk": da.pk})
        a = Album.objects.get(name="CHAXIGO")
        self.assertEqual((a.share_url, a.authorized), ("https://photos.google.com/share/X?key=1", True))

    def test_agotados_no_encontrado_queda_pendiente(self):
        from django.contrib.auth.models import User

        self.client.force_login(User.objects.create_superuser("jefe4", "", "x" * 12))
        r = self.client.post("/agotados/", {"codes": "M8496-9", "action": "agotar"}, follow=True)
        self.assertContains(r, "No se encuentran (no están en los álbumes mapeados)")
        self.assertContains(r, "Quedan pendientes")
        self.assertEqual(PendingCode.objects.get().code, "M8496-9")
        self.assertContains(self.client.get("/"), "esperando a ser aprendidos")


class FotoRebeldeTests(TestCase):
    """Una miniatura que no se deja marcar no frena el resto de la tanda."""

    def test_sigue_foto_por_foto(self):
        from core.executor.album_batch import BatchRobot
        from core.executor.gphotos import RobotError

        b = BatchRobot.__new__(BatchRobot)
        removed = []

        def select(url, ids):
            if "p3" in ids:
                raise RobotError("TILE_NOT_FOUND", "x", retryable=True)
            b._sel = list(ids)

        b._select = select
        b._remove_selected = lambda: removed.extend(b._sel)
        ids = [f"p{n}" for n in range(1, 13)]
        self.assertEqual(b._remove_in_batches("A", ids), {"p3"})
        self.assertEqual(sorted(removed), sorted(p for p in ids if p != "p3"))

    def test_otro_error_detiene(self):
        from core.executor.album_batch import BatchRobot
        from core.executor.gphotos import RobotError

        b = BatchRobot.__new__(BatchRobot)

        def select(url, ids):
            raise RobotError("LOGIN_REQUIRED", "x")

        b._select = select
        with self.assertRaises(RobotError):
            b._remove_in_batches("A", ["p1", "p2"])
