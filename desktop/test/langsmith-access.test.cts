const test = require("node:test");
const assert = require("node:assert/strict");
const { LangSmithAccessCache } = require("../build/langsmith-access.cjs");

const BACKEND = "https://backend.example";
const OTHER_BACKEND = "https://other.example";

function access(expiresAt: number, token = "token") {
  return {
    api_url: "https://api.smith.example",
    expires_at: new Date(expiresAt).toISOString(),
    headers: { Authorization: `Bearer ${token}`, "X-Tenant-Id": "workspace" },
  };
}

/** A fetch whose answers the test hands out one at a time. */
function backend() {
  const requests: {
    url: string;
    init: RequestInit & { headers?: Record<string, string> };
    resolve: (value: Response) => void;
    reject: (reason?: any) => void;
  }[] = [];
  return {
    requests,
    fetch: (url: string, init: RequestInit) =>
      new Promise((resolve, reject) =>
        requests.push({
          url,
          init: init as RequestInit & { headers?: Record<string, string> },
          resolve,
          reject,
        }),
      ),
    answer(index: number, payload: unknown, status = 200) {
      requests[index].resolve(
        new Response(JSON.stringify(payload), { status }),
      );
    },
  };
}

function cache(server: ReturnType<typeof backend>, clock: { now: number }) {
  return new LangSmithAccessCache({
    fetch: server.fetch,
    now: () => clock.now,
  });
}

test("asks the backend for the session's access with its cookie", async () => {
  const server = backend();
  const clock = { now: 0 };
  const pending = cache(server, clock).forSession(BACKEND, "session");
  assert.equal(server.requests.length, 1);
  const { url, init } = server.requests[0];
  assert.equal(url, `${BACKEND}/dashboard/api/auth/desktop/langsmith-access`);
  assert.equal(init.method, "POST");
  assert.equal(init.redirect, "error");
  assert.equal(init.headers?.cookie, "osw_session=session");
  server.answer(0, access(3_600_000));
  assert.deepEqual(await pending, {
    apiUrl: "https://api.smith.example/",
    expiresAt: 3_600_000,
    headers: { Authorization: "Bearer token", "X-Tenant-Id": "workspace" },
  });
});

test("concurrent callers share one request", async () => {
  const server = backend();
  const clock = { now: 0 };
  const accessCache = cache(server, clock);
  const first = accessCache.forSession(BACKEND, "session");
  const second = accessCache.forSession(BACKEND, "session");
  assert.equal(server.requests.length, 1);
  server.answer(0, access(3_600_000));
  assert.deepEqual(await first, await second);
});

test("reuses an answer for at most a minute", async () => {
  const server = backend();
  const clock = { now: 0 };
  const accessCache = cache(server, clock);
  const first = accessCache.forSession(BACKEND, "session");
  server.answer(0, access(3_600_000));
  await first;
  clock.now = 59_999;
  await accessCache.forSession(BACKEND, "session");
  assert.equal(server.requests.length, 1);
  clock.now = 60_000;
  void accessCache.forSession(BACKEND, "session");
  assert.equal(server.requests.length, 2);
});

test("asks again thirty seconds before the credentials expire", async () => {
  const server = backend();
  const clock = { now: 0 };
  const accessCache = cache(server, clock);
  const first = accessCache.forSession(BACKEND, "session");
  server.answer(0, access(45_000));
  await first;
  clock.now = 14_999;
  await accessCache.forSession(BACKEND, "session");
  assert.equal(server.requests.length, 1);
  clock.now = 15_000;
  void accessCache.forSession(BACKEND, "session");
  assert.equal(server.requests.length, 2);
});

test("another backend or session cookie asks again", async () => {
  const server = backend();
  const clock = { now: 0 };
  const accessCache = cache(server, clock);
  const first = accessCache.forSession(BACKEND, "session");
  server.answer(0, access(3_600_000));
  await first;
  void accessCache.forSession(BACKEND, "rotated");
  void accessCache.forSession(OTHER_BACKEND, "rotated");
  assert.deepEqual(
    server.requests.map(({ url, init }) => [
      new URL(url).origin,
      init.headers?.cookie,
    ]),
    [
      [BACKEND, "osw_session=session"],
      [BACKEND, "osw_session=rotated"],
      [OTHER_BACKEND, "osw_session=rotated"],
    ],
  );
});

test("a refused session gets null, and is asked about again", async () => {
  for (const status of [401, 403, 404]) {
    const server = backend();
    const clock = { now: 0 };
    const accessCache = cache(server, clock);
    const refused = accessCache.forSession(BACKEND, "session");
    server.answer(0, { detail: "no" }, status);
    assert.equal(await refused, null, String(status));
    void accessCache.forSession(BACKEND, "session");
    assert.equal(server.requests.length, 2, String(status));
  }
});

test("a failed request is dropped so the next call asks again", async () => {
  const server = backend();
  const clock = { now: 0 };
  const accessCache = cache(server, clock);
  const failed = accessCache.forSession(BACKEND, "session");
  server.answer(0, { detail: "down" }, 503);
  await assert.rejects(failed, /HTTP 503/);
  const retried = accessCache.forSession(BACKEND, "session");
  assert.equal(server.requests.length, 2);
  server.answer(1, access(3_600_000));
  assert.equal((await retried)?.headers.Authorization, "Bearer token");

  const unreachable = accessCache.forSession(OTHER_BACKEND, "session");
  server.requests[2].reject(new TypeError("fetch failed"));
  await assert.rejects(unreachable, /fetch failed/);
  void accessCache.forSession(OTHER_BACKEND, "session");
  assert.equal(server.requests.length, 4);
});

test("a malformed answer is rejected and dropped", async () => {
  for (const payload of [
    { ...access(3_600_000), api_url: "not a url" },
    { ...access(3_600_000), expires_at: "never" },
    { ...access(3_600_000), headers: { Authorization: 1 } },
    null,
  ]) {
    const server = backend();
    const accessCache = cache(server, { now: 0 });
    const malformed = accessCache.forSession(BACKEND, "session");
    server.answer(0, payload);
    await assert.rejects(malformed);
    void accessCache.forSession(BACKEND, "session");
    assert.equal(server.requests.length, 2);
  }
});

test("clearing during a request answers null and keeps nothing", async () => {
  const server = backend();
  const clock = { now: 0 };
  const accessCache = cache(server, clock);
  const inFlight = accessCache.forSession(BACKEND, "session");
  accessCache.clear();
  server.answer(0, access(3_600_000));
  assert.equal(await inFlight, null);
  void accessCache.forSession(BACKEND, "session");
  assert.equal(server.requests.length, 2);
});

test("a superseded request answers null rather than another session's access", async () => {
  const server = backend();
  const accessCache = cache(server, { now: 0 });
  const previous = accessCache.forSession(BACKEND, "previous");
  const next = accessCache.forSession(BACKEND, "next");
  server.answer(1, access(3_600_000, "next"));
  server.answer(0, access(3_600_000, "previous"));
  assert.equal(await previous, null);
  assert.equal((await next)?.headers.Authorization, "Bearer next");
});
