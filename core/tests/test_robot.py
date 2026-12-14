"""Pruebas del robot por nombre de archivo, la entrada de agotados y el mapa de álbumes."""
import json
from unittest import mock

from django.conf import settings

from django.test import TestCase

from core.executor import gphotos, worker
from core.executor.gphotos import PhotoInfo, RobotError
from core.executor.photos import PlaywrightExecutor
from core.management.commands.import_album_map import load_rows
from core.models import Album, AlbumImage, Command, ManualBlock, Product, Visibility
from core.services import decisions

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
        self.assertEqual(self.stats["nuevas"], 5)
        self.assertEqual(self.stats["sin_sku"], 1)
        self.assertEqual(self.stats["album_no_registrado"], {"OTRO"})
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
        Album.objects.create(name="A", share_url="https://photos.app.goo.gl/a", owner_account="v", authorized=True)
        load_rows([{"Álbum": "A", "SKU": "C9102L", "Archivo": "C9102L-1.png"}])
        self.product = Product.objects.get(sku="C9102L")

    def post(self, body, token="secreto-123"):
        return self.client.post(
            "/api/agotados/", json.dumps(body), content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {token}"
        )

    def test_sin_clave_rechaza(self):
        self.assertEqual(self.post({"agotados": ["C9102L"]}, token="malo").status_code, 401)

    def test_agotado_crea_retiro_y_disponible_libera(self):
        r = self.post({"agotados": ["c9102l", "NOEXISTE"]}).json()
        self.assertEqual(r["retiros"], 1)
        self.assertEqual(r["no_encontrados"], ["NOEXISTE"])
        self.assertTrue(ManualBlock.objects.filter(product=self.product, active=True).exists())
        self.post({"disponibles": ["C9102L"]})
        self.assertFalse(ManualBlock.objects.filter(product=self.product, active=True).exists())

    def test_disponible_no_libera_bloqueo_manual(self):
        decisions.block_product(self.product, None, "Foto dañada")
        r = self.post({"disponibles": ["C9102L"]}).json()
        self.assertEqual(r["bloqueo_manual_se_mantiene"], ["C9102L"])
        self.assertTrue(ManualBlock.objects.filter(product=self.product, active=True).exists())
