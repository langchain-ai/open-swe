import { test, expect } from "@playwright/test";
import { loginAs, SAME_USER } from "./helpers/dashboard";

type Shift = { value: number; at: number; nodes: Array<string> };

// More chats than a folder shows, and a second folder, whichever specs ran
// before this one. The busy folder sorts first and its chats arrive last.
const FOLDERS = [
  { repo: "layout-busy", chats: 30, delay: 2000 },
  { repo: "layout-quiet", chats: 1, delay: 500 },
];
const SEEDED = FOLDERS.flatMap(({ repo, chats }, folder) =>
  Array.from({ length: chats }, (_, index) => ({
    id: `78000000-0000-4000-8000-${String(folder * 100 + index).padStart(12, "0")}`,
    repo,
    title: `Layout ${repo} ${index + 1}`,
    age: folder * 60_000 + index,
  })),
);

// A route handler still reading a response when the test ends must not fail it.
test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
  await Promise.all(
    SEEDED.map(({ id }) => page.request.delete(`/threads/${id}`)),
  );
});

// Data arriving after first paint (threads, projects, repositories, each
// folder's chats) must not move what is already on screen. Slowing the CPU
// widens the window between first paint and the data arriving, which is where
// shifts happen.
test("the new-thread page does not shift while it loads", async ({
  page,
  context,
}) => {
  await loginAs(page, SAME_USER);
  await Promise.all(
    SEEDED.map(({ id }) => page.request.delete(`/threads/${id}`)),
  );
  const now = Date.now();
  const created = await Promise.all(
    SEEDED.map(({ id, repo, title, age }) =>
      page.request.post("/threads", {
        data: {
          thread_id: id,
          metadata: {
            owner_login: SAME_USER.login,
            participant_logins: { [SAME_USER.login]: true },
            title,
            source: "dashboard",
            origin: "dashboard",
            thread_category: "interactive",
            trigger_kind: "user",
            repo_owner: "acme",
            repo_name: repo,
            created_at_ms: now - age,
            updated_at_ms: now - age,
          },
        },
      }),
    ),
  );
  expect(created.every((response) => response.ok())).toBeTruthy();
  await page.route("**/dashboard/api/threads/page?*", async (route) => {
    const repo = new URL(route.request().url()).searchParams.get("repo");
    const folder = FOLDERS.find((entry) => repo === `acme/${entry.repo}`);
    if (folder)
      await new Promise((resolve) => setTimeout(resolve, folder.delay));
    await route.continue();
  });
  await context.addInitScript(() => {
    const shifts: Array<Shift> = [];
    (window as unknown as { __shifts: Array<Shift> }).__shifts = shifts;
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries() as Array<
        PerformanceEntry & {
          value: number;
          hadRecentInput: boolean;
          sources: Array<{
            node: Node | null;
            previousRect: DOMRectReadOnly;
            currentRect: DOMRectReadOnly;
          }>;
        }
      >) {
        if (entry.hadRecentInput) continue;
        shifts.push({
          value: entry.value,
          at: entry.startTime,
          nodes: entry.sources.map(
            (source) =>
              `${source.node?.textContent?.trim().slice(0, 40) ?? source.node?.nodeName} ` +
              `y ${source.previousRect.y}→${source.currentRect.y} x ${source.previousRect.x}→${source.currentRect.x}`,
          ),
        });
      }
    }).observe({ type: "layout-shift", buffered: true });
  });
  await page.route(
    "**/dashboard/api/options",
    async (route) => {
      const response = await route.fetch();
      await new Promise((resolve) => setTimeout(resolve, 1500));
      await route.fulfill({ response });
    },
    { times: 1 },
  );
  const cdp = await context.newCDPSession(page);
  await cdp.send("Emulation.setCPUThrottlingRate", { rate: 4 });

  const lateOptions = page.waitForResponse("**/dashboard/api/options");
  await page.goto("/agents");
  await expect(
    page.getByRole("heading", { name: "What should we work on?" }),
  ).toBeVisible();
  await expect(page.getByTestId("sidebar-threads-skeleton")).toHaveCount(0);
  for (const { repo } of FOLDERS)
    await expect(
      page.getByRole("button", { name: repo, exact: true }),
    ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Show more" }).first(),
  ).toBeVisible();
  await lateOptions;
  await expect(page.getByRole("button", { name: "Environment" })).toHaveCount(
    0,
  );
  await page.waitForTimeout(1000);

  // Under the throttled CPU Chrome paints the server's markup before it has
  // parsed all of it; those partial frames are not data moving the page.
  const shifts = await page.evaluate(() => {
    const parsed = (
      performance.getEntriesByType(
        "navigation",
      )[0] as PerformanceNavigationTiming
    ).domInteractive;
    return (window as unknown as { __shifts: Array<Shift> }).__shifts.filter(
      (shift) => shift.at >= parsed,
    );
  });
  expect(shifts, JSON.stringify(shifts, null, 2)).toEqual([]);
});
