import { afterEach, describe, expect, test } from "bun:test"
import { mkdtemp, readFile, realpath, rm } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"

const MAIN = join(import.meta.dir, "../src/main.ts")
/** A fake `open`/`xdg-open` that answers the login callback with a sign-in code. */
const BROWSER = join(import.meta.dir, "testdata/browser")

const homes: string[] = []

afterEach(async () => {
  await Promise.all(
    homes.splice(0).map((home) => rm(home, { recursive: true, force: true }))
  )
})

describe("robin acp login", () => {
  // An ACP client signs in by running the agent's command with the terminal login
  // method's arguments appended, so it runs `robin acp login`.
  test("signs in like `robin login` instead of serving the protocol", async () => {
    const exchanged: unknown[] = []
    const backend = Bun.serve({
      hostname: "127.0.0.1",
      port: 0,
      async fetch(request) {
        if (new URL(request.url).pathname !== "/dashboard/api/auth/desktop/exchange")
          return new Response(null, { status: 404 })
        exchanged.push(await request.json())
        return Response.json({ session: "robin-session" })
      },
    })
    const home = await realpath(await mkdtemp(join(tmpdir(), "robin-acp-")))
    homes.push(home)
    try {
      const child = Bun.spawn([process.execPath, MAIN, "acp", "login"], {
        cwd: home,
        env: {
          PATH: `${BROWSER}:${process.env["PATH"] ?? ""}`,
          HOME: home,
          OPEN_SWE_BACKEND_URL: `http://127.0.0.1:${backend.port}`,
        },
        // A client's terminal keeps stdin open; the relay would wait on it forever.
        stdin: "pipe",
        stdout: "pipe",
        stderr: "pipe",
      })
      const [stdout, stderr, exitCode] = await Promise.all([
        new Response(child.stdout).text(),
        new Response(child.stderr).text(),
        child.exited,
      ])

      expect({ exitCode, stderr }).toEqual({ exitCode: 0, stderr: "" })
      expect(stdout).toContain(`Signed in to http://127.0.0.1:${backend.port}.`)
      expect(exchanged).toEqual([
        { code: "test-code", verifier: expect.any(String) },
      ])
      expect(
        await readFile(join(home, ".open-swe/config.json"), "utf8")
      ).toContain("robin-session")
    } finally {
      await backend.stop(true)
    }
  })

  test("refuses other arguments", async () => {
    const home = await realpath(await mkdtemp(join(tmpdir(), "robin-acp-")))
    homes.push(home)
    const child = Bun.spawn([process.execPath, MAIN, "acp", "logout"], {
      cwd: home,
      env: { PATH: process.env["PATH"] ?? "", HOME: home },
      stdin: "pipe",
      stdout: "pipe",
      stderr: "pipe",
    })
    const [stderr, exitCode] = await Promise.all([
      new Response(child.stderr).text(),
      child.exited,
    ])

    expect(exitCode).toBe(2)
    expect(stderr).toContain("usage: robin acp [login]")
  })
})
