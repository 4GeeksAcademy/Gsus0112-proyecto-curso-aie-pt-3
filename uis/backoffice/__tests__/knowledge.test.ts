import { askKnowledgeBase } from '../src/utils/knowledgeApi';

describe('knowledgeApi', () => {
  const originalFetch = globalThis.fetch;

  afterEach(() => {
    globalThis.fetch = originalFetch;
    jest.restoreAllMocks();
  });

  test('rechaza consultas vacías antes de llamar al backend', async () => {
    await expect(askKnowledgeBase('   ')).rejects.toThrow(
      'Escribe una pregunta antes de consultar la base de conocimiento.',
    );
  });

  test('envía POST /knowledge/query y devuelve la respuesta generada', async () => {
    const mockFetch = jest.fn().mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          answer: 'La ventana de devolución estándar de TrackFlow es de 30 días desde la entrega.',
        }),
        { status: 200 },
      ),
    );
    globalThis.fetch = mockFetch;

    const result = await askKnowledgeBase('¿Cuál es la ventana de devolución estándar?');
    expect(result.answer).toContain('30 días');
    expect(mockFetch.mock.calls[0]?.[0]).toContain('/knowledge/query');
    expect(mockFetch.mock.calls[0]?.[1]?.method).toBe('POST');
  });

  test('propaga error legible cuando el endpoint devuelve HTTP 503', async () => {
    const mockFetch = jest.fn().mockResolvedValueOnce(
      new Response(
        JSON.stringify({ detail: 'Servicio RAG no disponible temporalmente.' }),
        { status: 503 },
      ),
    );
    globalThis.fetch = mockFetch;

    await expect(askKnowledgeBase('¿Cuál es el SLA?')).rejects.toThrow(
      'Servicio RAG no disponible temporalmente.',
    );
  });
});
