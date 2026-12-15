# TrackFlow — Modelo de Predicción Mensual de Ventas (`scripts/train_sales_forecast.py`)

## 1. Justificación del algoritmo: Random Forest vs XGBoost
Se eligió **`RandomForestRegressor`** (`scikit-learn`, 300 árboles, `max_depth=8`, `min_samples_leaf=2`, `random_state=42`) sobre XGBoost por tres criterios alineados con el negocio de TrackFlow:

1. **Tamaño de datos (120 meses / ~81 filas efectivas de entrenamiento):** En series mensuales cortas (< 100 muestras), el boosting secuencial de XGBoost ajusta los residuos iterativamente y tiende a sobreajustar fluctuaciones aleatorias (±5%) si no se realiza un tuning exhaustivo. Random Forest promedia árboles independientes entrenados con *bootstrap* y reduce varianza sin sobreajuste.
2. **Necesidad de explicabilidad (RFI de Finanzas y CEO Thomas):** Finanzas requiere entender por qué varía el pronóstico mensual (estacionalidad Black Friday en noviembre–diciembre, caída en febrero y momentum reciente) sin percibir el modelo como una caja negra. Random Forest expone directamente importancias de variables y permite obtener de forma nativa un **intervalo de variabilidad (`P10–P90`)** a partir de la dispersión entre sus 300 árboles.
3. **Extrapolación causal de tendencia:** Los árboles de decisión no extrapolan niveles de ingresos por encima del máximo histórico (2023). Por ello el modelo predice el **factor de crecimiento interanual causal** (`revenue_t / revenue_{t-12}`) escalado con `StandardScaler` ajustado **solo en train (`2016–2023`)**, reconstruyendo $\hat{y}_t = \text{revenue}_{t-12} \times \hat{g}_t$ para los 2 años de comprobación (`2024–2025`) sin fuga de datos.

## 2. Qué mide cada métrica y por qué un MSE bajo no basta por sí solo
Evaluación ejecutada exclusivamente sobre los **2 años más recientes (`2024-01` .. `2025-12`, 24 meses nunca vistos)**:

| Métrica | Valor en Test (`2024–2025`) | Qué mide y lectura para Finanzas |
|---|---|---|
| **MSE** | `3,771,138,372.43 EUR²` | Promedio de los errores al cuadrado; penaliza desviaciones fuertes. En términos legibles equivale a un **RMSE de €61,409.60** (**4.73%** del ingreso mensual medio de €1,299,073) y **MAE de 3.80%** (`MAPE = 3.93%`). |
| **Gini** | `0.8707` | Capacidad de ordenamiento entre meses altos y bajos: confirma que el modelo separa con nitidez una temporada baja normal (febrero) de los picos de noviembre–diciembre para detectar caídas atípicas. |
| **K2 / R² Score** | `0.8712` *(D'Agostino $K^2 = 0.3800$, $p = 0.8270$)* | El modelo explica el **87.12%** de la variabilidad mensual de los ingresos en 2024–2025, y los residuos superan el test de normalidad $K^2$ ($p = 0.827$), respaldando los intervalos de confianza. |
| **PSI** | `2.2304` *(nivel EUR)* / `1.6721` *(YoY)* | Mide el cambio poblacional (*drift*) entre el periodo de entrenamiento y prueba. El PSI elevado en nivel de ingresos refleja el crecimiento anual sostenido (+3% a +9%/año) que lleva los ingresos medios de ~€0.98M (2016–2023) a ~€1.30M (2024–2025), confirmando que el modelo debe predecir tasas de crecimiento y monitorear cambios de mezcla US/España (~60/40). |

### ¿Por qué un MSE bajo no es suficiente por sí solo?
1. **Unidades cuadráticas opacas:** Reportar `EUR²` no le dice a Finanzas si el desvío es aceptable operativamente; por eso se traduce a **RMSE (`4.73%`)** y **MAE (`3.80%`)** sobre la facturación media mensual.
2. **Ceguera ante el ordenamiento temporal:** Un modelo puede obtener MSE moderado acertando el nivel promedio pero fallando en distinguir cuándo llega el pico navideño o una caída anormal en febrero (**Gini** detecta esto).
3. **Ceguera ante cambios de régimen (*drift*):** El MSE no advierte si la distribución comercial cambió respecto al pasado (por ejemplo, expansión en Los Ángeles vs Zaragoza); el **PSI** alerta cuándo el historial de entrenamiento dejó de representar el volumen actual.
4. **No garantiza buena explicación de varianza ni residuos simétricos:** Un MSE pequeño en valores absolutos puede ocultar sesgos sistemáticos o cola larga si no se contrasta con **$R^2$ / $K^2$**.

## 3. Predicción vs Realidad con Rango de Variabilidad (`2024–2025`)
![TrackFlow Sales Forecast Uncertainty](./assets/sales_forecast_uncertainty.png)

## 4. Cómo ejecutar y probar
```bash
# Entrenar modelo, calcular métricas y regenerar gráfica
python scripts/train_sales_forecast.py

# Validar split 8 años / 2 años y ausencia de data leakage
python -m pytest tests/pipelines/test_sales_forecast.py -v
```
