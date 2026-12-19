# Baseline de rendimiento Python — migración Rust (Fase 0, issue #21)

Medición inicial del sistema actual contra los KPIs del épico de
arquitectura (#20). Es el punto de comparación obligatorio: **ninguna fase
de la migración se declara exitosa sin mejorar o empatar estos números en
el mismo hardware**.

Complementa a `docs/PERFORMANCE.md` (#40), que cubre perfiles de hardware
para el usuario final; este documento cubre los KPIs de la migración.

## 1. Máquina de referencia

| Atributo | Valor |
|---|---|
| CPU | AMD A9-9410 (2 núcleos, Stoney Ridge 2016) |
| RAM | 7.2 GB |
| Modelo | Llama 3.2 1B Instruct Q4_K_M (771 MB, sha256 `6f85a640…`) |
| Runtime | llama.cpp b5097 (`fe5b78c8`) — el pin exacto de producción |
| Python | 3.15.2 |
| Flags | los de producción: `--cache-type-k q8_0 --cache-type-v q8_0 --flash-attn --threads 2 --ctx-size 2048 -no-cnv` |

Este equipo es **más débil que el perfil "bajo" de `docs/PERFORMANCE.md`**
(Celeron N4000 / 4 GB): si la arquitectura funciona aquí, funciona en el
parque instalado objetivo. Es la máquina correcta para el baseline, no una
limitación del estudio.

## 2. Metodología

Harness: `tests/benchmark_kpis.py` (stdlib-only, mismo espíritu que
`tests/benchmark.py`).

```bash
python3 tests/benchmark_kpis.py --json benchmarks/baseline-python-a9-9410.json
```

Decisiones de medición y sus consecuencias honestas:

1. **RSS pico por `os.wait4`/`ru_maxrss`** — contabilidad exacta del kernel
   para el proceso hijo, sin muestreo de `/proc` ni estimaciones.
2. **TTFT estimado** = `load + prompt eval + 1 token de generación`. El
   pipeline actual no tiene streaming al usuario en CLI, así que el TTFT
   percibido real es aún peor (se suma la generación completa).
3. **"Frío" del harness no es frío de página**: el modelo queda en page
   cache tras la primera corrida. La primera carga *real* medida manualmente
   en esta máquina fue **8.8 s**; las corridas del harness (caché caliente)
   cargan en ~1.7–1.8 s. Ambos números se reportan — en un aula con HDD de
   5400 rpm el arranque del día es el caso frío real.
4. **Carga del sistema**: máquina dedicada durante la medición, sin otra
   carga de usuario. Los números son de una corrida por configuración;
   ruido esperado ±10 %.
5. **RAG**: el corpus real del repo es 1 curso; el coste de build/query se
   mide sobre ese corpus. Recall@k y calidad del corpus los cubre
   `tests/benchmark.py --rag` (#214) — no se duplica aquí.

## 3. Resultados baseline

Artefacto completo: `benchmarks/baseline-python-a9-9410.json`.

### 3.1 Plano de control (lo que Rust sí reduce directamente)

| KPI | Baseline Python | Meta épico #20 | Estado |
|---|---|---|---|
| Arranque intérprete desnudo | 30.5 ms | — | referencia |
| Arranque `import yap` | 202 ms | ≤ 500 ms | ✅ ya cumple |
| RSS plano de control | 23.0 MB | ≤ 20 MB | ⚠️ cerca; Rust debería bajar a 5–10 MB |
| RAG build (1 curso) | 0.64 ms | no regresar | referencia |
| RAG query | 0.126 ms | no regresar | referencia |

**Lectura honesta**: el plano de control Python ya es pequeño. Aunque Rust
lo redujera a cero, el ahorro sería ~23 MB de un total de ~1.37 GB por
consulta (~1.7 %). El caso de la migración no se juega aquí.

### 3.2 Inferencia (donde está el problema real)

| KPI | Baseline Python | Meta épico #20 | Estado |
|---|---|---|---|
| Carga de modelo por invocación, caché caliente | 1.7–1.8 s | 0 (modelo persistente) | ❌ problema |
| Carga de modelo, caché de página fría | 8.8 s | 0 | ❌ problema |
| **Cargas de modelo por input de usuario (peor camino)** | **2** (clasificar + responder) | **0** | ❌ el defecto central |
| Coste acumulado de carga por input (caché caliente) | 3.4 s | 0 s | ❌ |
| TTFT caliente estimado | 4.6 s | ≥ 60 % menor (~1.8 s) | ❌ |
| TTFT frío real (primera consulta del día) | ~11.5 s | — | ❌ |
| Generación | 4.7–5.1 tok/s | no peor que baseline | límite físico de este CPU |
| RSS pico del proceso de inferencia | 1344 MB | dentro del perfil ultra-lowmem | ⚠️ 1B+ctx en HDD barato |
| Latencia del paso de clasificación solo | ~6.6 s de pared (15 tokens) | eliminable | ❌ |

### 3.3 Lo que estos números demuestran

1. **El costo dominante no es Python ni la generación: es recargar el
   modelo.** En el peor camino (consulta libre del alumno), el sistema
   gasta 3.4–17.6 s cargando el modelo *dos veces* antes de responder.
   Un `llama-server` persistente elimina el 100 % de ese costo recurrente.
   Esta es la validación cuantitativa del Fase 1 (#22).
2. **La generación (5 tok/s) es el piso físico de este hardware** y no la
   mejora ninguna migración: es el argumento definitivo contra vender la
   migración como "velocidad". Una respuesta de 64 tokens son ~13 s de
   generación aquí pase lo que pase.
3. **El RSS de inferencia (1.34 GB) domina la memoria total ~58:1** sobre
   el plano de control. Las decisiones de memoria de la arquitectura son
   decisiones sobre el modelo cargado, no sobre el runtime del lenguaje —
   de ahí el requisito de descarga por inactividad del épico.
4. **El arranque de la app ya cumple la meta** (202 ms < 500 ms): el KPI
   de arranque es un requisito de *no regresión* para Rust, no un problema
   a resolver.

## 4. Fixtures dorados — el contrato de comportamiento

`tests/fixtures/golden/` (165 casos, 9 dominios) captura el comportamiento
real del Python actual. El verificador Rust los reproduce como contrato.
Regenerar tras cambios intencionales con `python3 tests/generate_golden.py`;
el drift lo detecta `tests/test_golden_selfcheck.py` en CI.

| Dominio | Casos | Qué congela |
|---|---|---|
| `rag_tokenize` | 16 | folding manual de acentos, conservación de ñ/ü, regex exacta |
| `rag_bm25` | 7 | corpus controlado, ranking y scores con tolerancia 1e-9 |
| `whitelist_parse` | 2 | parsing multi-binario, comentarios, dominios |
| `whitelist_web_match` | 11 | bypass `evil.com`, normalización `www.`, subdominios, esquemas prohibidos |
| `i18n` | 14 | fallback arn→es→clave, interpolación con kwargs faltantes/extra |
| `i18n_aliases` | 13 | `normalize_lang` incl. wigkadungun/mapuzungun |
| `adaptive` | 17 | umbrales 3-aprob/2-reprob, ruido en historial, variantes |
| `eval_exacta` | 20 | normalización NFD, multi-parte con `\|`, letras de opción |
| `routing` | 62 | keywords, fallback clasificador, entradas numéricas de menú |
| `state_schema` | 3 | formas de progress/sessions/history JSON |

### Sorpresas útiles que ya capturaron los fixtures

Comportamientos reales no obvios que la migración debe replicar o corregir
**de forma explícita y documentada** (no por accidente):

- `ABRE FIREFOX` → el parámetro conserva mayúsculas (`FIREFOX`): el router
  normaliza para comparar pero no para el payload.
- Entrada numérica de menú `1` en modo interactivo → acción `menu_opcion`
  cuyo parámetro es el *texto de la pista*, no el número — diseño frágil
  que Fase 3 debe convertir en máquina de estados explícita.
- `eval exacta` multi-parte: `para x desde y hacer z` **aprueba** aunque
  las partes estén embebidas en otras palabras (substring, no token).
- `i18n` con kwargs faltantes devuelve el template **sin formatear** en vez
  de fallar — tolerancia a errores que Rust debe reproducir en los mismos
  casos.
- Los mensajes de error de webfetch dependen del idioma activo: el contrato
  de fixtures está fijado para `es` (estado por defecto).

## 5. Tamaño instalado y cancelación (análisis estático)

Medido en la máquina de referencia, instalación tipo desarrollo:

| Componente | Tamaño | ¿Lo elimina Rust? |
|---|---|---|
| Modelo GGUF 1B | 771 MB | no — invariante entre implementaciones |
| Runtime Python 3.15 (`/usr/lib/python3.15`) | 68 MB | **sí** — es el ahorro principal de distribución |
| Código yap + i18n + cursos + whitelist | ~1 MB | se reemplaza por el binario Rust |
| llama.cpp (zip completo, 77 herramientas) | 76 MB | parcial — producción solo necesita `llama-cli`/`llama-server` estáticos (~10–15 MB) |

El modelo es ~90 % del tamaño instalado total y no cambia con la migración.
El KPI de ≤ 25 MB instalados del épico se refiere —y debe leerse— como
**25 MB excluyendo el modelo** (el binario Rust + llama.cpp + datos), lo que
con estos números es alcanzable: ~15 MB de llama.cpp estático + binario Rust
de unos pocos MB + 1 MB de datos.

**Cancelación en el sistema actual** (análisis de código, no medición):
`cmd_query` usa `subprocess.run` bloqueante con `timeout=` — al expirar,
Python mata y recolecta al hijo, así que no hay zombis en ese camino. La
CLI no ofrece cancelación interactiva real: Ctrl-C llega a todo el grupo
de procesos y termina tanto Python como `llama-cli`. El riesgo de
generaciones zombi **no existe en la arquitectura proceso-por-consulta**
precisamente porque el proceso muere al final de cada consulta — es un
riesgo que *introduce* el servidor persistente y que el spike de Fase 1
(#22) debe demostrar controlado (de ahí el KPI de 0 zombis tras cancelar).

## 6. Invariantes verificados sin medición

| Invariante | Evidencia |
|---|---|
| USD 0/mes | sin componentes de nube en el flujo educativo; suite entera corre sin red |
| 0 dependencia de red | tests pasan offline por diseño (conftest aísla Super Yap) |
| stdlib-only en producción | `yap/`, `yap.py`, `yap_core.py` sin imports externos |

## 7. Cómo se comparará Rust

El harness Rust (Fase 2 en adelante) emitirá el mismo documento JSON
(`kpi_version: 1`, `implementacion: "rust"`) y la comparación se hará
campo a campo en esta misma máquina o en el perfil equivalente. Reglas:

- Misma máquina o hardware equivalente documentado.
- Misma versión de llama.cpp (b5097) salvo decisión explícita de upgrade
  con su propia medición.
- Ninguna mejora de latencia puede venir de reducir calidad del modelo,
  contexto o tokens de respuesta — eso sería mover el costo, no eliminarlo.
