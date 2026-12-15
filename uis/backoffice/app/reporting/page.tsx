'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import type { FormEvent, ReactElement } from 'react';

import { AuthGuard } from '@/src/components/AuthGuard';
import { Sidebar } from '@/src/components/Sidebar';
import { useAuth } from '@/src/contexts/AuthContext';
import {
  fetchLatestPipelineRun,
  fetchWeeklyPerformance,
  formatClientLabel,
  formatDiscrepancyPercentage,
  formatFreshnessTimestamp,
  formatIsoWeekPeriod,
  formatWarehouseLabel,
  summarizeBusinessKpis,
  triggerWeeklyPipelineRun,
  waitForPipelineTask,
} from '@/src/utils/reportingFormatters';
import type {
  PipelineRunMetadataPayload,
  WeeklyWarehouseClientPerformancePayload,
} from '@/src/utils/reportingFormatters';

type WarehouseFilter = 'all' | 'los_angeles' | 'zaragoza';

const STATUS_LABELS: Record<string, { label: string; style: string }> = {
  COMPLETED: {
    label: 'Actualizado',
    style: 'border-emerald-200 bg-emerald-50 text-emerald-800',
  },
  RUNNING: {
    label: 'En proceso',
    style: 'border-sky-200 bg-sky-50 text-sky-800',
  },
  FAILED: {
    label: 'Con incidencias',
    style: 'border-rose-200 bg-rose-50 text-rose-800',
  },
  SKIPPED_LOCKED: {
    label: 'En curso en otro proceso',
    style: 'border-amber-200 bg-amber-50 text-amber-800',
  },
};

function ExecutiveReportingDashboard(): ReactElement {
  const { user } = useAuth();
  const [report, setReport] = useState<WeeklyWarehouseClientPerformancePayload | null>(null);
  const [latestRun, setLatestRun] = useState<PipelineRunMetadataPayload | null>(null);
  const [selectedWeekInput, setSelectedWeekInput] = useState<string>('');
  const [appliedWeek, setAppliedWeek] = useState<string | undefined>(undefined);
  const [warehouseFilter, setWarehouseFilter] = useState<WarehouseFilter>('all');
  const [loading, setLoading] = useState<boolean>(true);
  const [refreshingPipeline, setRefreshingPipeline] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [actionMessage, setActionMessage] = useState<string | null>(null);

  const canTriggerRecalculation = user?.role === 'admin' || user?.role === 'manager';

  const loadDashboardData = useCallback(async (weekStart?: string): Promise<void> => {
    setLoading(true);
    setError(null);
    try {
      const [perfData, runData] = await Promise.all([
        fetchWeeklyPerformance(weekStart),
        fetchLatestPipelineRun(),
      ]);
      setReport(perfData);
      setLatestRun(runData);
      if (!weekStart && perfData.week_start) {
        setSelectedWeekInput(perfData.week_start);
      }
    } catch (err: unknown) {
      setError(
        err instanceof Error
          ? err.message
          : 'No se pudo cargar el Reporte Semanal de Desempeño.',
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadDashboardData(appliedWeek);
  }, [appliedWeek, loadDashboardData]);

  function handleWeekFilterSubmit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    setActionMessage(null);
    const cleaned = selectedWeekInput.trim();
    setAppliedWeek(cleaned || undefined);
  }

  function handleResetLatestWeek(): void {
    setActionMessage(null);
    setAppliedWeek(undefined);
  }

  async function handleRecalculateReport(): Promise<void> {
    setRefreshingPipeline(true);
    setError(null);
    setActionMessage(null);
    try {
      const targetWeek = appliedWeek ?? report?.week_start;
      const accepted = await triggerWeeklyPipelineRun(targetWeek);
      setActionMessage(
        `Tarea ${accepted.task_id} encolada en Redis — procesando en worker Celery...`,
      );
      const taskOutcome = await waitForPipelineTask(accepted.task_id);
      if (taskOutcome.status === 'failure') {
        throw new Error(
          taskOutcome.error ?? 'La tarea del pipeline falló durante su ejecución en segundo plano.',
        );
      }
      const runSummary = taskOutcome.result;
      const summaryWeek = runSummary?.target_week_start ?? accepted.target_week_start ?? targetWeek;
      const updatedCount = runSummary?.rows_upserted ?? 0;
      setActionMessage(
        `Reporte recalculado correctamente${summaryWeek ? ` para la semana ${summaryWeek}` : ''} (${updatedCount} cuentas actualizadas).`,
      );
      await loadDashboardData(summaryWeek);
    } catch (err: unknown) {
      setError(
        err instanceof Error
          ? err.message
          : 'No fue posible actualizar los datos semanales en este momento.',
      );
    } finally {
      setRefreshingPipeline(false);
    }
  }

  const visibleEntries = useMemo(() => {
    if (!report) return [];
    if (warehouseFilter === 'all') return report.entries;
    return report.entries.filter((entry) => entry.warehouse === warehouseFilter);
  }, [report, warehouseFilter]);

  const summary = useMemo(() => summarizeBusinessKpis(visibleEntries), [visibleEntries]);

  const maxInboundUnits = useMemo(
    () => Math.max(1, ...visibleEntries.map((item) => item.inbound_units_count)),
    [visibleEntries],
  );
  const maxOutboundOrders = useMemo(
    () => Math.max(1, ...visibleEntries.map((item) => item.outbound_orders_count)),
    [visibleEntries],
  );
  const maxStockoutEvents = useMemo(
    () => Math.max(1, ...visibleEntries.map((item) => item.stockout_events_count)),
    [visibleEntries],
  );
  const maxDiscrepancyRate = useMemo(
    () => Math.max(0.01, ...visibleEntries.map((item) => item.discrepancy_rate)),
    [visibleEntries],
  );

  const runBadge = latestRun
    ? (STATUS_LABELS[latestRun.status] ?? {
        label: latestRun.status,
        style: 'border-slate-200 bg-slate-100 text-slate-700',
      })
    : null;

  return (
    <div className="min-h-screen bg-slate-50 md:pl-64">
      <Sidebar />
      <main className="mx-auto max-w-7xl px-4 py-8 sm:px-6">
        <header className="mb-6 rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
          <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
            <div>
              <span className="text-xs font-bold uppercase tracking-wider text-emerald-700">
                Dirección y Operaciones de Almacén · TrackFlow
              </span>
              <h1 className="mt-1 text-2xl font-bold text-slate-900 sm:text-3xl">
                Reporte Semanal de Desempeño por Almacén y Cliente
              </h1>
              <p className="mt-1.5 max-w-3xl text-sm text-slate-600">
                Consolidado semanal de recepción de mercancía, capacidad de despacho, alertas tempranas
                de rotura de stock y precisión física de inventario por sede y marca cliente.
              </p>
            </div>

            <div className="flex flex-wrap items-center gap-2.5">
              {runBadge && latestRun && (
                <div className={`rounded-lg border px-3 py-2 text-xs ${runBadge.style}`}>
                  <div className="font-bold">Estado: {runBadge.label}</div>
                  <div className="mt-0.5 text-[11px] opacity-85">
                    Actualizado: {formatFreshnessTimestamp(latestRun.finished_at ?? latestRun.started_at)}
                  </div>
                </div>
              )}

              {canTriggerRecalculation && (
                <button
                  type="button"
                  onClick={() => void handleRecalculateReport()}
                  disabled={refreshingPipeline || loading}
                  className="rounded-lg bg-emerald-600 px-4 py-2.5 text-xs font-semibold text-white shadow-xs transition hover:bg-emerald-700 disabled:opacity-50"
                >
                  {refreshingPipeline ? 'Calculando semana...' : '↻ Actualizar reporte ahora'}
                </button>
              )}
            </div>
          </div>

          {report && (
            <div
              aria-label="Período del reporte semanal"
              className="mt-5 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-emerald-200 bg-emerald-50/70 px-4 py-3 text-sm text-emerald-950"
            >
              <div>
                <span className="font-bold text-emerald-900">Período cubierto: </span>
                <span className="font-medium">{formatIsoWeekPeriod(report.week_start)}</span>
              </div>
              <span className="rounded-full bg-white px-3 py-1 text-xs font-semibold text-emerald-800 shadow-2xs">
                Inicio de semana ISO: {report.week_start}
              </span>
            </div>
          )}

          <div className="mt-4 flex flex-wrap items-end justify-between gap-4 border-t border-slate-100 pt-4">
            <form onSubmit={handleWeekFilterSubmit} className="flex flex-wrap items-end gap-3">
              <div>
                <label
                  htmlFor="reporting-week-start"
                  className="mb-1 block text-xs font-semibold text-slate-700"
                >
                  Consultar otra semana
                </label>
                <input
                  id="reporting-week-start"
                  type="date"
                  value={selectedWeekInput}
                  onChange={(e) => setSelectedWeekInput(e.target.value)}
                  className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900"
                />
              </div>
              <button
                type="submit"
                disabled={loading}
                className="rounded-lg bg-slate-900 px-4 py-2 text-xs font-semibold text-white transition hover:bg-slate-800 disabled:opacity-50"
              >
                Ver semana
              </button>
              {appliedWeek && (
                <button
                  type="button"
                  onClick={handleResetLatestWeek}
                  className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-100"
                >
                  Última semana disponible
                </button>
              )}
            </form>

            <div className="flex items-center gap-2" role="group" aria-label="Filtrar por almacén">
              <span className="text-xs font-semibold text-slate-600">Almacén:</span>
              {(
                [
                  { id: 'all', label: 'Todos' },
                  { id: 'los_angeles', label: 'Los Ángeles (EE. UU.)' },
                  { id: 'zaragoza', label: 'Zaragoza (España)' },
                ] as const
              ).map((option) => (
                <button
                  key={option.id}
                  type="button"
                  onClick={() => setWarehouseFilter(option.id)}
                  className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                    warehouseFilter === option.id
                      ? 'bg-slate-900 text-white'
                      : 'border border-slate-200 bg-white text-slate-700 hover:bg-slate-100'
                  }`}
                >
                  {option.label}
                </button>
              ))}
            </div>
          </div>
        </header>

        {actionMessage && (
          <div
            role="status"
            className="mb-6 rounded-xl border-l-4 border-emerald-600 bg-emerald-50 p-4 text-sm text-emerald-950"
          >
            {actionMessage}
          </div>
        )}

        {error && (
          <div
            role="alert"
            className="mb-6 rounded-xl border-l-4 border-rose-600 bg-rose-50 p-4 text-sm text-rose-900"
          >
            <p className="font-bold">No se pudieron cargar los indicadores de negocio</p>
            <p className="mt-1">{error}</p>
          </div>
        )}

        {loading ? (
          <div className="rounded-2xl border border-slate-200 bg-white p-12 text-center text-sm text-slate-500">
            Cargando indicadores semanales de almacenes y clientes...
          </div>
        ) : !report || visibleEntries.length === 0 ? (
          <div className="rounded-2xl border border-slate-200 bg-white p-12 text-center">
            <h2 className="text-base font-bold text-slate-800">
              No hay movimientos registrados para el período seleccionado
            </h2>
            <p className="mt-1.5 text-sm text-slate-500">
              Prueba seleccionando otra semana o cambiando el filtro de almacén.
            </p>
          </div>
        ) : (
          <div className="space-y-6">
            {/* Tarjetas resumen con los 4 KPIs exactos del BRIEFING */}
            <section aria-label="Resumen ejecutivo de los 4 KPIs">
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
                <article className="rounded-2xl border border-slate-200 bg-white p-5 shadow-xs">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-bold uppercase tracking-wider text-emerald-700">
                      Volumen de entrada
                    </span>
                    <span className="rounded-md bg-emerald-50 px-2 py-0.5 text-xs font-semibold text-emerald-700">
                      Recepción
                    </span>
                  </div>
                  <p className="mt-3 text-3xl font-extrabold text-slate-900">
                    {summary.totalInboundUnits.toLocaleString('es-ES')}
                  </p>
                  <p className="mt-1 text-xs text-slate-500">
                    Unidades de mercancía recibidas en la semana
                  </p>
                </article>

                <article className="rounded-2xl border border-slate-200 bg-white p-5 shadow-xs">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-bold uppercase tracking-wider text-indigo-700">
                      Throughput de salida
                    </span>
                    <span className="rounded-md bg-indigo-50 px-2 py-0.5 text-xs font-semibold text-indigo-700">
                      Despacho
                    </span>
                  </div>
                  <p className="mt-3 text-3xl font-extrabold text-slate-900">
                    {summary.totalOutboundOrders.toLocaleString('es-ES')}
                  </p>
                  <p className="mt-1 text-xs text-slate-500">
                    Pedidos preparados y despachados en la semana
                  </p>
                </article>

                <article className="rounded-2xl border border-slate-200 bg-white p-5 shadow-xs">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-bold uppercase tracking-wider text-amber-700">
                      Frecuencia de quiebre de stock
                    </span>
                    <span className="rounded-md bg-amber-50 px-2 py-0.5 text-xs font-semibold text-amber-700">
                      Alerta comercial
                    </span>
                  </div>
                  <p className="mt-3 text-3xl font-extrabold text-slate-900">
                    {summary.totalStockoutEvents.toLocaleString('es-ES')}
                  </p>
                  <p className="mt-1 text-xs text-slate-500">
                    Veces que un SKU cayó bajo el mínimo configurado
                  </p>
                </article>

                <article className="rounded-2xl border border-slate-200 bg-white p-5 shadow-xs">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-bold uppercase tracking-wider text-rose-700">
                      Tasa de discrepancia
                    </span>
                    <span className="rounded-md bg-rose-50 px-2 py-0.5 text-xs font-semibold text-rose-700">
                      Precisión física
                    </span>
                  </div>
                  <p className="mt-3 text-3xl font-extrabold text-slate-900">
                    {formatDiscrepancyPercentage(summary.overallDiscrepancyRate)}
                  </p>
                  <p className="mt-1 text-xs text-slate-500">
                    {summary.totalDiscrepancyEvents} discrepancia(s) detectada(s) sobre los pedidos de salida
                  </p>
                </article>
              </div>
            </section>

            {/* Gráficos comparativos individuales por cada uno de los 4 KPIs */}
            <section aria-label="Comparativa visual por KPI" className="grid grid-cols-1 gap-6 lg:grid-cols-2">
              {/* KPI 1: Volumen de entrada */}
              <article className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
                <h2 className="text-base font-bold text-slate-900">Volumen de entrada</h2>
                <p className="mt-0.5 text-xs text-slate-500">
                  Unidades recibidas por almacén y cliente — base para planificar capacidad de recepción.
                </p>
                <div className="mt-4 space-y-3">
                  {visibleEntries.map((row) => {
                    const widthPct = Math.round((row.inbound_units_count / maxInboundUnits) * 100);
                    return (
                      <div key={`in-${row.warehouse}-${row.client_id}`} className="space-y-1">
                        <div className="flex items-center justify-between text-xs">
                          <span className="font-semibold text-slate-800">
                            {formatClientLabel(row.client_id)} ·{' '}
                            <span className="font-normal text-slate-500">
                              {formatWarehouseLabel(row.warehouse)}
                            </span>
                          </span>
                          <span className="font-bold text-slate-900">
                            {row.inbound_units_count.toLocaleString('es-ES')} uds
                          </span>
                        </div>
                        <div className="h-2.5 w-full overflow-hidden rounded-full bg-slate-100">
                          <div
                            className="h-full rounded-full bg-emerald-500 transition-all"
                            style={{ width: `${row.inbound_units_count > 0 ? Math.max(4, widthPct) : 0}%` }}
                          />
                        </div>
                      </div>
                    );
                  })}
                </div>
              </article>

              {/* KPI 2: Throughput de salida */}
              <article className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
                <h2 className="text-base font-bold text-slate-900">Throughput de salida</h2>
                <p className="mt-0.5 text-xs text-slate-500">
                  Pedidos preparados y despachados — capacidad real de procesamiento por cuenta.
                </p>
                <div className="mt-4 space-y-3">
                  {visibleEntries.map((row) => {
                    const widthPct = Math.round((row.outbound_orders_count / maxOutboundOrders) * 100);
                    return (
                      <div key={`out-${row.warehouse}-${row.client_id}`} className="space-y-1">
                        <div className="flex items-center justify-between text-xs">
                          <span className="font-semibold text-slate-800">
                            {formatClientLabel(row.client_id)} ·{' '}
                            <span className="font-normal text-slate-500">
                              {formatWarehouseLabel(row.warehouse)}
                            </span>
                          </span>
                          <span className="font-bold text-slate-900">
                            {row.outbound_orders_count.toLocaleString('es-ES')} pedidos
                          </span>
                        </div>
                        <div className="h-2.5 w-full overflow-hidden rounded-full bg-slate-100">
                          <div
                            className="h-full rounded-full bg-indigo-500 transition-all"
                            style={{ width: `${row.outbound_orders_count > 0 ? Math.max(4, widthPct) : 0}%` }}
                          />
                        </div>
                      </div>
                    );
                  })}
                </div>
              </article>

              {/* KPI 3: Frecuencia de quiebre de stock */}
              <article className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
                <h2 className="text-base font-bold text-slate-900">Frecuencia de quiebre de stock</h2>
                <p className="mt-0.5 text-xs text-slate-500">
                  Alertas de umbral mínimo alcanzadas — señal preventiva para reposición comercial.
                </p>
                <div className="mt-4 space-y-3">
                  {visibleEntries.map((row) => {
                    const widthPct = Math.round((row.stockout_events_count / maxStockoutEvents) * 100);
                    return (
                      <div key={`stk-${row.warehouse}-${row.client_id}`} className="space-y-1">
                        <div className="flex items-center justify-between text-xs">
                          <span className="font-semibold text-slate-800">
                            {formatClientLabel(row.client_id)} ·{' '}
                            <span className="font-normal text-slate-500">
                              {formatWarehouseLabel(row.warehouse)}
                            </span>
                          </span>
                          <span
                            className={`font-bold ${
                              row.stockout_events_count > 0 ? 'text-amber-700' : 'text-slate-600'
                            }`}
                          >
                            {row.stockout_events_count} alerta(s)
                          </span>
                        </div>
                        <div className="h-2.5 w-full overflow-hidden rounded-full bg-slate-100">
                          <div
                            className="h-full rounded-full bg-amber-500 transition-all"
                            style={{ width: `${row.stockout_events_count > 0 ? Math.max(4, widthPct) : 0}%` }}
                          />
                        </div>
                      </div>
                    );
                  })}
                </div>
              </article>

              {/* KPI 4: Tasa de discrepancia */}
              <article className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
                <h2 className="text-base font-bold text-slate-900">Tasa de discrepancia</h2>
                <p className="mt-0.5 text-xs text-slate-500">
                  Proporción de pedidos de salida con diferencias de inventario — prioridad de auditoría.
                </p>
                <div className="mt-4 space-y-3">
                  {visibleEntries.map((row) => {
                    const widthPct = Math.round((row.discrepancy_rate / maxDiscrepancyRate) * 100);
                    const needsAudit = row.discrepancy_rate > 0 || row.discrepancy_events_count > 0;
                    return (
                      <div key={`disc-${row.warehouse}-${row.client_id}`} className="space-y-1">
                        <div className="flex items-center justify-between text-xs">
                          <span className="font-semibold text-slate-800">
                            {formatClientLabel(row.client_id)} ·{' '}
                            <span className="font-normal text-slate-500">
                              {formatWarehouseLabel(row.warehouse)}
                            </span>
                          </span>
                          <span
                            className={`font-bold ${needsAudit ? 'text-rose-700' : 'text-emerald-700'}`}
                          >
                            {formatDiscrepancyPercentage(row.discrepancy_rate)} ({row.discrepancy_events_count}{' '}
                            evento(s))
                          </span>
                        </div>
                        <div className="h-2.5 w-full overflow-hidden rounded-full bg-slate-100">
                          <div
                            className={`h-full rounded-full transition-all ${
                              needsAudit ? 'bg-rose-500' : 'bg-emerald-400'
                            }`}
                            style={{
                              width: `${row.discrepancy_rate > 0 ? Math.max(4, widthPct) : 0}%`,
                            }}
                          />
                        </div>
                      </div>
                    );
                  })}
                </div>
              </article>
            </section>

            {/* Tabla ejecutiva consolidada por almacén y cliente */}
            <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs">
              <div className="mb-4 flex flex-col gap-1 sm:flex-row sm:items-center sm:justify-between">
                <div>
                  <h2 className="text-base font-bold text-slate-900">
                    Detalle Semanal por Almacén y Cliente
                  </h2>
                  <p className="text-xs text-slate-500">
                    Cada fila corresponde exclusivamente a una sede y una marca cliente durante{' '}
                    {formatIsoWeekPeriod(report.week_start)}.
                  </p>
                </div>
                <span className="text-xs font-semibold text-slate-600">
                  {visibleEntries.length} cuenta(s) en el período
                </span>
              </div>

              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-sm">
                  <thead>
                    <tr className="border-b border-slate-200 text-xs font-bold uppercase tracking-wide text-slate-500">
                      <th className="py-3 pr-4">Almacén</th>
                      <th className="px-4 py-3">Cliente</th>
                      <th className="px-4 py-3 text-right">Volumen de entrada</th>
                      <th className="px-4 py-3 text-right">Throughput de salida</th>
                      <th className="px-4 py-3 text-right">Frecuencia de quiebre de stock</th>
                      <th className="px-4 py-3 text-right">Tasa de discrepancia</th>
                      <th className="py-3 pl-4 text-right">Estado operativo</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {visibleEntries.map((row) => {
                      const hasAlert =
                        row.stockout_events_count > 0 ||
                        row.discrepancy_rate > 0 ||
                        row.discrepancy_events_count > 0;
                      return (
                        <tr
                          key={`row-${row.warehouse}-${row.client_id}`}
                          className="transition hover:bg-slate-50"
                        >
                          <td className="py-3.5 pr-4 font-medium text-slate-900">
                            {formatWarehouseLabel(row.warehouse)}
                          </td>
                          <td className="px-4 py-3.5 font-semibold text-slate-800">
                            {formatClientLabel(row.client_id)}
                          </td>
                          <td className="px-4 py-3.5 text-right tabular-nums text-slate-800">
                            {row.inbound_units_count.toLocaleString('es-ES')} uds
                          </td>
                          <td className="px-4 py-3.5 text-right tabular-nums text-slate-800">
                            {row.outbound_orders_count.toLocaleString('es-ES')} pedidos
                          </td>
                          <td className="px-4 py-3.5 text-right tabular-nums">
                            <span
                              className={
                                row.stockout_events_count > 0
                                  ? 'font-bold text-amber-700'
                                  : 'text-slate-600'
                              }
                            >
                              {row.stockout_events_count}
                            </span>
                          </td>
                          <td className="px-4 py-3.5 text-right tabular-nums">
                            <span
                              className={
                                row.discrepancy_rate > 0 || row.discrepancy_events_count > 0
                                  ? 'font-bold text-rose-700'
                                  : 'font-semibold text-emerald-700'
                              }
                            >
                              {formatDiscrepancyPercentage(row.discrepancy_rate)}
                            </span>
                            <span className="ml-1.5 text-xs text-slate-400">
                              ({row.discrepancy_events_count})
                            </span>
                          </td>
                          <td className="py-3.5 pl-4 text-right">
                            {hasAlert ? (
                              <span className="inline-flex rounded-full border border-amber-200 bg-amber-50 px-2.5 py-0.5 text-xs font-semibold text-amber-800">
                                Revisar cuenta
                              </span>
                            ) : (
                              <span className="inline-flex rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 text-xs font-semibold text-emerald-800">
                                Operación normal
                              </span>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </section>
          </div>
        )}
      </main>
    </div>
  );
}

/** Página protegida del Reporte Semanal Ejecutivo para Dirección y Operaciones (`/reporting`). */
export default function ReportingDashboardPage(): ReactElement {
  return (
    <AuthGuard>
      <ExecutiveReportingDashboard />
    </AuthGuard>
  );
}
