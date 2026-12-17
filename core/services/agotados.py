"""Agotados manuales: códigos → fotos de un álbum (o de todos) → quitar / volver a poner.

Un código puede ser:
- un SKU completo (C9102L): todas sus fotos;
- un SKU con el número de foto (C9102L-3): solo esa foto (p. ej. un color);
- con extensión (H3941G-B.JPG) vale lo mismo que sin ella si es de un SKU;
- para una foto del mapa SIN SKU, su nombre de archivo exacto con extensión (3.jpg, «Sin título-1.jpg»,
  22.mp4): solo ese archivo. «3.jpg» no toca «3.jpeg».
Las fotos nunca se borran de Google Fotos: el robot solo las quita del álbum.
"""
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.models import AlbumImage, AuditEvent, Command, PhotoBlock, Product, Visibility, normalize_sku
from core.services.decisions import apply_desired, product_state

_SPLIT = re.compile(r"[\s,;]+")
_EXT = re.compile(r"\.(jpe?g|png|webp|heic|gif)$", re.I)


_ANY_EXT = re.compile(r"\.[A-Za-z0-9]{2,5}$")


def parse_codes(text):
    """Códigos separados por línea, coma, punto y coma o espacio.

    Un nombre de archivo con espacios («Sin título-1.jpg») se toma entero si va solo en su línea.
    Con extensión se conserva tal cual (resolve() busca primero el archivo exacto).
    """
    seen, out = set(), []
    for line in (text or "").splitlines():
        for part in re.split(r"[,;]+", line):
            part = part.strip()
            tokens = [part] if " " in part and _ANY_EXT.search(part) else part.split()
            for raw in tokens:
                # un nombre de archivo se conserva tal cual (tildes incluidas); un SKU va en mayúsculas
                code = raw.strip() if _ANY_EXT.search(raw) else normalize_sku(raw)
                if code and code.casefold() not in seen:
                    seen.add(code.casefold())
                    out.append(code)
    return out


def _stem(filename):
    return PurePosixPath(filename).stem.upper()


def _clean(code):
    """Código sin extensión como se escribe en el inventario: «M:8496-6» = «M8496-6».

    Quita los «:» y «_» (no son parte de un SKU) y los espacios internos.
    """
    return re.sub(r"[\s:_]+", "", str(code)).upper()


def _core(text):
    """Para comparar nombres de archivo: sin «:», «_» ni la «M» inicial (hay fotos «M8225-1», «M_8225-1» y «8225-1»)."""
    t = _clean(text)
    return t[1:] if re.match(r"^M\d", t) else t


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
        key = normalize_sku(_EXT.sub("", code)) if _ANY_EXT.search(code) else _clean(code)  # «H3941G-B.JPG» = «H3941G-B»; «M:8496» = «M8496»
        product = Product.objects.filter(sku=key).first()
        if product:
            items = list(base.filter(drive_image__products__product=product).distinct())
        else:
            # sin extensión solo se buscan fotos con SKU: «3» no debe agotar 3.jpg y 3.jpeg sin SKU
            core = _core(key)
            items = [
                ai for ai in base.filter(drive_image__filename__icontains=core, drive_image__products__isnull=False).distinct()
                if _core(_stem(ai.drive_image.filename)) == core
            ]
        if not items and _ANY_EXT.search(code):
            # foto sin SKU: solo el archivo exacto («3.jpg» no toca «3.jpeg»)
            items = list(base.filter(Q(drive_image__filename=code) | Q(drive_image__filename__iexact=code)))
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
