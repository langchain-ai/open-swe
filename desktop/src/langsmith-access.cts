const {
  APP_ORIGIN,
  SESSION_COOKIE_NAME,
  desktopLangsmithAccessUrl,
} = require("./config.cjs");

type Fetch = (url: string, init?: RequestInit) => Promise<Response>;
type Options = { fetch?: Fetch; now?: () => number };

export type LangSmithAccess = {
  apiUrl: string;
  expiresAt: number;
  headers: Record<string, string>;
};

type Entry = {
  backendUrl: string;
  session: string;
  access: Promise<LangSmithAccess | null>;
  /** When the answer stops standing; unset until it arrives. */
  refreshAt: number | null;
};

/** How long an answer stands at most, even when its credentials last longer. */
const MAX_AGE_MS = 60_000;
/** How long before its credentials expire an answer is asked for again. */
const EXPIRY_MARGIN_MS = 30_000;

/**
 * The LangSmith credentials a backend hands the signed-in desktop session, from
 * `/dashboard/api/auth/desktop/langsmith-access`.
 *
 * One answer is kept, for one backend and session cookie, until shortly before
 * it expires; a different backend or cookie, `clear()`, or a failed request
 * drops it. A backend that refuses the session answers `null`.
 */
export class LangSmithAccessCache {
  private entry: Entry | null = null;
  private readonly fetch: Fetch;
  private readonly now: () => number;

  constructor(options: Options = {}) {
    this.fetch = options.fetch ?? fetch;
    this.now = options.now ?? Date.now;
  }

  /** Parses the endpoint's answer, rejecting one the app could not use. */
  static parse(payload: unknown): LangSmithAccess {
    const { api_url, expires_at, headers } = (payload ?? {}) as {
      api_url?: unknown;
      expires_at?: unknown;
      headers?: unknown;
    };
    if (typeof api_url !== "string" || !URL.canParse(api_url))
      throw new Error("LangSmith access has no API URL");
    const expiresAt =
      typeof expires_at === "string" ? Date.parse(expires_at) : NaN;
    if (Number.isNaN(expiresAt))
      throw new Error("LangSmith access has no expiry");
    if (
      !headers ||
      typeof headers !== "object" ||
      !Object.values(headers).every((value) => typeof value === "string")
    )
      throw new Error("LangSmith access has malformed headers");
    return {
      apiUrl: new URL(api_url).href,
      expiresAt,
      headers: headers as Record<string, string>,
    };
  }

  clear(): void {
    this.entry = null;
  }

  /**
   * The access `backendUrl` grants the session cookie `session`, asked again
   * once the last answer stops standing. `null` when the backend refuses the
   * session, or when the answer was dropped while it was being asked for.
   */
  async forSession(
    backendUrl: string,
    session: string,
  ): Promise<LangSmithAccess | null> {
    let entry = this.entry;
    if (
      entry?.backendUrl !== backendUrl ||
      entry.session !== session ||
      (entry.refreshAt !== null && entry.refreshAt <= this.now())
    ) {
      entry = this.request(backendUrl, session);
      this.entry = entry;
    }
    const access = await entry.access;
    return entry === this.entry ? access : null;
  }

  private request(backendUrl: string, session: string): Entry {
    const access = this.fetch(desktopLangsmithAccessUrl(backendUrl), {
      method: "POST",
      headers: {
        origin: APP_ORIGIN,
        cookie: `${SESSION_COOKIE_NAME}=${session}`,
      },
      redirect: "error",
      signal: AbortSignal.timeout(15_000),
    }).then(async (response) => {
      if ([401, 403, 404].includes(response.status)) return null;
      if (!response.ok)
        throw new Error(
          `Could not get LangSmith access (HTTP ${response.status})`,
        );
      return LangSmithAccessCache.parse(await response.json());
    });
    const entry: Entry = { backendUrl, session, access, refreshAt: null };
    access.then(
      (result) => {
        entry.refreshAt = result
          ? Math.min(
              this.now() + MAX_AGE_MS,
              result.expiresAt - EXPIRY_MARGIN_MS,
            )
          : 0;
      },
      () => {
        if (this.entry === entry) this.clear();
      },
    );
    return entry;
  }
}
