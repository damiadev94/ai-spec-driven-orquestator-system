# GUÍA TÉCNICA INTENSIVA: SISTEMA MULTI-AGENTE CRÍTICO EN PYTHON

> **Para quién es esta guía:** Desarrolladores de nivel medio-avanzado que implementarán,
> modificarán o mantendrán este sistema. Se asume conocimiento de Python 3.10+, pero
> **no** se asume familiaridad con Pydantic v2, asyncio avanzado, ni patrones de orquestación.

## Qué construimos y por qué funciona así

El sistema implementa un pipeline de agentes autónomos basado en **Spec-Driven Design**:
cada unidad de trabajo se especifica formalmente antes de ejecutarse, y un agente dedicado
**evalúa críticamente esa especificación** antes de que cualquier otro agente la toque.

Cuando la spec tiene problemas irrecuperables, el sistema no adivina ni falla:
**pausa, pregunta al humano, incorpora la respuesta y reintenta**. Eso es todo el sistema.

### Estructura de archivos

```
sdd_multiagent/
├── specs.py          # Contratos de datos (Pydantic) + máquina de estados
├── agents.py         # BaseAgent, CriticAgent, ExecutorAgent, QAAgent
├── orchestrator.py   # Motor del pipeline + canal HITL
└── main.py           # Entry point con 3 escenarios de demo
```

### Prerrequisitos

| Requisito | Versión mínima | Por qué |
|-----------|---------------|---------|
| Python    | 3.10          | `X \| Y` para tipos union, `match` statements |
| Pydantic  | 2.0           | API de validación completamente reescrita en v2 |
| pip       | cualquiera    | única dependencia externa |

---

# Módulo 1: La Fundación de Datos (Specs con Pydantic)

## Qué es Pydantic y qué problema resuelve aquí

Pydantic es una librería de validación de datos. Su función central: **convertir
datos crudos (dicts, JSON, strings) en objetos Python tipados y validados**, lanzando
errores descriptivos si los datos no cumplen el contrato definido.

Sin Pydantic, si un agente olvida incluir el campo `stage_id` en el mensaje que le
envía al siguiente agente, el error aparece tarde, en una línea inesperada, con un
`KeyError` o `AttributeError` que no dice nada útil. Con Pydantic, el error aparece
**en el momento de construcción del objeto**, con el nombre del campo y el tipo esperado.

En este sistema, Pydantic hace tres cosas concretas:

1. **Valida los contratos entre agentes** — cada mensaje es un modelo Pydantic
2. **Encodea invariantes de negocio** como validadores en el modelo
3. **Genera UUIDs, timestamps y defaults** automáticamente para campos de infraestructura

## Anatomía de `BaseModel`: el contrato más básico

Todo modelo del sistema hereda de `BaseModel`. Veamos `RiskAlert`, el más simple:

```python
# specs.py — líneas 56-66

class RiskAlert(BaseModel):
    #                 ↑
    #   Herencia de BaseModel activa validación automática.
    #   Al instanciar, Pydantic revisa TODOS los campos contra sus tipos.

    alert_id: UUID = Field(default_factory=uuid4)
    #         ↑              ↑
    #   Tipo anotado.        Field() personaliza el comportamiento del campo.
    #   Pydantic exige UUID. default_factory=uuid4 llama uuid4() CADA VEZ
    #   que se crea una instancia (no una sola vez al definir la clase,
    #   que es el bug clásico con default=[]).

    level: RiskLevel
    #      ↑
    #   Enum. Pydantic acepta "high" (string) o RiskLevel.HIGH (enum)
    #   y los convierte automáticamente. Si mandás "altísimo", ValidationError.

    field: str | None = None
    #             ↑
    #   Union type: acepta str o None. El = None es el default.
    #   En Python < 3.10 esto se escribía Optional[str].

    description: str
    #   Campo requerido. No tiene default. Si no lo pasás → ValidationError.

    requires_human_input: bool = False
    suggested_question: str | None = None
```

**Qué pasa cuando lo instanciás:**

```python
# Esto FUNCIONA → Pydantic asigna alert_id automáticamente
alerta = RiskAlert(
    level=RiskLevel.HIGH,
    description="No hay inputs definidos.",
    requires_human_input=True,
)
print(alerta.alert_id)  # UUID generado: 3f2a1b4c-...

# Esto FALLA → ValidationError con mensaje claro
alerta_rota = RiskAlert(
    level="altísimo",       # No existe en RiskLevel
    description="test",
)
# pydantic.ValidationError:
# 1 validation error for RiskAlert
# level
#   Input should be 'none', 'low', 'medium', 'high' or 'critical' [type=enum, ...]
```

## El campo `confidence` en `TaskSpec`: validación con restricciones numéricas

```python
# specs.py — líneas 87-92

confidence: float = Field(
    default=1.0,
    ge=0.0,    # greater than or equal to 0.0
    le=1.0,    # less than or equal to 1.0
    description="Confianza del agente en que la spec es ejecutable (0-1)"
)
```

`ge` y `le` son **constraints de Pydantic**. Si un agente intenta construir una spec
con `confidence=1.5`, Pydantic lanza `ValidationError` en la construcción, no cuando
el orquestador intente usar ese valor 50 líneas después.

```python
# Esto falla inmediatamente, no en tiempo de ejecución del pipeline
spec = TaskSpec(stage_id="1", title="test", description="x", confidence=1.5)
# ValidationError: confidence
#   Input should be less than or equal to 1 [type=less_than_equal, ...]
```

## `model_validator`: invariantes de negocio como contratos

Este es el uso más importante de Pydantic en el sistema. Un **model_validator** es
una función que Pydantic ejecuta **después de validar todos los campos individualmente**,
permitiendo validar reglas que involucran la relación entre campos.

```python
# specs.py — líneas 98-113

@model_validator(mode="after")
#                ↑
#   "mode=after" significa: ejecutar DESPUÉS de que todos los campos
#   fueron validados y asignados. El objeto ya existe cuando entra al validador.
#   Alternativa: mode="before" (recibe datos crudos antes de parsearlos).

def validate_blocked_has_alerts(self) -> "TaskSpec":
    """
    Invariante: si status=BLOCKED, debe existir al menos una
    RiskAlert con requires_human_input=True.
    """
    if self.status == SpecStatus.BLOCKED:
        #                            ↑
        #   En mode="after", self es el objeto ya construido.
        #   Podemos acceder a todos sus campos normalmente.

        has_hitl_alert = any(
            a.requires_human_input for a in self.risk_alerts
            #   ↑ Genera un iterador. `any()` se detiene en el primer True
            #   (no recorre toda la lista innecesariamente).
        )

        if not has_hitl_alert:
            raise ValueError(
                "Una spec en estado BLOCKED debe tener al menos una "
                "RiskAlert con requires_human_input=True."
                # ↑ Pydantic captura este ValueError y lo convierte
                #   en ValidationError con el mismo mensaje.
            )

    return self
    # ↑ OBLIGATORIO en mode="after": devolver self.
    #   Si olvidás el return, el objeto queda como None.
```

**Por qué esto importa en el sistema:** evita que el orquestador reciba un estado
`BLOCKED` sin saber por qué está bloqueado. La invariante garantiza que siempre
hay preguntas pendientes para mostrarle al usuario.

## `PipelineState`: la única fuente de verdad

```python
# specs.py — líneas 175-219

class PipelineState(BaseModel):
    pipeline_id:     UUID                         = Field(default_factory=uuid4)
    project_context: dict[str, Any]               = Field(default_factory=dict)
    specs:           dict[str, TaskSpec]           = Field(default_factory=dict)
    #                       ↑          ↑
    #   Clave: stage_id (str). Valor: TaskSpec completo.
    #   Permite acceder a cualquier spec por ID en O(1).

    results:         dict[str, ExecutionResult]   = Field(default_factory=dict)
    messages:        list[AgentMessage]           = Field(default_factory=list)
    pending_human:   list[RiskAlert]              = Field(default_factory=list)
    current_stage:   str | None                   = None
    is_blocked:      bool                         = False
```

**Por qué `default_factory=dict` y no `default={}`:**

```python
# Bug clásico de Python — NO hagas esto:
class Roto(BaseModel):
    data: dict = {}  # ← Este dict es COMPARTIDO entre todas las instancias

a = Roto()
b = Roto()
a.data["clave"] = "valor"
print(b.data)  # {"clave": "valor"} ← b está contaminado

# Correcto con Pydantic:
class Correcto(BaseModel):
    data: dict = Field(default_factory=dict)  # Nueva instancia por objeto
```

### Métodos de mutación controlada

```python
def add_spec(self, spec: TaskSpec) -> None:
    self.specs[spec.stage_id] = spec  # Escritura directa al dict interno
    self._touch()                     # Actualiza updated_at

def block(self, alerts: list[RiskAlert]) -> None:
    self.is_blocked = True
    self.pending_human.extend(alerts)  # extend() vs append(): agrega ELEMENTOS
    #                          ↑        de la lista, no la lista como elemento
    self._touch()

def unblock(self) -> None:
    self.is_blocked = False
    self.pending_human.clear()  # Limpia la lista in-place (más eficiente que = [])
    self._touch()
```

**Por qué estos métodos existen en el modelo y no en el orquestador:**
encapsulan las transiciones de estado. El orquestador llama `state.block(alerts)`,
no `state.is_blocked = True; state.pending_human.extend(alerts)`. Si la lógica
de bloqueo cambia, se cambia en un solo lugar.

---

# Módulo 2: Motor de Concurrencia (Asincronismo con Asyncio)

## El problema que asyncio resuelve

Python es single-threaded. Sin asyncio, cuando un agente llama a una API externa
o espera input del usuario, **todo el programa se detiene**. El agente B no puede
arrancar mientras el agente A espera una respuesta HTTP.

asyncio resuelve esto con un **event loop**: un bucle que coordina múltiples tareas
concurrentes, cediendo el control entre ellas cuando una tarea está esperando I/O.

```
Sin asyncio:
┌──────────────────────────────────────────────────────┐
│ Agente A ejecuta          │ espera 2s │ Agente A termina │
│ Agente B: BLOQUEADO       │ BLOQUEADO │ Agente B empieza │
└──────────────────────────────────────────────────────┘
                    Tiempo total: 4s

Con asyncio:
┌─────────────────────────────────────────────┐
│ Agente A ejecuta │ Agente B ejecuta │ ambos terminan │
│                  │ (mientras A espera I/O)  │
└─────────────────────────────────────────────┘
                    Tiempo total: ~2s
```

## `async def` y `await`: qué significan exactamente

```python
# agents.py — línea 47

async def run(self, spec: TaskSpec) -> ExecutionResult:
#   ↑
#   "async def" convierte esta función en una COROUTINE.
#   Una coroutine NO se ejecuta al llamarla. Crea un objeto coroutine.
#   Solo se ejecuta cuando alguien la espera con await.
```

```python
# Demostración del comportamiento:
import asyncio

async def mi_funcion():
    return 42

resultado = mi_funcion()    # NO ejecuta nada. Crea objeto coroutine.
print(resultado)            # <coroutine object mi_funcion at 0x...>

# Para ejecutarla:
valor = await mi_funcion()  # Solo funciona dentro de otra async def
# O desde código síncrono (el entry point):
valor = asyncio.run(mi_funcion())  # Crea event loop y lo ejecuta
```

## `await asyncio.sleep()`: por qué está en el código de agentes

```python
# agents.py — línea 275 (en CriticAgent._execute)
await asyncio.sleep(0.05)
```

Esto simula latencia real (llamada a LLM, consulta a BD, etc.). La versión síncrona
`time.sleep(0.05)` bloquearía el event loop entero. `await asyncio.sleep()` lo
**suspende** — devuelve el control al event loop para que procese otras tareas
durante esos 50ms.

En producción, este `await asyncio.sleep()` se reemplaza por el `await` real de la
librería que estés usando:

```python
# Ejemplo: llamada a OpenAI (que también es async)
response = await openai_client.chat.completions.create(
    model="gpt-4",
    messages=[{"role": "user", "content": spec.description}]
)
```

## El entry point: `asyncio.run()`

```python
# main.py — línea al final

if __name__ == "__main__":
    asyncio.run(main())
    #           ↑
    #   1. Crea un nuevo event loop
    #   2. Ejecuta la coroutine main() hasta que termina
    #   3. Cierra el event loop y limpia recursos
    #
    #   IMPORTANTE: asyncio.run() solo se llama UNA vez, en el entry point.
    #   Dentro del código async se usa await directamente.
```

## Por qué no usamos `asyncio.Queue` en este sistema

`asyncio.Queue` es una estructura de datos thread-safe para comunicación entre
tareas concurrentes. Es útil cuando múltiples agentes ejecutan **en paralelo real**
y necesitan un canal para pasar mensajes sin condiciones de carrera.

En este sistema, el pipeline es **secuencial por diseño** (Crítica → Ejecución → QA
en orden fijo). Agregar Queue para comunicación inter-agente agregaría complejidad
sin beneficio. Los agentes se comunican directamente a través del orquestador,
que mantiene `PipelineState` como registro compartido.

Si en el futuro necesitás ejecutar agentes en paralelo (por ejemplo, 3 etapas
independientes simultáneas), la arquitectura correcta sería:

```python
# Ejemplo de paralelismo futuro (no está en el sistema actual)
async def run_parallel_stages(stages: list[TaskSpec]) -> list[ExecutionResult]:
    tasks = [asyncio.create_task(executor.run(s)) for s in stages]
    return await asyncio.gather(*tasks)
    # gather() ejecuta todas las tareas concurrentemente y espera
    # que TODAS terminen antes de devolver resultados.
```

## `run_in_executor`: el puente entre código síncrono y asyncio

Esta es la parte más avanzada del sistema. `input()` es **bloqueante**: mientras
espera que el usuario escriba, congela el thread. En un event loop, esto congela
todas las tareas async.

```python
# orchestrator.py — líneas 63-65

loop = asyncio.get_event_loop()
#              ↑
#   Obtiene el event loop que está corriendo en este momento.
#   En Python 3.10+ se prefiere asyncio.get_running_loop() (más explícito).

response = await loop.run_in_executor(None, lambda: input(prompt_text))
#                     ↑               ↑       ↑
#                     │               │       └── La función bloqueante a ejecutar
#                     │               └── None = usar el ThreadPoolExecutor por defecto
#                     └── Delega la ejecución a un thread separado
#                         El event loop queda LIBRE mientras el thread espera input.
#                         Cuando el usuario escribe y presiona Enter, el thread
#                         devuelve el resultado y el await se resuelve.
```

**Desglose visual del flujo:**

```
Event Loop (main thread)          Thread separado (ThreadPoolExecutor)
────────────────────────          ────────────────────────────────────
await run_in_executor(...)   →    input("Tu respuesta: ")
                                  [esperando que el usuario escriba...]
[event loop sigue disponible]
[podría procesar otras tareas]
                                  usuario escribe "texto" + Enter
                             ←    devuelve "texto"
await se resuelve, response = "texto"
```

---

# Módulo 3: El Bucle de Pensamiento Crítico y Reflexión

## Arquitectura de las reglas: patrón Strategy con auto-descubrimiento

Las reglas de crítica están organizadas como **métodos estáticos** en la clase
`CriticRules`. Cada uno sigue la misma firma: recibe `TaskSpec`, devuelve
`RiskAlert | None`. Esta uniformidad es deliberada.

```python
# agents.py — líneas 83-90

class CriticRules:
    @staticmethod
    def check_empty_description(spec: TaskSpec) -> RiskAlert | None:
        ...

    @staticmethod
    def check_missing_inputs(spec: TaskSpec) -> RiskAlert | None:
        ...
```

**Por qué `@staticmethod`:** las reglas no necesitan estado propio ni acceso a la
instancia de `CriticRules`. Son funciones puras: misma entrada → mismo resultado.
`@staticmethod` lo documenta explícitamente y evita que alguien agregue estado
accidentalmente.

## Auto-descubrimiento de reglas en `__init__`

```python
# agents.py — líneas 264-271

def __init__(self):
    super().__init__(agent_id="AG-CRITIC", name="Agente Crítico")

    self._rules = [
        getattr(CriticRules, m)
        #       ↑              ↑
        #   Obtiene el atributo del método    El nombre del método (string)
        #   por nombre dinámicamente.

        for m in dir(CriticRules)
        #            ↑
        #   dir() devuelve lista de strings con TODOS los atributos de la clase:
        #   métodos, propiedades, métodos especiales (__init__, __class__, etc.)

        if m.startswith("check_") and callable(getattr(CriticRules, m))
        #  ↑                          ↑
        #  Filtra solo métodos         callable() verifica que el atributo
        #  que comienzan con check_    sea una función (no una propiedad o dato)
    ]
```

**Consecuencia práctica:** para agregar una nueva regla, **solo necesitás escribir
el método**. El `CriticAgent` la detecta automáticamente en el próximo ciclo sin
cambiar nada más.

```python
# Para agregar una regla nueva:
@staticmethod
def check_has_owner(spec: TaskSpec) -> RiskAlert | None:
    """Nueva regla: toda spec debe tener un owner definido en constraints."""
    if "owner" not in spec.constraints:
        return RiskAlert(
            level=RiskLevel.LOW,
            field="constraints",
            description="La etapa no tiene owner asignado.",
            requires_human_input=False,
        )
    return None
# ← Ya está. CriticAgent la ejecuta en el próximo init.
```

## Flujo de decisión dentro de `_execute`

Este es el corazón del Agente Crítico. Desglosado paso a paso:

```python
# agents.py — líneas 273-324

async def _execute(self, spec: TaskSpec) -> ExecutionResult:
    await asyncio.sleep(0.05)  # Simula latencia de llamada a LLM

    # ── Paso 1: Ejecutar todas las reglas ──────────────────────────────
    new_alerts: list[RiskAlert] = []

    for rule in self._rules:
        alert = rule(spec)
        #       ↑
        #   Llama al método estático pasando la spec.
        #   Devuelve RiskAlert si encontró un problema, None si no.

        if alert is not None:
            new_alerts.append(alert)
            logger.warning(
                f"[{self.agent_id}] Regla '{rule.__name__}' disparó alerta "
                #                              ↑
                #   __name__ es el nombre del método como string.
                #   "check_missing_inputs", no la función entera.
                f"[{alert.level.upper()}]: {alert.description[:80]}..."
                #                ↑                          ↑
                #   .upper() en Enum devuelve el valor en mayúsculas.   Trunca a 80 chars para logs.
            )

    # ── Paso 2: Combinar con alertas de iteraciones previas ────────────
    all_alerts = spec.risk_alerts + new_alerts
    #            ↑                    ↑
    #   Alertas que venían de         Alertas nuevas de esta iteración.
    #   ciclos anteriores (si QA      La suma crea una nueva lista;
    #   pidió revisión, por ej.)      no modifica ninguna de las originales.

    # ── Paso 3: Determinar el status resultante ────────────────────────
    needs_human = any(a.requires_human_input for a in new_alerts)
    #             ↑
    #   any() recorre el iterable y devuelve True en el primer elemento
    #   truthy. Si ninguno tiene requires_human_input=True, devuelve False.
    #   Se evalúa solo sobre new_alerts (no las previas, ya resueltas).

    has_high = any(a.level in (RiskLevel.HIGH, RiskLevel.CRITICAL) for a in new_alerts)

    # ── Paso 4: Árbol de decisión ──────────────────────────────────────
    if needs_human:
        new_status = SpecStatus.BLOCKED   # Requiere pausa + pregunta al humano
        confidence = 0.0                  # Sin confianza hasta que se resuelva
    elif has_high:
        new_status = SpecStatus.UNDER_REVIEW  # Problema serio pero no necesita humano
        confidence = max(0.3, spec.confidence - 0.3)
        #            ↑
        #   max() garantiza que la confianza no baje de 0.3.
        #   spec.confidence - 0.3 podría dar negativo.
    elif new_alerts:
        new_status = SpecStatus.UNDER_REVIEW  # Alertas menores
        confidence = max(0.5, spec.confidence - 0.1)
    else:
        new_status = SpecStatus.APPROVED  # Sin problemas → listo para ejecutar
        confidence = spec.confidence      # Mantiene la confianza original

    # ── Paso 5: Empaquetar resultado ──────────────────────────────────
    return ExecutionResult(
        spec_id    = spec.spec_id,
        stage_id   = spec.stage_id,
        agent_id   = self.agent_id,
        status     = new_status,    # ← Aquí el orquestador decide qué hacer
        output     = {
            "original_spec_id": str(spec.spec_id),
            "alerts_found":     len(new_alerts),
            "approved":         new_status == SpecStatus.APPROVED,
        },
        risk_alerts = all_alerts,   # ← Las alertas viajan en el resultado
        confidence  = confidence,
        error_message = (
            f"{len([a for a in new_alerts if a.requires_human_input])} "
            "problema(s) requieren input humano."
            if needs_human else None
            # ↑ Expresión condicional: valor_si_true if condición else valor_si_false
        ),
    )
```

## Mapa visual del flujo de decisión

```
TaskSpec entra a CriticAgent._execute()
         │
         ▼
┌─────────────────────────────────────────────┐
│ Ejecutar TODAS las CriticRules en orden     │
│ check_empty_description()                   │
│ check_missing_inputs()                      │
│ check_missing_outputs()        → new_alerts │
│ check_no_requirements()                     │
│ check_contradiction_inputs_outputs()        │
│ check_excessive_scope()                     │
│ check_low_confidence_threshold()            │
└─────────────────────────────────────────────┘
         │
         ▼
┌─────────────────────────────────────────────────────────┐
│ ¿Alguna alerta tiene requires_human_input=True?         │
│                                                         │
│  SÍ ──► status=BLOCKED, confidence=0.0                  │
│         El orquestador pausa y pregunta al humano        │
│                                                         │
│  NO ──► ¿Alguna alerta es HIGH o CRITICAL?              │
│                                                         │
│          SÍ ──► status=UNDER_REVIEW, confidence-=0.3   │
│                 El orquestador continúa con advertencia │
│                                                         │
│          NO ──► ¿Hay alertas menores?                   │
│                                                         │
│                  SÍ ──► status=UNDER_REVIEW, conf-=0.1 │
│                  NO ──► status=APPROVED                 │
│                         El ejecutor puede correr        │
└─────────────────────────────────────────────────────────┘
```

## La regla de contradicción lógica: detectando errores de negocio

```python
# agents.py — líneas 163-195

@staticmethod
def check_contradiction_inputs_outputs(spec: TaskSpec) -> RiskAlert | None:

    input_keys      = set(spec.inputs.keys())
    #                 ↑
    #   set() desde los keys del dict de inputs.
    #   Ejemplo: inputs={"user_id": "int", "token": "str"} → {"user_id", "token"}

    constraint_keys = set(spec.constraints)
    #   Los constraints son strings que representan campos "autogenerados"
    #   o "inyectados por el contexto" (no vienen de inputs externos).

    output_keys     = set(spec.outputs.keys())

    # Campos de output que no pueden trazarse a ningún input ni constraint
    untraceable = output_keys - input_keys - constraint_keys
    #             ↑
    #   Diferencia de sets: elementos que están en output_keys
    #   pero NO en input_keys ni en constraint_keys.
    #   Son campos que el agente "generaría de la nada".

    generated_fields = {"id", "created_at", "updated_at", "timestamp", "status"}
    untraceable -= generated_fields
    #   Resta campos que cualquier sistema genera automáticamente.
    #   No tiene sentido pedirle al usuario que declare de dónde viene "created_at".

    if untraceable:
        return RiskAlert(
            level=RiskLevel.HIGH,
            field="outputs",
            description=(
                f"Los campos de output {untraceable} no aparecen en los "
                "inputs ni en los constraints. ¿De dónde los obtiene el agente? "
                "Esto es un error lógico de negocio, no de código."
            ),
            requires_human_input=True,
            suggested_question=(
                f"Los campos {untraceable} aparecen en el output esperado pero "
                "no tienen fuente definida en los inputs. "
                "¿De dónde debe obtenerlos el sistema?"
            ),
        )
    return None
```

**Ejemplo concreto de por qué esto es importante:**

```python
# Etapa de evaluación crediticia
spec = TaskSpec(
    inputs  = {"user_id": "int"},           # Solo tenemos el ID
    outputs = {"credit_score": "float"},    # Queremos el score
)
# La regla detecta: credit_score ∉ {user_id} ∉ {}
# → El agente no puede CALCULAR un credit_score solo con un user_id
# → Falta declarar que necesita acceder a la API de scoring crediticio
# → Eso es un error de DISEÑO, no de código. Python no lo detectaría nunca.
```

---

# Módulo 4: Mecanismo de Interrupción Humana (Human-in-the-Loop)

## El flujo completo de un bloqueo, paso a paso

Cuando `CriticAgent` devuelve `status=BLOCKED`, el orquestador entra en este
flujo. Seguimos la ejecución desde `_run_stage`:

### Paso 1 — El orquestador detecta el bloqueo

```python
# orchestrator.py — líneas 141-153

if critic_result.status == SpecStatus.BLOCKED:
#  ↑
#  La condición se evalúa DESPUÉS de que CriticAgent ya corrió.
#  critic_result es el ExecutionResult que devolvió CriticAgent.

    resolved = await self._resolve_human_blocks(spec, critic_result)
    #          ↑
    #   await: espera a que _resolve_human_blocks termine.
    #   Esta función puede tardar MINUTOS (el tiempo que el humano tarda en responder).
    #   El event loop está libre durante ese tiempo.

    if not resolved:
        self.state.block(spec.pending_questions())
        #          ↑
        #   Si el usuario escribió "cancelar" o no respondió,
        #   el PipelineState queda en is_blocked=True.
        #   El pipeline externo (run_pipeline) detecta esto y se detiene.
        return  # Sale del _run_stage sin completar la etapa

    continue  # Vuelve al inicio del for loop → nueva iteración con spec actualizada
```

### Paso 2 — `_resolve_human_blocks`: el interrogatorio

```python
# orchestrator.py — líneas 227-279

async def _resolve_human_blocks(
    self,
    spec: TaskSpec,
    critic_result: ExecutionResult
) -> bool:  # True = todas resueltas, False = alguna sin respuesta

    # ── Marcar el PipelineState como bloqueado ────────────────────────
    self.state.block(
        [a for a in critic_result.risk_alerts if a.requires_human_input]
        # ↑ List comprehension: filtra solo alertas HITL del resultado del crítico
    )

    # ── Extraer solo las alertas que necesitan respuesta ─────────────
    blocked_alerts = [
        a for a in critic_result.risk_alerts if a.requires_human_input
    ]
    if not blocked_alerts:
        return True  # Nada que preguntar: sale inmediatamente

    print(f"\n⚠️  La etapa '{spec.title}' (ID: {spec.stage_id}) "
          f"tiene {len(blocked_alerts)} problema(s) que necesitan tu aclaración.\n")

    # ── Preguntar una por una ─────────────────────────────────────────
    all_resolved = True

    for alert in blocked_alerts:
        question = alert.suggested_question or alert.description
        #          ↑
        #   Si el Agente Crítico generó una pregunta sugerida, la usa.
        #   Si no, usa la descripción técnica del problema como fallback.

        response = await ask_human(
            question=question,
            context=f"Campo afectado: {alert.field or 'general'} | "
                    f"Nivel de riesgo: {alert.level}"
        )
        # ↑ await: aquí el sistema SE DETIENE hasta que el humano responde.

        if not response or response.lower() in ("skip", "omitir", "cancelar"):
            logger.warning(f"Alerta {alert.alert_id} no resuelta por el usuario.")
            all_resolved = False
            continue
            # ↑ continue: salta al siguiente alert del for, no detiene el loop.
            #   Si el usuario cancela una pregunta, sigue intentando las demás.

        # ── Incorporar la respuesta ────────────────────────────────────
        self._apply_human_response(spec, alert, response)
        logger.info(f"Alerta {alert.alert_id} resuelta con respuesta del usuario.")

    # ── Desbloquear si todo se resolvió ──────────────────────────────
    if all_resolved:
        self.state.unblock()
        spec.risk_alerts = [
            a for a in spec.risk_alerts if not a.requires_human_input
            # ↑ Elimina de la spec las alertas ya resueltas.
            #   Si no se limpian, la próxima iteración del Crítico las vería
            #   como alertas pendientes y volvería a bloquear.
        ]
        spec.status = SpecStatus.DRAFT  # Vuelve a borrador para re-crítica

    return all_resolved
```

### Paso 3 — `_apply_human_response`: incorporar la respuesta al estado

```python
# orchestrator.py — líneas 281-323

def _apply_human_response(
    self,
    spec: TaskSpec,
    alert: RiskAlert,
    response: str
) -> None:
    field = alert.field  # El campo de la spec que generó la alerta

    if field == "description":
        spec.description = response      # Reemplaza la descripción con la respuesta
        spec.confidence  = max(spec.confidence, 0.7)  # Confianza mínima de 0.7

    elif field == "inputs":
        # Parseo del formato "campo1: tipo1, campo2: tipo2"
        pairs = [p.strip() for p in response.split(",")]
        #        ↑                              ↑
        #   List comprehension con .strip()    Divide por coma: "a: int, b: str"
        #   para limpiar espacios.             → ["a: int", " b: str"]

        for pair in pairs:
            if ":" in pair:             # Solo parsea si tiene el formato esperado
                k, v = pair.split(":", 1)
                #                    ↑
                #   El segundo argumento de split() es maxsplit=1:
                #   divide en máximo 1 lugar. "a: dict[str, int]" →
                #   ["a", " dict[str, int]"] (no rompe el tipo genérico)
                spec.inputs[k.strip()] = v.strip()

        spec.confidence = max(spec.confidence, 0.7)

    elif field == "outputs":
        # Mismo parseo que inputs
        pairs = [p.strip() for p in response.split(",")]
        for pair in pairs:
            if ":" in pair:
                k, v = pair.split(":", 1)
                spec.outputs[k.strip()] = v.strip()
        spec.confidence = max(spec.confidence, 0.7)

    elif field == "confidence":
        # El usuario proveyó contexto para el campo de baja confianza
        spec.description += f"\n[Aclaración del usuario]: {response}"
        spec.confidence   = 0.8

    else:
        # Campo no reconocido: guardar en constraints como metadata
        spec.constraints.append(f"{field}: {response}")

    spec.touch()  # Actualiza updated_at en el objeto
```

### Paso 4 — La spec actualizada vuelve al Agente Crítico

Después de `_resolve_human_blocks`, el `continue` en `_run_stage` hace que el
`for iteration in range(...)` comience una nueva iteración:

```python
# orchestrator.py — líneas 128-153 (simplificado)

for iteration in range(1, MAX_ITERATIONS + 1):

    critic_result = await self.critic.run(spec)  # ← spec ahora tiene los datos del usuario

    if critic_result.status == SpecStatus.BLOCKED:
        resolved = await self._resolve_human_blocks(spec, critic_result)
        if not resolved:
            return
        continue  # ← AQUÍ: vuelve al inicio del for con spec actualizada
                  #         El Agente Crítico la evalúa de nuevo.
                  #         Si las respuestas fueron suficientes → APPROVED.
                  #         Si no → vuelve a preguntar (hasta MAX_ITERATIONS).

    if critic_result.status == SpecStatus.APPROVED:
        # Solo llega aquí si el Crítico no encontró problemas
        exec_result = await self.executor.run(spec)
        ...
```

## Diagrama temporal completo de un ciclo HITL

```
Iteración 1:
───────────────────────────────────────────────────────────────────
spec (DRAFT)  →  CriticAgent  →  BLOCKED (3 alertas HITL)
                                    │
                                    ▼
                              _resolve_human_blocks()
                                    │
                              Pregunta 1: "¿Descripción?"
                              [PAUSA — usuario escribe]
                              Usuario: "Procesar y validar registro..."
                              _apply_human_response(field="description")
                                    │
                              Pregunta 2: "¿Inputs?"
                              [PAUSA — usuario escribe]
                              Usuario: "user_data: dict, token: str"
                              _apply_human_response(field="inputs")
                                    │
                              Pregunta 3: "¿Outputs?"
                              [PAUSA — usuario escribe]
                              Usuario: "user_record: dict, valid: bool"
                              _apply_human_response(field="outputs")
                                    │
                              all_resolved = True
                              state.unblock()
                              spec.status = DRAFT
                              spec.risk_alerts limpiadas
                              continue ──────────────────────────────┐
Iteración 2:                                                         │
─────────────────────────────────────────────────────────────────── ◄┘
spec (DRAFT, ahora con descripción + inputs + outputs)
     │
     ▼
CriticAgent → APPROVED (sin alertas HITL)
     │
     ▼
ExecutorAgent → ExecutionResult(status=DONE)
     │
     ▼
QAAgent → DONE ✅
```

---

# Módulo 5: Despliegue de Prueba y Diagnóstico de Errores

## Configuración del entorno

### 1. Crear y activar entorno virtual

```bash
# Crear entorno virtual en la carpeta del proyecto
python3 -m venv .venv

# Activar (Linux/macOS)
source .venv/bin/activate

# Activar (Windows PowerShell)
.venv\Scripts\Activate.ps1

# Verificar que usás el Python del entorno
which python  # debe apuntar a .venv/bin/python
python --version  # debe ser 3.10+
```

### 2. Instalar dependencias

```bash
pip install "pydantic>=2.0,<3.0"

# Verificar instalación
python -c "import pydantic; print(pydantic.VERSION)"
# Output esperado: 2.x.x
```

### 3. Ejecutar el sistema

```bash
cd sdd_multiagent
python main.py
```

### Qué verás en la terminal

```
════════════════════════════════════════════════════════════
  SDD Multi-Agente — Sistema de Spec-Driven con HITL
════════════════════════════════════════════════════════════

Este sistema ejecutará 3 etapas:
  1. Spec ambigua      → te pedirá aclaraciones
  2. Spec completa     → flujo limpio sin interrupciones
  3. Contradicción lógica → detecta error de negocio, te consulta

15:42:01  INFO      sdd.orchestrator — Iniciando pipeline: 3 etapas
...
[AG-CRITIC] Regla 'check_empty_description' disparó alerta [HIGH]: ...
[AG-CRITIC] Regla 'check_missing_inputs' disparó alerta [HIGH]: ...

⚠️  La etapa 'Ingesta de datos del usuario' tiene 3 problema(s) que necesitan tu aclaración.

────────────────────────────────────────────────────────────
🔴  PIPELINE BLOQUEADO — Se requiere tu intervención
────────────────────────────────────────────────────────────
Contexto: Campo afectado: description | Nivel de riesgo: high

❓  ¿Podés ampliar la descripción de la etapa 'Ingesta de datos del usuario'?

> Tu respuesta: _   ← Escribís aquí y presionás Enter
```

### Respuestas sugeridas para la demo

**Etapa 1 — Pregunta de descripción:**
```
Recibir un JSON con datos del usuario via POST /api/users, validar campos obligatorios
(nombre, email, fecha_nacimiento) y guardar el registro en PostgreSQL
```

**Etapa 1 — Pregunta de inputs:**
```
user_payload: dict, api_key: str
```

**Etapa 1 — Pregunta de outputs:**
```
user_id: int, validation_errors: list
```

**Etapa 3 — Pregunta de contradicción lógica:**
```
Consumir la API externa de Equifax usando el user_id para obtener el score
```

## Lectura de logs: qué significa cada nivel

Los logs usan el módulo `logging` estándar de Python con el formato configurado en `main.py`:

```
15:42:01  INFO      sdd.agents — [AG-CRITIC] Iniciando etapa 1: Ingesta de datos
```

| Nivel      | Qué indica en este sistema |
|------------|---------------------------|
| `INFO`     | Transición normal: inicio/fin de etapa, etapa completada |
| `WARNING`  | Alerta detectada, etapa en UNDER_REVIEW, QA reprobó |
| `ERROR`    | Etapa bloqueada definitivamente, iteraciones agotadas |
| `CRITICAL` | Alerta de nivel CRITICAL → escalamiento directo al usuario |

## Diagnóstico de errores comunes

### Error 1: `pydantic.ValidationError`

```
pydantic_core._pydantic_core.ValidationError: 1 validation error for TaskSpec
confidence
  Input should be less than or equal to 1 [type=less_than_equal, input_value=1.5, ...]
```

**Qué pasó:** intentaste crear una `TaskSpec` con `confidence=1.5`.

**Dónde buscar:** el traceback apunta al archivo y línea donde se llama a `TaskSpec(...)`.
El mensaje dice exactamente qué campo falló y por qué.

**Cómo resolverlo:** ajustar el valor a `0.0 ≤ confidence ≤ 1.0`.

---

```
pydantic_core._pydantic_core.ValidationError: 1 validation error for TaskSpec
  Value error, Una spec en estado BLOCKED debe tener al menos una RiskAlert...
```

**Qué pasó:** intentaste construir o mutar una `TaskSpec` con `status=BLOCKED`
sin alertas HITL. El `model_validator` lo detectó.

**Cómo resolverlo:** antes de poner `status=BLOCKED`, asegurate de que
`risk_alerts` contiene al menos un elemento con `requires_human_input=True`.

---

### Error 2: `RuntimeError: no running event loop`

```
RuntimeError: no running event loop
```

**Qué pasó:** llamaste a `await` o `asyncio.run()` anidado fuera del contexto correcto.
Ejemplo clásico: llamar `asyncio.run()` dentro de una función que ya está corriendo
en un event loop.

**Cómo resolverlo:**

```python
# ❌ MAL — asyncio.run() dentro de función async
async def main():
    asyncio.run(otra_coroutine())  # Error: ya hay un event loop corriendo

# ✅ BIEN — await dentro de función async
async def main():
    await otra_coroutine()

# ✅ BIEN — asyncio.run() solo en el entry point síncrono
if __name__ == "__main__":
    asyncio.run(main())
```

---

### Error 3: La spec se bloquea infinitamente

**Síntoma:** el sistema sigue preguntando las mismas preguntas en cada iteración.

**Causa:** `_apply_human_response` no está actualizando el campo correcto porque
el `alert.field` no coincide con ninguno de los casos del `if/elif`.

**Diagnóstico:**

```python
# Agregar este log temporalmente en _apply_human_response
def _apply_human_response(self, spec, alert, response):
    print(f"DEBUG: field='{alert.field}', response='{response[:50]}'")
    field = alert.field
    ...
```

Si el campo no coincide con `description`, `inputs`, `outputs` ni `confidence`,
cae al `else` que guarda en `constraints`. La próxima iteración del crítico
vuelve a detectar el campo vacío porque nunca se llenó.

**Solución:** agregar el caso correspondiente en `_apply_human_response`.

---

### Error 4: `AttributeError` en un agente

```
AttributeError: 'NoneType' object has no attribute 'stage_id'
```

**Qué pasó:** el `model_validator` en modo `"after"` devolvió `None` en lugar
de `self`. Error clásico cuando se olvida el `return self` final.

**Checklist:** cualquier `@model_validator(mode="after")` debe terminar con:

```python
@model_validator(mode="after")
def mi_validador(self) -> "MiModelo":
    # ... lógica de validación ...
    return self  # ← OBLIGATORIO. Sin esto, el objeto creado es None.
```

---

### Error 5: El agente ejecutor rechaza la spec

```
15:42:05  ERROR  sdd.agents — [AG-EXEC] Etapa 1 finalizada → status=failed confidence=0.00
Precondición violada: spec en estado 'draft', solo se ejecutan specs APPROVED.
```

**Qué pasó:** el orquestador envió una spec al ejecutor sin que pasara por el
crítico primero, o el crítico devolvió `UNDER_REVIEW` y el orquestador la marcó
como `APPROVED` antes de tiempo.

**Cómo rastrear:** buscar en el log del orquestador dónde se llama `executor.run(spec)`.
Verificar que la condición previa sea `critic_result.status == SpecStatus.APPROVED`.

---

## Extender el sistema: checklist mínimo

Para agregar un agente ejecutor real (por ejemplo, uno que llame a OpenAI):

```python
# 1. Crear subclase de BaseAgent
class LLMExecutorAgent(BaseAgent):
    def __init__(self, api_key: str):
        super().__init__(agent_id="AG-LLM", name="Agente LLM")
        self.client = AsyncOpenAI(api_key=api_key)  # cliente async

    async def _execute(self, spec: TaskSpec) -> ExecutionResult:
        # 2. Verificar precondición
        if spec.status != SpecStatus.APPROVED:
            return ExecutionResult(
                spec_id=spec.spec_id, stage_id=spec.stage_id,
                agent_id=self.agent_id, status=SpecStatus.FAILED,
                output={}, confidence=0.0,
                error_message="Spec no aprobada"
            )

        # 3. Lógica real
        response = await self.client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": spec.description}]
        )
        content = response.choices[0].message.content

        # 4. Devolver ExecutionResult
        return ExecutionResult(
            spec_id=spec.spec_id, stage_id=spec.stage_id,
            agent_id=self.agent_id,
            status=SpecStatus.DONE,
            output={"generated_content": content},
            confidence=0.9
        )

# 5. Registrar en el orquestador
orchestrator.executor = LLMExecutorAgent(api_key="sk-...")
```

El sistema de crítica, HITL y QA funciona exactamente igual — solo cambia
el agente que produce el resultado.
