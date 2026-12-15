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
        if n:
            from core.models import AuditEvent

            self.stdout.write(f"{time.strftime('%Y-%m-%d %H:%M')} {n} órdenes procesadas")
            last = AuditEvent.objects.filter(event_type="ROBOT_RUN").order_by("-created_at").first()
            for line in worker.summary_lines(last):
                self.stdout.write("  " + line)
