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


def _sku_candidates(key):
    """M8496 ↔ 8496: en el mapa hay fotos «M8225-1», «M_8225-1» y «8225-1» del mismo SKU."""
    out = [key]
    if re.match(r"^\d", key):
        out.append("M" + key)
    elif re.match(r"^M\d", key):
        out.append(key[1:])
    return out


def _find_product(key):
    for k in _sku_candidates(key):
        p = Product.objects.filter(sku=k).first()
        if p:
            return p
    return None


def _foto_n(stem, sku):
    """«M8496-1» de SKU «M8496» → «1»."""
    s, k = _core(stem), _core(sku)
    return s[len(k):].lstrip("-") if s.startswith(k) and s != k else s


def motivo_no_encontrado(code, album=None):
    """(grupo, texto) de por qué un código no se encontró en el mapa.

    Grupos: foto_falta (el producto sí está, esa foto no), otro_album (el producto está en otro álbum),
    sin_producto (el SKU no está en ningún álbum mapeado), archivo (no hay foto sin SKU con ese nombre).
    """
    ext = bool(_ANY_EXT.search(code))
    key = normalize_sku(_EXT.sub("", code)) if ext else _clean(code)
    product = _find_product(key)
    if not product:
        m = re.match(r"^(.+)-([^-]+)$", key)
        if m:
            product = _find_product(m.group(1))
    if product:
        imgs = list(AlbumImage.objects.filter(drive_image__products__product=product).select_related("album", "drive_image").distinct())
        in_album = [ai for ai in imgs if not album or ai.album_id == album.pk]
        if imgs and not in_album:
            names = sorted({ai.album.name for ai in imgs})
            return "otro_album", f"{code} (está en {', '.join(names[:3])})"
        if in_album:
            nums = sorted({_foto_n(_stem(ai.drive_image.filename), product.sku) for ai in in_album}, key=lambda n: (len(n), n))
            return "foto_falta", f"{code} (el mapa tiene {product.sku}: {', '.join(nums[:12])})"
    return ("archivo" if ext else "sin_producto"), code


def resumen_no_encontrados(not_found, album=None, limit=60):
    """Textos para el panel: los códigos no encontrados agrupados por motivo."""
    grupos = {"foto_falta": [], "otro_album": [], "sin_producto": [], "archivo": []}
    for code in not_found:
        g, text = motivo_no_encontrado(code, album)
        grupos[g].append(text)

    def cortar(lista):
        return ", ".join(lista[:limit]) + (f" … y {len(lista) - limit} más" if len(lista) > limit else "")

    titulos = {
        "foto_falta": "El producto sí está en el mapa, pero esa foto no",
        "otro_album": f"El producto está en otro álbum, no en «{album}»" if album else "El producto está en otro álbum",
        "sin_producto": "El producto no está en ningún álbum del mapa (puede estar en un álbum sin mapear o ser un SKU nuevo)",
        "archivo": "No hay ninguna foto sin SKU con ese nombre de archivo exacto",
    }
    return [f"No encontrados · {titulos[g]} ({len(v)}): {cortar(v)}" for g, v in grupos.items() if v]


def estado_previo(res):
    """Antes de agotar: qué pasó ya con cada foto. Evita encolar de nuevo una lista repetida.

    Devuelve {código: {"nueva": n, "proceso": n, "revisar": n, "quitada": n}}:
    - quitada: el robot ya la sacó del álbum (estado observado = oculta);
    - proceso: hay una orden de retiro abierta (el robot la quitará en unos minutos);
    - revisar: la orden necesita intervención (el robot no pudo quitarla);
    - nueva: todavía no se había pedido.
    """
    out = {}
    for code, items in res.found.items():
        c = {"nueva": 0, "proceso": 0, "revisar": 0, "quitada": 0}
        for ai in items:
            if ai.observed_state == Visibility.HIDDEN:
                c["quitada"] += 1
                continue
            open_cmds = list(ai.commands.filter(action=Command.Action.REMOVE, status__in=Command.OPEN_STATUSES))
            if any(x.status == Command.Status.NEEDS_HUMAN for x in open_cmds):
                c["revisar"] += 1
            elif open_cmds:
                c["proceso"] += 1
            else:
                c["nueva"] += 1
        out[code] = c
    return out


def resumen_previo(prev, limit=60):
    """Textos para el panel: códigos repetidos que ya se quitaron, siguen en proceso o necesitan revisión."""
    grupos = {"quitada": [], "proceso": [], "revisar": [], "parcial": []}
    for code, c in prev.items():
        if not any(c[k] for k in ("quitada", "proceso", "revisar")):
            continue  # todo nuevo
        if c["nueva"]:
            partes = [f"{c[k]} {t}" for k, t in (("quitada", "ya quitadas"), ("proceso", "en proceso"), ("revisar", "en revisión")) if c[k]]
            grupos["parcial"].append(f"{code} ({', '.join(partes)}, {c['nueva']} nuevas)")
        elif c["revisar"]:
            grupos["revisar"].append(code)
        elif c["proceso"]:
            grupos["proceso"].append(code)
        else:
            grupos["quitada"].append(code)

    def cortar(lista):
        return ", ".join(lista[:limit]) + (f" … y {len(lista) - limit} más" if len(lista) > limit else "")

    textos = []
    if grupos["quitada"]:
        textos.append(("info", f"Ya estaban quitados del álbum ({len(grupos['quitada'])}): {cortar(grupos['quitada'])}"))
    if grupos["proceso"]:
        textos.append(("info", f"Ya estaban en proceso, el robot los está quitando ({len(grupos['proceso'])}): {cortar(grupos['proceso'])}"))
    if grupos["revisar"]:
        textos.append(("warning", f"Estaban en revisión, el robot no pudo quitarlos ({len(grupos['revisar'])}): {cortar(grupos['revisar'])}"))
    if grupos["parcial"]:
        textos.append(("info", f"Parte ya estaba hecha ({len(grupos['parcial'])}): {cortar(grupos['parcial'])}"))
    return textos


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
