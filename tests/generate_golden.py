#!/usr/bin/env python3
"""Generador de fixtures dorados — Fase 0 (issue #21, épico #20).

Captura el comportamiento REAL del Python actual en JSON versionado, para
que la implementación Rust lo verifique como contrato. Los fixtures se
regeneran con:

    python3 tests/generate_golden.py

y el self-check (tests/test_golden_selfcheck.py) verifica que el Python
sigue cumpliendo sus propios fixtures — detector de deriva.

Sin red, sin LLM, sin GPU. Determinista: mismo commit -> mismo fixture.
"""

import json
import os
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
os.chdir(REPO)
os.environ["YAP_NO_AUTO_INSTALL"] = "1"

import yap  # noqa: E402

OUT_DIR = os.path.join(REPO, "tests", "fixtures", "golden")


def escribir(nombre, dominio, casos, extra=None):
    doc = {"domain": dominio, "version": 1, "cases": casos}
    if extra:
        doc.update(extra)
    ruta = os.path.join(OUT_DIR, nombre)
    with open(ruta, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1, sort_keys=False)
        f.write("\n")
    print(f"  ✓ {nombre}: {len(casos) if isinstance(casos, list) else 'doc'}")


# ── 1. Tokenizer RAG ────────────────────────────────────────────────

def gen_rag_tokenize():
    inputs = [
        "Hola mundo",
        "¿Qué es un algoritmo?",
        "programación orientada a objetos",
        "El pingüino niño comió piña y frambuesa",
        "ñandú übel AOI aeiou",
        "C++ y C# en 2024",
        "   espacios   múltiples\tY\ttabs",
        "ÁÉÍÓÚ áéíóú",
        "MAYÚSCULAS minúsculas MiXtO",
        "palabra-con-guion y_otra_con_underscore",
        "",
        "   ",
        "123 números 456",
        "versión española acción corazón",
        "a",
        "¿Cuántos dígitos tiene 3.14?",
    ]
    casos = [{"input": s, "expect": yap._rag_tokenize(s)} for s in inputs]
    escribir("rag_tokenize.json", "rag_tokenize", casos)


# ── 2. BM25 scoring ─────────────────────────────────────────────────

def gen_rag_bm25():
    corpus = [
        {"text": "Los ciclos en PSeInt permiten repetir instrucciones. "
                 "El ciclo mientras evalúa una condición antes de cada iteración.",
         "fuente": "doc1"},
        {"text": "Un algoritmo es una secuencia ordenada de pasos para "
                 "resolver un problema computacional.",
         "fuente": "doc2"},
        {"text": "La whitelist de aplicaciones define qué programas puede "
                 "abrir Yap en el equipo del estudiante.",
         "fuente": "doc3"},
        {"text": "Los arreglos almacenan múltiples valores del mismo tipo "
                 "indexados por posición numérica.",
         "fuente": "doc4"},
    ]
    idx = yap.RagBM25Index()
    idx.build(corpus)

    queries = [
        "ciclo mientras",
        "algoritmo",
        "whitelist aplicaciones",
        "arreglos valores",
        "término inexistente xyz",
        "ciclo",
        "",
    ]
    casos = []
    for q in queries:
        resultados = idx.query(q, top_k=10)
        # scores redondeados a 10 decimales: el verificador usa tolerancia
        casos.append({
            "query": q,
            "results": [
                {
                    "fuente": r["fuente"],
                    "score": round(r["score"], 10),
                }
                for r in resultados
            ],
        })
    escribir(
        "rag_bm25.json", "rag_bm25", casos,
        extra={"corpus": corpus, "k1": idx.k1, "b": idx.b,
               "tolerancia_score": 1e-9},
    )


# ── 3. Whitelists: parsing y matching de dominios ───────────────────

def gen_whitelists():
    # parsing de apps.conf (multi-binario, comentarios, vacías)
    contenido_apps = (
        "# comentario inicial\n"
        "\n"
        "Firefox:firefox,firefox-esr\n"
        "Editor:micro\n"
        "Suite:libreoffice,soffice,ooffice\n"
        "   \n"
        "# otro comentario\n"
    )
    casos_parse = []
    with tempfile.NamedTemporaryFile(
        "w", suffix=".conf", delete=False, encoding="utf-8"
    ) as f:
        f.write(contenido_apps)
        ruta_apps = f.name
    casos_parse.append({
        "tipo": "apps",
        "contenido": contenido_apps,
        "expect": yap.load_whitelist(ruta_apps),
    })

    contenido_web = "# dominios\nes.wikipedia.org\nwww.example.com\nEDUCA.CL\n"
    with tempfile.NamedTemporaryFile(
        "w", suffix=".conf", delete=False, encoding="utf-8"
    ) as f:
        f.write(contenido_web)
        ruta_web = f.name
    casos_parse.append({
        "tipo": "dominios",
        "contenido": contenido_web,
        "expect": yap.load_domain_whitelist(ruta_web),
    })
    escribir("whitelist_parse.json", "whitelist_parse", casos_parse)

    # matching vía cmd_webfetch. urlopen se parchea para NO tocar red:
    # si la validación pasa, la excepción controlada llega a error.fetch y
    # sabemos que el dominio fue permitido — determinista y sin red real.
    import urllib.request

    def _urlopen_probe(*a, **kw):
        raise ValueError("PROBE-SIN-RED")

    original = yap.WHITELIST_WEB
    original_urlopen = urllib.request.urlopen
    yap.WHITELIST_WEB = ruta_web
    urllib.request.urlopen = _urlopen_probe
    casos_match = []
    try:
        for url in [
            "https://es.wikipedia.org/wiki/Linux",
            "https://www.es.wikipedia.org/wiki/Linux",
            "https://es.wikipedia.org.evil.com/x",
            "https://educa.cl/recurso",
            "https://www.EDUCA.cl/recurso",
            "https://sub.educa.cl/recurso",
            "https://example.com/x",
            "https://www.example.com/x",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "ftp://es.wikipedia.org/x",
        ]:
            out = yap.cmd_webfetch(url, feed_to_llm=True)
            if isinstance(out, tuple):
                decision = "permitido_pasa_a_red"
                detalle = ""
            elif "PROBE-SIN-RED" in str(out):
                decision = "permitido_falla_en_red_controlada"
                detalle = out
            else:
                decision = "bloqueado"
                detalle = out
            casos_match.append({"url": url, "decision": decision, "detalle": detalle})
    finally:
        yap.WHITELIST_WEB = original
        urllib.request.urlopen = original_urlopen
        os.unlink(ruta_apps)
        os.unlink(ruta_web)
    escribir("whitelist_web_match.json", "whitelist_web_match", casos_match,
             extra={"whitelist_usada": ["es.wikipedia.org", "www.example.com", "educa.cl"]})


# ── 4. i18n ─────────────────────────────────────────────────────────

def gen_i18n():
    yap.reset_i18n()
    casos = []

    # claves representativas: simple, interpolada, ausente en arn (fallback)
    for lang in ("es", "en", "arn"):
        yap.reset_i18n()
        yap.set_lang(lang, persist=False)
        for key, kwargs in [
            ("ui.goodbye", {}),
            ("error.rate_limited", {"max": 30, "segundos": 5}),
            ("llm.summarize_prompt", {"query": "linux"}),
            ("clave.que.no.existe", {}),
        ]:
            casos.append({
                "lang": lang, "key": key, "kwargs": kwargs,
                "expect": yap.t(key, **kwargs),
            })

    # interpolación: kwargs faltantes y extra sobre clave real con formato
    yap.reset_i18n()
    yap.set_lang("es", persist=False)
    casos.append({
        "lang": "es", "key": "llm.summarize_prompt", "kwargs": {},
        "expect": yap.t("llm.summarize_prompt"),
    })
    casos.append({
        "lang": "es", "key": "llm.summarize_prompt",
        "kwargs": {"query": "linux", "extra_no_usada": "x"},
        "expect": yap.t("llm.summarize_prompt", query="linux", extra_no_usada="x"),
    })

    escribir("i18n.json", "i18n", casos)

    # aliases de idioma
    casos_alias = []
    for val in ["es", "español", "espanol", "spanish", "EN", "english", "arn",
                "mapudungun", "wigkadungun", "fr", "", "  ", "MAPUZUNGUN"]:
        casos_alias.append({"input": val, "expect": yap.normalize_lang(val)})
    escribir("i18n_aliases.json", "i18n_aliases", casos_alias)
    yap.reset_i18n()


# ── 5. Motor adaptativo ─────────────────────────────────────────────

def gen_adaptive():
    eng = yap.AdaptiveEngine()

    def H(seq):
        return [{"resultado": r, "pistas_usadas": p} for r, p in seq]

    casos = []
    escenarios = [
        ("vacio", [], None, None),
        ("un_aprobado", H([("aprobado", 0)]), "facil", None),
        ("tres_aprob_sin_pistas", H([("aprobado", 0)] * 3), "facil", None),
        ("tres_aprob_con_pista_al_final", H([("aprobado", 0), ("aprobado", 0), ("aprobado", 1)]), "facil", None),
        ("cuatro_aprob_sin_pistas", H([("aprobado", 0)] * 4), "normal", None),
        ("dos_reprob", H([("reprobado", 0)] * 2), "normal", None),
        ("dos_reprob_en_minimo", H([("reprobado", 0)] * 2), "facil", None),
        ("tres_reprob_en_maximo", H([("reprobado", 0)] * 3), "desafiante", None),
        ("mixto_ar_arr", H([("aprobado", 0), ("reprobado", 0), ("reprobado", 0)]), "normal", None),
        ("historial_con_ruido", [{"foo": 1}, {"resultado": "x"}, {"resultado": "reprobado", "pistas_usadas": "2"}, {"resultado": "reprobado"}], "normal", None),
        ("sin_dificultad_perfil_basico", H([("aprobado", 0)] * 3), None, "basico"),
        ("sin_dificultad_perfil_avanzado", [], None, "avanzado"),
    ]
    for nombre, hist, dif, perfil in escenarios:
        r = eng.analizar(hist, dificultad_actual=dif, nivel_perfil=perfil)
        casos.append({
            "nombre": nombre, "historial": hist,
            "dificultad_actual": dif, "nivel_perfil": perfil,
            "expect": r,
        })

    # elegir_variante
    act = {"enunciado": "base", "criterios_evaluacion": ["c0"],
           "variantes": {"facil": {"enunciado": "fácil", "pista": "p"},
                         "desafiante": {"enunciado": "difícil"}}}
    for nivel in ("facil", "normal", "desafiante", "inexistente", None):
        casos.append({
            "nombre": f"variante_{nivel}",
            "actividad": act, "nivel": nivel,
            "expect": eng.elegir_variante(act, nivel),
        })
    escribir("adaptive.json", "adaptive", casos)


# ── 6. Evaluación exacta ────────────────────────────────────────────

def gen_eval_exacta():
    casos = []
    ej_simple = {"id": "E1", "tipo": "completar", "validacion": "exacta",
                 "solucion": "hola mundo", "criterios": ["c1"]}
    ej_multi = {"id": "E2", "tipo": "completar", "validacion": "exacta",
                "solucion": "para|desde|hacer", "criterios": []}
    ej_om = {"id": "E3", "tipo": "opcion_multiple", "validacion": "exacta",
             "respuesta_correcta": "b",
             "opciones": ["a) primera", "b) segunda", "c) tercera"],
             "criterios": ["crit-om"]}
    ej_acentos = {"id": "E4", "tipo": "completar", "validacion": "exacta",
                  "solucion": "programación", "criterios": []}

    ejercicios = {
        "ej_simple": ej_simple, "ej_multi": ej_multi,
        "ej_om": ej_om, "ej_acentos": ej_acentos,
    }
    probes = [
        ("ej_simple", "hola mundo"), ("ej_simple", "Hola Mundo"),
        ("ej_simple", "hola  mundo"), ("ej_simple", " hola mundo "),
        ("ej_simple", "hola mundo!"), ("ej_simple", "chao"), ("ej_simple", ""),
        ("ej_acentos", "programacion"), ("ej_acentos", "PROGRAMACIÓN"),
        ("ej_multi", "para i desde 1 hacer"), ("ej_multi", "desde hacer para"),
        ("ej_multi", "para x desde y hacer z"), ("ej_multi", "para desde"),
        ("ej_om", "b"), ("ej_om", "B"), ("ej_om", "b)"), ("ej_om", "B)"),
        ("ej_om", "b) segunda"), ("ej_om", "segunda"), ("ej_om", "a"),
    ]
    for ej_key, resp in probes:
        r = yap.evaluar_ejercicio(ejercicios[ej_key], resp)
        casos.append({
            "ejercicio": ejercicios[ej_key], "respuesta": resp,
            "expect": {k: r[k] for k in
                       ("aprobado", "puntaje", "criterios_cumplidos",
                        "criterios_fallidos", "error", "parseado")},
        })
    escribir("eval_exacta.json", "eval_exacta", casos)


# ── 7. Router de intents ────────────────────────────────────────────

def gen_routing():
    inputs = [
        "abre firefox", "ABRE FIREFOX", "  abre   firefox  ",
        "abrir editor", "busca linus torvalds", "buscar en wikipedia debian",
        "ejercicios", "ejercicios lista", "curso fpy1101", "curso FPY1101:EA1",
        "mi progreso", "ayuda", "guia", "historial", "idioma", "perfil",
        "telemetria", "consumo", "rag", "sesion", "exportar", "profesor",
        "menu", "qué es linux", "como hago un ciclo mientras",
        "fetch https://es.wikipedia.org/wiki/Linux",
        "quiero aprender pseint", "apparmor", "daemon",
    ]
    # PATH vacío: si el input cae al clasificador LLM, llama-cli no existe
    # y el fallback determinista ("query", input) es el que se captura —
    # sin depender de si la máquina generadora tiene el modelo instalado.
    path_real = os.environ.get("PATH", "")
    os.environ["PATH"] = ""
    casos = []
    try:
        for s in inputs:
            for interactivo in (False, True):
                accion, param = yap.interpret(s, interactivo=interactivo)
                casos.append({
                    "input": s, "interactivo": interactivo,
                    "expect": [accion, param],
                })
        # opciones numéricas de menú en modo interactivo
        for s in ("1", "2", "99", "abc"):
            accion, param = yap.interpret(s, interactivo=True)
            casos.append({
                "input": s, "interactivo": True, "expect": [accion, param],
                "contexto": "entrada_numerica_menu",
            })
    finally:
        os.environ["PATH"] = path_real
    escribir("routing.json", "routing", casos)


# ── 8. Esquemas de estado real ──────────────────────────────────────

def gen_state_schema():
    """Roundtrip de load/save de los JSON de estado + ejemplos reales anonimizados."""
    casos = []

    # roundtrip de progreso con la estructura real de cursos
    progreso = {
        "cursos": {
            "FPY1101": {
                "ea_actual": "EA1",
                "actividades": {
                    "EA1:act1": {"resultado": "aprobado", "pistas_usadas": 0,
                                 "puntaje": 100, "timestamp": "2026-01-01T10:00:00"}
                },
                "dificultad": "normal",
            }
        }
    }
    casos.append({
        "nombre": "progreso_roundtrip",
        "contenido": progreso,
        "operacion": "guardar_progreso/cargar_progreso",
    })

    sesion = [{
        "id": 1, "estado": "activa", "curso": "FPY1101", "ea": "EA1",
        "creada": "2026-01-01T10:00:00", "turnos": [],
    }]
    casos.append({
        "nombre": "sesiones_ejemplo",
        "contenido": sesion,
        "operacion": "schema sessions.json",
    })

    historial = [{
        "timestamp": "2026-01-01T10:00:00",
        "turns": [{"user": "qué es linux", "assistant": "Un sistema operativo..."}],
    }]
    casos.append({
        "nombre": "historial_ejemplo",
        "contenido": historial,
        "operacion": "schema history.json",
    })
    escribir("state_schema.json", "state_schema", casos)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    print("generando fixtures dorados:")
    gen_rag_tokenize()
    gen_rag_bm25()
    gen_whitelists()
    gen_i18n()
    gen_adaptive()
    gen_eval_exacta()
    gen_routing()
    gen_state_schema()

    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=REPO
    ).stdout.strip()
    meta = {
        "generado_por": "tests/generate_golden.py v1",
        "commit": commit,
        "python": sys.version.split()[0],
        "nota": "Fixtures dorados Fase 0 (issue #21). El verificador Rust "
                "compara floats con la tolerancia declarada en cada archivo.",
    }
    with open(os.path.join(OUT_DIR, "META.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"  ✓ META.json (commit {commit[:8]})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
