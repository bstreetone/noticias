"""Dashboard de noticias diario: recoge feeds, agrupa, puntúa, resume (Gemini) y escribe docs/index.html.

Solo librería estándar. Clave opcional: GEMINI_API_KEY (sin ella, resumen = extracto).
Uso: python generar.py
"""
import concurrent.futures as cf
import email.utils
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

RAIZ = Path(__file__).parent
UA = {"User-Agent": "Mozilla/5.0 (compatible; dashboard-noticias/1.0)"}
AHORA = datetime.now(timezone.utc)
MAX_EDAD_H = 48

STOP = set("""el la los las un una unos unas de del al y o u en con por para que se su sus es son fue ha han lo le les
a e ni no sí si como más pero sobre entre tras ante hasta desde este esta estos estas ese esa the of to in on for and a an is are
was were be by at as with from that this it its after over new says say will""".split())

# pestaña «Buenas noticias»: una sección en la página, tres bloques por dentro
BUENAS = {"bmundo": "Mundo", "bespana": "España", "bcanarias": "Canarias"}
# preselección de titulares positivos en los medios que ya se recogen (Gemini filtra después)
BUENA = re.compile(r"r[eé]cord|logra|consigue|pionero|recupera|salva|avance|mejora|descubr|premia|galardon|inaugura|solidari|"
                   r"por primera vez|curaci|esperanza|reduce|baja el paro", re.I)


def get(url, timeout=20, cab=None):
    req = urllib.request.Request(url, headers={**UA, **(cab or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fecha(txt):
    if not txt:
        return None
    txt = txt.strip()
    try:
        d = email.utils.parsedate_to_datetime(txt)
    except Exception:
        try:
            d = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def limpio(t):
    t = re.sub(r"<[^>]+>", " ", html.unescape(t or ""))
    return re.sub(r"\s+", " ", t).strip()


def texto(el, *nombres):
    for n in nombres:
        for h in el.iter():
            if h.tag.split("}")[-1] == n and (h.text or "").strip():
                return h.text
    return ""


def parsear(xml, f):
    """Devuelve lista de items de un RSS/Atom/RDF."""
    try:
        raiz = ET.fromstring(xml)
    except ET.ParseError:  # XML mal formado (p. ej. Motionographer): quita caracteres de control y & sueltos
        t = xml.decode("utf-8", "ignore")
        t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", t)
        t = re.sub(r"&(?!#?\w+;)", "&amp;", t)
        raiz = ET.fromstring(t.encode("utf-8"))
    out = []
    for it in raiz.iter():
        tag = it.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        titulo = limpio(texto(it, "title"))
        enlace = texto(it, "link")
        if not enlace:
            for h in it:
                if h.tag.split("}")[-1] == "link" and h.get("href"):
                    enlace = h.get("href")
                    break
        desc = limpio(texto(it, "description", "summary", "content", "encoded"))
        d = fecha(texto(it, "pubDate", "published", "updated", "date"))
        img = ""
        for h in it.iter():
            t = h.tag.split("}")[-1]
            if t in ("content", "thumbnail", "enclosure") and h.get("url") and (
                "image" in (h.get("type") or "image") or h.get("medium") == "image" or t == "thumbnail"):
                img = h.get("url")
                break
        if (f.get("gn") or f.get("q")) and " - " in titulo:  # Google News añade " - Medio"
            titulo = titulo.rsplit(" - ", 1)[0]
        if len(titulo) >= 20 and enlace:  # descarta títulos vacíos o de portada
            pts = re.search(r"Points:\s*(\d+)", desc)
            out.append({"titulo": titulo, "url": enlace.strip(), "extracto": desc[:600], "fecha": d,
                        "img": img, "fuente": f["id"], "medio": (f.get("medio_gn") and limpio(texto(it, "source"))) or f["n"], "nivel": f["nivel"],
                        "seccion": f["s"], "verif": bool(f.get("verif")),
                        "puntos": int(pts.group(1)) if pts else 0})
    return out


def url_fuente(f):
    if f.get("gn") or f.get("q"):
        q = urllib.parse.quote(f"site:{f['gn']} when:2d" if f.get("gn") else f"{f['q']} when:2d")
        lang = f.get("l", "es")
        gl, ceid = ("ES", "ES:es") if lang == "es" else ("US", "US:en")
        return f"https://news.google.com/rss/search?q={q}&hl={lang}&gl={gl}&ceid={ceid}"
    return f["u"]


def bajar(f):
    try:
        items = parsear(get(url_fuente(f)), f)
    except Exception as e:
        return f, [], str(e)[:60]
    edad = {"motion": 240, "curiosa": 240, "radar": 120, "bmundo": 96, "bespana": 240}.get(f["s"], MAX_EDAD_H)  # estas secciones publican menos
    items = [i for i in items if not i["fecha"] or AHORA - i["fecha"] < timedelta(hours=edad)]
    items.sort(key=lambda i: i["fecha"] or AHORA, reverse=True)
    return f, items[: f.get("max", 25)], None


TEMAS_GH = ["comfyui", "motion-graphics", "design-tools", "creative-coding", "3d", "ai-tools", "productivity",
            "windows", "desktop-app", "self-hosted", "browser-extension"]


# repos para trastear y para el flujo de trabajo creativo (sección Recursos)
TEMAS_RECURSOS = ["blender-addon", "after-effects", "davinci-resolve", "houdini", "touchdesigner", "esp32", "raspberry-pi",
                  "firmware", "android", "home-automation", "automation", "plugin"]


def github_radar(temas=None, seccion="radar"):
    """Repos de código abierto que suben, por temas útiles para un creativo (API pública; con GITHUB_TOKEN sube el límite)."""
    desde = (AHORA - timedelta(days=45)).strftime("%Y-%m-%d")
    cab = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        cab["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    out, vistos = [], set()
    for t in (temas or TEMAS_GH):
        q = urllib.parse.quote(f"topic:{t} created:>{desde} stars:>60")
        try:
            d = json.loads(get(f"https://api.github.com/search/repositories?q={q}&sort=stars&order=desc&per_page=6", cab=cab))
        except Exception:
            continue
        for r in d.get("items", []):
            if not r.get("description") or r["full_name"] in vistos:
                continue
            vistos.add(r["full_name"])
            out.append({"titulo": f"{r['full_name']}: {r['description']}"[:160], "url": r["html_url"],
                        "extracto": f"Repositorio de código abierto ({r.get('license') and r['license'].get('spdx_id') or 'licencia no indicada'}) "
                                    f"con {r['stargazers_count']} estrellas, tema {t}. {r['description']}",
                        "fecha": AHORA, "img": "", "fuente": "github", "medio": "GitHub", "nivel": "C",
                        "seccion": seccion, "verif": False, "puntos": r["stargazers_count"]})
    return out


# ---------- agrupar titulares del mismo hecho ----------
def tokens(t):
    t = re.sub(r"[^\w\s]", " ", t.lower())
    return {w for w in t.split() if len(w) > 3 and w not in STOP}


def agrupar(items):
    grupos = []
    for it in items:
        tk = tokens(it["titulo"])
        it["_tk"] = tk
        for g in grupos:
            comunes = tk & g["_tk"]
            jac = len(comunes) / max(1, len(tk | g["_tk"]))
            if (len(comunes) >= 3 and jac >= 0.3) or (len(comunes) >= 2 and jac >= 0.5):
                g["items"].append(it)
                g["_tk"] |= tk
                break
        else:
            grupos.append({"items": [it], "_tk": set(tk)})
    return grupos


# ---------- reglas de fiabilidad y alarma ----------
DESMIENTE = r"bulo|falso|desmiente|no es cierto|hoax|fake|engañ"
SECC_ALARMA = ("ia", "mundo", "espana", "canarias")


def alarma(texto, seccion):
    """0-3 por puntos: muertos y decisión oficial o impacto concreto suben; condicionales y atribuciones débiles bajan."""
    if seccion not in SECC_ALARMA:
        return 0
    t = texto.lower()
    p = 0
    if re.search(r"muert|fallec|asesin|v[ií]ctim|cad[aá]ver|naufrag|ahog|mata[nr]|killed|dead", t):
        p += 2
    if re.search(r"guerra|ataque|bombard|atentado|militar|misil|tiroteo|invasi[oó]n|secuestr|crisis", t):
        p += 1
    if re.search(r"aprueba|decreta|ordena|expuls|sanci[oó]n|prohíbe|prohibe|condena|sentencia|dimite|dimisi|detiene|detenid|arresta|cierra|investiga|acusa|imputa", t):
        p += 1
    if re.search(r"\d[\d.,]*\s*(millones|personas|euros|migrantes|refugiados|%|menores|heridos)|alerta (roja|naranja)|evacu|huelga|apag[oó]n|colapso|emergencia", t):
        p += 1
    if re.search(r"podr[ií]a|posible|supuest|presunt|plantea|estudia|rumor|según cnn|barajar|baraja|quiz[aá]", t):
        p -= 1
    return max(0, min(3, p))


def valorar(grupo, verificadores):
    fam = {i["fuente"] for i in grupo["items"] if i["nivel"] in "AB" and not i["verif"]}
    desm = any(
        v["_tk"] & grupo["_tk"] and len(v["_tk"] & grupo["_tk"]) >= 3 and re.search(DESMIENTE, v["titulo"].lower())
        for v in verificadores)
    if desm:
        return "desmentida"
    if len(fam) >= 2:
        return "confirmada"
    solo_c = all(i["nivel"] == "C" for i in grupo["items"])
    return "rumor" if solo_c else "una sola fuente"


def puntuar(g):
    fam = {i["fuente"] for i in g["items"]}
    mejor = max(g["items"], key=lambda i: (i["nivel"] != "C", i["fecha"] or AHORA))
    horas = (AHORA - (mejor["fecha"] or AHORA)).total_seconds() / 3600
    return (2 * len(fam) + max(0, 1.5 - horas / 24) + max(i["puntos"] for i in g["items"]) / 150
            + (0.5 if mejor["nivel"] == "A" else 0)), mejor


# ---------- imagen og:image ----------
def og_image(url):
    if "news.google.com" in url:
        return ""
    try:
        b = get(url, timeout=10, cab={"Range": "bytes=0-200000"}).decode("utf-8", "ignore")
    except Exception:
        return ""
    m = (re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', b)
         or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image', b))
    return html.unescape(m.group(1)) if m and m.group(1).startswith("http") else ""


# ---------- filtros de temas que no interesan ----------
DEPORTE = re.compile(r"f[uú]tbol|laliga|la liga\b|champions|real madrid|bar[cç]a\b|bar[cç]elona fc|atl[eé]tico de madrid|mourinho|baloncesto|\bnba\b|tenis|"
                     r"f[oó]rmula 1|\bf1\b|motogp|ciclis|olimp|\bgol(es)?\b|penalti|entrenador|premier league|copa del rey|selecci[oó]n espa|"
                     r"mundial de|nadal|alcaraz|football|soccer|\bnfl\b|cricket|rugby|golf\b|u\.d\. las palmas|ud las palmas|hurac[aá]n|"
                     r"\bboxeo|\bufc\b|balonmano|voleibol|jornada \d+", re.I)
FAMOSOS = re.compile(r"alfombra roja|famos[oa]|celebrity|premiere|estreno|pel[ií]cula|serie de|netflix|oscar|goya|grammy|reality|horóscopo|loter[ií]a", re.I)


def descartada(it):
    t = it["titulo"] + " " + it["url"]
    if it["titulo"].startswith("Good News in History"):
        return True
    if DEPORTE.search(t) or re.search(r"/(deportes|sport|futbol|football)/", it["url"]):
        return True
    return it["seccion"] in ("mundo", "espana", "canarias", "bespana", "bcanarias") and bool(FAMOSOS.search(it["titulo"]))


# ---------- selección y resumen con Gemini (capa gratuita) ----------
def gemini(cands, cupos, perfil, extra=""):
    """Una sola llamada: elige las noticias que encajan con el perfil y las resume. Devuelve {id: {titulo, resumen}} en orden."""
    clave = os.environ.get("GEMINI_API_KEY")
    if not clave or not cands:
        return {}
    modelo = os.environ.get("GEMINI_MODEL", "")
    prompt = (
        "Eres el editor de un resumen diario de noticias para UNA persona concreta. PERFIL:\n" + perfil +
        "\n\nTe paso candidatas por sección con su id. Elige, por sección, hasta el cupo indicado, SOLO las que de verdad "
        "le interesan a esa persona y son importantes hoy; DEVUELVE EXACTAMENTE el cupo de cada sección (o todas las candidatas si hay menos) y aplica el criterio solo para ordenar y descartar lo claramente irrelevante (Canarias, Motion y Para curiosear nunca deben quedarse con menos de 3 si hay material); solo deja huecos si lo que hay es claramente irrelevante o trivial. "
        "Descarta deportes, famosos, opinión, sucesos morbosos y clickbait. Si dos candidatas de secciones distintas tratan el "
        "mismo hecho, queda solo en la sección más adecuada. Ordénalas de más a menos interesante dentro de cada sección. "
        "CRITERIO en MUNDO y ESPAÑA: manda la repercusión (lo que abriría portadas hoy: guerras, elecciones, gobierno, Congreso, tribunales, economía, "
        "decisiones de EE. UU., China y la UE) y, además, los temas de la persona aunque pesen menos. En ESPAÑA pesa más la política (Gobierno, Congreso, partidos, tribunales, economía) que los sucesos; no rellenes con ciencia, tecnología o noticias de otros países si hay política. Cubre siempre que haya material: "
        "Ucrania/Rusia, Oriente Medio, EE. UU./China/UE, Gobierno-Congreso-partidos y economía; no repitas el mismo hecho dos veces. "
        "Para cada elegida devuelve {\"id\":..,\"titulo\":..,\"resumen\":..,\"alarma\":0-3}: título en español claro (traduce si hace falta, "
        "máx. 100 caracteres, directo, sin sensacionalismo) y resumen de 2-3 frases con solo hechos del texto dado, sin adjetivos "
        "ni opinión, sin inventar. \"alarma\" (solo en ia, mundo, espana y canarias; 0 en el resto) mide la gravedad para la gente: 0 = normal, 1 = relevante, 2 = grave (decisión oficial importante, conflicto, crisis, daños), 3 = muy grave (muertes, ataque, emergencia, riesgo inmediato); no la subas por dramatismo del titular. Responde SOLO con un array JSON." + extra + "\n\nCUPOS: " + json.dumps(cupos) +
        "\n\nCANDIDATAS: " + json.dumps(cands, ensure_ascii=False))
    cuerpo = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                         "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2}}).encode()
    cand = [modelo] if modelo else []
    try:  # los nombres fijos de modelo caducan: se descubren con la clave
        lst = json.loads(get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                             cab={"x-goog-api-key": clave}))["models"]
        fl = [m["name"].split("/")[-1] for m in lst
              if "generateContent" in m.get("supportedGenerationMethods", []) and "flash" in m["name"]]
        est = sorted((m for m in fl if re.fullmatch(r"gemini-\d+(\.\d+)?-flash", m)),
                     key=lambda m: float(re.search(r"(\d+(?:\.\d+)?)", m).group(1)), reverse=True)
        print("Modelos flash:", est[:5])
        cand = [m for m in fl if m == modelo] + est + ["gemini-flash-latest"]
    except Exception as e:
        print("No pude listar modelos:", str(e)[:100])
    for m in [x for x in cand[:6] for _ in (0, 1)]:  # cada modelo se prueba dos veces (503 = saturado, suele pasar en minutos)
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent", data=cuerpo,
                headers={"Content-Type": "application/json", "x-goog-api-key": clave})
            r = json.loads(urllib.request.urlopen(req, timeout=170).read())
            arr = json.loads(r["candidates"][0]["content"]["parts"][0]["text"])
            print(f"Gemini OK ({m}): {len(arr)} elegidas de {len(cands)}")
            return {str(x["id"]): x for x in arr}
        except Exception as e:
            print(f"Gemini {m} falló: {str(e)[:100]}")
            time.sleep(20)
    return {}


# ---------- principal ----------
def main():
    cfg = json.loads((RAIZ / "fuentes.json").read_text(encoding="utf-8"))
    todos, estado = [], {}
    with cf.ThreadPoolExecutor(8) as ex:
        for f, items, err in ex.map(bajar, [f for f in cfg["fuentes"] if not f.get("off")]):
            if f.get("opcional") and not items:
                continue  # Reddit bloquea los servidores: se ignora sin avisar en la página
            estado[f["n"]] = len(items) if not err else f"FALLA {err}"
            todos += items
    todos += github_radar()
    todos += github_radar(TEMAS_RECURSOS, "curiosa")
    print("Fuentes:", estado)

    todos += [{**i, "seccion": "b" + i["seccion"]} for i in todos
              if i["seccion"] in ("espana", "canarias") and not i["verif"] and BUENA.search(i["titulo"])]

    verifs = [i for i in todos if i["verif"]]
    for v in verifs:
        v["_tk"] = tokens(v["titulo"])
    descartadas = [i for i in todos if descartada(i)]
    print(f"Filtradas por tema (deporte, famosos): {len(descartadas)}")
    todos = [i for i in todos if not descartada(i)]

    # candidatas por sección (las mejores por popularidad/recencia); Gemini elige por perfil
    grupos_sec, cands = {}, []
    for sec in cfg["cupos"]:
        grupos = agrupar([i for i in todos if i["seccion"] == sec and not i["verif"]])
        pun = sorted(((puntuar(g), g) for g in grupos), key=lambda x: -x[0][0])
        lista, usados = [], {}
        for (p, mejor), g in pun:
            if usados.get(mejor["fuente"], 0) >= (8 if sec in BUENAS else 4 if sec in ("mundo", "espana") else 3):
                continue
            usados[mejor["fuente"]] = usados.get(mejor["fuente"], 0) + 1
            lista.append((mejor, g))
            if len(lista) >= (20 if sec in BUENAS else max(10, cfg["cupos"][sec] * (3 if sec in ("mundo", "espana") else 2))):  # el doble del cupo para que Gemini tenga de dónde elegir
                break
        for k, (mejor, g) in enumerate(lista):
            cid = f"{sec}{k}"
            grupos_sec[cid] = (mejor, g)
            cands.append({"id": cid, "seccion": sec, "titulo": mejor["titulo"], "texto": mejor["extracto"][:200],
                          "medios": len({i["fuente"] for i in g["items"]})})

    print("Candidatas por sección:", {s: sum(1 for c in cands if c["seccion"] == s) for s in cfg["cupos"]})
    # tres llamadas en paralelo (política, el resto y buenas noticias): más rápidas y Gemini rellena mejor los cupos
    partes = [("mundo", "espana"), ("ia", "canarias", "motion", "curiosa", "radar"), tuple(BUENAS)]
    extra_buenas = (" EXCEPCIÓN para las secciones bmundo, bespana y bcanarias (BUENAS NOTICIAS), que manda sobre lo anterior: "
                    "elige SOLO hechos ya ocurridos que sean claramente buenos para la gente o el planeta (ciencia, salud, medio "
                    "ambiente, derechos, economía, cultura, solidaridad). Fuera promesas, anuncios políticos, publicidad, premios de "
                    "empresa, loterías, sucesos y malas noticias con un lado amable. bespana: solo de España; bcanarias: solo de "
                    "Canarias. No hace falta llenar el cupo: es mejor dejar huecos que colar algo dudoso.")
    def llamar(secs):
        return gemini([c for c in cands if c["seccion"] in secs], {k: cfg["cupos"][k] for k in secs}, cfg["perfil"], extra_buenas if secs[0] in BUENAS else "")
    res = {}
    with cf.ThreadPoolExecutor(2) as ex:  # buenas va detrás: tres a la vez saturan Gemini
        for parte in ex.map(llamar, partes):
            res.update(parte)
    elegidas = []
    for sec, cupo in cfg["cupos"].items():
        ids = [c["id"] for c in cands if c["seccion"] == sec]
        # si la llamada de Gemini de esta sección falló, van las mejores sin resumir (nunca sección vacía)
        orden = [i for i in res if i in ids][:cupo]
        if sec in BUENAS:  # sin Gemini solo pasan las fuentes especializadas; si respondió, un bloque vacío se respeta
            if not any(k.startswith(tuple(BUENAS)) for k in res):
                orden = [i for i in ids if grupos_sec[i][0]["fuente"].startswith("bn_")][:cupo]
        else:
            orden = orden or ids[:cupo]
        for n, cid in enumerate(orden):
            mejor, g = grupos_sec[cid]
            versiones, vistos = [], set()
            for i in sorted(g["items"], key=lambda i: i["nivel"]):
                if i["fuente"] not in vistos:
                    vistos.add(i["fuente"])
                    ext_v = i["extracto"] if not i["extracto"].lower().startswith(i["titulo"].lower()[:30]) else ""  # GN repite el título
                    versiones.append({"medio": i["medio"], "titulo": i["titulo"], "url": i["url"], "nivel": i["nivel"],
                                      "resumen": ext_v[:260]})
            r = res.get(cid)
            ext = mejor["extracto"]
            elegidas.append({"id": cid, "seccion": sec, "titulo": mejor["titulo"], "url": mejor["url"],
                             "medio": mejor["medio"], "nivel": mejor["nivel"], "img": mejor["img"],
                             "fiab": valorar(g, verifs), "alarma": 0,
                             "versiones": versiones, "destacada": n == 0 and sec not in ("bespana", "bcanarias"),
                             "denso": n >= 3 and sec in ("ia", "mundo", "espana", "canarias"),
                             "titulo_es": (r or {}).get("titulo") or mejor["titulo"],
                             "resumen": (r or {}).get("resumen") or (ext[:260] + ("…" if len(ext) > 260 else "")),
                             "con_modelo": bool(r)})

    for e in elegidas:
        g_al = (res.get(e["id"]) or {}).get("alarma")
        e["alarma"] = max(0, min(3, int(g_al))) if isinstance(g_al, (int, float)) and e["seccion"] in SECC_ALARMA \
            else alarma(e["titulo_es"] + " " + e["resumen"], e["seccion"])
    # mismo hecho en dos secciones (titulares ya en español): se queda el primero
    unicas, tks = [], []
    for e in elegidas:
        tk = tokens(e["titulo_es"])
        if any(len(tk & t) >= 3 and len(tk & t) / len(tk | t) >= 0.3 for t in tks):
            continue
        tks.append(tk)
        unicas.append(e)
    elegidas = unicas

    # foto de cada noticia (la de la fuente o su og:image); sin foto, la tarjeta usa su color
    def poner_img(e):
        if not e["img"] and not e["denso"]:  # las tarjetas densas van sin foto
            e["img"] = og_image(e["url"])
    with cf.ThreadPoolExecutor(8) as ex:
        list(ex.map(poner_img, elegidas))

    (RAIZ / "docs").mkdir(exist_ok=True)
    datos = {"generado": AHORA.isoformat(), "estado_fuentes": estado, "noticias": elegidas}
    (RAIZ / "docs" / "data.json").write_text(json.dumps(datos, ensure_ascii=False, indent=1), encoding="utf-8")
    (RAIZ / "docs" / "index.html").write_text(pagina(datos, cfg), encoding="utf-8")
    print(f"{len(elegidas)} noticias escritas")


# ---------- página ----------
ETQ_FIAB = {"confirmada": "Confirmada", "una sola fuente": "Una sola fuente", "rumor": "Rumor", "desmentida": "Desmentida"}
MESES = "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split()
DIAS = "lunes martes miércoles jueves viernes sábado domingo".split()
COLOR = {"ia": "#d7f23a", "mundo": "#ff6a3d", "espana": "#ffd23f", "canarias": "#57d6c8", "motion": "#c6a8ff",
         "curiosa": "#8ec5ff", "radar": "#ff9ec7", "buenas": "#8fe388"}
SIGLA = {"ia": "IA", "mundo": "MUNDO", "espana": "ESPAÑA", "canarias": "CANARIAS", "motion": "MOTION", "radar": "RADAR"}


def tarjeta(e, num):
    esc = html.escape
    img = (f'<a class="foto" href="{esc(e["url"])}" target="_blank" rel="noopener">'
           f'<img src="{esc(e["img"])}" alt="" loading="lazy" referrerpolicy="no-referrer" '
           f'onerror="this.closest(\'.card\').classList.add(\'sinfoto\');this.parentNode.remove()"></a>') if e["img"] and not e["denso"] else ""
    ver = ""
    if len(e["versiones"]) > 1:
        if e["seccion"] in ("mundo", "espana", "canarias"):  # chips que cambian titular y resumen por los de cada medio
            orig = {"medio": "Resumen IA", "titulo": e["titulo_es"], "url": e["url"], "resumen": e["resumen"]}
            bt = "".join(
                f'<button class="chip vm{" on" if k == 0 else ""}" data-t="{esc(v["titulo"], quote=True)}" data-u="{esc(v["url"], quote=True)}" '
                f'data-r="{esc(v["resumen"] or "Este medio no da extracto: pulsa el titular para leerlo.", quote=True)}">{esc(v["medio"])}</button>'
                for k, v in enumerate([orig] + e["versiones"]))
            ver = f'<div class="medios" data-vm><span class="etq">Cómo lo cuenta:</span>{bt}</div>'
        else:
            ver = '<div class="medios">' + "".join(
                f'<a class="chip" href="{esc(v["url"])}" target="_blank" rel="noopener" title="{esc(v["titulo"])}">'
                f'{esc(v["medio"])}</a>' for v in e["versiones"]) + "</div>"
    copiar = esc(f'{e["titulo_es"]}\n{e["url"]}\n{e["resumen"]}', quote=True)
    puntos = "●" * e["alarma"] + "○" * (3 - e["alarma"])
    modelo = "" if e["con_modelo"] else '<span class="chip suave" title="Sin resumen del modelo: extracto del medio">extracto</span>'
    alarma_chip = (f'<span class="chip al a{e["alarma"]}" title="Nivel de alarma 0-3">alarma {e["alarma"]}/3 <i>{puntos}</i></span>'
                   if e["seccion"] in SECC_ALARMA and e["alarma"] else "")
    cls = "card" + (" hero" if e["destacada"] else "") + (" denso" if e["denso"] else "") + ("" if e["img"] else " sinfoto")
    return f'''<article class="{cls}">{img}
<div class="cuerpo"><div class="meta"><span class="num">/{num:03d}</span>
<span class="chip niv{e["nivel"]}" title="Nivel de fuente">{esc(e["medio"])} · {e["nivel"]}</span>
<span class="chip fi {e["fiab"].replace(" ", "-")}">{ETQ_FIAB[e["fiab"]]}</span>
{alarma_chip}{modelo}</div>
<h3><a href="{esc(e["url"])}" target="_blank" rel="noopener">{esc(e["titulo_es"])}</a></h3>
<p>{esc(e["resumen"])}</p>{ver}
<button class="chip btn" data-copiar="{copiar}" title="Copiar para revisar con Claude" aria-label="Copiar para revisar con Claude"><svg viewBox="0 0 24 24" width="15" height="15" fill="currentColor" aria-hidden="true"><path d="M10 3l1.9 5.1L17 10l-5.1 1.9L10 17l-1.9-5.1L3 10l5.1-1.9z"/><circle cx="18.5" cy="17.5" r="2"/></svg></button></div></article>'''


def pagina(datos, cfg):
    g = datetime.fromisoformat(datos["generado"]).astimezone(timezone.utc)
    palabras = sum(len((e["titulo_es"] + " " + e["resumen"]).split()) for e in datos["noticias"])
    secs, num = "", 0
    for sec, nombre in cfg["secciones"].items():
        bloques = tuple(BUENAS) if sec == "buenas" else (sec,)
        es = [e for b in bloques for e in datos["noticias"] if e["seccion"] == b]
        if not es:
            continue
        cards, bloque = "", ""
        for e in es:
            num += 1
            if sec == "buenas" and e["seccion"] != bloque:
                bloque = e["seccion"]
                cards += f'<h4 class="sub">{BUENAS[bloque]}</h4>'
            cards += tarjeta(e, num)
        secs += (f'<section id="{sec}" data-sec="{sec}"><header class="sh"><h2>{html.escape(nombre)}</h2>'
                 f'<span class="cnt">{len(es):02d}</span></header><div class="rejilla">{cards}</div></section>')
    filtros = '<button class="tab on" data-f="todas">Todas</button>' + "".join(
        f'<button class="tab" data-f="{s}" style="--c:{COLOR[s]}">{n}</button>' for s, n in cfg["secciones"].items()
        if any(e["seccion"] == s or (s == "buenas" and e["seccion"] in BUENAS) for e in datos["noticias"]))
    caidas = [k for k, v in datos["estado_fuentes"].items() if not isinstance(v, int) or v == 0]
    nota = f'<p class="nota">Fuentes sin respuesta hoy: {html.escape(", ".join(caidas))}.</p>' if caidas else ""
    d = {"{{DIA}}": f"{DIAS[g.weekday()]}", "{{FECHA}}": f"{g.day} {MESES[g.month-1]} {g.year}",
         "{{MIN}}": str(max(5, round(palabras / 160))), "{{N}}": str(len(datos["noticias"])), "{{FILTROS}}": filtros,
         "{{SECCIONES}}": secs, "{{NOTA}}": nota, "{{HORA}}": g.strftime("%H:%M UTC")}
    out = PLANTILLA
    for k, v in d.items():
        out = out.replace(k, v)
    return out


PLANTILLA = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Noticias · {{DIA}} {{FECHA}}</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter+Tight:wght@500;600;700&family=IBM+Plex+Mono:wght@400;500&family=Inter:wght@400;500&display=swap" rel="stylesheet">
<style>
:root{--paper:#f6f4ee;--ink:#111;--mu:#77726a;--line:rgba(17,17,17,.14);--ma:#b3261e}
@media(prefers-color-scheme:dark){:root{--paper:#131211;--ink:#efebe1;--mu:#9a9486;--line:rgba(239,235,225,.16);--ma:#ff7a6b}}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.6 Inter,system-ui,sans-serif;-webkit-font-smoothing:antialiased}
.wrap{max-width:1180px;margin:0 auto;padding:0 28px}
.top{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;font:400 12px "IBM Plex Mono",monospace;letter-spacing:.04em;text-transform:uppercase;color:var(--mu);padding:22px 0}
.mast{padding:46px 0 34px;border-bottom:1px solid var(--ink)}
.mast h1{margin:0;font:700 clamp(54px,11vw,150px)/.9 "Inter Tight",Inter,sans-serif;letter-spacing:-.045em;text-transform:uppercase}
.mast .row{display:flex;justify-content:space-between;gap:14px;flex-wrap:wrap;margin-top:26px;font:400 12px "IBM Plex Mono",monospace;text-transform:uppercase;letter-spacing:.05em;color:var(--mu)}
nav{position:sticky;top:0;z-index:9;background:var(--paper);display:flex;flex-wrap:wrap;gap:8px;padding:16px 0;border-bottom:1px solid var(--line)}
.tab{font:500 12px "IBM Plex Mono",monospace;text-transform:uppercase;letter-spacing:.04em;background:transparent;color:var(--ink);border:1px solid var(--line);border-radius:999px;padding:6px 15px;cursor:pointer}
.tab:hover,.tab.on{background:var(--c,#d7f23a);color:#111;border-color:#111}
.sh{display:flex;justify-content:space-between;align-items:baseline;margin:96px 0 10px}
.sh h2{margin:0;font:700 clamp(34px,5.5vw,72px)/1 "Inter Tight",Inter,sans-serif;letter-spacing:-.035em;text-transform:uppercase}
.cnt{font:400 12px "IBM Plex Mono",monospace;color:var(--mu)}
.rejilla{display:grid;grid-template-columns:repeat(auto-fill,minmax(460px,1fr));gap:0 56px}
.sub{grid-column:1/-1;margin:34px 0 12px;font:500 13px "IBM Plex Mono",monospace;text-transform:uppercase;letter-spacing:.08em;color:var(--mu)}
.card{border-top:1px solid var(--ink);padding:26px 0 38px;display:grid;grid-template-columns:1fr 148px;gap:0 26px;align-content:start}
.card.sinfoto{grid-template-columns:1fr}
.card.hero{grid-column:1/-1;grid-template-columns:1.2fr 1fr;gap:0 48px;padding:34px 0 56px}
.card.hero.sinfoto{grid-template-columns:1fr}
.foto{grid-column:2;grid-row:1;display:block;aspect-ratio:1/1;background:var(--line);overflow:hidden;align-self:start}
.card.hero .foto{grid-column:1;aspect-ratio:4/3}.card.hero .cuerpo{grid-column:2}
.foto img{width:100%;height:100%;object-fit:cover;display:block;transition:opacity .3s}.foto:hover img{opacity:.85}
.cuerpo{grid-column:1;grid-row:1;display:flex;flex-direction:column;gap:12px}
.card.sinfoto .cuerpo{grid-column:1}
.meta{display:flex;flex-wrap:wrap;gap:4px 12px;align-items:center;font:400 11px "IBM Plex Mono",monospace;text-transform:uppercase;letter-spacing:.04em;color:var(--mu)}
.num{color:var(--ink)}
.chip{display:inline;border:0;padding:0;font:inherit;color:inherit;background:none;text-decoration:none;letter-spacing:inherit;text-transform:inherit}
.chip i{font-style:normal;letter-spacing:2px}.suave{opacity:.6}
.fi.desmentida,.al.a2,.al.a3{color:var(--ma)}.al.a3 i,.al.a2 i{color:var(--ma)}
h3{margin:0;font:500 clamp(22px,2.1vw,28px)/1.22 "Inter Tight",Inter,sans-serif;letter-spacing:-.018em}
.hero h3{font-size:clamp(32px,4vw,54px);line-height:1.08;font-weight:600;letter-spacing:-.03em}
h3 a{color:inherit;text-decoration:none}
h3 a:hover{text-decoration:underline;text-decoration-thickness:1px;text-underline-offset:5px}
.card p{margin:0;color:var(--ink);opacity:.72;font-size:15px;max-width:60ch}.hero p{font-size:18px}
.card.denso h3{font-size:clamp(19px,1.7vw,23px)}.card.denso{padding:22px 0 30px}
.medios{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center}
.etq{font:400 11px "IBM Plex Mono",monospace;text-transform:uppercase;color:var(--mu)}
.vm{font:400 11px "IBM Plex Mono",monospace;text-transform:uppercase;letter-spacing:.04em;cursor:pointer;background:none;border:0;border-bottom:1px solid transparent;padding:0;color:var(--mu)}
.vm:hover{color:var(--ink)}.vm.on{color:var(--ink);border-bottom-color:var(--ink)}
.btn{font:400 11px "IBM Plex Mono",monospace;text-transform:uppercase;letter-spacing:.04em;cursor:pointer;margin-top:4px;align-self:flex-start;color:var(--mu);border-bottom:1px solid var(--line)!important}
.btn:hover{color:var(--ink)}
.nota,footer{font:400 12px "IBM Plex Mono",monospace;color:var(--mu);margin:60px 0 0}
footer{padding:20px 0 70px;border-top:1px solid var(--ink)}
@media(max-width:700px){.wrap{padding:0 18px}.rejilla{grid-template-columns:1fr}.card{grid-template-columns:1fr 104px;gap:0 16px}.card.hero{grid-template-columns:1fr}.card.hero .foto,.card.hero .cuerpo{grid-column:1}.card.hero .foto{grid-row:1;margin-bottom:18px}.card.hero .cuerpo{grid-row:2}}
</style></head><body><div class="wrap">
<div class="top"><span>Edición diaria · sin paja</span><span>{{DIA}} {{FECHA}}</span><span>~{{MIN}} min de lectura</span></div>
<div class="mast"><h1>Noticias<br>del día</h1>
<div class="row"><span>{{N}} historias filtradas para ti</span><span>Generado {{HORA}}</span></div></div>
<nav>{{FILTROS}}</nav>
<main>{{SECCIONES}}{{NOTA}}</main>
<footer><span>A = agencias, públicos, oficiales · B = prensa seria · C = Reddit/HN/GitHub (detectan, no confirman). «Confirmada» = 2+ fuentes A/B independientes. Alarma 0-3 por reglas.</span></footer>
</div>
<script>
document.addEventListener('click',e=>{
 const v=e.target.closest('.vm');
 if(v){const c=v.closest('.card'),a=c.querySelector('h3 a');
  a.textContent=v.dataset.t;a.href=v.dataset.u;c.querySelector('.cuerpo>p').textContent=v.dataset.r;
  v.parentNode.querySelectorAll('.vm').forEach(x=>x.classList.toggle('on',x===v));return}
 const b=e.target.closest('[data-copiar]');
 if(b){navigator.clipboard.writeText(b.dataset.copiar);const t=b.innerHTML;b.textContent='Copiado ✓';setTimeout(()=>b.innerHTML=t,1500)}
 const f=e.target.closest('[data-f]');
 if(f){document.querySelectorAll('[data-f]').forEach(x=>x.classList.toggle('on',x===f));
  document.querySelectorAll('section[data-sec]').forEach(s=>s.hidden=f.dataset.f!=='todas'&&s.dataset.sec!==f.dataset.f);scrollTo({top:0})}
});
</script></body></html>"""

if __name__ == "__main__":
    main()
