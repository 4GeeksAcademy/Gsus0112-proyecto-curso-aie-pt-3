"""Módulo HTTP dedicado para reportes ejecutivos de desempeño de negocio (`/reporting`).

Completamente separado de `services/telemetry/`: actúa como adaptador HTTP delgado
que importa flows y consultas desde `data/pipelines/pipeline.py` sin duplicar lógica ETL.
"""

from .router import router

__all__ = ["router"]
