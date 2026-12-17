"""El robot aprende el mapa con lo que ve en los álbumes («Aprende solo y me avisa»).

Cada vez que lee un álbum (índice foto → nombre de archivo):
- foto del álbum que NO está en el mapa: si el nombre es claro (SKU-N con un SKU conocido, o un
  SKU nuevo con forma clara) se agrega sola al mapa; si no, queda en «Por mapear» para revisión;
- foto del mapa que ya NO está en el álbum (alguien la quitó a mano): se anota como quitada,
  sin crear bloqueo ni orden;
- códigos agotados que no estaban en el mapa («pendientes de aprender»): si ahora aparecen,
  se agotan y recién ahí se encola la orden de quitar.

Lo aprendido solo AÑADE al mapa: nunca borra filas ni toca Google Fotos por sí mismo.
"""
import re
from collections import Counter
from pathlib import PurePosixPath

from django.db import transaction
from django.utils import timezone

from core.models import (
    Album, AlbumImage, AuditEvent, DiscoveredAlbum, DriveImage, PendingCode, PhotoToMap, Product, ProductImage,
    Visibility,
)

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".3gp", ".webm", ".gif", ".mkv"}
# Nombres que pone la cámara, WhatsApp o un programa: no dicen qué producto es.
AUTO_NAME = re.compile(
    r"^(IMG|VID|DSC|PXL|MVIMG|SCREENSHOT|CAPTURA|WHATSAPP|IMAGEN DE WHATSAPP|VIDEO DE WHATSAPP|SIN T[IÍ]TULO|"
    r"MESA DE TRABAJO|PHOTO|LV_|SSSTIK|GEMINI|CHATGPT|COLLAGE|MAIN-IMAGE|PICA-|DOWNLOAD|DESCARGA)",
    re.I,
)
SKU_SHAPE = re.compile(r"^[A-Z]{1,4}\d{3,6}[A-Z]{0,3}(-[A-Z])?$")  # C9102L, M8225, H3941G-B, JM2403
COPY_SUFFIX = re.compile(r"\s*\(\d+\)$")  # «X(1).jpg»: copia con el mismo nombre


def _clean(text):
    return re.sub(r"[\s:_]+", "", str(text)).upper()


def _variants(sku):
    """M8496 ↔ 8496: en el mapa hay fotos «M8225-1», «M_8225-1» y «8225-1» del mismo SKU."""
    out = [sku]
    if re.match(r"^\d", sku):
        out.append("M" + sku)
    elif re.match(r"^M\d", sku):
        out.append(sku[1:])
    return out


def _known(candidate):
    for v in _variants(candidate):
        if Product.objects.filter(sku=v).exists():
            return v
    return None


def suggest(filename):
    """(sku, automático, motivo). automático=True solo si no hay ninguna duda."""
    p = PurePosixPath(filename)
    if p.suffix.lower() in VIDEO_EXT:
        return "", False, "video"
    stem = p.stem.strip()
    if COPY_SUFFIX.search(stem):
        sku, _, _ = suggest(COPY_SUFFIX.sub("", stem) + p.suffix)
        return sku, False, "copia «(1)» de otra foto"
    if AUTO_NAME.match(stem):
        return "", False, "nombre automático (cámara, WhatsApp, programa)"
    clean = _clean(stem)
    base = re.sub(r"-\d{1,2}$", "", clean)  # «M8496-6» → «M8496»; «H3941G-B-1» → «H3941G-B»
    for cand in dict.fromkeys([clean, base]):  # primero el nombre completo (foto sin número)
        sku = _known(cand)
        if sku:
            return sku, True, ""
    digits = re.search(r"\d{3,6}", base)
    if digits:  # mismos números con otras letras (PC8314 / M8314): no adivinar
        similar = [s for s in Product.objects.filter(sku__contains=digits.group()).values_list("sku", flat=True)
                   if re.search(r"\d{3,6}", s) and re.search(r"\d{3,6}", s).group() == digits.group()]
        if similar:
            return similar[0], False, f"se parece a {', '.join(similar[:3])}"
    if base != clean and SKU_SHAPE.match(base):
        return base, True, ""  # SKU nuevo con forma clara y número de foto: C9999L-2
    if re.fullmatch(r"[\d\-]+", clean):
        return "", False, "solo números"
    return (base if SKU_SHAPE.match(base) else ""), False, "nombre sin número de foto o sin forma de SKU"


def add_to_map(album, filename, sku, verified=False):
    """Agrega una foto al mapa como lo hace la carga del Sheet (solo añade)."""
    product, _ = Product.objects.get_or_create(sku=sku)
    di = DriveImage.objects.filter(filename=filename).order_by("pk").first()
    if not di:
        di, _ = DriveImage.objects.get_or_create(
            drive_file_id=f"gfotos:{filename}", defaults={"filename": filename, "folder_path": "aprendido por el robot"}
        )
    ProductImage.objects.get_or_create(product=product, drive_image=di, defaults={"verified": verified})
    ai, _ = AlbumImage.objects.get_or_create(
        album=album, drive_image=di,
        defaults=dict(photos_item_locator=filename, mapping_verified=True, observed_state=Visibility.VISIBLE,
                      observed_at=timezone.now()),
    )
    return ai


def _key(filename):
    """Nombre para comparar sin extensión, copias «(1)», «_», «:» ni la «M» inicial."""
    stem = _clean(COPY_SUFFIX.sub("", PurePosixPath(filename).stem))
    return stem[1:] if re.match(r"^M\d", stem) else stem


def learn_from_index(album, index, complete=True):
    """Aprende de un álbum leído. index = {id de foto: nombre de archivo} de las fotos que hay AHORA.

    complete=False (quedaron fotos sin leer): solo agrega; no marca nada como quitado a mano.
    """
    names = Counter(v for v in index.values() if v)
    stats = {"aprendidas": 0, "por_revisar": 0, "quitadas_a_mano": 0}
    with transaction.atomic():
        existing = {ai.drive_image.filename: ai for ai in AlbumImage.objects.filter(album=album).select_related("drive_image")}
        known = {p.filename: p for p in PhotoToMap.objects.filter(album=album)}
        for fn, count in names.items():
            if fn in existing:
                continue
            ptm = known.get(fn)
            if ptm and ptm.status != PhotoToMap.Status.PENDING:
                continue  # ya resuelta (asignada, descartada o aprendida)
            sku, auto, reason = suggest(fn)
            if count > 1:
                auto, reason = False, f"hay {count} fotos con este nombre en el álbum"
            if auto:
                ai = add_to_map(album, fn, sku)
                existing[fn] = ai
                PhotoToMap.objects.update_or_create(
                    album=album, filename=fn,
                    defaults={"suggested_sku": sku, "status": PhotoToMap.Status.LEARNED, "album_image": ai, "reason": ""},
                )
                stats["aprendidas"] += 1
            elif ptm:
                ptm.suggested_sku, ptm.reason = sku, reason
                ptm.save()  # actualiza «visto por última vez»
            else:
                PhotoToMap.objects.create(album=album, filename=fn, suggested_sku=sku, reason=reason)
                stats["por_revisar"] += 1

        blank = sum(1 for v in index.values() if not v)
        if complete and not blank:
            present = {_key(f) for f in names}
            now = timezone.now()
            for fn, ai in existing.items():
                if ai.observed_state == Visibility.VISIBLE and fn not in names and _key(fn) not in present:
                    AlbumImage.objects.filter(pk=ai.pk).update(observed_state=Visibility.HIDDEN, observed_at=now)
                    AuditEvent.log("robot", "QUITADA_A_MANO", f"{fn} @ {album}")
                    stats["quitadas_a_mano"] += 1
    return stats


def register_not_found(codes, album=None, user=None, reason=""):
    """Códigos agotados que no están en el mapa: quedan esperando a que el robot los aprenda."""
    out = []
    actor = user if getattr(user, "pk", None) else None
    for code in codes:
        open_ = PendingCode.objects.filter(
            code__iexact=code, album=album, status__in=[PendingCode.Status.WAITING, PendingCode.Status.NOT_FOUND]
        ).first()
        if open_:
            if open_.status == PendingCode.Status.NOT_FOUND:
                open_.status = PendingCode.Status.WAITING
                open_.save(update_fields=["status"])
            out.append(open_)
            continue
        out.append(PendingCode.objects.create(code=code, album=album, reason=reason[:300], created_by=actor))
    return out


def retry_pending(mark_not_found=False):
    """Vuelve a buscar en el mapa los códigos pendientes; los que ya se aprendieron se agotan."""
    from core.services import agotados as svc

    stats = {"agotados": 0, "fotos": 0, "siguen": 0}
    now = timezone.now()
    for pc in PendingCode.objects.filter(status__in=[PendingCode.Status.WAITING, PendingCode.Status.NOT_FOUND]):
        res = svc.resolve([pc.code], pc.album)
        if res.found:
            svc.agotar(res, pc.created_by, pc.reason or "Agotado (aprendido por el robot)")
            pc.status, pc.photos = PendingCode.Status.LEARNED, sum(len(v) for v in res.found.values())
            stats["agotados"] += 1
            stats["fotos"] += pc.photos
            AuditEvent.log("robot", "PENDIENTE_APRENDIDO", pc.code, after={"fotos": pc.photos})
        else:
            stats["siguen"] += 1
            if mark_not_found:
                pc.status = PendingCode.Status.NOT_FOUND
        pc.checked_at = now
        pc.save()
    return stats


def assign(ptm, sku, user=None):
    """Una persona asigna el SKU a una foto «Por mapear»."""
    from core.models import normalize_sku

    sku = normalize_sku(sku)
    with transaction.atomic():
        ai = add_to_map(ptm.album, ptm.filename, sku, verified=True)
        ptm.status, ptm.suggested_sku, ptm.album_image = PhotoToMap.Status.ASSIGNED, sku, ai
        ptm.resolved_by = user if getattr(user, "pk", None) else None
        ptm.save()
        AuditEvent.log(user, "MAPA_ASIGNADO", f"{ptm.filename} @ {ptm.album}", after={"sku": sku})
    retry_pending()
    return ai


def register_discovered(found):
    """found = [(nombre, enlace, n° de fotos)] de los álbumes compartidos de la cuenta.

    Los que no están en el panel quedan como «Álbum nuevo» (sin autorizar)."""
    names = {a.name.strip().upper() for a in Album.objects.all()}
    urls = set(Album.objects.exclude(share_url=None).values_list("share_url", flat=True))
    new = 0
    for name, url, items in found:
        in_panel = name.strip().upper() in names or url in urls
        da = DiscoveredAlbum.objects.filter(name__iexact=name.strip()).first()
        if in_panel:
            if da and da.status == DiscoveredAlbum.Status.NEW:
                da.status = DiscoveredAlbum.Status.ADDED
                da.save()
            continue
        if da:
            da.share_url, da.items = url, items
            da.save()
        else:
            DiscoveredAlbum.objects.create(name=name.strip(), share_url=url, items=items)
            new += 1
    return new


def summary():
    """Para el aviso del panel: lo último que aprendió el robot y lo que espera revisión."""
    last = AuditEvent.objects.filter(event_type="ROBOT_LEARN").order_by("-created_at").first()
    data = (last.after_json or {}) if last else {}
    return {
        "last": last,
        "aprendidas": data.get("aprendidas", 0),
        "quitadas_a_mano": data.get("quitadas_a_mano", 0),
        "por_revisar": PhotoToMap.objects.filter(status=PhotoToMap.Status.PENDING).count(),
        "pendientes": PendingCode.objects.filter(status=PendingCode.Status.WAITING).count(),
        "no_encontrados": PendingCode.objects.filter(status=PendingCode.Status.NOT_FOUND).count(),
        "albumes_nuevos": DiscoveredAlbum.objects.filter(status=DiscoveredAlbum.Status.NEW).count(),
    }
