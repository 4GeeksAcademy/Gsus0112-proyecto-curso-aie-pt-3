"""Pruebas unitarias para el split 8/2 años, ausencia de data leakage y métricas del modelo de ventas."""

from __future__ import annotations

import numpy as np
import pandas as pd

from data.process.sales_forecast import (
    DEFAULT_SALES_CSV_PATH,
    FEATURE_COLUMNS,
    RANDOM_STATE,
    build_causal_sales_features,
    load_and_validate_sales_data,
    split_train_test_by_years,
    train_and_evaluate_sales_model,
)


def test_sales_split_respects_eight_year_train_and_two_year_test_rule() -> None:
    """Valida que entrenamiento cubre los primeros 8 años y prueba los 2 más recientes sin solapamiento."""
    raw_df = load_and_validate_sales_data(DEFAULT_SALES_CSV_PATH)
    assert len(raw_df) == 120
    assert raw_df["month"].dt.year.nunique() == 10
    assert (raw_df["revenue_eur"] > 0).all()

    featured_df = build_causal_sales_features(raw_df)
    train_df, test_df = split_train_test_by_years(
        featured_df,
        raw_min_year=int(raw_df["month"].dt.year.min()),
        train_years=8,
        test_years=2,
    )

    train_years = set(train_df["month"].dt.year.unique())
    test_years = set(test_df["month"].dt.year.unique())

    assert train_years.issubset(set(range(2016, 2024)))
    assert test_years == {2024, 2025}
    assert len(test_df) == 24
    assert train_df["month"].max() < test_df["month"].min()
    assert set(train_df["month"]).isdisjoint(set(test_df["month"]))


def test_causal_features_and_scaler_have_zero_future_data_leakage() -> None:
    """Modificar los 2 años de prueba no altera ninguna feature de los primeros 8 años."""
    raw_df = load_and_validate_sales_data(DEFAULT_SALES_CSV_PATH)
    raw_min_year = int(raw_df["month"].dt.year.min())

    # 1. Ninguna columna contemporánea del target puede estar en FEATURE_COLUMNS
    forbidden_same_month = {"revenue_eur", "shipments_processed", "avg_revenue_per_shipment_eur", "yoy_growth_ratio"}
    assert forbidden_same_month.isdisjoint(set(FEATURE_COLUMNS))

    # 2. Prueba de invariancia causal: perturbar 2024-2025x10 no cambia nada en <=2023
    featured_clean = build_causal_sales_features(raw_df)
    train_clean, _ = split_train_test_by_years(featured_clean, raw_min_year=raw_min_year)

    perturbed_raw = raw_df.copy()
    future_mask = perturbed_raw["month"].dt.year >= 2024
    perturbed_raw.loc[future_mask, "revenue_eur"] *= 10.0
    perturbed_raw.loc[future_mask, "shipments_processed"] *= 10
    featured_perturbed = build_causal_sales_features(perturbed_raw)
    train_perturbed, _ = split_train_test_by_years(featured_perturbed, raw_min_year=raw_min_year)

    pd.testing.assert_frame_equal(
        train_clean[FEATURE_COLUMNS + ["yoy_growth_ratio"]],
        train_perturbed[FEATURE_COLUMNS + ["yoy_growth_ratio"]],
    )

    # 3. StandardScaler se ajusta exclusivamente sobre X_train
    res = train_and_evaluate_sales_model(DEFAULT_SALES_CSV_PATH, random_state=RANDOM_STATE)
    scaler = res["model"].named_steps["scaler"]
    expected_train_mean = res["train_df"][FEATURE_COLUMNS].to_numpy(dtype=float).mean(axis=0)
    np.testing.assert_allclose(scaler.mean_, expected_train_mean, rtol=1e-7, atol=1e-7)


def test_null_handling_reproducibility_and_metrics_evaluation(tmp_path) -> None:
    """Verifica manejo de nulos, semilla fija (random_state=42) y reporte de las 4 métricas."""
    raw_with_nulls = pd.read_csv(DEFAULT_SALES_CSV_PATH)
    raw_with_nulls.loc[5, "shipments_processed"] = np.nan
    csv_copy = tmp_path / "trackflow_sales_with_null.csv"
    raw_with_nulls.to_csv(csv_copy, index=False)

    run_1 = train_and_evaluate_sales_model(csv_copy, random_state=RANDOM_STATE)
    run_2 = train_and_evaluate_sales_model(csv_copy, random_state=RANDOM_STATE)

    assert run_1["metrics"] == run_2["metrics"]
    for metric_key in ("mse_eur2", "psi_revenue_level", "psi_yoy_growth", "gini", "k2_score", "rmse_pct_of_mean_revenue"):
        assert metric_key in run_1["metrics"]

    assert run_1["metrics"]["gini"] > 0.70
    assert run_1["metrics"]["k2_score"] > 0.70
    assert run_1["metrics"]["mse_eur2"] > 0.0
