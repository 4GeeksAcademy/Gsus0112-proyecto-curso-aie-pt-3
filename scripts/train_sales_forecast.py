"""Script CLI de entrenamiento, evaluación y visualización de ventas TrackFlow (`scripts/train_sales_forecast.py`).

Ejecuta el modelo de regresión (`RandomForestRegressor`) sobre `data/raw/trackflow_sales.csv`:
- Entrena exclusivamente con los primeros 8 años (`2016`–`2023`).
- Evalúa sobre los 2 años más recientes (`2024`–`2025`) con MSE, PSI, Gini y K2/R2 Score.
- Genera gráfico con la predicción puntual y rango de variabilidad (`P10–P90` y `±1σ`).
- Guarda métricas en `data/eval/sales_forecast_metrics.json` y predicciones en
  `data/process/sales_forecast_predictions.csv`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

os.environ.setdefault("MPLCONFIGDIR", str(Path(tempfile.gettempdir()) / "trackflow-mpl"))

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from data.process.sales_forecast import (  # noqa: E402
    DEFAULT_SALES_CSV_PATH,
    RANDOM_STATE,
    train_and_evaluate_sales_model,
)

METRICS_OUTPUT_PATH = REPO_ROOT / "data" / "eval" / "sales_forecast_metrics.json"
PREDICTIONS_OUTPUT_PATH = REPO_ROOT / "data" / "process" / "sales_forecast_predictions.csv"
CHART_EVAL_OUTPUT_PATH = REPO_ROOT / "data" / "eval" / "sales_forecast_uncertainty.png"
CHART_DOCS_OUTPUT_PATH = REPO_ROOT / "docs" / "assets" / "sales_forecast_uncertainty.png"


def plot_forecast_with_uncertainty(
    *,
    raw_df: pd.DataFrame,
    predictions_df: pd.DataFrame,
    metrics: dict[str, float],
    output_paths: list[Path],
) -> None:
    """Genera gráfico ejecutivo con serie histórica, predicción 2024-2025 y banda de variabilidad."""
    fig, (ax_main, ax_res) = plt.subplots(
        2,
        1,
        figsize=(13, 8.2),
        gridspec_kw={"height_ratios": [2.4, 1.0]},
        sharex=False,
    )

    train_hist = raw_df[raw_df["month"] < predictions_df["month"].min()]
    test_months = pd.to_datetime(predictions_df["month"])

    # Panel superior: contexto histórico + reales vs predicción + rango P10-P90 / ±1σ
    ax_main.plot(
        train_hist["month"],
        train_hist["revenue_eur"] / 1_000_000.0,
        color="#64748b",
        linewidth=1.6,
        alpha=0.85,
        label="Histórico Entrenamiento (2016–2023)",
    )
    ax_main.plot(
        test_months,
        predictions_df["revenue_eur"] / 1_000_000.0,
        color="#0f172a",
        marker="o",
        markersize=4.5,
        linewidth=2.2,
        label="Ventas Reales Prueba (2024–2025)",
    )
    ax_main.plot(
        test_months,
        predictions_df["predicted_revenue_eur"] / 1_000_000.0,
        color="#059669",
        linestyle="--",
        marker="s",
        markersize=4.0,
        linewidth=2.2,
        label="Predicción Random Forest (Media del Ensamble)",
    )
    ax_main.fill_between(
        test_months,
        predictions_df["prediction_p10_eur"] / 1_000_000.0,
        predictions_df["prediction_p90_eur"] / 1_000_000.0,
        color="#10b981",
        alpha=0.22,
        label="Rango de Variabilidad (Percentiles P10–P90 entre 300 árboles)",
    )

    cutoff_dt = predictions_df["month"].min()
    ax_main.axvline(cutoff_dt, color="#dc2626", linestyle=":", linewidth=1.6, label="Corte 8 años / 2 años (2024-01)")

    kpi_text = (
        f"Evaluación Holdout 2024–2025 (24 meses)\n"
        f"RMSE: €{metrics['rmse_eur']:,.0f} ({metrics['rmse_pct_of_mean_revenue']:.2f}% del ingreso medio)\n"
        f"MAE%: {metrics['mae_pct_of_mean_revenue']:.2f}% | Gini: {metrics['gini']:.3f}\n"
        f"K2/R² Score: {metrics['k2_score']:.3f} | PSI (YoY): {metrics['psi_yoy_growth']:.3f}"
    )
    ax_main.text(
        0.015,
        0.96,
        kpi_text,
        transform=ax_main.transAxes,
        va="top",
        fontsize=9.5,
        bbox={"boxstyle": "round,pad=0.5", "facecolor": "#f8fafc", "edgecolor": "#cbd5e1"},
    )

    ax_main.set_title(
        "TrackFlow — Pronóstico Mensual de Ventas vs Realidad con Banda de Variabilidad",
        fontsize=13,
        fontweight="bold",
        pad=12,
    )
    ax_main.set_ylabel("Ingresos Consolidados (Millones EUR)")
    ax_main.grid(True, linestyle="--", alpha=0.35)
    ax_main.legend(loc="lower right", fontsize=8.5, frameon=True)
    ax_main.xaxis.set_major_locator(mdates.YearLocator())
    ax_main.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))

    # Panel inferior: error mensual en EUR en los 2 años de comprobación
    residuals_k = predictions_df["residual_eur"] / 1_000.0
    bar_colors = ["#0284c7" if val >= 0 else "#e11d48" for val in residuals_k]
    ax_res.bar(test_months, residuals_k, width=20, color=bar_colors, alpha=0.82)
    ax_res.axhline(0.0, color="#334155", linewidth=1.1)
    ax_res.set_title("Error Mensual en Prueba (Real − Predicho, Miles EUR)", fontsize=10.5, pad=6)
    ax_res.set_ylabel("Error (k EUR)")
    ax_res.set_xlabel("Mes")
    ax_res.grid(True, linestyle="--", alpha=0.35)
    ax_res.xaxis.set_major_locator(mdates.MonthLocator(interval=3))
    ax_res.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))

    fig.tight_layout()
    for out_path in output_paths:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=160, bbox_inches="tight")
    plt.close(fig)


def main() -> int:
    """Entrena el modelo, exporta métricas/predicciones y genera la gráfica con variabilidad."""
    result: dict[str, Any] = train_and_evaluate_sales_model(
        DEFAULT_SALES_CSV_PATH,
        random_state=RANDOM_STATE,
    )
    metrics = result["metrics"]

    METRICS_OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    PREDICTIONS_OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "algorithm": result["algorithm"],
        "random_state": result["random_state"],
        "raw_rows": result["raw_rows"],
        "train_rows": result["train_rows"],
        "test_rows": result["test_rows"],
        "train_period": result["train_period"],
        "test_period": result["test_period"],
        "metrics": metrics,
        "feature_importances": result["feature_importances"],
    }
    METRICS_OUTPUT_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    preds_df: pd.DataFrame = result["predictions_df"].copy()
    preds_df["month"] = pd.to_datetime(preds_df["month"]).dt.strftime("%Y-%m-%d")
    preds_df.to_csv(PREDICTIONS_OUTPUT_PATH, index=False)

    plot_forecast_with_uncertainty(
        raw_df=result["raw_df"],
        predictions_df=result["predictions_df"],
        metrics=metrics,
        output_paths=[CHART_EVAL_OUTPUT_PATH, CHART_DOCS_OUTPUT_PATH],
    )

    print("=== TrackFlow Sales Forecasting (8y Train / 2y Test) ===")
    print(f"Modelo: {result['algorithm']} (random_state={result['random_state']})")
    print(f"Train : {result['train_period']} ({result['train_rows']} meses efectivos)")
    print(f"Test  : {result['test_period']} ({result['test_rows']} meses)")
    print("--- Métricas sobre conjunto de prueba ---")
    for k, v in metrics.items():
        print(f"  {k}: {v}")
    print(f"Gráfica guardada en: {CHART_EVAL_OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
