"""Retiro por lotes: abre cada álbum UNA vez, marca todas las fotos agotadas y las quita juntas.

No depende del buscador de Google Fotos (a veces deja de dar resultados para la cuenta).
En su lugar mantiene un índice por álbum: id de la foto dentro del álbum -> nombre de archivo,
leído del panel «Información» recorriendo el álbum con la flecha derecha (~1 s por foto) y
guardado en disco, así que solo la primera vez se recorre el álbum entero.

Pasos de remove_many():
1. Índice del álbum -> qué ids corresponden a los nombres de archivo pedidos.
2. Abre cada foto elegida y comprueba el nombre de archivo (el índice podría estar viejo).
3. Vuelve al álbum, marca las casillas de esas fotos por su id exacto y comprueba
   «N seleccionadas».
4. «Más opciones» -> «Eliminar del álbum» -> el diálogo debe decir «No se borrarán de tu
   biblioteca» -> «Quitar». Nunca «Mover a la papelera».
5. Vuelve a leer el álbum: los ids quitados ya no están y el álbum tiene N fotos menos.
"""
from __future__ import annotations

import json
import re
from urllib.parse import quote
from pathlib import Path

from core.executor.gphotos import (
    FILENAME_SELECTOR,
    SAFE_REMOVE_RE,
    GooglePhotosRobot,
    RobotError,
    check_menu_item,
    parse_filename,
)

BATCH_SIZE = 10
_SELECTED = re.compile(r"(\d+)\s+seleccionad[ao]s?", re.I)


def photo_id(href: str) -> str:
    """Id de la foto dentro del álbum, a partir de su enlace (…/photo/<id>?key=…)."""
    return href.split("/photo/", 1)[1].split("?", 1)[0] if "/photo/" in href else ""


def album_key(album_url: str) -> str:
    return album_url.strip()


def ids_for(index: dict[str, str], filename: str) -> list[str]:
    return [pid for pid, name in index.items() if name == filename]


class IndexCache:
    """Archivo JSON {album: {id_foto: nombre_archivo}} en la computadora del robot."""

    def __init__(self, path):
        self.path = Path(path)
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def get(self, album_url) -> dict[str, str]:
        return self.data.setdefault(album_key(album_url), {})

    def labels(self) -> dict[str, str]:
        """Nombre de archivo -> etiqueta de fecha («Foto - Cuadrada - 7 sept 2026, 12:25:04»).

        Se guarda al quitar la foto; sirve para encontrarla luego en el selector «Añadir fotos».
        """
        return self.data.setdefault("__etiquetas__", {})

    def save(self):
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=0), encoding="utf-8")


class BatchRobot:
    def __init__(self, robot: GooglePhotosRobot, cache: IndexCache):
        self.r = robot
        self.page = robot.page
        self.cache = cache

    # --- lectura del álbum ---
    def scan_album(self, album_url, max_scrolls=400) -> dict[str, tuple[str, str]]:
        """Todas las miniaturas del álbum, en orden: {id: (aria-label, href)}."""
        self.r._goto(album_url)
        self.page.wait_for_timeout(1500)
        seen: dict[str, tuple[str, str]] = {}
        still = 0
        for _ in range(max_scrolls):
            before = len(seen)
            for label, href in self.r._tiles():
                seen.setdefault(photo_id(href), (label, href))
            still = still + 1 if len(seen) == before else 0
            if still >= 4:
                break
            self.page.mouse.move(700, 500)
            self.page.mouse.wheel(0, 2500)
            self.page.wait_for_timeout(600)
        return seen

    def _current_filename(self) -> str:
        f = self.page.locator(FILENAME_SELECTOR).first
        f.wait_for(timeout=self.r.timeout)
        return parse_filename(f.get_attribute("aria-label") or "")

    def build_index(self, album_url, wanted: set[str]) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
        """Completa el índice hasta encontrar los nombres pedidos (o recorrer todo el álbum)."""
        tiles = self.scan_album(album_url)
        index = self.cache.get(album_url)
        for pid in [p for p in index if p not in tiles]:
            del index[pid]  # fotos que ya no están en el álbum
        missing = [pid for pid in tiles if pid not in index]
        # Se indexa el álbum COMPLETO (no solo hasta encontrar lo pedido): así se ven también
        # las fotos repetidas con el mismo nombre de archivo.
        rounds = 0
        while missing and rounds < 3:
            rounds += 1
            # Abrir la primera foto sin indexar y avanzar con la flecha derecha.
            self.r._goto(tiles[missing[0]][1])
            self.r._open_info()
            last, stalls = None, 0
            for _ in range(len(tiles) * 2 + 10):
                pid = photo_id(self.page.url)
                if pid == last:
                    stalls += 1
                    if stalls >= 4:
                        break  # última foto del álbum (o ya no avanza)
                    self.page.wait_for_timeout(700)
                else:
                    stalls = 0
                    if pid in tiles and pid not in index:
                        try:
                            index[pid] = self._current_filename()
                        except Exception:
                            # Algunas fotos (p. ej. añadidas por otra cuenta o videos) no muestran
                            # nombre de archivo: se marcan como desconocidas y se sigue con las demás.
                            index[pid] = ""
                    last = pid
                if all(p in index for p in tiles):
                    break
                self.page.keyboard.press("ArrowRight")
                self.page.wait_for_timeout(500)
            self.cache.save()
            missing = [pid for pid in tiles if pid not in index]
        return index, tiles

    # --- acción ---
    def _select(self, album_url, ids: list[str], max_scrolls=400):
        self.r._goto(album_url)
        self.page.wait_for_timeout(1500)
        pending = list(ids)
        still = 0
        seen: set[str] = set()
        for _ in range(max_scrolls):
            for pid in list(pending):
                box = self.page.locator(f'[jslog*="{pid}"]')
                if box.count() == 1:
                    cb = box.get_by_role("checkbox").first
                    if cb.get_attribute("aria-checked") != "true":
                        cb.scroll_into_view_if_needed()
                        cb.focus()
                        self.page.keyboard.press("Space")
                        self.page.wait_for_timeout(400)
                    if cb.get_attribute("aria-checked") != "true":
                        cb.click()  # la casilla está visible: un clic la marca igual que Espacio
                        self.page.wait_for_timeout(400)
                    if cb.get_attribute("aria-checked") == "true":
                        pending.remove(pid)
            if not pending:
                break
            # Google Fotos desplaza un panel propio y recicla miniaturas: se para cuando ya no
            # aparecen fotos nuevas (igual que scan_album).
            before = len(seen)
            seen.update(photo_id(h) for _, h in self.r._tiles())
            self.page.mouse.move(700, 500)
            self.page.mouse.wheel(0, 2000)
            self.page.wait_for_timeout(700)
            still = still + 1 if len(seen) == before else 0
            if still >= 4:
                break
        if pending:
            self.page.keyboard.press("Escape")
            raise RobotError("TILE_NOT_FOUND", f"No se pudieron marcar {len(pending)} foto(s) en el álbum.", retryable=True)
        m = None
        for _ in range(10):  # la barra «N seleccionadas» tarda un momento en aparecer
            m = _SELECTED.search(self.page.locator("body").inner_text())
            if m and int(m.group(1)) == len(ids):
                break
            self.page.wait_for_timeout(400)
        if not m or int(m.group(1)) != len(ids):
            self.page.keyboard.press("Escape")
            raise RobotError("SELECTION_MISMATCH", f"Se esperaban {len(ids)} seleccionadas; Google muestra {m.group(0) if m else 'otra cosa'}.")

    def _remove_selected(self):
        self.page.get_by_role("button", name="Más opciones").locator("visible=true").first.click()
        self.page.wait_for_timeout(800)
        items = [i for i in self.page.get_by_role("menuitem").locator("visible=true").all()
                 if (i.inner_text().strip().splitlines() or [""])[0].strip() == "Eliminar del álbum"]
        if len(items) != 1:
            self.page.keyboard.press("Escape")
            raise RobotError("UI_CHANGED", "No se encontró una única opción «Eliminar del álbum».")
        check_menu_item((items[0].inner_text().strip().splitlines() or [""])[0].strip())
        items[0].click()
        dialog = self.page.get_by_role("dialog").locator("visible=true").last
        dialog.wait_for(timeout=self.r.timeout)
        if not SAFE_REMOVE_RE.search(dialog.inner_text()):
            self.page.keyboard.press("Escape")
            raise RobotError("UNEXPECTED_DIALOG", "El diálogo no confirma que las fotos se conservan; se canceló.")
        dialog.get_by_role("button", name="Quitar", exact=True).click()
        self.page.wait_for_timeout(3000)

    def add_many(self, album_name, album_url, filenames, dry_run=True) -> dict:
        """Vuelve a poner fotos en el álbum con «Añadir fotos», buscándolas por su etiqueta de fecha.

        Devuelve {archivo: "VISIBLE" | RobotError}. Sin usar el buscador de Google Fotos.
        """
        out: dict = {}
        index, tiles = self.build_index(album_url, set())
        present = {index.get(p) for p in tiles}
        labels = self.cache.labels()
        todo: dict[str, list[str]] = {}
        for fn in filenames:
            if fn in present:
                out[fn] = "VISIBLE"
            elif not labels.get(fn):
                out[fn] = RobotError("NO_LABEL", f"No se sabe la fecha de {fn} para encontrarla; añadirla a mano.")
            else:
                todo[fn] = labels[fn] if isinstance(labels[fn], list) else [labels[fn]]
        if not todo:
            return out
        if dry_run:
            for fn in todo:
                out[fn] = RobotError("DRY_RUN", f"Simulación: {fn} no está en «{album_name}» y se añadiría (por lote).")
            return out

        # Camino rápido: buscador de «Añadir fotos» con el nombre entre comillas, una foto por vez.
        added = [fn for fn, lbs in list(todo.items()) if self._add_via_search(album_url, fn, lbs)]
        rest = {fn: lbs for fn, lbs in todo.items() if fn not in added}
        if rest:
            self._add_by_scrolling(album_url, rest, out)
            for fn in list(todo):
                if fn not in added and fn not in rest:
                    todo.pop(fn)
        if not todo:
            return out

        index, tiles = self.build_index(album_url, set(todo))
        present = {index.get(p) for p in tiles}
        for fn in todo:
            out[fn] = "VISIBLE" if fn in present else RobotError(
                "VERIFY_FAILED", f"Después de añadir, {fn} no aparece en «{album_name}» (revisar: pudo entrar otra foto con la misma fecha).", retryable=False)
        return out

    def _open_picker(self, album_url):
        self.r._goto(album_url)
        self.page.get_by_role("button", name="Añadir fotos").locator("visible=true").first.click()
        dialog = self.page.get_by_role("dialog").locator("visible=true").last
        dialog.wait_for(timeout=self.r.timeout)
        self.page.wait_for_timeout(2000)
        return dialog

    def _add_via_search(self, album_url, fn, labels) -> bool:
        """Busca "fn" en «Añadir fotos» y marca SOLO las casillas con su etiqueta de fecha exacta
        (cada una debe salir exactamente una vez). Si algo no cuadra, cancela sin añadir nada."""
        try:
            dialog = self._open_picker(album_url)
            box = dialog.get_by_role("combobox", name="Buscar en tus fotos y álbumes")
            if box.count() != 1:
                raise RobotError("UI_CHANGED", "No se encontró el buscador de «Añadir fotos».")
            box.click()
            box.fill(f'"{fn}"')
            self.page.keyboard.press("Enter")
            self.page.wait_for_timeout(5000)
            dialog = self.page.get_by_role("dialog").locator("visible=true").last
            for lb in labels:
                cbs = dialog.get_by_role("checkbox", name=lb, exact=True)
                if cbs.count() != 1:
                    raise RobotError("NOT_IN_PICKER", f"{fn}: la búsqueda no dio una única foto con su fecha.")
                cb = cbs.first
                if cb.get_attribute("aria-checked") != "true":
                    cb.click()
                    self.page.wait_for_timeout(400)
                if cb.get_attribute("aria-checked") != "true":
                    raise RobotError("NOT_IN_PICKER", f"{fn}: no se pudo marcar la foto.")
            dialog.get_by_role("button", name="Hecho", exact=True).click()
            self.page.wait_for_timeout(3000)
            return True
        except Exception:
            for _ in range(2):
                self.page.keyboard.press("Escape")
                self.page.wait_for_timeout(500)
            return False

    def _add_by_scrolling(self, album_url, todo, out):
        """Respaldo: bajar por la biblioteca en «Añadir fotos» hasta encontrar cada fecha."""
        dialog = self._open_picker(album_url)
        pending = {(fn, lb): fn for fn, lbs in todo.items() for lb in lbs}
        box = dialog.bounding_box() or {"x": 300, "y": 300, "width": 600, "height": 400}
        still, last_seen = 0, None
        for _ in range(400):
            for key in list(pending):
                if key not in pending:
                    continue
                fn, label = key
                cbs = dialog.get_by_role("checkbox", name=label, exact=True)
                n = cbs.count()
                if n > 1:
                    out[fn] = RobotError("AMBIGUOUS_LABEL", f"Hay {n} fotos con la fecha de {fn}; añadirla a mano.")
                    for k in [k for k in pending if k[0] == fn]:
                        del pending[k]
                    todo.pop(fn, None)
                elif n == 1:
                    cb = cbs.first
                    if cb.get_attribute("aria-checked") != "true":
                        cb.focus()
                        self.page.keyboard.press("Space")
                        self.page.wait_for_timeout(300)
                    if cb.get_attribute("aria-checked") == "true":
                        del pending[key]
            if not pending:
                break
            labels_now = [c.get_attribute("aria-label") for c in dialog.get_by_role("checkbox").all()[-3:]]
            still = still + 1 if labels_now == last_seen else 0
            if still >= 4:
                break
            last_seen = labels_now
            self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            self.page.mouse.wheel(0, 2000)
            self.page.wait_for_timeout(700)
        for fn in {k[0] for k in pending}:
            out[fn] = RobotError("NOT_IN_PICKER", f"No se encontró {fn} en «Añadir fotos».", retryable=True)
            todo.pop(fn, None)
        if not todo:
            self.page.keyboard.press("Escape")
            return
        dialog.get_by_role("button", name="Hecho", exact=True).click()
        self.page.wait_for_timeout(3000)

    # --- camino rápido: buscador con comillas ---
    def quick_find(self, album_name, filenames) -> dict[str, list[str]]:
        """Busca cada nombre ENTRE COMILLAS (coincidencia exacta de texto) y devuelve
        {archivo: [etiquetas de fecha]} de los resultados cuyo nombre de archivo es exactamente ese
        y que están en el álbum. Si el buscador no responde, el archivo no sale (se usará el índice)."""
        found: dict[str, list[str]] = {}
        for fn in filenames:
            try:
                self.page.goto("https://photos.google.com/search/" + quote(f'"{fn}"'), wait_until="domcontentloaded")
                self.page.wait_for_timeout(5000)
                results = self.r._tiles()[:12]
                labels = []
                for label, href in results:
                    self.r._goto(href)
                    name, albums = self.r._open_info()
                    # La lista de álbumes del panel a veces sale vacía en la búsqueda: se acepta
                    # cualquier copia con el nombre exacto y luego se cruza su fecha con el álbum.
                    if name == fn and label not in labels:
                        labels.append(label)
                if labels:
                    found[fn] = labels
            except Exception:
                continue
        return found

    def _locate(self, album_name, album_url, filenames):
        """Índice y miniaturas del álbum: primero el buscador (rápido); si algo no cuadra,
        la lectura completa del álbum (lenta la primera vez, siempre exacta)."""
        index = self.cache.get(album_url)
        need = [fn for fn in filenames if not ids_for(index, fn)]
        quick = self.quick_find(album_name, need) if need else {}
        tiles = self.scan_album(album_url)
        for pid in [p for p in index if p not in tiles]:
            del index[pid]
        missing = [fn for fn in filenames if not ids_for(index, fn)]
        for fn, labels in quick.items():
            hits = []
            for lb in labels:
                match = [p for p, (l, _) in tiles.items() if l == lb]
                if len(match) > 1:
                    hits = None  # dos fotos del álbum con la misma fecha: no adivinar
                    break
                hits += match
            if hits:
                for p in hits:
                    index.setdefault(p, fn)
                if fn in missing:
                    missing.remove(fn)
        self.cache.save()
        if not missing:
            return index, tiles
        # Solo para lo que no se encontró: leer las fotos del álbum que aún no se conocen
        # (las nuevas); las ya leídas no se vuelven a abrir.
        return self.build_index(album_url, set(missing))

    def _remove_in_batches(self, album_url, all_ids) -> set[str]:
        """Marca y quita por tandas. Si una tanda falla al marcar, la repite foto por foto:
        una miniatura que Google no deja marcar no frena a las demás. Devuelve las que no se pudieron."""
        failed: set[str] = set()
        for i in range(0, len(all_ids), BATCH_SIZE):  # tandas: Google se traba con muchas a la vez
            chunk = all_ids[i:i + BATCH_SIZE]
            try:
                self._select(album_url, chunk)
                self._remove_selected()
                continue
            except RobotError as e:
                if e.code not in ("TILE_NOT_FOUND", "SELECTION_MISMATCH"):
                    raise
                if len(chunk) == 1:
                    failed.update(chunk)
                    continue
            for pid in chunk:
                try:
                    self._select(album_url, [pid])
                    self._remove_selected()
                except RobotError as e:
                    if e.code not in ("TILE_NOT_FOUND", "SELECTION_MISMATCH"):
                        raise
                    failed.add(pid)
        return failed

    def remove_many(self, album_name, album_url, filenames, dry_run=True) -> dict:
        """Devuelve {archivo: "HIDDEN" | RobotError}. Un solo «Eliminar del álbum» por álbum."""
        out: dict = {}
        index, tiles = self._locate(album_name, album_url, filenames)
        # Un código agotado puede tener VARIAS fotos con el mismo nombre en el álbum: se quitan todas.
        targets: dict[str, list[str]] = {}
        unindexed = [p for p in tiles if p not in index]
        for fn in filenames:
            ids = [p for p in ids_for(index, fn) if p in tiles]
            if ids:
                targets[fn] = ids
            elif unindexed:
                out[fn] = RobotError("INDEX_INCOMPLETE", f"Quedan {len(unindexed)} fotos de «{album_name}» sin leer; se reintentará.", retryable=True)
            else:
                out[fn] = "HIDDEN"  # no está en el álbum: nada que hacer
        if not targets:
            return out
        if dry_run:
            for fn, ids in targets.items():
                extra = f" ({len(ids)} fotos con ese nombre)" if len(ids) > 1 else ""
                out[fn] = RobotError("DRY_RUN", f"Simulación: {fn} está en «{album_name}»{extra} y se quitaría (por lote).")
            return out

        # Comprobar cada foto por su nombre de archivo antes de marcarla.
        for fn, ids in list(targets.items()):
            for pid in ids:
                self.r._goto(tiles[pid][1])
                name, _ = self.r._open_info()
                if name != fn:
                    index.pop(pid, None)
                    out[fn] = RobotError("INDEX_STALE", f"La foto indexada como {fn} ahora es {name}; se reintentará.", retryable=True)
                    del targets[fn]
                    break
        self.cache.save()
        if not targets:
            return out

        labels = self.cache.labels()
        for fn, ids in targets.items():
            labels[fn] = tiles[ids[0]][0] if len(ids) == 1 else [tiles[p][0] for p in ids]
        self.cache.save()
        all_ids = [p for ids in targets.values() for p in ids]
        failed = self._remove_in_batches(album_url, all_ids)

        after = self.scan_album(album_url)
        expected = len(tiles) - len(all_ids) + len(failed)
        for fn, ids in targets.items():
            left = [p for p in ids if p in after]
            if left and all(p in failed for p in left):
                out[fn] = RobotError("TILE_NOT_FOUND", f"{fn}: no se pudo marcar en «{album_name}»; se reintentará.", retryable=True)
            elif left:
                out[fn] = RobotError("VERIFY_FAILED", f"{fn}: {len(left)} de {len(ids)} foto(s) siguen en «{album_name}» después de quitarlas.", retryable=True)
            else:
                out[fn] = "HIDDEN"
            for p in ids:
                if p not in after:
                    index.pop(p, None)
        self.cache.save()
        if len(after) != expected and all(v == "HIDDEN" for v in out.values()):
            # No es un error de la foto, pero se deja constancia: alguien más cambió el álbum a la vez.
            out["__aviso__"] = f"El álbum tenía {len(tiles)} y ahora {len(after)} (se esperaban {expected})."
        return out
