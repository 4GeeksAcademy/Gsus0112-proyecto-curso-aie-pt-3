/**
 * Normalizadores de vocabulario de dominio de TrackFlow para eventos de telemetría.
 * Garantizan que los valores enviados a `track()` respeten exactamente las entidades
 * y enumeraciones definidas en `trackflow-BRIEFING.md` y `docs/telemetry/event-schemas.json`.
 */

import type { WarehouseCode } from '../lib/inventory';

export type CanonicalWarehouse = 'los_angeles' | 'zaragoza';
export type CanonicalCountry = 'US' | 'ES';

export function toCanonicalWarehouse(warehouse: WarehouseCode | string): CanonicalWarehouse {
  return warehouse.toUpperCase() === 'ZGZ' ? 'zaragoza' : 'los_angeles';
}

export function toCountryByWarehouse(warehouse: WarehouseCode | string): CanonicalCountry {
  return warehouse.toUpperCase() === 'ZGZ' ? 'ES' : 'US';
}

export function toCountryByBranch(branch: string): CanonicalCountry {
  return branch.startsWith('la_') ? 'US' : 'ES';
}

export function toClientSlug(clientName: string): string {
  const normalized = clientName
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '');
  return normalized || 'unknown_client';
}

export function normalizeRouteTemplate(rawPath: string): string {
  const withoutQuery = rawPath.split('?')[0]?.split('#')[0] ?? '/';
  return withoutQuery
    .replace(/\/\d+(?=\/|$)/g, '/{id}')
    .replace(/\/[0-9a-f]{8}-[0-9a-f-]{27}(?=\/|$)/gi, '/{uuid}');
}

export function mapPathnameToSectionId(
  pathname: string,
  hash: string = '',
):
  | 'resumen'
  | 'inventario_skus'
  | 'orden_entrada'
  | 'orden_salida'
  | 'historial_ordenes'
  | 'incidencias'
  | 'proveedores'
  | 'mi_perfil' {
  if (pathname.includes('/inventory/orders/inbound')) return 'orden_entrada';
  if (pathname.includes('/inventory/orders/outbound')) return 'orden_salida';
  if (pathname.includes('/inventory/orders')) return 'historial_ordenes';
  if (pathname.includes('/inventory')) return 'inventario_skus';
  if (pathname.startsWith('/incidents')) return 'incidencias';
  if (pathname.startsWith('/suppliers')) return 'proveedores';
  if (pathname.startsWith('/account')) return 'mi_perfil';
  if (hash === '#incidencias') return 'incidencias';
  return 'resumen';
}

export function extractWarehouseFilterFromPath(
  rawPath: string,
): 'los_angeles' | 'zaragoza' | 'all' | null {
  const queryIndex = rawPath.indexOf('?');
  if (queryIndex !== -1) {
    const params = new URLSearchParams(rawPath.slice(queryIndex + 1));
    const wh = params.get('warehouse')?.toUpperCase();
    if (wh === 'LA' || wh === 'LOS_ANGELES') return 'los_angeles';
    if (wh === 'ZGZ' || wh === 'ZARAGOZA') return 'zaragoza';
  }
  if (rawPath.startsWith('/inventory/products') || rawPath.startsWith('/inventory/orders')) {
    return 'all';
  }
  return null;
}

export function extractJwtSessionAgeSec(token: string | null): number | null {
  if (!token) return null;
  const parts = token.split('.');
  if (parts.length < 2 || !parts[1]) return null;
  try {
    const normalized = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    const padded = normalized.padEnd(Math.ceil(normalized.length / 4) * 4, '=');
    const json =
      typeof atob === 'function'
        ? atob(padded)
        : typeof Buffer !== 'undefined'
          ? Buffer.from(padded, 'base64').toString('utf-8')
          : null;
    if (!json) return null;
    const payload = JSON.parse(json) as { iat?: unknown };
    if (typeof payload.iat === 'number' && Number.isFinite(payload.iat)) {
      return Math.max(0, Math.floor(Date.now() / 1000 - payload.iat));
    }
    return null;
  } catch {
    return null;
  }
}
