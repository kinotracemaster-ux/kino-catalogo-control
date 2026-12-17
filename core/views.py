import time
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.executor import worker
from core.models import Album, AuditEvent, Command, InventorySnapshot, ManualBlock, Product, normalize_sku
from core.permissions import has_role, role_required
from core.services import decisions, importer


def _ctx(request, **extra):
    extra.update(
        can_operate=has_role(request.user, "Operador"),
        can_supervise=has_role(request.user, "Supervisor"),
        executor_mode=settings.KINO["PHOTOS_EXECUTOR"],
    )
    return extra


@login_required
def dashboard(request):
    snap = InventorySnapshot.latest_valid()
    counts = {}
    stale = False
    if snap:
        items = snap.items.all()
        counts = {
            "total": items.count(),
            "available": items.filter(stock__gt=0, flagged="").count(),
            "sold_out": items.filter(stock__lte=0, flagged="").count(),
            "review": items.exclude(flagged="").count(),
        }
        stale = timezone.now() - snap.imported_at > timedelta(hours=settings.KINO["STALE_INVENTORY_HOURS"])
    cmd_counts = dict(Command.objects.values_list("status").annotate(n=Count("id")))
    return render(
        request,
        "core/dashboard.html",
        _ctx(
            request,
            snap=snap,
            counts=counts,
            stale=stale,
            blocks=ManualBlock.objects.filter(active=True).count(),
            cmd_counts={label: cmd_counts.get(value, 0) for value, label in Command.Status.choices},
            pending_review=InventorySnapshot.objects.filter(status=InventorySnapshot.Status.REVIEW).count(),
            albums=Album.objects.all(),
            learn=_learn_summary(),
        ),
    )


@login_required
def product_search(request):
    """Buscar un código (SKU, SKU-N° de foto o nombre de archivo): en qué álbum está, si sigue o está agotado, y el enlace."""
    from core.services import buscar

    q = request.GET.get("q", "").strip()
    found = buscar.buscar(q) if q else None
    # sin resultado exacto: referencias que se parecen (como antes)
    parecidas = Product.objects.filter(sku__icontains=normalize_sku(q))[:30] if q and not (found and found["filas"]) else []
    return render(request, "core/search.html", _ctx(request, q=q, found=found, results=parecidas))


@login_required
def product_detail(request, sku):
    product = get_object_or_404(Product, sku=normalize_sku(sku))
    state = decisions.product_state(product)
    return render(
        request,
        "core/product.html",
        _ctx(
            request,
            product=product,
            state=state,
            album_count=len({ai.album_id for ai in state.album_images}),
            images=product.images.select_related("drive_image"),
            commands=product.commands.select_related("album_image__album")[:20],
            history=product.manual_blocks.order_by("-created_at")[:10],
        ),
    )


@login_required
@role_required("Operador")
@require_POST
def product_block(request, sku):
    product = get_object_or_404(Product, sku=normalize_sku(sku))
    _, state, cmds = decisions.block_product(product, request.user, request.POST.get("reason", "")[:300])
    messages.success(request, f"{product.sku} bloqueado. Órdenes de retiro creadas: {len(cmds)}. Estado: pendiente hasta confirmar.")
    return redirect("product_detail", sku=product.sku)


@login_required
@role_required("Operador")
@require_POST
def product_release(request, sku):
    product = get_object_or_404(Product, sku=normalize_sku(sku))
    block, state, cmds = decisions.release_block(product, request.user)
    if not block:
        messages.info(request, "Este SKU no tenía bloqueo manual.")
    elif state.desired != "VISIBLE":
        messages.warning(request, f"Bloqueo liberado, pero la foto sigue oculta: {state.reason}.")
    else:
        messages.success(request, f"Bloqueo liberado. Órdenes de restauración creadas: {len(cmds)}.")
    return redirect("product_detail", sku=product.sku)


@login_required
@role_required("Supervisor")
def inventory_imports(request):
    if request.method == "POST" and request.FILES.get("excel"):
        f = request.FILES["excel"]
        try:
            snap, cmds = importer.import_inventory(f.file, f.name, actor=request.user)
            level = messages.SUCCESS if snap.status == InventorySnapshot.Status.VALID else messages.WARNING
            messages.add_message(request, level, f"{snap.get_status_display()}: {snap.row_count} filas, {len(cmds)} órdenes nuevas.")
        except importer.ExcelError as exc:
            messages.error(request, str(exc))
        return redirect("inventory_imports")
    return render(request, "core/imports.html", _ctx(request, snapshots=InventorySnapshot.objects.all()[:50]))


@login_required
@role_required("Supervisor")
@require_POST
def inventory_approve(request, pk):
    snap = get_object_or_404(InventorySnapshot, pk=pk)
    cmds = importer.approve_snapshot(snap, request.user)
    messages.success(request, f"Importación aprobada. Órdenes nuevas: {len(cmds)}.")
    return redirect("inventory_imports")


@login_required
def command_list(request):
    qs = Command.objects.select_related("product", "album_image__album", "album_image__drive_image", "requested_by")
    status = request.GET.get("status", "")
    if status:
        qs = qs.filter(status=status)
    sku = normalize_sku(request.GET.get("sku", ""))
    if sku:
        qs = qs.filter(product__sku__icontains=sku)
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    return render(
        request,
        "core/commands.html",
        _ctx(request, page=page, status=status, sku=sku, statuses=Command.Status.choices),
    )


@login_required
@role_required("Operador")
@require_POST
def command_confirm(request, pk):
    cmd = get_object_or_404(Command, pk=pk, status__in=Command.OPEN_STATUSES)
    worker.confirm_manually(cmd, request.user, request.POST.get("evidence", "")[:500])
    messages.success(request, "Orden confirmada.")
    return redirect(request.POST.get("next") or "command_list")


@login_required
@role_required("Supervisor")
@require_POST
def command_retry(request, pk):
    cmd = get_object_or_404(Command, pk=pk, status__in=[Command.Status.FAILED, Command.Status.NEEDS_HUMAN])
    cmd.status = Command.Status.PENDING
    cmd.save(update_fields=["status"])
    messages.success(request, "Orden puesta de nuevo en la cola.")
    return redirect("command_list")


@login_required
def album_list(request):
    if request.method == "POST":  # cargar el mapa álbum → SKU → archivo (CSV del «Mapa general»)
        if not has_role(request.user, "Supervisor"):
            raise PermissionDenied
        from core.management.commands.import_album_map import load_csv_text, summary

        f = request.FILES.get("mapa")
        if not f:
            messages.error(request, "Elige el archivo CSV del mapa.")
        else:
            try:
                stats = load_csv_text(f.read().decode("utf-8-sig"))
            except UnicodeDecodeError:
                messages.error(request, "El archivo no es un CSV en UTF-8. Descárgalo de Google Sheets como CSV.")
            else:
                AuditEvent.log(request.user, "MAPA_CARGADO", f.name, after={"filas": stats["filas"], "nuevas": stats["nuevas"]})
                messages.success(request, "Mapa cargado. " + summary(stats))
        return redirect("album_list")
    albums = Album.objects.annotate(
        n_images=Count("album_images"),
        n_visible=Count("album_images", filter=Q(album_images__observed_state="VISIBLE")),
        n_pending=Count("album_images__commands", filter=Q(album_images__commands__status__in=Command.OPEN_STATUSES)),
    )
    return render(request, "core/albums.html", _ctx(request, albums=albums))


@login_required
def agotados(request):
    """Pegar uno o varios códigos, elegir álbum (o todos) y agotar / restaurar. Lista de agotados."""
    from core.models import PhotoBlock
    from core.services import agotados as svc

    albums = Album.objects.all()
    if request.method == "POST":
        if not has_role(request.user, "Operador"):
            raise PermissionDenied
        album = albums.filter(pk=request.POST.get("album") or None).first()
        if "block" in request.POST:  # botón «Restaurar» de una fila
            pb = get_object_or_404(PhotoBlock, pk=request.POST["block"], active=True)
            res = svc.Resolution(found={pb.code: [pb.album_image]})
            action = "restaurar"
        else:
            codes = svc.parse_codes(request.POST.get("codes", ""))[:500]
            res = svc.resolve(codes, album)
            action = request.POST.get("action")
        n_photos = sum(len(v) for v in res.found.values())
        if action == "restaurar":
            cmds, kept = svc.restaurar(res, request.user)
            messages.success(request, f"Restaurados {len(res.found)} código(s), {n_photos} foto(s). Órdenes para volver a añadir: {len(cmds)}.")
            if kept:
                messages.warning(request, f"{len(kept)} foto(s) siguen fuera porque el SKU está bloqueado o sin stock.")
        else:
            previo = svc.previo_lista(res)  # antes de agotar: qué estaba ya agotado o quitado a mano
            cmds = svc.agotar(res, request.user, request.POST.get("reason", "")[:300])
            messages.success(request, f"Agotados {len(res.found)} código(s), {n_photos} foto(s). Órdenes nuevas para quitar del álbum: {len(cmds)}.")
            # el resultado se ve en el panel «Resultado de tu última lista», en vivo
            request.session["agotados_lista"] = {"codes": codes, "album": album.pk if album else None, "ts": time.time(), "previo": previo}
            if res.not_found:
                from core.services import aprender

                aprender.register_not_found(res.not_found, album, request.user, request.POST.get("reason", ""))
        if res.not_found and action == "restaurar":
            for text in svc.resumen_no_encontrados(res.not_found, album):
                messages.warning(request, text)
        return redirect("agotados")

    blocks = (
        PhotoBlock.objects.filter(active=True)
        .select_related("album_image__album", "album_image__drive_image", "created_by")
        .order_by("-created_at")
    )
    from core.executor.worker import summary_lines
    from core.models import AlbumImage, AuditEvent

    last_run = AuditEvent.objects.filter(event_type="ROBOT_RUN").order_by("-created_at").first()
    return render(
        request,
        "core/agotados.html",
        _ctx(
            request, albums=albums, blocks=blocks[:500], total=blocks.count(), has_map=AlbumImage.objects.exists(),
            last_run=last_run, last_run_lines=summary_lines(last_run), learn=_learn_summary(), lista=_lista_agotados(request),
        ),
    )


def _lista_agotados(request):
    """Estado en vivo de la última lista que esta persona agotó (None si no hay)."""
    from core.services import agotados as svc

    saved = request.session.get("agotados_lista")
    if not saved:
        return None
    album = Album.objects.filter(pk=saved.get("album")).first() if saved.get("album") else None
    desde = datetime.fromtimestamp(saved.get("ts", 0), tz=dt_timezone.utc)
    lista = svc.estado_lista(saved["codes"], album, saved.get("previo"), desde)
    if lista["pendientes_de_aprender"] and time.time() - saved.get("ts", 0) < 600:
        lista["activo"] = True  # el robot puede aprenderlos en los próximos minutos
    return lista


@login_required
def agotados_estado(request):
    """Solo el panel del resultado, para que la página lo refresque sola mientras el robot trabaja."""
    return render(request, "core/_agotados_estado.html", {"lista": _lista_agotados(request)})


def _learn_summary():
    from core.services import aprender

    return aprender.summary()


@login_required
def por_mapear(request):
    """Lo que el robot vio y no está en el mapa, códigos que esperan ser aprendidos y álbumes nuevos."""
    from core.models import DiscoveredAlbum, PendingCode, PhotoToMap
    from core.services import aprender

    if request.method == "POST":
        if not has_role(request.user, "Operador"):
            raise PermissionDenied
        action = request.POST.get("action")
        if action == "assign":
            ptm = get_object_or_404(PhotoToMap, pk=request.POST.get("pk"), status=PhotoToMap.Status.PENDING)
            sku = normalize_sku(request.POST.get("sku", ""))
            if not sku:
                messages.error(request, "Escribe el SKU.")
            else:
                aprender.assign(ptm, sku, request.user)
                messages.success(request, f"{ptm.filename} quedó en el mapa como {sku}.")
        elif action == "discard":
            ptm = get_object_or_404(PhotoToMap, pk=request.POST.get("pk"), status=PhotoToMap.Status.PENDING)
            ptm.status, ptm.resolved_by = PhotoToMap.Status.DISCARDED, request.user
            ptm.save()
            AuditEvent.log(request.user, "MAPA_DESCARTADO", f"{ptm.filename} @ {ptm.album}")
            messages.success(request, f"{ptm.filename} descartada (no se agrega al mapa).")
        elif action == "cancel_code":
            pc = get_object_or_404(PendingCode, pk=request.POST.get("pk"))
            pc.status = PendingCode.Status.CANCELED
            pc.save(update_fields=["status"])
            messages.success(request, f"{pc.code}: ya no se espera.")
        elif action in ("add_album", "ignore_album"):
            if not has_role(request.user, "Supervisor"):
                raise PermissionDenied
            da = get_object_or_404(DiscoveredAlbum, pk=request.POST.get("pk"), status=DiscoveredAlbum.Status.NEW)
            if action == "ignore_album":
                da.status = DiscoveredAlbum.Status.IGNORED
                da.save()
                messages.success(request, f"«{da.name}» ignorado.")
            elif Album.objects.filter(Q(name__iexact=da.name) | Q(share_url=da.share_url)).exists():
                da.status = DiscoveredAlbum.Status.ADDED
                da.save()
                messages.info(request, f"«{da.name}» ya estaba en el panel.")
            else:
                album = Album.objects.create(name=da.name, share_url=da.share_url, owner_account="ventas", authorized=True)
                da.status = DiscoveredAlbum.Status.ADDED
                da.save()
                AuditEvent.log(request.user, "ALBUM_REGISTERED", f"album{album.pk}", after={"share_url": da.share_url, "authorized": True})
                messages.success(
                    request,
                    f"«{da.name}» agregado y autorizado. El robot lo leerá en su próxima lectura y aprenderá sus fotos.",
                )
        return redirect(request.get_full_path())

    album_id = request.GET.get("album") or ""
    pending = PhotoToMap.objects.filter(status=PhotoToMap.Status.PENDING).select_related("album")
    if album_id:
        pending = pending.filter(album_id=album_id)
    return render(
        request,
        "core/por_mapear.html",
        _ctx(
            request,
            pending=pending[:500], pending_total=pending.count(),
            learned=PhotoToMap.objects.filter(status=PhotoToMap.Status.LEARNED).select_related("album").order_by("-first_seen_at")[:100],
            codes=PendingCode.objects.filter(
                status__in=[PendingCode.Status.WAITING, PendingCode.Status.NOT_FOUND, PendingCode.Status.LEARNED]
            ).select_related("album")[:300],
            discovered=DiscoveredAlbum.objects.filter(status=DiscoveredAlbum.Status.NEW),
            albums=Album.objects.filter(photos_to_map__status=PhotoToMap.Status.PENDING).distinct().order_by("name"),
            album_id=album_id, learn=_learn_summary(),
        ),
    )
