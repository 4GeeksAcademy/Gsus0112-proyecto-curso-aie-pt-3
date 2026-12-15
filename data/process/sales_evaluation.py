"""Evaluación técnica formal del modelo de pronóstico de ventas (`data/process/sales_evaluation.py`).

Ticket — Evaluación de un Modelo de Regresión (TrackFlow):
- Validación cruzada temporal (`TimeSeriesSplit`, >= 5 folds) estrictamente sobre los 8 años
  de entrenamiento (`2016–2023`), recalculando features causales sin fuga entre límites de fold.
- Reporte de MAE y RMSE (entrenamiento y validación) como `media ± desviación estándar`.
- Generación de curvas de aprendizaje respetando el orden temporal.
- Diagnóstico explícito de sesgo/varianza (bien ajustado / underfitting / overfitting) basado en
  la brecha train vs validación y convergencia observada.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, root_mean_squared_error
from sklearn.model_selection import TimeSeriesSplit
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from data.process.sales_forecast import (
    DEFAULT_SALES_CSV_PATH,
    FEATURE_COLUMNS,
    RANDOM_STATE,
    TRAIN_YEARS,
    TEST_YEARS,
    build_causal_sales_features,
    load_and_validate_sales_data,
    split_train_test_by_years,
)


def _build_sales_pipeline(random_state: int = RANDOM_STATE) -> Pipeline:
    return Pipeline(
        steps=[
            ("scaler", StandardScaler()),
            (
                "regressor",
                RandomForestRegressor(
                    n_estimators=300,
                    max_depth=8,
                    min_samples_leaf=2,
                    random_state=random_state,
                ),
            ),
        ]
    )


def generate_leak_free_timeseries_cv_splits(
    raw_train_df: pd.DataFrame,
    *,
    n_splits: int = 5,
) -> list[dict[str, Any]]:
    """Genera folds cronológicos con `TimeSeriesSplit` recalculando features sin fuga por fold."""
    raw_ordered = raw_train_df.sort_values("month").reset_index(drop=True)
    # Validamos primero cuántas filas efectivas quedan tras el warmup causal de 15 meses
    full_train_featured = build_causal_sales_features(raw_ordered)
    if len(full_train_featured) <= n_splits + 5:
        raise ValueError("No hay suficientes filas efectivas de entrenamiento para TimeSeriesSplit.")

    effective_months = full_train_featured["month"].to_numpy()
    tss = TimeSeriesSplit(n_splits=n_splits)

    folds: list[dict[str, Any]] = []
    for fold_idx, (tr_eff_idx, va_eff_idx) in enumerate(tss.split(full_train_featured), start=1):
        # Verificación estricta de orden cronológico (sin barajar)
        if int(np.max(tr_eff_idx)) >= int(np.min(va_eff_idx)):
            raise AssertionError(f"Orden cronológico violado en fold {fold_idx}.")

        train_end_month = pd.Timestamp(effective_months[int(np.max(tr_eff_idx))])
        val_start_month = pd.Timestamp(effective_months[int(np.min(va_eff_idx))])
        val_end_month = pd.Timestamp(effective_months[int(np.max(va_eff_idx))])
        if train_end_month >= val_start_month:
            raise AssertionError(f"Solapamiento temporal detectado en fold {fold_idx}.")

        # Aislamiento estricto:
        # 1) Para features de TRAIN del fold, solo existen filas crudas <= train_end_month.
        raw_up_to_train_end = raw_ordered[raw_ordered["month"] <= train_end_month].copy()
        fold_train_df = build_causal_sales_features(raw_up_to_train_end)

        # 2) Para features de VALIDACIÓN del fold, solo se conocen filas crudas <= val_end_month,
        #    y filtramos estrictamente las filas dentro de [val_start_month, val_end_month].
        raw_up_to_val_end = raw_ordered[raw_ordered["month"] <= val_end_month].copy()
        featured_up_to_val_end = build_causal_sales_features(raw_up_to_val_end)
        fold_val_df = featured_up_to_val_end[
            (featured_up_to_val_end["month"] >= val_start_month)
            & (featured_up_to_val_end["month"] <= val_end_month)
        ].copy()

        folds.append(
            {
                "fold": fold_idx,
                "train_indices": tr_eff_idx.tolist(),
                "val_indices": va_eff_idx.tolist(),
                "train_df": fold_train_df.reset_index(drop=True),
                "val_df": fold_val_df.reset_index(drop=True),
                "train_period": f"{fold_train_df['month'].min().strftime('%Y-%m')}..{train_end_month.strftime('%Y-%m')}",
                "val_period": f"{val_start_month.strftime('%Y-%m')}..{val_end_month.strftime('%Y-%m')}",
            }
        )
    return folds


def run_temporal_cross_validation(
    raw_train_df: pd.DataFrame,
    *,
    n_splits: int = 5,
    random_state: int = RANDOM_STATE,
) -> dict[str, Any]:
    """Ejecuta `TimeSeriesSplit` de `n_splits` folds reportando MAE y RMSE (media ± std)."""
    folds = generate_leak_free_timeseries_cv_splits(raw_train_df, n_splits=n_splits)
    fold_records: list[dict[str, Any]] = []

    for fold in folds:
        tr_df = fold["train_df"]
        va_df = fold["val_df"]

        X_tr = tr_df[FEATURE_COLUMNS].to_numpy(dtype=float)
        y_tr_growth = tr_df["yoy_growth_ratio"].to_numpy(dtype=float)
        y_tr_rev = tr_df["revenue_eur"].to_numpy(dtype=float)
        lag12_tr = tr_df["revenue_lag_12"].to_numpy(dtype=float)

        X_va = va_df[FEATURE_COLUMNS].to_numpy(dtype=float)
        y_va_rev = va_df["revenue_eur"].to_numpy(dtype=float)
        lag12_va = va_df["revenue_lag_12"].to_numpy(dtype=float)

        pipe = _build_sales_pipeline(random_state=random_state)
        pipe.fit(X_tr, y_tr_growth)

        pred_tr_rev = pipe.predict(X_tr) * lag12_tr
        pred_va_rev = pipe.predict(X_va) * lag12_va

        train_mae = float(mean_absolute_error(y_tr_rev, pred_tr_rev))
        train_rmse = float(root_mean_squared_error(y_tr_rev, pred_tr_rev))
        val_mae = float(mean_absolute_error(y_va_rev, pred_va_rev))
        val_rmse = float(root_mean_squared_error(y_va_rev, pred_va_rev))

        fold_records.append(
            {
                "fold": fold["fold"],
                "train_rows": int(len(tr_df)),
                "val_rows": int(len(va_df)),
                "train_period": fold["train_period"],
                "val_period": fold["val_period"],
                "train_mae_eur": round(train_mae, 2),
                "train_rmse_eur": round(train_rmse, 2),
                "val_mae_eur": round(val_mae, 2),
                "val_rmse_eur": round(val_rmse, 2),
            }
        )

    def _agg(key: str) -> dict[str, float]:
        vals = np.array([rec[key] for rec in fold_records], dtype=float)
        return {
            "mean": round(float(vals.mean()), 2),
            "std": round(float(vals.std(ddof=1)) if len(vals) > 1 else 0.0, 2),
        }

    summary = {
        "n_splits": n_splits,
        "folds": fold_records,
        "train_mae_eur": _agg("train_mae_eur"),
        "train_rmse_eur": _agg("train_rmse_eur"),
        "val_mae_eur": _agg("val_mae_eur"),
        "val_rmse_eur": _agg("val_rmse_eur"),
    }
    return summary


def compute_temporal_learning_curve(
    raw_train_df: pd.DataFrame,
    *,
    train_sizes: list[int] | None = None,
    val_window_months: int = 18,
    random_state: int = RANDOM_STATE,
) -> list[dict[str, Any]]:
    """Calcula curva de aprendizaje temporal aumentando el tamaño de entrenamiento cronológicamente.

    Reserva los últimos `val_window_months` (ej. 18 meses del periodo de entrenamiento 2022-07..2023-12)
    como bloque fijo de validación interna dentro de los 8 años (sin tocar nunca el holdout 2024-2025),
    y entrena sobre prefijos crecientes previos para medir convergencia de train vs validación.
    """
    raw_ordered = raw_train_df.sort_values("month").reset_index(drop=True)
    featured_train = build_causal_sales_features(raw_ordered)
    if len(featured_train) <= val_window_months + 15:
        raise ValueError("Serie insuficiente para construir la curva de aprendizaje temporal.")

    cutoff_idx = len(featured_train) - val_window_months
    val_block = featured_train.iloc[cutoff_idx:].copy().reset_index(drop=True)
    max_prefix = cutoff_idx

    if train_sizes is None:
        train_sizes = sorted(
            {
                max(15, int(round(max_prefix * frac)))
                for frac in (0.25, 0.35, 0.50, 0.65, 0.80, 0.90, 1.0)
            }
        )

    X_val = val_block[FEATURE_COLUMNS].to_numpy(dtype=float)
    y_val_rev = val_block["revenue_eur"].to_numpy(dtype=float)
    lag12_val = val_block["revenue_lag_12"].to_numpy(dtype=float)

    curve_points: list[dict[str, Any]] = []
    for size in train_sizes:
        if size > max_prefix:
            continue
        # Usar solo las filas crudas hasta la fecha final del prefijo `size`
        prefix_end_month = featured_train.iloc[size - 1]["month"]
        raw_prefix = raw_ordered[raw_ordered["month"] <= prefix_end_month].copy()
        prefix_featured = build_causal_sales_features(raw_prefix)

        X_tr = prefix_featured[FEATURE_COLUMNS].to_numpy(dtype=float)
        y_tr_growth = prefix_featured["yoy_growth_ratio"].to_numpy(dtype=float)
        y_tr_rev = prefix_featured["revenue_eur"].to_numpy(dtype=float)
        lag12_tr = prefix_featured["revenue_lag_12"].to_numpy(dtype=float)

        pipe = _build_sales_pipeline(random_state=random_state)
        pipe.fit(X_tr, y_tr_growth)

        pred_tr_rev = pipe.predict(X_tr) * lag12_tr
        pred_val_rev = pipe.predict(X_val) * lag12_val

        curve_points.append(
            {
                "train_size": int(len(prefix_featured)),
                "train_end_month": prefix_end_month.strftime("%Y-%m"),
                "val_size": int(len(val_block)),
                "train_mae_eur": round(float(mean_absolute_error(y_tr_rev, pred_tr_rev)), 2),
                "val_mae_eur": round(float(mean_absolute_error(y_val_rev, pred_val_rev)), 2),
                "train_rmse_eur": round(float(root_mean_squared_error(y_tr_rev, pred_tr_rev)), 2),
                "val_rmse_eur": round(float(root_mean_squared_error(y_val_rev, pred_val_rev)), 2),
            }
        )
    return curve_points


def run_formal_regression_evaluation(
    csv_path: Path | str = DEFAULT_SALES_CSV_PATH,
    *,
    n_splits: int = 5,
    random_state: int = RANDOM_STATE,
) -> dict[str, Any]:
    """Orquesta CV temporal (`TimeSeriesSplit`), curva de aprendizaje y chequeo final holdout."""
    raw_df = load_and_validate_sales_data(csv_path)
    raw_min_year = int(raw_df["month"].dt.year.min())
    raw_train_df, raw_test_df = split_train_test_by_years(
        raw_df,
        raw_min_year=raw_min_year,
        train_years=TRAIN_YEARS,
        test_years=TEST_YEARS,
    )

    cv_summary = run_temporal_cross_validation(
        raw_train_df,
        n_splits=n_splits,
        random_state=random_state,
    )
    learning_curve_points = compute_temporal_learning_curve(
        raw_train_df,
        random_state=random_state,
    )

    # Métricas globales del set de entrenamiento completo (2016-2023) vs holdout (2024-2025)
    full_featured = build_causal_sales_features(raw_df)
    train_eff, test_eff = split_train_test_by_years(
        full_featured,
        raw_min_year=raw_min_year,
        train_years=TRAIN_YEARS,
        test_years=TEST_YEARS,
    )
    pipe = _build_sales_pipeline(random_state=random_state)
    pipe.fit(
        train_eff[FEATURE_COLUMNS].to_numpy(dtype=float),
        train_eff["yoy_growth_ratio"].to_numpy(dtype=float),
    )

    pred_train_rev = pipe.predict(train_eff[FEATURE_COLUMNS].to_numpy(dtype=float)) * train_eff["revenue_lag_12"].to_numpy(dtype=float)
    pred_test_rev = pipe.predict(test_eff[FEATURE_COLUMNS].to_numpy(dtype=float)) * test_eff["revenue_lag_12"].to_numpy(dtype=float)

    train_mae_global = float(mean_absolute_error(train_eff["revenue_eur"], pred_train_rev))
    train_rmse_global = float(root_mean_squared_error(train_eff["revenue_eur"], pred_train_rev))
    test_mae_global = float(mean_absolute_error(test_eff["revenue_eur"], pred_test_rev))
    test_rmse_global = float(root_mean_squared_error(test_eff["revenue_eur"], pred_test_rev))

    return {
        "train_period": f"{raw_train_df['month'].min().strftime('%Y-%m')}..{raw_train_df['month'].max().strftime('%Y-%m')}",
        "test_period": f"{raw_test_df['month'].min().strftime('%Y-%m')}..{raw_test_df['month'].max().strftime('%Y-%m')}",
        "cv_summary": cv_summary,
        "learning_curve": learning_curve_points,
        "holdout_metrics": {
            "train_mae_eur": round(train_mae_global, 2),
            "train_rmse_eur": round(train_rmse_global, 2),
            "test_mae_eur": round(test_mae_global, 2),
            "test_rmse_eur": round(test_rmse_global, 2),
            "mean_train_revenue_eur": round(float(train_eff["revenue_eur"].mean()), 2),
            "mean_test_revenue_eur": round(float(test_eff["revenue_eur"].mean()), 2),
        },
    }
