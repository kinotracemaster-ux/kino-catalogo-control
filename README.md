# KINO CATÁLOGO CONTROL

Panel privado para **retirar o restaurar fotos de productos por referencia (SKU)** en los álbumes
**actuales** de Google Fotos de Kino, sincronizado con el Excel del programa de inventario.
Las fotos maestras viven en Google Drive (cuenta de **ventas**).

> Regla de oro: nunca se cambian los enlaces de los álbumes, nunca se desactiva el uso compartido,
> nunca se borra nada de Drive ni de Google Fotos.

## Qué hay hoy

| Parte | Estado |
|---|---|
| Base de datos (SKU, fotos, álbumes, bloqueos, órdenes, auditoría) | Listo |
| Importador de Excel con mapeo de columnas y validaciones de seguridad | Listo |
| Motor de decisiones (bloqueo manual > inventario) y cola sin duplicados | Listo |
| Panel: inicio, buscar SKU, Retirar / Liberar, órdenes, álbumes, subir Excel | Listo |
| Modo asistido (el equipo hace el cambio a mano y lo confirma) | Listo |
| Conector de Google Drive (lectura de fotos y Excel) | Listo, falta la cuenta de servicio |
| Robot de Google Fotos (Playwright): quita/añade por nombre de archivo exacto | Listo; arranca en simulación |
| Entrada `/api/agotados/` para la app de inventario | Listo |

## Arrancar en local

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py setup_roles
python manage.py createsuperuser
python manage.py runserver
```

Abre http://127.0.0.1:8000, entra y en **Administración** configura:
1. **Mapeos de Excel**: hoja y nombres de columnas (SKU, saldo, bodega).
2. **Álbumes**: nombre, enlace compartido original y cuenta propietaria.
3. **Usuarios**: asígnales un grupo (Operador, Supervisor, Administrador, Auditor).

Pruebas: `python manage.py test core`

## Conectar Google Drive (cuenta de ventas)

La organización bloquea las claves de cuentas de servicio, así que el sistema entra a Drive
**con la propia cuenta de ventas, en modo solo lectura**:

1. En https://console.cloud.google.com (proyecto `gold-virtue-498220-r0`) ve a
   *APIs y servicios → Pantalla de consentimiento de OAuth*: tipo **Interno**, nombre `Kino Catálogo`.
2. *APIs y servicios → Credenciales → Crear credenciales → ID de cliente de OAuth* →
   tipo **App de escritorio** → descarga el JSON (`client_secret_....json`).
3. En la computadora, con el proyecto instalado:
   ```bash
   python manage.py drive_login --client-secrets client_secret_XXXX.json
   ```
   Se abre el navegador: entra con la cuenta de ventas y acepta. Se crea `drive-token.json`.
4. En el servidor, pon el contenido de `drive-token.json` en `GOOGLE_OAUTH_TOKEN_JSON`, y los IDs
   de las carpetas (lo que va después de `/folders/` en la URL) en `DRIVE_PHOTOS_FOLDER_ID` y
   `DRIVE_INVENTORY_FOLDER_ID`. **Ninguno de estos archivos se sube a GitHub.**
5. Prueba:
   ```bash
   python manage.py sync_drive_images      # registra fotos y propone SKU por nombre de archivo
   python manage.py import_inventory --drive
   ```

Alternativa: si un superadministrador quita la política `iam.disableServiceAccountKeyCreation`,
también funciona una cuenta de servicio (`GOOGLE_SERVICE_ACCOUNT_JSON`) con las carpetas compartidas como Lector.

## Google Fotos

Desde marzo de 2025 la API oficial no permite manejar álbumes creados a mano, así que los álbumes
actuales solo se pueden operar desde la interfaz web. Por eso:

- **Por defecto (`KINO_PHOTOS_EXECUTOR=assisted`)** el sistema calcula qué foto quitar o poner en
  qué álbum, y el equipo lo hace a mano y pulsa **Hecho** en *Órdenes*.
- **Piloto del robot**: en la computadora de la oficina, `pip install playwright && playwright install chromium`,
  luego `python manage.py photos_login` (inicias sesión con el correo de ventas una vez) y
  `KINO_PHOTOS_EXECUTOR=playwright KINO_PHOTOS_DRY_RUN=1 python manage.py run_worker --once`.
  En simulación abre el álbum y verifica la sesión, sin hacer clics. Las acciones reales se
  programan después de observar la interfaz en **un álbum de prueba**.

## Despliegue (Railway)

El `Procfile` define `web` (panel) y `worker` (cola + revisión de Drive cada 15 min).
Agrega una base PostgreSQL y las variables de `.env.example`. El robot de Google Fotos
**no** corre en Railway: necesita un navegador con la sesión de ventas, en una computadora de Kino.

## Especificación

Ver `docs/ESPECIFICACION.md`.

## Robot de Google Fotos (agotado → quitar del álbum)

El robot identifica cada foto por su **nombre de archivo exacto** (panel «Información» de Google Fotos)
y comprueba en ese panel en qué álbumes está antes y después de actuar. Solo usa
«Eliminar del álbum» (la foto queda en la biblioteca) y «Añadir a un álbum». Nunca la papelera.

1. Registra los álbumes en Administración (nombre exacto, enlace compartido, *autorizado*).
2. Exporta la pestaña «Mapa general» del Sheet como CSV y cárgala en el panel
   (**Álbumes → Cargar mapa**) o con `python manage.py import_album_map mapa.csv`.
   Los álbumes que falten se crean sin enlace: se puede agotar ya, pero el robot no los toca
   hasta poner su enlace y marcarlos *autorizado*.
3. En la computadora del robot: `pip install playwright==1.49.1 && playwright install chromium`,
   luego `python manage.py photos_login` (inicia sesión con ventas una vez).
4. Prueba en el álbum de prueba:
   `python manage.py photos_robot --file C9102L-1.png --album "PRUEBA ROBOT KINO" --album-url <enlace> --action remove`
   (simulación) y luego lo mismo con `--real`; `--action add --real` para restaurar.
5. Automático: `KINO_PHOTOS_EXECUTOR=playwright`, `KINO_PHOTOS_DRY_RUN=0` y `python manage.py run_worker`.

La app de inventario manda los cambios así:

```bash
curl -X POST https://<servidor>/api/agotados/ -H "Authorization: Bearer $KINO_API_TOKEN" \
  -H "Content-Type: application/json" -d '{"agotados":["C9102L"],"disponibles":["C9099L"]}'
```
«Disponible» solo libera bloqueos puestos por la app; los bloqueos manuales del panel se respetan.

## Despliegue: panel en Railway + robot en la computadora de ventas

El panel, la API y la base de datos viven en **Railway**. El robot de Google Fotos corre en una
**computadora de la oficina** (Windows) donde la cuenta de ventas inicia sesión a mano una vez:
Google suele bloquear o pedir verificación a sesiones abiertas desde servidores. Los dos usan la
misma base de datos, así que lo que se marca agotado en el panel o en la app lo ejecuta el robot.

### 1. Railway (panel + API)
1. railway.com → **New Project → Deploy from GitHub repo** → `kino-catalogo-control` (rama `main`).
2. En el proyecto: **+ New → Database → PostgreSQL**.
3. En el servicio web → **Variables**:
   - `DATABASE_URL` = `${{Postgres.DATABASE_URL}}`
   - `DJANGO_SECRET_KEY` = una clave larga aleatoria
   - `DJANGO_DEBUG` = `0`
   - `DJANGO_ALLOWED_HOSTS` = `tu-app.up.railway.app`
   - `DJANGO_CSRF_TRUSTED_ORIGINS` = `https://tu-app.up.railway.app`
   - `KINO_API_TOKEN` = otra clave larga (la usa la app de inventario)
   - `KINO_PHOTOS_EXECUTOR` = `assisted` (en Railway nunca `playwright`)
4. **Settings → Networking → Generate Domain**. Railway usa el `Procfile` (`web`): migra la base,
   crea los roles, prepara los estáticos y arranca el panel.
5. Crear el administrador: en el servicio → **⋮ → Shell** (o `railway run`) →
   `python manage.py createsuperuser`.
6. En **Administración → Álbumes** registra cada álbum (nombre exacto, enlace compartido, *autorizado*)
   y carga el mapa en **Álbumes → Cargar mapa** (CSV del «Mapa general»).

### 2. Computadora del robot (Windows, PowerShell)
```powershell
git clone https://github.com/kinotracemaster-ux/kino-catalogo-control.git
cd kino-catalogo-control
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt playwright==1.49.1
playwright install chromium
copy .env.robot.example .env      # y completa DATABASE_URL con DATABASE_PUBLIC_URL de Railway
python manage.py photos_login     # inicia sesión con ventas y cierra la ventana
python manage.py photos_robot --file C9102L-1.png --album "PRUEBA ROBOT KINO" --album-url https://photos.app.goo.gl/kUugDcZAu32eqmjW8 --action remove
python manage.py run_worker --drive-every 0   # deja corriendo el robot
```
Empieza con `KINO_PHOTOS_DRY_RUN=1` (simulación). Cuando el álbum de prueba salga bien, cambia a `0`.
Para actualizar: `git pull` y volver a lanzar `run_worker`.
