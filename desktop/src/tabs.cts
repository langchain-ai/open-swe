import path from "node:path";
import type { BaseWindow, WebContentsView } from "electron";

type Tab = WebContentsView;
type MenuItem = Electron.MenuItemConstructorOptions;

const THEME_TOKENS = [
  "--bg-surface-level-1",
  "--bg-surface-level-2-hover",
  "--bg-surface-level-4",
  "--text-primary",
  "--text-tertiary",
  "--border-muted",
  "--radius-md",
  "--font-sans",
  "--page-background",
  "--strip-background",
] as const;

const STRIP_HEIGHT = 44;
/** As many threads as the app tiles in one tab (`ThreadSplit.limit`). */
const MAX_PANES = 6;
const ACTION_URL = "robin-tabs://";

interface Options {
  createTab: () => Tab;
  createStrip?: () => Tab;
  onActivate: (tab: Tab | null) => void;
  /** After a tab moves or is raised, for views laid over the front page. */
  onLaidOut: () => void;
  onNewTab?: () => void;
  onTabsChanged: () => void;
  showMenu?: (items: MenuItem[]) => void;
  dark?: () => boolean;
}

/**
 * A view that comes into sight before it has drawn shows white for a frame or
 * two. The full-width strip draws beneath the pages before they move down,
 * and a tab draws beneath the front one before it is raised.
 */
class AppTabs {
  readonly tabs: Tab[] = [];
  active: Tab | null = null;
  private opening: Tab | null = null;
  private strip: Tab | null = null;
  private stripReady = false;
  private showTabNumbers = false;
  /** Where the pages start now; it trails `top` while the strip draws first. */
  private placedTop = 0;
  private readonly themes = new WeakMap<Tab, Record<string, string>>();
  private readonly painted = new WeakSet<Tab>();
  private readonly onPainted = new WeakMap<Tab, () => void>();
  private readonly tabbed = new WeakMap<
    Tab,
    "hidden" | "stacked" | "beside-sidebar"
  >();
  private readonly sidebarInsets = new WeakMap<Tab, number>();

  constructor(
    readonly window: BaseWindow,
    private readonly options: Options,
    private readonly platform: string = process.platform,
  ) {
    window.on("resize", () => this.layout());
    window.on("enter-full-screen", () => this.layout());
    window.on("leave-full-screen", () => this.layout());
    if (this.platform === "darwin")
      window.on("blur", () => this.setTabNumbers(false));
    window.on("closed", () => {
      for (const tab of this.tabs.splice(0))
        if (!tab.webContents.isDestroyed()) tab.webContents.close();
      if (this.strip && !this.strip.webContents.isDestroyed())
        this.strip.webContents.close();
      this.strip = null;
      this.active = null;
    });
  }

  add(after: Tab | null = null): Tab {
    const tab = this.options.createTab();
    const index = after ? this.tabs.indexOf(after) : -1;
    if (index === -1) this.tabs.push(tab);
    else this.tabs.splice(index + 1, 0, tab);
    const background = this.color("--page-background");
    if (background) tab.setBackgroundColor(background);
    // Beneath every other tab, so it loads and draws out of sight.
    this.window.contentView.addChildView(tab, 0);
    if (this.options.createStrip) {
      if (!this.strip) this.createStrip(this.options.createStrip());
      this.watchCommandKey(tab);
      tab.webContents.on("page-title-updated", () => this.render());
      tab.webContents.on(
        "did-navigate-in-page",
        (_event, _url, isMainFrame) => {
          if (isMainFrame) this.render();
        },
      );
    }
    tab.webContents.on("did-finish-load", () => this.sendTabbed(tab, true));
    this.layout();
    this.options.onTabsChanged();
    return tab;
  }

  /** Raises a new tab once its page has drawn content, not an empty document. */
  activateWhenLoaded(tab: Tab): void {
    if (!this.active) {
      void this.activate(tab);
      return;
    }
    this.opening = tab;
    this.render();
    tab.setVisible(true);
    this.whenPainted(tab, () => {
      if (this.opening === tab) void this.activate(tab);
    });
  }

  /** Keeps a new tab behind the current page; it draws once so it is ready. */
  openInBackground(tab: Tab): void {
    if (!this.active) {
      void this.activate(tab);
      return;
    }
    this.whenPainted(tab, () => {
      if (tab !== this.active && tab !== this.opening) tab.setVisible(false);
    });
  }

  private whenPainted(tab: Tab, then: () => void): void {
    if (this.painted.has(tab)) return then();
    this.onPainted.set(tab, then);
    tab.webContents.once("did-fail-load", then);
    setTimeout(then, 5000);
  }

  contentPainted(tab: Tab): void {
    this.painted.add(tab);
    this.onPainted.get(tab)?.();
    this.onPainted.delete(tab);
  }

  activate(tab: Tab): Promise<void> {
    if (!this.tabs.includes(tab)) return Promise.resolve();
    this.opening = null;
    const previous = this.active;
    const changed = previous !== tab;
    if (changed && previous && !previous.webContents.isDestroyed())
      previous.webContents.send("desktop:tab-deactivated");
    this.active = tab;
    const raised = this.raise(tab);
    this.layout();
    if (!tab.webContents.isDestroyed()) tab.webContents.focus();
    if (changed) this.options.onActivate(tab);
    return raised;
  }

  private async raise(tab: Tab): Promise<void> {
    tab.setVisible(true);
    await AppTabs.drawn(tab);
    if (this.active !== tab || this.window.isDestroyed()) return;
    this.window.contentView.addChildView(tab);
    if (this.top && this.sidebarInset && this.strip)
      this.window.contentView.addChildView(this.strip);
    this.options.onLaidOut();
    // Hidden pages stop drawing; the one still loading keeps going.
    for (const other of this.tabs)
      if (other !== tab && other !== this.opening) other.setVisible(false);
  }

  private static drawn(view: Tab): Promise<void> {
    if (view.webContents.isDestroyed()) return Promise.resolve();
    const frame = view.webContents
      .executeJavaScript(
        "new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))",
      )
      .then(
        () => {},
        () => {},
      );
    return Promise.race([
      frame,
      new Promise<void>((done) => setTimeout(done, 250)),
    ]);
  }

  close(tab: Tab): void {
    this.closeTabs([tab]);
  }

  closeOthers(keep: Tab): void {
    this.closeTabs(this.tabs.filter((tab) => tab !== keep));
  }

  private closeTabs(closing: Tab[]): void {
    closing = closing.filter((tab) => this.tabs.includes(tab));
    if (!closing.length) return;
    if (closing.length === this.tabs.length) {
      this.window.close();
      return;
    }
    const remaining = this.tabs.filter((tab) => !closing.includes(tab));
    const next =
      this.active && closing.includes(this.active)
        ? (this.tabs
            .slice(this.tabs.indexOf(this.active))
            .find((tab) => remaining.includes(tab)) ?? remaining.at(-1))
        : null;
    this.tabs.splice(0, this.tabs.length, ...remaining);
    if (this.opening && closing.includes(this.opening)) this.opening = null;
    const contents = closing.map((tab) => tab.webContents);
    // The closing page stays on top until the next one is drawn over it.
    const removed = next
      ? this.activate(next)
      : (this.layout(), Promise.resolve());
    void removed.then(() => {
      for (const tab of closing) this.window.contentView.removeChildView(tab);
      for (const closed of contents) if (!closed.isDestroyed()) closed.close();
    });
    this.options.onTabsChanged();
  }

  move(tab: Tab, index: number): void {
    const from = this.tabs.indexOf(tab);
    if (from === -1 || !Number.isInteger(index)) return;
    this.tabs.splice(from, 1);
    this.tabs.splice(Math.max(0, Math.min(index, this.tabs.length)), 0, tab);
    if (this.active === tab) this.render();
    else void this.activate(tab);
  }

  cycle(step: 1 | -1): void {
    if (!this.active || this.tabs.length < 2) return;
    const index = this.tabs.indexOf(this.active);
    void this.activate(
      this.tabs[(index + step + this.tabs.length) % this.tabs.length],
    );
  }

  /** Shows the tab at `index`, counting from the end when negative. */
  select(index: number): void {
    const tab = this.tabs.at(index);
    if (tab) void this.activate(tab);
  }

  private async rename(tab: Tab, url: string): Promise<void> {
    if (!this.tabs.includes(tab)) return;
    await this.activate(tab);
    const contents = tab.webContents;
    if (
      this.active === tab &&
      !contents.isDestroyed() &&
      contents.getURL() === url
    )
      contents.send("desktop:command", "rename-thread");
  }

  /** A right-click outside any tab acts on the front tab. */
  private menu(tab: Tab | undefined): MenuItem[] {
    const keep = tab ?? this.active;
    if (!keep) return [];
    const items: MenuItem[] = [];
    if (tab) {
      const url = tab.webContents.getURL();
      const route = URL.parse(url);
      if (
        route &&
        !route.searchParams.has("subagent") &&
        route.searchParams.get("draftFocused") !== "true" &&
        /^\/agents\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\/?$/i.test(
          AppTabs.appPath(route.pathname),
        )
      ) {
        items.push({
          label: "Rename Tab",
          click: () => void this.rename(tab, url),
        });
      }
      items.push({ label: "Close Tab", click: () => this.close(tab) });
    }
    items.push({
      label: "Close Other Tabs",
      enabled: this.tabs.length > 1,
      click: () => this.closeOthers(keep),
    });
    return items;
  }

  tabFor(contents: unknown): Tab | undefined {
    return this.tabs.find((tab) => tab.webContents === contents);
  }

  findThread(
    target: URL,
    pendingUrl: (tab: Tab) => string | undefined,
    preferred?: Tab,
    standaloneOnly = false,
  ) {
    const pathname = AppTabs.appPath(target.pathname).replace(/\/$/, "");
    const id = AppTabs.threadId(pathname);
    if (!id) return undefined;
    const priority = [preferred, this.active, ...this.tabs];
    for (const tab of new Set(priority)) {
      if (!tab || tab.webContents.isDestroyed()) continue;
      const pending = pendingUrl(tab);
      const loaded = pending ? "" : tab.webContents.getURL();
      const route = URL.parse(pending || loaded);
      if (
        !route ||
        route.protocol !== target.protocol ||
        route.host !== target.host
      )
        continue;
      const currentId = AppTabs.threadId(route.pathname);
      const raw = route.searchParams.get("panes") ?? "";
      const keys =
        raw.length <= MAX_PANES * 257
          ? [
              ...new Set(
                raw
                  .split(",")
                  .filter(
                    (key) =>
                      /^[a-z0-9_-]{1,256}$/i.test(key) &&
                      key !== "new-thread-draft",
                  ),
              ),
            ].slice(0, MAX_PANES)
          : [];
      const panes = currentId && keys.includes(currentId) ? keys : [];
      const draft =
        panes.length < MAX_PANES && route.searchParams.get("draft") === "true";
      if (standaloneOnly && (draft || panes.length > 1)) continue;
      if (currentId !== id && !panes.includes(id)) continue;
      const subagent = target.searchParams.get("subagent");
      if (
        currentId === id &&
        route.searchParams.get("subagent") === subagent &&
        route.searchParams.get("draftFocused") !== "true" &&
        !route.searchParams.has("focus")
      )
        return { tab };
      // A tab still loading navigates to focusHref, so it keeps its workspace prefix.
      const prefix = loaded
        ? ""
        : route.pathname.slice(0, -AppTabs.appPath(route.pathname).length);
      route.pathname = prefix + pathname;
      if (panes.length) route.searchParams.set("panes", panes.join(","));
      else route.searchParams.delete("panes");
      route.searchParams.delete("draftFocused");
      route.searchParams.delete("focus");
      if (subagent) route.searchParams.set("subagent", subagent);
      else route.searchParams.delete("subagent");
      return {
        tab,
        pathname,
        focusHref: route.pathname + route.search + route.hash,
        loaded: Boolean(loaded),
      };
    }
  }

  /** `pathname` without the `/o/<workspace>/robin` prefix of workspace-scoped pages. */
  static appPath(pathname: string): string {
    return pathname.replace(/^\/o\/[^/]+\/robin(?=\/)/, "");
  }

  /** Whether `pathname` is the sign-in page, at the root or inside a workspace. */
  static isLoginPage(pathname: string): boolean {
    return AppTabs.appPath(pathname).replace(/\/$/, "") === "/login";
  }

  static threadId(pathname: string): string | undefined {
    const id = /^\/agents\/([a-z0-9_-]+)\/?$/i.exec(
      AppTabs.appPath(pathname),
    )?.[1];
    if (
      id &&
      ![
        "automations",
        "bots",
        "chat",
        "connections",
        "plugins",
        "reviews",
        "skills",
      ].includes(id)
    )
      return id;
  }

  get top(): number {
    return this.strip ? STRIP_HEIGHT : 0;
  }

  private get sidebarInset(): number {
    if (!this.active) return 0;
    const { width } = this.window.getContentBounds();
    const inset = this.sidebarInsets.get(this.active) ?? 0;
    return inset < width ? inset : 0;
  }

  setSidebarInset(tab: Tab, inset: unknown): void {
    if (typeof inset !== "number" || !Number.isSafeInteger(inset) || inset < 0)
      return;
    if ((this.sidebarInsets.get(tab) ?? 0) === inset) return;
    this.sidebarInsets.set(tab, inset);
    if (tab === this.active) this.layout();
  }

  setTheme(tab: Tab, tokens: unknown): void {
    if (!tokens || typeof tokens !== "object") return;
    const theme: Record<string, string> = {};
    for (const name of THEME_TOKENS) {
      const value = (tokens as Record<string, unknown>)[name];
      if (name === "--page-background" || name === "--strip-background") {
        if (typeof value === "string" && /^#[0-9a-f]{6}$/i.test(value))
          theme[name] = value;
      } else if (
        typeof value === "string" &&
        value.length <= 400 &&
        /^[\w\s#(),.%"'+/-]*$/.test(value)
      )
        theme[name] = value;
    }
    this.themes.set(tab, theme);
    if (tab !== this.active) return;
    const background = this.color("--page-background");
    if (background && !this.window.isDestroyed())
      this.window.setBackgroundColor(background);
    const stripBackground = this.color("--strip-background");
    if (stripBackground) this.strip?.setBackgroundColor(stripBackground);
    this.render();
  }

  private color(token: "--page-background" | "--strip-background") {
    return (this.active && this.themes.get(this.active))?.[token];
  }

  layout(): void {
    if (this.window.isDestroyed()) return;
    const { width } = this.window.getContentBounds();
    const x = this.top ? this.sidebarInset : 0;
    this.strip?.setBounds({ x, y: 0, width: width - x, height: STRIP_HEIGHT });
    const drawn = this.render();
    // Uncover the strip only after it has drawn the new tab.
    if (!x && this.top > this.placedTop && drawn)
      void drawn.then(() => this.placeTabs());
    else this.placeTabs();
  }

  private placeTabs(): void {
    if (this.window.isDestroyed()) return;
    const { width, height } = this.window.getContentBounds();
    const besideSidebar = this.top > 0 && this.sidebarInset > 0;
    const top = besideSidebar ? 0 : this.top;
    this.placedTop = top;
    if (this.strip) {
      if (besideSidebar) this.window.contentView.addChildView(this.strip);
      else this.window.contentView.addChildView(this.strip, 0);
    }
    for (const tab of this.tabs) {
      tab.setBounds({ x: 0, y: top, width, height: Math.max(0, height - top) });
      this.sendTabbed(tab);
    }
    this.options.onLaidOut();
  }

  private sendTabbed(tab: Tab, force = false): void {
    const state = this.placedTop
      ? "stacked"
      : this.top
        ? "beside-sidebar"
        : "hidden";
    if (!force && this.tabbed.get(tab) === state) return;
    this.tabbed.set(tab, state);
    if (tab.webContents.isDestroyed()) return;
    if (state === "beside-sidebar")
      tab.webContents.send("desktop:tabbed", false, STRIP_HEIGHT);
    else if (state === "stacked")
      tab.webContents.send("desktop:tabbed", true, STRIP_HEIGHT);
    else tab.webContents.send("desktop:tabbed", false);
  }

  private createStrip(strip: Tab): void {
    this.strip = strip;
    // A view shown for the first time paints this before its page draws.
    strip.setBackgroundColor(
      this.color("--strip-background") ??
        (this.options.dark?.() ? "#111521" : "#ffffff"),
    );
    this.watchCommandKey(strip);
    strip.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
    strip.webContents.on("will-navigate", (event, url) => {
      event.preventDefault();
      this.act(url);
    });
    strip.webContents.on("did-finish-load", () => {
      this.stripReady = true;
      this.updateTabNumbers();
      this.render();
    });
    this.window.contentView.addChildView(strip, 0);
    void strip.webContents.loadFile(
      path.join(__dirname, "../src/tab-strip.html"),
    );
  }

  private watchCommandKey(view: Tab): void {
    if (this.platform !== "darwin") return;
    view.webContents.on("before-input-event", (_event, input) => {
      if (input.key === "Meta") this.setTabNumbers(input.type === "keyDown");
    });
  }

  private setTabNumbers(visible: boolean): void {
    if (this.showTabNumbers === visible) return;
    this.showTabNumbers = visible;
    this.updateTabNumbers();
  }

  private updateTabNumbers(): void {
    const strip = this.strip;
    if (!strip || !this.stripReady || strip.webContents.isDestroyed()) return;
    void strip.webContents
      .executeJavaScript(
        `document.body.toggleAttribute("data-show-tab-numbers", ${this.showTabNumbers})`,
      )
      .catch(() => {});
  }

  private act(url: string): void {
    if (!url.startsWith(ACTION_URL)) return;
    const action = new URL(url);
    if (action.hostname === "new") return this.options.onNewTab?.();
    const tab = this.tabs.find(
      (candidate) =>
        String(candidate.webContents.id) === action.searchParams.get("id"),
    );
    if (action.hostname === "menu" && !action.searchParams.has("id")) {
      const items = this.menu(undefined);
      if (items.length) this.options.showMenu?.(items);
      return;
    }
    if (!tab) return;
    if (action.hostname === "activate") void this.activate(tab);
    else if (action.hostname === "close") this.close(tab);
    else if (action.hostname === "menu")
      this.options.showMenu?.(this.menu(tab));
    else if (action.hostname === "move")
      this.move(tab, Number(action.searchParams.get("index")));
  }

  private render(): Promise<void> | null {
    const strip = this.strip;
    if (!strip || !this.stripReady || strip.webContents.isDestroyed())
      return null;
    const state = {
      inset:
        !this.sidebarInset &&
        this.platform === "darwin" &&
        !this.window.isFullScreen()
          ? 92
          : 8,
      theme: (this.active && this.themes.get(this.active)) ?? {},
      tabs: this.tabs.map((tab) => ({
        id: tab.webContents.id,
        title: AppTabs.title(
          tab.webContents.getTitle(),
          tab.webContents.getURL(),
        ),
        active: tab === (this.opening ?? this.active),
      })),
    };
    return strip.webContents
      .executeJavaScript(`render(${JSON.stringify(state)})`)
      .then(
        () => {},
        () => {},
      );
  }

  static title(value: string, url: string): string {
    const route = URL.parse(url);
    if (route && /^\/agents\/?$/.test(AppTabs.appPath(route.pathname)))
      return "New Chat";
    const title = value.replace(/\s+·\s+Robin(?: Development)?$/, "").trim();
    return title || "Robin";
  }
}

export { AppTabs, THEME_TOKENS };
