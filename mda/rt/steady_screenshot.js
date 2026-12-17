export async function steadyScreenshot(
  page,
  path,
  loaders = "[data-review-loading]",
  loading = false
) {
  const ready = (wait) =>
    page.evaluate(
      async (options) => {
        const visible = (element) => {
          const box = element.getBoundingClientRect()
          return (
            element.checkVisibility({
              visibilityProperty: true,
              opacityProperty: true,
            }) &&
            box.width > 0 &&
            box.height > 0 &&
            box.right > 0 &&
            box.left < innerWidth &&
            box.bottom > 0 &&
            box.top < innerHeight
          )
        }
        for (const video of document.querySelectorAll("video")) {
          video.pause()
          if (video.currentTime) video.currentTime = 0
        }
        const end = Date.now() + (options.wait ? 30_000 : 0)
        do {
          const busy = [...document.querySelectorAll(options.loaders)].some(
            visible
          )
          if (options.loading && !busy) return false
          if (
            busy === options.loading &&
            document.fonts.status === "loaded" &&
            ![...document.images].some(
              (image) => !image.complete && visible(image)
            )
          )
            return true
          if (Date.now() >= end) return false
          await new Promise((resolve) => setTimeout(resolve, 250))
        } while (Date.now() <= end)
        return false
      },
      { loaders, loading, wait }
    )
  const take = async (save) => {
    if (!(await ready(!save))) throw new Error("Expected page state not ready")
    const bytes = await page.screenshot({
      ...(save ? { path } : {}),
      animations: "disabled",
      style: "[data-review-moving] { opacity: 0 !important }",
    })
    if (!(await ready(false)))
      throw new Error("Page state changed during capture; discard this take")
    return bytes
  }
  const same = (a, b) =>
    a.length === b.length && a.every((byte, i) => byte === b[i])
  let last = await take(false)
  for (let attempt = 1; attempt < 9; attempt++) {
    await page.waitForTimeout(500)
    const next = await take(false)
    if (same(last, next) && same(next, await take(true))) return path
    last = next
  }
  throw new Error("Screenshot did not settle; discard this take")
}
