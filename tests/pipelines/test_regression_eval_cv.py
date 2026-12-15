"""Pruebas unitarias de orden cronológico estricto y ausencia de fuga en CV temporal."""

from __future__ import annotations

import numpy as np
import pandas as pd

from data.process.sales_evaluation import (
    generate_leak_free_timeseries_cv_splits,
    run_formal_regression_evaluation,
)
from data.process.sales_forecast import (
    DEFAULT_SALES_CSV_PATH,
    FEATURE_COLUMNS,
    RANDOM_STATE,
    TRAIN_YEARS,
    TEST_YEARS,
    load_and_validate_sales_data,
    split_train_test_by_years,
)


def test_timeseries_cv_preserves_chronological_order_across_folds() -> None:
    """Valida TimeSeriesSplit (>=5 folds) sin barajar y sin índices futuros antes que pasados."""
    raw_df = load_and_validate_sales_data(DEFAULT_SALES_CSV_PATH)
    raw_train_df, _ = split_train_test_by_years(
        raw_df,
        raw_min_year=int(raw_df["month"].dt.year.min()),
        train_years=TRAIN_YEARS,
        test_years=TEST_YEARS,
    )

    folds = generate_leak_free_timeseries_cv_splits(raw_train_df, n_splits=5)
    assert len(folds) == 5

    previous_val_max_idx = -1
    previous_val_max_month = pd.Timestamp.min

    for fold in folds:
        tr_idx = fold["train_indices"]
        va_idx = fold["val_indices"]

        assert tr_idx == sorted(tr_idx)
        assert va_idx == sorted(va_idx)
        assert max(tr_idx) < min(va_idx), f"Fold {fold['fold']} mezcla train y val"
        assert min(va_idx) > previous_val_max_idx, (
            f"Fold {fold['fold']} contiene índices anteriores al fold previo"
        )

        tr_max_month = fold["train_df"]["month"].max()
        va_min_month = fold["val_df"]["month"].min()
        va_max_month = fold["val_df"]["month"].max()

        assert tr_max_month < va_min_month
        assert va_min_month > previous_val_max_month
        # Ningún mes del holdout (2024-2025) puede aparecer en los folds de CV
        assert int(va_max_month.year) <= 2023

        previous_val_max_idx = max(va_idx)
        previous_val_max_month = va_max_month


def test_timeseries_cv_prevents_lag_and_rolling_leakage_between_folds() -> None:
    """Modificar el futuro de un fold no altera ninguna feature lag/rolling del entrenamiento previo."""
    raw_df = load_and_validate_sales_data(DEFAULT_SALES_CSV_PATH)
    raw_train_df, _ = split_train_test_by_years(
        raw_df,
        raw_min_year=int(raw_df["month"].dt.year.min()),
        train_years=TRAIN_YEARS,
        test_years=TEST_YEARS,
    )

    clean_folds = generate_leak_free_timeseries_cv_splits(raw_train_df, n_splits=5)
    first_val_start = clean_folds[0]["val_df"]["month"].min()

    perturbed_train_raw = raw_train_df.copy()
    future_fold_mask = perturbed_train_raw["month"] >= first_val_start
    perturbed_train_raw.loc[future_fold_mask, "revenue_eur"] *= 50.0
    perturbed_train_raw.loc[future_fold_mask, "shipments_processed"] *= 50

    perturbed_folds = generate_leak_free_timeseries_cv_splits(perturbed_train_raw, n_splits=5)

    pd.testing.assert_frame_equal(
        clean_folds[0]["train_df"][FEATURE_COLUMNS + ["yoy_growth_ratio"]],
        perturbed_folds[0]["train_df"][FEATURE_COLUMNS + ["yoy_growth_ratio"]],
    )


def test_formal_evaluation_reports_mean_std_and_monotonic_learning_curve() -> None:
    """Verifica reporte media ± std en 5 folds y curva de aprendizaje temporal consistente."""
    report = run_formal_regression_evaluation(
        DEFAULT_SALES_CSV_PATH,
        n_splits=5,
        random_state=RANDOM_STATE,
    )
    cv = report["cv_summary"]
    assert cv["n_splits"] == 5
    assert len(cv["folds"]) == 5

    for key in ("train_mae_eur", "val_mae_eur", "train_rmse_eur", "val_rmse_eur"):
        assert "mean" in cv[key] and "std" in cv[key]
        assert np.isfinite(cv[key]["mean"]) and cv[key]["mean"] > 0
        assert np.isfinite(cv[key]["std"]) and cv[key]["std"] >= 0

    sizes = [pt["train_size"] for pt in report["learning_curve"]]
    assert len(sizes) >= 5
    assert sizes == sorted(sizes)
