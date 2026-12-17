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

from core.models import AlbumImage, AuditEvent, Command, PendingCode, PhotoBlock, Product, Visibility, normalize_sku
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


def _motivo(code, album=None):
    """(grupo, dato) de por qué un código no se encontró en el mapa.

    Grupos: foto_falta (el producto sí está, esa foto no; dato «SKU: fotos que sí tiene»), otro_album (el producto
    está en otro álbum; dato = los álbumes), sin_producto (el SKU no está en ningún álbum mapeado) y archivo
    (no hay foto sin SKU con ese nombre exacto).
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
            return "otro_album", ", ".join(sorted({ai.album.name for ai in imgs})[:3])
        if in_album:
            nums = sorted({_foto_n(_stem(ai.drive_image.filename), product.sku) for ai in in_album}, key=lambda n: (len(n), n))
            return "foto_falta", f"{product.sku}: {', '.join(nums[:12])}"
    return ("archivo" if ext else "sin_producto"), ""


def motivo_no_encontrado(code, album=None):
    """(grupo, texto) para el aviso agrupado de «No encontrados» (ver _motivo)."""
    g, dato = _motivo(code, album)
    if g == "otro_album":
        return g, f"{code} (está en {dato})"
    if g == "foto_falta":
        return g, f"{code} (el mapa tiene {dato})"
    return g, code


def motivo_corto(code, album=None):
    """Una frase simple con el motivo, para el detalle del panel."""
    g, dato = _motivo(code, album)
    return {
        "foto_falta": f"esa foto no está en el mapa (el mapa tiene {dato})",
        "otro_album": f"el producto está en otro álbum: {dato}",
        "sin_producto": "no está en ningún álbum mapeado (puede ser un SKU nuevo o un álbum sin mapear)",
        "archivo": "no hay ninguna foto sin SKU con ese nombre de archivo exacto",
    }[g]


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


def _fecha(dt):
    return timezone.localtime(dt).strftime("%d/%m/%Y")


def previo_lista(res):
    """ANTES de agotar: de cada código, cuántas fotos ya estaban agotadas (bloqueo activo), cuántas ya estaban fuera
    del álbum porque alguien las quitó a mano y cuántas son nuevas, con la fecha más antigua de cada caso.

    {código: {"antes": n, "a_mano": n, "nuevo": n, "f_antes": "dd/mm/aaaa", "f_mano": "dd/mm/aaaa"}}
    """
    todas = [ai for items in res.found.values() for ai in items]
    bloqueos = {b.album_image_id: b for b in PhotoBlock.objects.filter(active=True, album_image__in=todas)}
    out = {}
    for code, items in res.found.items():
        c = {"antes": 0, "a_mano": 0, "nuevo": 0}
        f_antes, f_mano = [], []
        for ai in items:
            if ai.pk in bloqueos:
                c["antes"] += 1
                f_antes.append(bloqueos[ai.pk].created_at)
            elif ai.observed_state == Visibility.HIDDEN:
                c["a_mano"] += 1
                if ai.observed_at:
                    f_mano.append(ai.observed_at)
            else:
                c["nuevo"] += 1
        c["f_antes"] = _fecha(min(f_antes)) if f_antes else ""
        c["f_mano"] = _fecha(min(f_mano)) if f_mano else ""
        out[code] = c
    return out


_ORDEN = ("revisar", "proceso", "por_salir", "volvio", "salio")  # del menos al más avanzado


def _estado_fotos(items):
    """{id de AlbumImage: estado}: salio, proceso, por_salir, revisar o volvio, según su última orden de retiro."""
    last = {}
    cmds = Command.objects.filter(action=Command.Action.REMOVE, album_image__in=items).order_by("-created_at")
    for c in cmds.values("album_image_id", "status"):
        last.setdefault(c["album_image_id"], c["status"])  # la más reciente de cada foto
    out = {}
    for ai in items:
        st = last.get(ai.pk)
        if ai.observed_state == Visibility.HIDDEN:
            out[ai.pk] = "salio"
        elif st in (Command.Status.NEEDS_HUMAN, Command.Status.FAILED):
            out[ai.pk] = "revisar"
        elif st == Command.Status.RUNNING:
            out[ai.pk] = "proceso"
        elif st or ai.desired_state == Visibility.HIDDEN:
            out[ai.pk] = "por_salir"  # en cola (o reintento)
        else:
            out[ai.pk] = "volvio"  # se restauró: ya no está agotada
    return out


def estado_lista(codes, album=None, previo=None, desde=None):
    """Estado EN VIVO de una lista de agotados, en grupos simples para el panel.

    previo = lo que ya había antes de agotar (ver previo_lista); desde = cuándo se pidió la lista.
    Devuelve {"grupos": [{"key", "titulo", "ayuda", "items": [{"code", "fotos", "nota", "motivo"}]}], "total", "activo", ...}.
    Se calcula de nuevo cada vez: lo que el robot aprende o quita se refleja solo.
    """
    previo = previo or {}
    res = resolve(codes, album)
    estados = _estado_fotos([ai for items in res.found.values() for ai in items])
    por_grupo = {k: [] for k in ("salio", "antes", "a_mano") + _ORDEN}
    for code in codes:
        items = res.found.get(code)
        if not items:
            continue
        sts = [estados[ai.pk] for ai in items]
        g = next(k for k in _ORDEN if k in sts)
        hechas = sts.count("salio")
        nota = f"{hechas} de {len(items)} ya salieron" if g != "salio" and hechas else ""
        p = previo.get(code)
        if p and g == "salio":
            if p["nuevo"]:  # salió con esta lista; algunas pudieron estar ya fuera
                extra = [f"{p[k]} {t}" for k, t in (("antes", "ya estaban agotadas"), ("a_mano", "ya no estaban en el álbum")) if p[k]]
                nota = "; ".join(extra)
            elif p["antes"]:
                g = "antes"
                nota = f"Agotado el {p['f_antes']}" + (f"; {p['a_mano']} quitada(s) a mano" if p["a_mano"] else "")
            else:
                g = "a_mano"
                nota = "Se quitó a mano" + (f" (visto el {p['f_mano']})" if p["f_mano"] else "")
        elif p and p["antes"]:
            nota = "; ".join(x for x in (nota, f"ya se había pedido el {p['f_antes']}") if x)
        por_grupo[g].append({"code": code, "fotos": len(items), "nota": nota, "motivo": ""})
    pedidos = {}
    if res.not_found and desde:  # códigos que ya se habían pedido antes y siguen sin encontrarse
        for pc in PendingCode.objects.filter(created_at__lt=desde).order_by("-created_at"):
            pedidos[pc.code.upper()] = _fecha(pc.created_at)
    no_enc = []
    for c in res.not_found:
        motivo = motivo_corto(c, album)
        if c.upper() in pedidos:
            motivo += f". Ya lo habías pedido el {pedidos[c.upper()]} y el robot sigue sin encontrarlo"
        no_enc.append({"code": c, "fotos": 0, "nota": "", "motivo": motivo})
    no_enc.sort(key=lambda it: (it["motivo"], it["code"]))  # mismo motivo, juntos
    grupos = [
        ("salio", "Ya salieron del álbum", "Salieron con esta lista: ya no están en el álbum."),
        ("proceso", "En proceso de salida", "El robot las está quitando ahora."),
        ("por_salir", "Por salir", "En cola: el robot las quita en unos minutos."),
        ("antes", "Ya agotados antes", "Ya estaban agotados y fuera del álbum: no se hizo nada."),
        ("a_mano", "Ya no están en el álbum", "Alguien las quitó a mano en Google Fotos: el robot no tuvo que hacer nada."),
        ("revisar", "Necesitan revisión", "El robot no pudo quitarlas; una persona debe mirarlas en «Órdenes»."),
        ("volvio", "Ya no están agotadas", "Se restauraron: volvieron al álbum."),
    ]
    out = [{"key": k, "titulo": t, "ayuda": h, "items": por_grupo[k]} for k, t, h in grupos if por_grupo[k]]
    if no_enc:
        out.append({
            "key": "no_encontrado", "titulo": "No se encuentran (no están en los álbumes mapeados)",
            "ayuda": "No están en el mapa. Quedan pendientes: si el robot los encuentra al leer los álbumes, pasan solos a «Por salir».",
            "items": no_enc,
        })
    vista = ["salio", "proceso", "por_salir", "antes", "a_mano", "no_encontrado", "revisar", "volvio"]
    out.sort(key=lambda g: vista.index(g["key"]))
    activo = bool(por_grupo["proceso"] or por_grupo["por_salir"])
    return {"grupos": out, "total": len(codes), "activo": activo, "pendientes_de_aprender": bool(no_enc)}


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
