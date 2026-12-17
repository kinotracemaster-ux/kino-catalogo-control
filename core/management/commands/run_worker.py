"""Proceso trabajador: ejecuta la cola y revisa Drive cada N minutos.

    python manage.py run_worker            # bucle
    python manage.py run_worker --once     # una pasada

Cada vuelta solo consulta la base de datos (no abre el navegador). Chrome se abre únicamente
cuando hay órdenes pendientes y se cierra al terminar la pasada, que deja un resumen en el panel.
"""
import time

from django.core.management import call_command
from django.core.management.base import BaseCommand

from core.executor import worker


class Command(BaseCommand):
    help = "Ejecuta la cola de órdenes y la importación programada"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--drive-every", type=int, default=15, help="Minutos entre revisiones de Drive (0 = no)")
        parser.add_argument("--sleep", type=int, default=30)
        parser.add_argument(
            "--learn-every", type=float, default=6,
            help="Horas entre lecturas de los álbumes para aprender el mapa (0 = no). Si hay códigos "
                 "pendientes de aprender, lee antes (cada hora).",
        )

    def handle(self, *args, **opts):
        self._last_drive = 0.0
        while True:
            try:
                self._cycle(opts)
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # base de datos o red caídas: esperar y volver a intentar
                self.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M')} Error en la pasada: {exc}")
                if opts["once"]:
                    raise
            if opts["once"]:
                break
            time.sleep(opts["sleep"])

    def _cycle(self, opts):
        worker.recover_stale()
        if opts["drive_every"] and time.time() - self._last_drive >= opts["drive_every"] * 60:
            self._last_drive = time.time()
            try:
                call_command("import_inventory", drive=True)
            except Exception as exc:  # Drive no configurado o caído: no detener la cola
                self.stderr.write(f"Drive: {exc}")
        n = worker.run_once()
        self._learn(opts)
        if n:
            from core.models import AuditEvent

            self.stdout.write(f"{time.strftime('%Y-%m-%d %H:%M')} {n} órdenes procesadas")
            last = AuditEvent.objects.filter(event_type="ROBOT_RUN").order_by("-created_at").first()
            for line in worker.summary_lines(last):
                self.stdout.write("  " + line)

    def _learn(self, opts):
        """Lectura de álbumes para aprender el mapa (solo lectura). Solo con el robot de navegador."""
        from django.conf import settings

        from core.executor import learn

        if settings.KINO["PHOTOS_EXECUTOR"] != "playwright" or not learn.learn_due(opts.get("learn_every", 6)):
            return
        self.stdout.write(f"{time.strftime('%Y-%m-%d %H:%M')} Leyendo álbumes para aprender el mapa")
        try:
            total = learn.learn_pass(log=lambda m: self.stdout.write("  " + m))
        except Exception as exc:  # sin sesión o sin red: se reintenta en la próxima vuelta que toque
            from core.models import AuditEvent

            AuditEvent.log("robot", "ROBOT_LEARN", "robot", after={"errores": [f"{type(exc).__name__}: {exc}"[:200]]})
            self.stderr.write(f"Aprendizaje: {exc}")
            return
        self.stdout.write(
            f"  aprendidas {total['aprendidas']} · por revisar {total['por_revisar']} · "
            f"quitadas a mano {total['quitadas_a_mano']} · álbumes nuevos {total['albumes_nuevos']}"
        )
