import assert from "node:assert/strict";
import { test } from "node:test";
import { DOWN_MESSAGE, NO_ANSWER_WRITE, RETRY_BUDGET_MS, SLOW_MESSAGE, ServerUnavailable, WAKING_MESSAGE, bannerText, classifyFailure, connectionState, delayFor, isWaking, newRequestId, shouldRetry, stillFailingMessage, withWake } from "./wake";

test("network errors and the proxy's 502/503/504 mean waking; the app's own errors don't", () => {
  assert.equal(isWaking(0, false), true);
  for (const s of [502, 503, 504]) {
    assert.equal(isWaking(s, false), true, `${s} from the proxy`);
    assert.equal(isWaking(s, true), false, `${s} from the app (it has a request id)`);
  }
  assert.equal(isWaking(500, false), false);
  assert.equal(isWaking(404, false), false);
  assert.equal(isWaking(429, true), false);
});

test("backoff: 1, 2, 4, 8 then 15 seconds", () => {
  assert.deepEqual([0, 1, 2, 3, 4, 5, 20].map(delayFor), [1000, 2000, 4000, 8000, 15000, 15000, 15000]);
});

test("only GETs are retried, within the budget", () => {
  assert.equal(shouldRetry("GET", 0, 1000), true);
  assert.equal(shouldRetry("get", RETRY_BUDGET_MS - 1000, 1000), true);
  assert.equal(shouldRetry("GET", RETRY_BUDGET_MS - 999, 1000), false);
  for (const m of ["POST", "PUT", "DELETE"]) assert.equal(shouldRetry(m, 0, 1000), false);
});

test("banner state", () => {
  assert.equal(connectionState({ pendingSlow: false, retrying: false, gaveUp: false }), "ok");
  assert.equal(connectionState({ pendingSlow: true, retrying: false, gaveUp: false }), "slow");
  assert.equal(connectionState({ pendingSlow: true, retrying: true, gaveUp: true }), "waking");
  assert.equal(connectionState({ pendingSlow: false, retrying: false, gaveUp: true }), "down");
});

function fakeConn() {
  const log: string[] = [];
  return {
    log,
    conn: {
      get: () => "ok" as const, subscribe: () => () => true,
      track: () => () => {}, retryStarted: () => log.push("retrying"), retryEnded: () => log.push("retry ended"),
      succeeded: () => log.push("ok"), failed: () => log.push("gave up"), retryNow: () => false,
      wait: async (ms: number) => { log.push(`wait ${ms}`); clock += ms; },
    },
  };
}
let clock = 0;
const now = () => clock;
const res = (status: number, rid = true) => new Response("{}", { status, headers: rid ? { "x-request-id": "r1" } : {} });

test("a GET is retried while the server wakes up, then succeeds", async () => {
  clock = 0;
  const { conn, log } = fakeConn();
  const answers: (Response | null)[] = [null, res(502, false), res(503, false), res(200)];
  const r = await withWake(async () => answers.shift() ?? null, "GET", { now, conn });
  assert.equal(r.status, 200);
  assert.deepEqual(log, ["retrying", "wait 1000", "wait 2000", "wait 4000", "ok", "retry ended"]);
});

test("a GET gives up after the budget with a friendly message", async () => {
  clock = 0;
  const { conn, log } = fakeConn();
  await assert.rejects(withWake(async () => null, "GET", { now, conn }),
                       (e: Error) => e instanceof ServerUnavailable && e.message === DOWN_MESSAGE);
  assert.equal(log.at(-2), "gave up");
  assert.ok(clock <= RETRY_BUDGET_MS);
});

test("a POST is not retried unless it is idempotent; the app's own errors pass straight through", async () => {
  clock = 0;
  const { conn, log } = fakeConn();
  let calls = 0;
  await assert.rejects(withWake(async () => { calls += 1; return null; }, "POST", { now, conn, requestId: "abc123" }),
                       (e: Error) => e instanceof ServerUnavailable && e.message === NO_ANSWER_WRITE
                         && e.kind === "no_response" && e.requestId === "abc123" && !e.message.includes("waking"));
  assert.equal(calls, 1);
  assert.deepEqual(log, ["gave up"]);
  const own = await withWake(async () => res(503), "GET", { now, conn });  // the app's 503 (has a request id)
  assert.equal(own.status, 503);
});

test("an idempotent POST (import preview) is retried through a cold start", async () => {
  clock = 0;
  const { conn, log } = fakeConn();
  const answers: (Response | null)[] = [null, res(503, false), res(200)];
  const r = await withWake(async () => answers.shift() ?? null, "POST", { now, conn, idempotent: true });
  assert.equal(r.status, 200);
  assert.deepEqual(log, ["retrying", "wait 1000", "wait 2000", "ok", "retry ended"]);
});

test("after the retry budget the message says still failing with the request id, never 'waking up'", async () => {
  clock = 0;
  const { conn } = fakeConn();
  await assert.rejects(withWake(async () => null, "POST", { now, conn, idempotent: true, requestId: "rid42" }),
                       (e: Error) => e instanceof ServerUnavailable && /^Still failing after \d+ s/.test(e.message)
                         && e.message.includes("rid42") && !/waking/i.test(e.message));
  assert.ok(clock <= RETRY_BUDGET_MS);
  assert.match(stillFailingMessage(93_400, "x1"), /^Still failing after 93 s.*request id x1/);
  assert.doesNotMatch(stillFailingMessage(1000, null), /request id/);
});

test("failure classification: cold start, no response, server error, validation", () => {
  assert.equal(classifyFailure(0, false), "no_response");
  for (const s of [502, 503, 504]) {
    assert.equal(classifyFailure(s, false), "cold_start");
    assert.equal(classifyFailure(s, true), "server_error");
  }
  assert.equal(classifyFailure(500, true), "server_error");
  for (const s of [400, 413, 422]) assert.equal(classifyFailure(s, true), "validation");
  assert.equal(classifyFailure(404, true), "client_error");
  assert.equal(classifyFailure(429, true), "client_error");
  assert.equal(classifyFailure(500, false), "server_error");
});

test("the banner only says 'waking up' while it really is retrying", () => {
  assert.equal(bannerText("slow"), SLOW_MESSAGE);
  assert.doesNotMatch(SLOW_MESSAGE, /waking/i);
  assert.ok(bannerText("waking").startsWith(WAKING_MESSAGE) && bannerText("waking").endsWith("Retrying automatically…"));
  assert.equal(bannerText("down"), DOWN_MESSAGE);
  assert.doesNotMatch(DOWN_MESSAGE, /waking/i);
  assert.equal(bannerText("ok"), "");
});

test("client request ids match what the backend accepts", () => {
  const ids = new Set(Array.from({ length: 50 }, newRequestId));
  assert.equal(ids.size, 50);
  for (const id of ids) assert.match(id, /^[A-Za-z0-9._-]{1,64}$/);
});
