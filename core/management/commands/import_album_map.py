"""Carga el mapa álbum → SKU → archivo (exportado del Google Sheet «Mapa general» como CSV).

Columnas: Álbum, SKU, N° foto, Archivo, Observación. Cada fila crea (si no existe):
- el producto (SKU),
- la imagen (por nombre de archivo) y su vínculo con el SKU,
- la foto-en-álbum, con el nombre de archivo como localizador para el robot.

Un álbum que aún no está registrado se crea sin enlace y sin autorizar: ya se puede
marcar agotado, pero el robot no lo toca hasta poner su enlace y autorizarlo en Administración.
Las filas sin SKU o «SIN SKU CLARO» se informan y se omiten.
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
    albums = {a.name.strip().upper(): a for a in Album.objects.all()}
    stats = {"filas": 0, "nuevas": 0, "sin_sku": 0, "albumes_creados": set()}
    with transaction.atomic():
        for row in rows:
            stats["filas"] += 1
            album_name = _col(row, "Álbum") or _col(row, "Album")
            sku = _col(row, "SKU")
            filename = _col(row, "Archivo")
            if not album_name or not sku or not filename or sku.upper() == "SIN SKU CLARO":
                stats["sin_sku"] += 1
                continue
            album = albums.get(album_name.upper())
            if not album:
                album = Album.objects.create(name=album_name, owner_account="ventas", authorized=False)
                albums[album_name.upper()] = album
                stats["albumes_creados"].add(album_name)
            product, _ = Product.objects.get_or_create(sku=normalize_sku(sku))
            image = DriveImage.objects.filter(filename=filename).first() or DriveImage.objects.create(
                drive_file_id=f"gfotos:{filename}", filename=filename, folder_path="mapa de álbumes"
            )
            ProductImage.objects.get_or_create(product=product, drive_image=image, defaults={"verified": True})
            _, created = AlbumImage.objects.get_or_create(
                album=album,
                drive_image=image,
                defaults={"photos_item_locator": filename, "mapping_verified": True, "observed_state": "VISIBLE"},
            )
            stats["nuevas"] += int(created)
    return stats


def load_csv_text(text):
    return load_rows(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


def summary(stats):
    msg = f"Filas: {stats['filas']} · fotos-en-álbum nuevas: {stats['nuevas']} · sin SKU: {stats['sin_sku']}"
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
