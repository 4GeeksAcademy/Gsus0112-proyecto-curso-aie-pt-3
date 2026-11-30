import fs from 'fs';
import path from 'path';

import type { TelemetryEnvelope } from '../src/services/telemetry';

function buildFakeJwt(payload: Record<string, unknown>): string {
  const header = Buffer.from(JSON.stringify({ alg: 'HS256', typ: 'JWT' })).toString('base64url');
  const body = Buffer.from(JSON.stringify(payload)).toString('base64url');
  return `${header}.${body}.signature_stub_123456`;
}

describe('TelemetryService — cola local, batch+debounce, sendBeacon, backoff y allowlists', () => {
  const originalEnv = process.env;
  const originalFetch = global.fetch;

  let localStore: Record<string, string> = {};
  let sessionStore: Record<string, string> = {};
  let visibilityListeners: Array<() => void> = [];
  let visibilityStateValue: DocumentVisibilityState = 'visible';

  beforeEach(() => {
    jest.resetModules();
    jest.useFakeTimers();
    jest.setSystemTime(new Date('2026-11-30T20:00:00.000Z'));

    localStore = {};
    sessionStore = {};
    visibilityListeners = [];
    visibilityStateValue = 'visible';

    process.env = {
      ...originalEnv,
      NEXT_PUBLIC_TELEMETRY_ENDPOINT: 'http://localhost:8000/telemetry/events',
    };

    Object.defineProperty(global, 'window', {
      configurable: true,
      writable: true,
      value: {
        location: {
          protocol: 'http:',
          hostname: 'localhost',
          pathname: '/inventory/products',
        },
        localStorage: {
          getItem: jest.fn((k: string) => localStore[k] ?? null),
          setItem: jest.fn((k: string, v: string) => {
            localStore[k] = v;
          }),
          removeItem: jest.fn((k: string) => {
            delete localStore[k];
          }),
        },
        sessionStorage: {
          getItem: jest.fn((k: string) => sessionStore[k] ?? null),
          setItem: jest.fn((k: string, v: string) => {
            sessionStore[k] = v;
          }),
          removeItem: jest.fn((k: string) => {
            delete sessionStore[k];
          }),
        },
      },
    });

    Object.defineProperty(global, 'document', {
      configurable: true,
      writable: true,
      value: {
        get visibilityState(): DocumentVisibilityState {
          return visibilityStateValue;
        },
        addEventListener: jest.fn((type: string, cb: () => void) => {
          if (type === 'visibilitychange') {
            visibilityListeners.push(cb);
          }
        }),
      },
    });
  });

  afterEach(() => {
    jest.useRealTimers();
    process.env = originalEnv;
    global.fetch = originalFetch;
    jest.restoreAllMocks();
  });

  it('expone únicamente la función pública track() en tiempo de ejecución', async () => {
    const mod = await import('../src/services/telemetry');
    expect(Object.keys(mod)).toEqual(['track']);
    expect(typeof mod.track).toBe('function');
  });

  it('acumula eventos en memoria y envía el lote automáticamente a los 10 segundos con el envelope completo', async () => {
    localStore.trackflow_token = buildFakeJwt({
      sub: 'coord-99',
      email: 'ops@trackflow.com',
      name: 'Elena Ruiz',
    });

    const mockFetch = jest.fn().mockResolvedValue({ ok: true, status: 200 });
    global.fetch = mockFetch as unknown as typeof fetch;

    const { track } = await import('../src/services/telemetry');

    track('inbound_order_created', {
      warehouse: 'los_angeles',
      country: 'US',
      client_id: 'boreal_athletics',
      product_id: 'TF-FSH-001',
      product_category: 'fashion',
      quantity: 100,
      order_id: 'INB-1',
      reference: 'PO-2026-001',
      resulting_stock: 265,
    });

    // Avanza 4 segundos antes del segundo evento para comprobar que timestamp refleja el instante de captura
    jest.advanceTimersByTime(4_000);
    track('direct_stock_edit_rejected', {
      warehouse: 'zaragoza',
      country: 'ES',
      client_id: 'kova_electronics',
      product_id: 'TF-ELC-002',
      product_category: 'electronics',
      quantity: 40,
      attempted_endpoint: '/inventory/products/2',
      http_method: 'PATCH',
      rejected_field: 'current_stock',
      actor_role: 'manager',
    });

    // Antes de cumplir los 10s desde el primer evento no se dispara ninguna petición HTTP
    expect(mockFetch).not.toHaveBeenCalled();

    jest.advanceTimersByTime(6_000);
    await Promise.resolve();

    expect(mockFetch).toHaveBeenCalledTimes(1);
    const [calledUrl, calledInit] = mockFetch.mock.calls[0] as [string, RequestInit];
    expect(calledUrl).toBe('http://localhost:8000/telemetry/events');
    expect(calledInit.method).toBe('POST');

    const parsedBody = JSON.parse(calledInit.body as string) as { events: TelemetryEnvelope[] };
    expect(parsedBody.events).toHaveLength(2);

    const [ev1, ev2] = parsedBody.events;
    expect(ev1.timestamp).toBe('2026-11-30T20:00:00.000Z');
    expect(ev2.timestamp).toBe('2026-11-30T20:00:04.000Z');
    expect(ev1.userId).toBe('usr_coord-99');
    expect(ev1.sessionId).toBe(ev2.sessionId);
    expect(ev1.eventId).not.toBe(ev2.eventId);
    expect(ev1.schemaVersion).toBe('1.0.0');
    expect(JSON.stringify(parsedBody)).not.toContain('ops@trackflow.com');
    expect(JSON.stringify(parsedBody)).not.toContain('Elena Ruiz');
  });

  it('dispara flush inmediato al alcanzar exactamente 20 eventos sin esperar el timer de 10s', async () => {
    const mockFetch = jest.fn().mockResolvedValue({ ok: true, status: 200 });
    global.fetch = mockFetch as unknown as typeof fetch;

    const { track } = await import('../src/services/telemetry');

    for (let i = 1; i <= 19; i += 1) {
      track('api_latency_recorded', {
        http_method: 'GET',
        route_template: '/inventory/products',
        status_code: 200,
        duration_ms: 12 + i,
        cache_status: 'hit',
        warehouse_filter: 'all',
      });
    }
    expect(mockFetch).not.toHaveBeenCalled();

    track('api_latency_recorded', {
      http_method: 'GET',
      route_template: '/inventory/products',
      status_code: 200,
      duration_ms: 35,
      cache_status: 'miss',
      warehouse_filter: 'los_angeles',
    });

    await Promise.resolve();
    expect(mockFetch).toHaveBeenCalledTimes(1);
    const body = JSON.parse((mockFetch.mock.calls[0] as [string, RequestInit])[1].body as string) as {
      events: TelemetryEnvelope[];
    };
    expect(body.events).toHaveLength(20);
  });

  it('usa navigator.sendBeacon cuando visibilitychange pasa a hidden', async () => {
    const sendBeaconMock = jest.fn().mockReturnValue(true);
    Object.defineProperty(global, 'navigator', {
      configurable: true,
      writable: true,
      value: { sendBeacon: sendBeaconMock },
    });
    const mockFetch = jest.fn();
    global.fetch = mockFetch as unknown as typeof fetch;

    const { track } = await import('../src/services/telemetry');

    track('session_expired', {
      interrupted_route: '/suppliers',
      failed_api_path: '/api/suppliers',
      session_age_sec: 1800,
    });

    expect(sendBeaconMock).not.toHaveBeenCalled();
    visibilityStateValue = 'hidden';
    for (const listener of visibilityListeners) {
      listener();
    }

    expect(sendBeaconMock).toHaveBeenCalledTimes(1);
    const [beaconUrl, beaconBlob] = sendBeaconMock.mock.calls[0] as [string, Blob];
    expect(beaconUrl).toBe('http://localhost:8000/telemetry/events');
    expect(beaconBlob).toBeInstanceOf(Blob);
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it('reintenta hasta 3 veces con espera exponencial (1s, 2s, 4s) y descarta el lote tras agotarlos', async () => {
    const mockFetch = jest.fn().mockRejectedValue(new TypeError('Network down'));
    global.fetch = mockFetch as unknown as typeof fetch;

    const { track } = await import('../src/services/telemetry');

    track('auth_login_failed', {
      failure_reason: 'network_error',
    });

    // Intento inicial al vencer el debounce de 10s
    await jest.advanceTimersByTimeAsync(10_000);
    expect(mockFetch).toHaveBeenCalledTimes(1);

    // Reintento #1 tras 1,000 ms (2^0 * 1000)
    await jest.advanceTimersByTimeAsync(1_000);
    expect(mockFetch).toHaveBeenCalledTimes(2);

    // Reintento #2 tras 2,000 ms (2^1 * 1000)
    await jest.advanceTimersByTimeAsync(2_000);
    expect(mockFetch).toHaveBeenCalledTimes(3);

    // Reintento #3 tras 4,000 ms (2^2 * 1000)
    await jest.advanceTimersByTimeAsync(4_000);
    expect(mockFetch).toHaveBeenCalledTimes(4);

    // Pasado mucho más tiempo, el lote ya fue descartado sin nuevos intentos
    await jest.advanceTimersByTimeAsync(30_000);
    expect(mockFetch).toHaveBeenCalledTimes(4);
  });

  it('filtra claves fuera del allowlist de event-schemas.json y redacta PII accidental en strings', async () => {
    const schemaPath = path.resolve(__dirname, '../../../docs/telemetry/event-schemas.json');
    const masterSchema = JSON.parse(fs.readFileSync(schemaPath, 'utf-8')) as {
      definitions: Record<
        string,
        {
          allOf?: Array<{
            properties?: {
              properties?: {
                required?: string[];
                properties?: Record<string, unknown>;
              };
            };
          }>;
        }
      >;
    };

    const mockFetch = jest.fn().mockResolvedValue({ ok: true, status: 200 });
    global.fetch = mockFetch as unknown as typeof fetch;

    const { track } = await import('../src/services/telemetry');

    // Intenta inyectar tracking_number, carrier y datos de destinatario B2C prohibidos por BRIEFING
    track('outbound_order_created', {
      warehouse: 'zaragoza',
      country: 'ES',
      client_id: 'lumiere_beauty',
      product_id: 'TF-CSM-099',
      product_category: 'cosmetics',
      quantity: 15,
      order_id: 'OUT-99',
      exit_reason: 'dispatch',
      resulting_stock: 35,
      tracking_number: 'ESMRW0098451203',
      carrier: 'MRW',
      recipient_email: 'cliente.final@gmail.com',
      recipient_address: 'Calle Mayor 12',
    });

    // Intenta inyectar email/password en auth_login_failed y PII en frontend_error_uncaught
    localStore.trackflow_token = buildFakeJwt({ sub: 'stale-token-id' });
    track('auth_login_failed', {
      failure_reason: 'invalid_credentials',
      email: 'intruso@empresa.com',
      password: 'PasswordSuperSecreta123!',
    });

    track('frontend_error_uncaught', {
      route_path: '/login',
      component_name: 'window.onerror',
      error_name: 'Error',
      sanitized_message:
        'Falló sesión de maria.lopez@trackflow.com con token ?token=abc999 y eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig',
      is_network_failure: false,
      occurrences_suppressed: 0,
    });

    await jest.advanceTimersByTimeAsync(10_000);
    expect(mockFetch).toHaveBeenCalledTimes(1);

    const payload = JSON.parse(
      (mockFetch.mock.calls[0] as [string, RequestInit])[1].body as string,
    ) as { events: TelemetryEnvelope[] };

    const [outboundEv, loginFailedEv, errorEv] = payload.events;

    // 1. Verificación estricta contra las claves permitidas en event-schemas.json
    const outboundAllowed = Object.keys(
      masterSchema.definitions.outbound_order_created.allOf?.[1]?.properties?.properties
        ?.properties ?? {},
    );
    const outboundRequired =
      masterSchema.definitions.outbound_order_created.allOf?.[1]?.properties?.properties
        ?.required ?? [];
    expect(Object.keys(outboundEv.properties).sort()).toEqual(outboundAllowed.sort());
    for (const reqKey of outboundRequired) {
      expect(outboundEv.properties).toHaveProperty(reqKey);
    }
    expect(outboundEv.properties).not.toHaveProperty('tracking_number');
    expect(outboundEv.properties).not.toHaveProperty('carrier');
    expect(outboundEv.properties).not.toHaveProperty('recipient_email');

    // 2. auth_login_failed nunca expone userId ni credenciales crudas
    expect(loginFailedEv.userId).toBeNull();
    expect(loginFailedEv.properties).toEqual({ failure_reason: 'invalid_credentials' });

    // 3. Sanitización regex anti-PII en mensajes de error
    const msg = String(errorEv.properties.sanitized_message);
    expect(msg).toContain('[REDACTED_EMAIL]');
    expect(msg).toContain('[REDACTED_TOKEN]');
    expect(msg).toContain('[REDACTED_JWT]');
    expect(msg).not.toContain('maria.lopez@trackflow.com');
  });
});
