# Evaluación Técnica Formal — Modelo de Pronóstico de Ventas TrackFlow

**Ticket:** Evaluación de un Modelo de Regresión (aprobación técnica previa a staging)  
**Dataset oficial:** `data/raw/trackflow_sales.csv` (`market == "consolidated"`, 120 meses: `2016-01` a `2025-12`)  
**Split temporal auditado:** 8 años de entrenamiento (`2016–2023`, 81 meses efectivos tras lags de 15 meses) / 2 años de prueba (*holdout* `2024–2025`, 24 meses nunca vistos)  
**Modelo evaluado:** `Pipeline(StandardScaler → RandomForestRegressor(n_estimators=300, max_depth=8, min_samples_leaf=2, random_state=42))` sobre objetivo causal `yoy_growth_ratio` reconstruido a `revenue_eur`.

---

## 1. Diagnóstico Ejecutivo (Veredicto)

**Diagnóstico explícito: OVERFITTING MODERADO (alta varianza respecto al tamaño de muestra).**

El modelo **no presenta underfitting** (ajusta la serie histórica con RMSE de €18,958 en CV y €23,942 en train completo, apenas ~2.4% del ingreso medio de entrenamiento `€1,010,115`), pero **sí muestra sobreajuste moderado y variabilidad sensible entre periodos de entrenamiento**:
1. **Brecha amplia y persistente en la Curva de Aprendizaje:** Al crecer el set de entrenamiento de 16 a 63 meses (`data/eval/learning_curve_sales.png`), el error de entrenamiento se mantiene muy bajo (`RMSE €15.5k → €21.5k`; `MAE €11.9k → €17.1k`), mientras el error de validación temporal oscila arriba sin cerrar la brecha (`RMSE €57.7k–€74.8k`; brecha constante de **~€45k–€53k**).
2. **Brecha > 3.2× en Validación Cruzada Temporal (`TimeSeriesSplit`, 5 folds):**
   - **Train RMSE:** `€18,958.42 ± €2,588.69` vs **Val RMSE:** **`€62,383.07 ± €15,484.14`** (**3.29×** mayor).
   - **Train MAE:** `€14,932.90 ± €2,073.43` vs **Val MAE:** **`€51,260.15 ± €13,230.26`** (**3.43×** mayor).
3. **Estabilidad entre porciones de datos:** La desviación estándar de validación (`± €15,484` en RMSE, oscilando desde `€49,510` en Fold 2 hasta `€88,427` en Fold 5) confirma que cambiar la ventana de entrenamiento altera de forma apreciable el desempeño fuera de muestra, señal típica de árboles profundos (`max_depth=8`, `min_samples_leaf=2`) ajustando ruido local (`±5%`) sobre una muestra mensual pequeña (< 85 filas).

---

## 2. Validación Cruzada Temporal (`TimeSeriesSplit`, 5 folds sin fuga de lags)

En cada fold se garantiza orden cronológico estricto (`max(train_idx) < min(val_idx)`, sin barajar) y **aislamiento total de lags/rolling**: las features de entrenamiento del fold $k$ se calculan viendo únicamente filas hasta el límite superior de entrenamiento de ese fold (ninguna observación futura de validación ni de `2024–2025` entra en `build_causal_sales_features`).

| Fold | Entrenamiento (filas) | Validación (filas) | Train MAE (EUR) | Val MAE (EUR) | Train RMSE (EUR) | Val RMSE (EUR) |
|---|---|---|---:|---:|---:|---:|
| Fold 1 | `2017-04..2018-07` (16) | `2018-08..2019-08` (13) | €11,899.02 | €47,510.27 | €15,467.08 | €61,497.54 |
| Fold 2 | `2017-04..2019-08` (29) | `2019-09..2020-09` (13) | €14,203.11 | €40,261.97 | €17,229.10 | €49,510.33 |
| Fold 3 | `2017-04..2020-09` (42) | `2020-10..2021-10` (13) | €15,217.56 | €44,021.18 | €19,697.81 | €51,836.38 |
| Fold 4 | `2017-04..2021-10` (55) | `2021-11..2022-11` (13) | €15,857.42 | €50,613.86 | €20,478.60 | €60,644.57 |
| Fold 5 | `2017-04..2022-11` (68) | `2022-12..2023-12` (13) | €17,487.41 | €73,893.45 | €21,919.51 | €88,426.52 |
| **Media ± Std** | — | — | **€14,932.90 ± €2,073.43** | **€51,260.15 ± €13,230.26** | **€18,958.42 ± €2,588.69** | **€62,383.07 ± €15,484.14** |

- **Holdout final 2024–2025 (24 meses):** `Train MAE = €19,258.92` vs `Test MAE = €49,366.04` | `Train RMSE = €23,941.60` vs `Test RMSE = €61,409.60` (sobre ingreso medio de prueba `€1,299,073.05`).

---

## 3. Curva de Aprendizaje e Interpretación

![Curvas de Aprendizaje TrackFlow](./learning_curve_sales.png)

- **Observación cuantitativa:** Entre `train_size = 16` (`2018-07`) y `train_size = 63` (`2022-06`) evaluando sobre un bloque temporal posterior fijo (`18` meses hasta `2023-12`), el `Train RMSE` sube suavemente de `€15,467` a `€21,516` mientras el `Val RMSE` permanece alto entre `€57,659` y `€74,832` (terminando en `€74,832` en `train_size = 63`).
- **Conclusión diagnóstica:** Las dos curvas **no convergen en un error bajo**; la separación amplia entre entrenamiento bajo y validación alta demuestra **overfitting moderado** causado por árboles demasiado flexibles para una serie mensual de 81 filas y 18 features parcialmente colineales.

---

## 4. Selección de Métrica Principal según el Costo de Negocio de TrackFlow

De acuerdo con `trackflow-BRIEFING.es.md`, TrackFlow gestiona inventarios y última milla en Los Ángeles (~60% del volumen) y Zaragoza (~40%) para marcas e-commerce con picos estacionales críticos en **noviembre–diciembre (+25% a +35% por Black Friday y Navidad)** y valles en **febrero (-10% a -15%)**:

- **¿Qué error cuesta más a TrackFlow?** **Subestimar picos o cometer errores grandes en meses críticos** deja a Ana (Almacén, ~70 operarios) sin personal suficiente y a Carlos (Carriers: UPS, FedEx, MRW, SEUR) sin capacidad contratada, provocando retrasos de entrega, penalizaciones de SLA y pérdida de renovaciones anuales de marcas cliente. Por otro lado, sobrestimar drásticamente inmoviliza turnos temporales y presupuesto de carriers.
- **Comparación MAE vs RMSE:**
  - **`MAE` (`€51,260` en CV / `€49,366` en holdout):** Pondera linealmente cada error mensual en euros. Es muy útil para Finanzas como lectura intuitiva del desvío típico medio (`~3.8%`), pero trata un desvío moderado igual que varios desvíos pequeños.
  - **`RMSE` (`€62,383` en CV / `€61,410` en holdout):** Eleva al cuadrado las desviaciones antes de promediar, penalizando con fuerza los errores grandes en meses de alta sensibilidad operacional (como Black Friday en el Fold 5, donde `Val RMSE` sube a `€88,427`).
- **Elección:** Se adopta **RMSE como métrica principal de riesgo operacional** para aprobar paso a staging (protege contra fallos severos en meses pico) y **MAE como métrica complementaria de comunicación financiera**.

---

## 5. Acción Correctiva Concreta (antes de promover a staging)

En lugar de recomendaciones genéricas como "agregar más datos" (inviable a corto plazo en datos mensuales históricos de 10 años) o "aumentar la complejidad" (que empeoraría el overfitting):

1. **Regularización estructural del `RandomForestRegressor`:**
   - Reducir `max_depth` de `8` a **`4` o `5`** y aumentar `min_samples_leaf` de `2` a **`5` o `6`** para impedir que hojas individuales memoricen pares de meses con ruido aleatorio (`±5%`).
   - Restringir `max_features="sqrt"` (en lugar de `1.0`) para descorrelacionar los árboles y reducir la varianza entre folds (`std` de `€15.5k`).
2. **Poda de features colineales redundantes:**
   - Eliminar de `FEATURE_COLUMNS` los múltiplos lineales exactos de `shipments_lag_1` (`la_est_shipments_lag_1` = `0.60 * x` y `zaragoza_est_shipments_lag_1` = `0.40 * x`) y evaluar con el mismo `TimeSeriesSplit` de 5 folds que la brecha `Val RMSE − Train RMSE` descienda significativamente antes de promover a *staging*.
