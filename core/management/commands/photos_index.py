"""Lee los álbumes autorizados y guarda qué archivo es cada foto (sin quitar ni añadir nada).

La primera vez recorre cada álbum foto por foto; las siguientes solo lee las fotos nuevas.
Así el robot ya sabe dónde está cada foto cuando se agota un código. Con lo que ve aprende el
mapa (core.services.aprender): agrega lo claro y deja lo dudoso en «Por mapear».

    python manage.py photos_index            # todos los álbumes autorizados
    python manage.py photos_index --album T5 # solo uno
"""
import time

from django.core.management.base import BaseCommand

from core.models import Album


class Command(BaseCommand):
    help = "Lee los álbumes de Google Fotos y guarda el índice foto -> nombre de archivo (solo lectura)."

    def add_arguments(self, parser):
        parser.add_argument("--album", help="Nombre de un álbum; por defecto todos los autorizados.")

    def handle(self, *args, **opts):
        from core.executor.learn import open_batch, read_album
        from core.services.aprender import retry_pending

        albums = Album.objects.filter(authorized=True).exclude(share_url="").order_by("name")
        if opts.get("album"):
            albums = albums.filter(name=opts["album"])
        albums = list(albums)  # leer la base ANTES de abrir Playwright
        with open_batch() as (batch, _page):
            for album in albums:
                t0 = time.time()
                try:
                    stats, complete = read_album(batch, album)
                    self.stdout.write(
                        f"{album.name}: leído{'' if complete else ' (quedaron fotos sin leer)'} en {time.time() - t0:.0f} s · "
                        f"aprendidas {stats['aprendidas']} · por revisar {stats['por_revisar']} · "
                        f"quitadas a mano {stats['quitadas_a_mano']}"
                    )
                except Exception as e:  # un álbum que falla no detiene los demás
                    self.stdout.write(f"{album.name}: error {type(e).__name__}: {e}"[:300])
                self.stdout.flush()
        self.stdout.write(f"Pendientes de aprender: {retry_pending()}")
