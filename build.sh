#!/usr/bin/env bash
# Render build script. Exit on the first error.
set -o errexit

pip install --upgrade pip
pip install -r requirements.txt
python manage.py collectstatic --noinput

# Free Render instances can't use a pre-deploy command, so migrations run here.
python manage.py migrate --noinput

# Free plans have no Shell, so the admin account is created here from the
# DJANGO_SUPERUSER_USERNAME / _EMAIL / _PASSWORD environment variables.
# "|| true": on later deploys the account already exists, which is fine.
if [[ -n "$DJANGO_SUPERUSER_USERNAME" ]]; then
  python manage.py createsuperuser --noinput || true
fi

# Optional demo data: set SEED_DEMO=1 and DEMO_PASSWORD in Render (only needed once).
if [[ "$SEED_DEMO" == "1" && -n "$DEMO_PASSWORD" ]]; then
  python manage.py seed_demo --password "$DEMO_PASSWORD" || true
fi