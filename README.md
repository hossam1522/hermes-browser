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

- `snapshot` → `{ref, role, name, href, disabled, checked, value, x, y}` per element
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
(default `~/.cache/hermes-browser/<port>/`) holds `snapshot.json` and `active.json`.

## Commands

| Command | What it does |
|---|---|
| `navigate <url>` | Navigate active tab (creates one if none), waits, snapshots |
| `snapshot` | Dump elements as refs; focused on `main`/`article`/`#content` when present, max 300 |
| `find <text>` | Filter last snapshot by name/role |
| `click <ref> [--wait-text S] [--wait-selector CSS] [--timeout N]` | Optional pre-wait, then trusted-input click (scrolls + re-measures), re-snapshots |
| `type <ref> <text> [--clear] [--wait-text S] [--wait-selector CSS]` | Optional pre-wait, then click + `Input.insertText`, re-snapshots |
| `select <ref> <text> [--wait-text S] [--wait-selector CSS]` | Optional pre-wait, then combobox click, type, Enter, re-snapshots |
| `wait <selector\|text\|load\|url> [value] [--timeout N] [--any]` | Poll every 0.25s until condition holds (exits 1 on timeout), auto-snapshots |
| `tabs` | List open tabs (`index`, `id`, `title`, `url`, `active`) |
| `tab <index\|targetId>` | Switch active tab, persist in `active.json`, re-snapshot |
| `newtab [url]` | Open a new tab (`PUT` with `GET` fallback), switch to it, snapshot |
| `closetab [index\|id]` | Close target (or active) tab, fall back cleanly, print remaining tabs |
| `text [--chars N]` | Readable page text (default 6000 chars) |
| `js <expr>` | Escape hatch: `Runtime.evaluate`, returnByValue |
| `screenshot [--out PATH]` | PNG of the viewport |

Refs are per snapshot generation: after any navigation, re-run `snapshot` (actions
auto-snapshot and report the new title/URL).

## Tabs & waiting

- **Active tab state:** `active.json` in `HB_STATE` stores `{targetId, index}` for the
  last driven tab. Subsequent commands (`snapshot`, `navigate`, `click`, `wait`, etc.)
  target that tab by `targetId` first, then `index`, falling back to the first open
  page if it closed externally.
- **Waiting on SPAs:** Use `wait selector <css>` (visible by default; `--any` accepts
  hidden elements), `wait text <substr>`, `wait url <substr>`, or `wait load` to block
  until dynamic UI updates settle. Pass `--wait-text` or `--wait-selector` directly to
  `click`/`type`/`select` to poll before acting and avoid clicking stale rerenders.

## Hermes Agent skill

`skill/` contains a ready-to-install Hermes skill (`SKILL.md` shows the container layout
used in production — `/opt/data/browser/hb.py`, CDP `9224` — adjust paths to your deployment).
With the skill loaded, the agent drives pages by ref instead of writing per-page code —
which is what lets a cheap fast model (e.g. `gpt-6-luna` on OpenCode Go) handle browser
work that previously needed a frontier model.

## Security notes

- CDP on `127.0.0.1` only. The debugging port is unauthenticated local control of the
  browser — never expose it beyond loopback.
- Never type passwords with `type`: use a credential vault (`browser_vault` in Hermes)
  so secrets never enter the conversation. Sessions persist in the Chromium profile.
- `js` is arbitrary code execution in the page — that's the point, and the risk.

## License

MIT
