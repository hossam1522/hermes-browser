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
| `navigate <url> [--settle]` | Navigate active tab (creates one if none), clears frame state, waits (`--settle` adds 2s quiet netidle), snapshots |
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
| `screenshot [--out PATH] [--full]` | PNG of the viewport (`--full` captures full scrollable page via `captureBeyondViewport`) |
| `pdf [--out PATH] [--landscape] [--no-background] [--format Letter\|A4\|Legal] [--scale N] [--margin-top-mm N ...]` | Export active page to PDF via `Page.printToPDF` (`STATE/pdf-<ts>.pdf` default) |
| `emulate <desktop\|mobile\|tablet\|clear\|status>` / `emulate ua\|geo\|tz\|lang ...` | Apply/inspect per-session device/UA/geolocation/timezone/locale overrides |
| `net <start\|stop\|list\|clear\|bodies\|body>` | Background network capture (`STATE/net-<port>.jsonl`, cap 500, headers/cookies redacted; `body` requires `net bodies on`) |
| `console [start\|stop\|list\|clear] [--limit N] [--clear]` | Background console & exception capture (`STATE/console.jsonl`, cap 500) |
| `record <start\|stop\|list\|replay> [name] [--dry-run]` | Record CLI commands + timing into `STATE/records/<name>.jsonl` and replay them |
| `trace <start\|stop> [--categories ...] [--out PATH]` | Capture Chromium performance trace (`Tracing.start`/`end`) to `STATE/trace-<ts>.json` |
| `links [--same-host]` | Deduplicated `[{text, href}]` from last snapshot DOM (`--same-host` filters to current host) |
| `images` | `[{alt, src, w, h}]` from last snapshot DOM |
| `meta` | Page metadata (`title`, `description`, `canonical`, `lang`, `og`) from last snapshot |
| `attr <ref> <attr>` | Live DOM `getAttribute` lookup for a snapshot ref |
| `download dir <path\|clear\|status>` | Configure/clear/inspect download directory (`Browser.setDownloadBehavior` on browser WS, persisted in `config.json`) |
| `download <ref> [--timeout N]` | Click `<ref>` and wait up to `N`s (default `10`) for a new completed file in download dir (`{file, bytes}`) |
| `downloads [--dir P] [--limit N]` | List files (`name`, `size`, `mtime`) in download dir (1 level only, default `STATE/downloads`) |
| `storage` | Current origin summary: `{local:{keys,count}, session:{keys,count}, cookies}` (keys + lengths only) |
| `storage get <local\|session> <key> [--show]` | Inspect key length (redacted by default; `--show` prints full value) |
| `storage set/del/clear` | Mutate `localStorage` / `sessionStorage` (`set <area> <k> <v>`, `del <area> <k>`, `clear <local\|session\|all>`) |
| `storage export [--out PATH] [--show-values]` / `import <path> [--show]` | Export/import origin `local`+`session` JSON (redacted by default on export; `--show-values` includes values) |
| `storage idb list` / `storage idb <db>` | Best-effort IndexedDB enumeration & object-store counts (`indexedDB.databases()`) |
| `tap <ref>` / `touchmove <refA> <refB>` / `swipe <ref> <dir> [px]` | Trusted touch events (`Input.dispatchTouchEvent`) with scroll+remeasure |
| `touchscreen <on\|off\|status>` | Toggle `Emulation.setTouchEmulationEnabled` (held via collector) |
| `printmedia <screen\|print\|clear\|status>` | Emulate CSS media (`Emulation.setEmulatedMedia`), reflected in `emulate status` and `pdf`/`screenshot` |
| `throttle <none\|slow4g\|cpu4x\|clear\|status>` | CPU/network throttling presets (`Emulation.setCPUThrottlingRate`, `Network.emulateNetworkConditions`); off by default, cleared on `closetab` |
| `ax [--root <ref>]` / `axfind <text>` | Compact flattened Accessibility tree (`Accessibility.getFullAXTree`, cap 400, skips empty `generic`/`InlineTextBox`) and substring search |
| `cache clear` | `Network.clearBrowserCache` + best-effort `caches.keys()` delete for current origin |
| `perf` | `Performance.getMetrics` + `performance.getEntriesByType('navigation')[0]` summary |
| `sw` | Best-effort `navigator.serviceWorker.getRegistrations()` summary `[{scope, state, ...}]` |
| `permission <name> <grant\|deny\|prompt\|reset>` | Manage origin permissions (`Browser.setPermission`/`grantPermissions`); validates known names, soft-fails unknown |
| `batch [<file.json>\|-\|--from-record <name>] [--steps JSON] [--var K=V]... [--vars-file F] [--env] [--dry-run] [--heal] [--timeout S]` | Execute up to 50 steps in-process in ONE call with `${VAR}` parameterization, fuzzy symbolic `@refs`, `--heal` retry, `$prev` vars, and summary/page asserts; prints `{ok, steps, failed_step, [reason,] title, url}` |
| `plan <save\|list\|show\|run\|rm\|save-record> ...` | Manage reusable named plans in `STATE/plans/<name>.json` (`save <name> <file\|->`, `list`, `show <name>`, `run <name> [--var K=V] [--vars-file F] [--env] [--dry-run] [--heal]`, `rm <name>`, `save-record <name> <record>`) |
| `route "<task description>"` | Deterministic classifier recommending `hb`, `harness`, or `either` with scores, reasons, and hint |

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

- **Shared collector daemon (`net`, `console`, `trace`, `emulate`):** Because Chromium
  resets `Network`/`Runtime`/`Tracing`/`Emulation` per-client state when a WebSocket
  disconnects, `hb` uses a single detached background collector (`_collector`, listening on
  a loopback TCP port with a per-session token recorded in `collector.json`) bound to the
  active tab. `net start`, `console start`, `trace start`, and non-clear `emulate` commands
  attach to or configure that collector; `net stop`, `console stop`, `trace stop`, and
  `emulate clear` disable their feature and exit the collector once idle.
- **Session journal (`record`):** When `STATE/records/.active` holds a recording name,
  `main()` tees stdout and appends `{ts, argv, summary, ms}` to
  `STATE/records/<name>.jsonl` after each command (excluding `record` and `_collector`).
  `record replay` re-executes saved `argv` steps sequentially (or prints the plan with
  `--dry-run`).

## Batch sequences & routing (`batch` + `route`)

`hb batch` runs a multi-step sequence in **one process invocation** via in-process dispatch,
so snapshot/active-tab/frame state stays coherent across steps without spawning Python per step.
Accepts a JSON file (`hb batch flow.json`), stdin (`hb batch -`), or inline `--steps '<json>'`.
Each step can be `{"cmd": "fill", "args": ["e2", "tomsmith"]}` or shell-string form
`{"run": "wait text Welcome --timeout 10"}` (optional `"continue_on_error": true`).

Example 1 — Login flow (`login.json`):

```json
[
  {"cmd": "navigate", "args": ["https://the-internet.herokuapp.com/login"]},
  {"cmd": "fill", "args": ["e2", "tomsmith"]},
  {"cmd": "fill", "args": ["e3", "SuperSecretPassword!"]},
  {"cmd": "click", "args": ["e4"]},
  {"cmd": "wait", "args": ["text", "You logged into a secure area!", "--timeout", "10"]},
  {"cmd": "text", "args": ["--selector", "#flash"]}
]
```

Example 2 — Wikipedia hunt (`wiki.json`):

```json
[
  {"run": "navigate https://en.wikipedia.org/wiki/Web_browser"},
  {"cmd": "snapshot"},
  {"cmd": "find", "args": ["WorldWideWeb"]},
  {"cmd": "click", "args": ["e42"]}
]
```

`hb batch` validates every subcommand name and argument with `--dry-run` (max 50 steps,
overall `--timeout` default `120` s; bans `batch`, `record start/stop/replay`, `_collector`),
caps each step `summary` to ~600 chars (never echoing `fill`/`storage`/`cookies` secret values),
and counts as ONE `{cmd: "batch", steps: n}` entry when `record` is active.

#### Durable plans: `--from-record`, symbolic `@refs`, `$prev`, and step asserts

- **`batch --from-record <name>`:** Converts a stepwise `STATE/records/<name>.jsonl` recording
  into a batch plan (`--dry-run` prints the converted JSON steps without executing). Wrapper/daemon
  entries (`record`, `_collector`) are skipped. If a recording entry captured element `name`/`role`
  metadata in `summary` (all ref commands recorded by `hb` do when `snapshot.json` has the ref),
  literal `eN` refs are rewritten automatically to `@<name>` / `@<name>#<role>`; entries without
  element metadata keep their literal ref. **Fails loud** with a clear JSON error
  (`reason: "batch-entry-not-expandable"`) if the recording contains a `batch` entry, because
  `record` only logs the batch summary/step count and cannot reconstruct inner steps (use the
  original plan file instead).
- **Symbolic refs (`@<text>` and `@<text>#<rolehint>`), fuzzy resolution & `--heal`:** Inside `batch` (and `record replay`),
  any ref-position argument starting with `@` resolves per-step at execution time against the
  **latest** `snapshot.json` (visible elements first, with fallback to `label`/`placeholder`/`id`/`name_attr`).
  Optional `#<rolehint>` filters by role/tag/type (`#button`, `#link`, `#input`, `#textbox`, `#checkbox`, `#select`, etc.).
  Prefix with `@@` to escape to a literal `@` (`@@literal` → `@literal`).
  Resolution order:

  | Tier | `resolved.meta` | Match rule |
  |---|---|---|
  | 1 | `exact` | Exact case-sensitive `name` match |
  | 2 | `ci` | Case-insensitive exact `name` match |
  | 3 | `substring` | Case-insensitive substring in `name` (or `label`/`placeholder`/`id`/`name_attr`) |
  | 4 | `fuzzy` | Normalized match (lowercase; strip accents, spaces, and punctuation) |
  | 5 | `fuzzy-role-relaxed` | Role hint `#role` found nothing, but unfiltered lookup matched a unique candidate |

  Every resolved step summary records `"resolved": {"arg": "@UserName", "meta": "...", "ref": "e2", "name": "Username"}`.
  When no element matches, the step fails with `suggestions: [{name, role, score}]` (top-3 by `difflib.SequenceMatcher` ratio on normalized names) alongside `candidates`.
  Pass `batch --heal` to retry a step **once** when it fails **only** due to `@ref` resolution: if the top candidate has `score >= 0.72` and beats the second-best element by `margin >= 0.08`, `--heal` retries with that ref and records `"healed": {"from": "@Usrename", "to_ref": "e2", "score": 0.875}` in the step summary. Ambiguous ties (`margin < 0.08`), low scores (`< 0.72`), and non-ref failures (asserts, timeouts, CDP errors) never heal and fail as usual.
- **Previous-step variable substitution (`$prev.<key>` and `$<n>.<key>`):** Arguments in `batch`
  can reference fields from the previous step's summary (`$prev.url`, `$prev.title`) or a 1-based
  prior step (`$1.url`), with dotted key traversal and `$$` escape to literal `$`. Unresolved
  references fail the step loudly.
- **Step assertions — summary (`assert_text`) vs live page (`assert_page_contains`, `assert_page_not_contains`, `assert_title_contains`):** Optional fields on any `batch` step object:
  - `"assert_url_contains": "<substr>"` — verifies the step's URL (or latest batch/snapshot URL) contains `<substr>`.
  - `"assert_text": "<substr>"` — **cheap summary check**: searches only the step's `summary` (`text`, `title`, `h1`, `output`, `result`, `name`). Fast and zero extra CDP calls, so use it on `text`/`snapshot` steps whose summary already holds the target string; it will fail on steps like `wait` whose summary does not echo page body text.
  - `"assert_page_contains": "<substr>"` / `"assert_page_not_contains": "<substr>"` — **ground-truth page check**: evaluates `document.body.innerText` via live CDP `Runtime.evaluate` after the step (independent of the step summary; ideal after `navigate`, `click`, `wait`, or `snapshot`). On failure, reports `assert failed: page does not contain '...'` (needle truncated to 80 chars).
  - `"assert_title_contains": "<substr>"` — **ground-truth title check**: evaluates `document.title` via live CDP `Runtime.evaluate` after the step.
  - `"assert_ok": true|false` — verifies command success; `assert_ok: false` inverts (expects the command to fail).
  - On assertion failure, the envelope returns `ok: false`, `failed_step`, `reason: "assert failed: ..."`, exits `1`, and stops execution unless `"continue_on_error": true` is set on that step.

Example 3 — Symbolic login plan with assertions:

```json
[
  {"cmd": "navigate", "args": ["https://the-internet.herokuapp.com/login"]},
  {"cmd": "snapshot"},
  {"cmd": "fill", "args": ["@Username#input", "tomsmith"]},
  {"cmd": "fill", "args": ["@Password#input", "SuperSecretPassword!"]},
  {"cmd": "click", "args": ["@Login#button"], "assert_url_contains": "/secure"},
  {"cmd": "wait", "args": ["text", "You logged into a secure area!", "--timeout", "10"]},
  {"cmd": "text", "args": ["--selector", "#flash"], "assert_url_contains": "/secure", "assert_text": "You logged into a secure area!"}
]
```

#### Parameterized plans (`${VAR}`), `--vars-file`, and the plan library (`hb plan`)

- **Variable syntax:** Any string argument in `"args"`, `"assert_*"` fields, or `"run"` strings (substituted **before** `shlex.split`) supports `${NAME}` and `${NAME:-default}` where `NAME` matches `[A-Za-z_][A-Za-z0-9_]*`. Escape with `$${NAME}` for literal `${NAME}`. An unclosed `${` fails immediately before execution.
- **Variable sources & priority (highest to lowest):**
  1. `--var NAME=value` (repeatable)
  2. `--vars-file <json>` (or `--vars-file -` for stdin JSON; flat object `{key: scalar}`, where numbers and booleans are coerced to JSON-ish strings like `"true"`/`"false"`/`"42"`, `null` to `""`; nested objects/arrays or invalid JSON fail before execution)
  3. Process environment (`os.environ`) **only when `--env` is passed** (off by default so plans remain hermetic)
  4. Embedded defaults `${NAME:-default}`
- **Pre-flight & per-step substitution order:** Before step 1 runs, `hb` scans the entire plan for `${...}`; if any required variable has no value and no default, it prints `{"ok": false, "error": "missing vars: [A,B]", "missing": ["A", "B"]}` and exits with code `2` without executing anything. During execution, each step resolves in order: **`${VAR}` first → `$prev.<key>` / `$<n>.<key>` second → symbolic `@refs` third**.
- **Secret redaction:** Variables whose names match `PASS|SECRET|TOKEN|KEY|AUTH` (case-insensitive) are treated as secrets:
  - `batch --dry-run` (and `plan run --dry-run`) prints the substituted plan with secret values replaced by `"***"`.
  - Step summaries (`fill`, `type`, `storage`, `cookies`, `cookie-set`) never echo values, and any error messages or assertion reasons replace secret values with `"***"`.
- **Plan library (`hb plan`):** Store reusable template plans in `STATE/plans/<name>.json` (names validated against `[a-zA-Z0-9_-]{1,64}`, rejecting `..` and `/`):
  - `hb plan save <name> <file.json|->` — parses, checks `${...}` syntax and dry step validity, and saves the template to `STATE/plans/<name>.json`.
  - `hb plan list` — lists saved plans as `[{name, steps, bytes, mtime}]`.
  - `hb plan show <name>` — prints the stored template plan as-is (**warning:** saved plans are templates, not secret vaults — never store real passwords or tokens inside plan files; pass secrets via `--var` or an external `--vars-file` at runtime).
  - `hb plan run <name> [--var K=V ...] [--vars-file F] [--env] [--dry-run] [--heal] [--timeout S]` — runs `batch` over the saved plan.
  - `hb plan rm <name>` — deletes a saved plan.
  - `hb plan save-record <name> <record>` — converts a stepwise `STATE/records/<name>.jsonl` recording to a reusable plan (using the same `@name#role` rewrite rules as `batch --from-record`, failing loud on `batch` entries) and saves it. (**Note:** recordings capture literal CLI args; treat recordings made with real secrets as sensitive files and parameterize `${VAR}` placeholders instead.)

Example 4 — Parameterized login template (`login-template.json`, using a test site):

```json
[
  {"cmd": "navigate", "args": ["${URL:-https://the-internet.herokuapp.com/login}"]},
  {"cmd": "snapshot"},
  {"cmd": "fill", "args": ["@Username#input", "${USER:-tomsmith}"]},
  {"cmd": "fill", "args": ["@Password#input", "${PASS}"]},
  {"cmd": "click", "args": ["@Login#button"], "assert_url_contains": "${EXPECTED_PATH:-/secure}"},
  {"cmd": "wait", "args": ["text", "You logged into a secure area!", "--timeout", "10"]},
  {"cmd": "text", "args": ["--selector", "#flash"], "assert_text": "You logged into a secure area!"}
]
```

```bash
python3 hb.py plan save login-tpl login-template.json
python3 hb.py plan run login-tpl --var PASS="$TEST_PASS" --dry-run
python3 hb.py plan run login-tpl --var USER=tomsmith --var PASS="$TEST_PASS"
```

#### Control flow inside `batch` (`if` / `foreach` / `while`)

`hb batch` also supports guarded branching and bounded loops inside the same `steps` array so multi-page flows run in one call without per-step model turns:

- **Conditional (`if`):** `{"if": EXPR, "then": [steps...], "else": [steps...]}` (`else` optional).
  - Supported `EXPR` strings (validated before execution; unknown expressions fail with exit `2`):
    `url_contains:<s>`, `url_is:<s>`, `title_contains:<s>`, `page_contains:<s>`, `page_not_contains:<s>`, `var_set:<NAME>`, `var_is:<NAME>=<val>`, `prev_ok` (previous top-level step `ok`).
  - Live page/URL/title checks evaluate via CDP (`Runtime.evaluate`). Envelope logs `{n, cmd: "if", ok, branch: "then"|"else", evaluated}` and flattens executed sub-steps inline with `"depth": 1`. A failing nested step fails the `if` step (respecting nested `continue_on_error`).
- **Loop over collection (`foreach`):** `{"foreach": COLLECTION, "as": "item", "do": [steps...], "max": 20}` (optional `"filter"` / `"all": true` for `links`).
  - Collection forms:
    - `"links"` — deduplicated `a[href]` URLs from the latest `main`/`article` snapshot (`same_host` by default unless `"all": true`; optional `"filter": "<substring>"`).
    - `"refs:<substring>"` — snapshot elements whose `name` contains `<substring>` (**snapshot is read/captured once before the loop and refs are frozen**, so in-loop navigations/clicks do not mutate the iteration list).
    - `"list:<json-array-literal>"` — e.g. `list:["https://a","https://b"]`.
    - `"${ITEMS}"` — plan variable parsed as JSON array if it starts with `[` and parses as a list, otherwise split by `,`.
  - Inside `do`, `${item}`, `${item.href}`, `${item.text}`, `${item.ref}`, and `${index}` (0-based) are available (`iteration` in the envelope is 1-based). Stops on first failing iteration unless `"continue_on_error": true` is set on `foreach`.
- **Bounded loop (`while`):** `{"while": EXPR, "do": [steps...], "max": 5}` (same `EXPR` forms as `if`).
  - Re-evaluates `EXPR` before each round; the body must change page/var state to terminate early. If `max` iterations finish without `EXPR` turning false, the step completes with `ok: true` and `"capped": true`.
- **Dry-run tree:** `hb batch --dry-run` prints the expanded control tree with `"dynamic": true` on control nodes (without unrolling `foreach` collections, which are resolved at runtime) and catches validation errors (`unknown expr`, `depth > 3`, `max > cap`, nested banned commands) with exit `2` before execution.

Example 5 — Visit matching History links and collect titles (`history-links.json`):

```json
[
  {"cmd": "navigate", "args": ["https://en.wikipedia.org/wiki/Web_browser"]},
  {
    "foreach": "links",
    "filter": "History",
    "max": 5,
    "as": "link",
    "do": [
      {"cmd": "navigate", "args": ["${link.href}"]},
      {"cmd": "js", "args": ["document.title"]}
    ]
  }
]
```

**Control-flow guards:**

| Guard | Default | Hard cap / Limit | On violation |
|---|---|---|---|
| `foreach` iterations (`max`) | `20` | `50` | Exit `2` before execution |
| `while` iterations (`max`) | `5` | `20` (reaches cap → `ok: true, capped: true`) | Exit `2` before execution |
| Nesting depth (`if`/`foreach`/`while`) | `0` (top-level) | `3` nested levels (`depth: 1..3`) | Exit `2` before execution |
| Total executed sub-steps | — | `500` sub-steps per `batch` run | Aborts loop (`ok: false`, exit `1`) |
| Global wall-clock budget (`--timeout`) | `120` s | User-configured `--timeout` | Aborts batch (`ok: false`, exit `1`) |
| Banned commands nested (`batch`, `plan`, `replay`, `record start/stop/replay`, `_collector`) | — | Disallowed at any depth | Exit `2` when nested (before execution) |

`hb route "<task>"` gives a deterministic heuristic recommendation (`hb`, `harness`, or `either`):

| Scenario / Model | Recommended | Why |
|---|---|---|
| Cheap/fast model, form fills, login, checkboxes/dropdowns, uploads, click-by-text, goto+wait, repeatable/recordable flows | `hb` (`hb batch`) | Emit a JSON plan once; no JS/DOM coding loop |
| Strong coding model, one-shot structured DOM scraping (`querySelector`, `evaluate`, table rows, custom JS/XPath) | `harness` (`browser_exec`) | 1–2 direct JS evaluation calls extract full datasets |
| Simple page inspection ("mira la página") | `either` | `hb snapshot`/`text` or `browser_exec` both work |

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
- **Emulation & geolocation permissions:** `emulate` overrides are per-session (never
  saved to `config.json`, not re-applied after browser/tab restart) and are held on the
  active tab via the background collector until `emulate clear` or tab close.
  `emulate geo` uses the `Emulation` domain only (site geolocation permission prompts still
  depend on browser permissions), and `Emulation.setLocaleOverride` soft-fails with a
  `notes` field if unsupported or conflicting.
- **Network/console collector scope & privacy:** The collector attaches to one active tab
  at a time (re-run `net start`/`console start` if switching to a `newtab`); buffers are
  capped at 500 entries. Request/response headers, cookies, `postData`, and bodies are
  never logged automatically; `net body <requestId>` requires `net bodies on` and depends
  on Chromium still holding the resource in memory (`No data found` if evicted).
- **Traces & `attr` locators:** `trace` JSON files can be large depending on page
  activity and `--categories`. `attr <ref> <attr>` re-resolves the element via `id`,
  `href`, `name`, `label`, or `(x, y)` coordinates, so it is best-effort on mutated DOMs.
- **Downloads in headless:** Chromium resets `Browser.setDownloadBehavior` when the
  browser-level WebSocket disconnects, so `download dir <path>` keeps the browser WS
  alive via `_collector` (and `download <ref>` also holds a browser WS open across the
  click+poll). Default `STATE/downloads` is created on first use.
- **Web storage & IndexedDB:** `storage`, `storage get`, and `storage export` redact values
  by default (only keys and lengths are shown unless `--show` or `--show-values` is
  explicitly passed). `storage idb` relies on `indexedDB.databases()` and readonly
  transactions; it fails soft if unavailable or blocked.
- **Touch & print/throttle:** `tap`, `touchmove`, and `swipe` work in `--headless=new`
  directly via `Input.dispatchTouchEvent`; `touchscreen on|off` toggles
  `Emulation.setTouchEmulationEnabled` (`ontouchstart in window` is evaluated at document
  load). `throttle` presets default to off and are cleared automatically on `throttle clear`
  or `closetab` of the throttled tab.
- **Accessibility tree (`ax` vs `snapshot`):** Prefer `ax` when you want hierarchical
  semantic structure (headings, landmarks, text, roles, `children_refs` up to 400 nodes)
  with lower noise than raw DOM; prefer `snapshot` when you need actionable `e1..eN` refs
  and coordinates for `click`, `fill`, `type`, or `tap`. `ax` falls back with a note
  suggesting `snapshot` if `Accessibility.getFullAXTree` fails.
- **Service workers & permissions:** `sw` uses `navigator.serviceWorker.getRegistrations()`
  best-effort (empty list on origins without SW). `permission` validates against known
  names (`geolocation`, `notifications`, `camera`, `microphone`, `clipboard-read`,
  `clipboard-write`, `midi`, etc.), soft-fails unknown names, and keeps `grant`/`deny`
  overrides alive via `_collector` until `reset`/`prompt` (since Chromium resets
  `Browser.setPermission` when the WebSocket closes).
- **Record format & `batch --from-record`:** `STATE/records/<name>.jsonl` stores one JSONL
  entry per CLI command (`{ts, argv, summary, ms}`). Stepwise ref commands capture element
  `name` and `role` in `summary` from the pre-action snapshot so `--from-record` can rewrite
  `eN` refs to `@name#role`, while legacy recordings (or commands without snapshot element
  metadata) keep literal `eN` refs. When `record` is active during `hb batch`, only a single
  `{cmd: "batch", steps: n}` summary entry is logged, so `--from-record` cannot expand nested
  `batch` entries and fails loud (`batch-entry-not-expandable`); keep the original plan JSON
  file to re-run batch flows. Symbolic `@refs` require a snapshot in the batch (e.g. a
  preceding `navigate` or `snapshot` step) before resolving.

## Project layout & install

`hb.py` is a thin CLI shim backed by the `hb/` package (`skill/scripts/` carries an identical mirror):

```text
.
├── hb.py                  # Thin CLI shim (adjusts sys.path from __file__, calls hb.cli.main)
├── hb/                    # Core package
│   ├── __init__.py        # Package metadata (__version__) and public re-exports
│   ├── state.py           # Env/config (CDP, PORT, STATE), path helpers, JSON state I/O
│   ├── cdp.py             # HTTP/WebSocket transport, tab lookup, CDPClient
│   ├── snapshot.py        # Snapshot JS, element lookup, wait helpers, geometry
│   ├── input.py           # Mouse/key dispatch, with_page, dialog/action waits
│   ├── cmds_nav.py        # navigate, reload, back/forward, find, js, screenshot, tabs, wait
│   ├── cmds_interact.py   # snapshot, text, click, type, fill, check, options/choose/select, press, hover, scroll, drag
│   ├── cmds_frames.py     # frames, frame, dialog, config, upload, jsfile
│   ├── cmds_page.py       # cookies, cookie-set, viewport, pdf
│   ├── emulate.py         # emulate presets/overrides, printmedia, throttle
│   ├── collector.py       # Collector JSONL helpers, RPC client, lifecycle, cmd__collector
│   ├── collector_daemon.py # Background CollectorDaemon (Network/Console/Tracing/Emulation)
│   ├── cmds_net.py        # Network capture merge helpers and cmd_net
│   ├── cmds_console.py    # Console ring trimming/formatting and cmd_console
│   ├── record.py          # record start/stop/list/replay, trace, _TeeStream
│   ├── meta.py            # links, images, meta, attr
│   ├── downloads.py       # download, downloads
│   ├── storage.py         # localStorage, sessionStorage, IndexedDB
│   ├── touch.py           # tap, touchmove, swipe, touchscreen
│   ├── ax.py              # Accessibility tree (ax, axfind)
│   ├── perf.py            # cache, perf, sw, permission
│   ├── batchvars.py       # Batch constants, variable loading/expansion, secret redaction
│   ├── batch_validate.py  # Batch preflight var scan and control-flow validation
│   ├── refs.py            # Symbolic @ref resolution and fuzzy scoring
│   ├── refs_heal.py       # Symbolic @ref auto-healing and record conversion
│   ├── batch.py           # Batch step parsing and recording-to-batch conversion
│   ├── batch_eval.py      # Batch var substitution, summary compaction, assertions
│   ├── batch_flow.py      # Control-flow condition evaluation and foreach resolution
│   ├── batch_runners.py   # Batch execution block and step runners
│   ├── batchexec.py       # Batch dry-run rendering and _execute_batch
│   ├── cmds_batch.py      # cmd_batch command handler
│   ├── plans.py           # Reusable plan library (cmd_plan)
│   ├── route.py           # Deterministic hb vs harness classifier (cmd_route)
│   └── cli.py             # Argument parser, dispatch table, recording tee
├── skill/
│   ├── SKILL.md           # Hermes Agent skill & cookbook
│   └── scripts/           # Mirror of hb.py shim + hb/ package for deployment
└── tests/                 # Unit test suite (python3 -m unittest discover -s tests)
```

**Install / deploy:** Copy **both** the `hb.py` shim and the `hb/` package directory together to your target directory (a single-file copy of `hb.py` alone will not run):

```bash
cp -r hb.py hb /opt/data/browser/
# or from the skill bundle:
cp -r skill/scripts/hb.py skill/scripts/hb /opt/data/browser/
```

## Hermes Agent skill

`skill/` contains a ready-to-install Hermes skill (`SKILL.md` shows the container layout
used in production — `/opt/data/browser/hb.py` alongside `/opt/data/browser/hb/`, CDP `9224` —
adjust paths to your deployment).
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
- `storage` redacts all values by default (`storage`, `storage get`, `storage export`);
  pass `--show` / `--show-values` only when explicitly needed. `downloads` lists file
  names, sizes, and mtimes only (non-recursive, 1 level).
- `net` never records cookies, auth headers, `postData`, or response bodies automatically;
  `net body <requestId>` is strictly on-demand and gated behind `net bodies on`.
- `js` / `jsfile` is arbitrary code execution in the page — that's the point, and the risk.
- Saved plans (`STATE/plans/<name>.json`) and session recordings (`STATE/records/<name>.jsonl`) are plain JSON/JSONL templates — never embed real secrets in saved plans, and treat any recording created with literal secrets as sensitive.

## License

MIT
