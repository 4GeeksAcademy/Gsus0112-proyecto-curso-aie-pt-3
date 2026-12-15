# Imagen dedicada para el worker de Celery y Flower de TrackFlow (Ticket #DEV-55).
# Totalmente separada del contenedor y proceso de FastAPI (`services/api`).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY services/requirements.txt /tmp/requirements.txt
RUN uv pip install --system --no-cache -r /tmp/requirements.txt

COPY services /app/services
COPY packages /app/packages
COPY data /app/data
COPY scripts /app/scripts

RUN mkdir -p /app/data/raw /app/data/eval

CMD ["celery", "-A", "services.celery_app", "worker", "--loglevel=info"]
