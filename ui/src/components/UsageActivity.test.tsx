import { expect, it } from "vitest"

import { labelledWindows, tooltipShift } from "./UsageActivity"

function days(count: number) {
  return Array.from({ length: count }, (_, index) => ({
    ends_at: `window-${index + 1}`,
    active_people: 1,
    cost_usd: 1,
    runs_without_cost: 0,
  }))
}

it("labels every window in a week", () => {
  expect(labelledWindows(days(7))).toEqual(days(7).map((day) => day.ends_at))
})

it("thins a month's labels evenly back from the latest window", () => {
  expect(labelledWindows(days(30))).toEqual(
    [5, 10, 15, 20, 25, 30].map((n) => `window-${n}`)
  )
})

it("opens edge tooltips toward the middle so the card doesn't clip them", () => {
  expect([0, 1, 2, 3, 4, 5, 6].map((index) => tooltipShift(index, 7))).toEqual([
    "translateX(0)",
    "translateX(0)",
    "translateX(-50%)",
    "translateX(-50%)",
    "translateX(-50%)",
    "translateX(-100%)",
    "translateX(-100%)",
  ])
  expect(tooltipShift(0, 1)).toBe("translateX(-50%)")
})
