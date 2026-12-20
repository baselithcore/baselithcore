import { describe, it, expect } from 'vitest';
import {
  BaselithClient,
  AuthenticationError,
  PermissionDeniedError,
  NotFoundError,
  ServerError,
  RateLimitError,
  ApiConnectionError,
} from '../src/index.js';
import { ChatStreamError } from '../src/client.js';

const BASE = 'https://api.test';

type Handler = (url: string, init?: RequestInit) => Response | Promise<Response>;

function json(payload: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'content-type': 'application/json', ...headers },
  });
}

/** A fake `/chat/stream` response body split across arbitrary chunk boundaries. */
function sseResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  return new Response(body);
}

function clientWith(handler: Handler, opts: Record<string, unknown> = {}): BaselithClient {
  return new BaselithClient({
    baseUrl: BASE,
    apiKey: 'k',
    fetchImpl: (url, init) => Promise.resolve(handler(url, init)),
    ...opts,
  });
}

describe('construction', () => {
  it('requires baseUrl', () => {
    expect(() => new BaselithClient({ baseUrl: '' })).toThrow();
  });
});

describe('routing', () => {
  it('uses the /v1 prefix for data endpoints', async () => {
    let seen = '';
    const c = clientWith((url) => {
      seen = url;
      return json({ answer: 'hi' });
    });
    await c.chat('hello');
    expect(seen).toBe(`${BASE}/v1/chat`);
  });

  it('calls health unversioned', async () => {
    let seen = '';
    const c = clientWith((url) => {
      seen = url;
      return json({ status: 'ok' });
    });
    await c.health();
    expect(seen).toBe(`${BASE}/health`);
  });

  it('respects apiVersion=null', async () => {
    let seen = '';
    const c = clientWith(
      (url) => {
        seen = url;
        return json({ answer: 'x' });
      },
      { apiVersion: null }
    );
    await c.chat('q');
    expect(seen).toBe(`${BASE}/chat`);
  });
});

describe('auth headers', () => {
  it('sends x-api-key', async () => {
    let headers: Record<string, string> = {};
    const c = clientWith((_url, init) => {
      headers = init?.headers as Record<string, string>;
      return json({ answer: 'x' });
    });
    await c.chat('q');
    expect(headers['x-api-key']).toBe('k');
    expect(headers['Authorization']).toBeUndefined();
  });

  it('sends bearer token', async () => {
    let headers: Record<string, string> = {};
    const c = new BaselithClient({
      baseUrl: BASE,
      bearerToken: 'jwt-abc',
      fetchImpl: (_url, init) => {
        headers = init?.headers as Record<string, string>;
        return Promise.resolve(json({ answer: 'x' }));
      },
    });
    await c.chat('q');
    expect(headers['Authorization']).toBe('Bearer jwt-abc');
  });

  it('sends tenant header', async () => {
    let headers: Record<string, string> = {};
    const c = clientWith(
      (_url, init) => {
        headers = init?.headers as Record<string, string>;
        return json({ answer: 'x' });
      },
      { tenantId: 'acme' }
    );
    await c.chat('q');
    expect(headers['X-Tenant-ID']).toBe('acme');
  });
});

describe('chat', () => {
  it('returns the typed response', async () => {
    const c = clientWith((_url, init) => {
      const body = JSON.parse(init?.body as string);
      expect(body.query).toBe('hello');
      return json({ answer: 'world', conversation_id: 'c1', sources: [{ id: 1 }] });
    });
    const res = await c.chat('hello');
    expect(res.answer).toBe('world');
    expect(res.conversation_id).toBe('c1');
    expect(res.sources).toEqual([{ id: 1 }]);
  });

  it('returns the approval-pause fields of a run waiting for a reviewer', async () => {
    const c = clientWith(() =>
      json({
        answer: 'Waiting for approval.',
        run_id: 'run-7',
        awaiting_approval: true,
        pending_approval: { tool_name: 'send_email', category: 'external_side_effect' },
      })
    );
    const res = await c.chat('send the report');
    expect(res.awaiting_approval).toBe(true);
    expect(res.run_id).toBe('run-7');
    expect(res.pending_approval?.tool_name).toBe('send_email');
  });

  it('decodes SSE data frames into text chunks, stopping at event: done', async () => {
    const c = clientWith(() =>
      sseResponse(['data: Hello\n\ndata:  world\n\n', 'event: done\ndata: [DONE]\n\n'])
    );
    let out = '';
    for await (const chunk of c.chatStream('q')) out += chunk;
    expect(out).toBe('Hello world');
  });

  it('reassembles an SSE frame split across arbitrary chunk boundaries', async () => {
    // The blank line terminating the first event, and the "done" keyword
    // itself, are each split across two network reads.
    const c = clientWith(() =>
      sseResponse(['data: hel', 'lo\n', '\nevent: don', 'e\ndata: [DONE]\n\n'])
    );
    const out: string[] = [];
    for await (const chunk of c.chatStream('q')) out.push(chunk);
    expect(out).toEqual(['hello']);
  });

  it('tolerates keepalive comments and reassembles multi-line data fields', async () => {
    const c = clientWith(() =>
      sseResponse([
        ': keepalive\n\n',
        'data: line1\ndata: line2\n\n',
        ': keepalive\n\n',
        'event: done\ndata: [DONE]\n\n',
      ])
    );
    const out: string[] = [];
    for await (const chunk of c.chatStream('q')) out.push(chunk);
    expect(out).toEqual(['line1\nline2']);
  });

  it('surfaces event: error as ChatStreamError', async () => {
    const c = clientWith(() =>
      sseResponse([
        'data: partial\n\n',
        'event: error\ndata: stream failed\n\n',
        'event: done\ndata: [DONE]\n\n',
      ])
    );
    const iter = c.chatStream('q')[Symbol.asyncIterator]();
    await expect(iter.next()).resolves.toEqual({ done: false, value: 'partial' });
    await expect(iter.next()).rejects.toBeInstanceOf(ChatStreamError);
  });

  it('exposes code and requestId from a JSON error payload, ignoring ids and keepalives', async () => {
    const c = clientWith(() =>
      sseResponse([
        'id: 1\ndata: partial\n\n',
        ': keepalive\n\n',
        'id: 2\nevent: error\ndata: {"code":"stream_failed","detail":"stream failed","request_id":"req-9"}\n\n',
        'id: 3\nevent: done\ndata: [DONE]\n\n',
      ])
    );
    const iter = c.chatStream('q')[Symbol.asyncIterator]();
    await expect(iter.next()).resolves.toEqual({ done: false, value: 'partial' });
    const err = await iter.next().catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ChatStreamError);
    expect((err as ChatStreamError).message).toBe('stream failed');
    expect((err as ChatStreamError).code).toBe('stream_failed');
    expect((err as ChatStreamError).requestId).toBe('req-9');
  });

  it('does not read an event: reset frame as answer text', async () => {
    const c = clientWith(() =>
      sseResponse([
        'event: reset\ndata: {"reason":"regenerated"}\n\n',
        'id: 1\ndata: Hello\n\nid: 2\ndata:  world\n\n',
        'id: 3\nevent: done\ndata: [DONE]\n\n',
      ])
    );
    const out: string[] = [];
    for await (const chunk of c.chatStream('q')) out.push(chunk);
    expect(out).toEqual(['Hello', ' world']);
  });

  it('does not read an event: sources frame as answer text', async () => {
    const c = clientWith(() =>
      sseResponse([
        'id: 1\ndata: Hello\n\n',
        'id: 2\nevent: sources\ndata: {"sources":[{"source":"a.pdf"}]}\n\n',
        'id: 3\nevent: done\ndata: [DONE]\n\n',
      ])
    );
    const out: string[] = [];
    for await (const chunk of c.chatStream('q')) out.push(chunk);
    expect(out).toEqual(['Hello']);
  });

  it('skips any unknown named event, split across reads or left unterminated', async () => {
    const c = clientWith(() =>
      sseResponse([
        'event: progre',
        'ss\ndata: one\ndata: two\n\ndata: kept\n\n',
        'event: sources\ndata: {}',
      ])
    );
    const out: string[] = [];
    for await (const chunk of c.chatStream('q')) out.push(chunk);
    expect(out).toEqual(['kept']);
  });

  it('reads a frame with no event field, or event: message, as answer text', async () => {
    const c = clientWith(() =>
      sseResponse(['data: a\n\nevent: message\ndata: b\n\nevent:\ndata: c\n\n'])
    );
    const out: string[] = [];
    for await (const chunk of c.chatStream('q')) out.push(chunk);
    expect(out).toEqual(['a', 'b', 'c']);
  });

  it('still ends at done and still throws on error after an unknown event', async () => {
    const ended = clientWith(() =>
      sseResponse(['event: reset\ndata: {}\n\nevent: done\ndata: [DONE]\n\ndata: never\n\n'])
    );
    const out: string[] = [];
    for await (const chunk of ended.chatStream('q')) out.push(chunk);
    expect(out).toEqual([]);

    const failed = clientWith(() =>
      sseResponse(['event: reset\ndata: {}\n\nevent: error\ndata: stream failed\n\n'])
    );
    const iter = failed.chatStream('q')[Symbol.asyncIterator]();
    await expect(iter.next()).rejects.toBeInstanceOf(ChatStreamError);
  });

  it('merges a CRLF line split exactly at the \\r/\\n boundary (regression)', async () => {
    // A chunk boundary between "\r" and its "\n" must not fragment one
    // logical `data:` block into two.
    const c = clientWith(() => sseResponse(['data: hello\r', '\ndata: world\r\n\r\n']));
    const out: string[] = [];
    for await (const chunk of c.chatStream('q')) out.push(chunk);
    expect(out).toEqual(['hello\nworld']);
  });
});

describe('feedback', () => {
  it('auto-generates an idempotency key', async () => {
    let key: string | undefined;
    const c = clientWith((_url, init) => {
      key = (init?.headers as Record<string, string>)['Idempotency-Key'];
      return json({ status: 'ok' });
    });
    const out = await c.submitFeedback({ query: 'q', answer: 'a', feedback: 'positive' });
    expect(out.status).toBe('ok');
    expect(key).toBeTruthy();
  });

  it('respects an explicit idempotency key', async () => {
    let key: string | undefined;
    const c = clientWith((_url, init) => {
      key = (init?.headers as Record<string, string>)['Idempotency-Key'];
      return json({ status: 'ok' });
    });
    await c.submitFeedback({ query: 'q', answer: 'a', feedback: 'negative' }, 'fixed-key');
    expect(key).toBe('fixed-key');
  });
});

describe('error mapping', () => {
  const cases: Array<[number, unknown]> = [
    [401, AuthenticationError],
    [403, PermissionDeniedError],
    [404, NotFoundError],
    [500, ServerError],
  ];
  for (const [status, ctor] of cases) {
    it(`maps ${status}`, async () => {
      const c = clientWith(
        () =>
          json({ error: { code: 'x', message: 'boom', type: 'T', request_id: 'r1' } }, status, {
            'X-Request-ID': 'r1',
          }),
        { maxRetries: 0 }
      );
      await expect(c.chat('q')).rejects.toBeInstanceOf(ctor as never);
    });
  }

  it('parses an application/problem+json body (code, detail, request id)', async () => {
    const c = clientWith(
      () =>
        new Response(
          JSON.stringify({
            type: 'urn:baselith:error:not_found',
            title: 'Not Found',
            status: 404,
            detail: 'nope',
            code: 'not_found',
            request_id: 'rid-1',
          }),
          { status: 404, headers: { 'content-type': 'application/problem+json' } }
        ),
      { maxRetries: 0 }
    );
    const err = await c.chat('q').catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NotFoundError);
    expect((err as NotFoundError).code).toBe('not_found');
    expect((err as NotFoundError).requestId).toBe('rid-1');
    expect((err as NotFoundError).message).toContain('nope');
  });

  it('parses the envelope code and request id', async () => {
    const c = clientWith(
      () => json({ error: { code: 'insufficient_scope', message: 'no', type: 'E' } }, 403),
      { maxRetries: 0 }
    );
    try {
      await c.chat('q');
      throw new Error('should have thrown');
    } catch (e) {
      expect(e).toBeInstanceOf(PermissionDeniedError);
      expect((e as PermissionDeniedError).code).toBe('insufficient_scope');
    }
  });
});

describe('retries', () => {
  it('retries on 429 then succeeds', async () => {
    let n = 0;
    const c = clientWith(
      () => {
        n += 1;
        if (n === 1) return json({ error: { message: 'slow' } }, 429, { 'Retry-After': '0' });
        return json({ answer: 'ok' });
      },
      { maxRetries: 2 }
    );
    const res = await c.chat('q');
    expect(res.answer).toBe('ok');
    expect(n).toBe(2);
  });

  it('gives up after maxRetries', async () => {
    const c = clientWith(() => json({ error: { message: 'down' } }, 503, { 'Retry-After': '0' }), {
      maxRetries: 1,
    });
    await expect(c.chat('q')).rejects.toBeInstanceOf(ServerError);
  });

  it('exposes retryAfter on RateLimitError', async () => {
    const c = clientWith(() => json({ error: { message: 'slow' } }, 429, { 'Retry-After': '5' }), {
      maxRetries: 0,
    });
    try {
      await c.chat('q');
      throw new Error('should have thrown');
    } catch (e) {
      expect(e).toBeInstanceOf(RateLimitError);
      expect((e as RateLimitError).retryAfter).toBe(5);
    }
  });

  it('wraps connection errors', async () => {
    const c = new BaselithClient({
      baseUrl: BASE,
      apiKey: 'k',
      maxRetries: 0,
      fetchImpl: () => Promise.reject(new Error('no route')),
    });
    await expect(c.chat('q')).rejects.toBeInstanceOf(ApiConnectionError);
  });
});
