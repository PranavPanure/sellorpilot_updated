#!/bin/sh
set -eu
if [ "${RUN_MIGRATIONS:-true}" = "true" ]; then
  python -m alembic -c alembic.ini upgrade head
fi
exec "$@"
