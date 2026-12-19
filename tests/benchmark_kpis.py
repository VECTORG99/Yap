#!/usr/bin/env python3
"""Medición de KPIs del baseline Python — Fase 0 (issue #21, épico #20).

Complementa a tests/benchmark.py (#40) con las métricas exactas que el
épico de migración Rust necesita para validar (o refutar) la arquitectura:

  * arranque: intérprete desnudo vs ``import yap`` (tiempo y RSS)
  * inferencia con los flags REALES de producción (q8_0, flash-attn,
    threads 2, ctx 2048), separando carga de modelo / prompt / generación
  * TTFT estimado (load + prompt eval + primer token)
  * doble carga de modelo en el flujo clasificar+responder (peor camino)
  * RSS pico del proceso de inferencia (contabilidad exacta del kernel
    vía os.wait4, no muestreo)
  * RAG: coste de construcción y consulta del índice BM25 en RAM

Uso:

    python3 tests/benchmark_kpis.py --json benchmarks/base.json
    python3 tests/benchmark_kpis.py --quick --sin-inferencia

Todo sale en JSON además de pantalla: el mismo formato lo emitirá el
harness Rust para comparación directa.
"""

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Flags reales de producción (ver cmd_query / LLAMA_* en yap/__init__.py)
FLAGS_PROD = [
    "--cache-type-k", "q8_0",
    "--cache-type-v", "q8_0",
    "--flash-attn",
    "--threads", "2",
    "--ctx-size", "2048",
    "-no-cnv",
    "--no-display-prompt",
]

PROMPT_CLASIFICAR = (
    "Clasifica la intención del usuario en una sola palabra.\n"
    "Usuario: qué es linux\nIntención:"
)
PROMPT_RESPUESTA = (
    "<|begin_of_text|><|start_header_id|>system<|end_header_id|>\n\n"
    "Eres Yap, asistente educativo. Responde breve y claro.<|eot_id|>"
    "<|start_header_id|>user<|end_header_id|>\n\n"
    "qué es linux<|eot_id|>"
    "<|start_header_id|>assistant<|end_header_id|>\n\n"
)


def hardware():
    """CPU/RAM de la máquina de medición — contexto obligatorio del baseline."""
    cpu = "desconocido"
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            for linea in f:
                if linea.lower().startswith("model name"):
                    cpu = linea.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    ram_gb = None
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for linea in f:
                if linea.startswith("MemTotal:"):
                    ram_gb = round(int(linea.split()[1]) / (1024 * 1024), 1)
                    break
    except (OSError, ValueError, IndexError):
        pass
    return {"cpu": cpu, "nucleos": os.cpu_count(), "ram_gb": ram_gb,
            "python": sys.version.split()[0]}


def medir_proceso_python(codigo, repeticiones):
    """Tiempo de pared mediano de `python3 -c <codigo>` en proceso nuevo."""
    tiempos = []
    for _ in range(repeticiones):
        inicio = time.perf_counter()
        subprocess.run(
            [sys.executable, "-c", codigo],
            capture_output=True, timeout=60, stdin=subprocess.DEVNULL,
        )
        tiempos.append((time.perf_counter() - inicio) * 1000.0)
    return round(statistics.median(tiempos), 1)


def rss_import_yap_mb():
    """RSS tras `import yap` reportado por el propio proceso hijo."""
    codigo = (
        "import resource,sys;sys.path.insert(0,%r);"
        "import yap;"
        "print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)" % REPO
    )
    r = subprocess.run(
        [sys.executable, "-c", codigo],
        capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
    )
    try:
        return round(int(r.stdout.strip().splitlines()[-1]) / 1024.0, 1)
    except (ValueError, IndexError):
        return None


def spawn_y_medir(cmd, timeout):
    """Ejecuta con posix_spawn + wait4: devuelve ms de pared, RSS pico (MB)

    y stderr completos. ru_maxrss es contabilidad exacta del kernel para
    el hijo — no depende de muestreo de /proc."""
    import select

    devnull_r = os.open("/dev/null", os.O_RDONLY)
    devnull_w = os.open("/dev/null", os.O_WRONLY)
    leer, escribir = os.pipe()
    inicio = time.perf_counter()
    try:
        pid = os.posix_spawn(
            cmd[0], cmd, os.environ,
            file_actions=[
                (os.POSIX_SPAWN_DUP2, devnull_r, 0),
                (os.POSIX_SPAWN_DUP2, devnull_w, 1),
                (os.POSIX_SPAWN_DUP2, escribir, 2),
            ],
        )
    finally:
        os.close(devnull_r)
        os.close(devnull_w)
        os.close(escribir)
    stderr = b""
    expirado = False
    # os.wait4 no admite timeout: sondeamos con WNOHANG drenando el pipe
    limite = inicio + timeout
    rusage = None
    while True:
        try:
            pid_r, _, rusage = os.wait4(pid, os.WNOHANG)
        except ChildProcessError:
            pid_r = pid
        if pid_r == pid:
            break
        if time.perf_counter() > limite:
            os.kill(pid, 9)
            _, _, rusage = os.wait4(pid, 0)
            expirado = True
            break
        if select.select([leer], [], [], 0.05)[0]:
            trozo = os.read(leer, 65536)
            if trozo:
                stderr += trozo
    try:
        while True:
            trozo = os.read(leer, 65536)
            if not trozo:
                break
            stderr += trozo
    except OSError:
        pass
    os.close(leer)
    pared_ms = (time.perf_counter() - inicio) * 1000.0
    rss_mb = round(rusage.ru_maxrss / 1024.0, 1) if rusage else None
    return {
        "ms_pared": round(pared_ms, 1),
        "rss_pico_mb": rss_mb,
        "stderr": stderr.decode("utf-8", errors="replace"),
        "expirado": expirado,
    }


RE_LOAD = __import__("re").compile(
    r"load time\s*=\s*([0-9.,]+)\s*ms", __import__("re").IGNORECASE
)
RE_PROMPT = __import__("re").compile(
    r"prompt eval time\s*=\s*([0-9.,]+)\s*ms\s*/\s*(\d+)\s*tokens"
    r".*?([\d.,]+)\s*tokens per second",
    __import__("re").IGNORECASE | __import__("re").DOTALL,
)
RE_EVAL = __import__("re").compile(
    r"(?<!prompt )eval time\s*=\s*([0-9.,]+)\s*ms\s*/\s*(\d+)\s*runs"
    r".*?([\d.,]+)\s*tokens per second",
    __import__("re").IGNORECASE | __import__("re").DOTALL,
)


def _num(s):
    # llama.cpp imprime decimales con coma en locale es
    return float(s.replace(",", "."))


def parsear_perf(stderr):
    """load/prompt/gen separados desde llama_perf_* de stderr."""
    out = {}
    m = RE_LOAD.search(stderr)
    if m:
        out["load_ms"] = round(_num(m.group(1)), 1)
    m = RE_PROMPT.search(stderr)
    if m:
        out["prompt_ms"] = round(_num(m.group(1)), 1)
        out["prompt_tokens"] = int(m.group(2))
        out["prompt_tps"] = round(_num(m.group(3)), 2)
    m = RE_EVAL.search(stderr)
    if m:
        out["gen_ms"] = round(_num(m.group(1)), 1)
        out["gen_tokens"] = int(m.group(2))
        out["gen_tps"] = round(_num(m.group(3)), 2)
    return out or None


def correr_inferencia(binario, modelo, prompt, n_tokens, timeout):
    """Una corrida de llama-cli con flags de producción y medición completa."""
    cmd = [
        binario, "-m", modelo, "-p", prompt,
        "-n", str(n_tokens), "--temp", "0.4",
    ] + FLAGS_PROD
    r = spawn_y_medir(cmd, timeout)
    perf = parsear_perf(r["stderr"]) or {}
    resultado = {
        "ms_pared": r["ms_pared"],
        "rss_pico_mb": r["rss_pico_mb"],
        "expirado": r["expirado"],
    }
    resultado.update(perf)
    # TTFT estimado: carga + eval del prompt + tiempo del primer token generado
    if perf.get("load_ms") is not None and perf.get("gen_tps"):
        ttft = perf["load_ms"] + perf.get("prompt_ms", 0) + (1000.0 / perf["gen_tps"])
        resultado["ttft_ms_estimado"] = round(ttft, 1)
    return resultado


def medir_doble_carga(binario, modelo, timeout):
    """El peor camino actual: clasificar (carga 1) + responder (carga 2).

    Devuelve ambas corridas y el coste acumulado de cargar el modelo."""
    clasif = correr_inferencia(binario, modelo, PROMPT_CLASIFICAR, 15, timeout)
    resp = correr_inferencia(binario, modelo, PROMPT_RESPUESTA, 64, timeout)
    cargas = [
        c.get("load_ms") for c in (clasif, resp) if c.get("load_ms") is not None
    ]
    return {
        "cargas_de_modelo_por_input": len(cargas),
        "ms_carga_acumulada": round(sum(cargas), 1) if cargas else None,
        "clasificar": clasif,
        "responder": resp,
    }


def medir_rag():
    """Coste del índice BM25 en memoria (construcción y consulta)."""
    sys.path.insert(0, REPO)
    os.environ.setdefault("YAP_NO_AUTO_INSTALL", "1")
    import yap

    textos = []
    try:
        for nombre in sorted(os.listdir(os.path.join(REPO, "cursos")))[:3]:
            ruta = os.path.join(REPO, "cursos", nombre)
            if nombre.endswith(".json"):
                with open(ruta, encoding="utf-8") as f:
                    textos.append({"text": f.read()[:5000], "fuente": nombre})
    except OSError:
        pass
    if not textos:
        textos = [{"text": "texto de prueba " * 200, "fuente": "sintetico"}]
    inicio = time.perf_counter()
    idx = yap.RagBM25Index()
    idx.build(textos)
    build_ms = round((time.perf_counter() - inicio) * 1000.0, 2)
    inicio = time.perf_counter()
    for _ in range(50):
        idx.query("ciclo mientras algoritmo", top_k=3)
    query_ms = round((time.perf_counter() - inicio) / 50 * 1000.0, 3)
    return {"build_ms": build_ms, "query_ms_mediana": query_ms,
            "documentos": len(textos)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="KPIs baseline Python (issue #21)")
    parser.add_argument("--modelo", default=None)
    parser.add_argument("--repeticiones", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--sin-inferencia", action="store_true",
                        help="solo plano de control (arranque, RSS, RAG)")
    parser.add_argument("--json", default=None)
    args = parser.parse_args(argv)
    if args.quick:
        args.repeticiones = 1

    doc = {
        "kpi_version": 1,
        "implementacion": "python-baseline",
        "fecha": time.strftime("%Y-%m-%d %H:%M:%S"),
        "hardware": hardware(),
        "resultados": {},
    }
    r = doc["resultados"]

    print("── plano de control ──")
    r["arranque_interprete_ms"] = medir_proceso_python("pass", 5)
    r["arranque_import_yap_ms"] = medir_proceso_python(
        "import sys;sys.path.insert(0,%r);import yap" % REPO, 5
    )
    r["rss_plano_control_mb"] = rss_import_yap_mb()
    print(f"  intérprete desnudo:   {r['arranque_interprete_ms']} ms")
    print(f"  import yap:           {r['arranque_import_yap_ms']} ms")
    print(f"  RSS tras import yap:  {r['rss_plano_control_mb']} MB")

    print("── rag ──")
    r["rag"] = medir_rag()
    print(f"  build: {r['rag']['build_ms']} ms · query: "
          f"{r['rag']['query_ms_mediana']} ms ({r['rag']['documentos']} docs)")

    if not args.sin_inferencia:
        binario = shutil.which("llama-cli")
        if not binario and os.path.isfile(os.path.join(REPO, "bin", "llama-cli")):
            binario = os.path.join(REPO, "bin", "llama-cli")
        modelo = args.modelo or os.environ.get("YAP_MODEL_PATH")
        if not modelo:
            for cand in sorted(
                __import__("pathlib").Path(REPO).glob("models/*.gguf")
            ):
                modelo = str(cand)
                break
        if not binario or not modelo or not os.path.isfile(modelo or ""):
            print("  [aviso] sin llama-cli o modelo: se omite inferencia",
                  file=sys.stderr)
        else:
            ver = subprocess.run(
                [binario, "--version"], capture_output=True, text=True,
                timeout=30, stdin=subprocess.DEVNULL,
            )
            # llama.cpp imprime la versión por stderr, no stdout
            for linea in (ver.stderr + ver.stdout).splitlines():
                if linea.strip().startswith("version:"):
                    doc["llama_cpp"] = linea.strip()
                    break
            doc["modelo"] = modelo
            print("── inferencia (flags de producción) ──")
            corridas = []
            for i in range(args.repeticiones + 1):  # la primera es la fría
                corridas.append(
                    correr_inferencia(binario, modelo, PROMPT_RESPUESTA, 64,
                                      args.timeout)
                )
            r["inferencia_fria"] = corridas[0]
            calientes = corridas[1:] or corridas
            r["inferencia_caliente"] = {
                "corridas": len(calientes),
                "ttft_ms_mediana": round(statistics.median(
                    c["ttft_ms_estimado"] for c in calientes
                    if "ttft_ms_estimado" in c), 1),
                "gen_tps_mediana": round(statistics.median(
                    c["gen_tps"] for c in calientes if "gen_tps" in c), 2),
                "rss_pico_mb_max": max(
                    (c["rss_pico_mb"] or 0) for c in calientes),
                "detalle": calientes,
            }
            fr = corridas[0]
            print(f"  fría:  pared {fr['ms_pared']} ms · load "
                  f"{fr.get('load_ms')} ms · RSS {fr['rss_pico_mb']} MB")
            ic = r["inferencia_caliente"]
            print(f"  caliente: TTFT ~{ic['ttft_ms_mediana']} ms · "
                  f"{ic['gen_tps_mediana']} tok/s · RSS pico "
                  f"{ic['rss_pico_mb_max']} MB")

            print("── doble carga (clasificar+responder) ──")
            r["doble_carga"] = medir_doble_carga(binario, modelo, args.timeout)
            dc = r["doble_carga"]
            print(f"  cargas/input: {dc['cargas_de_modelo_por_input']} · "
                  f"carga acumulada: {dc['ms_carga_acumulada']} ms")

    if args.json:
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print(f"\nJSON escrito en {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
