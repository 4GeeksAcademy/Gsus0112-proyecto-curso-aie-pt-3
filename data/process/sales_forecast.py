"""Pipeline de preparación de datos, features causales, entrenamiento y evaluación de ventas (`data/process/sales_forecast.py`).

Ticket — Modelo de predicción de ventas (TrackFlow):
- Fuente de datos: `data/raw/trackflow_sales.csv` (fila `market == "consolidated"`, 2016-01 a 2025-12).
- Regla estricta 8 años / 2 años:
  * Entrenamiento: primeros 8 años naturales (`2016`–`2023`, con ventana warmup causal de 12 meses).
  * Comprobación/prueba: 2 años más recientes (`2024`–`2025`), nunca vistos durante `.fit()`.
- Cero fuga de datos (data leakage):
  * Todas las features de rezago (`lag`), estadísticas rodantes y razones históricas se calculan
    estrictamente con desplazamientos `.shift(k)` con `k >= 1` y variables de calendario conocidas.
  * `StandardScaler` se ajusta exclusivamente con `X_train` dentro de `sklearn.pipeline.Pipeline`.
- Justificación de algoritmo (Random Forest vs XGBoost):
  * Para 120 observaciones mensuales (~84 filas efectivas de entrenamiento), `RandomForestRegressor`
    (bagging en paralelo) reduce la varianza sin memorizar ruido y requiere menos ajuste de
    hiperparámetros que XGBoost (boosting secuencial). Además, responde directamente a la RFI de
    Finanzas y Thomas (CEO): ofrece mayor explicabilidad (importancia de variables e intuición de
    promedios de árboles) y entrega de forma nativa un rango de variabilidad (`[P10, P90]` y `±σ`)
    entre los estimadores del ensamble.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import normaltest
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SALES_CSV_PATH = REPO_ROOT / "data" / "raw" / "trackflow_sales.csv"
RANDOM_STATE = 42
TRAIN_YEARS = 8
TEST_YEARS = 2

FEATURE_COLUMNS: list[str] = [
    "month_num",
    "month_sin",
    "month_cos",
    "is_peak_nov_dec",
    "is_feb_dip",
    "revenue_lag_1",
    "revenue_lag_2",
    "revenue_lag_3",
    "revenue_lag_12",
    "revenue_rolling_mean_3",
    "revenue_rolling_std_3",
    "revenue_rolling_mean_12",
    "shipments_lag_1",
    "shipments_lag_12",
    "avg_rev_per_shipment_lag_1",
    "la_est_shipments_lag_1",
    "zaragoza_est_shipments_lag_1",
    "trailing_momentum_ratio",
    "prior_year_3m_yoy_ratio",
]


def load_and_validate_sales_data(
    csv_path: Path | str = DEFAULT_SALES_CSV_PATH,
) -> pd.DataFrame:
    """Carga `trackflow_sales.csv`, trata nulos y valida reglas de negocio de TrackFlow."""
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"No se encontró el dataset de ventas en: {path}")

    df = pd.read_csv(path)
    required_cols = {
        "month",
        "revenue_eur",
        "shipments_processed",
        "avg_revenue_per_shipment_eur",
        "market",
    }
    missing_cols = required_cols - set(df.columns)
    if missing_cols:
        raise ValueError(f"Faltan columnas requeridas en CSV: {sorted(missing_cols)}")

    df = df[df["market"].astype(str).str.strip().str.lower() == "consolidated"].copy()
    if df.empty:
        raise ValueError("El dataset no contiene filas con market == 'consolidated'.")

    df["month"] = pd.to_datetime(df["month"], errors="coerce")
    df["revenue_eur"] = pd.to_numeric(df["revenue_eur"], errors="coerce")
    df["shipments_processed"] = pd.to_numeric(df["shipments_processed"], errors="coerce")
    df["avg_revenue_per_shipment_eur"] = pd.to_numeric(
        df["avg_revenue_per_shipment_eur"], errors="coerce"
    )

    # Tratamiento explícito de nulos antes de entrenar (sin mirar filas futuras):
    # eliminamos registros sin fecha o target válido y aplicamos forward-fill causal en covariables.
    df = df.dropna(subset=["month", "revenue_eur"]).sort_values("month").reset_index(drop=True)
    for cov_col in ("shipments_processed", "avg_revenue_per_shipment_eur"):
        if df[cov_col].isna().any():
            df[cov_col] = df[cov_col].ffill().bfill()

    if (df["revenue_eur"] <= 0).any():
        raise ValueError("Todos los valores de revenue_eur deben ser estrictamente positivos.")

    expected_months = pd.date_range(df["month"].min(), df["month"].max(), freq="MS")
    if len(df) != len(expected_months) or not (df["month"].values == expected_months.values).all():
        raise ValueError(
            "La serie temporal tiene meses faltantes o duplicados; debe ser mensual continua."
        )

    return df


def build_causal_sales_features(df: pd.DataFrame) -> pd.DataFrame:
    """Construye features causales (lags >= 1, medias rodantes y calendario) sin fuga de futuro."""
    ordered = df.sort_values("month").reset_index(drop=True).copy()
    ordered["year"] = ordered["month"].dt.year
    ordered["month_num"] = ordered["month"].dt.month
    ordered["month_sin"] = np.sin(2.0 * np.pi * ordered["month_num"] / 12.0)
    ordered["month_cos"] = np.cos(2.0 * np.pi * ordered["month_num"] / 12.0)
    ordered["is_peak_nov_dec"] = ordered["month_num"].isin([11, 12]).astype(int)
    ordered["is_feb_dip"] = (ordered["month_num"] == 2).astype(int)

    # Lags causales estrictos de ingresos (solo meses pasados t-1, t-2, t-3, t-12)
    ordered["revenue_lag_1"] = ordered["revenue_eur"].shift(1)
    ordered["revenue_lag_2"] = ordered["revenue_eur"].shift(2)
    ordered["revenue_lag_3"] = ordered["revenue_eur"].shift(3)
    ordered["revenue_lag_12"] = ordered["revenue_eur"].shift(12)

    # Estadísticas rodantes desplazadas 1 mes para garantizar cero fuga del mes objetivo t
    shifted_rev = ordered["revenue_eur"].shift(1)
    ordered["revenue_rolling_mean_3"] = shifted_rev.rolling(window=3, min_periods=3).mean()
    ordered["revenue_rolling_std_3"] = shifted_rev.rolling(window=3, min_periods=3).std(ddof=0)
    ordered["revenue_rolling_mean_12"] = shifted_rev.rolling(window=12, min_periods=12).mean()

    # Lags operacionales y mezcla aproximada 60% Los Ángeles / 40% Zaragoza (del BRIEFING)
    ordered["shipments_lag_1"] = ordered["shipments_processed"].shift(1)
    ordered["shipments_lag_12"] = ordered["shipments_processed"].shift(12)
    ordered["avg_rev_per_shipment_lag_1"] = ordered["avg_revenue_per_shipment_eur"].shift(1)
    ordered["la_est_shipments_lag_1"] = ordered["shipments_lag_1"] * 0.60
    ordered["zaragoza_est_shipments_lag_1"] = ordered["shipments_lag_1"] * 0.40
    ordered["trailing_momentum_ratio"] = (
        ordered["revenue_lag_1"] / ordered["revenue_rolling_mean_12"]
    )
    prior_recent_3m = (
        ordered["revenue_eur"].shift(1)
        + ordered["revenue_eur"].shift(2)
        + ordered["revenue_eur"].shift(3)
    )
    prior_prev_3m = (
        ordered["revenue_eur"].shift(13)
        + ordered["revenue_eur"].shift(14)
        + ordered["revenue_eur"].shift(15)
    )
    ordered["prior_year_3m_yoy_ratio"] = prior_recent_3m / prior_prev_3m

    # Objetivo interno estacionario para que los árboles puedan extrapolar tendencia anual (~6%)
    ordered["yoy_growth_ratio"] = ordered["revenue_eur"] / ordered["revenue_lag_12"]

    featured = ordered.dropna(subset=FEATURE_COLUMNS + ["yoy_growth_ratio"]).reset_index(drop=True)
    return featured


def split_train_test_by_years(
    df: pd.DataFrame,
    *,
    raw_min_year: int | None = None,
    train_years: int = TRAIN_YEARS,
    test_years: int = TEST_YEARS,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Divide cronológicamente en primeros `train_years` años vs `test_years` años recientes."""
    if "month" not in df.columns:
        raise ValueError("El DataFrame debe incluir la columna 'month'.")

    months = pd.to_datetime(df["month"])
    years = months.dt.year
    start_year = int(raw_min_year if raw_min_year is not None else years.min())
    max_year = int(years.max())
    expected_total_years = max_year - start_year + 1
    if expected_total_years < train_years + test_years:
        raise ValueError(
            f"Se requieren al menos {train_years + test_years} años para el split {train_years}/{test_years}, encontrados {expected_total_years}."
        )

    cutoff_year = start_year + train_years  # Ej.: 2016 + 8 = 2024
    train_df = df[years < cutoff_year].copy().reset_index(drop=True)
    test_df = df[years >= cutoff_year].copy().reset_index(drop=True)

    actual_test_years = int(pd.to_datetime(test_df["month"]).dt.year.nunique())
    if actual_test_years != test_years:
        raise ValueError(
            f"El conjunto de prueba debe cubrir exactamente {test_years} años recientes (encontrados {actual_test_years})."
        )
    if train_df.empty or test_df.empty:
        raise ValueError("El split produjo un conjunto vacío de entrenamiento o prueba.")

    return train_df, test_df


def compute_psi(expected: np.ndarray, actual: np.ndarray, bins: int = 5) -> float:
    """Population Stability Index (PSI) con suavizado de Laplace para muestras pequeñas."""
    exp_arr = np.asarray(expected, dtype=float)
    act_arr = np.asarray(actual, dtype=float)
    quantiles = np.linspace(0.0, 1.0, bins + 1)
    edges = np.quantile(exp_arr, quantiles)
    edges[0] = -np.inf
    edges[-1] = np.inf
    edges = np.unique(edges)
    if len(edges) < 3:
        return 0.0

    num_bins = len(edges) - 1
    exp_counts, _ = np.histogram(exp_arr, bins=edges)
    act_counts, _ = np.histogram(act_arr, bins=edges)
    # Suavizado 0.5 evita distorsiones por bins vacíos cuando N_test=24
    exp_pct = (exp_counts + 0.5) / (len(exp_arr) + 0.5 * num_bins)
    act_pct = (act_counts + 0.5) / (len(act_arr) + 0.5 * num_bins)
    return float(np.sum((act_pct - exp_pct) * np.log(act_pct / exp_pct)))


def compute_normalized_gini(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Coeficiente Gini normalizado para regresión (capacidad de ordenamiento alto vs bajo)."""
    y_t = np.asarray(y_true, dtype=float)
    y_p = np.asarray(y_pred, dtype=float)

    def _raw_gini(actual: np.ndarray, by_score: np.ndarray) -> float:
        order = np.lexsort((np.arange(len(actual)), -by_score))
        sorted_actual = actual[order]
        total = float(sorted_actual.sum())
        if total <= 0:
            return 0.0
        n = len(sorted_actual)
        cum_vals = np.cumsum(sorted_actual) / total
        lorentz = cum_vals.sum() / n
        null_model = (n + 1) / (2 * n)
        return float(lorentz - null_model)

    ideal = _raw_gini(y_t, y_t)
    if ideal == 0.0:
        return 0.0
    return float(_raw_gini(y_t, y_p) / ideal)


def compute_regression_metrics(
    *,
    y_train_revenue: np.ndarray,
    y_test_revenue: np.ndarray,
    y_pred_test_revenue: np.ndarray,
    y_train_pred_growth: np.ndarray,
    y_pred_test_growth: np.ndarray,
) -> dict[str, float]:
    """Calcula MSE, PSI, Gini y K2 Score (junto a métricas interpretables para Finanzas)."""
    residuals = y_test_revenue - y_pred_test_revenue
    mse_val = float(mean_squared_error(y_test_revenue, y_pred_test_revenue))
    rmse_val = float(np.sqrt(mse_val))
    mae_val = float(mean_absolute_error(y_test_revenue, y_pred_test_revenue))
    mean_rev = float(np.mean(y_test_revenue))
    rmse_pct = float((rmse_val / mean_rev) * 100.0) if mean_rev > 0 else 0.0
    mae_pct = float((mae_val / mean_rev) * 100.0) if mean_rev > 0 else 0.0
    mape_pct = float(np.mean(np.abs(residuals / y_test_revenue)) * 100.0)
    mse_pct_ratio = float((mse_val / (mean_rev ** 2)) * 100.0) if mean_rev > 0 else 0.0

    r2_val = float(r2_score(y_test_revenue, y_pred_test_revenue))
    gini_val = compute_normalized_gini(y_test_revenue, y_pred_test_revenue)
    psi_rev = compute_psi(y_train_revenue, y_pred_test_revenue, bins=5)
    psi_growth = compute_psi(y_train_pred_growth, y_pred_test_growth, bins=5)

    k2_stat, k2_pvalue = normaltest(residuals)

    return {
        "mse_eur2": round(mse_val, 2),
        "rmse_eur": round(rmse_val, 2),
        "mae_eur": round(mae_val, 2),
        "mean_test_revenue_eur": round(mean_rev, 2),
        "rmse_pct_of_mean_revenue": round(rmse_pct, 2),
        "mae_pct_of_mean_revenue": round(mae_pct, 2),
        "mape_pct": round(mape_pct, 2),
        "mse_pct_of_squared_mean_revenue": round(mse_pct_ratio, 4),
        "psi_revenue_level": round(psi_rev, 4),
        "psi_yoy_growth": round(psi_growth, 4),
        "gini": round(gini_val, 4),
        "k2_score": round(r2_val, 4),
        "r2_score": round(r2_val, 4),
        "dagostino_k2_stat": round(float(k2_stat), 4),
        "dagostino_k2_pvalue": round(float(k2_pvalue), 4),
    }


def train_and_evaluate_sales_model(
    csv_path: Path | str = DEFAULT_SALES_CSV_PATH,
    *,
    random_state: int = RANDOM_STATE,
) -> dict[str, Any]:
    """Entrena Random Forest sobre los primeros 8 años y evalúa sobre los últimos 2 años."""
    raw_df = load_and_validate_sales_data(csv_path)
    raw_min_year = int(raw_df["month"].dt.year.min())
    featured_df = build_causal_sales_features(raw_df)

    train_df, test_df = split_train_test_by_years(
        featured_df,
        raw_min_year=raw_min_year,
        train_years=TRAIN_YEARS,
        test_years=TEST_YEARS,
    )

    X_train = train_df[FEATURE_COLUMNS].to_numpy(dtype=float)
    y_train_growth = train_df["yoy_growth_ratio"].to_numpy(dtype=float)
    X_test = test_df[FEATURE_COLUMNS].to_numpy(dtype=float)

    # Pipeline con StandardScaler ajustado SOLO en train -> cero fuga hacia test
    model = Pipeline(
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
    model.fit(X_train, y_train_growth)

    # Predicciones puntuales y variabilidad individual por árbol sobre los 2 años de prueba
    scaler: StandardScaler = model.named_steps["scaler"]
    rf: RandomForestRegressor = model.named_steps["regressor"]
    y_train_pred_growth = model.predict(X_train)
    X_test_scaled = scaler.transform(X_test)
    tree_growth_preds = np.vstack([tree.predict(X_test_scaled) for tree in rf.estimators_])

    base_lag_12_test = test_df["revenue_lag_12"].to_numpy(dtype=float)
    tree_revenue_preds = tree_growth_preds * base_lag_12_test[None, :]

    y_pred_growth = tree_growth_preds.mean(axis=0)
    y_pred_revenue = tree_revenue_preds.mean(axis=0)
    y_pred_std = tree_revenue_preds.std(axis=0, ddof=1)
    y_pred_p10 = np.percentile(tree_revenue_preds, 10, axis=0)
    y_pred_p90 = np.percentile(tree_revenue_preds, 90, axis=0)

    metrics = compute_regression_metrics(
        y_train_revenue=train_df["revenue_eur"].to_numpy(dtype=float),
        y_test_revenue=test_df["revenue_eur"].to_numpy(dtype=float),
        y_pred_test_revenue=y_pred_revenue,
        y_train_pred_growth=y_train_pred_growth,
        y_pred_test_growth=y_pred_growth,
    )

    predictions_df = test_df[["month", "revenue_eur", "shipments_processed", "revenue_lag_12"]].copy()
    predictions_df["predicted_revenue_eur"] = np.round(y_pred_revenue, 2)
    predictions_df["prediction_std_eur"] = np.round(y_pred_std, 2)
    predictions_df["prediction_p10_eur"] = np.round(y_pred_p10, 2)
    predictions_df["prediction_p90_eur"] = np.round(y_pred_p90, 2)
    predictions_df["residual_eur"] = np.round(
        predictions_df["revenue_eur"] - predictions_df["predicted_revenue_eur"], 2
    )
    predictions_df["abs_error_pct"] = np.round(
        np.abs(predictions_df["residual_eur"]) / predictions_df["revenue_eur"] * 100.0,
        2,
    )

    importances = dict(
        sorted(
            zip(FEATURE_COLUMNS, [round(float(v), 4) for v in rf.feature_importances_]),
            key=lambda kv: kv[1],
            reverse=True,
        )
    )

    return {
        "algorithm": "RandomForestRegressor",
        "random_state": random_state,
        "raw_rows": int(len(raw_df)),
        "train_rows": int(len(train_df)),
        "test_rows": int(len(test_df)),
        "train_period": f"{train_df['month'].min().strftime('%Y-%m')} .. {train_df['month'].max().strftime('%Y-%m')}",
        "test_period": f"{test_df['month'].min().strftime('%Y-%m')} .. {test_df['month'].max().strftime('%Y-%m')}",
        "metrics": metrics,
        "feature_importances": importances,
        "raw_df": raw_df,
        "train_df": train_df,
        "test_df": test_df,
        "predictions_df": predictions_df,
        "model": model,
    }
