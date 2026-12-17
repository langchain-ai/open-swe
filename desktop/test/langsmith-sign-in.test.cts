const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {
  GrantFile,
  LangSmithSignIn,
  MemoryGrantStore,
} = require("../build/langsmith-sign-in.cjs");

const ISSUER = "https://api.smith.example";
const BACKEND = "https://robin.example";
const CONFIG = {
  issuer: ISSUER,
  clientId: "lsc_desktop",
  organizationId: "org-1",
  workspaceId: "ws-1",
};

/** A LangSmith that issues rotating refresh tokens, as smith-go's authorization server does. */
function langsmith() {
  const server = {
    requests: [] as { url: string; form: URLSearchParams }[],
    issued: 0,
    live: new Set<string>(),
    revoked: [] as string[],
    tokenStatus: 200,
    gate: null as Promise<void> | null,
    async fetch(url: string, init: RequestInit = {}) {
      if (url === `${ISSUER}/.well-known/openid-configuration`)
        return Response.json({
          issuer: ISSUER,
          authorization_endpoint: `${ISSUER}/oauth/authorize`,
          token_endpoint: `${ISSUER}/oauth/token`,
          revocation_endpoint: `${ISSUER}/oauth/revoke`,
        });
      const form = new URLSearchParams(String(init.body));
      server.requests.push({ url, form });
      if (url === `${ISSUER}/oauth/revoke`) {
        server.revoked.push(form.get("token"));
        return new Response(null, { status: 200 });
      }
      await server.gate;
      if (server.tokenStatus !== 200)
        return new Response("{}", { status: server.tokenStatus });
      if (form.get("grant_type") === "refresh_token") {
        const presented = form.get("refresh_token");
        if (!server.live.delete(presented))
          return Response.json({ error: "invalid_grant" }, { status: 400 });
      }
      server.issued += 1;
      const refresh = `refresh-${server.issued}`;
      server.live.add(refresh);
      return Response.json({
        access_token: `access-${server.issued}`,
        refresh_token: refresh,
        token_type: "Bearer",
        expires_in: 300,
      });
    },
  };
  return server;
}

const REDEEM = {
  code: "code-1",
  verifier: "verifier-1",
  redirectUri: "http://127.0.0.1:5555/callback",
};

async function signedIn(clock = { now: 0 }) {
  const server = langsmith();
  const signIn = new LangSmithSignIn(new MemoryGrantStore(), {
    fetch: (url: string, init: RequestInit) => server.fetch(url, init),
    now: () => clock.now,
  });
  await signIn.complete(BACKEND, CONFIG, REDEEM);
  return { server, signIn, clock };
}

test("reads the public application a backend advertises", () => {
  assert.deepEqual(
    LangSmithSignIn.parseConfig({
      langsmith_sign_in: {
        issuer: `${ISSUER}/`,
        client_id: "lsc_desktop",
        organization_id: "org-1",
        workspace_id: "ws-1",
      },
    }),
    CONFIG,
  );
  assert.equal(LangSmithSignIn.parseConfig({ langsmith_sign_in: null }), null);
  assert.equal(LangSmithSignIn.parseConfig({}), null);
  assert.equal(
    LangSmithSignIn.parseConfig({
      langsmith_sign_in: { ...CONFIG, issuer: "javascript:alert(1)" },
    }),
    null,
  );
});

test("asks LangSmith for a PKCE code for the deployment's workspace", async () => {
  const server = langsmith();
  const signIn = new LangSmithSignIn(new MemoryGrantStore(), {
    fetch: (url: string, init: RequestInit) => server.fetch(url, init),
  });
  const url = new URL(
    await signIn.authorizationUrl(CONFIG, {
      challenge: "challenge-1",
      state: "state-1",
      redirectUri: "http://127.0.0.1:5555/callback",
    }),
  );
  assert.equal(url.origin + url.pathname, `${ISSUER}/oauth/authorize`);
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    response_type: "code",
    client_id: "lsc_desktop",
    redirect_uri: "http://127.0.0.1:5555/callback",
    state: "state-1",
    code_challenge: "challenge-1",
    code_challenge_method: "S256",
    scope: "openid profile email offline_access",
    resource: ISSUER,
    organization_id: "org-1",
    workspace_id: "ws-1",
  });
});

test("redeems the code as a public client and hands out the workspace's headers", async () => {
  const { server, signIn } = await signedIn();
  const [exchange] = server.requests;
  assert.equal(exchange.form.get("grant_type"), "authorization_code");
  assert.equal(exchange.form.get("code_verifier"), "verifier-1");
  assert.equal(exchange.form.get("client_id"), "lsc_desktop");
  assert.equal(exchange.form.get("client_secret"), null);

  assert.equal(signIn.signedIn(BACKEND), true);
  assert.equal(signIn.signedIn("https://other.example"), false);
  assert.deepEqual(await signIn.currentAccess(BACKEND), {
    apiUrl: `${ISSUER}/`,
    expiresAt: 300_000,
    headers: {
      Authorization: "Bearer access-1",
      "X-Organization-Id": "org-1",
      "X-Tenant-Id": "ws-1",
    },
  });
  assert.equal(await signIn.currentAccess("https://other.example"), null);
});

test("refreshes once for concurrent callers and keeps the rotated token", async () => {
  const { server, signIn, clock } = await signedIn();
  clock.now = 290_000;
  let release: () => void = () => {};
  server.gate = new Promise((resolve) => {
    release = resolve;
  });
  const first = signIn.currentAccess(BACKEND);
  const second = signIn.currentAccess(BACKEND);
  release();
  const [a, b] = await Promise.all([first, second]);
  assert.equal(a.headers.Authorization, "Bearer access-2");
  assert.equal(b.headers.Authorization, "Bearer access-2");
  const refreshes = server.requests.filter(
    ({ form }) => form.get("grant_type") === "refresh_token",
  );
  assert.equal(refreshes.length, 1);
  assert.equal(refreshes[0].form.get("refresh_token"), "refresh-1");

  clock.now = 600_000;
  assert.equal(
    (await signIn.currentAccess(BACKEND)).headers.Authorization,
    "Bearer access-3",
  );
  assert.equal(server.requests.at(-1).form.get("refresh_token"), "refresh-2");
});

test("signs out when LangSmith refuses the refresh token", async () => {
  const { server, signIn, clock } = await signedIn();
  server.live.clear();
  clock.now = 400_000;
  assert.equal(await signIn.currentAccess(BACKEND), null);
  assert.equal(signIn.signedIn(BACKEND), false);
});

test("keeps the grant when LangSmith cannot be reached", async () => {
  const { server, signIn, clock } = await signedIn();
  server.tokenStatus = 503;
  clock.now = 400_000;
  await assert.rejects(signIn.currentAccess(BACKEND), /HTTP 503/);
  assert.equal(signIn.signedIn(BACKEND), true);
  server.tokenStatus = 200;
  assert.equal(
    (await signIn.currentAccess(BACKEND)).headers.Authorization,
    "Bearer access-2",
  );
});

test("revokes the refresh token on sign-out", async () => {
  const { server, signIn } = await signedIn();
  await signIn.signOut(BACKEND);
  assert.deepEqual(server.revoked, ["refresh-1"]);
  assert.equal(signIn.signedIn(BACKEND), false);
  assert.equal(await signIn.currentAccess(BACKEND), null);
});

test("rejects discovery that names another issuer or origin", async () => {
  const signIn = new LangSmithSignIn(new MemoryGrantStore(), {
    fetch: async () =>
      Response.json({
        issuer: ISSUER,
        authorization_endpoint: "https://evil.example/authorize",
        token_endpoint: `${ISSUER}/oauth/token`,
      }),
  });
  await assert.rejects(
    signIn.authorizationUrl(CONFIG, {
      challenge: "c",
      state: "s",
      redirectUri: "http://127.0.0.1:1/callback",
    }),
    /another origin/,
  );
});

test("keeps one grant per backend and revokes only the one it replaces", async () => {
  const { server, signIn } = await signedIn();
  const OTHER = "https://robin-staging.example";
  await signIn.complete(OTHER, { ...CONFIG, workspaceId: "ws-2" }, REDEEM);
  assert.deepEqual(server.revoked, []);
  assert.equal(
    (await signIn.currentAccess(BACKEND)).headers["X-Tenant-Id"],
    "ws-1",
  );
  assert.equal(
    (await signIn.currentAccess(OTHER)).headers["X-Tenant-Id"],
    "ws-2",
  );

  await signIn.complete(BACKEND, CONFIG, REDEEM);
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(server.revoked, ["refresh-1"]);

  await signIn.signOut(OTHER);
  assert.deepEqual(server.revoked, ["refresh-1", "refresh-2"]);
  assert.equal(signIn.signedIn(OTHER), false);
  assert.equal(signIn.signedIn(BACKEND), true);
});

test("keeps grants between launches in a file only its owner can read", () => {
  const file = path.join(
    fs.mkdtempSync(path.join(os.tmpdir(), "sign-in-")),
    "grant.json",
  );
  const grant = { ...CONFIG, refreshToken: "refresh-1" };
  new GrantFile(file).write(BACKEND, grant);
  assert.equal(fs.statSync(file).mode & 0o777, 0o600);
  assert.deepEqual(new GrantFile(file).read(BACKEND), grant);
  assert.equal(new GrantFile(file).read("https://other.example"), null);
  assert.deepEqual(fs.readdirSync(path.dirname(file)), ["grant.json"]);

  new GrantFile(file).write(BACKEND, null);
  assert.equal(fs.existsSync(file), false);
});
