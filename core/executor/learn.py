"""Pasada de aprendizaje: el robot lee los álbumes (solo lectura) y aprende el mapa.

- Lee cada álbum autorizado; la primera vez foto por foto, después solo las fotos nuevas.
- Lo que ve pasa a core.services.aprender (agrega al mapa lo claro, deja lo dudoso en «Por mapear»).
- Lista los álbumes compartidos de la cuenta que no están en el panel («Álbumes nuevos»); no los autoriza.
- Al final reintenta los códigos «pendientes de aprender».

No hace ningún clic que cambie algo en Google Fotos.
"""
import os
import re
import time
from contextlib import contextmanager

from django.conf import settings

from core.models import Album, AuditEvent


@contextmanager
def open_batch():
    """Navegador con la sesión de ventas y el índice guardado. Solo uno a la vez (perfil bloqueado)."""
    from playwright.sync_api import sync_playwright

    from core.executor.album_batch import BatchRobot, IndexCache
    from core.executor.gphotos import GooglePhotosRobot

    os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")  # ver photos.py
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            settings.KINO["PHOTOS_PROFILE_DIR"], headless=settings.KINO["PHOTOS_HEADLESS"], locale="es-419",
            channel=settings.KINO["PHOTOS_BROWSER_CHANNEL"], viewport={"width": 1400, "height": 900},
        )
        try:
            page = ctx.new_page()
            yield BatchRobot(GooglePhotosRobot(page), IndexCache(settings.KINO["PHOTOS_INDEX_FILE"])), page
        finally:
            ctx.close()


def list_shared_albums(page, scrolls=40):
    """[(nombre, enlace compartido, n° de fotos)] de la página de álbumes. Solo lectura."""
    page.goto("https://photos.google.com/albums", wait_until="domcontentloaded")
    page.wait_for_timeout(5000)
    seen = {}
    for _ in range(scrolls):
        for a in page.locator('a[href*="/share/"]').all():
            href = a.evaluate("e => e.href")
            if "key=" not in href or href in seen:
                continue
            text = (a.inner_text() or "").strip().split("\n")
            name = text[0].strip() if text else ""
            m = re.search(r"([\d.]+)\s+elementos?", " ".join(text))
            if name:
                seen[href] = (name, href, int(m.group(1).replace(".", "")) if m else None)
        before = len(seen)
        page.mouse.wheel(0, 2500)
        page.wait_for_timeout(600)
        if len(seen) == before and _ > 5:
            break
    return list(seen.values())


def read_album(batch, album):
    """Lee un álbum y aprende. Devuelve (stats, completo)."""
    from core.services import aprender

    index, tiles = batch.build_index(album.share_url, set())
    now = {p: index[p] for p in tiles if p in index}
    complete = len(now) == len(tiles)
    return aprender.learn_from_index(album, now, complete), complete


def learn_pass(log=print, discover=True):
    """Una pasada completa. Devuelve el resumen que queda en el panel (AuditEvent ROBOT_LEARN)."""
    from core.services import aprender

    albums = list(Album.objects.filter(authorized=True, paused=False).exclude(share_url=None).order_by("name"))
    total = {"aprendidas": 0, "por_revisar": 0, "quitadas_a_mano": 0, "albumes": {}, "errores": [], "albumes_nuevos": 0}
    all_complete = True
    with open_batch() as (batch, page):
        for album in albums:
            t0 = time.time()
            try:
                stats, complete = read_album(batch, album)
            except Exception as e:  # un álbum que falla no detiene los demás
                all_complete = False
                total["errores"].append(f"{album.name}: {type(e).__name__}")
                log(f"{album.name}: error {type(e).__name__}: {e}"[:300])
                continue
            all_complete = all_complete and complete
            for k in ("aprendidas", "por_revisar", "quitadas_a_mano"):
                total[k] += stats[k]
            if any(stats.values()):
                total["albumes"][album.name] = stats
            log(f"{album.name}: {stats} ({time.time() - t0:.0f} s){'' if complete else ' — quedaron fotos sin leer'}")
        if discover:
            try:
                total["albumes_nuevos"] = aprender.register_discovered(list_shared_albums(page))
            except Exception as e:
                total["errores"].append(f"lista de álbumes: {type(e).__name__}")
    total["pendientes"] = aprender.retry_pending(mark_not_found=all_complete)
    AuditEvent.log("robot", "ROBOT_LEARN", "robot", after=total)
    return total


def learn_due(every_hours=6, pending_minutes=60):
    """¿Toca aprender? Cada N horas, o antes si hay códigos esperando a ser aprendidos."""
    from django.utils import timezone

    from core.models import PendingCode

    last = AuditEvent.objects.filter(event_type="ROBOT_LEARN").order_by("-created_at").first()
    if not every_hours:
        return False
    if not last:
        return True
    age = (timezone.now() - last.created_at).total_seconds()
    if age >= every_hours * 3600:
        return True
    return age >= pending_minutes * 60 and PendingCode.objects.filter(status=PendingCode.Status.WAITING).exists()
