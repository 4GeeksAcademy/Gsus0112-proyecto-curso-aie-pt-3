'use client';

import { usePathname } from 'next/navigation';
import { useReportWebVitals } from 'next/web-vitals';
import { useEffect, useRef } from 'react';

import { useAuth } from '../contexts/AuthContext';
import { track } from '../services/telemetry';
import {
  mapPathnameToSectionId,
  normalizeRouteTemplate,
} from '../utils/telemetryFormatters';

const ERROR_THROTTLE_WINDOW_MS = 60_000;
const SECTION_VIEW_DEBOUNCE_MS = 1_000;

type ErrorBucket = {
  lastEmittedAt: number;
  suppressed: number;
};

function detectViewportCategory(): 'mobile' | 'tablet' | 'desktop' {
  if (typeof window === 'undefined') return 'desktop';
  if (window.innerWidth < 768) return 'mobile';
  if (window.innerWidth < 1024) return 'tablet';
  return 'desktop';
}

function detectConnectionType(): '4g' | '3g' | '2g' | 'slow-2g' | 'unknown' {
  if (typeof navigator === 'undefined') return 'unknown';
  const navWithConn = navigator as Navigator & {
    connection?: { effectiveType?: string };
  };
  const effective = navWithConn.connection?.effectiveType;
  if (
    effective === '4g' ||
    effective === '3g' ||
    effective === '2g' ||
    effective === 'slow-2g'
  ) {
    return effective;
  }
  return 'unknown';
}

function readNavigationTtfbMs(): number {
  if (typeof performance === 'undefined' || typeof performance.getEntriesByType !== 'function') {
    return 0;
  }
  const navEntries = performance.getEntriesByType('navigation') as PerformanceNavigationTiming[];
  const first = navEntries[0];
  if (!first) return 0;
  return Math.max(0, Math.round(first.responseStart - first.requestStart));
}

/**
 * Observador transversal de telemetría montado una sola vez en `RootLayout`.
 * Captura:
 * 1. Errores globales no capturados (`window.onerror` y `unhandledrejection`) con throttle de 60 s.
 * 2. Web Vitals (`LCP` / `TTFB`) por ruta mediante `useReportWebVitals`.
 * 3. Navegación efectiva entre secciones del backoffice con debounce de 1,000 ms y tiempo de permanencia.
 */
export function TelemetryObserver(): null {
  const pathname = usePathname() ?? '/';
  const { user, isAuthenticated } = useAuth();

  const errorBucketsRef = useRef<Map<string, ErrorBucket>>(new Map());
  const reportedVitalsRoutesRef = useRef<Set<string>>(new Set());
  const previousSectionRef = useRef<{ id: string; enteredAt: number } | null>(null);

  // 1. Web Vitals (LCP + TTFB asociado) por ruta visitada
  useReportWebVitals((metric) => {
    if (metric.name !== 'LCP') {
      return;
    }
    const cleanRoute = normalizeRouteTemplate(pathname);
    if (reportedVitalsRoutesRef.current.has(cleanRoute)) {
      return;
    }
    reportedVitalsRoutesRef.current.add(cleanRoute);

    track('page_load_measured', {
      route_path: cleanRoute,
      lcp_ms: Math.round(metric.value * 100) / 100,
      ttfb_ms: readNavigationTtfbMs(),
      hydration_ms:
        typeof performance !== 'undefined' ? Math.round(performance.now()) : null,
      viewport_category: detectViewportCategory(),
      connection_effective_type: detectConnectionType(),
    });
  });

  // 2. Captura global de errores no controlados (window.onerror + unhandledrejection)
  useEffect(() => {
    const emitThrottledError = (
      errorName: string,
      rawMessage: string,
      componentName: string,
      isNetworkFailure: boolean,
    ): void => {
      const routePath =
        typeof window !== 'undefined'
          ? normalizeRouteTemplate(window.location.pathname)
          : '/';
      const trimmedMessage = (rawMessage || 'Unhandled frontend error').slice(0, 200);
      const fingerprint = `${errorName}:${componentName}:${trimmedMessage.slice(0, 80)}`;
      const now = Date.now();
      const existing = errorBucketsRef.current.get(fingerprint);

      if (existing && now - existing.lastEmittedAt < ERROR_THROTTLE_WINDOW_MS) {
        existing.suppressed += 1;
        return;
      }

      const suppressedCount = existing?.suppressed ?? 0;
      errorBucketsRef.current.set(fingerprint, {
        lastEmittedAt: now,
        suppressed: 0,
      });

      track('frontend_error_uncaught', {
        route_path: routePath,
        component_name: componentName,
        error_name: errorName.slice(0, 80),
        sanitized_message: trimmedMessage,
        is_network_failure: isNetworkFailure,
        occurrences_suppressed: suppressedCount,
      });
    };

    const handleWindowError = (event: ErrorEvent): void => {
      const errName = event.error instanceof Error ? event.error.name : 'WindowError';
      const errMsg = event.message || (event.error instanceof Error ? event.error.message : 'Script error');
      const isNet = /network|fetch|failed to load/i.test(errMsg);
      emitThrottledError(errName, errMsg, 'window.onerror', isNet);
    };

    const handleUnhandledRejection = (event: PromiseRejectionEvent): void => {
      const reason = event.reason;
      const errName = reason instanceof Error ? reason.name : 'UnhandledPromiseRejection';
      const errMsg =
        reason instanceof Error
          ? reason.message
          : typeof reason === 'string'
            ? reason
            : 'Unhandled promise rejection';
      const isNet = reason instanceof TypeError || /network|fetch|conectar/i.test(errMsg);
      emitThrottledError(errName, errMsg, 'window.unhandledrejection', isNet);
    };

    window.addEventListener('error', handleWindowError);
    window.addEventListener('unhandledrejection', handleUnhandledRejection);
    return () => {
      window.removeEventListener('error', handleWindowError);
      window.removeEventListener('unhandledrejection', handleUnhandledRejection);
    };
  }, []);

  // 3. Navegación entre módulos autenticados con debounce de 1,000 ms
  useEffect(() => {
    if (!isAuthenticated || !user) {
      return;
    }

    const recordView = (): void => {
      const hash = typeof window !== 'undefined' ? window.location.hash : '';
      const cleanRoute = normalizeRouteTemplate(pathname);
      const sectionId = mapPathnameToSectionId(cleanRoute, hash);
      const now = Date.now();
      const prev = previousSectionRef.current;

      if (prev && prev.id === sectionId) {
        return;
      }

      const dwellMs = prev ? Math.max(0, now - prev.enteredAt) : null;
      previousSectionRef.current = { id: sectionId, enteredAt: now };

      track('backoffice_section_viewed', {
        section_id: sectionId,
        route_path: cleanRoute,
        previous_section_id: prev ? prev.id : null,
        dwell_time_previous_ms: dwellMs,
        actor_role: user.role,
      });
    };

    const timer = window.setTimeout(recordView, SECTION_VIEW_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [pathname, isAuthenticated, user]);

  return null;
}
