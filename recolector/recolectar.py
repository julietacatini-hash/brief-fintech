"""Recolector del Brief fintech (versión gratuita, sin IA).

Lee feeds RSS de fuentes confiables y búsquedas de Google Noticias,
filtra por palabras clave, elimina duplicados y guarda docs/data/noticias.json.
"""
import calendar
import hashlib
import html
import json
import re
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus
from urllib.request import Request, urlopen

import feedparser

RAIZ = Path(__file__).resolve().parent.parent
SALIDA = RAIZ / "docs" / "data" / "noticias.json"
CONF = json.loads((RAIZ / "recolector" / "fuentes.json").read_text(encoding="utf-8"))
UA = "Mozilla/5.0 (compatible; BriefFintechBot/1.0)"
CATEGORIAS = {"reg", "emp", "ux", "ten"}
VALIDAS = CATEGORIAS | {"auto"}
socket.setdefaulttimeout(20)


EN = set("the and of to for with is are on in new how why what your you this that from by at as its it will can be has have was were their more about into after over launches launch says".split())
ES = set("el la los las de del y en para con por que una un es son se su sus al como más nueva nuevo cómo qué desde sobre ya lo".split())


def es_ingles(texto):
    w = re.findall(r"[a-záéíóúñü]+", texto.lower())
    en = sum(x in EN for x in w)
    es = sum(x in ES for x in w)
    # Si no tiene ninguna palabra típica del español, puede ser inglés: lo decide el traductor.
    return es == 0 or (en >= 2 and en > es * 1.5)


FALLOS_TRAD = []


def _get_json(url):
    with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def traducir(texto, solo_ingles=False):
    """Traducción gratuita (sin clave) al español, con respaldos. Si falla, o con
    solo_ingles el texto no está en inglés, devuelve None."""
    if not texto:
        return texto
    q = quote_plus(texto[:1500])
    # 1) Google (detecta el idioma).
    for base in ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=es&dt=t&q=",
                 "https://clients5.google.com/translate_a/single?client=dict-chrome-ex&sl=auto&tl=es&dt=t&q="):
        try:
            data = _get_json(base + q)
            if solo_ingles and data[2] != "en":
                return None
            t = "".join(p[0] for p in data[0] if p and p[0]).strip()
            if t:
                return t
        except Exception as ex:
            FALLOS_TRAD.append(f"{base[8:30]}: {ex}")
    # 2) MyMemory (sin detección: solo si parece inglés).
    if solo_ingles and not es_ingles(texto):
        return None
    try:
        data = _get_json("https://api.mymemory.translated.net/get?langpair=en|es&q=" + quote_plus(texto[:480]))
        t = (data.get("responseData") or {}).get("translatedText", "").strip()
        if t and "MYMEMORY WARNING" not in t.upper():
            return html.unescape(t)
    except Exception as ex:
        FALLOS_TRAD.append(f"mymemory: {ex}")
    return None


def es_perfil_o_aviso(titulo, fuente):
    """Perfiles de personas y avisos laborales de LinkedIn."""
    if not fuente.startswith("LinkedIn"):
        return False
    t = titulo.lower()
    return bool(len(titulo) < 40 or titulo.count(" | ") >= 2
                or re.match(r"^[A-ZÁÉÍÓÚÑ][\w.'-]+( [A-ZÁÉÍÓÚÑ][\w.'-]+){1,4} [-—–] ", titulo)
                or re.match(r"^(atención [\w ]+: )?(analista|especialista|líder|lider|gerente|jefe|jefa|responsable|coordinador|coordinadora|desarrollador|desarrolladora|ejecutivo|ejecutiva|oficial|asistente|pasante|trainee)\b", t)
                or "con experiencia" in t or "búsqueda laboral" in t or "sumate" in t)


def url_google(q, idioma):
    # Las exclusiones "-palabra" hacen que Google ignore "when:"; se filtran después con `excluir`.
    q = re.sub(r'\s-(?:"[^"]*"|\S+)', "", q).strip()
    q = quote_plus(f"{q} when:{CONF['dias']}d")
    if idioma == "es":
        return f"https://news.google.com/rss/search?q={q}&hl=es-419&gl=AR&ceid=AR:es-419"
    return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"


def limpiar(texto, largo=200):
    texto = html.unescape(re.sub(r"<[^>]+>", " ", texto or ""))
    texto = re.sub(r"\s+", " ", texto).strip()
    if len(texto) > largo:
        texto = texto[:largo].rsplit(" ", 1)[0] + "…"
    return texto


def clave_titulo(t):
    return re.sub(r"[^a-z0-9áéíóúñü]", "", t.lower())[:80]


def fecha_de(entry):
    for campo in ("published_parsed", "updated_parsed"):
        v = entry.get(campo)
        if v:
            return datetime.fromtimestamp(calendar.timegm(v), tz=timezone.utc)
    return None


ENLACE_RE = re.compile(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>(?:\s|&nbsp;)*(?:<font[^>]*>(.*?)</font>)?', re.S | re.I)


def dominio(url):
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1).lower().removeprefix("www.") if m else ""


def es_oficial(url):
    d = dominio(url)
    return any(d == o or d.endswith("." + o) for o in CONF.get("dominios_oficiales", []))


def enlaces_en_html(texto):
    """Pares (url, título, medio) de los enlaces dentro del HTML de un feed."""
    out = []
    for href, tit, medio in ENLACE_RE.findall(texto or ""):
        href = html.unescape(href)
        if href.startswith("http"):
            out.append((href, limpiar(tit, 140), limpiar(medio or "", 60)))
    return out


def categorizar(texto):
    """Para fuentes con "categoria": "auto" (bancos, fintech, proveedores): asigna el tema por palabras clave."""
    t = f" {texto.lower()} "
    for regla in CONF.get("reglas_categoria", []):
        if any(p in t for p in regla["palabras"]):
            return regla["categoria"]
    return CONF.get("categoria_por_defecto", "emp")


def palabras(t):
    return {w for w in re.findall(r"[a-z0-9áéíóúñü]+", t.lower()) if len(w) > 3}


def misma_noticia(a, b):
    if a["categoria"] != b["categoria"]:
        return False
    pa, pb = palabras(a["titulo"]), palabras(b["titulo"])
    if not pa or not pb:
        return False
    return len(pa & pb) / len(pa | pb) >= 0.6


def sumar_enlaces(destino, nuevos):
    urls = {e["url"] for e in destino["enlaces"]}
    for e in nuevos:
        if e["url"] not in urls and len(destino["enlaces"]) < 6:
            destino["enlaces"].append(e)
            urls.add(e["url"])


CRUDAS = {}


def leer_fuente(f, desde):
    url = url_google(f["q"], f.get("idioma", "es")) if f["tipo"] == "google" else f["url"]
    feed = feedparser.parse(url, agent=UA)
    if feed.bozo and not feed.entries:
        raise RuntimeError(str(feed.get("bozo_exception", "feed inválido")))
    filtro = f.get("filtro", [])
    if isinstance(filtro, str):
        filtro = CONF.get(filtro, [])
    filtro = [p.lower() for p in filtro]
    excluir = [p.lower() for p in CONF.get("excluir", [])]
    items = []
    CRUDAS[f["nombre"]] = (len(feed.entries), feed.get("status"), (feed.entries[0].get("title","")[:60] if feed.entries else ""))
    for e in feed.entries:
        fecha = fecha_de(e)
        if not fecha or fecha < desde:
            continue
        titulo = limpiar(e.get("title", ""), 220)
        link = e.get("link", "")
        if not titulo or not link.startswith("http"):
            continue
        fuente = f["nombre"]
        resumen = ""
        enlaces = []
        if f["tipo"] == "google":
            # Google Noticias agrega " - Medio" al título; el medio real va en <source>.
            medio = (e.get("source") or {}).get("title", "")
            if medio and titulo.endswith(" - " + medio):
                titulo = titulo[: -len(medio) - 3]
            fuente = medio or "Google Noticias"
            enlaces.append({"nombre": fuente, "url": link, "tipo": "nota"})
            # Cuando varios medios cubren la misma noticia, Google los lista en la descripción.
            for href, _tit, otro in enlaces_en_html(e.get("summary", ""))[1:4]:
                if otro and otro != fuente:
                    enlaces.append({"nombre": otro, "url": href, "tipo": "cobertura"})
        else:
            resumen = limpiar(e.get("summary", ""))
            enlaces.append({"nombre": fuente, "url": link, "tipo": "nota"})
            # Documentos oficiales citados dentro de la nota (BCRA, CISA, Apple, etc.).
            cuerpo = e.get("summary", "") + "".join(c.get("value", "") for c in e.get("content", []))
            for href, tit, _m in enlaces_en_html(cuerpo):
                if es_oficial(href) and len(enlaces) < 4:
                    enlaces.append({"nombre": tit or dominio(href), "url": href, "tipo": "oficial"})
        texto = f" {titulo} {resumen} ".lower()
        # Perfiles y avisos de LinkedIn: títulos cortos o con formato "Nombre - Cargo | Cargo".
        if es_perfil_o_aviso(titulo, fuente):
            continue
        if any(p in texto for p in excluir):
            continue
        # Noticias: solo Argentina. Se descartan las que hablan de otros países (Tendencias UI/UX queda global).
        if f["categoria"] != "ten" and any(p in texto for p in CONF.get("excluir_paises", [])):
            continue
        if filtro:
            if not any(p in texto for p in filtro):
                continue
        categoria = f["categoria"]
        if categoria == "auto":
            categoria = categorizar(f"{titulo} {resumen}")
        region = "ar" if (f.get("region") == "ar" or dominio(link).endswith(".ar")) else f.get("region", "latam")
        # Bancos y fintech: solo Argentina.
        if categoria == "emp" and region != "ar":
            continue
        items.append({
            "id": hashlib.sha1(link.encode()).hexdigest()[:12],
            "categoria": categoria,
            "fecha": fecha.isoformat(timespec="minutes"),
            "titulo": titulo,
            "resumen": resumen,
            "fuente": fuente,
            "url": link,
            "enlaces": enlaces,
            "region": region,
        })
    return items


def main():
    ahora = datetime.now(timezone.utc)
    desde = ahora - timedelta(days=CONF["dias"])

    anteriores = []
    if SALIDA.exists():
        try:
            anteriores = json.loads(SALIDA.read_text(encoding="utf-8")).get("noticias", [])
        except Exception:
            pass

    nuevas, estado = [], []
    for f in CONF["fuentes"]:
        if f.get("categoria") not in VALIDAS:
            continue
        try:
            items = leer_fuente(f, desde)
            nuevas += items
            estado.append({"fuente": f["nombre"], "ok": True, "noticias": len(items), "crudas": CRUDAS.get(f["nombre"])})
        except Exception as ex:
            estado.append({"fuente": f["nombre"], "ok": False, "error": str(ex)[:160]})
            print(f"Falló {f['nombre']}: {ex}")

    # Se conservan las anteriores dentro de la ventana, así no desaparecen si un feed rota.
    # Si varias fuentes publican la misma noticia, se unifica y se suman sus enlaces.
    final = []
    excluir = [p.lower() for p in CONF.get("excluir", [])]
    for n in nuevas + anteriores:
        if any(p in f" {n.get('titulo','')} {n.get('resumen','')} ".lower() for p in excluir):
            continue
        if es_perfil_o_aviso(n.get("titulo", ""), n.get("fuente", "")):
            continue
        if n.get("categoria") != "ten" and not any(
                w in f" {n.get('titulo','')} {n.get('resumen','')} ".lower() for w in CONF.get("tema_banca", [])):
            continue
        try:
            if datetime.fromisoformat(n["fecha"]) < desde:
                continue
        except Exception:
            continue
        n.setdefault("enlaces", [{"nombre": n["fuente"], "url": n["url"], "tipo": "nota"}])
        kt = clave_titulo(n["titulo"])
        igual = next((x for x in final if x["url"] == n["url"] or clave_titulo(x["titulo"]) == kt
                      or misma_noticia(x, n)), None)
        n.setdefault("region", "global")
        if igual:
            sumar_enlaces(igual, n["enlaces"])
            if n["region"] == "ar":
                igual["region"] = "ar"
            if not igual.get("resumen") and n.get("resumen"):
                igual["resumen"] = n["resumen"]
            continue
        final.append(n)

    final.sort(key=lambda n: n["fecha"], reverse=True)
    por_cat, recortado = {}, []
    for n in final:
        por_cat[n["categoria"]] = por_cat.get(n["categoria"], 0) + 1
        if por_cat[n["categoria"]] <= CONF["max_por_categoria"]:
            recortado.append(n)

    if not recortado and anteriores:
        print("No se obtuvo ninguna noticia; se mantiene la versión anterior.")
        return

    # Lo que está en inglés se traduce al español; se guarda el original.
    traducidas = 0
    for n in recortado:
        if n.get("idioma_original") or not es_ingles(f"{n['titulo']} {n.get('resumen', '')}"):
            continue
        t = traducir(n["titulo"], solo_ingles=True)
        if not t:
            continue
        n["titulo_original"] = n["titulo"]
        n["titulo"] = t
        if n.get("resumen"):
            n["resumen"] = traducir(n["resumen"]) or n["resumen"]
        n["idioma_original"] = "en"
        traducidas += 1
    print(f"Traducidas del inglés: {traducidas}")
    if FALLOS_TRAD:
        print("Fallos de traducción (primeros):", FALLOS_TRAD[:3])

    SALIDA.parent.mkdir(parents=True, exist_ok=True)
    SALIDA.write_text(json.dumps({
        "actualizado": ahora.isoformat(timespec="minutes"),
        "noticias": recortado,
        "estado": estado,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = sum(1 for e in estado if e["ok"])
    print(f"{len(recortado)} noticias. Fuentes OK: {ok}/{len(estado)}")


if __name__ == "__main__":
    main()
