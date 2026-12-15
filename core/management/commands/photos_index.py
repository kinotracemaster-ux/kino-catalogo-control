"""Lee los álbumes autorizados y guarda qué archivo es cada foto (sin quitar ni añadir nada).

La primera vez recorre cada álbum foto por foto; las siguientes solo lee las fotos nuevas.
Así el robot ya sabe dónde está cada foto cuando se agota un código.

    python manage.py photos_index            # todos los álbumes autorizados
    python manage.py photos_index --album T5 # solo uno
"""
import time

from django.conf import settings
from django.core.management.base import BaseCommand

from core.models import Album


class Command(BaseCommand):
    help = "Lee los álbumes de Google Fotos y guarda el índice foto -> nombre de archivo (solo lectura)."

    def add_arguments(self, parser):
        parser.add_argument("--album", help="Nombre de un álbum; por defecto todos los autorizados.")

    def handle(self, *args, **opts):
        from playwright.sync_api import sync_playwright

        from core.executor.album_batch import BatchRobot, IndexCache
        from core.executor.gphotos import GooglePhotosRobot

        albums = Album.objects.filter(authorized=True).exclude(share_url="").order_by("name")
        if opts.get("album"):
            albums = albums.filter(name=opts["album"])
        albums = [(a.name, a.share_url) for a in albums]  # leer la base ANTES de abrir Playwright
        cache = IndexCache(settings.KINO["PHOTOS_INDEX_FILE"])
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                settings.KINO["PHOTOS_PROFILE_DIR"], headless=settings.KINO["PHOTOS_HEADLESS"], locale="es-419",
                channel=settings.KINO["PHOTOS_BROWSER_CHANNEL"], viewport={"width": 1400, "height": 900},
            )
            try:
                page = ctx.new_page()
                batch = BatchRobot(GooglePhotosRobot(page), cache)
                for name, url in albums:
                    t0 = time.time()
                    try:
                        index, tiles = batch.build_index(url, set())
                        done = sum(1 for p in tiles if p in index)
                        self.stdout.write(f"{name}: {done} de {len(tiles)} fotos leídas ({time.time() - t0:.0f} s)")
                    except Exception as e:  # un álbum que falla no detiene los demás
                        self.stdout.write(f"{name}: error {type(e).__name__}: {e}"[:300])
                    self.stdout.flush()
            finally:
                ctx.close()
