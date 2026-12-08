import { test, expect, type Page } from "@playwright/test";
import {
  SAME_USER,
  expectTranscriptVisible,
  latestPrBody,
  loginAs,
  reviewPageOf,
  openMultiRepoPrThreadViaSlackLink,
  openThreadActionsMenu,
  openThreadViaSlackLink,
  setPullRequestHealth,
  threadIdFromUrl,
  waitForStateToContain,
} from "./helpers/dashboard";

test.describe("thread pull requests", () => {
  test("keeps pull requests from multiple repositories above the composer", async ({
    page,
    request,
  }) => {
    await loginAs(page, SAME_USER);
    await openMultiRepoPrThreadViaSlackLink(page);

    const companionLink = page.getByRole("link", {
      name: "Open anotherorg/companion pull request #2",
    });
    await expect(async () => {
      await page.reload();
      await expect(companionLink).toBeVisible({ timeout: 8000 });
    }).toPass({ timeout: 60_000 });

    const strip = page.getByTestId("thread-pull-requests");
    await expect(strip).toBeVisible();
    await expect(
      page.getByRole("link", {
        name: "Open fakeorg/demo pull request #1",
      }),
    ).toHaveCount(0);
    await expect(
      page.getByRole("button", { name: "Show 1 more" }),
    ).toBeVisible();

    await companionLink.hover();
    const hoverCard = page.getByTestId("pr-hover-card-anotherorg/companion-2");
    await expect(hoverCard).toBeVisible();
    await expect(hoverCard).toContainText("anotherorg/companion #2");
    await expect(hoverCard).toContainText("Add companion integration");
    const companion = (
      (await (await request.get("/mock/github/data")).json()) as Array<{
        repo: string;
        number: number;
        author: string;
      }>
    ).find((pr) => pr.repo === "anotherorg/companion" && pr.number === 2);
    expect(companion?.author).toBeTruthy();
    await expect(hoverCard).toContainText(companion!.author);
    await expect(hoverCard).toContainText("main");
    await expect(hoverCard).toContainText("add-integration");
    await expect(hoverCard).toContainText("1 file");

    await page.getByRole("button", { name: "Show 1 more" }).click();
    await expect(
      page.getByRole("link", {
        name: "Open fakeorg/demo pull request #1",
      }),
    ).toBeVisible();
    await expect(companionLink).toBeVisible();

    await companionLink.click();
    await expect(page).toHaveURL(
      (url) => reviewPageOf(url) === "anotherorg/companion#2",
    );
    await expect(
      page.getByRole("heading", { name: /Add companion integration/ }),
    ).toBeVisible();
  });

  test("shows pull request links as review cards and chips with GitHub links", async ({
    page,
  }) => {
    await loginAs(page, SAME_USER);
    await page.goto("/mock/slack");
    await page.locator("#reset").click();
    await page
      .locator("#text")
      .fill(
        "<@U0BOT> E2E_PR_MENTIONS please add a greet() helper and open a PR",
      );
    await page.locator("#send").click();
    await expect(
      page.locator(".msg.bot").filter({ hasText: "Opened the pull request" }),
    ).toBeVisible({ timeout: 60_000 });
    await page.locator('.msg.bot a[href*="/agents/"]').first().click();
    await expect(page).toHaveURL(/\/agents\//);

    const card = page.getByTestId("pr-card-fakeorg/demo-1");
    await expect(async () => {
      await page.reload();
      await expect(card).toBeVisible({ timeout: 8000 });
    }).toPass({ timeout: 60_000 });
    await expect(card).toContainText("Add greet() helper");
    await expect(card).toContainText("Draft");
    const github = "Open fakeorg/demo#1 on GitHub";
    await expect(card.getByRole("link", { name: github })).toHaveAttribute(
      "href",
      /\/fakeorg\/demo\/pull\/1$/,
    );

    const chip = page.locator(".pr-link-chip");
    await expect(chip).toHaveCount(1);
    await expect(
      chip.getByRole("link", { name: "the greet() PR" }),
    ).toHaveAttribute("href", "/reviews/fakeorg/demo/pull/1");
    await expect(chip.getByRole("link", { name: github })).toHaveAttribute(
      "href",
      /\/fakeorg\/demo\/pull\/1$/,
    );
    const threadUrl = page.url();
    for (const link of [
      chip.getByRole("link", { name: "the greet() PR" }),
      card.getByRole("link", {
        name: "Review fakeorg/demo pull request #1 in Robin",
      }),
    ]) {
      // Right after the reload the transcript can re-render under the click, which then
      // never fires; click again until a tab opens.
      let reviewPage: Page | undefined;
      await expect(async () => {
        const newTab = page.context().waitForEvent("page", { timeout: 5_000 });
        await link.click({ modifiers: ["ControlOrMeta"] });
        reviewPage = await newTab;
      }).toPass({ timeout: 30_000 });
      if (!reviewPage) throw new Error("no review tab opened");
      // The new tab's load event can stall well past the timeout in CI even after the review
      // page renders; only the route it opened matters here.
      await reviewPage.waitForURL(/\/reviews\/fakeorg\/demo\/pull\/1(\?|$)/, {
        waitUntil: "commit",
      });
      await expect(page).toHaveURL(threadUrl);
      await reviewPage.close();
    }
    await page.emulateMedia({ colorScheme: "dark" });
    await card.scrollIntoViewIfNeeded();
    await page.screenshot({ path: test.info().outputPath("pr-link-card.png") });

    await card
      .getByRole("link", {
        name: "Review fakeorg/demo pull request #1 in Robin",
      })
      .click();
    await expect(page).toHaveURL(
      (url) => reviewPageOf(url) === "fakeorg/demo#1",
    );
  });

  test("shows live pull request health and submits actionable fixes", async ({
    page,
  }) => {
    await loginAs(page, SAME_USER, { showSlack: true });
    await openThreadViaSlackLink(page);
    const threadId = threadIdFromUrl(page);
    await expectTranscriptVisible(page);
    await openThreadActionsMenu(page);
    await expect(page.getByText("Open in Slack")).toBeVisible();
    await expect.poll(() => latestPrBody(page)).toContain("Slack thread");
    await page.keyboard.press("Escape");

    const summary = page.getByTestId("pr-summary-fakeorg/demo-1");
    const fixButton = page.getByRole("button", { name: "Fix PR #1" });
    await expect(summary).toHaveAttribute("data-pr-tone", "text-secondary");
    await expect(summary).not.toHaveAttribute(
      "data-pr-tone",
      "text-success-secondary",
    );
    await expect(summary).toContainText("Draft");
    await expect(fixButton).toHaveCount(0);

    await setPullRequestHealth(page, {
      draft: false,
      state: "open",
      merged: false,
      mergeable: true,
      mergeable_state: "clean",
      check_runs: [],
      statuses: [],
      review_threads: [],
    });
    await page.reload();
    await expect(summary).toHaveAttribute(
      "data-pr-tone",
      "text-success-secondary",
    );
    await expect(summary).toContainText("Reviewable");
    await expect(fixButton).toHaveCount(0);
    await page.waitForTimeout(1_000);

    await page.route("**/pull-request-status", (route) =>
      route.fulfill({ status: 502, json: { detail: "GitHub unavailable" } }),
    );
    const failedRefresh = page.waitForResponse(
      (response) =>
        response.url().endsWith("/pull-request-status") &&
        response.status() === 502,
    );
    await page.evaluate(() =>
      window.dispatchEvent(new Event("visibilitychange")),
    );
    await failedRefresh;
    await expect(summary).toHaveAttribute("data-pr-tone", "text-secondary", {
      timeout: 5_000,
    });
    await summary.focus();
    await expect(
      page.getByTestId("pr-hover-card-fakeorg/demo-1"),
    ).toContainText("GitHub health is unavailable");
    await page.keyboard.press("Escape");
    await page.unroute("**/pull-request-status");

    await setPullRequestHealth(page, {
      mergeable: false,
      mergeable_state: "dirty",
      check_runs: [
        {
          name: "unit-tests",
          status: "completed",
          conclusion: "failure",
          details_url: "https://checks.example/unit-tests",
          required: true,
        },
        {
          name: "browser-e2e",
          status: "completed",
          conclusion: "timed_out",
          details_url: "https://checks.example/browser-e2e",
          required: false,
        },
        {
          name: "preview-deploy",
          status: "in_progress",
          conclusion: null,
        },
      ],
      statuses: [
        {
          context: "legacy/security-scan",
          state: "error",
          target_url: "https://checks.example/security",
        },
      ],
      reviews: [
        {
          author: "lead-reviewer",
          state: "CHANGES_REQUESTED",
          body: "The fallback must preserve the original exception.",
          url: "https://github.example/review/1",
        },
      ],
      review_decision: "CHANGES_REQUESTED",
      review_threads: [
        {
          path: "agent/dashboard/routes.py",
          line: 42,
          comments: [
            {
              author: "reviewer-one",
              body: "Handle the null response before reading the payload.",
              url: "https://github.example/discussion/1",
            },
            {
              author: "author-one",
              body: "I handled null but still need to retain the retry reason.",
              url: "https://github.example/discussion/1-reply",
            },
          ],
        },
        {
          author: "reviewer-two",
          body: "Add regression coverage for the retry path.",
          path: "tests/dashboard/test_routes.py",
          original_line: 88,
          url: "https://github.example/discussion/2",
        },
        {
          is_resolved: true,
          author: "reviewer-three",
          body: "This resolved comment must not be counted.",
          path: "README.md",
          line: 1,
        },
      ],
    });
    await page.reload();

    await expect(summary).toHaveAttribute(
      "data-pr-tone",
      "text-warning-secondary",
    );
    await expect(summary).toContainText("3 checks");
    await expect(summary).toContainText("2 comments");
    await expect(summary).toContainText("Conflict");
    await expect(summary).toContainText("1 pending");
    await expect(fixButton).toBeVisible();

    await summary.focus();
    const hoverCard = page.getByTestId("pr-hover-card-fakeorg/demo-1");
    await expect(hoverCard).toBeVisible();
    const failingChecks = hoverCard.getByTestId("pr-failing-checks");
    await expect(failingChecks).toContainText("unit-tests");
    await expect(failingChecks).toContainText("browser-e2e");
    await expect(failingChecks).toContainText("legacy/security-scan");
    const unresolvedComments = hoverCard.getByTestId("pr-unresolved-comments");
    await expect(unresolvedComments).toContainText(
      "Handle the null response before reading the payload.",
    );
    await expect(unresolvedComments).toContainText(
      "Add regression coverage for the retry path.",
    );
    await expect(unresolvedComments).not.toContainText(
      "This resolved comment must not be counted.",
    );

    await page.keyboard.press("Escape");
    // Conflicts and checks share the button; the caret holds the comments.
    await fixButton.click();
    await expect(
      page.getByRole("menuitem", { name: "Address comments on PR #1" }),
    ).toBeVisible();
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "Fix", exact: true }).click();
    const fixPrompt = "Fresh GitHub scan:";
    await waitForStateToContain(page, threadId, fixPrompt);
    const state = await page.request.get(`/threads/${threadId}/state`);
    const stateText = JSON.stringify(await state.json());
    expect(stateText).toContain("[required] unit-tests: FAILURE");
    expect(stateText).toContain("[optional] browser-e2e: TIMED_OUT");
    // A fix is never handed the review comments to act on.
    expect(stateText).not.toContain(
      "The fallback must preserve the original exception.",
    );
    expect(stateText).not.toContain(
      "Handle the null response before reading the payload.",
    );
    await expect(page.getByText(new RegExp(fixPrompt)).first()).toBeVisible();
  });

  test("exposes the originating Slack thread for private repos", async ({
    page,
  }) => {
    await loginAs(page, SAME_USER, { showSlack: true });
    await openThreadViaSlackLink(page, { repoPrivate: true });

    await openThreadActionsMenu(page);
    const sourceItem = page.getByText("Open in Slack");
    await expect(sourceItem).toHaveAttribute("href", /^slack:\/\/channel\?/);
    await expect.poll(() => latestPrBody(page)).toContain("Slack thread");
  });
});
