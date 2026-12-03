'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import type { FormEvent, ReactElement } from 'react';

import { AuthGuard } from '@/src/components/AuthGuard';
import { Sidebar } from '@/src/components/Sidebar';
import { fetchWithAuth } from '@/src/utils/api';

interface ReportPeriod {
  from: string;
  to: string;
}

interface EventsPerDayItem {
  date: string;
  event_type: string;
  count: number;
}

interface ErrorRateByTypeItem {
  event_type: string;
  total_events: number;
  error_events: number;
  error_rate: number;
}

interface ApiLatencyByDayItem {
  date: string;
  route: string;
  samples: number;
  avg_duration_ms: number;
  max_duration_ms: number;
}

interface AuthFailureRateItem {
  date: string;
  total_attempts: number;
  failed_attempts: number;
  failure_rate: number;
}

interface CacheEfficiencyByRouteItem {
  date: string;
  route: string;
  total_requests: number;
  cache_hits: number;
  hit_rate: number;
}

interface TelemetryReportPayload {
  period: ReportPeriod;
  metrics: {
    events_per_day: EventsPerDayItem[];
    error_rate_by_type: ErrorRateByTypeItem[];
    api_latency_by_day: ApiLatencyByDayItem[];
    auth_failure_rate: AuthFailureRateItem[];
    cache_efficiency_by_route?: CacheEfficiencyByRouteItem[];
  };
}

function TelemetryTechnicalDashboard(): ReactElement {
  const [report, setReport] = useState<TelemetryReportPayload | null>(null);
  const [cacheHeader, setCacheHeader] = useState<string>('—');
  const [startDateInput, setStartDateInput] = useState<string>('');
  const [endDateInput, setEndDateInput] = useState<string>('');
  const [appliedQuery, setAppliedQuery] = useState<string>('');
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  const loadReport = useCallback(async (queryStr: string): Promise<void> => {
    setLoading(true);
    setError(null);
    try {
      const response = await fetchWithAuth(`/telemetry/report${queryStr}`);
      const xCache = response.headers?.get?.('X-Cache') ?? '—';
      setCacheHeader(xCache);
      if (!response.ok) {
        const errBody = (await response.json().catch(() => ({}))) as { detail?: string };
        throw new Error(
          errBody.detail ?? `No se pudo obtener el reporte técnico (HTTP ${response.status}).`,
        );
      }
      const data = (await response.json()) as TelemetryReportPayload;
      setReport(data);
    } catch (err: unknown) {
      setError(
        err instanceof Error
          ? err.message
          : 'Error al consultar GET /telemetry/report en el servidor.',
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadReport(appliedQuery);
  }, [appliedQuery, loadReport]);

  function handleFilterSubmit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const params = new URLSearchParams();
    if (startDateInput.trim()) {
      params.set('start_date', `${startDateInput.trim()}T00:00:00Z`);
    }
    if (endDateInput.trim()) {
      params.set('end_date', `${endDateInput.trim()}T23:59:59Z`);
    }
    const qs = params.toString();
    setAppliedQuery(qs ? `?${qs}` : '');
  }

  function handleResetWindow(): void {
    setStartDateInput('');
    setEndDateInput('');
    setAppliedQuery('');
  }

  const dailyTotals = useMemo(() => {
    if (!report) return [];
    const totalsMap = new Map<string, number>();
    for (const item of report.metrics.events_per_day) {
      totalsMap.set(item.date, (totalsMap.get(item.date) ?? 0) + item.count);
    }
    const entries = Array.from(totalsMap.entries()).map(([date, total]) => ({ date, total }));
    entries.sort((a, b) => a.date.localeCompare(b.date));
    return entries;
  }, [report]);

  const maxDailyCount = useMemo(
    () => Math.max(1, ...dailyTotals.map((d) => d.total)),
    [dailyTotals],
  );

  const maxLatencyMs = useMemo(() => {
    if (!report || report.metrics.api_latency_by_day.length === 0) return 1;
    return Math.max(1, ...report.metrics.api_latency_by_day.map((r) => r.max_duration_ms));
  }, [report]);

  return (
    <div className="min-h-screen bg-slate-50 md:pl-64">
      <Sidebar />
      <main className="mx-auto max-w-7xl px-4 py-8 sm:px-6">
        <header className="mb-6 rounded-xl border border-slate-200 bg-white p-6 shadow-xs">
          <div className="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
            <div>
              <span className="text-xs font-bold uppercase tracking-wider text-emerald-600">
                Observabilidad e Ingeniería · GET /telemetry/report
              </span>
              <h1 className="mt-1 text-2xl font-bold text-slate-900">
                Radar Operacional de Telemetría
              </h1>
              <p className="mt-1 text-sm text-slate-500">
                Vista exclusivamente técnica sobre volumen de eventos, tasa de errores, latencia HTTP,
                fallos de autenticación y eficiencia de caché (TTL 60 s).
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-2 text-xs font-semibold">
              <span className="rounded-full border border-slate-200 bg-slate-100 px-3 py-1.5 text-slate-700">
                X-Cache: <strong>{cacheHeader}</strong>
              </span>
              <button
                type="button"
                onClick={() => void loadReport(appliedQuery)}
                disabled={loading}
                className="rounded-lg bg-slate-900 px-3.5 py-2 text-xs font-semibold text-white transition hover:bg-slate-800 disabled:opacity-50"
              >
                ↻ Refrescar reporte
              </button>
            </div>
          </div>

          {report && (
            <div
              aria-label="Ventana temporal del reporte"
              className="mt-4 flex flex-wrap items-center gap-3 rounded-lg border border-emerald-200 bg-emerald-50/70 px-4 py-2.5 text-xs text-emerald-950"
            >
              <span className="font-bold uppercase tracking-wide text-emerald-800">
                Ventana activa (`period`):
              </span>
              <span>
                Desde (`from`): <code className="font-mono font-bold">{report.period.from}</code>
              </span>
              <span>→</span>
              <span>
                Hasta (`to`): <code className="font-mono font-bold">{report.period.to}</code>
              </span>
            </div>
          )}

          <form
            onSubmit={handleFilterSubmit}
            className="mt-4 flex flex-wrap items-end gap-3 border-t border-slate-100 pt-4"
          >
            <div>
              <label htmlFor="report-start-date" className="mb-1 block text-xs font-semibold text-slate-700">
                Fecha inicio UTC (`start_date`)
              </label>
              <input
                id="report-start-date"
                type="date"
                value={startDateInput}
                onChange={(e) => setStartDateInput(e.target.value)}
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900"
              />
            </div>
            <div>
              <label htmlFor="report-end-date" className="mb-1 block text-xs font-semibold text-slate-700">
                Fecha fin UTC (`end_date`)
              </label>
              <input
                id="report-end-date"
                type="date"
                value={endDateInput}
                onChange={(e) => setEndDateInput(e.target.value)}
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900"
              />
            </div>
            <button
              type="submit"
              disabled={loading}
              className="rounded-lg bg-emerald-600 px-4 py-2 text-xs font-semibold text-white hover:bg-emerald-700 disabled:opacity-50"
            >
              Aplicar rango
            </button>
            {appliedQuery && (
              <button
                type="button"
                onClick={handleResetWindow}
                className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-100"
              >
                Últimos 7 días (por defecto)
              </button>
            )}
          </form>
        </header>

        {error && (
          <div
            role="alert"
            className="mb-6 rounded-xl border-l-4 border-red-600 bg-red-50 p-4 text-sm text-red-900"
          >
            <p className="font-bold">Error al consultar el reporte operacional</p>
            <p className="mt-1">{error}</p>
          </div>
        )}

        {loading ? (
          <div className="rounded-xl border border-slate-200 bg-white p-12 text-center text-sm text-slate-500">
            Consultando métricas operacionales en <code>GET /telemetry/report</code>...
          </div>
        ) : report ? (
          <div className="space-y-6">
            {/* 1. Volumen diario de eventos + desglose por tipo */}
            <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-xs">
              <h2 className="text-base font-bold text-slate-900">
                1. Volumen de eventos por día y tipo (`events_per_day`)
              </h2>
              <p className="mt-0.5 text-xs text-slate-500">
                ¿Qué volumen total de telemetría ingresa por día UTC y qué tipos de evento dominan?
              </p>

              {dailyTotals.length > 0 && (
                <div className="mt-4 space-y-2 rounded-lg border border-slate-100 bg-slate-50 p-4">
                  {dailyTotals.map((day) => {
                    const widthPct = Math.max(4, Math.round((day.total / maxDailyCount) * 100));
                    return (
                      <div key={day.date} className="flex items-center gap-3 text-xs">
                        <span className="w-24 shrink-0 font-mono font-semibold text-slate-700">
                          {day.date}
                        </span>
                        <div className="h-4 flex-1 overflow-hidden rounded-full bg-slate-200">
                          <div
                            className="h-full rounded-full bg-emerald-600"
                            style={{ width: `${widthPct}%` }}
                          />
                        </div>
                        <span className="w-16 shrink-0 text-right font-mono font-bold text-slate-900">
                          {day.total} ev.
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}

              <div className="mt-4 overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead className="border-b border-slate-200 bg-slate-100 font-bold uppercase text-slate-600">
                    <tr>
                      <th className="p-2.5">Fecha UTC (`date`)</th>
                      <th className="p-2.5">Tipo de evento (`event_type`)</th>
                      <th className="p-2.5 text-right">Eventos (`count`)</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {report.metrics.events_per_day.length === 0 ? (
                      <tr>
                        <td colSpan={3} className="p-4 text-center text-slate-500">
                          Sin eventos en la ventana seleccionada.
                        </td>
                      </tr>
                    ) : (
                      report.metrics.events_per_day.map((item, idx) => (
                        <tr key={`${item.date}-${item.event_type}-${idx}`}>
                          <td className="p-2.5 font-mono text-slate-700">{item.date}</td>
                          <td className="p-2.5 font-mono font-semibold text-slate-900">
                            {item.event_type}
                          </td>
                          <td className="p-2.5 text-right font-mono font-bold text-slate-900">
                            {item.count}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </section>

            {/* 2. Tasa de error por tipo de evento */}
            <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-xs">
              <h2 className="text-base font-bold text-slate-900">
                2. Tasa operacional de error por tipo (`error_rate_by_type`)
              </h2>
              <p className="mt-0.5 text-xs text-slate-500">
                Proporción de eventos con severidad <code>error</code> o fallos técnicos frente al total de cada tipo.
              </p>

              <div className="mt-4 overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead className="border-b border-slate-200 bg-slate-100 font-bold uppercase text-slate-600">
                    <tr>
                      <th className="p-2.5">Tipo de evento (`event_type`)</th>
                      <th className="p-2.5 text-right">Total</th>
                      <th className="p-2.5 text-right">Errores</th>
                      <th className="p-2.5">Tasa de error (`error_rate`)</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {report.metrics.error_rate_by_type.map((row) => {
                      const pct = Math.round(row.error_rate * 10000) / 100;
                      return (
                        <tr key={row.event_type}>
                          <td className="p-2.5 font-mono font-semibold text-slate-900">
                            {row.event_type}
                          </td>
                          <td className="p-2.5 text-right font-mono">{row.total_events}</td>
                          <td className="p-2.5 text-right font-mono font-bold text-rose-700">
                            {row.error_events}
                          </td>
                          <td className="p-2.5">
                            <div className="flex items-center gap-2">
                              <div className="h-2.5 w-28 overflow-hidden rounded-full bg-slate-200">
                                <div
                                  className={`h-full rounded-full ${
                                    pct > 0 ? 'bg-rose-600' : 'bg-emerald-500'
                                  }`}
                                  style={{ width: `${Math.min(100, pct)}%` }}
                                />
                              </div>
                              <span className="font-mono font-semibold">{pct}%</span>
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </section>

            {/* 3. Latencia por día y ruta + 4. Tasa de fallos de login */}
            <div className="grid gap-6 lg:grid-cols-2">
              <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-xs">
                <h2 className="text-base font-bold text-slate-900">
                  3. Latencia por día y ruta (`api_latency_by_day`)
                </h2>
                <p className="mt-0.5 text-xs text-slate-500">
                  Tiempo de respuesta medio y máximo (ms) extraído de <code>tags</code>.
                </p>
                <div className="mt-4 overflow-x-auto">
                  <table className="w-full border-collapse text-left text-xs">
                    <thead className="border-b border-slate-200 bg-slate-100 font-bold uppercase text-slate-600">
                      <tr>
                        <th className="p-2">Fecha</th>
                        <th className="p-2">Ruta (`route`)</th>
                        <th className="p-2 text-right">Media (ms)</th>
                        <th className="p-2 text-right">Máx (ms)</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {report.metrics.api_latency_by_day.map((row, idx) => (
                        <tr key={`${row.date}-${row.route}-${idx}`}>
                          <td className="p-2 font-mono text-slate-700">{row.date}</td>
                          <td className="p-2 font-mono font-semibold text-slate-900">
                            {row.route}
                            <div className="mt-1 h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
                              <div
                                className="h-full rounded-full bg-sky-600"
                                style={{
                                  width: `${Math.max(
                                    4,
                                    Math.round((row.avg_duration_ms / maxLatencyMs) * 100),
                                  )}%`,
                                }}
                              />
                            </div>
                          </td>
                          <td className="p-2 text-right font-mono font-bold text-slate-900">
                            {row.avg_duration_ms}
                          </td>
                          <td className="p-2 text-right font-mono text-slate-600">
                            {row.max_duration_ms}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>

              <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-xs">
                <h2 className="text-base font-bold text-slate-900">
                  4. Tasa diaria de fallos de login (`auth_failure_rate`)
                </h2>
                <p className="mt-0.5 text-xs text-slate-500">
                  Razón diaria de <code>auth_login_failed</code> sobre el total de intentos de acceso.
                </p>
                <div className="mt-4 overflow-x-auto">
                  <table className="w-full border-collapse text-left text-xs">
                    <thead className="border-b border-slate-200 bg-slate-100 font-bold uppercase text-slate-600">
                      <tr>
                        <th className="p-2">Fecha</th>
                        <th className="p-2 text-right">Intentos</th>
                        <th className="p-2 text-right">Fallidos</th>
                        <th className="p-2 text-right">Tasa fallo</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {report.metrics.auth_failure_rate.length === 0 ? (
                        <tr>
                          <td colSpan={4} className="p-4 text-center text-slate-500">
                            Sin eventos de autenticación en esta ventana.
                          </td>
                        </tr>
                      ) : (
                        report.metrics.auth_failure_rate.map((row) => (
                          <tr key={row.date}>
                            <td className="p-2 font-mono text-slate-700">{row.date}</td>
                            <td className="p-2 text-right font-mono">{row.total_attempts}</td>
                            <td className="p-2 text-right font-mono font-bold text-amber-800">
                              {row.failed_attempts}
                            </td>
                            <td className="p-2 text-right font-mono font-bold">
                              {Math.round(row.failure_rate * 10000) / 100}%
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>

                {report.metrics.cache_efficiency_by_route &&
                  report.metrics.cache_efficiency_by_route.length > 0 && (
                    <div className="mt-6 border-t border-slate-100 pt-4">
                      <h3 className="text-sm font-bold text-slate-900">
                        5. Eficiencia de caché por endpoint (`cache_efficiency_by_route`)
                      </h3>
                      <table className="mt-2 w-full border-collapse text-left text-xs">
                        <thead className="border-b border-slate-200 bg-slate-100 font-bold uppercase text-slate-600">
                          <tr>
                            <th className="p-2">Fecha</th>
                            <th className="p-2">Ruta</th>
                            <th className="p-2 text-right">Hits / Total</th>
                            <th className="p-2 text-right">Hit Rate</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                          {report.metrics.cache_efficiency_by_route.map((item, idx) => (
                            <tr key={`${item.date}-${item.route}-${idx}`}>
                              <td className="p-2 font-mono text-slate-700">{item.date}</td>
                              <td className="p-2 font-mono font-semibold text-slate-900">
                                {item.route}
                              </td>
                              <td className="p-2 text-right font-mono">
                                {item.cache_hits} / {item.total_requests}
                              </td>
                              <td className="p-2 text-right font-mono font-bold text-emerald-700">
                                {Math.round(item.hit_rate * 10000) / 100}%
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
              </section>
            </div>
          </div>
        ) : null}
      </main>
    </div>
  );
}

/** Vista técnica protegida de métricas operacionales de telemetría (`GET /telemetry/report`). */
export default function TelemetryReportPage(): ReactElement {
  return (
    <AuthGuard>
      <TelemetryTechnicalDashboard />
    </AuthGuard>
  );
}
