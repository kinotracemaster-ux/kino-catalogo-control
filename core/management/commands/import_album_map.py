"""Carga el mapa álbum → SKU → archivo (exportado del Google Sheet «Mapa general» como CSV).

Columnas: Álbum, SKU, N° foto, Archivo, Observación. Cada fila crea (si no existe):
- el producto (SKU),
- la imagen (por nombre de archivo) y su vínculo con el SKU,
- la foto-en-álbum, con el nombre de archivo como localizador para el robot.

Un álbum que aún no está registrado se crea sin enlace y sin autorizar: ya se puede
marcar agotado, pero el robot no lo toca hasta poner su enlace y autorizarlo en Administración.
Las filas sin SKU o «SIN SKU CLARO» se cargan sin producto: se agotan escribiendo el nombre
de archivo exacto con extensión (p. ej. «3.jpg»).
No borra nada: volver a cargarlo solo agrega lo nuevo.
"""
import csv
import io

from django.core.management.base import BaseCommand
from django.db import transaction

from core.models import Album, AlbumImage, DriveImage, Product, ProductImage, normalize_sku


def _col(row, prefix):
    """Valor de la primera columna cuyo encabezado empieza por «prefix» («Archivo (carpeta local = álbum)»)."""
    for k, v in row.items():
        if k and k.strip().upper().startswith(prefix.upper()):
            return (v or "").strip()
    return ""


def load_rows(rows):
    """Carga en bloque (pocas consultas): el mapa completo trae miles de filas."""
    albums = {a.name.strip().upper(): a for a in Album.objects.all()}
    stats = {"filas": 0, "nuevas": 0, "sin_sku": 0, "albumes_creados": set()}
    entries = []  # (álbum, sku, archivo)
    loose = []  # (álbum, archivo) sin SKU
    for row in rows:
        stats["filas"] += 1
        album_name = _col(row, "Álbum") or _col(row, "Album")
        sku = normalize_sku(_col(row, "SKU"))
        filename = _col(row, "Archivo")
        if album_name and filename and (not sku or sku == "SIN SKU CLARO"):
            stats["sin_sku"] += 1
            loose.append((album_name, filename))
            continue
        if not album_name or not sku or not filename:
            stats["sin_sku"] += 1
            continue
        entries.append((album_name, sku, filename))

    with transaction.atomic():
        for album_name in [a for a, _, _ in entries] + [a for a, _ in loose]:
            if album_name.upper() not in albums:
                albums[album_name.upper()] = Album.objects.create(name=album_name, owner_account="ventas", authorized=False)
                stats["albumes_creados"].add(album_name)

        skus = {sku for _, sku, _ in entries}
        Product.objects.bulk_create([Product(sku=s) for s in skus], ignore_conflicts=True)
        products = dict(Product.objects.filter(sku__in=skus).values_list("sku", "pk"))

        files = {f for _, _, f in entries} | {f for _, f in loose}
        images = {}
        for pk, fn in DriveImage.objects.filter(filename__in=files).order_by("pk").values_list("pk", "filename"):
            images.setdefault(fn, pk)
        DriveImage.objects.bulk_create(
            [DriveImage(drive_file_id=f"gfotos:{f}", filename=f, folder_path="mapa de álbumes") for f in files - images.keys()],
            ignore_conflicts=True,
        )
        for pk, fn in DriveImage.objects.filter(filename__in=files - images.keys()).values_list("pk", "filename"):
            images.setdefault(fn, pk)

        ProductImage.objects.bulk_create(
            [ProductImage(product_id=products[s], drive_image_id=images[f], verified=True) for _, s, f in entries],
            ignore_conflicts=True,
        )
        album_ids = {albums[a.upper()].pk for a, _, _ in entries} | {albums[a.upper()].pk for a, _ in loose}
        existing = set(
            AlbumImage.objects.filter(album_id__in=album_ids, drive_image_id__in=images.values()).values_list(
                "album_id", "drive_image_id"
            )
        )
        new = {}
        for a, f in [(a, f) for a, _, f in entries] + loose:
            key = (albums[a.upper()].pk, images[f])
            if key not in existing and key not in new:
                new[key] = AlbumImage(
                    album_id=key[0], drive_image_id=key[1],
                    photos_item_locator=f, mapping_verified=True, observed_state="VISIBLE",
                )
        AlbumImage.objects.bulk_create(new.values(), ignore_conflicts=True)
        stats["nuevas"] = len(new)
    return stats


def load_csv_text(text):
    return load_rows(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


def summary(stats):
    msg = (
        f"Filas: {stats['filas']} · fotos-en-álbum nuevas: {stats['nuevas']} · "
        f"sin SKU: {stats['sin_sku']} (se agotan escribiendo el nombre de archivo con extensión)"
    )
    if stats["albumes_creados"]:
        msg += ". Álbumes nuevos sin enlace (el robot no los toca hasta poner el enlace): " + ", ".join(
            sorted(stats["albumes_creados"])
        )
    return msg


class Command(BaseCommand):
    help = "Importa el mapa álbum→SKU→archivo desde un CSV"

    def add_arguments(self, parser):
        parser.add_argument("csv_path")

    def handle(self, csv_path, **opts):
        with open(csv_path, encoding="utf-8-sig") as f:
            self.stdout.write(summary(load_csv_text(f.read())))
