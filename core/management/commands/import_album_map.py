"""Carga el mapa álbum → SKU → archivo (exportado del Google Sheet «Mapa general» como CSV).

Columnas: Álbum, SKU, N° foto, Archivo, Observación. Cada fila crea (si no existe):
- el producto (SKU),
- la imagen (por nombre de archivo) y su vínculo con el SKU,
- la foto-en-álbum, con el nombre de archivo como localizador para el robot.

Los álbumes deben estar ya registrados (Administración → Álbumes, con su enlace
compartido). Las filas de álbumes no registrados o «SIN SKU CLARO» se informan y se omiten.
No borra nada: volver a cargarlo solo agrega lo nuevo.
"""
import csv

from django.core.management.base import BaseCommand
from django.db import transaction

from core.models import Album, AlbumImage, DriveImage, Product, ProductImage, normalize_sku


def load_rows(rows):
    albums = {a.name.strip().upper(): a for a in Album.objects.all()}
    stats = {"filas": 0, "nuevas": 0, "sin_sku": 0, "album_no_registrado": set()}
    with transaction.atomic():
        for row in rows:
            stats["filas"] += 1
            album_name = (row.get("Álbum") or "").strip()
            sku = (row.get("SKU") or "").strip()
            filename = (row.get("Archivo") or "").strip()
            if not sku or not filename:
                stats["sin_sku"] += 1
                continue
            album = albums.get(album_name.upper())
            if not album:
                stats["album_no_registrado"].add(album_name)
                continue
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


class Command(BaseCommand):
    help = "Importa el mapa álbum→SKU→archivo desde un CSV"

    def add_arguments(self, parser):
        parser.add_argument("csv_path")

    def handle(self, csv_path, **opts):
        with open(csv_path, newline="", encoding="utf-8-sig") as f:
            stats = load_rows(csv.DictReader(f))
        self.stdout.write(
            f"Filas: {stats['filas']} · fotos-en-álbum nuevas: {stats['nuevas']} · sin SKU: {stats['sin_sku']}"
        )
        if stats["album_no_registrado"]:
            self.stdout.write("Álbumes sin registrar (omitidos): " + ", ".join(sorted(stats["album_no_registrado"])))
