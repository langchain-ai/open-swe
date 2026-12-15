const path = require("node:path");

const APP_ORIGIN = "robin://app";
const APP_URL = `${APP_ORIGIN}/`;
const APP_NAME = "Robin";
const DEVELOPMENT_APP_NAME = "Robin Development";
const APP_USER_MODEL_ID = "com.langchain.openswe";
const DEVELOPMENT_APP_USER_MODEL_ID = "com.langchain.openswe.dev";
const DEVELOPMENT_USER_DATA_DIRECTORY = "Open SWE Development";
const { DEFAULT_DEVELOPMENT_BACKEND_URL } = require("./shared-config.js");
const ALLOWED_PERMISSIONS = new Set([
  "clipboard-sanitized-write",
  "notifications",
]);
const SESSION_COOKIE_NAME = "osw_session";
const LOGIN_PATH = "/dashboard/api/auth/login";
const DESKTOP_EXCHANGE_PATH = "/dashboard/api/auth/desktop/exchange";
const DESKTOP_ENVIRONMENTS_PATH = "/dashboard/api/desktop/environments";
const DESKTOP_LANGSMITH_ACCESS_PATH =
  "/dashboard/api/auth/desktop/langsmith-access";
const CONNECT_PROVIDERS = new Set(["slack", "github"]);

function resolveAppRuntime({ argv, isPackaged, appDataPath }) {
  const isDevelopment = !isPackaged || argv.includes("--dev");
  return {
    isDevelopment,
    name: isDevelopment ? DEVELOPMENT_APP_NAME : APP_NAME,
    appUserModelId: isDevelopment
      ? DEVELOPMENT_APP_USER_MODEL_ID
      : APP_USER_MODEL_ID,
    userDataPath: path.join(
      appDataPath,
      isDevelopment ? DEVELOPMENT_USER_DATA_DIRECTORY : "Open SWE",
    ),
  };
}

function cliBackendUrl(argv) {
  for (const name of ["--backend-url", "--url"]) {
    const inline = argv.find((argument) => argument.startsWith(`${name}=`));
    if (inline) return inline.slice(name.length + 1);

    const index = argv.indexOf(name);
    if (index !== -1) return argv[index + 1];
  }
  return undefined;
}

function validateBackendUrl(value) {
  const url = new URL(value);
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error("Backend URL must use http or https");
  }
  return url.toString();
}

function resolveBackendUrl({ argv, env, isPackaged, storedUrl }) {
  const value =
    cliBackendUrl(argv) ||
    env.OPEN_SWE_BACKEND_URL ||
    env.OPEN_SWE_DESKTOP_URL ||
    storedUrl ||
    (isPackaged ? undefined : DEFAULT_DEVELOPMENT_BACKEND_URL);
  return value ? validateBackendUrl(value.trim()) : null;
}

function isAppUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === "robin:" && url.hostname === "app";
  } catch {
    return false;
  }
}

function isAppLoginUrl(value) {
  try {
    return (
      isAppUrl(value) &&
      [LOGIN_PATH, "/dashboard/api/auth/langsmith/login"].includes(
        new URL(value).pathname,
      )
    );
  } catch {
    return false;
  }
}

function desktopLoginUrl(
  backendUrl,
  { challenge, port },
  navigationUrl = `${APP_URL}${LOGIN_PATH.slice(1)}`,
) {
  if (!isAppLoginUrl(navigationUrl))
    throw new Error("Invalid desktop login URL");
  const target = new URL(new URL(navigationUrl).pathname, backendUrl);
  // Make OAuth redirect back through this backend's origin.
  target.searchParams.set("desktop", "true");
  target.searchParams.set("desktop_handoff", challenge);
  target.searchParams.set("desktop_port", String(port));
  return target.toString();
}

function isConnectProvider(value) {
  return typeof value === "string" && CONNECT_PROVIDERS.has(value);
}

// The app requests this itself, with its own session cookie, and opens only
// the provider URL it redirects to — the browser never sees an endpoint that
// needs the session.
function connectLoginUrl(
  backendUrl,
  provider,
  { challenge, port },
  recoveryToken?: string,
) {
  const target = new URL(`/dashboard/api/${provider}/login`, backendUrl);
  target.searchParams.set("desktop_handoff", challenge);
  target.searchParams.set("desktop_port", String(port));
  if (recoveryToken) target.searchParams.set("slack_recovery", recoveryToken);
  return target.toString();
}

function connectExchangeUrl(backendUrl, provider) {
  return new URL(
    `/dashboard/api/${provider}/desktop/exchange`,
    backendUrl,
  ).toString();
}

function desktopExchangeUrl(backendUrl) {
  return new URL(DESKTOP_EXCHANGE_PATH, backendUrl).toString();
}

function desktopEnvironmentsUrl(backendUrl) {
  return new URL(DESKTOP_ENVIRONMENTS_PATH, backendUrl).toString();
}

function desktopLangsmithAccessUrl(backendUrl) {
  return new URL(DESKTOP_LANGSMITH_ACCESS_PATH, backendUrl).toString();
}

/** The alternate backends a response names, skipping any that are malformed. */
function parseDesktopEnvironments(payload) {
  const entries = Array.isArray(payload?.environments)
    ? payload.environments
    : [];
  return entries.flatMap((entry) => {
    if (typeof entry?.name !== "string" || typeof entry?.url !== "string")
      return [];
    try {
      return [{ name: entry.name, url: validateBackendUrl(entry.url) }];
    } catch {
      return [];
    }
  });
}

function isTrustedPermissionRequest(
  permission: string,
  requestingUrl: string,
  details?: { mediaTypes?: ReadonlyArray<string>; mediaType?: string },
) {
  if (!isAppUrl(requestingUrl)) return false;
  if (ALLOWED_PERMISSIONS.has(permission)) return true;
  if (permission !== "media" || !details) return false;
  if (Array.isArray(details.mediaTypes)) {
    return (
      details.mediaTypes.length > 0 &&
      details.mediaTypes.every((type) => type === "audio")
    );
  }
  return details.mediaType === "audio";
}

/** At least one tab shows the app, and none shows a foreign page. */
function isTrustedProxyRequest(pageUrls: string[]) {
  return (
    pageUrls.some(isAppUrl) &&
    pageUrls.every((url) => !url || url.startsWith("data:") || isAppUrl(url))
  );
}

/**
 * The response headers of a page the app frames, with its CSP letting the app
 * frame it as well as whoever it already allowed. LangSmith's browser window
 * names the origins that may frame it, and only https ones, so it can never
 * name the app's own `robin://app`.
 */
function headersFramedByApp(headers: Record<string, string[]>) {
  return Object.fromEntries(
    Object.entries(headers).map(([name, values]) => [
      name,
      name.toLowerCase() === "content-security-policy"
        ? values.map((value) =>
            value.replace(
              /(^|;)(\s*)frame-ancestors([^;]*)/i,
              (_match, start, space, sources) =>
                `${start}${space}frame-ancestors${sources.replace(/\s*'none'/i, "")} ${APP_ORIGIN}`,
            ),
          )
        : values,
    ]),
  );
}

/** The backend URL the proxy sends an app request to, resolved the way `fetch` will. */
function backendTarget(backendUrl, appRequestUrl) {
  const source = new URL(appRequestUrl);
  const target = new URL(`${source.pathname}${source.search}`, backendUrl);
  // A path such as `//host/…` or `/\\host/…` would otherwise name another host.
  if (target.origin !== new URL(backendUrl).origin)
    throw new Error("Desktop request leaves the backend");
  return target;
}

function backendRequestUrl(backendUrl, appRequestUrl) {
  if (!isAppUrl(appRequestUrl)) throw new Error("Invalid desktop request URL");
  const target = backendTarget(backendUrl, appRequestUrl);
  if (isAppLoginUrl(appRequestUrl)) {
    target.searchParams.set("desktop", "true");
  }
  return target.toString();
}

/**
 * Whether an app request reaches an endpoint that answers with credentials,
 * which only the main process may call.
 *
 * Checks the path the proxy would send, after the `https:` resolution that
 * turns `\` into `/`, and matches it loosely: decoded, with repeated slashes
 * merged and case ignored, since a server or proxy in front of it may route
 * those spellings to the same handler. Anything that does not parse fails closed.
 */
function isCredentialRequestUrl(appRequestUrl) {
  let pathname;
  try {
    pathname = decodeURIComponent(
      backendTarget("https://backend.invalid", appRequestUrl).pathname,
    );
  } catch {
    return true;
  }
  const normalized = pathname
    .replace(/[\\/]+/g, "/")
    .replace(/\/$/, "")
    .toLowerCase();
  return normalized === DESKTOP_LANGSMITH_ACCESS_PATH;
}

function localCallbackUrl(navigationUrl, backendUrl) {
  try {
    const target = new URL(navigationUrl);
    const backend = new URL(backendUrl);
    if (
      !["http:", "https:"].includes(target.protocol) ||
      target.origin !== backend.origin ||
      !/^\/dashboard\/api\/(?:auth|slack)\/callback$/.test(target.pathname)
    ) {
      return null;
    }
    return `${APP_URL}${target.pathname.slice(1)}${target.search}${target.hash}`;
  } catch {
    return null;
  }
}

/**
 * Localizes a URL on the backend's origin or under one of `dashboardBases`, keeping its
 * path, so a link into a mounted dashboard keeps its workspace; the downloaded UI
 * decides page ownership.
 */
function desktopDeepLinkUrl(value, backendUrl, dashboardBases: string[] = []) {
  try {
    const target = new URL(value);
    const underBase = (base: string) => {
      const url = new URL(base);
      const prefix = url.pathname.replace(/\/+$/, "");
      return (
        url.origin === target.origin &&
        `${target.pathname}/`.startsWith(`${prefix}/`)
      );
    };

    if (
      !["http:", "https:"].includes(target.protocol) ||
      target.username ||
      target.password ||
      ![...dashboardBases, new URL(backendUrl).origin].some(underBase)
    )
      return null;
    return `${APP_URL}${target.pathname.slice(1)}${target.search}${target.hash}`;
  } catch {
    return null;
  }
}

function appRedirectUrl(location) {
  const target = new URL(location, APP_URL);
  return `${APP_URL}${target.pathname.replace(/^\//, "")}${target.search}${target.hash}`;
}

function staticFilePath(root, appRequestUrl) {
  if (!isAppUrl(appRequestUrl)) return null;
  const pathname = decodeURIComponent(new URL(appRequestUrl).pathname);
  const relative = pathname.replace(/^\/+/, "");
  const rootPath = path.resolve(root);
  const candidate = path.resolve(rootPath, relative);
  if (candidate !== rootPath && !candidate.startsWith(`${rootPath}${path.sep}`))
    return null;
  return candidate;
}

export = {
  APP_ORIGIN,
  APP_URL,
  DEFAULT_DEVELOPMENT_BACKEND_URL,
  SESSION_COOKIE_NAME,
  appRedirectUrl,
  connectExchangeUrl,
  connectLoginUrl,
  desktopEnvironmentsUrl,
  desktopLangsmithAccessUrl,
  desktopExchangeUrl,
  desktopLoginUrl,
  desktopDeepLinkUrl,
  resolveAppRuntime,
  backendRequestUrl,
  isAppLoginUrl,
  isAppUrl,
  isConnectProvider,
  isCredentialRequestUrl,
  isTrustedPermissionRequest,
  headersFramedByApp,
  isTrustedProxyRequest,
  localCallbackUrl,
  parseDesktopEnvironments,
  resolveBackendUrl,
  staticFilePath,
  validateBackendUrl,
};
