// Drives Robin's real desktop shell under Xvfb against the local mock backend for screenshots and video.
const { createRequire } = require("node:module")
const { execFileSync, spawn } = require("node:child_process")
const { existsSync, mkdirSync, mkdtempSync, writeFileSync } = require("node:fs")
const { join, resolve } = require("node:path")
const { tmpdir } = require("node:os")

const openSwe = resolve(__dirname, "../../../..")
const desktopRoot = join(openSwe, "desktop")
const e2e = createRequire(join(openSwe, "tests/e2e/package.json"))
const { _electron: electron, chromium } = e2e("@playwright/test")
const BACKEND = process.env.ROBIN_BACKEND_URL ?? "http://127.0.0.1:3000"
const DISPLAY = process.env.DISPLAY ?? ":99"

class MockBackend {
  static async signIn(login = "alice") {
    const granted = await fetch(`${BACKEND}/control/login`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ login }),
    })
    if (!granted.ok)
      throw new Error(`No sign-in from ${BACKEND}; is dev-mock.sh running?`)
    const tokens = await granted.json()
    const environments = await fetch(
      `${BACKEND}/dashboard/api/desktop/environments`
    )
    const application = (await environments.json())?.langsmith_sign_in
    if (!application)
      throw new Error(`${BACKEND} names no public LangSmith application`)
    return { application, tokens }
  }

  /** The headers the desktop's main process sends for `login`'s sign-in. */
  static async headers(login = "alice") {
    const { application, tokens } = await MockBackend.signIn(login)
    return {
      authorization: `Bearer ${tokens.access_token}`,
      "x-organization-id": String(application.organization_id),
      "x-tenant-id": String(application.workspace_id),
    }
  }

  static async storeSignIn(appData, login = "alice") {
    const { application, tokens } = await MockBackend.signIn(login)
    const dir = join(appData, "Open SWE Development")
    mkdirSync(dir, { recursive: true })
    const grant = {
      issuer: application.issuer,
      clientId: application.client_id,
      organizationId: application.organization_id,
      workspaceId: application.workspace_id,
      refreshToken: tokens.refresh_token,
    }
    writeFileSync(
      join(dir, "langsmith-sign-in.json"),
      JSON.stringify({ grants: { [new URL(BACKEND).toString()]: grant } }),
      { mode: 0o600 }
    )
  }

  /** Starts a thread as `login` by typing into the composer; returns its id. */
  static async seedThread(prompt, login = "alice") {
    const browser = await chromium.launch()
    try {
      const page = await browser.newPage({
        extraHTTPHeaders: await MockBackend.headers(login),
      })
      page.setDefaultTimeout(120_000)
      await page.goto(`${BACKEND}/agents`)
      await page.waitForFunction(() =>
        document.querySelector(
          '[data-testid="composer-editor"][data-lexical-editor="true"]'
        )
      )
      const box = page.getByTestId("composer-editor")
      await box.click()
      await box.pressSequentially(prompt)
      await box.press("Enter")
      await page.waitForURL(/\/agents\/[0-9a-f-]{36}/, {
        waitUntil: "commit",
        timeout: 60_000,
      })
      return /\/agents\/([0-9a-f-]{36})/.exec(page.url())[1]
    } finally {
      await browser.close()
    }
  }
}

class Desktop {
  constructor(app, page) {
    this.app = app
    this.page = page
  }

  static ensureDisplay() {
    if (existsSync(`/tmp/.X11-unix/X${DISPLAY.slice(1)}`)) return
    spawn("Xvfb", [DISPLAY, "-screen", "0", "1440x900x24"], {
      detached: true,
      stdio: "ignore",
    }).unref()
    execFileSync("bash", [
      "-c",
      `for _ in $(seq 50); do [ -e /tmp/.X11-unix/X${DISPLAY.slice(1)} ] && exit; sleep 0.1; done; exit 1`,
    ])
  }

  /** Opens the shell with `archive` (a `ui.json.gz`) signed in as `login`. */
  static async launch(
    archive,
    { width = 1280, height = 800, theme = "dark", login = "alice" } = {}
  ) {
    Desktop.ensureDisplay()
    const stateRoot = mkdtempSync(join(tmpdir(), "desktop-cap-"))
    await MockBackend.storeSignIn(stateRoot, login)
    const app = await electron.launch({
      executablePath: createRequire(join(desktopRoot, "package.json"))(
        "electron"
      ),
      args: ["--no-sandbox", desktopRoot, `--backend-url=${BACKEND}`],
      env: {
        ...process.env,
        DISPLAY,
        HOME: stateRoot,
        XDG_CONFIG_HOME: stateRoot,
        APPDATA: stateRoot,
        OPEN_SWE_DESKTOP_UI_ARCHIVE: resolve(archive),
      },
    })
    await app.evaluate(({ nativeTheme }, value) => {
      nativeTheme.themeSource = value
    }, theme)
    const desktop = new Desktop(app, await Desktop.appTab(app))
    await desktop.page.evaluate(
      (value) => localStorage.setItem("open-swe-theme", value),
      theme
    )
    await desktop.setSize(width, height)
    await desktop.goto("/agents", '[data-testid="composer-editor"]')
    return desktop
  }

  static async appTab(app) {
    for (let i = 0; i < 120; i++) {
      const page = app.windows().find((w) => w.url().startsWith("robin://app/"))
      if (page) {
        await page.waitForLoadState("load")
        return page
      }
      await new Promise((r) => setTimeout(r, 500))
    }
    throw new Error("The app tab never opened")
  }

  /** Opens `path` and waits for the `ready` selector; never `networkidle`, which the dashboard's open invalidation stream can hold off forever. */
  async goto(path, ready = "main:not([role=status])") {
    await this.page.goto(`robin://app${path}`)
    await this.page.locator(ready).first().waitFor()
  }

  /** Sets the content size; the shell is a BaseWindow, so BrowserWindow APIs do not apply. */
  async setSize(width, height) {
    await this.app.evaluate(
      ({ BaseWindow }, size) => {
        for (const w of BaseWindow.getAllWindows()) {
          w.setContentSize(size.width, size.height)
          w.center()
        }
      },
      { width, height }
    )
  }

  /** Clicks the native "New Tab" menu item; the tab strip only shows with more than one tab. */
  async newTab() {
    await this.app.evaluate(({ Menu }) => {
      const find = (items) => {
        for (const item of items) {
          if (item.label === "New Tab") return item
          const found = item.submenu && find(item.submenu.items)
          if (found) return found
        }
      }
      find(Menu.getApplicationMenu().items).click()
    })
  }

  async bounds() {
    return this.app.evaluate(({ BaseWindow }) =>
      BaseWindow.getAllWindows()[0].getContentBounds()
    )
  }

  /** Moves the real X pointer to (x, y) in content coordinates, so hover and edge-peek behave as for a user. */
  async move(x, y) {
    const b = await this.bounds()
    execFileSync("xdotool", ["mousemove", String(b.x + x), String(b.y + y)], {
      env: { ...process.env, DISPLAY },
    })
  }

  async grab(file) {
    const b = await this.bounds()
    execFileSync("ffmpeg", [
      "-y",
      "-v",
      "error",
      "-f",
      "x11grab",
      "-draw_mouse",
      "1",
      "-video_size",
      `${b.width}x${b.height}`,
      "-i",
      `${DISPLAY}.0+${b.x},${b.y}`,
      "-frames:v",
      "1",
      file,
    ])
  }

  /** Records the window to an MP4 until the returned `stop()` resolves. */
  async record(file) {
    const b = await this.bounds()
    const ffmpeg = spawn(
      "ffmpeg",
      [
        "-y",
        "-v",
        "error",
        "-f",
        "x11grab",
        "-draw_mouse",
        "1",
        "-framerate",
        "30",
        "-video_size",
        `${b.width}x${b.height}`,
        "-i",
        `${DISPLAY}.0+${b.x},${b.y}`,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        file,
      ],
      { stdio: ["pipe", "inherit", "inherit"] }
    )
    return {
      stop: () =>
        new Promise((done) => {
          ffmpeg.on("exit", done)
          ffmpeg.stdin.end("q")
        }),
    }
  }

  /** The platform font families the app tab renders `selector` (default: the first element with its own text) with. */
  async fontsFor(selector) {
    if (!selector) {
      await this.page.evaluate(() => {
        const walker = document.createTreeWalker(
          document.body,
          NodeFilter.SHOW_TEXT
        )
        while (walker.nextNode()) {
          if (walker.currentNode.textContent.trim())
            return walker.currentNode.parentElement.setAttribute(
              "data-font-probe",
              ""
            )
        }
      })
      selector = "[data-font-probe]"
    }
    const cdp = await this.page.context().newCDPSession(this.page)
    await cdp.send("DOM.enable")
    await cdp.send("CSS.enable")
    const { root } = await cdp.send("DOM.getDocument")
    const { nodeId } = await cdp.send("DOM.querySelector", {
      nodeId: root.nodeId,
      selector,
    })
    const { fonts } = await cdp.send("CSS.getPlatformFontsForNode", { nodeId })
    return fonts.map((f) => f.familyName)
  }

  async close() {
    await this.app.close()
  }
}

module.exports = { Desktop, MockBackend, BACKEND }

if (require.main === module) {
  const [command, ...args] = process.argv.slice(2)
  ;(async () => {
    if (command === "seed") {
      console.log(await MockBackend.seedThread(args[0]))
    } else if (command === "still") {
      const [archive, out, route = "/agents", size = "1280x800", ready] = args
      const [width, height] = size.split("x").map(Number)
      const desktop = await Desktop.launch(archive, { width, height })
      try {
        await desktop.goto(route, ready)
        await desktop.move(width - 1, height - 1)
        await desktop.page.waitForTimeout(1000)
        await desktop.grab(out)
        console.log(JSON.stringify({ out, fonts: await desktop.fontsFor() }))
      } finally {
        await desktop.close()
      }
    } else {
      console.error(
        "usage: desktop.cjs seed <prompt> | still <ui.json.gz> <out.png> [route] [WxH] [ready-selector]"
      )
      process.exit(2)
    }
  })().catch((error) => {
    console.error(error)
    process.exit(1)
  })
}
