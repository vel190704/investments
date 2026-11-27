// Cold starts: on a free or sleeping server plan the API can take up to a minute to answer the first request, and
// the hosting proxy may answer 502/503/504 meanwhile. Instead of raw errors the app shows "The server is waking
// up" with a retry. Pure decisions here (tested); the store below feeds the banner (components/server-status.tsx).

export type Connection = "ok" | "slow" | "waking" | "down";

/** A request pending longer than this shows "waking up". */
export const SLOW_AFTER_MS = 3000;
/** GETs are retried for at most this long before the app says the server is not responding. */
export const RETRY_BUDGET_MS = 90_000;
const DELAYS_MS = [1000, 2000, 4000, 8000, 15000];

/** What a failed request means, so the page can say the right thing:
 * - cold_start: the hosting proxy's 502/503/504 (no X-Request-ID: the app never answered); retried for reads;
 * - no_response: a network error. On Render Free this is what a sleeping server looks like from another origin
 *   (its loading page has no CORS headers), but also a dropped connection or a request cut off mid-way;
 * - server_error: the app answered 5xx (has a request id; show it with a copy button);
 * - validation: the app refused the input (400/413/422; show its message, e.g. the rows);
 * - client_error: any other 4xx (404, 409, 429, ...). */
export type FailureKind = "cold_start" | "no_response" | "server_error" | "validation" | "client_error";

export function classifyFailure(status: number, hasRequestId: boolean): FailureKind {
  if (status === 0) return "no_response";
  if (!hasRequestId && (status === 502 || status === 503 || status === 504)) return "cold_start";
  if (status >= 500) return "server_error";
  if (status === 400 || status === 413 || status === 422) return "validation";
  return "client_error";
}

/** True when the failure looks like the server is asleep or starting, not an answer from the app itself.
 * Every response from the app carries X-Request-ID; the hosting proxy's 502/503/504 pages and network errors don't. */
export function isWaking(status: number, hasRequestId: boolean): boolean {
  const k = classifyFailure(status, hasRequestId);
  return k === "cold_start" || k === "no_response";
}

/** A per-request id the browser sends as X-Request-ID; the backend adopts it, so even a request whose answer never
 * arrived can be found in the server logs. Matches the backend's accepted pattern ([A-Za-z0-9._-]{1,64}). */
export function newRequestId(): string {
  const bytes = new Uint8Array(6);
  globalThis.crypto.getRandomValues(bytes);
  return "w" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Wait before retry number `attempt` (0-based): 1, 2, 4, 8, then every 15 seconds. */
export function delayFor(attempt: number): number {
  return DELAYS_MS[Math.min(Math.max(attempt, 0), DELAYS_MS.length - 1)];
}

/** Reads, and writes marked idempotent (the import preview: a dry run keyed by the file's hash), are retried
 * automatically; any other POST/PUT/DELETE might have been processed, so the person decides. */
export function shouldRetry(method: string, elapsedMs: number, nextDelayMs: number, idempotent = false): boolean {
  return (method.toUpperCase() === "GET" || idempotent) && elapsedMs + nextDelayMs <= RETRY_BUDGET_MS;
}

export const WAKING_MESSAGE =
  "The server is waking up (it sleeps when nobody has used it for a while). This usually takes under a minute.";
export const SLOW_MESSAGE = "Still waiting for the server… Some requests (an import, a price refresh) take a while.";
export const DOWN_MESSAGE =
  "The server is not responding right now. Please try again in a few minutes; if it keeps happening, tell the admin.";
export const NO_ANSWER_WRITE =
  "No answer from the server: the connection dropped, or the server was asleep or restarting. This change may or " +
  "may not have been saved: check before trying again (for an import, look at Import history).";

/** The message once automatic retries are used up: a persistent failure, never "waking up". */
export function stillFailingMessage(elapsedMs: number, requestId: string | null): string {
  return `Still failing after ${Math.round(elapsedMs / 1000)} s: the server did not answer. ` +
    "Try again in a few minutes; if it keeps happening, tell the admin" +
    (requestId ? ` the request id ${requestId}.` : ".");
}

export function bannerText(state: Connection): string {
  if (state === "waking") return `${WAKING_MESSAGE} Retrying automatically…`;
  if (state === "down") return DOWN_MESSAGE;
  if (state === "slow") return SLOW_MESSAGE;
  return "";
}

/** The banner's state, from what is going on now. */
export function connectionState(o: { pendingSlow: boolean; retrying: boolean; gaveUp: boolean }): Connection {
  if (o.retrying) return "waking";
  if (o.gaveUp) return "down";
  return o.pendingSlow ? "slow" : "ok";
}

// ---- a tiny store (browser only) ----
type Listener = () => void;
const listeners = new Set<Listener>();
let slow = 0;  // requests pending longer than SLOW_AFTER_MS
let retrying = 0;  // GETs currently waiting to retry
let gaveUp = false;
let wakeNow: (() => void)[] = [];
let state: Connection = "ok";

function emit() {
  const next = connectionState({ pendingSlow: slow > 0, retrying: retrying > 0, gaveUp });
  if (next !== state) {
    state = next;
    listeners.forEach((l) => l());
  }
}

export const connection = {
  get: (): Connection => state,
  subscribe(l: Listener): () => void {
    listeners.add(l);
    return () => listeners.delete(l);
  },
  /** Call when a request starts; returns the function to call when it ends. */
  track(): () => void {
    let isSlow = false;
    const t = setTimeout(() => { isSlow = true; slow += 1; emit(); }, SLOW_AFTER_MS);
    return () => {
      clearTimeout(t);
      if (isSlow) slow -= 1;
      emit();
    };
  },
  retryStarted() { retrying += 1; gaveUp = false; emit(); },
  retryEnded() { retrying -= 1; emit(); },
  succeeded() { if (gaveUp) { gaveUp = false; emit(); } },
  failed() { gaveUp = true; emit(); },
  /** Wait `ms`, or less if the person presses "Retry now". */
  wait(ms: number): Promise<void> {
    return new Promise((resolve) => {
      const t = setTimeout(done, ms);
      function done() {
        clearTimeout(t);
        wakeNow = wakeNow.filter((f) => f !== done);
        resolve();
      }
      wakeNow.push(done);
    });
  },
  retryNow(): boolean {
    const pending = wakeNow;
    wakeNow = [];
    pending.forEach((f) => f());
    return pending.length > 0;
  },
};

export class ServerUnavailable extends Error {
  constructor(message: string, readonly status: number, readonly kind: FailureKind = "no_response",
              readonly requestId: string | null = null) {
    super(message);
  }
}

/** Run one request with the cold-start handling: retries GETs (and idempotent POSTs) while the server wakes up
 * (backoff, within the budget), reports progress to `conn`, and throws ServerUnavailable when it gives up: "still
 * failing" with the request id after retries, or "no answer, may or may not be saved" for a write. */
export async function withWake(
  attemptFetch: () => Promise<Response | null>, method: string,
  deps: { now?: () => number; conn?: typeof connection; idempotent?: boolean; requestId?: string | null } = {},
): Promise<Response> {
  const now = deps.now ?? Date.now;
  const conn = deps.conn ?? connection;
  const started = now();
  let attempt = 0;
  let retrying = false;
  try {
    for (;;) {
      const done = conn.track();
      let res: Response | null;
      try {
        res = await attemptFetch();
      } catch {
        res = null;
      } finally {
        done();
      }
      const status = res?.status ?? 0;
      if (res && !isWaking(status, res.headers.has("x-request-id"))) {
        conn.succeeded();
        return res;
      }
      const delay = delayFor(attempt++);
      const retryable = method.toUpperCase() === "GET" || !!deps.idempotent;
      if (!shouldRetry(method, now() - started, delay, deps.idempotent)) {
        conn.failed();
        const kind = classifyFailure(status, false);
        const rid = deps.requestId ?? null;
        if (!retryable) throw new ServerUnavailable(NO_ANSWER_WRITE, status, kind, rid);
        throw new ServerUnavailable(method.toUpperCase() === "GET" && rid === null ? DOWN_MESSAGE
          : stillFailingMessage(now() - started, rid), status, kind, rid);
      }
      if (!retrying) {
        retrying = true;
        conn.retryStarted();
      }
      await conn.wait(delay);
    }
  } finally {
    if (retrying) conn.retryEnded();
  }
}
