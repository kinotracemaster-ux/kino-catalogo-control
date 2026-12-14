"""Entrada para la app de inventario: marcar SKU como agotados o disponibles.

POST /api/agotados/
    Authorization: Bearer <KINO_API_TOKEN>
    {"agotados": ["C9102L", ...], "disponibles": ["C9099L", ...]}

Agotado  -> bloqueo «Agotado desde la app» -> órdenes para QUITAR sus fotos de cada álbum.
Disponible -> se libera SOLO un bloqueo puesto por la app (no los manuales del panel)
              -> si el inventario lo permite, órdenes para VOLVER a añadir las fotos.
Las fotos nunca se borran de Google Fotos; solo se quitan/añaden del álbum.
"""
import hmac
import json

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from core.models import Product, normalize_sku
from core.services import decisions

APP_REASON = "Agotado desde la app"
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
        sold_out = [normalize_sku(s) for s in data.get("agotados", [])]
        available = [normalize_sku(s) for s in data.get("disponibles", [])]
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({"error": "JSON inválido"}, status=400)
    if len(sold_out) + len(available) > MAX_SKUS:
        return JsonResponse({"error": f"máximo {MAX_SKUS} SKU por llamada"}, status=400)
    if set(sold_out) & set(available):
        return JsonResponse({"error": "un SKU no puede estar agotado y disponible a la vez"}, status=400)

    out = {"retiros": 0, "restauraciones": 0, "no_encontrados": [], "bloqueo_manual_se_mantiene": []}
    for sku in sold_out:
        product = Product.objects.filter(sku=sku).first()
        if not product:
            out["no_encontrados"].append(sku)
            continue
        _, _, cmds = decisions.block_product(product, None, APP_REASON)
        out["retiros"] += len(cmds)
    for sku in available:
        product = Product.objects.filter(sku=sku).first()
        if not product:
            out["no_encontrados"].append(sku)
            continue
        block = product.active_block
        if block and block.reason != APP_REASON:
            out["bloqueo_manual_se_mantiene"].append(sku)
            continue
        _, _, cmds = decisions.release_block(product, None)
        out["restauraciones"] += len(cmds)
    return JsonResponse(out)
