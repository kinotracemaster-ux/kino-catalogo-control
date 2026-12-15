"""Ejecutor de Google Fotos (sección 10).

La API oficial de Google Fotos ya no permite gestionar álbumes creados a mano
(desde el 31-mar-2025), así que los álbumes actuales solo se pueden operar por
la interfaz web. Este módulo tiene dos ejecutores:

- AssistedExecutor (por defecto): no toca Google Fotos. Las órdenes quedan en
  el panel para que una persona las haga y las confirme.
- PlaywrightExecutor: robot de navegador (core/executor/gphotos.py). Quita o
  añade la foto en el álbum identificándola por su nombre de archivo exacto.
  Arranca en modo simulación (KINO_PHOTOS_DRY_RUN=1): busca y verifica, pero no
  cambia nada. Para acciones reales: KINO_PHOTOS_DRY_RUN=0.

Prohibiciones (nunca implementar): borrar álbumes, mover a la papelera, cambiar
o desactivar el uso compartido, operar álbumes no autorizados, resolver captchas
o eludir MFA, marcar éxito sin verificar.
"""
import os
from dataclasses import dataclass

from django.conf import settings


@dataclass
class Result:
    status: str  # CONFIRMED | NEEDS_HUMAN | RETRYABLE_ERROR | FAILED
    error_code: str = ""
    detail: str = ""
    observed: str | None = None  # VISIBLE | HIDDEN si se verificó


class AssistedExecutor:
    name = "assisted"

    def run(self, command):
        return Result("NEEDS_HUMAN", "ASSISTED_MODE", "Modo asistido: hazlo a mano en el álbum y confírmalo en el panel.")


class PlaywrightExecutor:
    """Robot de navegador. Identifica cada foto por su nombre de archivo exacto (ver gphotos.py).

    En simulación (KINO_PHOTOS_DRY_RUN=1) busca la foto y comprueba si está en el álbum,
    pero no hace ningún clic que cambie algo. Un mismo navegador atiende todas las
    órdenes de una pasada del trabajador; llamar a close() al terminar.
    """

    name = "playwright"

    def __init__(self, robot_factory=None):
        self.profile_dir = settings.KINO["PHOTOS_PROFILE_DIR"]
        self.dry_run = settings.KINO["PHOTOS_DRY_RUN"]
        self.headless = settings.KINO.get("PHOTOS_HEADLESS", False)
        self._robot_factory = robot_factory
        self._pw = self._ctx = self._robot = None
        self.last_notes = []

    def _get_robot(self):
        if self._robot is None:
            if self._robot_factory:
                self._robot = self._robot_factory()
            else:
                from playwright.sync_api import sync_playwright

                from core.executor.gphotos import GooglePhotosRobot

                # Perfil persistente: la sesión de ventas se inicia UNA vez con `manage.py photos_login`.
                # Playwright (API síncrona) deja un bucle asyncio en este hilo y Django dejaría de
                # escribir en la base («SynchronousOnlyOperation»). El trabajador es un solo hilo
                # que no comparte conexiones, así que es seguro permitirlo.
                os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
                self._pw = sync_playwright().start()
                self._ctx = self._pw.chromium.launch_persistent_context(
                    self.profile_dir, headless=self.headless, locale="es-419",
                    channel=settings.KINO["PHOTOS_BROWSER_CHANNEL"],
                    viewport={"width": 1400, "height": 900},
                )
                from core.executor.album_batch import BatchRobot, IndexCache

                single = GooglePhotosRobot(self._ctx.new_page())
                batch = BatchRobot(single, IndexCache(settings.KINO["PHOTOS_INDEX_FILE"]))
                single.remove_many = batch.remove_many  # el mismo navegador sirve para ambos modos
                single.add_many = batch.add_many
                self._robot = single
        return self._robot

    def _check(self, command):
        """Validaciones comunes; devuelve (nombre de archivo, None) o (None, Result de rechazo)."""
        ai = command.album_image
        album = ai.album
        if not album.authorized or album.paused or not album.share_url:
            return None, Result("FAILED", "ALBUM_NOT_AUTHORIZED", "El álbum no está en la lista autorizada o está pausado.")
        filename = (ai.photos_item_locator or ai.drive_image.filename).strip()
        if not ai.mapping_verified or not filename:
            return None, Result("NEEDS_HUMAN", "MAPPING_NOT_VERIFIED", "Falta confirmar el nombre de archivo de la foto en el álbum.")
        return filename, None

    def run_batch(self, album, commands, action="REMOVE"):
        """Órdenes de UN álbum y una acción (REMOVE o ADD) en una sola pasada. [Result] en el mismo orden."""
        from core.executor.gphotos import RobotError

        results, todo = {}, {}
        for cmd in commands:
            fn, rejected = self._check(cmd)
            if rejected:
                results[cmd.pk] = rejected
            else:
                todo.setdefault(fn, []).append(cmd)
        if todo:
            try:
                robot = self._get_robot()
                batch = getattr(robot, "remove_many" if action == "REMOVE" else "add_many", None)
                if batch is None:  # robot sin modo por lotes (p. ej. en pruebas): una por una
                    for cmds in todo.values():
                        for cmd in cmds:
                            results[cmd.pk] = self.run(cmd)
                else:
                    outcome = batch(album.name, album.share_url, list(todo), dry_run=self.dry_run)
                    self.last_notes.extend([outcome.pop("__aviso__")] if "__aviso__" in outcome else [])
                    for fn, cmds in todo.items():
                        res = outcome.get(fn)
                        if isinstance(res, RobotError):
                            status = "RETRYABLE_ERROR" if res.retryable else "NEEDS_HUMAN"
                            r = Result("FAILED" if res.code == "FORBIDDEN_ACTION" else status, res.code, res.detail)
                        else:
                            done = "fuera de" if action == "REMOVE" else "de vuelta en"
                            r = Result("CONFIRMED", "", f"{fn} {done} «{album.name}» (lote verificado).",
                                       res or ("HIDDEN" if action == "REMOVE" else "VISIBLE"))
                        for cmd in cmds:
                            results[cmd.pk] = r
                    robot.check_album_link(album.share_url)
            except Exception as e:  # interfaz cambiada, tiempo agotado, sesión caída
                from core.executor.gphotos import RobotError as RE

                if isinstance(e, RE):
                    r = Result("RETRYABLE_ERROR" if e.retryable else "NEEDS_HUMAN", e.code, e.detail)
                elif type(e).__name__ == "TimeoutError":
                    r = Result("RETRYABLE_ERROR", "TIMEOUT", "Google Fotos no respondió a tiempo.")
                else:
                    r = Result("NEEDS_HUMAN", "UI_CHANGED", f"La interfaz no respondió como se esperaba: {e}"[:500])
                for cmds in todo.values():
                    for cmd in cmds:
                        results.setdefault(cmd.pk, r)
        return [results[c.pk] for c in commands]

    def close(self):
        if self._ctx:
            self._ctx.close()
        if self._pw:
            self._pw.stop()
        self._pw = self._ctx = self._robot = None

    def run(self, command):
        from core.executor.gphotos import RobotError

        ai = command.album_image
        album = ai.album
        if not album.authorized or album.paused or not album.share_url:
            return Result("FAILED", "ALBUM_NOT_AUTHORIZED", "El álbum no está en la lista autorizada o está pausado.")
        filename = (ai.photos_item_locator or ai.drive_image.filename).strip()
        if not ai.mapping_verified or not filename:
            return Result("NEEDS_HUMAN", "MAPPING_NOT_VERIFIED", "Falta confirmar el nombre de archivo de la foto en el álbum.")
        if command.action not in ("REMOVE", "ADD"):
            return Result("NEEDS_HUMAN", "UNSUPPORTED_ACTION", f"Acción {command.action} no automatizada.")

        try:
            robot = self._get_robot()
            if command.action == "REMOVE":
                observed = robot.remove(filename, album.name, album.share_url, dry_run=self.dry_run)
            else:
                observed = robot.add(filename, album.name, dry_run=self.dry_run)
            robot.check_album_link(album.share_url)
            return Result("CONFIRMED", "", f"{filename} verificado por nombre de archivo en «{album.name}».", observed)
        except RobotError as e:
            status = "RETRYABLE_ERROR" if e.retryable else "NEEDS_HUMAN"
            if e.code == "FORBIDDEN_ACTION":
                status = "FAILED"
            return Result(status, e.code, e.detail)
        except Exception as e:  # timeouts y cambios de la interfaz de Google
            if type(e).__name__ == "TimeoutError":
                return Result("RETRYABLE_ERROR", "TIMEOUT", "Google Fotos no respondió a tiempo.")
            return Result("NEEDS_HUMAN", "UI_CHANGED", f"La interfaz no respondió como se esperaba: {e}"[:500])


def get_executor():
    if settings.KINO["PHOTOS_EXECUTOR"] == "playwright":
        return PlaywrightExecutor()
    return AssistedExecutor()
