# syntax=docker/dockerfile:1
# Contenedor scheduler dedicado para procesos nocturnos de TrackFlow (Ticket #DEV-53).
# Totalmente separado del contenedor y proceso de FastAPI (`services/api`).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends cron \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv

COPY services/requirements.txt /tmp/requirements.txt
RUN uv pip install --system --no-cache -r /tmp/requirements.txt

COPY services /app/services
COPY scripts /app/scripts
COPY data /app/data
COPY packages /app/packages
COPY infra/cron/nightly_export.cron /etc/cron.d/nightly-export
COPY infra/scheduler/entrypoint.sh /usr/local/bin/scheduler-entrypoint.sh

RUN sed -i 's/\r$//' /etc/cron.d/nightly-export /usr/local/bin/scheduler-entrypoint.sh \
    && chmod 0644 /etc/cron.d/nightly-export \
    && chmod +x /usr/local/bin/scheduler-entrypoint.sh \
    && mkdir -p /app/data/raw /app/data/eval

CMD ["/usr/local/bin/scheduler-entrypoint.sh"]
