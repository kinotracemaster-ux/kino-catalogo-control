"""Agotados manuales: códigos → fotos de un álbum (o de todos) → quitar / volver a poner.

Un código puede ser:
- un SKU completo (C9102L): todas sus fotos;
- un SKU con el número de foto (C9102L-3): solo esa foto (p. ej. un color).
Las fotos nunca se borran de Google Fotos: el robot solo las quita del álbum.
"""
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from django.db import transaction
from django.utils import timezone

from core.models import AlbumImage, AuditEvent, Command, PhotoBlock, Product, Visibility, normalize_sku
from core.services.decisions import apply_desired, product_state

_SPLIT = re.compile(r"[\s,;]+")
_EXT = re.compile(r"\.(jpe?g|png|webp|heic|gif)$", re.I)


def parse_codes(text):
    seen, out = set(), []
    for raw in _SPLIT.split(text or ""):
        code = normalize_sku(_EXT.sub("", raw.strip()))  # «H3941G-B.JPG» = «H3941G-B»
        if code and code not in seen:
            seen.add(code)
            out.append(code)
    return out


def _stem(filename):
    return PurePosixPath(filename).stem.upper()


@dataclass
class Resolution:
    found: dict = field(default_factory=dict)  # código -> [AlbumImage]
    not_found: list = field(default_factory=list)


def resolve(codes, album=None):
    res = Resolution()
    base = AlbumImage.objects.select_related("album", "drive_image")
    if album:
        base = base.filter(album=album)
    for code in codes:
        product = Product.objects.filter(sku=code).first()
        if product:
            items = list(base.filter(drive_image__products__product=product).distinct())
        else:
            items = [ai for ai in base.filter(drive_image__filename__istartswith=code) if _stem(ai.drive_image.filename) == code]
        if items:
            res.found[code] = items
        else:
            res.not_found.append(code)
    return res


def _product_of(ai):
    link = ai.drive_image.products.select_related("product").first()
    return link.product if link else None


def agotar(res, actor=None, reason=""):
    """Marca como agotadas las fotos encontradas y encola las órdenes de retiro."""
    user = actor if getattr(actor, "pk", None) else None
    created = []
    with transaction.atomic():
        for code, items in res.found.items():
            for ai in AlbumImage.objects.select_for_update().filter(pk__in=[a.pk for a in items]):
                block = ai.photo_blocks.filter(active=True).first()
                if not block:
                    block = PhotoBlock.objects.create(album_image=ai, code=code, reason=reason, created_by=user)
                    AuditEvent.log(actor, "AGOTADO", f"{ai.drive_image.filename} @ {ai.album}", after={"code": code})
                cmd = apply_desired(ai, Visibility.HIDDEN, Command.Source.MANUAL, f"pb{block.pk}", _product_of(ai), actor)
                if cmd:
                    created.append(cmd)
    return created


def restaurar(res, actor=None):
    """Quita el agotado. La foto vuelve al álbum salvo que el SKU siga bloqueado o sin stock."""
    user = actor if getattr(actor, "pk", None) else None
    created, kept = [], []
    with transaction.atomic():
        for items in res.found.values():
            for ai in AlbumImage.objects.select_for_update().filter(pk__in=[a.pk for a in items]):
                blocks = list(ai.photo_blocks.filter(active=True))
                if not blocks:
                    continue
                for b in blocks:
                    b.active, b.cleared_by, b.cleared_at = False, user, timezone.now()
                    b.save()
                AuditEvent.log(actor, "AGOTADO_RESTAURADO", f"{ai.drive_image.filename} @ {ai.album}")
                product = _product_of(ai)
                state = product_state(product) if product else None
                if state and (state.block or state.desired == Visibility.HIDDEN):
                    kept.append(ai)  # el SKU sigue bloqueado o con stock en cero
                    continue
                cmd = apply_desired(ai, Visibility.VISIBLE, Command.Source.MANUAL, f"rpb{blocks[0].pk}", product, actor)
                if cmd:
                    created.append(cmd)
    return created, kept
