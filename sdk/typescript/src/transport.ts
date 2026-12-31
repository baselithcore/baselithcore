/**
 * HTTP transport of the client: auth headers, URLs, timeouts and the retry policy.
 */

import { ApiConnectionError, BaselithConfigError, errorFromResponse } from './errors.js';
import {
  backoffMs,
  base64Utf8,
  decodeBody,
  fillPath,
  isNotSentError,
  parseRetryAfter,
  queryString,
  sleep,
  trimSlashes,
} from './http.js';

type FetchImpl = (input: string, init?: RequestInit) => Promise<Response>;

const DEFAULT_TIMEOUT_MS = 30_000;
const DEFAULT_MAX_RETRIES = 2;
const RETRYABLE_STATUS = new Set([429, 500, 502, 503, 504]);
/** Statuses a non-idempotent call may retry: refused before any work was done. */
const UNSAFE_RETRYABLE_STATUS = new Set([429]);

export interface BaselithClientOptions {
  baseUrl: string;
  apiKey?: string;
  bearerToken?: string;
  /** HTTP Basic credentials — the approvals and runs routes take the admin ones. */
  basicAuth?: { username: string; password: string };
  tenantId?: string;
  /** Path prefix for data endpoints; `null` to call unversioned paths. */
  apiVersion?: string | null;
  timeoutMs?: number;
  maxRetries?: number;
  /** Override the `fetch` implementation (testing / custom agents). */
  fetchImpl?: FetchImpl;
}

/** Auth, URL building, timeouts and retries, shared by every client method. */
export abstract class Transport {
  private readonly baseUrl: string;
  private readonly apiVersion: string | null;
  private readonly timeoutMs: number;
  private readonly maxRetries: number;
  private readonly defaultHeaders: Record<string, string>;
  private readonly fetchImpl: FetchImpl;

  protected constructor(opts: BaselithClientOptions, userAgent: string) {
    if (!opts.baseUrl) throw new Error('baseUrl is required');
    this.baseUrl = trimSlashes(opts.baseUrl, { trailing: true });
    this.apiVersion =
      opts.apiVersion === undefined
        ? 'v1'
        : opts.apiVersion == null
          ? null
          : trimSlashes(opts.apiVersion, { leading: true, trailing: true });
    this.timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    this.maxRetries = Math.max(0, opts.maxRetries ?? DEFAULT_MAX_RETRIES);
    this.fetchImpl = opts.fetchImpl ?? ((input, init) => fetch(input, init));

    const headers: Record<string, string> = {
      'User-Agent': userAgent,
      Accept: 'application/json',
    };
    if (opts.apiKey) headers['x-api-key'] = opts.apiKey;
    if (opts.bearerToken && opts.basicAuth) {
      throw new BaselithConfigError('bearerToken and basicAuth both set Authorization; pass one');
    }
    if (opts.bearerToken) headers['Authorization'] = `Bearer ${opts.bearerToken}`;
    if (opts.basicAuth) {
      const { username, password } = opts.basicAuth;
      headers['Authorization'] = `Basic ${base64Utf8(`${username}:${password}`)}`;
    }
    if (opts.tenantId) headers['X-Tenant-ID'] = opts.tenantId;
    this.defaultHeaders = headers;
  }

  protected url(path: string, versioned = true): string {
    const p = '/' + trimSlashes(path, { leading: true });
    if (versioned && this.apiVersion) return `${this.baseUrl}/${this.apiVersion}${p}`;
    return `${this.baseUrl}${p}`;
  }

  protected headers(extra?: Record<string, string>): Record<string, string> {
    return { ...this.defaultHeaders, ...extra };
  }

  /**
   * One `fetch`, aborted if the response headers take longer than `timeoutMs`.
   * The body is read after the timer is cleared, so a long SSE stream is never
   * cut by it; `rawFetch` failures carry `notSent` for the retry policy.
   */
  protected async rawFetch(
    url: string,
    init: RequestInit,
    timeoutMs = this.timeoutMs
  ): Promise<Response> {
    const controller = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);
    try {
      return await this.fetchImpl(url, { ...init, signal: controller.signal });
    } catch (e) {
      const message = timedOut
        ? `request timed out after ${timeoutMs} ms`
        : e instanceof Error
          ? e.message
          : 'request failed';
      throw new ApiConnectionError(message, { notSent: !timedOut && isNotSentError(e) });
    } finally {
      clearTimeout(timer);
    }
  }

  protected async request(
    method: string,
    path: string,
    opts: {
      versioned?: boolean;
      pathParams?: Record<string, string | number>;
      query?: Record<string, string | number | null | undefined>;
      body?: unknown;
      idempotencyKey?: string;
      headers?: Record<string, string>;
      /** Non-idempotent: no re-send after a timeout, a mid-request failure or a 5xx. */
      unsafe?: boolean;
      timeoutMs?: number;
    } = {}
  ): Promise<Response> {
    const url =
      this.url(fillPath(path, opts.pathParams), opts.versioned ?? true) + queryString(opts.query);
    const extra: Record<string, string> = {};
    if (opts.headers) Object.assign(extra, opts.headers);
    if (opts.body !== undefined) extra['Content-Type'] = 'application/json';
    if (opts.idempotencyKey) extra['Idempotency-Key'] = opts.idempotencyKey;
    const init: RequestInit = {
      method,
      headers: this.headers(extra),
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    };

    const retryStatus = opts.unsafe ? UNSAFE_RETRYABLE_STATUS : RETRYABLE_STATUS;
    let lastErr: unknown;
    for (let attempt = 0; attempt <= this.maxRetries; attempt++) {
      let res: Response;
      try {
        res = await this.rawFetch(url, init, opts.timeoutMs);
      } catch (e) {
        lastErr = e;
        const retryable = !opts.unsafe || (e instanceof ApiConnectionError && e.notSent);
        if (attempt >= this.maxRetries || !retryable) throw e;
        await sleep(backoffMs(attempt));
        continue;
      }
      if (retryStatus.has(res.status) && attempt < this.maxRetries) {
        await sleep(backoffMs(attempt, parseRetryAfter(res.headers.get('Retry-After'))));
        continue;
      }
      if (res.status >= 400) {
        throw errorFromResponse(
          res.status,
          await decodeBody(res),
          res.headers.get('X-Request-ID') ?? undefined,
          parseRetryAfter(res.headers.get('Retry-After'))
        );
      }
      return res;
    }
    throw lastErr instanceof Error ? lastErr : new ApiConnectionError('request failed');
  }
}
