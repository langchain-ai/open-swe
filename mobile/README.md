# Robin for iOS

An Expo (React Native) client for Robin: your threads in the dashboard's sidebar, their transcripts, and the changes they made.

## Run it

Requirements: Xcode 26 or later with an iOS simulator, CocoaPods, and the workspace's Node and pnpm.
From the `open-swe` directory:

```bash
pnpm install
```

```bash
cd mobile && pnpm ios
```

`pnpm ios` runs `expo run:ios`, which generates the native project into `ios/` (ignored by git), installs pods, builds a development build, launches it in a simulator, and starts Metro.
Pass `--device` to pick a simulator or a connected iPhone.
After the first build, `pnpm start` is enough for JavaScript-only changes.

The app needs a development build rather than Expo Go, because it includes its own native module (`modules/open-swe-auth`), Nitro modules (fetch, text decoding and markdown) and SwiftUI controls from `@expo/ui`.
Only iOS is supported.

To run on an iPhone without Xcode attached, install the development client from EAS: `pnpm dev-client` builds it on this machine and uploads it for an install link (register the device first with `pnpm devices`).
Then `pnpm dev` starts the dev server it loads JavaScript from; rebuild the client only when native code or app config changes.

`pnpm internal` builds an internal (ad hoc) `.ipa` for `preview` on this machine (`pnpm dev-client` uses `development`).
Only the finished `.ipa` is uploaded to EAS, which hosts its install page and QR code.
Both profiles refresh the managed provisioning profile before building.
EAS includes eligible iPhones and iPads enrolled with Expo, including devices not yet registered with Apple, and registers their UDIDs with Apple as needed.
Run `pnpm devices` to enroll a new device or choose **Developer Portal** to import an Apple-registered device that Expo doesn't know about.
An ad hoc build cannot install on a device that hasn't been enrolled or is still being processed by Apple.

### Build in GitHub Actions

**Robin: build internal iOS app** runs `preview` after mobile build inputs change on `main`.
Run it manually on `main` to pick `preview` or `development`, for example after enrolling a tester.
The upload step logs the EAS install link.

Before the first run:

- The workflow reads `EXPO_TOKEN` from the `robin-mobile` item in the Internal Infrastructure 1Password vault (`deployments/secrets/internal/robin-mobile/EXPO_TOKEN.enc.yaml`).
  Rotate it with `./langdev secrets set internal robin-mobile EXPO_TOKEN`, using an Expo robot token with the Developer role (Release Manager if credentials protection is on).
- Set up the Apple distribution certificate and a team App Store Connect API key with provisioning access on the Robin Expo project using `pnpm exec eas credentials --platform ios`.
  Store the API key for submissions so EAS CLI can also use it for the profile refresh.
  This workflow does not submit to the App Store.
- In the Expo project settings, disable **Unauthenticated access to internal builds** to require Expo sign-in for download links.
- The default runner is `blacksmith-6vcpu-macos-26`.
  If Blacksmith macOS is not enabled for this repository, set the GitHub Actions variable `ROBIN_MOBILE_MACOS_RUNNER` to `macos-latest`, used by the Robin desktop release workflow.

Installed preview and production builds take JavaScript-only changes over the air: `pnpm ota` publishes the current JavaScript to the `preview` channel (`PROFILE=production` for production, `MESSAGE=...` to describe it, otherwise the last commit's subject).
Builds download an update when they launch and run it from the next launch.

Installed preview and production builds take JavaScript-only changes over the air: `pnpm ota` publishes the current JavaScript to the `preview` channel (`PROFILE=production` for production, `MESSAGE=...` to describe it, otherwise the last commit's subject).
Builds download an update when they launch and run it from the next launch.
An update reaches only builds with the same native code (`runtimeVersion` uses the `fingerprint` policy), so after a native change, rebuild with `pnpm internal` first.

At launch you can either:

- **Continue in Browser.**
  Enter your Robin backend (for example `robin.example.com`) and sign in.
  For a backend on this machine running under `langgraph dev` (`http://127.0.0.1:2024`), the app signs in through `dev-login` as the `gh` CLI's user, the same way the local web dashboard does, so no LangSmith login is needed.
- **Explore a Demo Workspace.**
  This uses in-memory sample agents and needs no backend.

## What it does

| Screen    | What it shows                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| --------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Sidebar   | The dashboard's sidebar in a drawer that slides over a thread from the left (or opens from its toolbar): Robin's name, Pinned, then recent threads by day (the dashboard's recency sections) or by repository, each section folding under its header, rows marked running, failed or unread, with a long-press menu; sections fold with an animation and a haptic tick. Liquid Glass buttons float at the bottom: settings (a glass panel with your avatar, name and spend against your tightest gateway cap, as the dashboard's sidebar meter shows it, how threads are organized, and sign out), search, and a new thread. Picking a thread replaces the one shown |
| New agent | The page the app opens on: the thread screen with the id `new`, as on the dashboard: the composer, with the repository (or none, picked in a bottom sheet with a search field), visibility and model (Auto, or a model when the workspace allows picking one) under its field, as grey pills with a chevron (`ComposerPill`), the same as the follow-up model menu. Sending gives the same screen the new thread's id with `router.setParams`, so it stays mounted and shows the prompt at once                                                                                                                                                                      |
| Agent     | The live transcript: your messages, grouped tool activity, the to-do card, agent replies, a Changes card and a follow-up composer that shrinks to one line while you read back through the transcript, with the model menu, grouped by provider under each provider's mark (queued behind the run while the agent works, when the send button with an empty field stops the run, handing your queued follow-ups back to the field; a model changed there switches the thread to it, as on the dashboard)                                                                                                                                                             |
| Changes   | The pull request header, Fix up and Review (approve, request changes or comment), check status, the description, and the diff read as the review walkthrough's narrated steps (each with only its part of every file) or file by file, with unmodified lines that open and close; Discussion, a swipe or segment away, has a comment box, the open inline conversations and the timeline of comments, reviews and pushes, as on the dashboard                                                                                                                                                                                                                        |

Archiving an agent resolves its thread.

## How it talks to the backend

The app calls the dashboard API at `<backend>/dashboard/api` and needs no backend changes:

- **Sign-in** uses the desktop PKCE handoff that the CLI and desktop app use.
  The app opens `/auth/login?desktop=1&desktop_handoff=<challenge>&desktop_port=<port>` in an authentication session and listens on `127.0.0.1:<port>` for the `/callback?code=…` redirect.
  It then exchanges the code and verifier at `/auth/desktop/exchange` for a session.
  The loopback listener lives in `modules/open-swe-auth`, as does the `dev-login` request, which has to read the session cookie from a redirect that `fetch` would follow.
- **Sessions** are stored in the Keychain (this device only, through `expo-secure-store`) and sent as the `osw_session` cookie with the backend's own `Origin`, like the CLI.
- **Transcripts** stream through the LangGraph SDK's `useStream` (`@langchain/react`), as on the dashboard: it reads the thread from the Agent Server thread API that `<backend>/dashboard/api` serves, joins the running run and streams every later one, reconnecting when the stream drops.
  Its requests go through `react-native-nitro-fetch`, which hands the SDK a streaming body for its own server-sent event decoder; `react-native-nitro-text-decoder` is the global `TextDecoder` that decoder uses.
  Human messages follow the dashboard's rules: sender context (`<dynamic-context>`), silent and other internal system senders, the agent's own forwarded replies and conversation summaries are hidden; `<input-message>` envelopes are unwrapped, task events show their text, and automation prompts and background reports show as system notes.
- **Reads:** `/me`, `/analytics/gateway-spend`, `/me/preferences`, `/options`, `/profile`, `/repos`, `/threads/page` with the web sidebar's default filters (refreshed every 20 seconds while the app is open), `/threads/pinned`, `/threads/{id}`, `/threads/{id}/branch-diff`, `/threads/{id}/pull-request-status`, `/reviews/{owner}/{repo}/{number}` (the walkthrough) and its `/conversation`, and the stored images messages link to (`/threads/{id}/attachments/{id}`, `/threads/{id}/blobs/{digest}`), fetched with the session and shown as data URLs.
- **Writes:** `POST /threads/{id}/cancel` (stop), `PATCH /threads/{id}` (rename), `POST|DELETE /threads/{id}/pin`, `POST /threads/{id}/resolve` (archive), `POST /reviews/{owner}/{repo}/{number}/conversation/comments` (comment on the pull request), `POST /reviews/{owner}/{repo}/{number}/submit-review` (approve, request changes or comment), `POST /repos/{owner}/{repo}/pulls/{number}/thread` with `intent: fix-up`, and `POST /threads/{id}/commands` with `run.start`, which starts new agents: the first `run.start` on a new, client-minted thread id creates the thread, as in the dashboard.
  Follow-ups are runs `useStream` submits; one sent while the agent works waits in the server's queue for the run to end.

API keys can't be used here: they are machine credentials, and the person-scoped endpoints require a session.

## Layout

```text
src/
  app/          Expo Router screens: `(drawer)` holds the sidebar and the thread stack (a thread, or a new one as `thread/new`, which `/` opens); repository picker, changes, details and sign-in sit above it
  core/         API client, models, transcript and diff parsing, sign-in, Keychain, demo data
  design/       theme tokens, shared components, markdown rendering
  features/     the sidebar, transcript items, composers, thread actions and the live thread follower
  navigation/   route helpers
  state/        AppModel (auth), AgentStore (data), sidebar preferences
modules/
  open-swe-auth/  native module for the sign-in loopback listener and dev-login
plugins/
  withCatalogImages.js  copies `assets/catalog` (provider marks, as template SVG image sets) into the app's asset catalog, for native menus that load images by name
```

Navigation chrome is native: Expo Router's native stack with toolbar buttons and menus, context menus and form sheets, under Expo Router's drawer for the sidebar.
Pickers, toggles and menus inside screens are SwiftUI controls from `@expo/ui`.
The follow-up composer floats over the transcript in Liquid Glass (`expo-glass-effect`), over a frosted fade (`expo-blur` masked to a gradient) the transcript blurs into; starting a new thread from a thread is in its `•••` menu, and agent replies render through `react-native-nitro-markdown`.

Colors come from the dashboard's design system: `src/design/theme.ts` holds the Macaw semantic tokens (`@langchain/macaw-tokens`) the web and desktop app use, with their light and dark values.
The app follows the system appearance, as the dashboard does.

Run the type check from `mobile/`, and the workspace's lint and format checks from the `open-swe` root:

```bash
pnpm typecheck
```

```bash
pnpm run lint && pnpm run format:check
```
