"""Buscar un código y ver dónde está: en qué álbum (con su enlace de Google Fotos) y si sigue en el álbum o está agotado.

Entiende lo mismo que la pantalla «Agotados»: un SKU (C9102L), un SKU con foto (C9102L-3) o un nombre de archivo
(H3941G-B.JPG, 3.jpg). No cambia nada: solo mira.
"""
from urllib.parse import quote

from core.models import Command, PhotoBlock, Visibility
from core.services import agotados as ag

# del estado más «normal» al que pide atención
GRUPOS = {"en_album": "En el álbum", "agotada": "Agotadas (ya fuera del álbum)", "saliendo": "Agotadas, saliendo del álbum",
          "a_mano": "Ya no están en el álbum (quitadas a mano)", "volviendo": "Volviendo al álbum"}


def busqueda_exacta(archivo):
    """Enlace a la búsqueda de Google Fotos con el nombre entre comillas: así trae justo esa foto (sin comillas es difusa).

    Busca en la biblioteca de la cuenta con la sesión iniciada: hay que abrirlo con la cuenta de ventas."""
    return "https://photos.google.com/search/" + quote(f'"{archivo}"')


def _estado(ai, block, cs, volviendo):
    """(clave, texto, fecha) de una foto en un álbum. cs = estado de su última orden de retiro (ver agotados._estado_fotos)."""
    agotada = bool(block) or ai.desired_state == Visibility.HIDDEN
    if agotada:
        fecha = block.created_at if block else ai.observed_at
        if ai.observed_state == Visibility.HIDDEN:
            return "agotada", "Agotada · ya está fuera del álbum", fecha
        if cs == "proceso":
            return "saliendo", "Agotada · el robot la está quitando ahora", fecha
        if cs == "revisar":
            return "saliendo", "Agotada · el robot no pudo quitarla (revisar en «Órdenes»)", fecha
        return "saliendo", "Agotada · por salir del álbum (en cola)", fecha
    if ai.observed_state == Visibility.HIDDEN:
        if volviendo:
            return "volviendo", "Se está devolviendo al álbum", ai.observed_at
        return "a_mano", "Ya no está en el álbum (se quitó a mano)", ai.observed_at
    if ai.observed_state == Visibility.VISIBLE:
        return "en_album", "En el álbum", ai.observed_at
    return "en_album", "En el álbum (todavía sin verificar)", None


def buscar(q, limit=30):
    """{"filas": [...], "no_encontrados": [(código, motivo)], "resumen": [(título, n, clave)]}."""
    codes = ag.parse_codes(q)[:limit]
    res = ag.resolve(codes)
    todas = [ai for items in res.found.values() for ai in items]
    cs = ag._estado_fotos(todas)
    bloqueos = {b.album_image_id: b for b in PhotoBlock.objects.filter(active=True, album_image__in=todas)}
    volviendo = set(
        Command.objects.filter(action=Command.Action.ADD, status__in=Command.OPEN_STATUSES, album_image__in=todas)
        .values_list("album_image_id", flat=True)
    )
    filas, cuenta = [], {}
    for code, items in res.found.items():
        for ai in sorted(items, key=lambda a: (a.album.name, a.drive_image.filename)):
            clave, texto, fecha = _estado(ai, bloqueos.get(ai.pk), cs[ai.pk], ai.pk in volviendo)
            cuenta[clave] = cuenta.get(clave, 0) + 1
            filas.append({
                "code": code, "archivo": ai.drive_image.filename, "album_obj": ai.album,
                "foto_url": busqueda_exacta(ai.drive_image.filename),
                "clave": clave, "estado": texto, "fecha": fecha,
            })
    return {
        "filas": filas,
        "no_encontrados": [(c, ag.motivo_corto(c)) for c in res.not_found],
        "resumen": [(GRUPOS[k], cuenta[k], k) for k in GRUPOS if cuenta.get(k)],
        "codigos": codes,
    }
