---
name: hermes-browser
description: "Use when driving web pages: hb CLI gives Claude-in-Chrome-style refs (snapshot/click/type/fill/frames/dialogs) on persistent Chromium CDP 9224, deterministic and cheap in tokens."
---

# Hermes Browser (hb.py)

Patrón Claude-in-Chrome sin extensión: **snapshot determinista con refs estables** en vez de
hacer que el modelo escriba Python/JS por turno. El CLI vive en el contenedor:
`/opt/data/browser/hb.py` es un **shim** sobre el paquete `hb/` desplegado junto a él
(`hb/state.py`, `hb/cdp.py`, `hb/snapshot.py`, `hb/input.py`, `hb/cmds_*.py`, `hb/emulate.py`,
`hb/collector.py`, `hb/record.py`, `hb/meta.py`, `hb/downloads.py`, `hb/storage.py`, `hb/touch.py`,
`hb/ax.py`, `hb/perf.py`, `hb/batchvars.py`, `hb/refs.py`, `hb/batch.py`, `hb/batchexec.py`,
`hb/plans.py`, `hb/route.py`, `hb/cli.py`); nunca despliegues el shim sin el paquete.
Fuente: este skill (copia pública `github.com/hossam1522/hermes-browser`, trabajo en
`~/projects/hermes-browser`). CDP `http://127.0.0.1:9224`, perfil persistente
`/opt/data/browser-profile`. Estado (`snapshot.json`, `active.json`, `frame.json`, `config.json`) en `/opt/data/browser-hb/9224/`.

## Uso (vía terminal, dentro de hermes)

```bash
# Navegación y pestañas
docker exec hermes python3 /opt/data/browser/hb.py navigate <url> [--settle]  # abre/navega, --settle espera 2s netidle y snapshot
docker exec hermes python3 /opt/data/browser/hb.py reload [--hard]    # recarga (--hard ignora caché) y snapshot
docker exec hermes python3 /opt/data/browser/hb.py back               # historial atrás + snapshot
docker exec hermes python3 /opt/data/browser/hb.py forward            # historial adelante + snapshot
docker exec hermes python3 /opt/data/browser/hb.py tabs               # lista pestañas abiertas y marca la activa
docker exec hermes python3 /opt/data/browser/hb.py tab <idx|id>       # cambia pestaña activa y re-snapshottea
docker exec hermes python3 /opt/data/browser/hb.py newtab [url]       # abre pestaña nueva, la activa y snapshot
docker exec hermes python3 /opt/data/browser/hb.py closetab [idx|id]  # cierra pestaña (activa por defecto) y muestra restantes

# Inspección y esperas
docker exec hermes python3 /opt/data/browser/hb.py snapshot [--full]  # refs e1..eN (--full escanea todo body, max 300)
docker exec hermes python3 /opt/data/browser/hb.py find <texto>       # filtra refs del snapshot
docker exec hermes python3 /opt/data/browser/hb.py text [--chars 6000] [--selector ".msg"]
docker exec hermes python3 /opt/data/browser/hb.py wait selector ".btn" --timeout 15   # (--any acepta ocultos)
docker exec hermes python3 /opt/data/browser/hb.py wait text "Listo" --timeout 15
docker exec hermes python3 /opt/data/browser/hb.py wait url "/panel"
docker exec hermes python3 /opt/data/browser/hb.py wait load
docker exec hermes python3 /opt/data/browser/hb.py wait netidle --timeout 15 --quiet-ms 500

# Formularios e interacción
docker exec hermes python3 /opt/data/browser/hb.py click e12 [--wait-text "Listo"] [--wait-selector ".btn"]
docker exec hermes python3 /opt/data/browser/hb.py type e5 "texto" [--clear] [--wait-text "..."] [--wait-selector "..."]
docker exec hermes python3 /opt/data/browser/hb.py fill e5 "texto" [--wait-text "..."] [--wait-selector "..."]  # setter nativo + input/change (React)
docker exec hermes python3 /opt/data/browser/hb.py check e6 [--wait-text "..."]      # clica solo si hace falta y verifica
docker exec hermes python3 /opt/data/browser/hb.py uncheck e6 [--wait-text "..."]
docker exec hermes python3 /opt/data/browser/hb.py options e7                         # lista [{value,text,selected}] de <select>
docker exec hermes python3 /opt/data/browser/hb.py choose e7 "Opcion 2"              # elige por value, texto visible o índice
docker exec hermes python3 /opt/data/browser/hb.py select e5 "opcion"                # combobox ARIA (click+insertText+Enter)
docker exec hermes python3 /opt/data/browser/hb.py press e5 Enter [--mod ctrl,shift]  # enfoca ref y envía tecla
docker exec hermes python3 /opt/data/browser/hb.py presskey Escape [--mod alt]        # envía tecla sin ref
docker exec hermes python3 /opt/data/browser/hb.py hover e4 [--screenshot [PATH]]
docker exec hermes python3 /opt/data/browser/hb.py scroll <e9|top|bottom> | scroll <dx> <dy>
docker exec hermes python3 /opt/data/browser/hb.py drag e2 e8
docker exec hermes python3 /opt/data/browser/hb.py upload e3 /ruta/archivo.pdf

# Frames, diálogos, cookies, viewport y JS
docker exec hermes python3 /opt/data/browser/hb.py frames
docker exec hermes python3 /opt/data/browser/hb.py frame <nombre|url-substr|idx|top>
docker exec hermes python3 /opt/data/browser/hb.py config dialog <accept|dismiss|ignore>
docker exec hermes python3 /opt/data/browser/hb.py dialog <accept|dismiss> [promptText]
docker exec hermes python3 /opt/data/browser/hb.py cookies [--show-values]            # redactado por defecto
docker exec hermes python3 /opt/data/browser/hb.py cookie-set <name> <val> [--domain D] [--path /] [--secure] [--http-only]
docker exec hermes python3 /opt/data/browser/hb.py viewport <w> <h> | viewport clear
docker exec hermes python3 /opt/data/browser/hb.py js "<expr>"
docker exec hermes python3 /opt/data/browser/hb.py jsfile /ruta/script.js
docker exec hermes python3 /opt/data/browser/hb.py screenshot [--out PATH] [--full]
docker exec hermes python3 /opt/data/browser/hb.py pdf [--out PATH] [--format A4|Letter|Legal] [--landscape] [--no-background] [--scale 1.0] [--margin-top-mm N]

# Emulación, red, consola, grabación y metadatos
docker exec hermes python3 /opt/data/browser/hb.py emulate <desktop|mobile|tablet|clear|status>
docker exec hermes python3 /opt/data/browser/hb.py emulate <ua|tz|lang> "<valor|clear>" | emulate geo <lat> <lng> | emulate geo clear
docker exec hermes python3 /opt/data/browser/hb.py net start | stop | list [--filter S] [--type fetch|xhr|document] [--limit 50] | clear
docker exec hermes python3 /opt/data/browser/hb.py net bodies <on|off> | net body <requestId>
docker exec hermes python3 /opt/data/browser/hb.py console [start|stop|list|clear] [--limit 50] [--clear]
docker exec hermes python3 /opt/data/browser/hb.py record start [name] | stop [name] | list | replay <name|json> [--dry-run]
docker exec hermes python3 /opt/data/browser/hb.py trace start [--categories devtools.timeline] | stop [--out PATH]
docker exec hermes python3 /opt/data/browser/hb.py links [--same-host] | images | meta | attr <ref> <attr>

# Descargas, storage, táctil, print/throttle, accesibilidad, caché/perf y permisos
docker exec hermes python3 /opt/data/browser/hb.py download dir <path|clear|status> | download <ref> [--timeout 10]
docker exec hermes python3 /opt/data/browser/hb.py downloads [--dir P] [--limit 50]
docker exec hermes python3 /opt/data/browser/hb.py storage | storage get <local|session> <key> [--show] | storage set/del/clear ...
docker exec hermes python3 /opt/data/browser/hb.py storage export [--out PATH] [--show-values] | storage import <path> [--show]
docker exec hermes python3 /opt/data/browser/hb.py storage idb list | storage idb <db>
docker exec hermes python3 /opt/data/browser/hb.py touchscreen <on|off|status> | tap <ref> | touchmove <refA> <refB> | swipe <ref> <left|right|up|down> [px]
docker exec hermes python3 /opt/data/browser/hb.py printmedia <screen|print|clear|status> | throttle <none|slow4g|cpu4x|clear|status>
docker exec hermes python3 /opt/data/browser/hb.py ax [--root <ref>] | axfind <text>
docker exec hermes python3 /opt/data/browser/hb.py cache clear | perf | sw | permission <name> <grant|deny|prompt|reset>
docker exec hermes python3 /opt/data/browser/hb.py batch <file.json|-|--from-record <name>> [--steps '<json>'] [--var K=V]... [--vars-file F] [--env] [--dry-run] [--heal] [--timeout 120]
docker exec hermes python3 /opt/data/browser/hb.py plan <save|list|show|run|rm|save-record> ...
docker exec hermes python3 /opt/data/browser/hb.py route "<descripcion de tarea>"
```

## Routing por defecto (impuesto, medido con 3 reps)

Antes de tocar el navegador, decide la vía. Datos (Ember gratis, medianas de 3 reps, tareas Wikipedia-dura y extracción):

- **Modelo principal barato/gratis (p. ej. Ember) → `hb batch` SIEMPRE en navegador.** No orquestes paso a paso por terminal (el stepwise timeoutó a los 300 s en el login quemando 57,8k tokens; batch lo completó con ~40 % menos salida). Escribe el plan una vez, una llamada, lee el sobre.
- **Modelo fuerte que programa (Luna y similares, vía delegación) → harness (`browser_exec`)** para extracción one-shot: en extracción mediana 22 s harness vs 62 s hb paso-a-paso. Obligar a un modelo que programa bien a ir por comandos lo frena (106–118 s vs 23–32 s medidos).
- **Formularios/login/creds de prueba → `hb fill`/`hb batch`** incluso con modelo fuerte: Luna+harness se negó dos veces a rellenar vía vault; por `hb fill` entró sin fricción.
- Empate en navegación dura (35 s ambos en mediana): elige por disponibilidad — si el modelo barato va a programar JS, mejor `hb batch` (determinista, nunca timeoutea).

Ante la duda: `hb route "<tarea>"` clasifica con razones. Y recuerda: n=1 miente (varianza 2–3× entre pases); para cambiar esta regla hacen falta 2+ reps y tokens de `session_model_usage`, no solo cronómetro.

## Flujo por defecto con modelos baratos: batch-first

**Regla (impuesta para el modelo principal barato/gratis):** en navegador, batch-first SIEMPRE — plan JSON una vez, una llamada, sobre leído. Solo delega al harness si el modelo activo es fuerte programando (ver Routing arriba) o si un paso batch falla dos veces seguidas con la misma causa. La tarea es formulario/login/repetitiva (clics por texto, checkboxes, dropdowns, esperas): batch-first sin excepción.

1. **Redacta el plan JSON una sola vez** usando **refs simbólicas** (`@Texto`, `@Texto#rol`, p. ej. `@Username`, `@Password`, `@Login#button`) y **asserts por paso** (`assert_url_contains`, `assert_page_contains`, `assert_page_not_contains`, `assert_title_contains`, `assert_text`, `assert_ok`), además de `$prev.<key>` / `$<n>.<key>` si un paso reutiliza la salida del anterior.
2. **Guárdalo con `write_file` DENTRO del root seguro** (`/opt/data/...`, p. ej. `/opt/data/browser-hb/plan.json`) — nunca en `/tmp/...` ni rutas del host: `write_file` rechaza todo lo que esté fuera de `HERMES_WRITE_SAFE_ROOT` y el modelo perderá llamadas probando rutas. Alternativamente pásalo por stdin (`batch -`) o con `--steps '<json>'` solo para planes cortos (la quoting se rompe con JSON grande).
3. **Ejecuta UNA sola llamada a terminal:** `docker exec hermes python3 /opt/data/browser/hb.py batch /opt/data/browser-hb/plan.json` (añade `--heal` para auto-reparar typos únicos en `@ref`, o usa `hb batch --from-record <grabacion>` si el flujo ya se grabó paso a paso).
4. **Lee el sobre JSON** `{ok, steps, failed_step, reason, title, url}`: si `ok` es `false`, revisa `suggestions` en el paso `failed_step`, **corrige únicamente ese paso** y vuelve a ejecutar `batch` (no caigas en bucles de JS paso a paso).

Ejemplo completo de login con `@refs` simbólicas y `assert_*` (`plan.json`):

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

**Routing (`hb route "<tarea>"`):** para un **modelo fuerte de código** haciendo extracción estructurada one-shot (`querySelector`, `evaluate`, filas de tabla, XPath/JSON), sigue prefiriendo el `harness` (`browser_exec`); para modelos baratos o flujos interactivos/repetibles, usa `hb batch` (batch-first).

## Cookbook de bucles (barato en tokens y determinista)

1. **Pestaña aislada para tareas largas:** `newtab <url>` → trabaja usando `active.json` → `closetab` al terminar para no ensuciar pestañas del usuario.
2. **Formulario estándar / React:**
   - `snapshot` → localiza refs (`label`, `id`, `name_attr`, `placeholder`).
   - `fill <ref> "valor"` (o `type` si la app exige teclas reales).
   - `check <ref>` / `uncheck <ref>` para checkboxes/radios.
   - `options <ref>` → `choose <ref> "Texto o value"` para `<select>` nativo.
   - `click <submit>` o `press <input> Enter` → `wait text "..."` → `text --selector "#flash"`.
3. **Iframe (editor embebido, widget):**
   - `frames` → `frame <nombre|idx>` → `snapshot` (verás `in_frame` y refs `e1..eN` propios del iframe) → actúa normalmente → `frame top` al acabar.
4. **Diálogos JS (`alert`/`confirm`/`prompt`):**
   - Antes de clicar el disparador, fija la política: `config dialog accept` (o `dismiss`).
   - Tras `click`/`press`, el JSON incluirá `"dialogs": [...]` sin colgarse. Vuelve a `config dialog ignore` si ya no lo necesitas.
5. **Subida de ficheros y menú hover:**
   - `upload <ref_file> /tmp/doc.txt` (verifica `count` y `names` en la salida) → `click <submit>`.
   - `hover <ref_img>` → `wait text "..."` → `snapshot` para ver los enlaces recién mostrados.
6. **Scroll / paginación / SPAs:**
   - `scroll bottom` (devuelve `scrollY` e `in_view_refs`) o `scroll <ref>`.
   - `wait netidle --timeout 10` o `navigate <url> --settle` antes de `snapshot --full` si `main` omite barras/modales.
7. **Exportar PDF o captura completa:**
   - `navigate <url> --settle` → `pdf --format A4 --out /tmp/doc.pdf` (o `screenshot --full --out /tmp/full.png`).
8. **Emulación móvil / zona horaria / idioma:**
   - `emulate mobile` (mantiene 390×844 dpr 3 + touch + UA iPhone en la sesión) → `screenshot` / `snapshot` → `emulate clear` al acabar.
9. **Depurar red y consola sin ruido ni fugas:**
   - `net start` + `console start` → `navigate` / `click` → `net list --type fetch` / `console --limit 20`.
   - Solo si necesitas cuerpo de respuesta: `net bodies on` → `net body <requestId>`. Al final: `net stop` + `console stop`.
10. **Grabar flujo y extraer estructura:**
    - `record start flujo` → pasos (`navigate`, `snapshot`, `fill`, `click`...) → `record stop flujo` → `batch --from-record flujo --dry-run` (convierte a plan JSON, reescribiendo refs a `@nombre#rol` si el registro guardó metadatos) o `batch --from-record flujo` / `record replay flujo`.
    - `meta`, `links --same-host`, `images`, `attr e1 href` leen del último snapshot/DOM sin escribir JS.
11. **Descargas en headless:**
    - `download dir /tmp/dl` (mantiene `Browser.setDownloadBehavior` vía collector y persiste en `config.json`) → `snapshot` → `download e2` (espera hasta 10s a que aparezca el fichero) → `downloads` → `download dir clear` al terminar.
12. **Web Storage sin fugas:**
    - `storage` muestra claves y longitudes (sin valores). `storage get local k` redacta por defecto; usa `--show` solo si hace falta el valor. `storage export --out /tmp/st.json` (añade `--show-values` si quieres exportar valores para `storage import`). `storage idb list` / `storage idb <db>` inspeccionan IndexedDB best-effort.
13. **Táctil, Print Media, Throttle y Accesibilidad:**
    - `touchscreen on` → `tap e16` (o `swipe e1 down 120` / `touchmove e1 e2`) → `touchscreen off`.
    - `printmedia print` → `screenshot` / `pdf` → `printmedia clear`. `throttle cpu4x` (o `slow4g`) → probar → `throttle clear` (también se limpia al hacer `closetab`).
    - Prefiere `ax` / `axfind "Texto"` para leer jerarquía semántica (roles, nombres, `children_refs`, tope 400); prefiere `snapshot` para obtener refs `e1..eN` clicables.
14. **Rendimiento, caché, SW y permisos:**
    - `perf` devuelve métricas CDP + tiempos de navegación (`domContentLoaded`, `loadEvent`); `cache clear` limpia caché de navegador + CacheStorage; `sw` lista service workers; `permission geolocation deny` → `permission geolocation reset` al acabar.
15. **batch avanzado (refs simbólicas fuzzy, `--heal`, asserts de página vs resumen, `$prev` y `--from-record`):**
    - `@Texto` / `@Texto#rol` resuelve por orden `exact > ci > substring > fuzzy` (normalizado sin tildes/espacios/puntuación) `> fuzzy-role-relaxed` (si el rol no coincide pero hay candidato único sin filtrar). El resumen de cada paso incluye `"resolved": {"arg", "meta", "ref", "name"}`. `@@literal` escapa a `@literal`.
    - Si un `@ref` falla, el error devuelve `"suggestions": [{name, role, score}]` (top-3). Con `batch --heal`, si falla SOLO por `@ref` y el mejor candidato tiene `score >= 0.72` y margen `>= 0.08` sobre el segundo, reintenta ese paso una vez y registra `"healed": {"from", "to_ref", "score"}` (nunca aplica a ambigüedades ni a fallos de assert/timeout/CDP).
    - `$prev.<key>` (y `$<n>.<key>`, base 1) sustituye campos del resumen de pasos previos (p. ej. `'$prev.url'`).
    - Asserts: usa `"assert_page_contains"` / `"assert_page_not_contains"` (evalúa `document.body.innerText` vía CDP, verdad de la página, ideal tras `wait`/`navigate`/`click`) y `"assert_title_contains"` (`document.title`) cuando quieras comprobar la página real; usa `"assert_text"` (barato, busca solo en `summary`) para pasos como `text`. Si falla, devuelve `ok:false`, `failed_step`, `reason:"assert failed: ..."` y código `1`.
    - `batch --from-record <nombre>` solo funciona con grabaciones paso a paso (si el registro contiene un `batch`, falla explícitamente). Usa `hb route "<tarea>"` para decidir entre `hb` y `harness` (`browser_exec`).
16. **Plan roto por un `@ref` (bucle de auto-reparación + trampa de versión desplegada):**
    - Antes de culpar al plan por un error desconocido o falta de `--heal`, **verifica la versión desplegada**: ejecuta `python3 /opt/data/browser/hb.py --help` y comprueba que lista `batch` (y `batch --help` lista `--heal`); si no, estás ejecutando una copia vieja de `hb.py`.
    - Si `batch` falla en un `@ref`: lee `steps[failed_step-1].summary.suggestions` (o ejecuta una vez con `batch --heal` y revisa `summary.healed`), ajusta el `@ref` en el plan con el nombre/rol sugerido y re-ejecuta el `batch` sin tener que volver a hacer `snapshot`.
17. **Planes parametrizados (`${VAR}`, `--vars-file` y librería `plan`):**
    - Usa un solo plan plantilla reutilizable entre sitios/usuarios con `${NAME}` y `${NAME:-default}` (escape literal `$${NAME}`; orden por paso: `${VAR}` → `$prev`/`$n` → `@refs`). Nunca escribas passwords reales dentro del JSON del plan (en ejemplos usa solo sitios de prueba como `the-internet.herokuapp.com`).
    - Prioridad de variables: `--var K=V` > `--vars-file <json|->` (coerciona números/bools a string) > entorno del proceso solo si pasas `--env` (apagado por defecto para que el plan sea hermético) > `${NAME:-default}`. Si falta una variable requerida, falla antes del paso 1 con código `2` (`{"ok":false,"missing":[...]}`).
    - Secretos (`PASS|SECRET|TOKEN|KEY|AUTH`, insensible a mayúsculas) se redactan como `"***"` en `--dry-run`, resúmenes y errores; pasa los secretos desde el entorno del llamador vía `--var PASS="$MI_PASS"` (o `--vars-file` fuera del plan):
      `hb plan save login-tpl login.json` → `hb plan run login-tpl --var URL=https://the-internet.herokuapp.com/login --var USER=tomsmith --var PASS="$TEST_PASS"` → `hb plan list` / `show` / `rm`.
    - Para convertir una grabación paso a paso directamente a plan guardado: `hb plan save-record mi-plan mi-rec` (falla explícitamente si la grabación incluye un `batch`; trata como secreto cualquier grabación hecha con valores literales sensibles).
18. **Planes multipágina con control de flujo (`if` / `foreach` / `while`):**
    - Ramifica en vivo con `{"if": "<expr>", "then": [...], "else": [...]}` (`url_contains:<s>`, `url_is:<s>`, `title_contains:<s>`, `page_contains:<s>`, `page_not_contains:<s>`, `var_set:<NAME>`, `var_is:<NAME>=<val>`, `prev_ok`).
    - Itera con `{"foreach": "<coleccion>", "as": "item", "do": [...], "max": 20}`: `"links"` (mismo host por defecto salvo `"all": true`; admite `"filter": "<substr>"`), `"refs:<substr>"`, `"list:[...]"`, o `"${ITEMS}"` (array JSON o separado por comas). Dentro de `do` usa `${item}`, `${item.href}`, `${item.text}`, `${item.ref}` y `${index}`.
    - Bucle acotado: `{"while": "<expr>", "do": [...], "max": 5}` (si llega a `max` sin que `<expr>` pase a falso, termina con `ok: true` y `"capped": true`).
    - **Advertencias y límites:** en `foreach` con `"refs:<substr>"` el snapshot se congela una sola vez antes de empezar el bucle (no re-descubre refs nuevas en cada vuelta); `while` necesita que el cuerpo cambie la página o variable para terminar antes del tope; topes duros: `foreach` max `50`, `while` max `20`, profundidad de anidamiento max `3`, presupuesto de `500` sub-pasos por ejecución y `--timeout` global. Errores de validación (`expr` desconocida, `depth > 3`, `max` sobre tope, comandos prohibidos anidados) fallan antes de ejecutar con código `2` (también en `--dry-run`).

## Cuándo NO usarlo

- Lectura simple de una URL pública → `web_extract` (más rápido, sin navegador).
- Logins reales: el perfil 9224 ya puede traer sesión; si falta, pide credenciales al usuario y usa `browser_vault` (nunca escribas passwords reales con `type` ni `fill`).

## Detalles que importan

- Refs inválidos tras navegar o cambiar de frame: re-ejecuta `snapshot`. `find` busca en el último snapshot.
- `snapshot` se centra en `main/article/#content` (tope 300, `truncated:true` si se corta); usa `snapshot --full` si un modal/footer/header quedó fuera.
- `click`, `hover` y `drag` hacen `scrollIntoView` + re-medición (sumando el offset del iframe activo si aplica) antes de disparar eventos de ratón.
- `cookies` nunca imprime el valor completo salvo `--show-values`.
- `storage` y `storage export` también redactan valores por defecto (solo longitudes); usa `--show` / `--show-values` solo cuando sea imprescindible.
- `ax` (árbol AX, tope 400) es ideal para estructura semántica y texto; `snapshot` sigue siendo necesario para actuar con `click`/`fill`/`tap` por `ref`.
- `throttle` y `permission` mantienen estado activo en la sesión vía `_collector`; `throttle` se limpia al hacer `throttle clear` o `closetab`.
- `disabled`/`checked`/`selected`/`readonly`/`label`/`id`/`name_attr` vienen en el snapshot: úsalos antes de actuar.
- Coste: cada comando es 1 llamada a terminal (~0,2–1,5 s). El modelo solo elige refs, no programa contra la página.
- **Shell-quoting de secretos**: `--var PASS=...` entrecomillado con `!` pierde el `!` por history-expansion en shells interactivos (el campo queda vacío y el assert falla con la URL sin cambiar). Cita siempre con comillas simples (`--var 'PASS=...!'`) o guarda el secreto en un `--vars-file` fuera del plan.
- **Versión desplegada vs modelo**: si un modelo declara que un comando «no existe» (p. ej. `batch` no es `invalid choice`), sospecha primero de un `hb.py` desplegado viejo (el agente gastó 145 s reportando un batch inexistente que en realidad era stepwise). Verifica con `hb.py --help` que lista el comando antes de culpar al modelo o al diseño.

## Puesta en marcha en un servidor headless (una sola vez)

1. Lanza un Chromium dedicado con perfil persistente y CDP en loopback, igual que `wa`/`tg`:
   `chromium --headless=new --no-sandbox --disable-dev-shm-usage --disable-gpu --remote-debugging-port=9224 --remote-debugging-address=127.0.0.1 --user-data-dir=<perfil> about:blank` (desacoplado, `start_new_session`).
2. Cablea Hermes a ESE navegador en vez del efímero por defecto, y sube el timeout para que no se duerma entre turnos:
   `hermes config set browser.cdp_url http://127.0.0.1:9224` +
   `hermes config set browser.user_data_dir <perfil>` +
   `hermes config set browser.inactivity_timeout 1800`.
   Verifica con `hermes config get browser --json` y `hermes doctor` (debe salir ✓ browser-cdp).
3. `browser_exec` exige el toolset `terminal` además de `browser` (`-t browser,terminal`); sin él solo llegan `browser_cdp`/`browser_dialog`/`browser_vault` y el modelo puede negarse a trabajar.
4. Auto-arranque idempotente si el contenedor se recrea: script que comprueba `/json/version` en el puerto y relanza si está caído, en cron `*/2` + `@reboot` (mismo patrón que wa/tg).
5. Sin pantalla no hay login manual tipo «take over»: si falta sesión, captura la página de login (`screenshot`), pide las credenciales al usuario y rellena con `browser_vault` — nunca con `type`/`fill`. La sesión persiste en el perfil.

## Elegir modelo conductor

Con `hb` el modelo ya no programa contra el DOM: basta un modelo con tool-calling fiable
para elegir refs. En OpenCode Go, `gpt-6-luna` ($0,10/$0,60 por Mtok) ganó el bench duro de
navegación a `deepseek-v4.1-flash` y `glm-5.3-flash` en tiempo y acierto; un modelo 40× más
caro en catálogo no aportó ventaja en esa tarea. Pínealo en `delegation.model` y
`auxiliary.vision.model` y deja el main barato/gratis para orquestar. Antes de pinnear,
prueba el id con un one-shot real: un id puede estar en config y devolver 404 en la gateway.

## Estructura del código `hb` (disciplina de tamaño)

- **Ningún fichero Python supera 400 líneas** (tope duro, objetivo 250–400): `tests/test_linebudget.py` recorre `hb/*.py` + shim y **falla** si alguno pasa de 400. Al crecer un módulo, pártelo por responsabilidad en el mismo cambio. Un monolito de miles de líneas hace cada revisión, diff y delegación caros y opacos.
- El paquete `hb/` se despliega **entero** junto al shim `hb.py`: copia shim + directorio `hb/` a `/opt/data/browser/` (repo: raíz `hb.py` + `hb/`, espejo en `skill/scripts/`). Verificar las tres copias con `md5sum` antes de dar por sincronizado; difieren solo en defaults por env (`HB_CDP`/`HB_STATE`), nunca en lógica.
- `hb/cli.py` es el único cableador (importa todos los `cmd_*`); romper ciclos con imports perezosos dentro de función, no moviendo lógica a `cli.py`.
- Refactor de partición = mover funciones **verbatim** (mismos cuerpos); los tests se tocan solo en rutas de import/patch (`hb.<modulo>.<nombre>`) y cada cambio de test se lista en el informe. Prueba de paridad: `--help` byte-idéntico antes/después y suite completa verde.

## Iterar `hb` con `agy` (delegación + verificación propia)

Para features gordas: spec por fichero con criterios de aceptación → `agy` (Gemini 4 Hydrogen High) en workdir `/opt/data/work/<job>` dentro del contenedor → **verificar tú mismo** (diff/cmp entre copias, `py_compile`, suite completa, smoke real contra CDP 9224 en pestaña desechable) → desplegar en las tres copias → commit firmado y push verificando `commit.verification` en remoto por API. Nunca te creas el resumen del subagente: re-ejecuta tests y al menos una prueba real; los informes de cierre traen líneas inventadas.

Trampas de staging medidas: `/opt/data/work` en host y contenedor **no** es el mismo directorio (copiar desde el host por esa ruta deja un staging vacío); usa `docker cp` en ambos sentidos y `docker exec hermes mkdir -p` para crear dirs. El symlink `agy` desaparece al recrear el contenedor: `docker exec hermes ln -sf /opt/data/bin/agy /usr/local/bin/agy` y probea el modelo con un one-shot real antes de lanzar (un id listado puede no estar habilitado).
