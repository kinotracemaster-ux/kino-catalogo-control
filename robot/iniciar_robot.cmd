@echo off
rem Robot de Google Fotos: revisa la cola cada 60 s; solo abre Chrome (oculto) si hay agotados pendientes.
rem Lo lanza la tarea programada "Kino Robot Google Fotos" al iniciar sesion en Windows.
cd /d "%~dp0.."
if not exist robot-logs mkdir robot-logs
".venv\Scripts\python.exe" manage.py run_worker --drive-every 0 --sleep 60 >> robot-logs\robot.log 2>&1
