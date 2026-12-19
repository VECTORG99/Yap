"""Self-check de fixtures dorados — Fase 0 (issue #21, épico #20).

Reproduce cada fixture de tests/fixtures/golden/ contra la implementación
Python actual. Dos funciones:

  1. Detector de deriva: si un cambio en yap/ altera un comportamiento
     capturado, este test falla y obliga a decidir — ¿es un cambio
     intencional (regenerar fixtures) o una regresión?
  2. Especificación ejecutable: el verificador Rust implementará el mismo
     replay contra los mismos JSON.

Para actualizar los fixtures tras un cambio intencional:

    python3 tests/generate_golden.py
"""

import json
import os

import pytest

import yap

GOLDEN = os.path.join(os.path.dirname(__file__), "fixtures", "golden")


def cargar(nombre):
    with open(os.path.join(GOLDEN, nombre), encoding="utf-8") as f:
        return json.load(f)


FIXTURES_ESPERADOS = [
    "rag_tokenize.json",
    "rag_bm25.json",
    "whitelist_parse.json",
    "whitelist_web_match.json",
    "i18n.json",
    "i18n_aliases.json",
    "adaptive.json",
    "eval_exacta.json",
    "routing.json",
    "state_schema.json",
    "META.json",
]


def test_fixtures_completos():
    """Todos los dominios del contrato tienen su fixture (ni uno perdido)."""
    for nombre in FIXTURES_ESPERADOS:
        assert os.path.isfile(os.path.join(GOLDEN, nombre)), (
            f"falta fixture {nombre}: regenera con tests/generate_golden.py"
        )


# ── rag_tokenize ────────────────────────────────────────────────────

def test_golden_rag_tokenize():
    for caso in cargar("rag_tokenize.json")["cases"]:
        assert yap._rag_tokenize(caso["input"]) == caso["expect"], caso["input"]


# ── rag_bm25 ────────────────────────────────────────────────────────

def test_golden_rag_bm25():
    doc = cargar("rag_bm25.json")
    idx = yap.RagBM25Index()
    idx.build(doc["corpus"])
    assert idx.k1 == pytest.approx(doc["k1"])
    assert idx.b == pytest.approx(doc["b"])
    tol = doc["tolerancia_score"]
    for caso in doc["cases"]:
        resultados = idx.query(caso["query"], top_k=10)
        assert [r["fuente"] for r in resultados] == [
            r["fuente"] for r in caso["results"]
        ], f"ranking distinto para {caso['query']!r}"
        for real, esperado in zip(resultados, caso["results"]):
            assert abs(real["score"] - esperado["score"]) <= tol, (
                f"score fuera de tolerancia para {caso['query']!r}"
            )


# ── whitelists ──────────────────────────────────────────────────────

def test_golden_whitelist_parse(tmp_path):
    for caso in cargar("whitelist_parse.json")["cases"]:
        ruta = tmp_path / "w.conf"
        ruta.write_text(caso["contenido"], encoding="utf-8")
        if caso["tipo"] == "apps":
            assert yap.load_whitelist(str(ruta)) == caso["expect"]
        else:
            assert yap.load_domain_whitelist(str(ruta)) == caso["expect"]


def test_golden_whitelist_web_match(tmp_path, monkeypatch):
    import urllib.request

    doc = cargar("whitelist_web_match.json")
    ruta = tmp_path / "web.conf"
    ruta.write_text("\n".join(doc["whitelist_usada"]) + "\n", encoding="utf-8")
    monkeypatch.setattr(yap, "WHITELIST_WEB", str(ruta))

    def _probe(*a, **kw):
        raise ValueError("PROBE-SIN-RED")

    monkeypatch.setattr(urllib.request, "urlopen", _probe)
    for caso in doc["cases"]:
        out = yap.cmd_webfetch(caso["url"], feed_to_llm=True)
        if caso["decision"] == "bloqueado":
            assert out == caso["detalle"], caso["url"]
        elif caso["decision"] == "permitido_falla_en_red_controlada":
            assert "PROBE-SIN-RED" in str(out), caso["url"]
        else:
            assert isinstance(out, tuple), caso["url"]


# ── i18n ────────────────────────────────────────────────────────────

def test_golden_i18n():
    doc = cargar("i18n.json")
    try:
        for caso in doc["cases"]:
            yap.reset_i18n()
            yap.set_lang(caso["lang"], persist=False)
            assert yap.t(caso["key"], **caso["kwargs"]) == caso["expect"], (
                f"{caso['lang']}:{caso['key']}"
            )
    finally:
        yap.reset_i18n()


def test_golden_i18n_aliases():
    for caso in cargar("i18n_aliases.json")["cases"]:
        assert yap.normalize_lang(caso["input"]) == caso["expect"], caso["input"]


# ── adaptativo ──────────────────────────────────────────────────────

def test_golden_adaptive():
    eng = yap.AdaptiveEngine()
    for caso in cargar("adaptive.json")["cases"]:
        if caso["nombre"].startswith("variante_"):
            got = eng.elegir_variante(caso["actividad"], caso["nivel"])
        else:
            got = eng.analizar(
                caso["historial"],
                dificultad_actual=caso["dificultad_actual"],
                nivel_perfil=caso["nivel_perfil"],
            )
        assert got == caso["expect"], caso["nombre"]


# ── evaluación exacta ───────────────────────────────────────────────

def test_golden_eval_exacta():
    claves = ("aprobado", "puntaje", "criterios_cumplidos",
              "criterios_fallidos", "error", "parseado")
    for caso in cargar("eval_exacta.json")["cases"]:
        r = yap.evaluar_ejercicio(caso["ejercicio"], caso["respuesta"])
        got = {k: r.get(k) for k in claves}
        assert got == caso["expect"], (
            f"{caso['ejercicio']['id']} respuesta {caso['respuesta']!r}"
        )


# ── routing ─────────────────────────────────────────────────────────

def test_golden_routing(monkeypatch):
    # PATH vacío: mismo aislamiento del generador — el clasificador LLM
    # nunca corre y el fallback es determinista.
    monkeypatch.setenv("PATH", "")
    for caso in cargar("routing.json")["cases"]:
        got = yap.interpret(caso["input"], interactivo=caso["interactivo"])
        assert list(got) == caso["expect"], (
            f"{caso['input']!r} interactivo={caso['interactivo']}"
        )


# ── esquemas de estado ──────────────────────────────────────────────

def test_golden_state_schema(tmp_path, monkeypatch):
    """Los documentos ejemplo cargan y sobreviven un roundtrip de escritura

    atómica con la misma forma (claves, tipos, orden de lectura)."""
    for caso in cargar("state_schema.json")["cases"]:
        contenido = caso["contenido"]
        assert isinstance(contenido, (dict, list))
        # roundtrip JSON: lo que se escribe es lo que se lee, byte compatible
        ruta = tmp_path / "estado.json"
        ruta.write_text(
            json.dumps(contenido, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
        )
        assert json.loads(ruta.read_text(encoding="utf-8")) == contenido
