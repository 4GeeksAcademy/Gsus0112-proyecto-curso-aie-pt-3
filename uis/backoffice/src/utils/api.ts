import { track } from '../services/telemetry';
import {
  extractJwtSessionAgeSec,
  extractWarehouseFilterFromPath,
  normalizeRouteTemplate,
} from './telemetryFormatters';

const TOKEN_STORAGE_KEY = 'trackflow_token';
const LOGIN_PATH = '/login';

/** Resuelve la URL de la API: variable de entorno, puerto 8000 del Codespace o localhost. */
export function resolveApiBaseUrl(): string {
  const configured = process.env.NEXT_PUBLIC_API_URL || process.env.NEXT_PUBLIC_INVENTORY_API_URL;
  if (configured) {
    return configured.replace(/\/$/, '');
  }
  if (typeof window !== 'undefined' && window.location.hostname.endsWith('.app.github.dev')) {
    const host = window.location.hostname.replace(/-\d+(?=\.app\.github\.dev$)/, '-8000');
    return `${window.location.protocol}//${host}`;
  }
  return 'http://localhost:8000';
}

export const API_BASE_URL = resolveApiBaseUrl();

export function getToken(): string | null {
  if (typeof window === 'undefined') {
    return null;
  }
  try {
    return window.localStorage.getItem(TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string): void {
  if (typeof window === 'undefined') {
    return;
  }
  try {
    window.localStorage.setItem(TOKEN_STORAGE_KEY, token);
  } catch {
    // Ignore storage quota or privacy-mode restrictions gracefully.
  }
}

export function clearToken(): void {
  if (typeof window === 'undefined') {
    return;
  }
  try {
    window.localStorage.removeItem(TOKEN_STORAGE_KEY);
  } catch {
    // Ignore storage restrictions gracefully.
  }
}

/** Ejecuta `fetch` contra la API añadiendo el token JWT y gestionando la expiración de sesión. */
export async function fetchWithAuth(path: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  const token = getToken();
  if (token !== null) {
    headers.set('Authorization', `Bearer ${token}`);
  }

  const startedAt = typeof performance !== 'undefined' ? performance.now() : Date.now();
  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, { ...init, headers });
  } catch (error: unknown) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw error;
    }
    throw new Error('No se pudo conectar con el servidor. Comprueba tu conexión e inténtalo de nuevo.');
  }

  const elapsedMs =
    Math.round(
      Math.max(0, (typeof performance !== 'undefined' ? performance.now() : Date.now()) - startedAt) *
        100,
    ) / 100;
  const method = (init.method ?? 'GET').toUpperCase();
  if (
    (method === 'GET' ||
      method === 'POST' ||
      method === 'PUT' ||
      method === 'PATCH' ||
      method === 'DELETE') &&
    (method !== 'GET' || elapsedMs >= 200 || response.status >= 400 || Math.random() < 0.25)
  ) {
    const rawCache = response.headers?.get?.('X-Cache')?.toLowerCase();
    const cacheStatus = rawCache === 'hit' ? 'hit' : rawCache === 'miss' ? 'miss' : 'bypass';
    track('api_latency_recorded', {
      http_method: method,
      route_template: normalizeRouteTemplate(path),
      status_code: response.status,
      duration_ms: elapsedMs,
      cache_status: cacheStatus,
      warehouse_filter: extractWarehouseFilterFromPath(path),
    });
  }

  if (response.status === 401) {
    const isOutsideLogin =
      typeof window !== 'undefined' && window.location.pathname !== LOGIN_PATH;
    if (isOutsideLogin) {
      track('session_expired', {
        interrupted_route: normalizeRouteTemplate(window.location.pathname || '/'),
        failed_api_path: normalizeRouteTemplate(path),
        session_age_sec: extractJwtSessionAgeSec(token),
      });
    }
    clearToken();
    // Avoids a reload loop if the login page itself triggers a 401.
    if (isOutsideLogin) {
      window.location.href = LOGIN_PATH;
    }
  }
  return response;
}
