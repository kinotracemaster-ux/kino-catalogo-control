"""Trabajador de la cola: toma órdenes pendientes y las pasa al ejecutor."""
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.models import AlbumImage, AuditEvent, Command
from core.executor.photos import get_executor

STALE_RUNNING = timedelta(minutes=30)


def recover_stale():
    """Órdenes RUNNING viejas (p. ej. tras un reinicio) no se repiten a ciegas: van a revisión."""
    return Command.objects.filter(
        status=Command.Status.RUNNING, started_at__lt=timezone.now() - STALE_RUNNING
    ).update(status=Command.Status.NEEDS_HUMAN, error_code="STALE_RUNNING")


def claim_next(exclude_actions=()):
    with transaction.atomic():
        cmd = (
            Command.objects.select_for_update(skip_locked=True)
            .exclude(action__in=exclude_actions)
            .filter(
                status__in=[Command.Status.PENDING, Command.Status.RETRYABLE_ERROR],
                album_image__album__paused=False,
                album_image__album__authorized=True,
            )
            .order_by("created_at")
            .first()
        )
        if not cmd:
            return None
        cmd.status = Command.Status.RUNNING
        cmd.attempts += 1
        cmd.started_at = timezone.now()
        cmd.save(update_fields=["status", "attempts", "started_at"])
        return cmd


def claim_batch(action=Command.Action.REMOVE, limit=500):
    """Toma de una vez todas las órdenes pendientes de una acción (para agruparlas por álbum)."""
    with transaction.atomic():
        cmds = list(
            Command.objects.select_for_update(skip_locked=True)
            .filter(
                status__in=[Command.Status.PENDING, Command.Status.RETRYABLE_ERROR],
                action=action,
                album_image__album__paused=False,
                album_image__album__authorized=True,
            )
            .select_related("album_image__album", "album_image__drive_image")
            .order_by("created_at")[:limit]
        )
        now = timezone.now()
        for c in cmds:
            c.status, c.attempts, c.started_at = Command.Status.RUNNING, c.attempts + 1, now
        Command.objects.bulk_update(cmds, ["status", "attempts", "started_at"])
    return cmds


def release(cmds):
    """Devuelve a la cola órdenes tomadas que no se llegaron a procesar."""
    Command.objects.filter(pk__in=[c.pk for c in cmds], status=Command.Status.RUNNING).update(
        status=Command.Status.PENDING, started_at=None
    )


def apply_result(cmd, result, actor="robot"):
    cmd.status = result.status
    cmd.error_code = result.error_code
    cmd.error_detail = result.detail
    if result.status == Command.Status.RETRYABLE_ERROR and cmd.attempts >= settings.KINO["MAX_COMMAND_ATTEMPTS"]:
        cmd.status = Command.Status.FAILED
    if cmd.status in (Command.Status.CONFIRMED, Command.Status.FAILED):
        cmd.finished_at = timezone.now()
    cmd.save()
    if result.observed:
        AlbumImage.objects.filter(pk=cmd.album_image_id).update(
            observed_state=result.observed, observed_at=timezone.now()
        )
    AuditEvent.log(actor, f"COMMAND_{cmd.status}", f"cmd{cmd.pk}", after={"error": result.error_code})


def confirm_manually(cmd, user, evidence=""):
    """Modo asistido: una persona hizo el cambio en el álbum y lo confirma."""
    from core.models import Visibility

    observed = Visibility.VISIBLE if cmd.action == Command.Action.ADD else Visibility.HIDDEN
    cmd.status = Command.Status.CONFIRMED
    cmd.finished_at = timezone.now()
    cmd.confirmed_by = user
    cmd.evidence = evidence
    cmd.save()
    AlbumImage.objects.filter(pk=cmd.album_image_id).update(observed_state=observed, observed_at=timezone.now())
    AuditEvent.log(user, "COMMAND_CONFIRMED_MANUAL", f"cmd{cmd.pk}", after={"evidence": evidence})


STOP_CODES = ("LOGIN_REQUIRED", "UI_CHANGED")


def _stop(cmd):
    return cmd.status == Command.Status.NEEDS_HUMAN and cmd.error_code in STOP_CODES


def run_once():
    """Una pasada: retiros por lotes (un álbum a la vez) y después restauraciones una a una.

    El navegador solo se abre si hay órdenes (el ejecutor lo crea al primer uso) y se cierra
    al terminar la pasada. Al final deja un resumen («ROBOT_RUN») que muestra el panel.
    """
    executor = get_executor()
    if executor.name == "assisted":
        return 0  # en modo asistido las órdenes esperan a una persona en el panel
    processed, summary, stopped = 0, {}, False

    def note(cmd):
        ai = cmd.album_image
        summary.setdefault(ai.album.name, []).append(
            {"archivo": ai.drive_image.filename, "accion": cmd.action, "estado": cmd.status, "error": cmd.error_code}
        )

    try:
        if hasattr(executor, "run_batch"):
            for action in (Command.Action.REMOVE, Command.Action.ADD):
                groups = {}
                for c in claim_batch(action):
                    groups.setdefault(c.album_image.album_id, []).append(c)
                for group in groups.values():
                    if stopped:
                        release(group)
                        continue
                    for cmd, res in zip(group, executor.run_batch(group[0].album_image.album, group, action)):
                        apply_result(cmd, res)
                        note(cmd)
                        processed += 1
                        stopped = stopped or _stop(cmd)
        # En modo por lotes, retiros y restauraciones ya se intentaron arriba: los que fallaron
        # esperan a la siguiente pasada (no se repiten por el camino de una en una).
        batched = (Command.Action.REMOVE, Command.Action.ADD) if hasattr(executor, "run_batch") else ()
        while not stopped and (cmd := claim_next(batched)) is not None:
            apply_result(cmd, executor.run(cmd))
            note(cmd)
            processed += 1
            stopped = _stop(cmd)  # sin sesión o con la interfaz cambiada no tiene sentido seguir
    finally:
        getattr(executor, "close", lambda: None)()
    if summary:
        notes = getattr(executor, "last_notes", [])
        AuditEvent.log("robot", "ROBOT_RUN", "robot", after={"albumes": summary, "avisos": notes})
    return processed


def summary_lines(event):
    """Texto legible del resumen de una pasada (para el panel y la consola)."""
    data = (event.after_json or {}) if event else {}
    lines = []
    for album, rows in sorted(data.get("albumes", {}).items()):
        ok = [r["archivo"] for r in rows if r["estado"] == "CONFIRMED" and r["accion"] == "REMOVE"]
        back = [r["archivo"] for r in rows if r["estado"] == "CONFIRMED" and r["accion"] == "ADD"]
        bad = [f'{r["archivo"]} ({r["error"] or r["estado"]})' for r in rows if r["estado"] != "CONFIRMED"]
        parts = []
        if ok:
            parts.append(f"quitadas {len(ok)}: " + ", ".join(ok))
        if back:
            parts.append(f"vueltas a poner {len(back)}: " + ", ".join(back))
        if bad:
            parts.append(f"pendientes/revisar {len(bad)}: " + ", ".join(bad))
        lines.append(f"{album} — " + " · ".join(parts))
    lines += [f"Aviso: {a}" for a in data.get("avisos", [])]
    return lines
