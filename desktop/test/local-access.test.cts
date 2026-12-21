const test = require("node:test");
const assert = require("node:assert/strict");
const {
  chmod,
  mkdir,
  mkdtemp,
  readFile,
  rm,
  stat,
  symlink,
  truncate,
  writeFile,
} = require("node:fs/promises");
const { tmpdir } = require("node:os");
const { dirname, join } = require("node:path");
const { LocalAccessBridge } = require("../build/local-access.cjs");

import type { BridgeSender, JsonObject } from "open-swe-bridge-client";

type ActionReply = { result?: JsonObject; error?: string };
type QueuedAction = {
  request_id: string;
  method: string;
  params: JsonObject;
};

class LocalAccessHarness {
  requests: QueuedAction[] = [];
  /** Each action's reply, by its request id: replies can arrive in any order. */
  answers = new Map<string, (reply: ActionReply) => void>();
  waiters: (() => void)[] = [];
  approvals: string[] = [];
  offered: (string | null)[] = [];
  allow = false;
  choice: "deny" | "once" | "grant" | null = null;
  mode: "ask" | "auto" | "full" = "ask";
  /** A thread whose approvals wait until `release` is called. */
  holdThread: string | null = null;
  release: () => void = () => {};
  held = new Promise<void>((done) => (this.release = done));
  onHold: (() => void) | null = null;
  bridge: InstanceType<typeof LocalAccessBridge>;

  constructor(home?: string) {
    this.bridge = new LocalAccessBridge({
      send: this.send,
      env: () => (home ? { ...process.env, HOME: home } : process.env),
      mode: () => this.mode,
      approve: async ({
        threadId,
        threadTitle,
        concern,
        detail,
        grantFolder,
      }: {
        threadId: string | null;
        threadTitle: string | null;
        concern: string | null;
        detail: string;
        grantFolder: string | null;
      }) => {
        if (threadId && threadId === this.holdThread) {
          this.onHold?.();
          await this.held;
        }
        // Everything the person is shown, as one string for assertions.
        this.approvals.push(
          [threadTitle, concern, detail].filter(Boolean).join("\n\n"),
        );
        this.offered.push(grantFolder);
        return this.choice ?? (this.allow ? "once" : "deny");
      },
      log: () => {},
    });
  }

  send: BridgeSender = async (method, path, options) => {
    if (path.endsWith("/claim")) {
      if (!this.requests.length) {
        await new Promise<void>((done, reject) => {
          this.waiters.push(done);
          options.signal?.addEventListener(
            "abort",
            () => reject(new Error("closed")),
            { once: true },
          );
        });
      }
      return { requests: this.requests.splice(0) };
    }
    if (path.endsWith("/bridges") && method === "POST")
      return { bridge_id: "approved", heartbeat_interval_seconds: 3600 };
    if (path.includes("/requests/")) {
      const id = decodeURIComponent(path.split("/requests/")[1].split("/")[0]);
      const answer = this.answers.get(id);
      if (!answer) throw new Error("Unexpected action response");
      this.answers.delete(id);
      answer(options.body as ActionReply);
    }
    return {};
  };

  async action(method: string, params: JsonObject): Promise<ActionReply> {
    const requestId = String(Math.random());
    const result = new Promise<ActionReply>((done) =>
      this.answers.set(requestId, done),
    );
    this.requests.push({
      request_id: requestId,
      method,
      params: { expires_at: Date.now() / 1000 + 120, timeout: 120, ...params },
    });
    for (const wake of this.waiters.splice(0)) wake();
    return result;
  }
}

test("denied local writes and commands have no effects; approved writes are exact", async () => {
  const root = await mkdtemp(join(tmpdir(), "robin-local-access-"));
  const target = join(root, "file.txt");
  const harness = new LocalAccessHarness();
  await writeFile(target, "original");
  await harness.bridge.ensure();
  try {
    const denied = await harness.action("local_action", {
      operation: "write",
      path: target,
      content: "replacement",
    });
    assert.match(denied.error, /denied/);
    assert.equal(await readFile(target, "utf8"), "original");
    const command = await harness.action("local_action", {
      operation: "execute",
      cwd: root,
      command: "printf changed > file.txt",
    });
    assert.match(command.error, /denied/);
    assert.equal(await readFile(target, "utf8"), "original");
    harness.allow = true;
    const bare = await harness.action("execute", {
      command: "printf changed > file.txt",
    });
    assert.match(bare.error, /unsupported method/);
    assert.equal(await readFile(target, "utf8"), "original");
    const allowed = await harness.action("local_action", {
      operation: "write",
      path: target,
      content: "replacement",
    });
    assert.equal(allowed.result.written, true);
    assert.equal(await readFile(target, "utf8"), "replacement");
    assert.ok(harness.approvals.at(-1).includes("replacement"));
    const expired = await harness.action("local_action", {
      operation: "write",
      path: target,
      content: "expired",
      expires_at: 1,
    });
    assert.match(expired.error, /expired/);
    assert.equal(await readFile(target, "utf8"), "replacement");
  } finally {
    await harness.bridge.close();
    await rm(root, { recursive: true });
  }
});

test("approvals show hidden characters and refuse commands too long to review", async () => {
  const root = await mkdtemp(join(tmpdir(), "robin-local-access-"));
  const harness = new LocalAccessHarness();
  await harness.bridge.ensure();
  try {
    const spoofed = await harness.action("local_action", {
      operation: "execute",
      cwd: root,
      command: "echo safe ‮; rm -rf ~",
    });
    assert.match(spoofed.error, /denied/);
    assert.ok(harness.approvals.at(-1).includes("\\u{202e}"));
    assert.ok(!harness.approvals.at(-1).includes("‮"));
    const approvals = harness.approvals.length;
    const long = await harness.action("local_action", {
      operation: "execute",
      cwd: root,
      command: `echo ${"x".repeat(5000)}`,
    });
    assert.match(long.error, /too long to review/);
    assert.equal(harness.approvals.length, approvals);
    await harness.action("local_action", {
      operation: "write",
      path: join(root, "big.txt"),
      content: "y".repeat(10000),
    });
    // The approval panel scrolls, so a write's whole content is shown.
    assert.ok(harness.approvals.at(-1).includes("y".repeat(10000)));
  } finally {
    await harness.bridge.close();
    await rm(root, { recursive: true });
  }
});

test("~ paths resolve under the person's home, and import returns whole binary files", async () => {
  const home = await mkdtemp(join(tmpdir(), "robin-local-home-"));
  const harness = new LocalAccessHarness(home);
  harness.allow = true;
  const binary = Buffer.alloc(100 * 1024, 0xff);
  binary.fill(0x61, 0, 64 * 1024 + 1);
  await writeFile(join(home, "note.txt"), "hello");
  await writeFile(join(home, "data.bin"), binary);
  await harness.bridge.ensure();
  try {
    const read = await harness.action("local_action", {
      operation: "read",
      path: "~/note.txt",
    });
    assert.equal(read.result.content, "hello");
    assert.ok(harness.approvals.at(-1).includes("~/note.txt"));
    const firstPage = await harness.action("local_action", {
      operation: "read",
      path: "~/data.bin",
      offset: 0,
    });
    assert.equal(firstPage.result.next_offset, 64 * 1024);
    const notText = await harness.action("local_action", {
      operation: "read",
      path: "~/data.bin",
      offset: firstPage.result.next_offset,
    });
    assert.match(notText.error, /not UTF-8 text.*local_import_file/);
    assert.doesNotMatch(notText.error, /next_offset/);
    const imported = await harness.action("local_action", {
      operation: "import",
      path: "~/data.bin",
    });
    assert.equal(imported.result.size, binary.length);
    assert.ok(
      Buffer.from(imported.result.content_base64, "base64").equals(binary),
    );
    await writeFile(join(home, "huge.bin"), "");
    await truncate(join(home, "huge.bin"), 10 * 1024 * 1024 + 1);
    const approvals = harness.approvals.length;
    const huge = await harness.action("local_action", {
      operation: "import",
      path: "~/huge.bin",
    });
    assert.equal(huge.error, "Local file is over the 10 MiB import limit");
    assert.equal(harness.approvals.length, approvals);
    const relative = await harness.action("local_action", {
      operation: "read",
      path: "note.txt",
    });
    assert.match(relative.error, /absolute or start with ~\//);
  } finally {
    await harness.bridge.close();
    await rm(home, { recursive: true });
  }
});

test("a file over 64 KiB reads in approved pages that rebuild it exactly", async () => {
  const home = await mkdtemp(join(tmpdir(), "robin-local-pages-"));
  const harness = new LocalAccessHarness(home);
  harness.allow = true;
  const limit = 64 * 1024;
  // The three-byte characters straddle the page limit.
  const text = `ab${"€".repeat(50_000)}`;
  const size = Buffer.byteLength(text);
  await writeFile(join(home, "plan.md"), text);
  await writeFile(join(home, "exact.txt"), "x".repeat(limit));
  await harness.bridge.ensure();
  const read = (path: string, offset?: number) =>
    harness.action("local_action", { operation: "read", path, offset });
  try {
    let rebuilt = "";
    let pages = 0;
    assert.match((await read("~/plan.md")).error, /64 KiB read limit/);
    assert.equal(harness.approvals.length, 0);
    let offset: number | null = 0;
    while (offset !== null) {
      const { result }: ActionReply = await read("~/plan.md", offset);
      assert.ok(Buffer.byteLength(result.content as string) <= limit);
      assert.equal(result.size, size);
      assert.equal(result.offset, offset);
      if (offset)
        assert.ok(harness.approvals.at(-1).includes(`byte ${offset}`));
      rebuilt += result.content;
      offset = result.next_offset as number | null;
      pages += 1;
    }
    assert.equal(rebuilt, text);
    assert.equal(pages, 3);
    // Every page asks the person again outside a grant.
    assert.equal(harness.approvals.length, pages);

    const exact = await read("~/exact.txt", 0);
    assert.equal(exact.result.next_offset, null);
    const end = await read("~/exact.txt", limit);
    assert.equal(end.result.content, "");
    assert.equal(end.result.next_offset, null);

    assert.match((await read("~/plan.md", 3)).error, /next_offset/);
    assert.match((await read("~/plan.md", size + 1)).error, /past the end/);
    assert.match((await read("~/plan.md", -1)).error, /Invalid offset/);
    harness.allow = false;
    assert.match((await read("~/plan.md", size + 1)).error, /denied/);
  } finally {
    await harness.bridge.close();
    await rm(home, { recursive: true });
  }
});

test("a thread grant runs cleared actions in its checkout without asking, and nothing else", async () => {
  const home = await mkdtemp(join(tmpdir(), "robin-local-grant-"));
  const harness = new LocalAccessHarness(home);
  await mkdir(join(home, "code/demo/src"), { recursive: true });
  await mkdir(join(home, "code/demo/.git"));
  await writeFile(join(home, "code/demo/src/app.py"), "print(1)");
  await writeFile(join(home, "code/demo/notes.md"), "notes");
  await writeFile(join(home, "top.txt"), "top");
  await harness.bridge.ensure();
  const thread = {
    thread_id: "t1",
    thread_title: "Finish the TODO",
    cleared: true,
  };
  try {
    harness.choice = "grant";
    const first = await harness.action("local_action", {
      ...thread,
      operation: "read",
      path: "~/code/demo/src/app.py",
    });
    assert.equal(first.result.content, "print(1)");
    // The grant covers the whole checkout, not just the file's folder.
    assert.ok(harness.offered.at(-1).endsWith("/code/demo"));
    assert.ok(harness.approvals.at(-1).includes("Finish the TODO"));

    harness.choice = "deny";
    const asked = harness.approvals.length;
    const inside = await harness.action("local_action", {
      ...thread,
      operation: "read",
      path: "~/code/demo/notes.md",
    });
    assert.equal(inside.result.content, "notes");
    assert.equal(harness.approvals.length, asked);

    for (const params of [
      {
        ...thread,
        cleared: false,
        concern: "exfiltration",
        operation: "read",
        path: "~/code/demo/notes.md",
      },
      {
        ...thread,
        thread_id: "t2",
        operation: "read",
        path: "~/code/demo/notes.md",
      },
      { ...thread, operation: "read", path: "~/top.txt" },
    ]) {
      const denied = await harness.action("local_action", params);
      assert.match(denied.error, /denied/);
    }
    assert.equal(harness.approvals.length, asked + 3);
    assert.match(harness.approvals.at(-3), /send data off this Mac/);
    assert.equal(harness.offered.at(-3), null);
    assert.equal(harness.offered.at(-1), null);

    // list and export run inside the thread grant without asking.
    const listed = await harness.action("local_action", {
      ...thread,
      operation: "list",
      path: "~/code/demo",
    });
    assert.ok(
      listed.result.entries.some(
        (entry) => entry.name === "notes.md" && entry.type === "file",
      ),
    );
    const payload = Buffer.from([0x25, 0x50, 0x44, 0x46, 0x00, 0xff]);
    const exported = await harness.action("local_action", {
      ...thread,
      operation: "export",
      sandbox_path: "/workspace/report.pdf",
      path: "~/code/demo/report.pdf",
      content_base64: payload.toString("base64"),
    });
    assert.equal(exported.result.exported, true);
    assert.ok(
      (await readFile(join(home, "code/demo/report.pdf"))).equals(payload),
    );
    assert.equal(harness.approvals.length, asked + 3);

    // Replacing an existing file discloses replacement and preserves ordinary mode bits; read-only files are rejected.
    await chmod(join(home, "code/demo/report.pdf"), 0o755);
    harness.choice = "once";
    const updated = Buffer.from("updated-pdf");
    const replaced = await harness.action("local_action", {
      thread_id: "t2",
      cleared: true,
      operation: "export",
      path: "~/code/demo/report.pdf",
      content_base64: updated.toString("base64"),
    });
    assert.equal(replaced.result.exported, true);
    assert.match(harness.approvals.at(-1), /Replace this existing local file/);
    assert.ok(
      (await readFile(join(home, "code/demo/report.pdf"))).equals(updated),
    );
    assert.equal(
      (await stat(join(home, "code/demo/report.pdf"))).mode & 0o777,
      0o755,
    );

    const locked = join(home, "code/demo/locked.txt");
    await writeFile(locked, "keep");
    await chmod(locked, 0o444);
    const refusedReadOnly = await harness.action("local_action", {
      ...thread,
      operation: "export",
      path: "~/code/demo/locked.txt",
      content_base64: Buffer.from("overwrite").toString("base64"),
    });
    assert.match(refusedReadOnly.error, /read-only|EACCES/);
    assert.equal(await readFile(locked, "utf8"), "keep");
    await chmod(locked, 0o644);

    harness.holdThread = "race";
    const waiting = new Promise<void>((done) => (harness.onHold = done));
    const racing = harness.action("local_action", {
      thread_id: "race",
      cleared: true,
      operation: "export",
      path: "~/code/demo/new.bin",
      content_base64: Buffer.from("from-sandbox").toString("base64"),
    });
    await waiting;
    await writeFile(join(home, "code/demo/new.bin"), "created-meanwhile");
    harness.release();
    assert.match((await racing).error, /already exists/);
    assert.equal(
      await readFile(join(home, "code/demo/new.bin"), "utf8"),
      "created-meanwhile",
    );
    harness.holdThread = null;
    harness.onHold = null;
    harness.choice = "deny";
    const beforeLink = harness.approvals.length;

    // A link inside the checkout to a credential file still asks.
    await writeFile(join(home, "code/demo/.env"), "TOKEN=secret");
    await symlink(".env", join(home, "code/demo/config.txt"));
    const viaLink = await harness.action("local_action", {
      ...thread,
      operation: "read",
      path: "~/code/demo/config.txt",
    });
    assert.match(viaLink.error, /denied/);
    assert.equal(harness.approvals.length, beforeLink + 1);

    // No grant is offered for a folder above home.
    const above = join(dirname(home), `robin-above-home-${Date.now()}.txt`);
    await writeFile(above, "above");
    try {
      await harness.action("local_action", {
        ...thread,
        thread_id: "t3",
        operation: "read",
        path: above,
      });
      assert.equal(harness.offered.at(-1), null);
    } finally {
      await rm(above);
    }

    harness.bridge.grants.revoke("t1");
    await harness.action("local_action", {
      ...thread,
      operation: "read",
      path: "~/code/demo/notes.md",
    });
    assert.equal(harness.approvals.length, beforeLink + 3);
  } finally {
    await harness.bridge.close();
    await rm(home, { recursive: true });
  }
});

test("closing local access mid-approval answers offline, not denied", async () => {
  const home = await mkdtemp(join(tmpdir(), "robin-local-close-"));
  const harness = new LocalAccessHarness(home);
  harness.choice = "deny";
  harness.holdThread = "slow";
  await writeFile(join(home, "note.txt"), "hello");
  await harness.bridge.ensure();
  try {
    const slow = harness.action("local_action", {
      thread_id: "slow",
      operation: "read",
      path: "~/note.txt",
    });
    await harness.action("local_action", {
      thread_id: "fast",
      operation: "read",
      path: "~/note.txt",
    });
    const closing = harness.bridge.close();
    harness.release();
    assert.match((await slow).error, /offline/);
    await closing;
  } finally {
    await rm(home, { recursive: true });
  }
});

const { ApprovalQueue } = require("../build/approval-queue.cjs");

test("only a decision by id settles a request; an abort denies it", async () => {
  let changes = 0;
  const queue = new ApprovalQueue(() => (changes += 1));
  const request = {
    kind: "read",
    threadId: "t1",
    threadTitle: "Thread",
    concern: null,
    detail: "Read this exact local file?",
    grantFolder: null,
  };
  const decided = queue.request(request, new AbortController().signal);
  const aborted = new AbortController();
  const expiring = queue.request(
    { ...request, threadId: "t2" },
    aborted.signal,
  );
  assert.equal(queue.list("t1").length, 1);
  assert.equal(queue.list().length, 2);
  const [first] = queue.list("t1");
  assert.equal(queue.first().id, first.id);
  assert.equal(queue.decide("not-a-request", "once"), false);
  assert.equal(queue.decide(first.id, "grant"), true);
  assert.equal(await decided, "grant");
  aborted.abort();
  assert.equal(await expiring, "deny");
  assert.equal(
    await queue.request(
      request,
      AbortSignal.abort(new DOMException("timed out", "TimeoutError")),
    ),
    "expired",
  );
  assert.equal(queue.list().length, 0);
  assert.equal(queue.decide(first.id, "once"), false);
  assert.ok(changes >= 4);
});

test("mid-wait approval expiry reports expired while explicit deny reports denied", async () => {
  const root = await mkdtemp(join(tmpdir(), "robin-local-expiry-"));
  const target = join(root, "file.txt");
  await writeFile(target, "original");
  const harness = new LocalAccessHarness(root);
  let onQueued: (() => void) | null = null;
  const queue = new ApprovalQueue(() => onQueued?.());
  harness.bridge = new LocalAccessBridge({
    send: harness.send,
    env: () => ({ ...process.env, HOME: root }),
    approve: (request, signal) => queue.request(request, signal),
    log: () => {},
  });
  await harness.bridge.ensure();
  try {
    const expired = await harness.action("local_action", {
      thread_id: "t1",
      operation: "write",
      path: target,
      content: "timed out",
      expires_at: Date.now() / 1000 + 0.05,
    });
    assert.equal(expired.error, "Local action expired");
    assert.equal(queue.list().length, 0);
    assert.equal(await readFile(target, "utf8"), "original");

    const queued = new Promise<void>((resolve) => {
      onQueued = () => {
        if (queue.list("t1").length > 0) {
          onQueued = null;
          resolve();
        }
      };
    });
    const pendingDeny = harness.action("local_action", {
      thread_id: "t1",
      operation: "write",
      path: target,
      content: "denied",
    });
    await queued;
    const [pending] = queue.list("t1");
    assert.equal(queue.decide(pending.id, "deny"), true);
    assert.equal((await pendingDeny).error, "Local action denied");
    assert.equal(await readFile(target, "utf8"), "original");
  } finally {
    await harness.bridge.close();
    await rm(root, { recursive: true });
  }
});

test("a thread waiting on approval doesn't hold another thread's actions", async () => {
  const home = await mkdtemp(join(tmpdir(), "robin-local-threads-"));
  const harness = new LocalAccessHarness(home);
  harness.choice = "once";
  harness.holdThread = "slow";
  await writeFile(join(home, "note.txt"), "hello");
  await harness.bridge.ensure();
  try {
    const slow = harness.action("local_action", {
      thread_id: "slow",
      operation: "read",
      path: "~/note.txt",
    });
    const fast = await harness.action("local_action", {
      thread_id: "fast",
      operation: "read",
      path: "~/note.txt",
    });
    assert.equal(fast.result.content, "hello");
    harness.release();
    assert.equal((await slow).result.content, "hello");
  } finally {
    await harness.bridge.close();
    await rm(home, { recursive: true });
  }
});

const { LocalAccessModePreference } = require("../build/local-access-mode.cjs");

test("auto mode approves classifier-cleared non-credential actions; full mode approves all without asking", async () => {
  const home = await mkdtemp(join(tmpdir(), "robin-local-modes-"));
  const harness = new LocalAccessHarness(home);
  await mkdir(join(home, ".config/gh"), { recursive: true });
  await writeFile(join(home, "note.txt"), "hello");
  await writeFile(join(home, ".env"), "SECRET=1");
  await writeFile(join(home, ".config/gh/hosts.yml"), "oauth_token: gho_test");
  await harness.bridge.ensure();
  try {
    harness.mode = "auto";
    // Classifier-reviewed writes run without asking.
    const clearedWrite = await harness.action("local_action", {
      thread_id: "t1",
      cleared: true,
      operation: "write",
      path: "~/note.txt",
      content: "updated",
    });
    assert.equal(clearedWrite.result.written, true);
    assert.equal(harness.approvals.length, 0);

    // Unreviewed reads outside a granted folder, flagged actions, and credentials still ask.
    for (const params of [
      { thread_id: "t1", cleared: true, operation: "read", path: "~/note.txt" },
      {
        thread_id: "t1",
        cleared: false,
        concern: "destructive",
        operation: "write",
        path: "~/note.txt",
        content: "bad",
      },
      {
        thread_id: "t1",
        cleared: true,
        operation: "write",
        path: "~/.env",
        content: "X=1",
      },
      {
        thread_id: "t1",
        cleared: true,
        operation: "import",
        path: "~/.config/gh/hosts.yml",
      },
    ]) {
      const denied = await harness.action("local_action", params);
      assert.match(denied.error, /denied/);
    }
    assert.equal(harness.approvals.length, 4);

    harness.mode = "full";
    const fullFlagged = await harness.action("local_action", {
      thread_id: "t1",
      cleared: false,
      concern: "destructive",
      operation: "read",
      path: "~/note.txt",
    });
    const fullCred = await harness.action("local_action", {
      thread_id: "t1",
      cleared: true,
      operation: "read",
      path: "~/.config/gh/hosts.yml",
    });
    assert.equal(fullFlagged.result.content, "updated");
    assert.equal(fullCred.result.content, "oauth_token: gho_test");
    assert.equal(harness.approvals.length, 4);
  } finally {
    await harness.bridge.close();
    await rm(home, { recursive: true });
  }
});

test("local access mode defaults to ask, confirms widening natively, and persists across reloads", async () => {
  const dir = await mkdtemp(join(tmpdir(), "robin-local-mode-pref-"));
  const filename = join(dir, "local-access-mode.json");
  let prompts = 0;
  let confirmResponse = 0;
  const dialog = {
    showMessageBox: async () => {
      prompts += 1;
      return { response: confirmResponse, checkboxChecked: false };
    },
  };
  try {
    const pref = new LocalAccessModePreference(filename);
    assert.equal(pref.current, "ask");

    // Cancelled widening keeps the previous mode.
    assert.equal(await pref.choose("full", null, dialog, "Robin"), "ask");
    assert.equal(prompts, 1);

    // Confirmed widening persists across reloads.
    confirmResponse = 1;
    assert.equal(await pref.choose("full", null, dialog, "Robin"), "full");
    assert.equal(prompts, 2);
    assert.equal(new LocalAccessModePreference(filename).current, "full");

    // Narrowing requires no confirmation dialog.
    assert.equal(await pref.choose("ask", null, dialog, "Robin"), "ask");
    assert.equal(prompts, 2);

    // Failed persistence leaves both in-memory and saved state unchanged.
    await rm(dir, { recursive: true });
    await assert.rejects(() => pref.choose("full", null, dialog, "Robin"));
    assert.equal(pref.current, "ask");
    await mkdir(dir, { recursive: true });

    // Legacy files with enabled: true preserve their mode; enabled: false stays ask.
    await writeFile(filename, JSON.stringify({ enabled: true, mode: "auto" }));
    assert.equal(new LocalAccessModePreference(filename).current, "auto");
    await writeFile(filename, JSON.stringify({ enabled: false, mode: "full" }));
    assert.equal(new LocalAccessModePreference(filename).current, "ask");
  } finally {
    await rm(dir, { recursive: true });
  }
});
