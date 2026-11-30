'use client';

import Link from 'next/link';
import { useEffect, useMemo, useState } from 'react';
import type { FormEvent, ReactElement } from 'react';

import { AuthGuard } from '@/src/components/AuthGuard';
import { Sidebar } from '@/src/components/Sidebar';
import { track } from '@/src/services/telemetry';
import { fetchWithAuth } from '@/src/utils/api';

type Supplier = {
  id: number;
  name: string;
  country: string;
  categories: string[];
  rate_per_shipment: number;
  currency: string;
  service_zone: string;
  contact_email: string;
  notes: string | null;
  status: 'active' | 'suspended';
};

const fields = [
  { name: 'name', label: 'Nombre', type: 'text' },
  { name: 'country', label: 'País', type: 'text' },
  { name: 'categories', label: 'Categorías (separadas por coma)', type: 'text' },
  { name: 'rate_per_shipment', label: 'Tarifa por envío', type: 'number' },
  { name: 'currency', label: 'Moneda', type: 'text' },
  { name: 'service_zone', label: 'Zona de servicio', type: 'text' },
  { name: 'contact_email', label: 'Email de contacto', type: 'email' },
  { name: 'notes', label: 'Notas', type: 'text' },
] as const;

const inputClass = 'w-full min-w-0 rounded-md border border-slate-300 bg-white px-3 py-2 text-sm';
const buttonClass = 'rounded-md border border-slate-300 px-3 py-2 text-sm hover:bg-emerald-50 disabled:opacity-50';

async function apiRequest(path: string, init: RequestInit = {}): Promise<Response> {
  const response = await fetchWithAuth(`/api/suppliers${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...init.headers },
  });
  if (!response.ok) {
    const body: { detail?: string | { loc?: (string | number)[]; msg?: string }[] } =
      await response.json().catch(() => ({}));

    if (response.status === 404) {
      throw new Error('El proveedor solicitado ya no se encuentra en el directorio.');
    }
    if (response.status === 422 || response.status === 400) {
      const detail = Array.isArray(body?.detail)
        ? body.detail
            .map((item) => {
              const field = (item?.loc ?? []).slice(1).join('.');
              const msg = item?.msg ?? 'valor inválido';
              return field ? `${field}: ${msg}` : msg;
            })
            .join('; ')
        : typeof body?.detail === 'string'
          ? body.detail
          : 'Algunos datos del proveedor no son válidos.';
      throw new Error(`Revisa los datos ingresados (${detail}).`);
    }
    throw new Error(
      'No pudimos completar la operación en el directorio de proveedores. Por favor, inténtalo de nuevo.',
    );
  }
  return response;
}

async function parseSuppliersList(response: Response): Promise<Supplier[]> {
  try {
    const data: unknown = await response.json();
    return Array.isArray(data) ? (data as Supplier[]) : [];
  } catch {
    throw new Error('La respuesta del servidor no tiene un formato válido. Por favor, intenta recargar.');
  }
}

function SupplierDirectory(): ReactElement {
  const [suppliers, setSuppliers] = useState<Supplier[]>([]);
  const [query, setQuery] = useState('');
  const [reload, setReload] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setLoadFailed(false);
    setError(null);
    void apiRequest(query, { signal: controller.signal })
      .then((response) => parseSuppliersList(response))
      .then((data) => { if (!controller.signal.aborted) setSuppliers(data); })
      .catch((reason: unknown) => {
        if (!controller.signal.aborted) {
          setLoadFailed(true);
          setError(reason instanceof Error ? reason.message : 'No se pudo conectar con la API.');
        }
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [query, reload]);

  async function mutate(path: string, method: string, body?: unknown): Promise<boolean> {
    setSaving(true);
    setError(null);
    setSuccess(null);
    try {
      await apiRequest(path, { method, body: body === undefined ? null : JSON.stringify(body) });
      setSuccess(method === 'DELETE' ? 'Proveedor eliminado.' : 'Cambios guardados.');
      setReload((value) => value + 1);
      return true;
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : 'No se pudo conectar con la API.');
      return false;
    } finally {
      setSaving(false);
    }
  }

  async function createSupplier(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const text = (name: string): string => String(data.get(name) ?? '').trim();
    const saved = await mutate('', 'POST', {
      name: text('name'),
      country: text('country').toUpperCase(),
      categories: text('categories').split(',').map((category) => category.trim()).filter(Boolean),
      rate_per_shipment: Number(text('rate_per_shipment')),
      currency: text('currency').toUpperCase(),
      service_zone: text('service_zone'),
      contact_email: text('contact_email'),
      notes: text('notes') || null,
      status: 'active',
    });
    if (saved) form.reset();
  }

  function emitSupplierTelemetry(
    supplier: Supplier,
    nextRate: number,
    nextStatus: 'active' | 'suspended',
  ): void {
    const cleanCountry = (supplier.country || 'ES').trim().toUpperCase().slice(0, 3);
    const countryCode = cleanCountry.length >= 2 ? cleanCountry : 'ES';
    const rawCurr = (supplier.currency || '').trim().toUpperCase();
    const currencyCode = rawCurr === 'EUR' || rawCurr === 'USD' ? rawCurr : 'OTHER';
    const prevRate = supplier.rate_per_shipment > 0 ? supplier.rate_per_shipment : nextRate;
    const deltaPct =
      prevRate > 0 ? Math.round(((nextRate - prevRate) / prevRate) * 10_000) / 100 : 0;

    // Omite contact_email y notes según allowlist estricto de event-schemas.json
    track('supplier_rate_updated', {
      supplier_id: supplier.id,
      country: countryCode,
      currency: currencyCode,
      previous_rate: prevRate,
      new_rate: nextRate,
      rate_delta_pct: deltaPct,
      supplier_status: nextStatus,
    });
  }

  function filterSuppliers(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const filters = new URLSearchParams();
    const country = String(data.get('country') ?? '').trim().toUpperCase();
    const category = String(data.get('category') ?? '').trim();
    if (country) filters.set('country', country);
    if (category) filters.set('category', category);
    setQuery(filters.size > 0 ? `?${filters}` : '');
    setReload((value) => value + 1);
  }

  // Memoiza agregaciones operativas sobre el directorio completo para no recalcularlas
  // cuando cambian estados transitorios del formulario (saving, error, success).
  const directoryStats = useMemo(() => {
    let activeCount = 0;
    let suspendedCount = 0;
    const countries = new Set<string>();
    const categoriesSet = new Set<string>();
    const ratesByCurrency: Record<string, { sum: number; count: number }> = {};

    for (const item of suppliers) {
      if (item.status === 'active') activeCount += 1;
      else suspendedCount += 1;

      if (item.country) countries.add(item.country);
      for (const cat of item.categories ?? []) {
        if (cat) categoriesSet.add(cat);
      }

      const curr = item.currency || 'USD';
      const bucket = ratesByCurrency[curr] ?? { sum: 0, count: 0 };
      bucket.sum += item.rate_per_shipment;
      bucket.count += 1;
      ratesByCurrency[curr] = bucket;
    }

    const avgByCurrency = Object.entries(ratesByCurrency).map(([curr, { sum, count }]) => ({
      currency: curr,
      average: count > 0 ? (sum / count).toFixed(2) : '0.00',
    }));

    return {
      activeCount,
      suspendedCount,
      countriesCount: countries.size,
      categoriesCount: categoriesSet.size,
      avgByCurrency,
    };
  }, [suppliers]);

  return (
    <div className="min-h-screen bg-slate-50 md:pl-64">
      <Sidebar />
      <main className="mx-auto min-w-0 max-w-7xl px-4 py-8 sm:px-6">
        <div className="mb-6 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <h1 className="text-2xl font-bold text-slate-900">Directorio de Proveedores</h1>
          {suppliers.length > 0 && (
            <div className="flex flex-wrap items-center gap-2 text-xs font-semibold">
              <span className="rounded-full bg-emerald-100 px-3 py-1 text-emerald-800">
                Activos: {directoryStats.activeCount}
              </span>
              <span className="rounded-full bg-slate-200 px-3 py-1 text-slate-700">
                Suspendidos: {directoryStats.suspendedCount}
              </span>
              <span className="rounded-full bg-sky-100 px-3 py-1 text-sky-800">
                Países: {directoryStats.countriesCount} · Categorías: {directoryStats.categoriesCount}
              </span>
              {directoryStats.avgByCurrency.map((entry) => (
                <span key={entry.currency} className="rounded-full border border-slate-200 bg-white px-3 py-1 text-slate-700">
                  Media {entry.currency}: {entry.average}
                </span>
              ))}
            </div>
          )}
        </div>
        {error && (
          <div role="alert" className="mb-4 rounded-lg border-l-4 border-red-600 bg-red-50 p-4 text-sm text-red-800">
            <p className="font-semibold">{error}</p>
            <div className="mt-2 flex flex-wrap items-center gap-3">
              <button
                type="button"
                onClick={() => setReload((value) => value + 1)}
                className="rounded-md bg-red-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-red-700"
              >
                Reintentar
              </button>
              <Link href="/" className="text-xs font-semibold text-red-800 underline hover:text-red-950">
                Volver al Centro de Control
              </Link>
            </div>
          </div>
        )}
        {success && <p role="status" className="mb-4 border-l-4 border-emerald-600 bg-emerald-50 p-3 text-sm text-emerald-800">{success}</p>}

        <section className="border-y border-slate-200 py-6" aria-labelledby="new-supplier-heading">
          <h2 id="new-supplier-heading" className="mb-4 text-lg font-semibold">Nuevo proveedor</h2>
          <form onSubmit={createSupplier}>
            <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
              {fields.map((field) => (
                <div key={field.name} className="min-w-0">
                  <label htmlFor={`supplier-${field.name}`} className="mb-1 block text-sm font-medium">{field.label}</label>
                  <input id={`supplier-${field.name}`} name={field.name} type={field.type}
                    required={field.name !== 'notes'} className={inputClass}
                    min={field.type === 'number' ? '0.00000001' : undefined}
                    step={field.type === 'number' ? 'any' : undefined} />
                </div>
              ))}
            </div>
            <button disabled={saving} className={`${buttonClass} mt-4 bg-emerald-600 text-white`} type="submit">Crear proveedor</button>
          </form>
        </section>

        <form onSubmit={filterSuppliers} onReset={() => { setQuery(''); setReload((value) => value + 1); }}
          className="flex flex-wrap items-end gap-3 border-b border-slate-200 py-5">
          <div><label htmlFor="filter-country" className="mb-1 block text-sm">País</label><input id="filter-country" name="country" className={inputClass} /></div>
          <div><label htmlFor="filter-category" className="mb-1 block text-sm">Categoría</label><input id="filter-category" name="category" className={inputClass} /></div>
          <button className={buttonClass} type="submit">Filtrar</button>
          <button className={buttonClass} type="reset" title="Limpiar filtros" aria-label="Limpiar filtros">&#215;</button>
          <button className={buttonClass} type="button" title="Recargar proveedores" aria-label="Recargar proveedores" onClick={() => setReload((value) => value + 1)}>&#8635;</button>
        </form>

        <section className="py-6" aria-labelledby="suppliers-heading">
          <h2 id="suppliers-heading" className="mb-4 text-lg font-semibold">Proveedores</h2>
          <div className="overflow-x-auto" role="region" aria-label="Tabla de proveedores" aria-busy={loading} tabIndex={0}>
            <table className="w-full min-w-[1100px] border-collapse text-left text-sm">
              <thead className="bg-slate-100 text-slate-600"><tr>
                {['Proveedor', 'País', 'Categorías', 'Tarifa por envío', 'Zona de servicio', 'Contacto', 'Notas', 'Estado', 'Acciones'].map((heading) => <th key={heading} scope="col" className="p-3">{heading}</th>)}
              </tr></thead>
              <tbody>
                {loading || loadFailed || suppliers.length === 0 ? (
                  <tr>
                    <td colSpan={9} className="p-8 text-center text-slate-500">
                      {loading ? (
                        'Cargando proveedores...'
                      ) : loadFailed ? (
                        <div className="flex flex-col items-center gap-2">
                          <span>No se pudieron cargar los proveedores.</span>
                          <button
                            type="button"
                            onClick={() => setReload((value) => value + 1)}
                            className="rounded-md border border-slate-300 bg-white px-3 py-1 text-xs font-semibold text-slate-700 hover:bg-slate-50"
                          >
                            Reintentar carga
                          </button>
                        </div>
                      ) : (
                        'No hay proveedores para estos filtros.'
                      )}
                    </td>
                  </tr>
                ) : suppliers.map((supplier) => (
                  <tr key={supplier.id} className="border-b border-slate-200 align-top">
                    <td className="max-w-48 break-words p-3 font-medium">{supplier.name ?? '—'}</td>
                    <td className="p-3">{supplier.country ?? '—'}</td>
                    <td className="max-w-40 break-words p-3">{(supplier.categories ?? []).join(', ') || '—'}</td>
                    <td className="p-3">
                      <form className="flex items-center gap-2" onSubmit={(event) => {
                        event.preventDefault();
                        const data = new FormData(event.currentTarget);
                        const nextRate = Number(data.get('rate_per_shipment'));
                        void mutate(`/${supplier.id}/rate`, 'PATCH', { rate_per_shipment: nextRate }).then((ok) => {
                          if (ok && Number.isFinite(nextRate) && nextRate > 0) {
                            emitSupplierTelemetry(supplier, nextRate, supplier.status);
                          }
                        });
                      }}>
                        <input key={supplier.rate_per_shipment} aria-label={`Tarifa de ${supplier.name}`} name="rate_per_shipment" type="number" min="0.00000001" step="any" required defaultValue={supplier.rate_per_shipment} className={`${inputClass} w-24`} />
                        <span>{supplier.currency}</span>
                        <button disabled={saving} className={buttonClass} title="Guardar tarifa" aria-label={`Guardar tarifa de ${supplier.name}`}>&#10003;</button>
                      </form>
                    </td>
                    <td className="max-w-40 break-words p-3">{supplier.service_zone}</td>
                    <td className="max-w-56 break-words p-3"><a className="text-emerald-700 underline" href={`mailto:${supplier.contact_email}`}>{supplier.contact_email}</a></td>
                    <td className="max-w-48 break-words p-3">{supplier.notes ?? '-'}</td>
                    <td className="p-3">{supplier.status === 'active' ? 'Activo' : 'Suspendido'}</td>
                    <td className="p-3"><div className="flex gap-2">
                      <button disabled={saving} className={buttonClass} title={supplier.status === 'active' ? 'Suspender proveedor' : 'Activar proveedor'} onClick={() => {
                        const nextStatus: 'active' | 'suspended' = supplier.status === 'active' ? 'suspended' : 'active';
                        void mutate(`/${supplier.id}/status`, 'PATCH', { status: nextStatus }).then((ok) => {
                          if (ok) {
                            emitSupplierTelemetry(supplier, supplier.rate_per_shipment, nextStatus);
                          }
                        });
                      }}>{supplier.status === 'active' ? 'Suspender' : 'Activar'}</button>
                      <button disabled={saving} className={`${buttonClass} text-red-700`} onClick={() => {
                        if (window.confirm(`¿Eliminar a ${supplier.name}?`)) void mutate(`/${supplier.id}`, 'DELETE');
                      }}>Eliminar</button>
                    </div></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      </main>
    </div>
  );
}

/** Muestra el directorio de proveedores solo a usuarios autenticados. */
export default function SuppliersPage(): ReactElement {
  return <AuthGuard><SupplierDirectory /></AuthGuard>;
}