'use client';

import { useState } from 'react';
import type { FormEvent, ReactElement } from 'react';

import { AuthGuard } from '@/src/components/AuthGuard';
import { Sidebar } from '@/src/components/Sidebar';
import { askKnowledgeBase } from '@/src/utils/knowledgeApi';

const SUGGESTED_QUESTIONS: string[] = [
  '¿Cuál es la ventana de devolución estándar y cuándo cubre TrackFlow el envío?',
  '¿Qué transportista cubre mejor Aragón rural y quién aprueba excepciones?',
  '¿Se garantiza el SLA de entrega durante Black Friday o rebajas de enero?',
  'Un prospecto moverá 60 m³ al mes, ¿podemos ofrecerle descuento directo de almacenamiento?',
];

function KnowledgeAssistantDashboard(): ReactElement {
  const [question, setQuestion] = useState<string>('');
  const [answer, setAnswer] = useState<string | null>(null);
  const [lastAskedQuestion, setLastAskedQuestion] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);

  async function submitQuestion(textToAsk: string): Promise<void> {
    const cleaned = textToAsk.trim();
    if (!cleaned) {
      setError('Escribe una consulta para el asistente comercial.');
      return;
    }

    setLoading(true);
    setError(null);
    setAnswer(null);
    setLastAskedQuestion(cleaned);

    try {
      const result = await askKnowledgeBase(cleaned);
      setAnswer(result.answer);
    } catch (err: unknown) {
      setError(
        err instanceof Error
          ? err.message
          : 'Error inesperado al consultar la base de conocimiento.',
      );
    } finally {
      setLoading(false);
    }
  }

  function handleFormSubmit(event: FormEvent<HTMLFormElement>): void {
    event.preventDefault();
    void submitQuestion(question);
  }

  function handleQuickQuestion(preset: string): void {
    setQuestion(preset);
    void submitQuestion(preset);
  }

  return (
    <div className="min-h-screen bg-slate-50 text-slate-900 dark:bg-slate-950 dark:text-slate-100 md:pl-64">
      <Sidebar />
      <main className="mx-auto max-w-5xl px-4 py-8 sm:px-6">
        <header className="mb-6 rounded-2xl border border-slate-200 bg-white p-6 shadow-xs dark:border-slate-800 dark:bg-slate-900">
          <span className="text-xs font-bold uppercase tracking-wider text-emerald-700 dark:text-emerald-400">
            Área Comercial · Account Managers TrackFlow
          </span>
          <h1 className="mt-1 text-2xl font-bold text-slate-900 dark:text-slate-50 sm:text-3xl">
            Asistente Comercial RAG — Base de Conocimiento
          </h1>
          <p className="mt-1.5 max-w-3xl text-sm text-slate-600 dark:text-slate-300">
            Consulta en lenguaje natural políticas de devoluciones, SLAs de entrega, cobertura de
            transportistas (LA y Zaragoza) y tarifas de almacenamiento sin prometer condiciones
            fuera de contrato.
          </p>
        </header>

        <section className="rounded-2xl border border-slate-200 bg-white p-6 shadow-xs dark:border-slate-800 dark:bg-slate-900">
          <form onSubmit={handleFormSubmit} className="space-y-4">
            <label
              htmlFor="knowledge-question-input"
              className="block text-sm font-semibold text-slate-700 dark:text-slate-200"
            >
              Pregunta de prospección o llamada con cliente
            </label>
            <textarea
              id="knowledge-question-input"
              rows={3}
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              placeholder="Ej.: ¿Cuál es la ventana de devolución estándar y cómo manejan devoluciones internacionales?"
              className="w-full rounded-xl border border-slate-300 bg-white px-4 py-3 text-sm text-slate-900 shadow-xs transition focus:border-emerald-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
            />

            <div className="flex flex-wrap items-center justify-between gap-3">
              <button
                type="submit"
                disabled={loading}
                className="inline-flex items-center gap-2 rounded-xl bg-emerald-600 px-5 py-2.5 text-sm font-semibold text-white transition hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-60"
              >
                {loading ? 'Consultando base de conocimiento...' : 'Consultar asistente'}
              </button>
              <span className="text-xs text-slate-500 dark:text-slate-400">
                Fuente: `trackflow_knowledge` (Qdrant + LLM 4Geeks)
              </span>
            </div>
          </form>

          <div className="mt-5 border-t border-slate-100 pt-4 dark:border-slate-800">
            <p className="mb-2 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Preguntas frecuentes de llamada comercial
            </p>
            <div className="flex flex-wrap gap-2">
              {SUGGESTED_QUESTIONS.map((preset) => (
                <button
                  key={preset}
                  type="button"
                  disabled={loading}
                  onClick={() => handleQuickQuestion(preset)}
                  className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-left text-xs text-slate-700 transition hover:border-emerald-400 hover:bg-emerald-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:border-emerald-500 dark:hover:bg-slate-700"
                >
                  {preset}
                </button>
              ))}
            </div>
          </div>
        </section>

        {loading && (
          <div
            role="status"
            className="mt-6 rounded-2xl border border-sky-200 bg-sky-50 p-5 text-sm text-sky-900 dark:border-sky-800 dark:bg-sky-950/60 dark:text-sky-200"
          >
            Recuperando políticas relevantes en Qdrant y redactando respuesta fundamentada...
          </div>
        )}

        {error && (
          <div
            role="alert"
            className="mt-6 rounded-2xl border border-rose-200 bg-rose-50 p-5 text-sm text-rose-800 dark:border-rose-800 dark:bg-rose-950/60 dark:text-rose-200"
          >
            <strong className="font-semibold">Error en la consulta: </strong>
            {error}
          </div>
        )}

        {answer && !loading && (
          <section className="mt-6 rounded-2xl border border-emerald-200 bg-white p-6 shadow-xs dark:border-emerald-900 dark:bg-slate-900">
            {lastAskedQuestion && (
              <p className="mb-3 text-xs font-medium text-slate-500 dark:text-slate-400">
                Consulta: &ldquo;{lastAskedQuestion}&rdquo;
              </p>
            )}
            <h2 className="mb-2 text-base font-bold text-slate-900 dark:text-slate-50">
              Respuesta del Asistente TrackFlow
            </h2>
            <div className="whitespace-pre-line text-sm leading-relaxed text-slate-700 dark:text-slate-200">
              {answer}
            </div>
          </section>
        )}
      </main>
    </div>
  );
}

export default function KnowledgePage(): ReactElement {
  return (
    <AuthGuard>
      <KnowledgeAssistantDashboard />
    </AuthGuard>
  );
}
