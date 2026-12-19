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
        if f.get("gn") and " - " in titulo:  # Google News añade " - Medio"
            titulo = titulo.rsplit(" - ", 1)[0]
        if len(titulo) >= 20 and enlace:  # descarta títulos vacíos o de portada
            pts = re.search(r"Points:\s*(\d+)", desc)
            out.append({"titulo": titulo, "url": enlace.strip(), "extracto": desc[:600], "fecha": d,
                        "img": img, "fuente": f["id"], "medio": f["n"], "nivel": f["nivel"],
                        "seccion": f["s"], "verif": bool(f.get("verif")),
                        "puntos": int(pts.group(1)) if pts else 0})
    return out


def url_fuente(f):
    if f.get("gn"):
        q = urllib.parse.quote(f"site:{f['gn']} when:2d")
        lang = f.get("l", "es")
        gl, ceid = ("ES", "ES:es") if lang == "es" else ("US", "US:en")
        return f"https://news.google.com/rss/search?q={q}&hl={lang}&gl={gl}&ceid={ceid}"
    return f["u"]


def bajar(f):
    try:
        items = parsear(get(url_fuente(f)), f)
    except Exception as e:
        return f, [], str(e)[:60]
    edad = 240 if f["s"] == "motion" else MAX_EDAD_H  # motion publica poco: 10 días
    items = [i for i in items if not i["fecha"] or AHORA - i["fecha"] < timedelta(hours=edad)]
    items.sort(key=lambda i: i["fecha"] or AHORA, reverse=True)
    return f, items[: f.get("max", 25)], None


def github_radar():
    """Repos nuevos que suben (API pública; con GITHUB_TOKEN sube el límite)."""
    desde = (AHORA - timedelta(days=7)).strftime("%Y-%m-%d")
    cab = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        cab["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    q = urllib.parse.quote(f"created:>{desde} stars:>200")
    try:
        d = json.loads(get(f"https://api.github.com/search/repositories?q={q}&sort=stars&order=desc&per_page=15", cab=cab))
    except Exception:
        return []
    out = []
    for r in d.get("items", []):
        if not r.get("description"):
            continue
        out.append({"titulo": f"{r['full_name']}: {r['description']}"[:160], "url": r["html_url"],
                    "extracto": f"Repositorio nuevo con {r['stargazers_count']} estrellas en menos de una semana. {r['description']}",
                    "fecha": AHORA, "img": "", "fuente": "github", "medio": "GitHub", "nivel": "C",
                    "seccion": "radar", "verif": False, "puntos": r["stargazers_count"]})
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
            if len(comunes) >= 3 and len(comunes) / max(1, len(tk | g["_tk"])) >= 0.3:
                g["items"].append(it)
                g["_tk"] |= tk
                break
        else:
            grupos.append({"items": [it], "_tk": set(tk)})
    return grupos


# ---------- reglas de fiabilidad y alarma ----------
ALARMA_SUBE = r"sentenc|prison|c[aá]rcel|muert|fallec|asesin|ataque|atentado|guerra|explosi|terremoto|tsunami|alerta (roja|naranja)|evacu|huelga|dimisi|aprueba|aprobad|decreta|ley |sentencia|condena|killed|dead|death|attack|war|strike|approves|signs|bans|ban |ruling|sanction|recall|breach|hack"
ALARMA_BAJA = r"podr[ií]a|quiz[aá]|rumor|filtra|according to|could|might|may |reportedly|shocking|incre[ií]ble|bomba|brutal"
DESMIENTE = r"bulo|falso|desmiente|no es cierto|hoax|fake|engañ"


def alarma(titulo, extracto, seccion):
    if seccion in ("motion", "radar"):
        return 0
    t = (titulo + " " + extracto).lower()
    n = min(3, len(re.findall(ALARMA_SUBE, t)))
    n -= 1 if re.search(ALARMA_BAJA, t) else 0
    if re.search(r"muert|fallec|killed|dead|death|terremoto|tsunami|atentado|attack", t):
        n = max(n, 2)
    return max(0, min(3, n))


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


# ---------- resumen con Gemini (capa gratuita) ----------
def gemini(pedido):
    clave = os.environ.get("GEMINI_API_KEY")
    if not clave or not pedido:
        return {}
    modelo = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    prompt = ("Eres editor de un resumen diario de noticias en español. Para cada elemento devuelve un JSON "
              "{\"id\":..,\"titulo\":..,\"resumen\":..}: título en español claro (traduce si está en inglés, "
              "máx. 110 caracteres, sin sensacionalismo) y resumen de 2-3 frases, solo hechos del texto dado, sin adjetivos "
              "ni opinión, sin inventar. Responde SOLO con un array JSON.\n\n" + json.dumps(pedido, ensure_ascii=False))
    cuerpo = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                         "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2}}).encode()
    # modelos disponibles hoy con esa clave: los nombres fijos caducan, así que se descubren
    cand = [modelo]
    try:
        lst = json.loads(get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                             cab={"x-goog-api-key": clave}))["models"]
        fl = [m["name"].split("/")[-1] for m in lst
              if "generateContent" in m.get("supportedGenerationMethods", []) and "flash" in m["name"]
              and not any(x in m["name"] for x in ("lite", "image", "tts", "live", "audio", "thinking", "exp"))]
        print("Modelos flash disponibles:", fl)
        est = sorted((m for m in fl if re.fullmatch(r"gemini-\d+(\.\d+)?-flash", m)),
                     key=lambda m: float(re.search(r"(\d+(?:\.\d+)?)", m).group(1)), reverse=True)
        cand = [m for m in fl if m == modelo] + est + ["gemini-flash-latest"]
    except Exception as e:
        print("No pude listar modelos:", str(e)[:100])
    for m in cand[:6]:
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent", data=cuerpo,
                headers={"Content-Type": "application/json", "x-goog-api-key": clave})
            r = json.loads(urllib.request.urlopen(req, timeout=70).read())
            arr = json.loads(r["candidates"][0]["content"]["parts"][0]["text"])
            print(f"Gemini OK ({m}): {len(arr)} resúmenes")
            return {str(x["id"]): x for x in arr}
        except Exception as e:
            print(f"Gemini {m} falló: {str(e)[:100]}")
    return {}


# ---------- principal ----------
def main():
    cfg = json.loads((RAIZ / "fuentes.json").read_text(encoding="utf-8"))
    fuentes = cfg["fuentes"]
    todos, estado = [], {}
    with cf.ThreadPoolExecutor(8) as ex:
        for f, items, err in ex.map(bajar, fuentes):
            if f.get("opcional") and not items:
                continue  # Reddit bloquea los servidores: se ignora sin avisar en la página
            estado[f["n"]] = len(items) if not err else f"FALLA {err}"
            todos += items
    todos += github_radar()
    print("Fuentes:", {k: v for k, v in estado.items()})

    verifs = [i for i in todos if i["verif"]]
    for v in verifs:
        v["_tk"] = tokens(v["titulo"])
    elegidas, vistas_tk = [], []
    for sec, cupo in cfg["cupos"].items():
        pool = [i for i in todos if i["seccion"] == sec and not i["verif"]]
        grupos = agrupar(pool)
        pun = sorted(((puntuar(g), g) for g in grupos), key=lambda x: -x[0][0])
        usados_medio = {}
        n = 0
        for (p, mejor), g in pun:
            if n >= cupo:
                break
            if any(len(g["_tk"] & t) >= 3 and len(g["_tk"] & t) / len(g["_tk"] | t) >= 0.3 for t in vistas_tk):
                continue  # mismo hecho ya elegido en otra sección
            if usados_medio.get(mejor["fuente"], 0) >= (2 if sec != "espana" else 3):
                continue
            usados_medio[mejor["fuente"]] = usados_medio.get(mejor["fuente"], 0) + 1
            versiones, vistos = [], set()
            for i in sorted(g["items"], key=lambda i: i["nivel"]):
                if i["fuente"] not in vistos:
                    vistos.add(i["fuente"])
                    versiones.append({"medio": i["medio"], "titulo": i["titulo"], "url": i["url"], "nivel": i["nivel"]})
            vistas_tk.append(g["_tk"])
            elegidas.append({"id": f"{sec}{n}", "seccion": sec, "titulo": mejor["titulo"], "url": mejor["url"],
                             "extracto": mejor["extracto"], "medio": mejor["medio"], "nivel": mejor["nivel"],
                             "img": mejor["img"], "fiab": valorar(g, verifs),
                             "alarma": alarma(mejor["titulo"], mejor["extracto"], sec), "versiones": versiones,
                             "destacada": n == 0 or (sec == "espana" and False)})
            n += 1

    # imagen: solo destacadas (una por sección)
    for e in elegidas:
        if e["destacada"] and not e["img"]:
            e["img"] = og_image(e["url"])
        if not e["destacada"]:
            e["img"] = ""

    res = gemini([{"id": e["id"], "seccion": e["seccion"], "titulo": e["titulo"], "texto": e["extracto"]}
                  for e in elegidas])
    for e in elegidas:
        r = res.get(e["id"])
        e["resumen"] = (r or {}).get("resumen") or (e["extracto"][:260] + ("…" if len(e["extracto"]) > 260 else ""))
        e["titulo_es"] = (r or {}).get("titulo") or e["titulo"]
        e["con_modelo"] = bool(r)

    (RAIZ / "docs").mkdir(exist_ok=True)
    datos = {"generado": AHORA.isoformat(), "estado_fuentes": estado, "noticias": elegidas}
    (RAIZ / "docs" / "data.json").write_text(json.dumps(datos, ensure_ascii=False, indent=1), encoding="utf-8")
    (RAIZ / "docs" / "index.html").write_text(pagina(datos, cfg), encoding="utf-8")
    print(f"{len(elegidas)} noticias escritas")


# ---------- página ----------
ETQ_FIAB = {"confirmada": "Confirmada", "una sola fuente": "Una sola fuente", "rumor": "Rumor", "desmentida": "Desmentida"}
MESES = "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split()
DIAS = "lunes martes miércoles jueves viernes sábado domingo".split()


def tarjeta(e):
    esc = html.escape
    t = esc(e["titulo_es"])
    img = (f'<a class="foto" href="{esc(e["url"])}" target="_blank" rel="noopener">'
           f'<img src="{esc(e["img"])}" alt="" loading="lazy" referrerpolicy="no-referrer" '
           f'onerror="this.parentNode.remove()"></a>') if e["img"] else ""
    ver = ""
    if len(e["versiones"]) > 1:
        bt = "".join(f'<a class="chip" href="{esc(v["url"])}" target="_blank" rel="noopener" title="{esc(v["titulo"])}">'
                     f'{esc(v["medio"])}</a>' for v in e["versiones"])
        if e["seccion"] == "espana":
            lis = "".join(f'<li><b>{esc(v["medio"])}</b> <a href="{esc(v["url"])}" target="_blank" rel="noopener">'
                          f'{esc(v["titulo"])}</a></li>' for v in e["versiones"])
            ver = (f'<details class="ver"><summary class="chip">Cómo lo cuenta cada medio</summary><ul>{lis}</ul></details>')
        else:
            ver = f'<div class="medios">{bt}</div>'
    copiar = esc(f'{e["titulo_es"]}\n{e["url"]}\n{e["resumen"]}', quote=True)
    alarma = "●" * e["alarma"] + "○" * (3 - e["alarma"])
    ia = "" if e["con_modelo"] else '<span class="chip suave" title="Sin resumen del modelo: extracto del medio">extracto</span>'
    return f'''<article class="card{" dest" if e["destacada"] else ""}">{img}
<div class="cuerpo"><div class="meta"><span class="chip niv{e["nivel"]}" title="Nivel de fuente">{esc(e["medio"])} · {e["nivel"]}</span>
<span class="chip fi {e["fiab"].replace(" ", "-")}">{ETQ_FIAB[e["fiab"]]}</span>
<span class="chip al a{e["alarma"]}" title="Nivel de alarma 0-3">alarma <i>{alarma}</i></span>{ia}</div>
<h3><a href="{esc(e["url"])}" target="_blank" rel="noopener">{t}</a></h3>
<p>{esc(e["resumen"])}</p>{ver}
<button class="chip btn" data-copiar="{copiar}">Copiar para revisar con Claude</button></div></article>'''


def pagina(datos, cfg):
    g = datetime.fromisoformat(datos["generado"]).astimezone(timezone(timedelta(hours=0)))
    fch = f"{DIAS[g.weekday()]} {g.day} de {MESES[g.month-1]} de {g.year}"
    palabras = sum(len((e["titulo_es"] + " " + e["resumen"]).split()) for e in datos["noticias"])
    minutos = max(5, round(palabras / 160))
    secs = ""
    for sec, nombre in cfg["secciones"].items():
        es = [e for e in datos["noticias"] if e["seccion"] == sec]
        if es:
            secs += f'<section id="{sec}" data-sec="{sec}"><h2>{nombre}</h2><div class="rejilla">{"".join(tarjeta(e) for e in es)}</div></section>'
    filtros = '<button class="chip btn on" data-f="todas">Todas</button>' + "".join(
        f'<button class="chip btn" data-f="{s}">{n}</button>' for s, n in cfg["secciones"].items()
        if any(e["seccion"] == s for e in datos["noticias"]))
    caidas = [k for k, v in datos["estado_fuentes"].items() if not isinstance(v, int) or v == 0]
    nota = f'<p class="nota">Fuentes sin respuesta hoy: {html.escape(", ".join(caidas))}.</p>' if caidas else ""
    return PLANTILLA.replace("{{FECHA}}", fch).replace("{{MIN}}", str(minutos)).replace(
        "{{N}}", str(len(datos["noticias"]))).replace("{{FILTROS}}", filtros).replace("{{SECCIONES}}", secs).replace(
        "{{NOTA}}", nota).replace("{{HORA}}", g.strftime("%H:%M UTC"))


PLANTILLA = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Noticias · {{FECHA}}</title>
<style>
:root{--bg:#f4f1ea;--tx:#1d1b18;--mu:#6b655b;--card:#fffdf8;--li:#e2dccf;--ac:#c2410c;--ok:#1f7a4d;--wa:#b7791f;--ma:#b42318}
@media(prefers-color-scheme:dark){:root{--bg:#15130f;--tx:#efeae0;--mu:#a39b8c;--card:#1f1c17;--li:#332f27;--ac:#f08a4b;--ok:#4cc38a;--wa:#e0b341;--ma:#ff7a6b}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
header{max-width:1200px;margin:0 auto;padding:28px 20px 8px}h1{margin:0;font:700 30px/1.15 Georgia,serif}
.sub{color:var(--mu);margin:6px 0 16px}nav{display:flex;flex-wrap:wrap;gap:8px;position:sticky;top:0;background:var(--bg);padding:10px 20px;max-width:1200px;margin:0 auto;z-index:5}
main{max-width:1200px;margin:0 auto;padding:0 20px 60px}h2{font:700 20px Georgia,serif;margin:30px 0 12px;border-bottom:2px solid var(--ac);padding-bottom:6px}
.rejilla{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:16px;align-items:stretch}
.card{background:var(--card);border:1px solid var(--li);border-radius:14px;overflow:hidden;display:flex;flex-direction:column}
.dest{grid-column:span 2}@media(max-width:700px){.dest{grid-column:auto}}
.foto{display:block;aspect-ratio:16/9;background:var(--li)}.foto img{width:100%;height:100%;object-fit:cover;display:block}
.cuerpo{padding:14px 16px 16px;display:flex;flex-direction:column;gap:8px;flex:1}
.meta{display:flex;flex-wrap:wrap;gap:6px}.chip{display:inline-block;border-radius:999px;border:1px solid var(--li);padding:2px 10px;font-size:12.5px;color:var(--mu);background:transparent;text-decoration:none;font-family:inherit}
.chip i{font-style:normal;letter-spacing:1px}
.nivA{color:var(--ok)}.nivC{color:var(--wa)}
.fi.confirmada{color:var(--ok);border-color:var(--ok)}.fi.una-sola-fuente,.fi.rumor{color:var(--wa);border-color:var(--wa)}.fi.desmentida{color:var(--ma);border-color:var(--ma)}
.a2,.a3{color:var(--ma);border-color:var(--ma)}.a1{color:var(--wa)}
h3{margin:2px 0;font:700 18px/1.3 Georgia,serif}h3 a{color:inherit;text-decoration:none}h3 a:hover{color:var(--ac)}
.card p{margin:0;color:var(--tx);opacity:.88}.dest h3{font-size:22px}
.medios{display:flex;flex-wrap:wrap;gap:6px}.ver ul{margin:8px 0 0;padding-left:18px;font-size:14px}.ver summary{cursor:pointer;list-style:none}.ver a{color:var(--ac)}
.btn{cursor:pointer;margin-top:auto;align-self:flex-start}.btn:hover,.chip[href]:hover{border-color:var(--ac);color:var(--ac)}.btn.on{background:var(--ac);color:#fff;border-color:var(--ac)}
.suave{opacity:.7}.nota,footer{color:var(--mu);font-size:13px;margin-top:30px}
</style></head><body>
<header><h1>Noticias del día</h1><p class="sub">{{FECHA}} · {{N}} noticias · unos {{MIN}} min de lectura · generado a las {{HORA}}</p></header>
<nav>{{FILTROS}}</nav>
<main>{{SECCIONES}}{{NOTA}}
<footer>Fuentes: A = agencias, públicos y oficiales · B = prensa seria · C = Reddit/HN/GitHub (detectan, no confirman). «Confirmada» = al menos 2 fuentes A/B independientes. Alarma 0-3 por reglas. Cada tarjeta enlaza al original.</footer></main>
<script>
document.addEventListener('click',e=>{
 const b=e.target.closest('[data-copiar]');
 if(b){navigator.clipboard.writeText(b.dataset.copiar);const t=b.textContent;b.textContent='Copiado';setTimeout(()=>b.textContent=t,1500)}
 const f=e.target.closest('[data-f]');
 if(f){document.querySelectorAll('[data-f]').forEach(x=>x.classList.toggle('on',x===f));
  document.querySelectorAll('section[data-sec]').forEach(s=>s.hidden=f.dataset.f!=='todas'&&s.dataset.sec!==f.dataset.f)}
});
</script></body></html>"""

if __name__ == "__main__":
    main()
