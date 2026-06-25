"""
generator.py — Agente Generador de Specs.

Recibe una idea en texto libre y produce una lista de TaskSpec válidas
llamando a OpenAI. El output del LLM es JSON estructurado; Pydantic valida
cada spec antes de que llegue al orquestador.

Flujo:
    idea (str)
        ↓
    GeneratorAgent._execute()
        ↓
    OpenAI API  →  JSON con lista de specs
        ↓
    _parse_specs()  →  valida con Pydantic, descarta malformadas
        ↓
    list[TaskSpec]  →  al orquestador existente
"""

from __future__ import annotations

import json
import logging
import os
from textwrap import dedent

from openai import AsyncOpenAI
from pydantic import BaseModel, ValidationError

from specs import ExecutionResult, RiskAlert, RiskLevel, SpecStatus, TaskSpec

logger = logging.getLogger("sdd.generator")


# ─────────────────────────────────────────────
#  Schema que el LLM debe respetar
# ─────────────────────────────────────────────

# Le pasamos esto al LLM como referencia explícita de qué campos generar.
# Solo incluimos los campos que el LLM debe completar — los que tienen
# default_factory (spec_id, created_at, etc.) los omitimos: Pydantic los genera.
TASKSPEC_SCHEMA = {
    "stage_id":     "string — número o letra que identifica la etapa (ej: '1', '2a')",
    "title":        "string — nombre corto de la etapa (máx 60 chars)",
    "description":  "string — qué hace esta etapa, con suficiente detalle (mín 50 chars)",
    "inputs":       "object — campos de entrada con su tipo (ej: {'user_id': 'int'})",
    "outputs":      "object — campos de salida con su tipo (ej: {'report_path': 'str'})",
    "requirements": "array de strings — criterios EARS en formato 'R<etapa>.<n>: <criterio>'",
    "constraints":  "array de strings — campos que el agente puede generar internamente",
    "confidence":   "float entre 0.0 y 1.0 — qué tan completa está la spec",
}

SYSTEM_PROMPT = dedent("""
    Sos un arquitecto de software experto en Spec-Driven Design.
    Tu trabajo es descomponer una idea de producto en etapas ejecutables.

    Dado una descripción de un proyecto, debés producir una lista de specs técnicas.
    Cada spec representa UNA etapa cohesiva del pipeline: una responsabilidad clara,
    ejecutable en una sola sesión, con inputs y outputs bien definidos.

    REGLAS ESTRICTAS:
    - Cada etapa debe tener UNA sola responsabilidad. No mezcles "diseñar + implementar".
    - Los outputs de una etapa deben aparecer como inputs de la siguiente si hay dependencia.
    - Cada spec necesita al menos 1 requisito EARS en formato: "R<stage_id>.<n>: CUANDO <trigger>, el sistema DEBE <comportamiento>"
    - La descripción debe tener al menos 50 caracteres. Sin vaguedades.
    - confidence entre 0.7 y 1.0 si la spec está completa. Menos si hay ambigüedad.

    REGLA CRÍTICA — constraints:
    Todo campo de "outputs" que el agente PRODUCE INTERNAMENTE (no lo recibe de inputs)
    DEBE aparecer también en "constraints". Sin excepción.
    Ejemplos de campos que van en constraints:
      - Una conexión a base de datos que el agente abre: "db_connection"
      - Un schema que el agente diseña desde cero: "schema_definition"
      - Un resultado de clasificación que el agente calcula: "classified_data"
      - Un status de operación que el agente genera: "insert_status", "operation_result"
      - Un ID autogenerado: "record_id", "upload_id"
      - Cualquier objeto que el agente construye sin recibirlo como input

    REGLA CRÍTICA — etapa 1 sin inputs previos:
    La primera etapa del pipeline NO tiene inputs de etapas anteriores.
    Sus inputs son los datos que el USUARIO provee al sistema.
    Ejemplo: si el sistema recibe texto o URLs del usuario, la etapa 1 tiene:
      inputs: {"user_input": "str", "input_type": "str"}
    Nunca dejes inputs vacío en la etapa 1 — siempre hay algo que el usuario provee.

    FORMATO DE RESPUESTA:
    Respondé ÚNICAMENTE con un objeto JSON válido, sin texto antes ni después, sin markdown.
    El objeto debe tener una sola clave "specs" con un array de specs.

    Schema de cada spec:
""" + json.dumps(TASKSPEC_SCHEMA, indent=2, ensure_ascii=False))


# ─────────────────────────────────────────────
#  Modelo intermedio para parsear el JSON del LLM
# ─────────────────────────────────────────────

class RawSpec(BaseModel):
    """
    Versión relajada de TaskSpec para parsear el JSON crudo del LLM.
    Acepta campos faltantes con defaults seguros antes de construir TaskSpec.
    Si el LLM omite un campo, no explota aquí — el AG-CRITIC lo detecta después.
    """
    stage_id:     str
    title:        str
    description:  str             = ""
    inputs:       dict            = {}
    outputs:      dict            = {}
    requirements: list[str]       = []
    constraints:  list[str]       = []
    confidence:   float           = 0.8


class GeneratorResponse(BaseModel):
    """Envelope del JSON que devuelve el LLM."""
    specs: list[RawSpec]


# ─────────────────────────────────────────────
#  Agente Generador
# ─────────────────────────────────────────────

class GeneratorAgent:
    """
    Convierte una idea en texto libre en una lista de TaskSpec.

    No hereda de BaseAgent porque su contrato de entrada/salida es diferente:
    recibe un string (la idea) y devuelve list[TaskSpec], no ExecutionResult.
    Es el único punto de entrada al pipeline desde el exterior.
    """

    def __init__(self, api_key: str | None = None, model: str = "gpt-4o-mini"):
        self.client = AsyncOpenAI(
            api_key=api_key or os.environ.get("OPENAI_API_KEY")
            # Si no se pasa api_key, lee de la variable de entorno.
            # AsyncOpenAI es la versión async del cliente — compatible con await.
        )
        self.model = model

    async def generate(self, idea: str) -> list[TaskSpec]:
        """
        Punto de entrada principal.
        Devuelve lista de TaskSpec válidas. Puede devolver lista vacía si
        el LLM falla o produce JSON irrecuperable — el llamador debe manejarlo.
        """
        logger.info(f"[AG-GENERATOR] Generando specs para idea de {len(idea)} chars")

        raw_json = await self._call_llm(idea)
        if raw_json is None:
            return []

        specs = self._parse_specs(raw_json)
        logger.info(f"[AG-GENERATOR] {len(specs)} specs generadas y validadas")
        return specs

    async def _call_llm(self, idea: str) -> str | None:
        """
        Llama a OpenAI y devuelve el string JSON crudo.
        Maneja errores de red y de la API sin crashear el pipeline.
        """
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                temperature=0.3,
                # Temperatura baja: queremos output estructurado y consistente,
                # no creatividad. 0.3 da cierta variedad sin volverse impredecible.
                response_format={"type": "json_object"},
                # Fuerza al modelo a devolver JSON válido.
                # Disponible en gpt-4o, gpt-4o-mini, gpt-4-turbo.
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user",   "content": f"Idea del proyecto:\n\n{idea}"},
                ],
                max_tokens=4000,
            )
            content = response.choices[0].message.content
            logger.debug(f"[AG-GENERATOR] Respuesta cruda del LLM:\n{content}")
            return content

        except Exception as exc:
            # Captura genérica: errores de red, timeout, rate limit, API key inválida.
            # No crashea el pipeline — devuelve None y el llamador decide qué hacer.
            logger.error(f"[AG-GENERATOR] Error llamando a OpenAI: {exc}")
            return None

    def _parse_specs(self, raw_json: str) -> list[TaskSpec]:
        """
        Parsea el JSON crudo del LLM y construye objetos TaskSpec validados.

        Estrategia de tolerancia:
        - Si el JSON entero está malformado → devuelve [] (no hay nada que salvar)
        - Si una spec individual falla validación → la descarta y sigue con las demás
          (mejor tener 3 specs buenas que fallar por una malformada)
        """
        # ── Paso 1: parsear el JSON crudo ─────────────────────────────
        try:
            data = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            logger.error(f"[AG-GENERATOR] JSON inválido del LLM: {exc}")
            return []

        # ── Paso 2: validar la estructura del envelope ────────────────
        try:
            envelope = GeneratorResponse.model_validate(data)
            # model_validate() es el método de Pydantic v2 para validar desde dict.
            # Equivalente a GeneratorResponse(**data) pero más explícito.
        except ValidationError as exc:
            logger.error(f"[AG-GENERATOR] Estructura de respuesta inválida: {exc}")
            return []

        # ── Paso 3: convertir cada RawSpec en TaskSpec ────────────────
        specs: list[TaskSpec] = []

        for i, raw in enumerate(envelope.specs):
            try:
                spec = TaskSpec(
                    stage_id     = raw.stage_id,
                    title        = raw.title,
                    description  = raw.description,
                    inputs       = raw.inputs,
                    outputs      = raw.outputs,
                    requirements = raw.requirements,
                    constraints  = raw.constraints,
                    confidence   = raw.confidence,
                    # status, risk_alerts, etc. usan sus defaults — DRAFT y lista vacía
                )
                specs.append(spec)
                logger.info(
                    f"[AG-GENERATOR] Spec {raw.stage_id} '{raw.title}' "
                    f"validada (confidence={raw.confidence:.0%})"
                )
            except ValidationError as exc:
                # Esta spec específica tiene un problema que RawSpec no detectó
                # (ej: confidence fuera de rango, stage_id vacío).
                # La descartamos con un warning pero seguimos con las demás.
                logger.warning(
                    f"[AG-GENERATOR] Spec {i+1} descartada por ValidationError: "
                    f"{exc.errors()[0]['msg']}"
                )

        return specs