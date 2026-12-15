"""Prueba manual del robot sobre una foto y un álbum (pensado para el álbum de prueba).

    python manage.py photos_robot --file C9102L-1.png --album "PRUEBA ROBOT KINO" \
        --album-url https://photos.app.goo.gl/... --action remove          # simulación
    ... --action remove --real                                              # de verdad

--action status solo informa en qué álbumes está la foto.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core.executor.gphotos import GooglePhotosRobot, RobotError


class Command(BaseCommand):
    help = "Retira, restaura o consulta una foto (por nombre de archivo) en un álbum de Google Fotos"

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True, help="Nombre de archivo exacto, p. ej. C9102L-1.png")
        parser.add_argument("--album", required=True, help="Nombre exacto del álbum")
        parser.add_argument("--album-url", default="", help="Enlace compartido del álbum (obligatorio para remove)")
        parser.add_argument("--action", choices=["status", "remove", "add", "lote", "lote-add"], default="status",
                            help="lote = quitar varias (--file A.png,B.png) del álbum en una sola pasada")
        parser.add_argument("--real", action="store_true", help="Hacer el cambio (sin esto es simulación)")

    def handle(self, *args, **o):
        if o["action"] in ("remove", "lote", "lote-add") and not o["album_url"]:
            raise CommandError("--album-url es obligatorio para remove")
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                settings.KINO["PHOTOS_PROFILE_DIR"], headless=settings.KINO["PHOTOS_HEADLESS"], locale="es-419",
                channel=settings.KINO["PHOTOS_BROWSER_CHANNEL"],
            )
            robot = GooglePhotosRobot(ctx.new_page())
            try:
                if o["action"] in ("lote", "lote-add"):
                    from core.executor.album_batch import BatchRobot, IndexCache

                    files = [f.strip() for f in o["file"].split(",") if f.strip()]
                    batch = BatchRobot(robot, IndexCache(settings.KINO["PHOTOS_INDEX_FILE"]))
                    fn_ = batch.remove_many if o["action"] == "lote" else batch.add_many
                    out = fn_(o["album"], o["album_url"], files, dry_run=not o["real"])
                    for fn, res in out.items():
                        self.stdout.write(f"{fn}: {res.code + ' - ' + res.detail if isinstance(res, RobotError) else res}")
                    robot.check_album_link(o["album_url"])
                    return
                if o["action"] == "status":
                    for info in robot.find_in_library(o["file"]):
                        self.stdout.write(f"{info.filename}: álbumes = {', '.join(info.albums) or '(ninguno)'}")
                    return
                if o["action"] == "remove":
                    state = robot.remove(o["file"], o["album"], o["album_url"], dry_run=not o["real"])
                else:
                    state = robot.add(o["file"], o["album"], dry_run=not o["real"])
                if o["album_url"]:
                    robot.check_album_link(o["album_url"])
                self.stdout.write(self.style.SUCCESS(f"Listo y verificado: {o['file']} → {state}"))
            except RobotError as e:
                self.stdout.write(self.style.WARNING(f"{e.code}: {e.detail}"))
            finally:
                ctx.close()
