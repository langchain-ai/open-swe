const fs = require("node:fs");
const path = require("node:path");
const { randomBytes } = require("node:crypto");

type Fetch = (url: string, init?: RequestInit) => Promise<Response>;

/** What a backend's `/dashboard/api/desktop/environments` names as its public application. */
export type LangSmithSignInConfig = {
  issuer: string;
  clientId: string;
  organizationId: string;
  workspaceId: string;
};

/** A signed-in person's LangSmith grant for one backend, kept between launches. */
export type LangSmithGrant = LangSmithSignInConfig & {
  refreshToken: string;
};

export type LangSmithAccess = {
  apiUrl: string;
  expiresAt: number;
  headers: Record<string, string>;
};

/**
 * Where grants live between launches, one per backend. `read` returns the same
 * object until the next `write` for that backend, so callers can tell whether a
 * grant changed while they waited.
 */
export interface LangSmithGrantStore {
  read(backendUrl: string): LangSmithGrant | null;
  write(backendUrl: string, grant: LangSmithGrant | null): void;
}

type Endpoints = {
  authorization: string;
  token: string;
  revocation: string | null;
};

type Access = LangSmithAccess & { grant: LangSmithGrant };

/** How long before its expiry an access token is refreshed. */
const EXPIRY_MARGIN_MS = 30_000;
const SCOPE = "openid profile email offline_access";

function nonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.trim() !== "";
}

/**
 * The grants in a JSON file in the app's data directory, readable only by its
 * owner and replaced atomically, as the LangSmith CLI keeps its OAuth tokens in
 * `~/.langsmith/config.json`.
 *
 * When a write fails the file is removed: the refresh token on disk was already
 * rotated, and presenting it again on the next launch would make LangSmith
 * revoke every token of the grant. A missing file only means signing in again.
 */
export class GrantFile implements LangSmithGrantStore {
  private grants: Map<string, LangSmithGrant> | null = null;

  constructor(private readonly file: string) {}

  read(backendUrl: string): LangSmithGrant | null {
    return this.load().get(backendUrl) ?? null;
  }

  write(backendUrl: string, grant: LangSmithGrant | null): void {
    const grants = this.load();
    if (grant) grants.set(backendUrl, grant);
    else grants.delete(backendUrl);
    try {
      if (grants.size === 0) {
        fs.rmSync(this.file, { force: true });
        return;
      }
      this.replace(JSON.stringify({ grants: Object.fromEntries(grants) }));
    } catch (error) {
      console.warn("Could not store the LangSmith sign-in", error);
      try {
        fs.rmSync(this.file, { force: true });
      } catch (removeError) {
        console.warn("Could not remove the LangSmith sign-in", removeError);
      }
    }
  }

  private load(): Map<string, LangSmithGrant> {
    if (this.grants) return this.grants;
    this.grants = new Map();
    try {
      const stored = JSON.parse(fs.readFileSync(this.file, "utf8"))?.grants;
      for (const [backendUrl, grant] of Object.entries(stored ?? {}))
        if (LangSmithSignIn.isGrant(grant)) this.grants.set(backendUrl, grant);
    } catch (error) {
      if (error?.code !== "ENOENT")
        console.warn("Could not read the LangSmith sign-in", error);
    }
    return this.grants;
  }

  private replace(contents: string): void {
    fs.mkdirSync(path.dirname(this.file), { recursive: true });
    const temporary = `${this.file}.${randomBytes(6).toString("hex")}.tmp`;
    try {
      fs.writeFileSync(temporary, contents, { mode: 0o600 });
      fs.renameSync(temporary, this.file);
    } catch (error) {
      fs.rmSync(temporary, { force: true });
      throw error;
    }
  }
}

/** Grants held only while the app runs, for tests. */
export class MemoryGrantStore implements LangSmithGrantStore {
  private readonly grants = new Map<string, LangSmithGrant>();

  read(backendUrl: string): LangSmithGrant | null {
    return this.grants.get(backendUrl) ?? null;
  }

  write(backendUrl: string, grant: LangSmithGrant | null): void {
    if (grant) this.grants.set(backendUrl, grant);
    else this.grants.delete(backendUrl);
  }
}

/**
 * Signs the person in to LangSmith with each backend's public OAuth application
 * (authorization code with PKCE, no client secret) and keeps them signed in.
 *
 * The refresh token never leaves the main process. LangSmith rotates refresh
 * tokens and treats a reused one as stolen, revoking every token of the grant,
 * so one refresh at a time runs per backend and its new refresh token is stored
 * before the access token it brought is handed out.
 */
export class LangSmithSignIn {
  private readonly fetch: Fetch;
  private readonly now: () => number;
  private readonly endpoints = new Map<string, Promise<Endpoints>>();
  private readonly access = new Map<string, Access>();
  private readonly refreshing = new Map<string, Promise<Access | null>>();

  constructor(
    private readonly store: LangSmithGrantStore,
    options: { fetch?: Fetch; now?: () => number } = {},
  ) {
    this.fetch = options.fetch ?? fetch;
    this.now = options.now ?? Date.now;
  }

  /** The `langsmith_sign_in` a desktop environments answer names, or null when it names none. */
  static parseConfig(payload: unknown): LangSmithSignInConfig | null {
    const advertised = (payload as { langsmith_sign_in?: unknown } | null)
      ?.langsmith_sign_in as Record<string, unknown> | null | undefined;
    if (!advertised || typeof advertised !== "object") return null;
    const { issuer, client_id, organization_id, workspace_id } = advertised;
    if (
      !nonEmptyString(issuer) ||
      !URL.canParse(issuer) ||
      !["http:", "https:"].includes(new URL(issuer).protocol) ||
      !nonEmptyString(client_id) ||
      !nonEmptyString(organization_id) ||
      !nonEmptyString(workspace_id)
    )
      return null;
    return {
      issuer: issuer.replace(/\/+$/, ""),
      clientId: client_id,
      organizationId: organization_id,
      workspaceId: workspace_id,
    };
  }

  static isGrant(value: unknown): value is LangSmithGrant {
    const grant = value as Record<string, unknown> | null;
    return (
      !!grant &&
      [
        "issuer",
        "clientId",
        "organizationId",
        "workspaceId",
        "refreshToken",
      ].every((key) => nonEmptyString(grant[key]))
    );
  }

  /** Whether the person signed in to LangSmith for `backendUrl`. */
  signedIn(backendUrl: string): boolean {
    return this.store.read(backendUrl) !== null;
  }

  /** The page that asks the person to let the app act for them on LangSmith. */
  async authorizationUrl(
    config: LangSmithSignInConfig,
    flow: { challenge: string; state: string; redirectUri: string },
  ): Promise<string> {
    const { authorization } = await this.discover(config.issuer);
    const url = new URL(authorization);
    url.search = new URLSearchParams({
      response_type: "code",
      client_id: config.clientId,
      redirect_uri: flow.redirectUri,
      state: flow.state,
      code_challenge: flow.challenge,
      code_challenge_method: "S256",
      scope: SCOPE,
      resource: config.issuer,
      organization_id: config.organizationId,
      workspace_id: config.workspaceId,
    }).toString();
    return url.toString();
  }

  /**
   * Redeem the code LangSmith sent to the loopback listener and keep the grant
   * for `backendUrl`, revoking the one it replaces.
   */
  async complete(
    backendUrl: string,
    config: LangSmithSignInConfig,
    flow: { code: string; verifier: string; redirectUri: string },
  ): Promise<void> {
    const tokens = await this.requestTokens(config.issuer, {
      grant_type: "authorization_code",
      code: flow.code,
      code_verifier: flow.verifier,
      redirect_uri: flow.redirectUri,
      client_id: config.clientId,
    });
    if (!tokens) throw new Error("LangSmith rejected the sign-in");
    const replaced = this.store.read(backendUrl);
    const grant = { ...config, refreshToken: tokens.refreshToken };
    this.refreshing.delete(backendUrl);
    this.store.write(backendUrl, grant);
    this.access.set(backendUrl, this.accessFrom(grant, tokens));
    if (replaced) void this.revoke(replaced);
  }

  /** Credentials for `backendUrl`, refreshed shortly before they expire; null when signed out. */
  async currentAccess(backendUrl: string): Promise<LangSmithAccess | null> {
    const grant = this.store.read(backendUrl);
    if (!grant) return null;
    const current = this.access.get(backendUrl);
    if (
      current?.grant === grant &&
      current.expiresAt - EXPIRY_MARGIN_MS > this.now()
    )
      return LangSmithSignIn.publicAccess(current);
    let refreshing = this.refreshing.get(backendUrl);
    if (!refreshing) {
      refreshing = this.refresh(backendUrl, grant).finally(() => {
        if (this.refreshing.get(backendUrl) === refreshing)
          this.refreshing.delete(backendUrl);
      });
      this.refreshing.set(backendUrl, refreshing);
    }
    const access = await refreshing;
    return access ? LangSmithSignIn.publicAccess(access) : null;
  }

  /** Forget the grant for `backendUrl` here and ask LangSmith to revoke it. */
  async signOut(backendUrl: string): Promise<void> {
    const grant = this.store.read(backendUrl);
    this.store.write(backendUrl, null);
    this.access.delete(backendUrl);
    this.refreshing.delete(backendUrl);
    if (grant) await this.revoke(grant);
  }

  private async revoke(grant: LangSmithGrant): Promise<void> {
    try {
      const { revocation } = await this.discover(grant.issuer);
      if (!revocation) return;
      await this.fetch(revocation, {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          token: grant.refreshToken,
          token_type_hint: "refresh_token",
          client_id: grant.clientId,
        }).toString(),
        redirect: "error",
        signal: AbortSignal.timeout(10_000),
      });
    } catch (error) {
      console.warn("Could not revoke the LangSmith sign-in", error);
    }
  }

  private async refresh(
    backendUrl: string,
    grant: LangSmithGrant,
  ): Promise<Access | null> {
    const tokens = await this.requestTokens(grant.issuer, {
      grant_type: "refresh_token",
      refresh_token: grant.refreshToken,
      client_id: grant.clientId,
    });
    // Signed out, or signed in again, while this refresh ran.
    if (this.store.read(backendUrl) !== grant) return null;
    if (!tokens) {
      this.store.write(backendUrl, null);
      this.access.delete(backendUrl);
      return null;
    }
    const rotated = { ...grant, refreshToken: tokens.refreshToken };
    this.store.write(backendUrl, rotated);
    const access = this.accessFrom(rotated, tokens);
    this.access.set(backendUrl, access);
    return access;
  }

  private accessFrom(
    grant: LangSmithGrant,
    tokens: { accessToken: string; expiresIn: number },
  ): Access {
    return {
      grant,
      apiUrl: new URL(grant.issuer).href,
      expiresAt: this.now() + tokens.expiresIn * 1000,
      headers: {
        Authorization: `Bearer ${tokens.accessToken}`,
        "X-Organization-Id": grant.organizationId,
        "X-Tenant-Id": grant.workspaceId,
      },
    };
  }

  private static publicAccess(access: Access): LangSmithAccess {
    return {
      apiUrl: access.apiUrl,
      expiresAt: access.expiresAt,
      headers: { ...access.headers },
    };
  }

  /**
   * POST to the token endpoint. Null when LangSmith refuses the grant (the person
   * must sign in again); throws when LangSmith could not be asked.
   */
  private async requestTokens(
    issuer: string,
    form: Record<string, string>,
  ): Promise<{
    accessToken: string;
    refreshToken: string;
    expiresIn: number;
  } | null> {
    const { token } = await this.discover(issuer);
    const response = await this.fetch(token, {
      method: "POST",
      headers: {
        "content-type": "application/x-www-form-urlencoded",
        accept: "application/json",
      },
      body: new URLSearchParams(form).toString(),
      redirect: "error",
      signal: AbortSignal.timeout(15_000),
    });
    if ([400, 401].includes(response.status)) return null;
    if (!response.ok)
      throw new Error(`LangSmith sign-in failed (HTTP ${response.status})`);
    const payload = await response.json();
    const expiresIn = Number(payload?.expires_in);
    if (
      !nonEmptyString(payload?.access_token) ||
      !nonEmptyString(payload?.refresh_token) ||
      !Number.isFinite(expiresIn) ||
      expiresIn <= 0
    )
      throw new Error("LangSmith returned no usable tokens");
    return {
      accessToken: payload.access_token,
      refreshToken: payload.refresh_token,
      expiresIn,
    };
  }

  private discover(issuer: string): Promise<Endpoints> {
    let endpoints = this.endpoints.get(issuer);
    if (!endpoints) {
      endpoints = this.fetchEndpoints(issuer);
      this.endpoints.set(issuer, endpoints);
      endpoints.catch(() => {
        if (this.endpoints.get(issuer) === endpoints)
          this.endpoints.delete(issuer);
      });
    }
    return endpoints;
  }

  private async fetchEndpoints(issuer: string): Promise<Endpoints> {
    const response = await this.fetch(
      `${issuer}/.well-known/openid-configuration`,
      { redirect: "error", signal: AbortSignal.timeout(10_000) },
    );
    if (!response.ok)
      throw new Error(`LangSmith discovery failed (HTTP ${response.status})`);
    const metadata = await response.json();
    if (metadata?.issuer?.replace(/\/+$/, "") !== issuer)
      throw new Error("LangSmith discovery named another issuer");
    const origin = new URL(issuer).origin;
    const endpoint = (name: string) => {
      const value = metadata?.[name];
      if (!nonEmptyString(value) || !URL.canParse(value)) return null;
      if (new URL(value).origin !== origin)
        throw new Error("LangSmith endpoint is on another origin");
      return value;
    };
    const authorization = endpoint("authorization_endpoint");
    const token = endpoint("token_endpoint");
    if (!authorization || !token)
      throw new Error("LangSmith discovery is incomplete");
    return {
      authorization,
      token,
      revocation: endpoint("revocation_endpoint"),
    };
  }
}
