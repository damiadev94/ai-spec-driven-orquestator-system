"""
agents.py — Clase base abstracta de agentes y Agente Crítico.

Filosofía:
- Todo agente recibe una TaskSpec, ejecuta su trabajo y devuelve ExecutionResult.
- El CriticAgent es un paso intermedio obligatorio: evalúa la spec ANTES de
  que el ejecutor la procese, detectando problemas lógicos, campos faltantes
  o contradicciones internas.
- Si el CriticAgent detecta ambigüedad irrecuperable, marca la spec como
  BLOCKED y la devuelve al orquestador para consulta humana.
- Ningún agente "adivina" datos críticos ausentes.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from typing import Any

from specs import (
    ExecutionResult,
    RiskAlert,
    RiskLevel,
    SpecStatus,
    TaskSpec,
)

logger = logging.getLogger("sdd.agents")


# ─────────────────────────────────────────────
#  Clase base abstracta
# ─────────────────────────────────────────────

class BaseAgent(ABC):
    """
    Todo agente del sistema hereda de esta clase.
    Expone un único punto de entrada: `run(spec)`.
    El método `_execute` contiene la lógica específica del rol.
    """

    def __init__(self, agent_id: str, name: str):
        self.agent_id = agent_id
        self.name     = name

    async def run(self, spec: TaskSpec) -> ExecutionResult:
        """
        Punto de entrada estándar. Loguea inicio/fin y delega a _execute.
        Si _execute lanza una excepción no controlada, la transforma en
        ExecutionResult con status=FAILED (nunca falla catastrófico silencioso).
        """
        logger.info(f"[{self.agent_id}] Iniciando etapa {spec.stage_id}: {spec.title}")
        try:
            result = await self._execute(spec)
        except Exception as exc:
            logger.error(f"[{self.agent_id}] Excepción no controlada: {exc}", exc_info=True)
            result = ExecutionResult(
                spec_id       = spec.spec_id,
                stage_id      = spec.stage_id,
                agent_id      = self.agent_id,
                status        = SpecStatus.FAILED,
                output        = {},
                confidence    = 0.0,
                error_message = f"Excepción no controlada: {exc}",
            )
        logger.info(
            f"[{self.agent_id}] Etapa {spec.stage_id} finalizada → "
            f"status={result.status} confidence={result.confidence:.2f}"
        )
        return result

    @abstractmethod
    async def _execute(self, spec: TaskSpec) -> ExecutionResult:
        """Implementación específica del rol. Subclases deben sobreescribir."""
        ...


# ─────────────────────────────────────────────
#  Reglas de crítica (lógica de negocio explícita)
# ─────────────────────────────────────────────

class CriticRules:
    """
    Contiene las reglas de evaluación crítica. Cada regla es un método
    que recibe una TaskSpec y retorna una RiskAlert o None.

    AGREGAR NUEVAS REGLAS: añadir un método `check_*` que siga la firma.
    El CriticAgent las descubre automáticamente por convención de nombre.
    """

    @staticmethod
    def check_empty_description(spec: TaskSpec) -> RiskAlert | None:
        if not spec.description or len(spec.description.strip()) < 20:
            return RiskAlert(
                level=RiskLevel.HIGH,
                field="description",
                description=(
                    "La descripción tiene menos de 20 caracteres. "
                    "Sin una descripción clara el agente ejecutor no puede "
                    "determinar el alcance de la tarea."
                ),
                requires_human_input=True,
                suggested_question=(
                    "¿Podés ampliar la descripción de la etapa "
                    f"'{spec.title}'? ¿Qué debe producir exactamente?"
                ),
            )
        return None

    @staticmethod
    def check_missing_inputs(spec: TaskSpec) -> RiskAlert | None:
        if not spec.inputs:
            # La etapa 1 puede no tener inputs de etapas anteriores —
            # es válido si recibe datos directamente del usuario.
            # Solo bloqueamos si NO es la primera etapa.
            if spec.stage_id == "1":
                return RiskAlert(
                    level=RiskLevel.LOW,
                    field="inputs",
                    description=(
                        "Etapa 1 sin inputs declarados. "
                        "Se asume que recibe input directo del usuario."
                    ),
                    requires_human_input=False,
                )
            return RiskAlert(
                level=RiskLevel.HIGH,
                field="inputs",
                description=(
                    "No se definieron inputs para la etapa. "
                    "El ejecutor no sabe qué datos recibe."
                ),
                requires_human_input=True,
                suggested_question=(
                    f"¿Qué datos de entrada necesita la etapa '{spec.title}'? "
                    "Indicá nombre y tipo (ej. user_id: int, config: dict)."
                ),
            )
        return None

    @staticmethod
    def check_missing_outputs(spec: TaskSpec) -> RiskAlert | None:
        if not spec.outputs:
            return RiskAlert(
                level=RiskLevel.MEDIUM,
                field="outputs",
                description=(
                    "No se definieron outputs esperados. "
                    "QA no podrá validar el resultado de esta etapa."
                ),
                requires_human_input=True,
                suggested_question=(
                    f"¿Qué debe entregar la etapa '{spec.title}'? "
                    "Describí el formato y campos del output esperado."
                ),
            )
        return None

    @staticmethod
    def check_no_requirements(spec: TaskSpec) -> RiskAlert | None:
        if not spec.requirements:
            return RiskAlert(
                level=RiskLevel.MEDIUM,
                field="requirements",
                description=(
                    "Sin requisitos EARS asociados, QA no tiene criterios "
                    "objetivos para validar esta etapa."
                ),
                requires_human_input=False,
                suggested_question=None,
            )
        return None

    @staticmethod
    def check_contradiction_inputs_outputs(spec: TaskSpec) -> RiskAlert | None:
        """
        Detecta contradicción de negocio: si el output declara un campo
        que no aparece ni en los inputs ni en los constraints, es una
        transformación de datos sin fuente definida.
        """
        input_keys      = set(spec.inputs.keys())
        constraint_keys = set(spec.constraints)
        output_keys     = set(spec.outputs.keys())

        # Campos de output que no pueden trazarse a ningún input ni constraint
        untraceable = output_keys - input_keys - constraint_keys
        # Excluir campos genéricos que los agentes suelen generar (timestamps, IDs)
        generated_fields = {"id", "created_at", "updated_at", "timestamp", "status"}
        untraceable -= generated_fields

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

    @staticmethod
    def check_excessive_scope(spec: TaskSpec) -> RiskAlert | None:
        """
        Señal de que la etapa es demasiado grande: más de 8 requisitos
        o descripción que mezcla verbos de naturaleza distinta
        (diseñar + implementar + testear en la misma etapa).
        """
        mixed_verbs = {"diseñar", "implementar", "codificar", "testear",
                       "desplegar", "validar", "crear", "migrar"}
        desc_words  = set(spec.description.lower().split())
        found_verbs = desc_words & mixed_verbs

        if len(spec.requirements) > 8 or len(found_verbs) >= 3:
            return RiskAlert(
                level=RiskLevel.MEDIUM,
                field="description",
                description=(
                    f"La etapa parece demasiado amplia: {len(spec.requirements)} "
                    f"requisitos y verbos mixtos detectados: {found_verbs}. "
                    "Considerá dividirla en sub-etapas (4a, 4b...)."
                ),
                requires_human_input=False,
            )
        return None

    @staticmethod
    def check_low_confidence_threshold(spec: TaskSpec) -> RiskAlert | None:
        """
        Si la confianza declarada por el agente generador es menor a 0.5,
        hay un problema que el propio generador detectó pero no escaló.
        """
        if spec.confidence < 0.5:
            return RiskAlert(
                level=RiskLevel.HIGH,
                field="confidence",
                description=(
                    f"El agente generador declaró confianza de {spec.confidence:.0%}. "
                    "Esto indica que el propio agente identificó problemas "
                    "que no pudo resolver internamente."
                ),
                requires_human_input=True,
                suggested_question=(
                    f"El agente que generó la etapa '{spec.title}' tiene baja "
                    f"confianza ({spec.confidence:.0%}). "
                    "¿Qué información adicional podés proveer para clarificarla?"
                ),
            )
        return None


# ─────────────────────────────────────────────
#  Agente Crítico
# ─────────────────────────────────────────────

class CriticAgent(BaseAgent):
    """
    Evalúa críticamente una TaskSpec ANTES de que el ejecutor la procese.

    Comportamiento:
    - Ejecuta todas las reglas definidas en CriticRules.
    - Si detecta alertas con requires_human_input=True → marca BLOCKED.
    - Si detecta alertas de nivel MEDIUM o HIGH sin HITL → marca UNDER_REVIEW
      pero permite continuar con confidence reducida.
    - Si no detecta problemas → aprueba (APPROVED).
    - NUNCA asume ni completa datos faltantes por su cuenta.
    """

    def __init__(self):
        super().__init__(agent_id="AG-CRITIC", name="Agente Crítico")
        # Descubrimiento automático de reglas por convención de nombre
        self._rules = [
            getattr(CriticRules, m)
            for m in dir(CriticRules)
            if m.startswith("check_") and callable(getattr(CriticRules, m))
        ]

    async def _execute(self, spec: TaskSpec) -> ExecutionResult:
        # Simula trabajo asíncrono real (I/O, llamada a LLM, etc.)
        await asyncio.sleep(0.05)

        new_alerts: list[RiskAlert] = []
        for rule in self._rules:
            alert = rule(spec)
            if alert is not None:
                new_alerts.append(alert)
                logger.warning(
                    f"[{self.agent_id}] Regla '{rule.__name__}' disparó alerta "
                    f"[{alert.level.upper()}]: {alert.description[:80]}..."
                )

        # Combinar con alertas previas (puede venir con alertas de iteraciones anteriores)
        all_alerts = spec.risk_alerts + new_alerts

        # Determinar status resultante
        needs_human = any(a.requires_human_input for a in new_alerts)
        has_high    = any(a.level in (RiskLevel.HIGH, RiskLevel.CRITICAL) for a in new_alerts)

        if needs_human:
            new_status  = SpecStatus.BLOCKED
            confidence  = 0.0
        elif has_high:
            new_status  = SpecStatus.UNDER_REVIEW
            confidence  = max(0.3, spec.confidence - 0.3)
        elif new_alerts:
            new_status  = SpecStatus.UNDER_REVIEW
            confidence  = max(0.5, spec.confidence - 0.1)
        else:
            new_status  = SpecStatus.APPROVED
            confidence  = spec.confidence

        return ExecutionResult(
            spec_id     = spec.spec_id,
            stage_id    = spec.stage_id,
            agent_id    = self.agent_id,
            status      = new_status,
            output      = {
                "original_spec_id": str(spec.spec_id),
                "alerts_found":     len(new_alerts),
                "approved":         new_status == SpecStatus.APPROVED,
            },
            risk_alerts = all_alerts,
            confidence  = confidence,
            error_message = (
                f"{len([a for a in new_alerts if a.requires_human_input])} "
                "problema(s) requieren input humano."
                if needs_human else None
            ),
        )


# ─────────────────────────────────────────────
#  Agente Escritor de Specs
# ─────────────────────────────────────────────

class SpecWriterAgent(BaseAgent):
    """
    Consolida una TaskSpec aprobada en un documento Markdown estructurado.

    Recibe la spec validada por el Crítico (con todos los campos completos
    gracias al ciclo HITL) y produce tres secciones del documento SDD:
    - Sección de requisito EARS para requirements.md
    - Sección de diseño para design.md
    - Tarea ejecutable para tasks.md

    El output["markdown_*"] es lo que el pipeline final ensambla en archivos.
    """

    # Alias para que el orquestador lo encuentre con el nombre genérico
    def __init__(self, agent_id: str = "AG-SPEC-WRITER", name: str = "Agente Escritor de Specs"):
        super().__init__(agent_id=agent_id, name=name)

    async def _execute(self, spec: TaskSpec) -> ExecutionResult:
        if spec.status != SpecStatus.APPROVED:
            return ExecutionResult(
                spec_id       = spec.spec_id,
                stage_id      = spec.stage_id,
                agent_id      = self.agent_id,
                status        = SpecStatus.FAILED,
                output        = {},
                confidence    = 0.0,
                error_message = (
                    f"Precondición violada: spec en estado '{spec.status}', "
                    "solo se procesan specs APPROVED."
                ),
            )

        await asyncio.sleep(0.05)

        # ── Sección para requirements.md ─────────────────────────────
        req_lines = [f"## Etapa {spec.stage_id}: {spec.title}\n"]
        if spec.requirements:
            for req in spec.requirements:
                req_lines.append(f"- **{req}**")
        else:
            req_lines.append("- *(sin requisitos EARS definidos)*")

        # ── Sección para design.md ───────────────────────────────────
        inputs_fmt  = "\n".join(
            f"  - `{k}`: {v}" for k, v in spec.inputs.items()
        ) or "  - *(sin inputs definidos)*"

        outputs_fmt = "\n".join(
            f"  - `{k}`: {v}" for k, v in spec.outputs.items()
        ) or "  - *(sin outputs definidos)*"

        constraints_fmt = (
            "\n".join(f"  - {c}" for c in spec.constraints)
            if spec.constraints else "  - *(ninguna)*"
        )

        design_section = f"""## Etapa {spec.stage_id}: {spec.title}

**Descripción:** {spec.description}

**Confianza:** {spec.confidence:.0%}

**Inputs:**
{inputs_fmt}

**Outputs:**
{outputs_fmt}

**Constraints / campos autogenerados:**
{constraints_fmt}
"""

        # ── Sección para tasks.md ────────────────────────────────────
        reqs_ref = ", ".join(spec.requirements) if spec.requirements else "—"
        deps     = f"Etapa {int(spec.stage_id) - 1}" if spec.stage_id.isdigit() and int(spec.stage_id) > 1 else "—"

        task_section = f"""## Tarea {spec.stage_id}: {spec.title}

| Campo       | Valor |
|-------------|-------|
| Agente      | Por definir |
| Dependencias| {deps} |
| Requisitos  | {reqs_ref} |
| Estado      | pendiente |

**Criterio de completitud:** todos los outputs declarados deben estar presentes
y los requisitos {reqs_ref} deben ser verificables en el resultado.
"""

        output = {
            "stage_id":          spec.stage_id,
            "title":             spec.title,
            "markdown_req":      "\n".join(req_lines),
            "markdown_design":   design_section,
            "markdown_task":     task_section,
            "requirements_ids":  spec.requirements,
            "confidence":        spec.confidence,
        }

        return ExecutionResult(
            spec_id    = spec.spec_id,
            stage_id   = spec.stage_id,
            agent_id   = self.agent_id,
            status     = SpecStatus.DONE,
            output     = output,
            confidence = spec.confidence,
        )


# Alias para compatibilidad con el orquestador existente
ExecutorAgent = SpecWriterAgent


# ─────────────────────────────────────────────
#  Agente QA
# ─────────────────────────────────────────────

class QAAgent(BaseAgent):
    """
    Valida que el SpecWriterAgent produjo un documento completo y coherente.

    Checklist por spec (construido directamente desde los requisitos EARS):
    - Los tres documentos markdown fueron generados (req, design, task)
    - La descripción en design.md tiene al menos 50 chars
    - Los inputs y outputs están documentados
    - Todos los IDs de requisitos aparecen en el documento de requisitos
    - La confianza final es >= 0.7
    """

    def __init__(self):
        super().__init__(agent_id="AG-QA", name="Agente QA")

    async def _execute(self, spec: TaskSpec) -> ExecutionResult:
        await asyncio.sleep(0.05)

        output     = spec.outputs   # El output del SpecWriterAgent, pasado via spec
        alerts:    list[RiskAlert] = []
        failed:    list[str]       = []

        # ── Check 1: documentos markdown presentes ────────────────────
        for doc_key in ("markdown_req", "markdown_design", "markdown_task"):
            if not output.get(doc_key, "").strip():
                failed.append(f"documento '{doc_key}' ausente o vacío")
                alerts.append(RiskAlert(
                    level=RiskLevel.HIGH,
                    field=doc_key,
                    description=f"El documento {doc_key} no fue generado.",
                    requires_human_input=False,
                ))

        # ── Check 2: descripción suficiente en design ─────────────────
        design = output.get("markdown_design", "")
        if len(design) < 100:
            failed.append("design.md demasiado corto")
            alerts.append(RiskAlert(
                level=RiskLevel.MEDIUM,
                field="markdown_design",
                description="La sección de diseño tiene menos de 100 caracteres.",
                requires_human_input=False,
            ))

        # ── Check 3: requisitos EARS referenciados en el documento ────
        req_doc    = output.get("markdown_req", "")
        req_ids    = output.get("requirements_ids", spec.requirements)
        missing_in_doc = [r for r in req_ids if r.split(":")[0] not in req_doc]
        if missing_in_doc:
            failed.append(f"requisitos no documentados: {missing_in_doc}")
            alerts.append(RiskAlert(
                level=RiskLevel.HIGH,
                field="markdown_req",
                description=(
                    f"Los requisitos {missing_in_doc} no aparecen en el "
                    "documento de requisitos generado."
                ),
                requires_human_input=False,
            ))

        # ── Check 4: confianza mínima ────────────────────────────────
        final_confidence = output.get("confidence", spec.confidence)
        if final_confidence < 0.7:
            failed.append(f"confianza final {final_confidence:.0%} < 70%")
            alerts.append(RiskAlert(
                level=RiskLevel.MEDIUM,
                field="confidence",
                description=(
                    f"La spec tiene confianza de {final_confidence:.0%}. "
                    "Hay ambigüedades sin resolver."
                ),
                requires_human_input=False,
            ))

        status = SpecStatus.DONE if not failed else SpecStatus.FAILED

        return ExecutionResult(
            spec_id     = spec.spec_id,
            stage_id    = spec.stage_id,
            agent_id    = self.agent_id,
            status      = status,
            output      = {
                "checks_passed":  not failed,
                "checks_failed":  failed,
                "requirements_validated": req_ids,
            },
            risk_alerts = alerts,
            confidence  = 1.0 if not failed else 0.3,
        )