#!/bin/bash
# Render start command for CourtFlow (class method: Build = pip install, Start = bash start.sh)
set -o errexit

# Collect CSS / JS / icons so the live site is styled
python manage.py collectstatic --noinput

# Run migrations (create / update database tables)
python manage.py migrate --noinput

# Free plans have no Shell, so create the admin account from environment variables.
# "|| true" = if the account already exists, carry on.
if [[ -n "$DJANGO_SUPERUSER_USERNAME" ]]; then
  python manage.py createsuperuser --noinput || true
fi

# Optional demo data (set SEED_DEMO=1 and DEMO_PASSWORD on Render)
if [[ "$SEED_DEMO" == "1" && -n "$DEMO_PASSWORD" ]]; then
  python manage.py seed_demo --password "$DEMO_PASSWORD" || true
fi

# Start gunicorn
exec gunicorn config.wsgi:application --bind 0.0.0.0:$PORT --timeout 120
