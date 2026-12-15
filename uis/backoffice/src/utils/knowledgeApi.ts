import { fetchWithAuth } from './api';

export interface KnowledgeQueryResponsePayload {
  answer: string;
}

/** Envía una pregunta comercial en lenguaje natural a `POST /knowledge/query`. */
export async function askKnowledgeBase(question: string): Promise<KnowledgeQueryResponsePayload> {
  const cleaned = question.trim();
  if (!cleaned) {
    throw new Error('Escribe una pregunta antes de consultar la base de conocimiento.');
  }

  const response = await fetchWithAuth('/knowledge/query', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ question: cleaned }),
  });

  if (!response.ok) {
    const errBody = (await response.json().catch(() => ({}))) as { detail?: string };
    throw new Error(
      errBody.detail ??
        `No se pudo obtener respuesta de la base de conocimiento (HTTP ${response.status}).`,
    );
  }

  return (await response.json()) as KnowledgeQueryResponsePayload;
}
