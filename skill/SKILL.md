---
name: hermes-browser
description: "Use when driving web pages: hb CLI gives Claude-in-Chrome-style refs (snapshot/click/type) on persistent Chromium CDP 9224, deterministic and cheap in tokens."
---

# Hermes Browser (hb.py)

Patrón Claude-in-Chrome sin extensión: **snapshot determinista con refs estables** en vez de
hacer que el modelo escriba Python/JS por turno. El CLI vive en el contenedor:
`/opt/data/browser/hb.py` (fuente: este skill). CDP `http://127.0.0.1:9224`, perfil persistente
`/opt/data/browser-profile`. Estado (`snapshot.json` y `active.json`) en `/opt/data/browser-hb/9224/`.

## Uso (vía terminal, dentro de hermes)

```bash
docker exec hermes python3 /opt/data/browser/hb.py navigate <url>     # abre/navega pestaña activa y snapshot
docker exec hermes python3 /opt/data/browser/hb.py tabs               # lista pestañas abiertas y marca la activa
docker exec hermes python3 /opt/data/browser/hb.py tab <idx|id>       # cambia pestaña activa y re-snapshottea
docker exec hermes python3 /opt/data/browser/hb.py newtab <url>       # abre pestaña nueva, la activa y snapshot
docker exec hermes python3 /opt/data/browser/hb.py closetab [idx|id]  # cierra pestaña (activa por defecto) y muestra restantes
docker exec hermes python3 /opt/data/browser/hb.py snapshot           # refs e1..eN + titulo/url/h1
docker exec hermes python3 /opt/data/browser/hb.py find <texto>       # filtra refs del snapshot
docker exec hermes python3 /opt/data/browser/hb.py wait selector ".btn" --timeout 15   # espera elemento visible (--any acepta ocultos)
docker exec hermes python3 /opt/data/browser/hb.py wait text "Listo" --timeout 15     # espera texto en body
docker exec hermes python3 /opt/data/browser/hb.py wait url "/panel"                  # espera subcadena en URL
docker exec hermes python3 /opt/data/browser/hb.py wait load                          # espera readyState complete/interactive
docker exec hermes python3 /opt/data/browser/hb.py click e12 [--wait-text "Listo"] [--wait-selector ".btn"]
docker exec hermes python3 /opt/data/browser/hb.py type e5 "texto" [--clear] [--wait-text "..."] [--wait-selector "..."]
docker exec hermes python3 /opt/data/browser/hb.py select e5 "opcion" [--wait-text "..."] [--wait-selector "..."]
docker exec hermes python3 /opt/data/browser/hb.py text --chars 6000  # texto legible de la página
docker exec hermes python3 /opt/data/browser/hb.py js "<expr>"        # escape hatch JS (returnByValue)
docker exec hermes python3 /opt/data/browser/hb.py screenshot --out /opt/data/browser-hb/9224/shot.png
```

## Flujo recomendado (barato en tokens y rápido)

1. `tabs` / `newtab <url>` / `tab <idx|id>` para gestionar múltiples pestañas (`active.json` recuerda la pestaña activa entre comandos).
2. `navigate <url>` o `snapshot` → recibes lista compacta `{ref, role, name, href, x, y}`.
3. `find <palabra>` para localizar el ref sin leer la lista entera.
4. En SPAs con re-renderizado: usa `wait selector`/`wait text` antes de actuar, o pasa `--wait-text` / `--wait-selector` directamente a `click`/`type`/`select` para esperar antes de disparar la acción (si vence el timeout sale con código 1 sin clicar).
5. `click <ref>` / `type <ref> "…"` → cada acción **re-snapshottea sola** y devuelve
   título/url nuevos. No encadenes coords de un snapshot viejo tras navegar.
6. Para leer contenido: `text`. Para datos estructurados que el snapshot no trae: `js()`.

## Cuándo NO usarlo

- Lectura simple de una URL pública → `web_extract` (más rápido, sin navegador).
- Logins/2FA/cds: el perfil 9224 ya puede traer sesión; si falta, pide credenciales al
  usuario y usa `browser_vault` (nunca escribas passwords con `type`).
- JS dialogs/iframes raros → `browser_cdp`/`browser_dialog` vía `browser_exec`.

## Detalles que importan

- Refs inválidos tras navegar: re-ejecuta `snapshot`. `find` busca en el último snapshot.
- El snapshot se centra en `main/article/#content` si existe; tope 300 elementos
  (`truncated:true` si se corta). `x/y` son del momento del snapshot: con el elemento
  fuera de pantalla son coordenadas de documento, NO de viewport, y un click directo
  cae en el vacío sin error. `click` lo evita haciendo `scrollIntoView` + re-medición
  por href/nombre antes de disparar; no repliques clicks con coords crudas de un snapshot viejo.
- No incluyas `a` sin `href` ni `[tabindex]` genérico en el selector: llenan el tope de 300
  con navegación/botones decorativos y empujan fuera del snapshot el contenido real.
- `disabled`/`checked`/`value` vienen en el snapshot: úsalos antes de clicar/escribir.
- Coste: cada comando es 1 llamada a terminal (~0,2–1,5 s). El modelo solo elige refs,
  no programa contra la página: ahí está el ahorro frente a `browser_exec` libre.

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
5. Sin pantalla no hay login manual tipo «take over»: si falta sesión, captura la página de login (`screenshot`), pide las credenciales al usuario y rellena con `browser_vault` — nunca con `type`. La sesión persiste en el perfil.

## Elegir modelo conductor

Con `hb` el modelo ya no programa contra el DOM: basta un modelo con tool-calling fiable
para elegir refs. En OpenCode Go, `gpt-6-luna` ($0,10/$0,60 por Mtok) ganó el bench duro de
navegación a `deepseek-v4.1-flash` y `glm-5.3-flash` en tiempo y acierto; un modelo 40× más
caro en catálogo no aportó ventaja en esa tarea. Pínealo en `delegation.model` y
`auxiliary.vision.model` y deja el main barato/gratis para orquestar. Antes de pinnear,
prueba el id con un one-shot real: un id puede estar en config y devolver 404 en la gateway.
