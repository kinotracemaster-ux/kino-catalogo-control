"""Entrada para la app de inventario: marcar códigos como agotados o disponibles.

POST /api/agotados/
    Authorization: Bearer <KINO_API_TOKEN>
    {"agotados": ["C9102L", "C9099L-2"], "disponibles": ["C8498L"], "album": "CURREN DAMA"}

Un código es un SKU (todas sus fotos) o SKU-N° (solo esa foto). "album" es opcional:
sin él se aplica en todos los álbumes donde está la foto.
Agotado -> la foto se quita del álbum. Disponible -> vuelve, salvo bloqueo o stock en cero.
Las fotos nunca se borran de Google Fotos.
"""
import hmac
import json

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from core.models import Album
from core.services import agotados as svc

MAX_SKUS = 500


def _authorized(request):
    token = settings.KINO.get("API_TOKEN", "")
    given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    return bool(token) and hmac.compare_digest(token, given)


@csrf_exempt
@require_POST
def agotados(request):
    if not _authorized(request):
        return JsonResponse({"error": "no autorizado"}, status=401)
    try:
        data = json.loads(request.body or b"{}")
        sold_out = svc.parse_codes("\n".join(map(str, data.get("agotados", []))))
        available = svc.parse_codes("\n".join(map(str, data.get("disponibles", []))))
        album_name = str(data.get("album") or "").strip()
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({"error": "JSON inválido"}, status=400)
    if len(sold_out) + len(available) > MAX_SKUS:
        return JsonResponse({"error": f"máximo {MAX_SKUS} códigos por llamada"}, status=400)
    if set(sold_out) & set(available):
        return JsonResponse({"error": "un código no puede estar agotado y disponible a la vez"}, status=400)
    album = None
    if album_name:
        album = Album.objects.filter(name__iexact=album_name).first()
        if not album:
            return JsonResponse({"error": f"álbum no encontrado: {album_name}"}, status=400)

    out = {"retiros": 0, "restauraciones": 0, "no_encontrados": [], "siguen_fuera": 0}
    res = svc.resolve(sold_out, album)
    out["retiros"] = len(svc.agotar(res, None, "Agotado desde la app"))
    out["no_encontrados"] += res.not_found
    if res.not_found:  # el robot los quita en cuanto los aprenda al leer los álbumes
        from core.services import aprender

        aprender.register_not_found(res.not_found, album, None, "Agotado desde la app")
        out["pendientes_de_aprender"] = list(res.not_found)
    res = svc.resolve(available, album)
    cmds, kept = svc.restaurar(res, None)
    out["restauraciones"] = len(cmds)
    out["siguen_fuera"] = len(kept)
    out["no_encontrados"] += res.not_found
    return JsonResponse(out)
