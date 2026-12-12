#!/bin/sh
set -e

# Exporta las variables de entorno del contenedor (ej. DATABASE_URL) para que cron las lea.
printenv | grep -E '^(DATABASE_URL|TELEMETRY_DB_PATH|TARGET_DATE|PYTHONPATH)=' > /app/.cron.env || true
chmod 0600 /app/.cron.env

echo "[scheduler] Iniciando daemon cron con expresión '0 2 * * *' (UTC) para scripts/nightly_export.py"
exec cron -f
