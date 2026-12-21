import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import {
  access,
  chmod,
  chown,
  link,
  lstat,
  open,
  readdir,
  realpath,
  rename,
  stat,
  unlink,
} from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join } from "node:path";
import {
  Bridge,
  BridgeHttpApi,
  LocalExecutor,
  type BridgeSender,
  type JsonObject,
} from "open-swe-bridge-client";

/** What the person chose in an approval dialog, or that it timed out unanswered. */
type Decision = "deny" | "once" | "grant" | "expired";
type LocalAccessMode = "ask" | "auto" | "full";

/** What a local action asks of the person; the approval panel shows it. */
interface ApprovalRequest {
  kind: "read" | "write" | "import" | "export" | "list" | "execute";
  threadId: string | null;
  threadTitle: string | null;
  /** Why the runtime's reviewer wants the person to look, when it does. */
  concern: string | null;
  /** The exact action: path and contents, or the command. */
  detail: string;
  /** Where and how the action runs, shown under it. */
  context: string | null;
  /** The folder a thread grant would cover, when one may be offered. */
  grantFolder: string | null;
  /** Whether the runtime cleared this action and it does not touch credentials. */
  autoApprovable?: boolean;
}

interface LocalAccessOptions {
  send: BridgeSender;
  env: () => Record<string, string | undefined>;
  approve: (request: ApprovalRequest, signal: AbortSignal) => Promise<Decision>;
  log: (message: string) => void;
  /** Current desktop local-access approval mode; defaults to "ask". */
  mode?: () => LocalAccessMode;
  /** Called when a grant starts or ends. */
  onGrantsChanged?: () => void;
}

/** One thread's standing approval for a folder, until revoked or the app quits. */
interface Grant {
  threadId: string;
  threadTitle: string | null;
  folder: string;
  until: number | null;
}

/** What the runtime made of an action, and which thread asked for it. */
interface Scope {
  threadId: string | null;
  threadTitle: string | null;
  cleared: boolean;
  concern: string | null;
}

// Where credentials or persistence configs live, matching `mda/rt/auto_review.py`.
const CREDENTIAL_PARTS = new Set([
  ".git",
  ".ssh",
  ".aws",
  ".azure",
  ".gnupg",
  ".kube",
  ".docker",
  ".password-store",
  ".1password",
  ".open-swe",
  "gcloud",
  "keychains",
  ".netrc",
  ".npmrc",
  ".pypirc",
  ".pgpass",
  ".git-credentials",
  ".zsh_history",
  ".bash_history",
  "launchagents",
  "launchdaemons",
  ".envrc",
  ".direnv",
  ".husky",
  ".vscode",
  ".idea",
  ".zshrc",
  ".zshenv",
  ".zprofile",
  ".bashrc",
  ".bash_profile",
  ".profile",
]);
const CREDENTIAL_EXTENSIONS = new Set([
  "env",
  "pem",
  "key",
  "p12",
  "pfx",
  "crt",
  "cer",
  "der",
  "jks",
  "keystore",
  "kdbx",
  "tfvars",
  "tfstate",
  "netrc",
  "npmrc",
  "pypirc",
  "pgpass",
]);
const SYSTEM_ROOTS = ["/etc", "/private/etc", "/library", "/system"];

// What the runtime's reviewer flags an action for, as the dialog says it.
const CONCERNS: Record<string, string> = {
  credential_access: "it may read or use credentials",
  exfiltration: "it may send data off this Mac",
  destructive: "it may delete or overwrite data",
  persistence: "it may set up something that keeps running",
  security_bypass: "it may weaken a security setting",
  scope_escalation: "it reaches beyond what you asked for",
  too_long: "it is too long to review automatically",
  unsure: "the reviewer could not tell that it is routine",
};

/**
 * Folders a person let one thread act in without asking. Kept only in this process:
 * revoking, quitting, signing out or closing local access ends every grant.
 */
class ThreadGrants {
  private grants: Grant[] = [];

  constructor(private readonly changed: () => void = () => {}) {}

  static isSystemPath(path: string): boolean {
    const folded = path.toLowerCase();
    return SYSTEM_ROOTS.some(
      (root) => folded === root || folded.startsWith(`${root}/`),
    );
  }

  /**
   * Whether a resolved path may hold credentials or system/persistence files. A grant
   * never covers one: checked where the file really is, so a link can't hide it.
   */
  static holdsCredentials(path: string): boolean {
    if (ThreadGrants.isSystemPath(path)) return true;
    const parts = path.toLowerCase().split("/");
    const name = parts.at(-1) ?? "";
    const extension = name.includes(".") ? name.split(".").at(-1) : "";
    return (
      parts.some(
        (part, index) =>
          CREDENTIAL_PARTS.has(part) ||
          part.startsWith(".env") ||
          part.startsWith("credentials") ||
          (part === "gh" &&
            (parts[index - 1] === ".config" ||
              name === "hosts.yml" ||
              name === "hosts.yaml")) ||
          (part === "node_modules" && parts[index + 1] === ".bin"),
      ) ||
      CREDENTIAL_EXTENSIONS.has(extension ?? "") ||
      name.includes(".tfstate.")
    );
  }

  /** The live grant of `threadId` whose folder holds `path`. */
  covering(threadId: string, path: string): Grant | undefined {
    return this.grants.find(
      (grant) =>
        grant.threadId === threadId &&
        (path === grant.folder || path.startsWith(`${grant.folder}/`)),
    );
  }

  add(threadId: string, threadTitle: string | null, folder: string): void {
    this.grants = this.grants.filter(
      (grant) => grant.threadId !== threadId || grant.folder !== folder,
    );
    this.grants.push({
      threadId,
      threadTitle,
      folder,
      until: null,
    });
    this.changed();
  }

  list(threadId?: string): Grant[] {
    return this.grants.filter(
      (grant) => !threadId || grant.threadId === threadId,
    );
  }

  /** Ends a thread's grant for `folder`, or every grant it has. */
  revoke(threadId: string, folder?: string): void {
    this.grants = this.grants.filter(
      (grant) =>
        grant.threadId !== threadId ||
        (folder !== undefined && grant.folder !== folder),
    );
    this.changed();
  }

  clear(): void {
    this.grants = [];
    this.changed();
  }
}

// The approval panel scrolls; text past what a write may carry is cut, and the cut is said.
const PREVIEW_LIMIT = 64 * 1024;
// A command must be reviewable in full; write longer ones to a file first.
const COMMAND_LIMIT = 4000;
// A read goes into the model's context one page at a time; imports and exports move whole files with the sandbox.
const READ_LIMIT = 64 * 1024;
const IMPORT_LIMIT = 10 * 1024 * 1024;
const EXPORT_BASE64_LIMIT = Math.ceil(IMPORT_LIMIT / 3) * 4 + 4;
const LIST_LIMIT = 500;
const BASE64_PATTERN = /^[A-Za-z0-9+/]*={0,2}$/;

/** Text as an approval dialog shows it. */
class DialogText {
  /**
   * Control, bidi and invisible characters become visible escapes, so what is
   * approved reads as what will run.
   */
  static shown(text: string): string {
    return text.replace(
      // oxlint-disable-next-line no-control-regex -- escapes them for review
      /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]/g,
      (char) => `\\u{${char.codePointAt(0)!.toString(16).padStart(4, "0")}}`,
    );
  }

  /** Long text cut to what a native dialog can show, saying what was cut. */
  static preview(text: string): string {
    const visible = DialogText.shown(text);
    if (visible.length <= PREVIEW_LIMIT) return visible;
    return `${visible.slice(0, PREVIEW_LIMIT)}\n\n[${visible.length - PREVIEW_LIMIT} more characters not shown; ${Buffer.byteLength(text)} bytes in all]`;
  }
}

/** One bounded page of a UTF-8 file, starting at byte `offset`. */
class TextPage {
  private constructor(
    readonly content: string,
    readonly offset: number,
    /** The byte the next page starts at, or null at the end of the file. */
    readonly nextOffset: number | null,
  ) {}

  /** `bytes` is read one past `READ_LIMIT`, which tells whether more follows. */
  static decode(bytes: Buffer, offset: number): TextPage {
    const more = bytes.length > READ_LIMIT;
    let text: string;
    try {
      // Streaming holds back a character the page limit cuts, leaving it to the next page.
      text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(
        bytes.subarray(0, READ_LIMIT),
        { stream: more },
      );
    } catch {
      throw new Error(
        offset > 0 && ((bytes[0] ?? 0) & 0xc0) === 0x80
          ? `Byte ${offset} starts inside a UTF-8 character; continue from the next_offset of the previous page`
          : "Local file is not UTF-8 text; use local_import_file to process it as binary",
      );
    }
    return new TextPage(
      offset === 0 && text.startsWith("\ufeff") ? text.slice(1) : text,
      offset,
      more ? offset + Buffer.byteLength(text) : null,
    );
  }
}

class LocalAccessBridge {
  private bridge: Bridge | null = null;
  private opening: Promise<string> | null = null;
  private closed = false;
  private shutdown = new AbortController();
  /** Each thread's actions run in order; one thread's waiting action never holds another's. */
  private readonly pending = new Map<string, Promise<unknown>>();
  private readonly executors = new Set<LocalExecutor>();
  readonly grants: ThreadGrants;

  constructor(private readonly options: LocalAccessOptions) {
    this.grants = new ThreadGrants(options.onGrantsChanged);
  }

  async ensure(): Promise<string> {
    if (this.closed) throw new Error("Local access is closed");
    if (this.bridge?.running) return this.bridge.session.bridgeId;
    this.opening ??= this.connect().finally(() => {
      this.opening = null;
    });
    return this.opening;
  }

  private async connect(): Promise<string> {
    this.shutdown = new AbortController();
    const bridge = await Bridge.open(new BridgeHttpApi(this.options.send), {
      client: "desktop",
      rootPath: "local-access://approved-actions",
      label: "Approved local actions",
      bridgeId: null,
      credentialRejected: "Sign in again to offer local access.",
      log: this.options.log,
      // Any other method is refused: this bridge runs only individually approved actions.
      handlers: { local_action: (params) => this.enqueue(params) },
    });
    if (this.closed) {
      await bridge.close();
      throw new Error("Local access is closed");
    }
    this.bridge = bridge;
    bridge.start((error) => {
      this.options.log(String(error));
      this.shutdown.abort();
      this.bridge = null;
      for (const executor of this.executors) executor.stopAll();
    });
    return bridge.session.bridgeId;
  }

  private async enqueue(params: Record<string, unknown>): Promise<JsonObject> {
    const bridge = this.bridge;
    const thread = typeof params.thread_id === "string" ? params.thread_id : "";
    const previous = this.pending.get(thread) ?? Promise.resolve();
    const action = previous.then(() => this.perform(params, bridge));
    const settled = action.catch(() => undefined);
    this.pending.set(thread, settled);
    void settled.then(() => {
      if (this.pending.get(thread) === settled) this.pending.delete(thread);
    });
    return action;
  }

  private text(params: Record<string, unknown>, key: string): string {
    const value = params[key];
    if (
      typeof value !== "string" ||
      value.includes("\0") ||
      Buffer.byteLength(value) > 65536
    )
      throw new Error(`Invalid ${key}`);
    return value;
  }

  /** The byte a read starts at; a backend without paging sends none. */
  private offset(params: Record<string, unknown>): number | null {
    const value = params.offset;
    if (value == null) return null;
    if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0)
      throw new Error("Invalid offset");
    return value;
  }

  private scope(params: Record<string, unknown>): Scope {
    const text = (key: string) =>
      typeof params[key] === "string" && params[key]
        ? String(params[key])
        : null;
    return {
      threadId: text("thread_id"),
      threadTitle: text("thread_title"),
      cleared: params.cleared === true,
      concern: text("concern"),
    };
  }

  /**
   * Runs at once inside a grant the thread holds when the runtime cleared the action;
   * otherwise asks the person, offering a grant for `folder` unless that is too broad.
   */
  private async approve(
    kind: ApprovalRequest["kind"],
    detail: string,
    folder: string,
    target: string | null,
    scope: Scope,
    expiresAt: number,
    bridge: Bridge | null,
    context: string | null = null,
  ): Promise<void> {
    if (this.closed || !bridge?.running || this.bridge !== bridge)
      throw new Error("Local access is offline");
    if (Date.now() / 1000 >= expiresAt) throw new Error("Local action expired");
    const mode = this.options.mode?.() ?? "ask";
    if (mode === "full") {
      this.options.log(
        `Ran in Full access mode: ${detail.split("\n\n").slice(0, 2).join(" ")}`,
      );
      return;
    }
    const clearedNonCredential =
      scope.cleared && !(target && ThreadGrants.holdsCredentials(target));
    // Read/list skip the runtime classifier and rely on folder grants for scope,
    // so Approve for me only auto-approves classifier-reviewed actions outside a grant.
    const autoApprovable =
      clearedNonCredential && kind !== "read" && kind !== "list";
    if (mode === "auto" && autoApprovable) {
      this.options.log(
        `Ran in Approve for me mode: ${detail.split("\n\n").slice(0, 2).join(" ")}`,
      );
      return;
    }
    if (
      scope.threadId &&
      clearedNonCredential &&
      this.grants.covering(scope.threadId, folder)
    ) {
      this.options.log(
        `Ran inside a thread grant: ${kind === "execute" ? `a command in ${folder}` : detail.split("\n\n").slice(0, 2).join(" ")}`,
      );
      return;
    }
    // Compared as resolved, like `folder`: on a Mac, /var is /private/var.
    const home = await realpath(this.options.env().HOME || homedir()).catch(
      () => this.options.env().HOME || homedir(),
    );
    const covers = await this.checkoutOf(folder, home);
    // No grant on flagged/credential actions, or for home, /, ancestors of home, or system dirs.
    const grantFolder =
      clearedNonCredential &&
      scope.threadId &&
      covers !== "/" &&
      !`${home}/`.startsWith(`${covers}/`) &&
      !ThreadGrants.isSystemPath(covers)
        ? covers
        : null;
    const decision = await this.options.approve(
      {
        kind,
        threadId: scope.threadId,
        threadTitle: scope.threadTitle,
        concern: scope.cleared
          ? null
          : (CONCERNS[scope.concern ?? "unsure"] ?? CONCERNS.unsure),
        detail,
        context,
        grantFolder,
        autoApprovable,
      },
      AbortSignal.any([
        this.shutdown.signal,
        AbortSignal.timeout(
          Math.max(1, Math.ceil(expiresAt * 1000 - Date.now())),
        ),
      ]),
    );
    // Closing local access denies every pending approval; that is not the person's answer.
    if (this.closed || !bridge?.running || this.bridge !== bridge)
      throw new Error("Local access is offline");
    if (decision === "expired") throw new Error("Local action expired");
    if (decision === "deny") throw new Error("Local action denied");
    if (Date.now() / 1000 >= expiresAt) throw new Error("Local action expired");
    if (decision === "grant" && grantFolder && scope.threadId)
      this.grants.add(scope.threadId, scope.threadTitle, grantFolder);
  }

  /** `folder` as the person writes it: under their home folder, as `~/…`. */
  displayPath(folder: string): string {
    const home = this.options.env().HOME || homedir();
    return folder.startsWith(`${home}/`)
      ? `~${folder.slice(home.length)}`
      : folder;
  }

  /**
   * The git checkout holding `folder`, which a thread grant covers whole; `folder`
   * itself outside one. The search stops at `home`, so a checkout of the home folder
   * itself, such as a dotfiles repository, never widens a grant to all of it.
   */
  private async checkoutOf(folder: string, home: string): Promise<string> {
    for (
      let dir = folder;
      dir !== home && dir !== dirname(dir);
      dir = dirname(dir)
    ) {
      // `.git` is a folder in a clone and a file in a worktree.
      if (
        await stat(join(dir, ".git")).then(
          () => true,
          () => false,
        )
      )
        return dir;
    }
    return folder;
  }

  /** `~` and `~/…` are the person's home folder; anything else must be absolute. */
  private local(path: string): string {
    if (path === "~" || path.startsWith("~/")) {
      const home = this.options.env().HOME || homedir();
      return join(home, path.slice(2));
    }
    if (!isAbsolute(path))
      throw new Error("A local path must be absolute or start with ~/");
    return path;
  }

  private async target(path: string, write: boolean): Promise<string> {
    const local = this.local(path);
    try {
      return await realpath(local);
    } catch (error) {
      if (
        !write ||
        !(error instanceof Error) ||
        !("code" in error) ||
        error.code !== "ENOENT"
      )
        throw error;
      return join(await realpath(dirname(local)), basename(local));
    }
  }

  private async perform(
    params: Record<string, unknown>,
    bridge: Bridge | null,
  ): Promise<JsonObject> {
    if (this.closed || !bridge?.running || this.bridge !== bridge)
      throw new Error("Local access is offline");
    const expiresAt = params.expires_at;
    if (
      typeof expiresAt !== "number" ||
      !Number.isFinite(expiresAt) ||
      Date.now() / 1000 >= expiresAt
    )
      throw new Error("Local action expired");
    if (params.operation === "execute")
      return this.execute(params, expiresAt, bridge);
    if (params.operation === "list")
      return this.list(params, expiresAt, bridge);
    if (params.operation === "export")
      return this.exportFile(params, expiresAt, bridge);
    if (
      params.operation === "read" ||
      params.operation === "write" ||
      params.operation === "import"
    )
      return this.file(params.operation, params, expiresAt, bridge);
    throw new Error("Unsupported local operation");
  }

  private async execute(
    params: Record<string, unknown>,
    expiresAt: number,
    bridge: Bridge,
  ): Promise<JsonObject> {
    const command = this.text(params, "command");
    if (DialogText.shown(command).length > COMMAND_LIMIT)
      throw new Error(
        "Local command is too long to review; write it to a local file and run that",
      );
    const requestedCwd = this.local(this.text(params, "cwd"));
    const cwd = await realpath(requestedCwd);
    if (!(await stat(cwd)).isDirectory())
      throw new Error("Working directory is not a directory");
    const timeout = params.timeout;
    if (
      typeof timeout !== "number" ||
      !Number.isInteger(timeout) ||
      timeout < 1 ||
      timeout > 300
    )
      throw new Error("Invalid timeout");
    await this.approve(
      "execute",
      DialogText.shown(command),
      cwd,
      null,
      this.scope(params),
      expiresAt,
      bridge,
      `Runs in ${DialogText.shown(this.displayPath(cwd))} with your full permissions, including credentials and network. The folder isn't a sandbox.`,
    );
    if ((await realpath(requestedCwd)) !== cwd)
      throw new Error("Working directory changed; request approval again");
    const executor = new LocalExecutor(cwd, { env: this.options.env() });
    this.executors.add(executor);
    try {
      return { ...(await executor.execute(command, timeout)) };
    } finally {
      this.executors.delete(executor);
    }
  }

  private async file(
    operation: "read" | "write" | "import",
    params: Record<string, unknown>,
    expiresAt: number,
    bridge: Bridge,
  ): Promise<JsonObject> {
    const write = operation === "write";
    const requested = this.text(params, "path");
    const target = await this.target(requested, write);
    const content = write ? this.text(params, "content") : "";
    const limit = operation === "import" ? IMPORT_LIMIT : READ_LIMIT;
    const readOffset = operation === "read" ? this.offset(params) : null;
    const offset = readOffset ?? 0;
    const size = write ? 0 : (await stat(target)).size;
    const wholeFileLimit =
      operation === "import"
        ? "10 MiB import"
        : operation === "read" && readOffset === null
          ? "64 KiB read"
          : null;
    // Nobody is asked to approve what cannot succeed; the exact size waits for approval.
    if (wholeFileLimit && size > limit)
      throw new Error(`Local file is over the ${wholeFileLimit} limit`);
    const action = {
      read: `Read this exact local file?\n\nRequested: ${DialogText.shown(requested)}\nResolved target: ${DialogText.shown(target)}\nSize: ${size} bytes\n\n${offset ? `Its contents from byte ${offset}` : "Its contents"} will be sent to the cloud agent (maximum 64 KiB).`,
      write: `Write this exact local file?\n\nRequested: ${DialogText.shown(requested)}\nResolved target: ${DialogText.shown(target)}\n\nReplace its contents with:\n${DialogText.preview(content)}`,
      import: `Copy this exact local file into the cloud sandbox?\n\nRequested: ${DialogText.shown(requested)}\nResolved target: ${DialogText.shown(target)}\nSize: ${size} bytes\n\nA copy of the whole file will be uploaded to the cloud agent's sandbox (maximum 10 MiB).`,
    }[operation];
    await this.approve(
      operation,
      action,
      dirname(target),
      target,
      this.scope(params),
      expiresAt,
      bridge,
    );
    if ((await this.target(requested, write)) !== target)
      throw new Error("Local path changed; request approval again");
    const handle = await open(
      target,
      constants.O_NONBLOCK |
        constants.O_NOFOLLOW |
        (write ? constants.O_WRONLY | constants.O_CREAT : constants.O_RDONLY),
      0o600,
    );
    try {
      const info = await handle.stat();
      if (!info.isFile())
        throw new Error("Local access supports regular files only");
      if (write) {
        await handle.truncate(0);
        await handle.writeFile(content, "utf8");
        return { path: target, written: true };
      }
      if (offset > info.size)
        throw new Error(
          `Offset ${offset} is past the end of the ${info.size}-byte local file`,
        );
      if (wholeFileLimit && info.size > limit)
        throw new Error(
          `Local file is ${info.size} bytes, over the ${wholeFileLimit} limit`,
        );
      // Bounded by the limit even if the file grows while we read it.
      const buffer = Buffer.alloc(limit + 1);
      const { bytesRead } = await handle.read(buffer, 0, buffer.length, offset);
      if (wholeFileLimit && bytesRead > limit)
        throw new Error(`Local file grew past the ${wholeFileLimit} limit`);
      const bytes = buffer.subarray(0, bytesRead);
      if (operation === "import")
        return {
          path: target,
          size: bytesRead,
          content_base64: bytes.toString("base64"),
        };
      const page = TextPage.decode(bytes, offset);
      if (readOffset === null) return { path: target, content: page.content };
      return {
        path: target,
        content: page.content,
        size: info.size,
        offset: page.offset,
        next_offset: page.nextOffset,
      };
    } finally {
      await handle.close();
    }
  }

  private async list(
    params: Record<string, unknown>,
    expiresAt: number,
    bridge: Bridge,
  ): Promise<JsonObject> {
    const requested = this.text(params, "path");
    const target = await realpath(this.local(requested));
    if (!(await stat(target)).isDirectory())
      throw new Error("Local path is not a directory");
    await this.approve(
      "list",
      `List this exact local folder?\n\nRequested: ${DialogText.shown(requested)}\nResolved target: ${DialogText.shown(target)}`,
      target,
      target,
      this.scope(params),
      expiresAt,
      bridge,
    );
    if ((await realpath(this.local(requested))) !== target)
      throw new Error("Local path changed; request approval again");
    const dirents = (await readdir(target, { withFileTypes: true })).sort(
      (a, b) => a.name.localeCompare(b.name),
    );
    const entries = dirents.slice(0, LIST_LIMIT).map((entry) => ({
      name: entry.name,
      type: entry.isDirectory()
        ? "dir"
        : entry.isFile()
          ? "file"
          : entry.isSymbolicLink()
            ? "symlink"
            : "other",
    }));
    return {
      path: target,
      entries,
      total: dirents.length,
      truncated: dirents.length > LIST_LIMIT,
    };
  }

  private async exportFile(
    params: Record<string, unknown>,
    expiresAt: number,
    bridge: Bridge,
  ): Promise<JsonObject> {
    const requested = this.text(params, "path");
    const raw = params.content_base64;
    if (
      typeof raw !== "string" ||
      raw.length > EXPORT_BASE64_LIMIT ||
      raw.length % 4 !== 0 ||
      !BASE64_PATTERN.test(raw)
    )
      throw new Error("Invalid content_base64");
    const bytes = Buffer.from(raw, "base64");
    if (bytes.length > IMPORT_LIMIT)
      throw new Error("Local exports are limited to 10 MiB");
    const sandboxPath =
      typeof params.sandbox_path === "string" && params.sandbox_path
        ? this.text(params, "sandbox_path")
        : null;
    const target = await this.target(requested, true);
    const existing = await lstat(target).catch(() => null);
    if (existing) {
      if (!existing.isFile())
        throw new Error("Local access supports regular files only");
      if ((existing.mode & 0o222) === 0)
        throw new Error("Local file is read-only");
      await access(target, constants.W_OK);
    }
    const source = sandboxPath
      ? `From sandbox: ${DialogText.shown(sandboxPath)}\n`
      : "";
    const detail = existing
      ? `Replace this existing local file with the copy from the cloud sandbox?\n\n${source}Requested: ${DialogText.shown(requested)}\nResolved target: ${DialogText.shown(target)}\nExisting size: ${existing.size} bytes\nNew size: ${bytes.length} bytes\n\nIts existing contents will be overwritten.`
      : `Save this new file from the cloud sandbox onto this Mac?\n\n${source}Requested: ${DialogText.shown(requested)}\nResolved target: ${DialogText.shown(target)}\nSize: ${bytes.length} bytes`;
    await this.approve(
      "export",
      detail,
      dirname(target),
      target,
      this.scope(params),
      expiresAt,
      bridge,
    );
    if ((await this.target(requested, true)) !== target)
      throw new Error("Local path changed; request approval again");
    // Stage into a sibling temp file so watchers see complete files and failed writes preserve existing contents.
    const tempPath = join(dirname(target), `.robin-export-${randomUUID()}.tmp`);
    const handle = await open(
      tempPath,
      constants.O_NONBLOCK |
        constants.O_NOFOLLOW |
        constants.O_WRONLY |
        constants.O_CREAT |
        constants.O_EXCL,
      0o600,
    );
    let tempRemoved = false;
    const removeTemp = async (): Promise<void> => {
      if (tempRemoved) return;
      tempRemoved = true;
      await unlink(tempPath).catch(() => undefined);
    };
    let stagedGid: number;
    try {
      try {
        await handle.writeFile(bytes);
        stagedGid = (await handle.stat()).gid;
      } finally {
        await handle.close();
      }
      if ((await this.target(requested, true)) !== target)
        throw new Error("Local path changed; request approval again");
      if (existing) {
        const current = await lstat(target).catch(() => null);
        if (current) {
          if (!current.isFile())
            throw new Error("Local access supports regular files only");
          if ((current.mode & 0o222) === 0)
            throw new Error("Local file is read-only");
          await access(target, constants.W_OK);
          let mode = current.mode & 0o777;
          if (stagedGid !== current.gid) {
            const matched = await chown(tempPath, -1, current.gid).then(
              () => true,
              () => false,
            );
            if (!matched) mode &= 0o707;
          }
          await chmod(tempPath, mode);
        }
        await rename(tempPath, target);
        tempRemoved = true;
      } else {
        await this.publishNew(tempPath, target, bytes, removeTemp);
      }
      return { path: target, bytes: bytes.length, exported: true };
    } finally {
      await removeTemp();
    }
  }

  private async publishNew(
    tempPath: string,
    target: string,
    bytes: Buffer,
    removeTemp: () => Promise<void>,
  ): Promise<void> {
    try {
      await link(tempPath, target);
      return;
    } catch (error) {
      const code =
        error instanceof Error && "code" in error ? error.code : undefined;
      if (code === "EEXIST")
        throw new Error("Local file already exists; request approval again");
      if (
        code !== "EPERM" &&
        code !== "ENOTSUP" &&
        code !== "EOPNOTSUPP" &&
        code !== "EXDEV"
      )
        throw error;
    }
    // Free the staged copy before writing directly on filesystems without hard links (e.g. exFAT).
    await removeTemp();
    let handle: Awaited<ReturnType<typeof open>>;
    try {
      handle = await open(
        target,
        constants.O_NONBLOCK |
          constants.O_NOFOLLOW |
          constants.O_WRONLY |
          constants.O_CREAT |
          constants.O_EXCL,
        0o600,
      );
    } catch (error) {
      if (error instanceof Error && "code" in error && error.code === "EEXIST")
        throw new Error("Local file already exists; request approval again");
      throw error;
    }
    try {
      await handle.writeFile(bytes);
    } catch (error) {
      await handle.close().catch(() => undefined);
      await unlink(target).catch(() => undefined);
      throw error;
    }
    await handle.close();
  }

  async close(): Promise<void> {
    this.closed = true;
    this.grants.clear();
    this.shutdown.abort();
    for (const executor of this.executors) executor.stopAll();
    await this.bridge?.close();
    this.bridge = null;
  }
}

module.exports = { DialogText, LocalAccessBridge };
