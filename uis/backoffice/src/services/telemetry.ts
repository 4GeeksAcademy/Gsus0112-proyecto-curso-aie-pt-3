/**
 * Servicio centralizado de captura de telemetría de TrackFlow (`TelemetryService`).
 *
 * Responsabilidades:
 * 1. Única puerta pública `track(eventType, properties)` en todo `uis/backoffice`.
 * 2. Construcción automática del Event Envelope (`eventId`, `timestamp` en el instante de captura,
 *    `sessionId` rotado al autenticar, `userId` pseudonimizado desde el claim `sub` del JWT,
 *    `schemaVersion` compartido y `requestId` de correlación).
 * 3. Aplicación estricta del allowlist de `docs/telemetry/event-schemas.json` y sanitización anti-PII.
 * 4. Cola en memoria con envío en lote cada 10 s o al alcanzar 20 eventos (lo que ocurra primero).
 * 5. Flush confiable con `navigator.sendBeacon` en `visibilitychange` (`hidden`) al cerrar/ocultar pestaña.
 * 6. Reintentos automáticos hasta 3 veces con espera exponencial antes de descartar un lote fallido.
 */

const TELEMETRY_SCHEMA_VERSION = '1.0.0';
const BATCH_SIZE_LIMIT = 20;
const FLUSH_INTERVAL_MS = 10_000;
const MAX_RETRY_ATTEMPTS = 3;
const INITIAL_BACKOFF_MS = 1_000;

const TOKEN_STORAGE_KEY = 'trackflow_token';
const SESSION_ID_STORAGE_KEY = 'trackflow_telemetry_session_id';
const SESSION_TOKEN_TAG_KEY = 'trackflow_telemetry_token_tag';

export interface TelemetryEnvelope {
  eventId: string;
  timestamp: string;
  sessionId: string;
  userId: string | null;
  event_type: string;
  schemaVersion: string;
  requestId: string;
  properties: Record<string, unknown>;
}

/**
 * Allowlists cerrados sincronizados 1 a 1 con `docs/telemetry/event-schemas.json`.
 * Cualquier clave fuera de la lista permitida para ese `event_type` se descarta antes de encolar.
 */
const EVENT_PROPERTY_ALLOWLISTS: Readonly<Record<string, readonly string[]>> = {
  inbound_order_created: [
    'warehouse',
    'country',
    'client_id',
    'product_id',
    'product_category',
    'quantity',
    'order_id',
    'reference',
    'resulting_stock',
  ],
  outbound_order_created: [
    'warehouse',
    'country',
    'client_id',
    'product_id',
    'product_category',
    'quantity',
    'order_id',
    'exit_reason',
    'resulting_stock',
  ],
  stock_threshold_triggered: [
    'warehouse',
    'country',
    'client_id',
    'product_id',
    'product_category',
    'quantity',
    'previous_stock',
    'threshold_quantity',
    'severity',
    'trigger_order_id',
  ],
  direct_stock_edit_rejected: [
    'warehouse',
    'country',
    'client_id',
    'product_id',
    'product_category',
    'quantity',
    'attempted_endpoint',
    'http_method',
    'rejected_field',
    'actor_role',
  ],
  inventory_discrepancy_detected: [
    'warehouse',
    'country',
    'client_id',
    'product_id',
    'product_category',
    'quantity',
    'system_stock',
    'actual_stock',
    'discrepancy_direction',
    'detection_source',
    'incident_id',
  ],
  product_created: [
    'warehouse',
    'country',
    'client_id',
    'product_id',
    'product_category',
    'quantity',
    'sku_db_id',
  ],
  inventory_order_validation_failed: [
    'warehouse',
    'product_id',
    'order_movement_type',
    'failed_field',
    'error_code',
    'http_status',
  ],
  outbound_stock_insufficient_rejected: [
    'warehouse',
    'country',
    'client_id',
    'product_id',
    'product_category',
    'quantity',
    'available_stock',
    'deficit_quantity',
    'other_warehouse_stock',
  ],
  inventory_order_form_abandoned: [
    'order_movement_type',
    'warehouse',
    'fields_touched_count',
    'last_field_interacted',
    'had_validation_error',
    'time_spent_ms',
  ],
  incident_created: [
    'incident_id',
    'category',
    'origin',
    'branch',
    'country',
    'initial_status',
    'description_length',
  ],
  incident_status_transitioned: [
    'incident_id',
    'category',
    'branch',
    'previous_status',
    'new_status',
    'time_in_previous_status_sec',
    'is_terminal',
  ],
  supplier_rate_updated: [
    'supplier_id',
    'country',
    'currency',
    'previous_rate',
    'new_rate',
    'rate_delta_pct',
    'supplier_status',
  ],
  auth_login_succeeded: ['actor_role', 'auth_method'],
  auth_login_failed: [
    'failure_reason',
    'email_domain',
    'email_hash_sha256',
    'ip_subnet_masked',
  ],
  session_expired: ['interrupted_route', 'failed_api_path', 'session_age_sec'],
  api_latency_recorded: [
    'http_method',
    'route_template',
    'status_code',
    'duration_ms',
    'cache_status',
    'warehouse_filter',
  ],
  page_load_measured: [
    'route_path',
    'lcp_ms',
    'ttfb_ms',
    'hydration_ms',
    'viewport_category',
    'connection_effective_type',
  ],
  frontend_error_uncaught: [
    'route_path',
    'component_name',
    'error_name',
    'sanitized_message',
    'is_network_failure',
    'occurrences_suppressed',
  ],
  backend_storage_failed: [
    'storage_engine',
    'operation',
    'route_template',
    'exception_class',
    'http_status_returned',
  ],
  backoffice_section_viewed: [
    'section_id',
    'route_path',
    'previous_section_id',
    'dwell_time_previous_ms',
    'actor_role',
  ],
};

const EMAIL_PATTERN = /[\w.+-]+@[\w-]+\.[\w.-]+/g;
const JWT_PATTERN = /eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/g;
const TOKEN_QUERY_PATTERN = /([?&]token=)[^&\s]+/gi;

function generateUuid(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (ch) => {
    const rand = Math.floor(Math.random() * 16);
    const val = ch === 'x' ? rand : (rand & 0x3) | 0x8;
    return val.toString(16);
  });
}

function sanitizeStringValue(raw: string): string {
  return raw
    .replace(EMAIL_PATTERN, '[REDACTED_EMAIL]')
    .replace(JWT_PATTERN, '[REDACTED_JWT]')
    .replace(TOKEN_QUERY_PATTERN, '$1[REDACTED_TOKEN]');
}

function filterAndSanitizeProperties(
  eventType: string,
  rawProps: Record<string, unknown>,
): Record<string, unknown> {
  const allowlist = EVENT_PROPERTY_ALLOWLISTS[eventType];
  const keysToKeep = allowlist ?? Object.keys(rawProps);
  const clean: Record<string, unknown> = {};

  for (const key of keysToKeep) {
    if (!Object.prototype.hasOwnProperty.call(rawProps, key)) {
      continue;
    }
    const val = rawProps[key];
    if (val === undefined) {
      continue;
    }
    if (typeof val === 'string') {
      clean[key] = sanitizeStringValue(val);
    } else {
      clean[key] = val;
    }
  }
  return clean;
}

function decodeBase64Url(segment: string): string | null {
  try {
    const normalized = segment.replace(/-/g, '+').replace(/_/g, '/');
    const padded = normalized.padEnd(Math.ceil(normalized.length / 4) * 4, '=');
    if (typeof atob === 'function') {
      return atob(padded);
    }
    if (typeof Buffer !== 'undefined') {
      return Buffer.from(padded, 'base64').toString('utf-8');
    }
    return null;
  } catch {
    return null;
  }
}

function readStoredJwt(): string | null {
  if (typeof window === 'undefined') {
    return null;
  }
  try {
    return window.localStorage.getItem(TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

function extractUserIdFromJwt(token: string | null): string | null {
  if (!token) {
    return null;
  }
  const parts = token.split('.');
  if (parts.length < 2 || !parts[1]) {
    return null;
  }
  const jsonText = decodeBase64Url(parts[1]);
  if (!jsonText) {
    return null;
  }
  try {
    const parsed = JSON.parse(jsonText) as { sub?: unknown };
    if (typeof parsed.sub === 'string' && parsed.sub.trim().length > 0) {
      const sub = parsed.sub.trim();
      return sub.startsWith('usr_') ? sub : `usr_${sub}`;
    }
    if (typeof parsed.sub === 'number') {
      return `usr_${parsed.sub}`;
    }
    return null;
  } catch {
    return null;
  }
}

function resolveTelemetryEndpoint(): string | null {
  const configured = process.env.NEXT_PUBLIC_TELEMETRY_ENDPOINT;
  if (!configured || configured.trim().length === 0) {
    return null;
  }
  const trimmed = configured.trim();
  // Si el usuario abre el backoffice en un dominio de GitHub Codespaces y la variable
  // apunta a localhost:8000, adapta automáticamente el host al puerto 8000 del Codespace.
  if (
    typeof window !== 'undefined' &&
    window.location?.hostname?.endsWith('.app.github.dev') &&
    trimmed.includes('localhost:8000')
  ) {
    const codespaceHost = window.location.hostname.replace(
      /-\d+(?=\.app\.github\.dev$)/,
      '-8000',
    );
    return trimmed.replace(
      /^https?:\/\/localhost:8000/,
      `${window.location.protocol}//${codespaceHost}`,
    );
  }
  return trimmed;
}

class TelemetryServiceImpl {
  private queue: TelemetryEnvelope[] = [];
  private flushTimer: ReturnType<typeof setTimeout> | null = null;
  private memorySessionId: string | null = null;
  private lastTokenTag: string | null = null;
  private lifecycleBound = false;

  private ensureLifecycleListeners(): void {
    if (this.lifecycleBound || typeof document === 'undefined') {
      return;
    }
    this.lifecycleBound = true;
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'hidden') {
        this.flushWithBeacon();
      }
    });
  }

  private resolveSessionId(currentToken: string | null): string {
    const tokenTag = currentToken ? currentToken.slice(-16) : 'anon';

    if (typeof window !== 'undefined' && window.sessionStorage) {
      try {
        const storedSessionId = window.sessionStorage.getItem(SESSION_ID_STORAGE_KEY);
        const storedTag = window.sessionStorage.getItem(SESSION_TOKEN_TAG_KEY);

        // Si el usuario acaba de autenticarse (cambio de anon -> token o nuevo login),
        // se genera un nuevo sessionId limpio para la sesión autenticada.
        if (!storedSessionId || (tokenTag !== 'anon' && storedTag !== tokenTag)) {
          const freshId = generateUuid();
          window.sessionStorage.setItem(SESSION_ID_STORAGE_KEY, freshId);
          window.sessionStorage.setItem(SESSION_TOKEN_TAG_KEY, tokenTag);
          this.memorySessionId = freshId;
          this.lastTokenTag = tokenTag;
          return freshId;
        }
        return storedSessionId;
      } catch {
        // Fallback en memoria si sessionStorage está restringido
      }
    }

    if (!this.memorySessionId || (tokenTag !== 'anon' && this.lastTokenTag !== tokenTag)) {
      this.memorySessionId = generateUuid();
      this.lastTokenTag = tokenTag;
    }
    return this.memorySessionId;
  }

  private clearFlushTimer(): void {
    if (this.flushTimer !== null) {
      clearTimeout(this.flushTimer);
      this.flushTimer = null;
    }
  }

  private scheduleTimerFlush(): void {
    if (this.flushTimer !== null) {
      return;
    }
    this.flushTimer = setTimeout(() => {
      this.flushTimer = null;
      void this.flushAsync();
    }, FLUSH_INTERVAL_MS);
    (this.flushTimer as unknown as { unref?: () => void })?.unref?.();
  }

  public enqueue(eventType: string, properties: Record<string, unknown>): void {
    const normalizedType = eventType.trim();
    if (!normalizedType) {
      return;
    }

    this.ensureLifecycleListeners();

    const token = readStoredJwt();
    const envelope: TelemetryEnvelope = {
      eventId: generateUuid(),
      timestamp: new Date().toISOString(),
      sessionId: this.resolveSessionId(token),
      userId: normalizedType === 'auth_login_failed' ? null : extractUserIdFromJwt(token),
      event_type: normalizedType,
      schemaVersion: TELEMETRY_SCHEMA_VERSION,
      requestId: generateUuid(),
      properties: filterAndSanitizeProperties(normalizedType, properties),
    };

    this.queue.push(envelope);

    if (this.queue.length >= BATCH_SIZE_LIMIT) {
      this.clearFlushTimer();
      void this.flushAsync();
    } else {
      this.scheduleTimerFlush();
    }
  }

  private drainQueue(): TelemetryEnvelope[] {
    if (this.queue.length === 0) {
      return [];
    }
    const batch = this.queue.splice(0, this.queue.length);
    return batch;
  }

  private flushWithBeacon(): void {
    this.clearFlushTimer();
    const endpoint = resolveTelemetryEndpoint();
    const batch = this.drainQueue();
    if (!endpoint || batch.length === 0) {
      return;
    }

    const bodyJson = JSON.stringify({ events: batch });
    if (typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
      try {
        const blob = new Blob([bodyJson], { type: 'application/json' });
        const queued = navigator.sendBeacon(endpoint, blob);
        if (queued) {
          return;
        }
      } catch {
        // Fallback a fetch keepalive si sendBeacon falla
      }
    }

    if (typeof fetch === 'function') {
      void fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: bodyJson,
        keepalive: true,
      }).catch(() => undefined);
    }
  }

  private async flushAsync(): Promise<void> {
    const endpoint = resolveTelemetryEndpoint();
    const batch = this.drainQueue();
    if (!endpoint || batch.length === 0 || typeof fetch !== 'function') {
      return;
    }
    await this.sendBatchWithBackoff(endpoint, batch, 0);
  }

  private async sendBatchWithBackoff(
    endpoint: string,
    batch: TelemetryEnvelope[],
    attempt: number,
  ): Promise<void> {
    try {
      const response = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ events: batch }),
      });
      if (response.ok) {
        return;
      }
    } catch {
      // Fallo de red transitorio: gestionado mediante reintentos exponenciales abajo
    }

    if (attempt >= MAX_RETRY_ATTEMPTS) {
      // Tras 3 reintentos fallidos se descarta el lote sin bloquear la aplicación
      return;
    }

    const delayMs = INITIAL_BACKOFF_MS * 2 ** attempt;
    await new Promise<void>((resolve) => {
      setTimeout(resolve, delayMs);
    });
    await this.sendBatchWithBackoff(endpoint, batch, attempt + 1);
  }
}

const telemetrySingleton = new TelemetryServiceImpl();

/**
 * Única función pública de captura de telemetría en todo el backoffice.
 * Encola el evento con su sobre estándar y gestiona envío en lote sin bloquear la UI.
 */
export function track(
  eventType: string,
  properties: Record<string, unknown>,
): void {
  telemetrySingleton.enqueue(eventType, properties);
}
