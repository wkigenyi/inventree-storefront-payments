#!/bin/sh
# Runs the plugin's tests inside an InvenTree container of their own, with an empty database.
#   run-tests.sh [image]     the first run builds the database (about 2 minutes), later runs reuse it
#   docker rm -f storefront-payments-tests     throws it away
set -e
export MSYS_NO_PATHCONV=1
image="${1:-inventree/inventree:stable}"
name=storefront-payments-tests
here="$(cd "$(dirname "$0")" && (pwd -W 2>/dev/null || pwd))"
if ! docker inspect "$name" >/dev/null 2>&1; then
  docker run -d --name "$name" -v "$here:/plugin:ro" \
    -e INVENTREE_DB_ENGINE=sqlite3 -e INVENTREE_DB_NAME=/tmp/db.sqlite3 -e INVENTREE_PLUGINS_ENABLED=true \
    -e INVENTREE_PLUGIN_TESTING=true -e INVENTREE_PLUGIN_TESTING_SETUP=true -e INVENTREE_SITE_URL=http://localhost:8000 \
    -e INVENTREE_LOG_LEVEL=ERROR "$image" sleep infinity >/dev/null
  until docker exec "$name" test -f /home/inventree/data/config.yaml; do sleep 1; done
fi
docker start "$name" >/dev/null
docker exec "$name" sh -c '
  rm -rf /tmp/plugin && cp -r /plugin /tmp/plugin
  pip install -q --no-deps --force-reinstall --root-user-action=ignore /tmp/plugin
  cp -r /plugin/inventree_storefront_payments/tests "$(cd / && python3 -c "import inventree_storefront_payments as p; print(p.__path__[0])")"/
  cd "$INVENTREE_BACKEND_DIR/InvenTree"
  # A test database in a file, so that it can be kept.
  printf "from InvenTree.settings import *\nDATABASES[\"default\"][\"TEST\"] = {\"NAME\": \"/tmp/test.sqlite3\"}\n" > /tmp/keepdb_settings.py
  PYTHONPATH=/tmp python3 manage.py test --settings keepdb_settings --keepdb --testrunner django.test.runner.DiscoverRunner inventree_storefront_payments.tests'
