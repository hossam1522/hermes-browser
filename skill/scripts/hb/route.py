"""Deterministic task routing classifier (hb vs harness vs either)."""
import json
import re
import unicodedata


_ROUTE_HB_RULES = (
    (r"\b(?:login|log\s+in|sign\s+in|iniciar\s+sesion|inicia\s+sesion|autentic\w*)\b", 2, "hb: login/autenticacion"),
    (r"\b(?:form|forms|formulario|formularios|rellena\w*|fill|type|escribe|escribir|campo|campos|field|fields|usuario|username|password|contrasena|credencial\w*|vault|browser_vault)\b", 2, "hb: campos de formulario/credenciales"),
    (r"\b(?:checkbox|casilla|check|uncheck|marca|desmarca|radio|dropdown|select|combobox|elige|choose|opcion|option)\b", 2, "hb: checkbox/dropdown/select"),
    (r"\b(?:upload|sube|subir|adjunta\w*|archivo|descarga|download)\b", 2, "hb: upload/download"),
    (r"\b(?:haz\s+clic|clic\w*|click\w*|pulsa\w*|presiona\w*|press|hover|scroll|drag|arrastra\w*|tap|swipe)\b", 2, "hb: interaccion por texto/ref"),
    (r"\b(?:navigate|navega\w*|goto|ve\s+a|abre|abrir|wait|espera\w*|tab|pestana\w*|iframe|frame|dialog\w*|alert|confirm|cookie\w*|storage|submit|envia\w*|guardar)\b", 1, "hb: navegacion/espera/estado"),
    (r"\b(?:repeatable|repetible|record|graba\w*|replay|batch|flujo|paso\s+a\s+paso|step\s+by\s+step|snapshot|refs?)\b", 2, "hb: flujo repetible/grabable"),
)

_ROUTE_HARNESS_RULES = (
    (r"\b(?:queryselector(?:all)?|getelementbyid|getelementsby\w*|document\.|window\.)\b", 3, "harness: API DOM directa (querySelector/document)"),
    (r"\b(?:eval|evaluate|javascript|custom\s+js|js|script|codigo|code|programa\w*)\b", 2, "harness: evaluacion/script JS"),
    (r"\b(?:selectors?|css\s+selector|xpath)\b", 2, "harness: selectores CSS/XPath"),
    (r"\b(?:scrap\w*|raspa\w*|extrae\w*|extract\w*|parse\w*)\b", 2, "harness: extraccion/scraping"),
    (r"\b(?:table\s+rows?|filas?|tablas?|all\s+rows|structured|json|csv|dom|innerhtml|outerhtml|dataset|computedstyle)\b", 2, "harness: datos estructurados/filas"),
    (r"\b(?:bucle|loop|itera\w*|foreach|regex|agrega\w*|aggregate)\b", 2, "harness: logica/iteracion programatica"),
)


def _route_normalize(text):
    norm = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return stripped.lower()


def classify_route(task_text):
    norm = _route_normalize(task_text)
    score_hb = 0
    score_harness = 0
    reasons = []

    for pat, weight, label in _ROUTE_HB_RULES:
        if re.search(pat, norm):
            score_hb += weight
            reasons.append(label)

    for pat, weight, label in _ROUTE_HARNESS_RULES:
        if re.search(pat, norm):
            score_harness += weight
            reasons.append(label)

    if score_hb == 0 and score_harness == 0:
        recommend = "either"
        reasons.append("sin senales fuertes de DOM/JS ni de formulario/interaccion")
    elif abs(score_hb - score_harness) <= 1 and score_hb > 0 and score_harness > 0:
        recommend = "either"
    elif score_hb > score_harness:
        recommend = "hb"
    else:
        recommend = "harness"

    if recommend == "hb":
        hint = "Usa hb (o hb batch para secuencias en 1 llamada): ideal para modelos baratos/rapidos y flujos de formularios, clics y esperas sin programar DOM."
    elif recommend == "harness":
        hint = "Usa browser_exec (harness): ideal con un modelo fuerte programando JS/DOM (querySelector/evaluate) para extraccion estructurada en 1-2 llamadas."
    else:
        hint = "Cualquiera sirve: usa hb (batch) para modelos baratos o flujos repetibles/grabables; usa browser_exec si un modelo fuerte va a extraer datos con JS."

    return {
        "recommend": recommend,
        "score_hb": score_hb,
        "score_harness": score_harness,
        "reasons": reasons,
        "hint": hint,
    }


def cmd_route(args):
    task_text = " ".join(args.task) if isinstance(args.task, list) else str(args.task or "")
    print(json.dumps(classify_route(task_text), ensure_ascii=False))
