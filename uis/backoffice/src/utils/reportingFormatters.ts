import { fetchWithAuth } from './api';

export type WarehouseCode = 'los_angeles' | 'zaragoza';

export interface WeeklyWarehouseClientEntry {
  warehouse: WarehouseCode;
  client_id: string;
  inbound_units_count: number;
  outbound_orders_count: number;
  stockout_events_count: number;
  discrepancy_events_count: number;
  discrepancy_rate: number;
}

export interface WeeklyWarehouseClientPerformancePayload {
  week_start: string;
  entries: WeeklyWarehouseClientEntry[];
}

export interface PipelineRunMetadataPayload {
  run_id: string;
  pipeline_name: string;
  target_week_start: string;
  window_start_utc: string | null;
  window_end_utc: string | null;
  started_at: string | null;
  finished_at: string | null;
  status: 'RUNNING' | 'COMPLETED' | 'FAILED' | 'SKIPPED_LOCKED';
  current_phase: string;
  records_extracted: number;
  records_deduplicated: number;
  rows_upserted: number;
  triggered_by: string;
  error_detail: Record<string, unknown> | null;
}

export interface PipelineRunAcceptedPayload {
  task_id: string;
  status: 'pending';
  pipeline_name: string;
  target_week_start: string | null;
  triggered_by: string;
  message: string;
}

export interface TaskStatusPayload<TResult = PipelineRunMetadataPayload> {
  task_id: string;
  status: 'pending' | 'started' | 'success' | 'failure';
  result: TResult | null;
  error: string | null;
}

export interface BusinessKpiSummary {
  totalInboundUnits: number;
  totalOutboundOrders: number;
  totalStockoutEvents: number;
  totalDiscrepancyEvents: number;
  overallDiscrepancyRate: number;
  clientsWithAlerts: number;
}

const WAREHOUSE_LABELS: Record<string, string> = {
  los_angeles: 'Los Ángeles (EE. UU.)',
  zaragoza: 'Zaragoza (España)',
};

const CLIENT_LABELS: Record<string, string> = {
  boreal_athletics: 'Boreal Athletics',
  kova_electronics: 'Kova Electronics',
  lumiere_beauty: 'Lumière Beauty',
};

const SPANISH_MONTHS = [
  'ene',
  'feb',
  'mar',
  'abr',
  'may',
  'jun',
  'jul',
  'ago',
  'sep',
  'oct',
  'nov',
  'dic',
];

/** Convierte el identificador interno del almacén a un nombre legible para dirección. */
export function formatWarehouseLabel(warehouse: string): string {
  const normalized = warehouse.trim().toLowerCase();
  return WAREHOUSE_LABELS[normalized] ?? warehouse;
}

/** Convierte un slug de cliente (`boreal_athletics`, `fashion-co`) en nombre comercial legible. */
export function formatClientLabel(clientId: string): string {
  const cleaned = clientId.trim();
  if (!cleaned) return 'Cliente sin identificar';
  const mapped = CLIENT_LABELS[cleaned.toLowerCase()];
  if (mapped) return mapped;
  return cleaned
    .split(/[_-]+/)
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(' ');
}

/** Formatea una fecha ISO (`YYYY-MM-DD`) como `30 nov 2026`. */
export function formatShortSpanishDate(isoDate: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(isoDate.trim());
  if (!match) return isoDate;
  const year = Number(match[1]);
  const monthIdx = Number(match[2]) - 1;
  const day = Number(match[3]);
  const monthName = SPANISH_MONTHS[monthIdx] ?? match[2];
  return `${day} ${monthName} ${year}`;
}

/** Calcula el rango completo de la semana ISO (lunes a domingo) a partir de `week_start`. */
export function formatIsoWeekPeriod(weekStartIso: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(weekStartIso.trim());
  if (!match) return weekStartIso;
  const startUtc = new Date(
    Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])),
  );
  const endUtc = new Date(startUtc.getTime() + 6 * 24 * 60 * 60 * 1000);
  const endIso = endUtc.toISOString().slice(0, 10);
  return `Semana del ${formatShortSpanishDate(weekStartIso)} al ${formatShortSpanishDate(endIso)}`;
}

/** Formatea una proporción (`0.002` o `0.25`) como porcentaje legible (`0,20 %` / `25,0 %`). */
export function formatDiscrepancyPercentage(rate: number): string {
  const pct = Number.isFinite(rate) ? Math.max(0, rate * 100) : 0;
  const decimals = pct > 0 && pct < 1 ? 2 : 1;
  return `${pct.toFixed(decimals).replace('.', ',')} %`;
}

/** Formatea una marca de tiempo ISO UTC para el indicador de frescura del reporte. */
export function formatFreshnessTimestamp(isoTimestamp: string | null): string {
  if (!isoTimestamp) return 'Sin registro de actualización';
  const parsed = new Date(isoTimestamp);
  if (Number.isNaN(parsed.getTime())) return isoTimestamp;
  return parsed.toLocaleString('es-ES', {
    dateStyle: 'medium',
    timeStyle: 'short',
    timeZone: 'UTC',
  }) + ' UTC';
}

/** Resume los 4 KPIs oficiales sobre las filas visibles de almacén y cliente. */
export function summarizeBusinessKpis(
  entries: WeeklyWarehouseClientEntry[],
): BusinessKpiSummary {
  let totalInboundUnits = 0;
  let totalOutboundOrders = 0;
  let totalStockoutEvents = 0;
  let totalDiscrepancyEvents = 0;
  let clientsWithAlerts = 0;

  for (const row of entries) {
    totalInboundUnits += row.inbound_units_count;
    totalOutboundOrders += row.outbound_orders_count;
    totalStockoutEvents += row.stockout_events_count;
    totalDiscrepancyEvents += row.discrepancy_events_count;
    if (row.stockout_events_count > 0 || row.discrepancy_rate > 0) {
      clientsWithAlerts += 1;
    }
  }

  const overallDiscrepancyRate =
    totalOutboundOrders > 0
      ? Number((totalDiscrepancyEvents / totalOutboundOrders).toFixed(6))
      : 0;

  return {
    totalInboundUnits,
    totalOutboundOrders,
    totalStockoutEvents,
    totalDiscrepancyEvents,
    overallDiscrepancyRate,
    clientsWithAlerts,
  };
}

/** Consulta los KPIs semanales en `GET /reporting/weekly-warehouse-client-performance`. */
export async function fetchWeeklyPerformance(
  weekStart?: string,
): Promise<WeeklyWarehouseClientPerformancePayload> {
  const qs = weekStart?.trim()
    ? `?week_start=${encodeURIComponent(weekStart.trim())}`
    : '';
  const response = await fetchWithAuth(
    `/reporting/weekly-warehouse-client-performance${qs}`,
  );
  if (!response.ok) {
    const errBody = (await response.json().catch(() => ({}))) as { detail?: string };
    throw new Error(
      errBody.detail ??
        `No se pudo cargar el reporte semanal de desempeño (HTTP ${response.status}).`,
    );
  }
  return (await response.json()) as WeeklyWarehouseClientPerformancePayload;
}

/** Consulta el estado de la última actualización en `GET /reporting/pipeline-runs/latest`. */
export async function fetchLatestPipelineRun(): Promise<PipelineRunMetadataPayload | null> {
  const response = await fetchWithAuth('/reporting/pipeline-runs/latest');
  if (response.status === 404) {
    return null;
  }
  if (!response.ok) {
    return null;
  }
  return (await response.json()) as PipelineRunMetadataPayload;
}

/** Solicita un recálculo asíncrono de la semana seleccionada vía `POST /reporting/pipeline-runs` (202 Accepted). */
export async function triggerWeeklyPipelineRun(
  weekStart?: string,
): Promise<PipelineRunAcceptedPayload> {
  const body = weekStart?.trim() ? { week_start: weekStart.trim() } : {};
  const response = await fetchWithAuth('/reporting/pipeline-runs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    const errBody = (await response.json().catch(() => ({}))) as { detail?: string };
    throw new Error(
      errBody.detail ??
        `No se pudo actualizar el reporte semanal (HTTP ${response.status}).`,
    );
  }
  return (await response.json()) as PipelineRunAcceptedPayload;
}

/** Consulta el estado de una tarea Celery en `GET /tasks/{task_id}`. */
export async function fetchTaskStatus(
  taskId: string,
): Promise<TaskStatusPayload<PipelineRunMetadataPayload>> {
  const response = await fetchWithAuth(`/tasks/${encodeURIComponent(taskId)}`);
  if (!response.ok) {
    const errBody = (await response.json().catch(() => ({}))) as { detail?: string };
    throw new Error(
      errBody.detail ?? `No se pudo consultar el estado de la tarea (HTTP ${response.status}).`,
    );
  }
  return (await response.json()) as TaskStatusPayload<PipelineRunMetadataPayload>;
}

/** Sondea `GET /tasks/{task_id}` hasta completar o fallar en el worker Celery. */
export async function waitForPipelineTask(
  taskId: string,
  options: { intervalMs?: number; maxAttempts?: number } = {},
): Promise<TaskStatusPayload<PipelineRunMetadataPayload>> {
  const intervalMs = options.intervalMs ?? 1500;
  const maxAttempts = options.maxAttempts ?? 40;
  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    const snapshot = await fetchTaskStatus(taskId);
    if (snapshot.status === 'success' || snapshot.status === 'failure') {
      return snapshot;
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  throw new Error(
    `La tarea ${taskId} sigue en proceso en el worker Celery; puedes verificar su progreso en Flower.`,
  );
}
