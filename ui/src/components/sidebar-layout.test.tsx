/** @vitest-environment jsdom */

import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react"
import { createPortal } from "react-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { SidebarFrame, useSidebarLayout } from "./sidebar-layout"

describe("responsive sidebar", () => {
  const originalWidth = window.innerWidth

  beforeEach(() => {
    window.localStorage.clear()
    Object.defineProperty(window, "innerWidth", {
      configurable: true,
      value: 1200,
    })
  })

  afterEach(() => {
    cleanup()
    window.localStorage.clear()
    Object.defineProperty(window, "innerWidth", {
      configurable: true,
      value: originalWidth,
    })
  })

  it("auto-collapses on narrow windows and restores the desktop preference", () => {
    const { result } = renderHook(() => useSidebarLayout())
    expect(result.current.collapsed).toBe(false)

    act(() => result.current.setCollapsed(false))
    act(() => {
      Object.defineProperty(window, "innerWidth", { value: 900 })
      window.dispatchEvent(new Event("resize"))
    })
    expect(result.current.collapsed).toBe(true)
    expect(window.localStorage.getItem("open-swe.sidebar.collapsed")).toBe("0")

    act(() => result.current.toggle())
    expect(result.current.collapsed).toBe(false)
    act(() => {
      Object.defineProperty(window, "innerWidth", { value: 850 })
      window.dispatchEvent(new Event("resize"))
    })
    expect(result.current.collapsed).toBe(false)

    act(() => {
      Object.defineProperty(window, "innerWidth", { value: 1200 })
      window.dispatchEvent(new Event("resize"))
    })
    expect(result.current.collapsed).toBe(false)
    act(() => {
      Object.defineProperty(window, "innerWidth", { value: 900 })
      window.dispatchEvent(new Event("resize"))
    })
    expect(result.current.collapsed).toBe(true)
  })

  it("keeps narrow-window toggles separate from a saved collapsed desktop", () => {
    window.localStorage.setItem("open-swe.sidebar.collapsed", "1")
    Object.defineProperty(window, "innerWidth", { value: 900 })
    const { result } = renderHook(() => useSidebarLayout())
    expect(result.current.collapsed).toBe(true)

    act(() => result.current.toggle())
    expect(result.current.collapsed).toBe(false)
    expect(window.localStorage.getItem("open-swe.sidebar.collapsed")).toBe("1")

    act(() => {
      Object.defineProperty(window, "innerWidth", { value: 1200 })
      window.dispatchEvent(new Event("resize"))
    })
    expect(result.current.collapsed).toBe(true)

    act(() => result.current.toggle())
    expect(result.current.collapsed).toBe(false)
    expect(window.localStorage.getItem("open-swe.sidebar.collapsed")).toBe("0")
  })
})

describe("desktop title-bar controls", () => {
  afterEach(() => {
    cleanup()
    Reflect.deleteProperty(window, "openSweDesktop")
    vi.restoreAllMocks()
  })

  // Electron applies app regions in DOM order; anywhere but the root layout's
  // last-child host, a draggable header can follow and swallow their clicks.
  it.each([
    [false, true, false],
    [true, true, false],
    [false, false, false],
    [true, false, false],
    [false, true, true],
    [true, true, true],
  ])(
    "render in the right place (collapsed: %s, history: %s, custom header: %s)",
    async (collapsed, historyControls, customHeader) => {
      Object.defineProperty(window, "openSweDesktop", {
        configurable: true,
        value: {},
      })
      render(
        <TooltipProvider>
          <SidebarFrame
            width={260}
            setWidth={() => {}}
            collapsed={collapsed}
            historyControls={historyControls}
            renderHeader={
              customHeader
                ? (controls) => (
                    <div data-sidebar-test-header="">{controls}</div>
                  )
                : undefined
            }
            toggle={() => {}}
            peeking={false}
            setPeeking={() => {}}
          >
            <div data-desktop-drag-region="" />
          </SidebarFrame>
          <div data-desktop-window-controls="" />
        </TooltipProvider>
      )

      const toggle = await screen.findByRole("button", {
        name: collapsed ? "Expand sidebar" : "Collapse sidebar",
      })
      expect(
        toggle.closest(
          customHeader && !collapsed
            ? "[data-sidebar-test-header] > [data-no-drag]"
            : "[data-desktop-window-controls] > [data-no-drag]"
        )
      ).not.toBeNull()
      for (const name of ["Back", "Forward"]) {
        const button = screen.queryByRole("button", { name })
        expect(button?.closest("[data-no-drag]") ?? null).toBe(
          historyControls ? toggle.closest("[data-no-drag]") : null
        )
      }

      const back = vi.spyOn(window.history, "back").mockImplementation(() => {})
      const forward = vi
        .spyOn(window.history, "forward")
        .mockImplementation(() => {})
      await act(async () => {
        window.dispatchEvent(
          new KeyboardEvent("keydown", { key: "[", ctrlKey: true })
        )
      })
      expect(back).toHaveBeenCalledOnce()
      await act(async () => {
        window.dispatchEvent(
          new KeyboardEvent("keydown", { key: "]", ctrlKey: true })
        )
      })
      expect(forward).toHaveBeenCalledOnce()
    }
  )
})

describe("collapsed sidebar peek", () => {
  const originalWidth = window.innerWidth

  beforeEach(() => {
    vi.useFakeTimers()
    Object.defineProperty(window, "openSweDesktop", {
      configurable: true,
      value: {},
    })
    Object.defineProperty(window, "innerWidth", {
      configurable: true,
      value: 900,
    })
    vi.stubGlobal("matchMedia", () => ({ matches: false }))
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    Reflect.deleteProperty(window, "openSweDesktop")
    Object.defineProperty(window, "innerWidth", {
      configurable: true,
      value: originalWidth,
    })
  })

  function Frame({ menu = false }: { menu?: boolean }) {
    const layout = useSidebarLayout()
    return (
      <TooltipProvider>
        <SidebarFrame {...layout}>
          <a
            href="#thread"
            draggable
            onClick={(event) => {
              event.preventDefault()
              layout.closeOnMobile()
            }}
          >
            Thread
          </a>
          {menu &&
            createPortal(
              <div role="menu" tabIndex={-1}>
                Thread options
              </div>,
              document.body
            )}
        </SidebarFrame>
        <div data-desktop-window-controls="" />
      </TooltipProvider>
    )
  }

  const edge = () => document.querySelector("[data-sidebar-peek-edge]")
  const panel = () => document.querySelector("[data-sidebar-peek]")
  const thread = () => screen.getByRole("link", { name: "Thread" })
  const wait = (ms: number) => act(() => vi.advanceTimersByTime(ms))
  const rest = () => {
    fireEvent.pointerEnter(edge()!, { pointerType: "mouse" })
    wait(200)
  }

  it("opens after a mouse rests on the edge and closes once it has left", () => {
    render(<Frame />)

    fireEvent.pointerEnter(edge()!, { pointerType: "touch" })
    wait(1000)
    fireEvent.pointerEnter(edge()!, { pointerType: "mouse" })
    wait(150)
    fireEvent.pointerLeave(edge()!, { pointerType: "mouse" })
    wait(1000)
    expect(panel()).toBeNull()

    rest()
    expect(panel()).not.toBeNull()

    fireEvent.pointerLeave(panel()!)
    wait(200)
    fireEvent.pointerEnter(panel()!)
    wait(1000)
    expect(panel()).not.toBeNull()

    fireEvent.pointerLeave(panel()!)
    wait(250)
    expect(panel()).toBeNull()
    expect(edge()).not.toBeNull()

    rest()
    fireEvent.keyDown(window, { key: "Escape" })
    expect(panel()).toBeNull()

    rest()
    fireEvent.pointerDown(thread())
    expect(panel()).not.toBeNull()
    fireEvent.pointerDown(document.body)
    expect(panel()).toBeNull()

    rest()
    fireEvent.click(thread())
    expect(panel()).toBeNull()
    rest()
    expect(panel()).not.toBeNull()
  })

  it("stays open while a menu or a drag from it is in progress", () => {
    render(<Frame menu />)
    rest()
    act(() => screen.getByRole("menu").focus())

    fireEvent.pointerLeave(panel()!)
    fireEvent.keyDown(window, { key: "Escape" })
    fireEvent.pointerDown(document.body)
    wait(2000)
    expect(panel()).not.toBeNull()

    act(() => thread().focus())
    wait(500)
    expect(panel()).toBeNull()

    rest()
    fireEvent.dragStart(thread())
    fireEvent.pointerLeave(panel()!)
    wait(2000)
    expect(panel()).not.toBeNull()
    fireEvent.dragEnd(thread(), { clientX: 600, clientY: 300 })
    wait(500)
    expect(panel()).toBeNull()
  })

  it("pins in place and leaves browser sidebars alone", () => {
    const { unmount } = render(<Frame />)
    rest()
    const peeked = panel()

    fireEvent.click(screen.getByRole("button", { name: "Expand sidebar" }))
    expect(panel()).toBeNull()
    expect(document.querySelector("[data-sidebar-frame]")).toBe(peeked)
    fireEvent.click(screen.getByRole("button", { name: "Collapse sidebar" }))
    expect(panel()).toBeNull()
    expect(edge()).not.toBeNull()
    unmount()

    Reflect.deleteProperty(window, "openSweDesktop")
    render(<Frame />)
    expect(edge()).toBeNull()
  })
})
