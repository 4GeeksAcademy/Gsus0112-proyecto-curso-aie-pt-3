"""Script CLI de evaluación formal y curva de aprendizaje (`scripts/evaluate_sales_model.py`).

Calcula:
- Validación cruzada temporal (`TimeSeriesSplit` de 5 folds sin fuga de lags/rolling).
- Curva de aprendizaje temporal (MAE y RMSE en entrenamiento vs validación).
- Gráfica en `data/eval/learning_curve_sales.png` y reporte JSON resumen en
  `data/eval/sales_evaluation_summary.json`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile

os.environ.setdefault("MPLCONFIGDIR", str(Path(tempfile.gettempdir()) / "trackflow-mpl"))

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from data.process.sales_evaluation import run_formal_regression_evaluation  # noqa: E402
from data.process.sales_forecast import DEFAULT_SALES_CSV_PATH, RANDOM_STATE  # noqa: E402

LEARNING_CURVE_PATH = REPO_ROOT / "data" / "eval" / "learning_curve_sales.png"
LEARNING_CURVE_DOCS_PATH = REPO_ROOT / "docs" / "assets" / "learning_curve_sales.png"
SUMMARY_JSON_PATH = REPO_ROOT / "data" / "eval" / "sales_evaluation_summary.json"


def plot_learning_curves(
    curve_points: list[dict],
    cv_summary: dict,
    output_paths: list[Path],
) -> None:
    """Grafica curvas de aprendizaje (RMSE y MAE) de entrenamiento vs validación temporal."""
    sizes = [pt["train_size"] for pt in curve_points]
    tr_rmse = [pt["train_rmse_eur"] / 1_000.0 for pt in curve_points]
    va_rmse = [pt["val_rmse_eur"] / 1_000.0 for pt in curve_points]
    tr_mae = [pt["train_mae_eur"] / 1_000.0 for pt in curve_points]
    va_mae = [pt["val_mae_eur"] / 1_000.0 for pt in curve_points]

    fig, (ax_rmse, ax_mae) = plt.subplots(1, 2, figsize=(13.5, 5.4), sharex=True)

    # Panel izquierdo: RMSE
    ax_rmse.plot(sizes, tr_rmse, marker="o", linewidth=2.2, color="#0284c7", label="Entrenamiento (Train RMSE)")
    ax_rmse.plot(sizes, va_rmse, marker="s", linewidth=2.2, color="#d97706", label="Validación Temporal (Val RMSE)")
    ax_rmse.fill_between(sizes, tr_rmse, va_rmse, color="#f59e0b", alpha=0.14, label="Brecha Sesgo/Varianza")
    ax_rmse.set_title("Curva de Aprendizaje — RMSE (Miles EUR)", fontsize=11.5, fontweight="bold")
    ax_rmse.set_xlabel("Meses efectivos en Entrenamiento")
    ax_rmse.set_ylabel("RMSE (k EUR)")
    ax_rmse.set_ylim(0, max(va_rmse) * 1.25)
    ax_rmse.grid(True, linestyle="--", alpha=0.35)
    ax_rmse.legend(loc="upper right", fontsize=8.5)

    # Panel derecho: MAE
    ax_mae.plot(sizes, tr_mae, marker="o", linewidth=2.2, color="#059669", label="Entrenamiento (Train MAE)")
    ax_mae.plot(sizes, va_mae, marker="s", linewidth=2.2, color="#e11d48", label="Validación Temporal (Val MAE)")
    ax_mae.fill_between(sizes, tr_mae, va_mae, color="#f43f5e", alpha=0.12, label="Brecha MAE")
    ax_mae.set_title("Curva de Aprendizaje — MAE (Miles EUR)", fontsize=11.5, fontweight="bold")
    ax_mae.set_xlabel("Meses efectivos en Entrenamiento")
    ax_mae.set_ylabel("MAE (k EUR)")
    ax_mae.set_ylim(0, max(va_mae) * 1.25)
    ax_mae.grid(True, linestyle="--", alpha=0.35)
    ax_mae.legend(loc="upper right", fontsize=8.5)

    cv_info = (
        f"TimeSeriesSplit (5 folds): Val RMSE = €{cv_summary['val_rmse_eur']['mean']:,.0f} ± €{cv_summary['val_rmse_eur']['std']:,.0f} | "
        f"Val MAE = €{cv_summary['val_mae_eur']['mean']:,.0f} ± €{cv_summary['val_mae_eur']['std']:,.0f}"
    )
    fig.suptitle(
        f"TrackFlow Sales Forecast — Curvas de Aprendizaje y Diagnóstico de Sesgo/Varianza\n{cv_info}",
        fontsize=12.5,
        fontweight="bold",
        y=1.03,
    )
    fig.tight_layout()
    for out_path in output_paths:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=160, bbox_inches="tight")
    plt.close(fig)


def main() -> int:
    report = run_formal_regression_evaluation(
        DEFAULT_SALES_CSV_PATH,
        n_splits=5,
        random_state=RANDOM_STATE,
    )
    SUMMARY_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_JSON_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    plot_learning_curves(
        report["learning_curve"],
        report["cv_summary"],
        [LEARNING_CURVE_PATH, LEARNING_CURVE_DOCS_PATH],
    )

    cv = report["cv_summary"]
    hold = report["holdout_metrics"]
    print("=== TimeSeriesSplit (5 folds, 2016-2023) ===")
    for f in cv["folds"]:
        print(
            f"  Fold {f['fold']} | train={f['train_period']} ({f['train_rows']}) -> val={f['val_period']} ({f['val_rows']}) | "
            f"Train MAE=€{f['train_mae_eur']:,.0f} / Val MAE=€{f['val_mae_eur']:,.0f} | "
            f"Train RMSE=€{f['train_rmse_eur']:,.0f} / Val RMSE=€{f['val_rmse_eur']:,.0f}"
        )
    print(f"CV Train MAE : €{cv['train_mae_eur']['mean']:,.2f} ± €{cv['train_mae_eur']['std']:,.2f}")
    print(f"CV Val   MAE : €{cv['val_mae_eur']['mean']:,.2f} ± €{cv['val_mae_eur']['std']:,.2f}")
    print(f"CV Train RMSE: €{cv['train_rmse_eur']['mean']:,.2f} ± €{cv['train_rmse_eur']['std']:,.2f}")
    print(f"CV Val   RMSE: €{cv['val_rmse_eur']['mean']:,.2f} ± €{cv['val_rmse_eur']['std']:,.2f}")
    print("=== Global Holdout (8y -> 2y) ===")
    print(json.dumps(hold, indent=2))
    print("=== Learning Curve Points ===")
    for pt in report["learning_curve"]:
        print(pt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
