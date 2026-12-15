import {
  fetchLatestPipelineRun,
  fetchTaskStatus,
  fetchWeeklyPerformance,
  formatClientLabel,
  formatDiscrepancyPercentage,
  formatIsoWeekPeriod,
  formatWarehouseLabel,
  summarizeBusinessKpis,
  triggerWeeklyPipelineRun,
} from '../src/utils/reportingFormatters';
import type { WeeklyWarehouseClientEntry } from '../src/utils/reportingFormatters';

describe('Utilidades del Dashboard de Desempeño Semanal (src/utils/reportingFormatters.ts)', () => {
  const originalFetch = globalThis.fetch;

  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  test('formatea almacenes, clientes, rango semanal ISO y porcentajes de discrepancia', () => {
    expect(formatWarehouseLabel('los_angeles')).toBe('Los Ángeles (EE. UU.)');
    expect(formatWarehouseLabel('zaragoza')).toBe('Zaragoza (España)');
    expect(formatClientLabel('boreal_athletics')).toBe('Boreal Athletics');
    expect(formatClientLabel('fashion-co')).toBe('Fashion Co');
    expect(formatIsoWeekPeriod('2026-11-30')).toBe(
      'Semana del 30 nov 2026 al 6 dic 2026',
    );
    expect(formatDiscrepancyPercentage(0.002)).toBe('0,20 %');
    expect(formatDiscrepancyPercentage(0.25)).toBe('25,0 %');
    expect(formatDiscrepancyPercentage(0)).toBe('0,0 %');
  });

  test('resume los 4 KPIs oficiales correctamente incluyendo tasa ponderada y alertas', () => {
    const entries: WeeklyWarehouseClientEntry[] = [
      {
        warehouse: 'los_angeles',
        client_id: 'boreal_athletics',
        inbound_units_count: 400,
        outbound_orders_count: 8,
        stockout_events_count: 2,
        discrepancy_events_count: 1,
        discrepancy_rate: 0.125,
      },
      {
        warehouse: 'zaragoza',
        client_id: 'lumiere_beauty',
        inbound_units_count: 100,
        outbound_orders_count: 2,
        stockout_events_count: 0,
        discrepancy_events_count: 1,
        discrepancy_rate: 0.5,
      },
    ];

    expect(summarizeBusinessKpis(entries)).toEqual({
      totalInboundUnits: 500,
      totalOutboundOrders: 10,
      totalStockoutEvents: 2,
      totalDiscrepancyEvents: 2,
      overallDiscrepancyRate: 0.2,
      clientsWithAlerts: 2,
    });

    expect(summarizeBusinessKpis([])).toEqual({
      totalInboundUnits: 0,
      totalOutboundOrders: 0,
      totalStockoutEvents: 0,
      totalDiscrepancyEvents: 0,
      overallDiscrepancyRate: 0,
      clientsWithAlerts: 0,
    });
  });

  test('consulta los endpoints de services/reporting/ con los parámetros esperados', async () => {
    const mockFetch = jest
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            week_start: '2026-11-30',
            entries: [],
          }),
          { status: 200 },
        ),
      )
      .mockResolvedValueOnce(new Response(null, { status: 404 }))
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            task_id: 'celery-task-123',
            status: 'pending',
            pipeline_name: 'weekly_warehouse_client_performance',
            target_week_start: '2026-11-30',
            triggered_by: 'manual_api:1',
            message: 'Encolada',
          }),
          { status: 202 },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            task_id: 'celery-task-123',
            status: 'success',
            result: {
              run_id: 'run-123',
              pipeline_name: 'weekly_warehouse_client_performance',
              target_week_start: '2026-11-30',
              status: 'COMPLETED',
              current_phase: 'completed',
              records_extracted: 5,
              records_deduplicated: 0,
              rows_upserted: 3,
              triggered_by: 'manual_api:1',
              error_detail: null,
            },
            error: null,
          }),
          { status: 200 },
        ),
      );

    globalThis.fetch = mockFetch;

    const perf = await fetchWeeklyPerformance('2026-11-30');
    expect(perf.week_start).toBe('2026-11-30');
    expect(mockFetch.mock.calls[0]?.[0]).toContain(
      '/reporting/weekly-warehouse-client-performance?week_start=2026-11-30',
    );

    const latest = await fetchLatestPipelineRun();
    expect(latest).toBeNull();

    const triggered = await triggerWeeklyPipelineRun('2026-11-30');
    expect(triggered.status).toBe('pending');
    expect(triggered.task_id).toBe('celery-task-123');
    expect(mockFetch.mock.calls[2]?.[0]).toContain('/reporting/pipeline-runs');

    const polled = await fetchTaskStatus('celery-task-123');
    expect(polled.status).toBe('success');
    expect(polled.result?.rows_upserted).toBe(3);
    expect(mockFetch.mock.calls[3]?.[0]).toContain('/tasks/celery-task-123');
  });
});
