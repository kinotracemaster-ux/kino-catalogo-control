web: python manage.py migrate --noinput && python manage.py setup_roles && python manage.py collectstatic --noinput && gunicorn kino.wsgi --bind 0.0.0.0:${PORT:-8000} --timeout 120 --log-file -
worker: python manage.py run_worker --drive-every 15
