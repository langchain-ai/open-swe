const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const {
  APP_URL,
  DEFAULT_DEVELOPMENT_BACKEND_URL,
  appRedirectUrl,
  backendRequestUrl,
  desktopExchangeUrl,
  desktopLoginUrl,
  desktopDeepLinkUrl,
  connectExchangeUrl,
  connectLoginUrl,
  headersFramedByApp,
  isAppLoginUrl,
  isCredentialRequestUrl,
  isTrustedPermissionRequest,
  isTrustedProxyRequest,
  localCallbackUrl,
  parseDesktopEnvironments,
  resolveBackendUrl,
  resolveAppRuntime,
  staticFilePath,
  validateBackendUrl,
} = require("../build/config.cjs");

test("native login follows the clicked provider with a fresh PKCE handoff", () => {
  const flow = { challenge: "pkce-challenge", port: 4567 };
  const backend = "https://configured.example/";
  for (const pathname of [
    "/dashboard/api/auth/login",
    "/dashboard/api/auth/langsmith/login",
  ]) {
    const target = new URL(
      desktopLoginUrl(
        backend,
        flow,
        `${APP_URL}${pathname.slice(1)}?desktop_handoff=untrusted&desktop_port=1`,
      ),
    );
    assert.equal(target.origin, "https://configured.example");
    assert.equal(target.pathname, pathname);
    assert.equal(target.searchParams.get("desktop_handoff"), flow.challenge);
    assert.equal(target.searchParams.get("desktop_port"), String(flow.port));
    assert.equal(target.searchParams.get("desktop"), "true");
  }
  for (const url of [
    "https://untrusted.example/dashboard/api/auth/langsmith/login",
    `${APP_URL}dashboard/api/auth/callback`,
  ]) {
    assert.throws(
      () => desktopLoginUrl(backend, flow, url),
      /Invalid desktop login URL/,
    );
  }
});

test("uses the local backend for development", () => {
  assert.equal(
    resolveBackendUrl({ argv: [], env: {}, isPackaged: false }),
    `${DEFAULT_DEVELOPMENT_BACKEND_URL}/`,
  );
});

test("renamed app retains original production and isolated development profiles", () => {
  const appDataPath = path.join("/tmp", "open-swe-app-data");
  const expected = {
    isDevelopment: true,
    name: "Robin Development",
    appUserModelId: "com.langchain.openswe.dev",
    userDataPath: path.join(appDataPath, "Open SWE Development"),
  };
  assert.deepEqual(
    resolveAppRuntime({ argv: [], isPackaged: false, appDataPath }),
    expected,
  );
  assert.deepEqual(
    resolveAppRuntime({ argv: ["--dev"], isPackaged: true, appDataPath }),
    expected,
  );
  assert.deepEqual(
    resolveAppRuntime({ argv: [], isPackaged: true, appDataPath }),
    {
      isDevelopment: false,
      name: "Robin",
      appUserModelId: "com.langchain.openswe",
      userDataPath: path.join(appDataPath, "Open SWE"),
    },
  );
});

test("requires backend configuration in packaged builds", () => {
  assert.equal(
    resolveBackendUrl({ argv: [], env: {}, isPackaged: true }),
    null,
  );
});

test("uses the stored backend in packaged builds", () => {
  assert.equal(
    resolveBackendUrl({
      argv: [],
      env: {},
      isPackaged: true,
      storedUrl: "https://open-swe.example.com",
    }),
    "https://open-swe.example.com/",
  );
});

test("command-line and environment configuration override the stored backend", () => {
  assert.equal(
    resolveBackendUrl({
      argv: ["--backend-url=https://cli.example"],
      env: { OPEN_SWE_BACKEND_URL: "https://env.example" },
      isPackaged: true,
      storedUrl: "https://stored.example",
    }),
    "https://cli.example/",
  );
});

test("supports the original desktop URL overrides", () => {
  assert.equal(
    resolveBackendUrl({
      argv: [],
      env: { OPEN_SWE_DESKTOP_URL: "http://localhost:4000" },
      isPackaged: true,
    }),
    "http://localhost:4000/",
  );
  assert.equal(
    resolveBackendUrl({
      argv: ["--url=https://legacy.example/app"],
      env: {},
      isPackaged: true,
    }),
    "https://legacy.example/app",
  );
});

test("rejects non-web backend URLs", () => {
  assert.throws(
    () => validateBackendUrl("file:///tmp/index.html"),
    /http or https/,
  );
  assert.throws(
    () => validateBackendUrl("javascript:alert(1)"),
    /http or https/,
  );
});

test("only grants expected permissions to the bundled app", () => {
  assert.equal(
    isTrustedPermissionRequest("notifications", `${APP_URL}settings`),
    true,
  );
  assert.equal(isTrustedPermissionRequest("media", APP_URL), false);
  assert.equal(
    isTrustedPermissionRequest("media", APP_URL, { mediaTypes: ["audio"] }),
    true,
  );
  assert.equal(
    isTrustedPermissionRequest("media", APP_URL, {
      mediaTypes: ["audio", "video"],
    }),
    false,
  );
  assert.equal(
    isTrustedPermissionRequest("media", APP_URL, { mediaType: "audio" }),
    true,
  );
  assert.equal(
    isTrustedPermissionRequest("media", "https://dashboard.example", {
      mediaTypes: ["audio"],
    }),
    false,
  );
  assert.equal(isTrustedPermissionRequest("camera", APP_URL), false);
  assert.equal(
    isTrustedPermissionRequest("notifications", "https://dashboard.example"),
    false,
  );
});

test("only proxies requests from the bundled app window", () => {
  assert.equal(isTrustedProxyRequest([APP_URL]), true);
  assert.equal(isTrustedProxyRequest(["https://evil.example"]), false);
  assert.equal(
    isTrustedProxyRequest(["https://github.com/login/oauth/authorize"]),
    false,
  );
  assert.equal(isTrustedProxyRequest([]), false);
});

test("proxies for app tabs while another tab loads or shows an error", () => {
  assert.equal(
    isTrustedProxyRequest([APP_URL, "", "data:text/html,error"]),
    true,
  );
  assert.equal(isTrustedProxyRequest(["", "data:text/html,error"]), false);
  assert.equal(isTrustedProxyRequest([APP_URL, "https://evil.example"]), false);
});

test("sends login to the user's browser instead of the app window", () => {
  assert.equal(isAppLoginUrl(`${APP_URL}dashboard/api/auth/login`), true);
  assert.equal(
    isAppLoginUrl(`${APP_URL}dashboard/api/auth/login?redirect_to=%2F`),
    true,
  );
  assert.equal(isAppLoginUrl(`${APP_URL}dashboard/api/auth/callback`), false);
  assert.equal(
    isAppLoginUrl("https://backend.example/dashboard/api/auth/login"),
    false,
  );
});

test("carries the loopback port and PKCE challenge into the browser login", () => {
  assert.equal(
    desktopLoginUrl("https://backend.example", {
      challenge: "abc",
      port: 51234,
    }),
    "https://backend.example/dashboard/api/auth/login?desktop=true&desktop_handoff=abc&desktop_port=51234",
  );
  assert.equal(
    desktopExchangeUrl("https://backend.example/base/"),
    "https://backend.example/dashboard/api/auth/desktop/exchange",
  );
  assert.equal(
    connectLoginUrl("https://backend.example", "slack", {
      challenge: "abc",
      port: 51234,
    }),
    "https://backend.example/dashboard/api/slack/login?desktop_handoff=abc&desktop_port=51234",
  );
  const recoveryLogin = new URL(
    connectLoginUrl(
      "https://backend.example",
      "github",
      {
        challenge: "abc",
        port: 51234,
      },
      "opaque+token&with=reserved?characters",
    ),
  );
  assert.equal(
    recoveryLogin.searchParams.get("slack_recovery"),
    "opaque+token&with=reserved?characters",
  );
  assert.equal(recoveryLogin.searchParams.get("desktop_handoff"), "abc");
  assert.equal(recoveryLogin.pathname, "/dashboard/api/github/login");
  assert.equal(
    connectExchangeUrl("https://backend.example", "github"),
    "https://backend.example/dashboard/api/github/desktop/exchange",
  );
});

test("maps desktop API requests to the selected backend", () => {
  assert.equal(
    backendRequestUrl(
      "https://backend.example/base/",
      `${APP_URL}dashboard/api/threads?limit=20`,
    ),
    "https://backend.example/dashboard/api/threads?limit=20",
  );
  assert.equal(
    backendRequestUrl(
      "https://backend.example",
      `${APP_URL}dashboard/api/auth/login`,
    ),
    "https://backend.example/dashboard/api/auth/login?desktop=true",
  );
});

test("never proxies app requests to another host", () => {
  for (const spelling of [
    "//evil.example/x",
    "/\\evil.example/x",
    "\\\\evil.example/x",
  ])
    assert.throws(
      () =>
        backendRequestUrl("https://backend.example", `${APP_URL}${spelling}`),
      /leaves the backend/,
      spelling,
    );
  assert.equal(isCredentialRequestUrl(`${APP_URL}/evil.example/x`), true);
});

test("keeps the credential endpoint away from the app proxy", () => {
  for (const item of [
    "dashboard/api/auth/desktop/langsmith-access",
    "dashboard/api/auth/desktop/langsmith-access/?next=1",
    // The proxy resolves the path against https:, which reads `\` as `/`.
    "dashboard\\api\\auth\\desktop\\langsmith-access",
    "dashboard/api/auth//desktop/langsmith-access",
    "dashboard/api/auth/desktop/%E0%A4%A",
  ])
    assert.equal(isCredentialRequestUrl(`${APP_URL}${item}`), true, item);
  assert.equal(
    isCredentialRequestUrl(`${APP_URL}dashboard/api/auth/desktop/exchange`),
    false,
  );
});

test("localizes backend OAuth callbacks and post-login redirects", () => {
  assert.equal(
    localCallbackUrl(
      "https://backend.example/dashboard/api/auth/callback?code=123&state=456",
      "https://backend.example",
    ),
    `${APP_URL}dashboard/api/auth/callback?code=123&state=456`,
  );
  assert.equal(
    localCallbackUrl(
      "https://evil.example/dashboard/api/auth/callback",
      "https://backend.example",
    ),
    null,
  );
  assert.equal(
    localCallbackUrl("javascript:alert(1)", "https://backend.example"),
    null,
  );
  assert.equal(
    localCallbackUrl(
      "https://backend.example/dashboard/api/me",
      "https://backend.example",
    ),
    null,
  );
  assert.equal(
    appRedirectUrl(
      "https://dashboard.example/agents/thread-1?from=oauth#latest",
    ),
    `${APP_URL}agents/thread-1?from=oauth#latest`,
  );
});

test("localizes web URLs only from the configured backend", () => {
  const backend = "https://openswe.langchain.dev";
  assert.equal(
    desktopDeepLinkUrl(`${backend}/agents/thread-1?tab=plan#latest`, backend),
    `${APP_URL}agents/thread-1?tab=plan#latest`,
  );
  assert.equal(
    desktopDeepLinkUrl(`${backend}/review`, backend),
    `${APP_URL}review`,
  );
  assert.equal(
    desktopDeepLinkUrl(`${backend}/agents/local/private-thread`, backend),
    `${APP_URL}agents/local/private-thread`,
  );
  const localBackend = "http://localhost:2024";
  assert.equal(
    desktopDeepLinkUrl(
      `${localBackend}/agents/thread-1?tab=plan#latest`,
      localBackend,
    ),
    `${APP_URL}agents/thread-1?tab=plan#latest`,
  );
  assert.equal(
    desktopDeepLinkUrl("http://localhost:2025/agents/thread-1", localBackend),
    null,
  );
  for (const url of [
    "http://openswe.langchain.dev/agents/thread-1",
    "https://openswe.vercel.app/agents/thread-1",
    "https://user:secret@openswe.langchain.dev/agents/thread-1",
    "robin://link/agents/thread-1",
    "javascript:alert(1)",
  ])
    assert.equal(desktopDeepLinkUrl(url, backend), null);
});

test("opens dashboard links on the origins the backend names", () => {
  const backend = "https://openswe.langchain.dev";
  const origins = ["https://robin.langchain.dev", backend];
  assert.equal(
    desktopDeepLinkUrl(
      "https://robin.langchain.dev/agents/thread-1?tab=plan#latest",
      backend,
      origins,
    ),
    `${APP_URL}agents/thread-1?tab=plan#latest`,
  );
  assert.equal(
    desktopDeepLinkUrl("https://robin.langchain.dev/review", backend),
    null,
  );
  for (const url of [
    "http://robin.langchain.dev/agents/thread-1",
    "https://other.langchain.dev/agents/thread-1",
  ])
    assert.equal(desktopDeepLinkUrl(url, backend, origins), null);
});

test("keeps static file resolution inside the bundled UI root", () => {
  const root = path.resolve("/tmp/open-swe-ui");
  assert.equal(
    staticFilePath(root, `${APP_URL}assets/app.js`),
    path.join(root, "assets/app.js"),
  );
  assert.equal(staticFilePath(root, `${APP_URL}%2e%2e%2fsecret`), null);
});

test("keeps only well-formed alternate environments", () => {
  assert.deepEqual(
    parseDesktopEnvironments({
      environments: [
        { name: "staging", url: "https://staging.example" },
        { name: "bad", url: "file:///etc/passwd" },
        { name: 1, url: "https://x.example" },
      ],
    }),
    [{ name: "staging", url: "https://staging.example/" }],
  );
  assert.deepEqual(parseDesktopEnvironments(null), []);
});

test("adds the app to the frame ancestors a page already allows", () => {
  assert.deepEqual(
    headersFramedByApp({
      "Content-Type": ["text/html"],
      "content-security-policy": [
        "default-src 'none'; frame-ancestors https://dash.example.com; img-src data:",
        "frame-ancestors 'self' https://dev.smith.langchain.com; object-src 'none'",
        "default-src 'none'",
      ],
    }),
    {
      "Content-Type": ["text/html"],
      "content-security-policy": [
        "default-src 'none'; frame-ancestors https://dash.example.com robin://app; img-src data:",
        "frame-ancestors 'self' https://dev.smith.langchain.com robin://app; object-src 'none'",
        "default-src 'none'",
      ],
    },
  );
  assert.deepEqual(
    headersFramedByApp({
      "Content-Security-Policy": ["frame-ancestors 'none'"],
    }),
    { "Content-Security-Policy": ["frame-ancestors robin://app"] },
  );
});
