# hermes-browser

Deterministic browser driving for AI agents over CDP — the Claude-in-Chrome pattern
without an extension: the model never writes JavaScript against the page. It receives a
compact snapshot of interactive elements with stable refs (`e1`, `e2`, …), picks one,
and a small Python CLI does the trusted clicking/typing for it.

Built for Hermes Agent's persistent headless Chromium, but works with any Chromium-family
browser exposing a DevTools Protocol endpoint on loopback.

## Why

"Free-form" browser tools make the model write code per turn (`browser_exec`-style):
powerful, but a weak model spins on selectors, off-screen coordinates and re-waits.
`hb` removes the model from the DOM loop:

- `snapshot` → `{ref, role, name, id, name_attr, href, placeholder, label, disabled, checked, selected, readonly, value, x, y}` per element
- `click e12` → scrolls into view, re-measures, dispatches real CDP mouse events, re-snapshots
- each command is one process call (~0.2–1.5 s), JSON out

Measured on the same hard navigation task (Wikipedia → find "Mosaic" → click):
free-form harness ~14–77 s depending on model; `hb` click itself is ~1.6 s.

## Quick start

1. Launch a persistent Chromium with CDP on loopback (profile survives restarts):

```bash
chromium --headless=new --no-sandbox --disable-dev-shm-usage --disable-gpu \
  --remote-debugging-port=9224 --remote-debugging-address=127.0.0.1 \
  --user-data-dir=$HOME/.hermes/browser-profile \
  --window-size=1440,900 about:blank
```

2. Install the only dependency and try it:

```bash
pip install websockets
python3 hb.py navigate https://example.com
python3 hb.py snapshot
python3 hb.py find Learn
python3 hb.py click e1
```

Environment: `HB_CDP` (default `http://127.0.0.1:9224`), `HB_STATE`
(default `~/.cache/hermes-browser/<port>/`) holds `snapshot.json`, `active.json`,
`frame.json`, and `config.json`.

## Commands

| Command | What it does |
|---|---|
| `navigate <url>` | Navigate active tab (creates one if none), clears frame state, waits, snapshots |
| `snapshot [--full]` | Dump elements as refs (focused on `main`/`article`/`#content` by default; `--full` scans full `body`, max 300) |
| `find <text>` | Filter last snapshot by name/role |
| `click <ref> [--wait-text S] [--wait-selector CSS] [--timeout N]` | Optional pre-wait, then trusted-input click (scrolls + re-measures), re-snapshots |
| `type <ref> <text> [--clear] [--wait-text S] [--wait-selector CSS]` | Optional pre-wait, then click + `Input.insertText`, re-snapshots |
| `fill <ref> <text> [--wait-text S] [--wait-selector CSS]` | Focus + native value setter + `input`/`change` events (React-controlled inputs), re-snapshots |
| `check <ref>` / `uncheck <ref>` | Trusted click only if current `.checked` differs from target; verifies state after |
| `options <ref>` | List native `<select>` options `[{value, text, selected}]` |
| `choose <ref> <value\|text\|index>` | Set native `<select>` by exact value, else visible text, else 0-based index; fires `input`/`change`; verifies |
| `select <ref> <text> [--wait-text S] [--wait-selector CSS]` | Combobox click, type, Enter, re-snapshots |
| `press <ref> <Key> [--mod ctrl\|alt\|shift\|meta]` | Focus `<ref>` and dispatch `keyDown`/`keyUp` (`Enter`, `Escape`, `Tab`, `Arrow*`, etc.) |
| `presskey <Key> [--mod ctrl\|alt\|shift\|meta]` | Dispatch `keyDown`/`keyUp` on active page/frame |
| `hover <ref> [--screenshot [PATH]]` | Scroll into view, move mouse to center (`mouseMoved`), settle, re-snapshot (optional PNG) |
| `scroll <ref> \| <dx> <dy> \| top \| bottom` | Scroll element into view or scroll window; reports `scrollY` and `in_view_refs` |
| `drag <refA> <refB>` | `mousePressed` at A, stepped `mouseMoved` to B, `mouseReleased` (best-effort HTML5 DnD) |
| `frames` | List frames from `Page.getFrameTree` (`index`, `id`, `parentId`, `name`, `url`, `active`) |
| `frame <name\|url-substr\|index\|top>` | Switch active frame context for snapshot/actions (`frame.json`); `top` resets |
| `dialog <accept\|dismiss> [promptText]` | Respond to an open JS dialog via `Page.handleJavaScriptDialog` |
| `config [dialog <accept\|dismiss\|ignore>]` | View/persist auto-dialog policy (`ignore` default) in `config.json` |
| `upload <ref> <filepath>...` | Set files on `<input type="file">` via `DOM.setFileInputFiles`, verify `files.length` |
| `text [--chars N] [--selector CSS]` | Readable page text (default 6000 chars), or `innerText` of a single CSS selector |
| `js <expr>` | Escape hatch: `Runtime.evaluate`, returnByValue (in active frame if set) |
| `jsfile <path>` | Read JS from file, evaluate, print JSON (avoids shell quoting issues) |
| `cookies [--show-values]` | List cookies for current URL (`value_length` shown, values redacted unless `--show-values`) |
| `cookie-set <name> <value> [--domain D] [--path P] [--secure] [--http-only] [--expires TS]` | Set cookie via `Network.setCookie` without printing raw value |
| `reload [--hard]` | `Page.reload` (`ignoreCache` with `--hard`), clears frame state, waits, snapshots |
| `back` / `forward` | Navigate history via `Page.navigateToHistoryEntry` (JS `history` fallback) |
| `viewport <w> <h> [--scale S] [--mobile]` / `viewport clear` | Override or clear `Emulation.setDeviceMetricsOverride` |
| `wait <selector\|text\|load\|url\|netidle> [value] [--timeout N] [--any] [--quiet-ms MS]` | Poll until condition holds (exits 1 on timeout), auto-snapshots |
| `tabs` | List open tabs (`index`, `id`, `title`, `url`, `active`) |
| `tab <index\|targetId>` | Switch active tab, persist in `active.json`, re-snapshot |
| `newtab [url]` | Open a new tab (`PUT` with `GET` fallback), switch to it, snapshot |
| `closetab [index\|id]` | Close target (or active) tab, fall back cleanly, print remaining tabs |
| `screenshot [--out PATH]` | PNG of the viewport |

Refs are per snapshot generation: after any navigation or frame switch, re-run `snapshot`
(actions auto-snapshot and report the new title/URL).

## Tabs, frames, dialogs & waiting

- **Active tab state:** `active.json` in `HB_STATE` stores `{targetId, index}` for the
  last driven tab. Subsequent commands target that tab by `targetId` first, then `index`,
  falling back to the first open page if it closed externally.
- **Active frame state:** `frame.json` stores `{targetId, frameId, url, name}`. Actions
  and `snapshot` target that frame's execution context (`contextId` for same-origin
  frames, or flattened `Target.setAutoAttach` session for OOPIFs) and add the frame's
  viewport offset via `DOM.getFrameOwner` + `DOM.getBoxModel` before mouse dispatch.
  Navigations, reloads, and tab switches clear `frame.json`.
- **JS dialogs:** Default `dialog` policy in `config.json` is `ignore`. If a dialog
  opens during `click`/`navigate`/`press` under `accept` or `dismiss`, `hb` handles it
  immediately and prints `"dialogs": [...]` in the JSON output. Under `ignore`, `hb`
  detects `Page.javascriptDialogOpening` and exits immediately with code `2` and
  `"dialog_pending": true` rather than hanging on `Runtime.evaluate`.
- **Waiting on SPAs:** Use `wait selector <css>` (visible by default; `--any` accepts
  hidden elements), `wait text <substr>`, `wait url <substr>`, `wait load`, or
  `wait netidle` (tracks `Network.requestWillBeSent` vs `loadingFinished`/`loadingFailed`
  within the active `hb` session alongside `document.readyState`, waiting `--quiet-ms`
  default `500` ms with zero inflight requests). Pass `--wait-text` or `--wait-selector`
  directly to `click`/`type`/`fill`/`check`/`uncheck`/`select`.

## Known limits

- **Frames:** Same-origin iframes (and `about:srcdoc`) work reliably via
  `Runtime.executionContextCreated` `contextId`. Cross-origin OOPIFs use flattened
  `Target.setAutoAttach` best-effort, which requires Chromium to emit auto-attach
  sessions for the child frame target; deeply nested cross-origin mouse coordinates
  rely on `DOM.getFrameOwner` + `DOM.getBoxModel` on the top page.
- **`wait netidle`:** Only observes network requests initiated *while* the `wait netidle`
  CDP WebSocket session is connected (`requestWillBeSent`/`loadingFinished`/`loadingFailed`).
  Requests started before `hb wait netidle` ran are not counted, and pages with continuous
  background polling/SSE/WebSockets may never reach 0 inflight requests before timeout.
- **HTML5 Drag & Drop:** `drag <refA> <refB>` dispatches real mouse press/move/release
  events, which drives pointer-based drags cleanly, though some native HTML5 `draggable`
  implementations only react to Chromium's internal drag-and-drop synthesis.
- **Dialogs under `ignore`:** If a command with `dialog=ignore` exits with code `2`
  (`dialog_pending: true`) and closes its WebSocket, a subsequent `hb dialog accept`
  in a fresh WebSocket may or may not see the already-paused modal depending on Chromium's
  per-client dialog queue; for predictable non-blocking automation, set
  `hb config dialog accept` or `dismiss` *before* clicking the trigger.

## Hermes Agent skill

`skill/` contains a ready-to-install Hermes skill (`SKILL.md` shows the container layout
used in production — `/opt/data/browser/hb.py`, CDP `9224` — adjust paths to your deployment).
With the skill loaded, the agent drives pages by ref instead of writing per-page code —
which is what lets a cheap fast model (e.g. `gpt-6-luna` on OpenCode Go) handle browser
work that previously needed a frontier model.

## Security notes

- CDP on `127.0.0.1` only. The debugging port is unauthenticated local control of the
  browser — never expose it beyond loopback.
- Never type passwords with `type` or `fill`: use a credential vault (`browser_vault` in
  Hermes) so secrets never enter the conversation. Sessions persist in the Chromium profile.
- `cookies` redacts values by default (only showing `value_length`); pass `--show-values`
  only when explicitly needed.
- `js` / `jsfile` is arbitrary code execution in the page — that's the point, and the risk.

## License

MIT
