const test = require("node:test");
const assert = require("node:assert/strict");
const { DesktopEnvironments } = require("../build/desktop-environments.cjs");

function backend(answers) {
  const requests = [];
  let clock = 0;
  const environments = new DesktopEnvironments({
    now: () => clock,
    maxAgeMs: 1_000,
    fetch: async (url) => {
      requests.push(url);
      const answer = answers.shift();
      if (answer instanceof Error) throw answer;
      return new Response(JSON.stringify(answer), { status: 200 });
    },
  });
  return { environments, requests, advance: (ms) => (clock += ms) };
}

test("keeps only well-formed dashboard origins", () => {
  assert.deepEqual(
    DesktopEnvironments.parseDashboardOrigins({
      dashboard_origins: [
        "https://robin.langchain.dev",
        "https://openswe.langchain.dev/",
        "file:///etc/passwd",
        "not a url",
        7,
      ],
    }),
    ["https://robin.langchain.dev", "https://openswe.langchain.dev"],
  );
  assert.deepEqual(
    DesktopEnvironments.parseDashboardOrigins({ environments: [] }),
    [],
  );
  assert.deepEqual(DesktopEnvironments.parseDashboardOrigins(null), []);
});

test("puts the link base URL before the dashboard origins", async () => {
  const { environments } = backend([
    {
      dashboard_origins: ["https://robin.example"],
      dashboard_link_base_url: "https://smith.example/o/ws-1/robin",
    },
  ]);
  assert.deepEqual(
    await environments.dashboardOrigins("https://robin.example"),
    ["https://smith.example/o/ws-1/robin", "https://robin.example"],
  );
});

test("asks a backend once, then again after the answer ages out", async () => {
  const { environments, requests, advance } = backend([
    { dashboard_origins: ["https://openswe.example"] },
    { dashboard_origins: ["https://robin.example", "https://openswe.example"] },
  ]);
  const url = "https://openswe.example/";
  assert.deepEqual(environments.knownDashboardOrigins(url), []);
  assert.deepEqual(await environments.dashboardOrigins(url), [
    "https://openswe.example",
  ]);
  assert.deepEqual(await environments.dashboardOrigins(url), [
    "https://openswe.example",
  ]);
  assert.deepEqual(environments.knownDashboardOrigins(url), [
    "https://openswe.example",
  ]);
  assert.equal(requests.length, 1);
  advance(1_000);
  assert.deepEqual(await environments.dashboardOrigins(url), [
    "https://robin.example",
    "https://openswe.example",
  ]);
  assert.deepEqual(environments.knownDashboardOrigins(url), [
    "https://robin.example",
    "https://openswe.example",
  ]);
  assert.deepEqual(requests, [
    "https://openswe.example/dashboard/api/desktop/environments",
    "https://openswe.example/dashboard/api/desktop/environments",
  ]);
});

test("asks again right after a failed request", async () => {
  const { environments, requests } = backend([
    new Error("offline"),
    { dashboard_origins: ["https://robin.example"] },
  ]);
  const url = "https://openswe.example/";
  await assert.rejects(environments.dashboardOrigins(url), /offline/);
  assert.deepEqual(await environments.dashboardOrigins(url), [
    "https://robin.example",
  ]);
  assert.equal(requests.length, 2);
});

test("builds dashboard page links on the advertised base URL", () => {
  const page = DesktopEnvironments.dashboardPageUrl;
  assert.equal(
    page(
      { dashboard_base_url: "https://robin.example/robin" },
      "https://api.example/",
      "/agents/abc",
    ),
    "https://robin.example/robin/agents/abc",
  );
  assert.equal(
    page(
      { dashboard_base_url: "https://smith.example/o/ws/robin" },
      "https://api.example/",
      "/o/ws/robin/agents/abc?x=1",
    ),
    "https://smith.example/o/ws/robin/agents/abc?x=1",
  );
  assert.equal(
    page(null, "https://api.example/mount/", "/agents/abc"),
    "https://api.example/mount/agents/abc",
  );
  assert.equal(
    page({ dashboard_base_url: "file:///etc" }, "https://api.example", "/x"),
    "https://api.example/x",
  );
  assert.throws(() => page(null, "https://api.example", "//evil.example/x"));
  assert.throws(() => page(null, "https://api.example", "agents/abc"));
});

test("builds dashboard page links on the advertised link base URL", () => {
  const page = DesktopEnvironments.dashboardPageUrl;
  const payload = {
    dashboard_base_url: "https://robin.example",
    dashboard_link_base_url: "https://smith.example/o/inc/robin",
  };
  assert.equal(
    page(payload, "https://api.example/", "/o/ws/robin/agents/abc?x=1#y"),
    "https://smith.example/o/ws/robin/agents/abc?x=1#y",
  );
  assert.equal(
    page(payload, "https://api.example/", "/agents/abc"),
    "https://smith.example/o/inc/robin/agents/abc",
  );
  assert.equal(
    page(
      { ...payload, dashboard_link_base_url: "https://links.example/robin" },
      "https://api.example/",
      "/o/ws/robin/agents/abc",
    ),
    "https://links.example/robin/o/ws/robin/agents/abc",
  );
  assert.equal(
    page(
      { ...payload, dashboard_link_base_url: "javascript:alert(1)" },
      "https://api.example/",
      "/o/ws/robin/agents/abc",
    ),
    "https://robin.example/o/ws/robin/agents/abc",
  );
  assert.throws(() => page(payload, "https://api.example/", "//evil.example"));
});

test("falls back to the backend when the environments request fails", async () => {
  const { environments } = backend([new Error("offline")]);
  assert.equal(
    await environments.dashboardPageUrl("https://api.example/", "/agents/a"),
    "https://api.example/agents/a",
  );
});
