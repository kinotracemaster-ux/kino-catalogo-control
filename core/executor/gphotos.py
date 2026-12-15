"""Robot de Google Fotos web (Playwright), verificado en el álbum de prueba el 14-dic-2026.

La foto se identifica SIEMPRE por su nombre de archivo exacto, que Google Fotos
muestra en el panel «Información» de cada foto («Nombre del archivo: C9102L-1.png»).
Ese mismo panel lista los álbumes donde está la foto, lo que sirve para saber si
hace falta actuar y para verificar el resultado sin recorrer todo el álbum.

Pasos (interfaz en español de la cuenta de ventas):
- Buscar: photos.google.com/search/<nombre sin extensión> encuentra la foto por nombre.
- Retirar: abrir el álbum (enlace compartido), localizar la miniatura con la misma
  fecha y hora, abrirla, comprobar el nombre de archivo, «Más opciones» →
  «Eliminar del álbum» → el diálogo debe decir «No se borrarán de tu biblioteca» → «Quitar».
- Restaurar: abrir la foto desde la búsqueda → «Más opciones» → «Añadir a un álbum» → álbum.
- Verificar: volver a abrir la foto desde la búsqueda y mirar la lista de álbumes.

Prohibido: «Mover a la papelera», el botón de papelera, eliminar álbumes, tocar el uso
compartido. `_click_menu` rechaza cualquier opción que no esté en la lista permitida.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import quote, urljoin

SEARCH_URL = "https://photos.google.com/search/{}"
LOGIN_HOSTS = ("accounts.google.com",)
ALLOWED_MENU_ITEMS = ("Eliminar del álbum", "Añadir a un álbum")
# Google usa singular o plural según cuántas fotos («No se borrará(n) de tu biblioteca»).
SAFE_REMOVE_RE = re.compile(r"No se borrar[áa]n? de tu biblioteca")
TILE_SELECTOR = 'a[href*="/photo/"][aria-label]'
FILENAME_SELECTOR = '[aria-label^="Nombre del archivo:"]:visible'
_COUNT_LINE = re.compile(r"^\d[\d.]*\s+elementos?\b", re.I)


class RobotError(Exception):
    def __init__(self, code, detail, retryable=False):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.retryable = retryable


@dataclass
class PhotoInfo:
    href: str  # URL absoluta de la foto en la búsqueda
    tile_label: str  # aria-label de la miniatura, p. ej. "Foto - Cuadrada - 7 sept 2026, 12:25:04"
    filename: str
    albums: list[str]


# ---------- funciones puras (con pruebas) ----------

def search_term(filename: str) -> str:
    """Lo que se escribe en el buscador: el nombre sin extensión."""
    return PurePosixPath(filename.strip()).stem or filename.strip()


def parse_filename(aria_label: str) -> str:
    return aria_label.split(":", 1)[1].strip() if ":" in aria_label else ""


def parse_albums(panel_text: str) -> list[str]:
    """Del texto del panel «Información», devuelve los nombres de los álbumes listados."""
    lines = [l.strip() for l in panel_text.splitlines() if l.strip()]
    try:
        start = lines.index("Álbumes") + 1
    except ValueError:
        return []
    names = []
    for line in lines[start:]:
        if line == "Detalles":
            break
        if not _COUNT_LINE.match(line):
            names.append(line)
    return names


def pick_exact(infos: list[PhotoInfo], filename: str) -> list[PhotoInfo]:
    return [i for i in infos if i.filename == filename]


def check_menu_item(text: str) -> None:
    """Solo se permiten las dos opciones exactas; «Mover a la papelera» nunca."""
    if text not in ALLOWED_MENU_ITEMS:
        raise RobotError("FORBIDDEN_ACTION", f"Opción no permitida: {text}")


# ---------- robot ----------

class GooglePhotosRobot:
    def __init__(self, page, timeout_ms=20_000):
        self.page = page
        self.timeout = timeout_ms

    # --- utilidades de página ---
    def _goto(self, url):
        self.page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        if any(h in self.page.url for h in LOGIN_HOSTS):
            raise RobotError("LOGIN_REQUIRED", "Google pide iniciar sesión. Ejecuta photos_login.")
        self.page.wait_for_timeout(1500)

    def _tiles(self):
        out = []
        for a in self.page.locator(TILE_SELECTOR).all():
            label = a.get_attribute("aria-label")
            # a.href ya viene resuelto por el navegador (respeta <base>); los href son relativos ("./search/...").
            href = a.evaluate("e => e.href") or urljoin(self.page.url, a.get_attribute("href") or "")
            if label and href and (label.startswith("Foto") or label.startswith("Vídeo")):
                out.append((label, href))
        return out

    def _open_info(self) -> tuple[str, list[str]]:
        """Con una foto abierta, abre «Información» y devuelve (nombre de archivo, álbumes)."""
        fname = self.page.locator(FILENAME_SELECTOR)
        info_btn = self.page.get_by_role("button", name=re.compile(r"^(Abrir )?informaci[oó]n", re.I)).locator("visible=true")
        # El panel recuerda si estaba abierto: esperar a que cargue antes de pulsar (pulsar lo cerraría).
        for _ in range(3):
            try:
                fname.first.wait_for(timeout=4000)
                break
            except Exception:
                info_btn.first.click()
        fname.first.wait_for(timeout=self.timeout)
        filename = parse_filename(fname.first.get_attribute("aria-label") or "")
        panel_text = fname.first.locator("xpath=ancestor::*[.//*[normalize-space()='Álbumes']][1]").inner_text()
        return filename, parse_albums(panel_text)

    def _click_menu(self, text):
        check_menu_item(text)
        self.page.get_by_role("button", name="Más opciones").locator("visible=true").last.click()
        # El nombre accesible puede incluir el atajo («Eliminar del álbum - #»): comparar la 1.ª línea exacta.
        items = [m for m in self.page.get_by_role("menuitem").locator("visible=true").all()
                 if (m.inner_text().strip().splitlines() or [""])[0].strip() == text]
        if len(items) != 1:
            self.page.keyboard.press("Escape")
            raise RobotError("UI_CHANGED", f"No se encontró una única opción «{text}» en el menú.")
        check_menu_item((items[0].inner_text().strip().splitlines() or [""])[0].strip())
        items[0].click()

    # --- búsqueda por nombre de archivo ---
    def find_in_library(self, filename) -> list[PhotoInfo]:
        """Fotos de la biblioteca cuyo nombre de archivo es EXACTAMENTE `filename`."""
        self._goto(SEARCH_URL.format(quote(search_term(filename))))
        tiles = self._tiles()
        infos = []
        for label, href in tiles:
            self._goto(href)
            name, albums = self._open_info()
            infos.append(PhotoInfo(href, label, name, albums))
        return pick_exact(infos, filename)

    def _one(self, filename) -> PhotoInfo:
        matches = self.find_in_library(filename)
        if not matches:
            raise RobotError("PHOTO_NOT_FOUND", f"No hay ninguna foto llamada {filename} en la biblioteca.")
        if len(matches) > 1:
            raise RobotError("AMBIGUOUS_FILENAME", f"Hay {len(matches)} fotos llamadas {filename}; revisar a mano.")
        return matches[0]

    # --- acciones ---
    def remove(self, filename, album_name, album_url, dry_run=True) -> str:
        info = self._one(filename)
        if album_name not in info.albums:
            return "HIDDEN"  # ya no está en el álbum: nada que hacer
        if dry_run:
            raise RobotError("DRY_RUN", f"Simulación: {filename} está en «{album_name}» y se quitaría.")

        self._goto(album_url)
        candidate = self._find_tile_in_album(info.tile_label)
        removed = False
        for href in candidate:
            self._goto(href)
            name, _ = self._open_info()
            if name != filename:
                continue
            self._click_menu("Eliminar del álbum")
            dialog = self.page.get_by_role("dialog").locator("visible=true").last
            dialog.wait_for(timeout=self.timeout)
            if not SAFE_REMOVE_RE.search(dialog.inner_text()):
                self.page.keyboard.press("Escape")
                raise RobotError("UNEXPECTED_DIALOG", "El diálogo no confirma que la foto se conserva; se canceló.")
            dialog.get_by_role("button", name="Quitar", exact=True).click()
            self.page.wait_for_timeout(2500)
            removed = True
            break
        if not removed:
            raise RobotError("TILE_NOT_FOUND", f"No se encontró {filename} dentro de «{album_name}».", retryable=True)
        return self._verify(filename, album_name, expect_in_album=False)

    def add(self, filename, album_name, dry_run=True) -> str:
        info = self._one(filename)
        if album_name in info.albums:
            return "VISIBLE"
        if dry_run:
            raise RobotError("DRY_RUN", f"Simulación: {filename} no está en «{album_name}» y se añadiría.")
        self._goto(info.href)
        self._click_menu("Añadir a un álbum")
        dialog = self.page.get_by_role("dialog").locator("visible=true").last
        dialog.wait_for(timeout=self.timeout)
        dialog.get_by_role("textbox").first.fill(album_name)
        self.page.wait_for_timeout(1500)
        # Cada álbum es un <li role="option" aria-label="NOMBRE · 8 elementos · Compartido">: nombre exacto.
        options = [o for o in dialog.get_by_role("option").all()
                   if (o.get_attribute("aria-label") or "").split("·")[0].strip() == album_name]
        if len(options) != 1:
            self.page.keyboard.press("Escape")
            raise RobotError("ALBUM_NOT_FOUND", f"No se encontró un único álbum «{album_name}» en la lista.")
        options[0].click()
        self.page.wait_for_timeout(2500)
        return self._verify(filename, album_name, expect_in_album=True)

    def _find_tile_in_album(self, tile_label, max_scrolls=80) -> list[str]:
        """Recorre el álbum (carga perezosa) hasta encontrar miniaturas con la misma fecha y hora."""
        last, still = None, 0
        for _ in range(max_scrolls):
            tiles = self._tiles()
            hits = [href for label, href in tiles if label == tile_label]
            if hits:
                return hits
            marker = tiles[-1][1] if tiles else None
            still = still + 1 if marker == last else 0
            if still >= 3:
                break  # llegó al final del álbum
            last = marker
            self.page.mouse.wheel(0, 2500)
            self.page.wait_for_timeout(700)
        return []

    def _verify(self, filename, album_name, expect_in_album) -> str:
        info = self._one(filename)
        if (album_name in info.albums) != expect_in_album:
            raise RobotError("VERIFY_FAILED", "Después de la acción, el álbum no muestra el cambio esperado.", retryable=True)
        return "VISIBLE" if expect_in_album else "HIDDEN"

    def check_album_link(self, album_url) -> None:
        """El enlace compartido sigue abriendo el álbum (nunca se modifica)."""
        self._goto(album_url)
        if "/share/" not in self.page.url and "/album/" not in self.page.url:
            raise RobotError("ALBUM_LINK_BROKEN", f"El enlace del álbum no abrió el álbum: {self.page.url}")
