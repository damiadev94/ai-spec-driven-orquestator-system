"""
orchestrator.py — Orquestador del pipeline SDD Multi-Agente.

Responsabilidades:
1. Mantener el PipelineState como única fuente de verdad.
2. Ejecutar el ciclo: Generación → Crítica → (¿Bloqueado? → Preguntar humano) → Ejecución → QA.
3. Gestionar el canal de input humano de forma asíncrona, sin bloquear el event loop.
4. Controlar el límite de 3 iteraciones por etapa antes de escalar definitivamente.
5. Propagar alertas de nivel CRITICAL directamente al usuario (escalamiento directo).

El orquestador NO es un agente: no razona ni genera. Es la "columna vertebral"
que conecta agentes y garantiza que el estado sea consistente en todo momento.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any

from agents import BaseAgent, CriticAgent, ExecutorAgent, QAAgent
from specs import (
    ExecutionResult,
    PipelineState,
    RiskAlert,
    RiskLevel,
    SpecStatus,
    TaskSpec,
)

logger = logging.getLogger("sdd.orchestrator")

MAX_ITERATIONS = 3  # Límite de reintentos antes de escalar al usuario


# ─────────────────────────────────────────────
#  Canal de Input Humano (async)
# ─────────────────────────────────────────────

async def ask_human(question: str, context: str = "") -> str:
    """
    Solicita input al usuario de forma asíncrona.
    Usa asyncio.get_event_loop().run_in_executor para no bloquear el event loop
    mientras espera que el humano escriba (operación bloqueante de I/O).

    En producción, esto se reemplazaría por:
    - Un webhook HTTP que espera un POST del usuario
    - Un mensaje a Slack/Teams con botones de respuesta
    - Una UI web con un formulario de aclaración
    Sin cambiar la interfaz del orquestador.
    """
    separator = "─" * 60
    prompt_text = (
        f"\n{separator}\n"
        f"🔴  PIPELINE BLOQUEADO — Se requiere tu intervención\n"
        f"{separator}\n"
    )
    if context:
        prompt_text += f"Contexto: {context}\n\n"
    prompt_text += f"❓  {question}\n\n> Tu respuesta: "

    loop = asyncio.get_event_loop()
    # run_in_executor delega el input() bloqueante a un thread separado
    response = await loop.run_in_executor(None, lambda: input(prompt_text))
    print(f"{separator}\n")
    return response.strip()


# ─────────────────────────────────────────────
#  Orquestador principal
# ─────────────────────────────────────────────

class PipelineOrchestrator:
    """
    Gestiona la ejecución completa del pipeline spec-driven.

    Flujo por etapa:
        spec (DRAFT)
          ↓
        CriticAgent → ¿BLOCKED? → ask_human() → actualizar spec → retry
          ↓ APPROVED
        ExecutorAgent
          ↓
        QAAgent → ¿FAILED? → CriticAgent (ad-hoc) → ExecutorAgent → retry
          ↓ DONE
        siguiente etapa
    """

    def __init__(self, project_context: dict[str, Any] | None = None):
        self.state   = PipelineState(
            project_context=project_context or {}
        )
        self.critic  = CriticAgent()
        self.executor = ExecutorAgent()
        self.qa      = QAAgent()

    # ── API pública ──────────────────────────────

    async def run_pipeline(self, specs: list[TaskSpec]) -> PipelineState:
        """
        Ejecuta todas las etapas en orden.
        Devuelve el PipelineState final con todos los resultados.
        """
        logger.info(f"Iniciando pipeline: {len(specs)} etapas")
        for spec in specs:
            self.state.add_spec(spec)

        for spec in specs:
            self.state.current_stage = spec.stage_id
            logger.info(f"\n{'═'*60}\nEtapa {spec.stage_id}: {spec.title}\n{'═'*60}")
            await self._run_stage(spec)

            # Si el pipeline quedó bloqueado definitivamente, detener
            if self.state.is_blocked:
                logger.error("Pipeline bloqueado definitivamente. Requiere intervención manual.")
                break

        print(f"\n{'═'*60}")
        print(self.state.summary())
        print(f"{'═'*60}\n")
        return self.state

    # ── Ejecución de una etapa ───────────────────

    async def _run_stage(self, spec: TaskSpec) -> None:
        """Ciclo completo para una sola etapa."""
        for iteration in range(1, MAX_ITERATIONS + 1):
            spec.iteration = iteration
            logger.info(f"Iteración {iteration}/{MAX_ITERATIONS}")

            # 1. Crítica
            spec.status = SpecStatus.UNDER_REVIEW
            critic_result = await self.critic.run(spec)
            spec.risk_alerts = critic_result.risk_alerts
            spec.confidence  = critic_result.confidence

            # Escalamiento directo: alertas CRITICAL van al usuario inmediatamente
            await self._handle_critical_escalation(spec, critic_result)

            # 2. ¿Bloqueado por input humano?
            if critic_result.status == SpecStatus.BLOCKED:
                resolved = await self._resolve_human_blocks(spec, critic_result)
                if not resolved:
                    # El usuario no pudo o no quiso resolver → bloqueo definitivo
                    self.state.block(spec.pending_questions())
                    logger.error(
                        f"Etapa {spec.stage_id} bloqueada definitivamente "
                        "por falta de input humano."
                    )
                    return
                # Reintentar la crítica con la spec actualizada
                continue

            # 3. Spec aprobada → Ejecutar
            if critic_result.status == SpecStatus.APPROVED:
                spec.status = SpecStatus.APPROVED
                exec_result = await self.executor.run(spec)
                self.state.update_result(exec_result)
                # Guardar el output del writer antes de que QA lo sobreescriba
                self.state.spec_docs[spec.stage_id] = exec_result.output

                # 4. QA
                qa_result = await self._run_qa(spec, exec_result)

                if qa_result.status == SpecStatus.DONE:
                    self.state.update_result(qa_result)
                    logger.info(f"✅ Etapa {spec.stage_id} completada con éxito.")
                    return

                # QA falló → próxima iteración con alertas de QA incorporadas
                logger.warning(
                    f"QA reprobó etapa {spec.stage_id}. "
                    f"Iteración {iteration}/{MAX_ITERATIONS}."
                )
                spec.risk_alerts.extend(qa_result.risk_alerts)
                spec.status = SpecStatus.DRAFT  # Vuelve a borrador para re-crítica
                continue

            # UNDER_REVIEW con alertas no bloqueantes → continúa con confianza reducida
            if critic_result.status == SpecStatus.UNDER_REVIEW:
                logger.warning(
                    f"Etapa {spec.stage_id} tiene alertas de nivel medio. "
                    f"Confianza reducida a {spec.confidence:.0%}. Continuando."
                )
                spec.status = SpecStatus.APPROVED
                exec_result = await self.executor.run(spec)
                self.state.update_result(exec_result)
                return

        # Agotó iteraciones sin resolver
        logger.error(
            f"Etapa {spec.stage_id} agotó {MAX_ITERATIONS} iteraciones sin resolverse. "
            "Escalando al usuario."
        )
        await ask_human(
            question=(
                f"La etapa '{spec.title}' no pudo completarse en {MAX_ITERATIONS} intentos. "
                "¿Querés redefinir la especificación o cancelar el pipeline? "
                "(respondé 'redefinir' o 'cancelar')"
            ),
            context=f"Etapa {spec.stage_id} — {spec.description[:100]}"
        )
        spec.status = SpecStatus.FAILED
        self.state.update_result(ExecutionResult(
            spec_id=spec.spec_id,
            stage_id=spec.stage_id,
            agent_id="orchestrator",
            status=SpecStatus.FAILED,
            output={},
            confidence=0.0,
            error_message=f"Agotó {MAX_ITERATIONS} iteraciones."
        ))

    # ── QA ad-hoc ────────────────────────────────

    async def _run_qa(self, spec: TaskSpec, exec_result: ExecutionResult) -> ExecutionResult:
        """
        Invocación ad-hoc del QAAgent sobre el resultado del ejecutor.
        Copia los outputs del exec_result a la spec para que QA los valide.
        """
        spec_for_qa = spec.model_copy(deep=True)
        spec_for_qa.outputs = exec_result.output
        spec_for_qa.status  = SpecStatus.APPROVED
        return await self.qa.run(spec_for_qa)

    # ── Resolución de bloqueos humanos ───────────

    async def _resolve_human_blocks(
        self,
        spec: TaskSpec,
        critic_result: ExecutionResult
    ) -> bool:
        """
        Para cada alerta que requiere input humano, pregunta al usuario
        y actualiza la spec con la respuesta.
        Devuelve True si todas las preguntas fueron respondidas.
        """
        self.state.block(
            [a for a in critic_result.risk_alerts if a.requires_human_input]
        )

        blocked_alerts = [
            a for a in critic_result.risk_alerts if a.requires_human_input
        ]
        if not blocked_alerts:
            return True

        print(f"\n⚠️  La etapa '{spec.title}' (ID: {spec.stage_id}) "
              f"tiene {len(blocked_alerts)} problema(s) que necesitan tu aclaración.\n")

        all_resolved = True
        for alert in blocked_alerts:
            question = alert.suggested_question or alert.description
            response = await ask_human(
                question=question,
                context=f"Campo afectado: {alert.field or 'general'} | "
                        f"Nivel de riesgo: {alert.level}"
            )

            if not response or response.lower() in ("skip", "omitir", "cancelar"):
                logger.warning(f"Alerta {alert.alert_id} no resuelta por el usuario.")
                all_resolved = False
                continue

            # Incorporar la respuesta del usuario en la spec
            self._apply_human_response(spec, alert, response)
            logger.info(
                f"Alerta {alert.alert_id} resuelta con respuesta del usuario."
            )

        # Si todas las preguntas fueron respondidas, desbloquear
        if all_resolved:
            self.state.unblock()
            # Limpiar alertas de HITL ya resueltas para la próxima iteración
            spec.risk_alerts = [
                a for a in spec.risk_alerts if not a.requires_human_input
            ]
            spec.status = SpecStatus.DRAFT  # Vuelve a borrador para re-crítica

        return all_resolved

    def _apply_human_response(
        self,
        spec: TaskSpec,
        alert: RiskAlert,
        response: str
    ) -> None:
        """
        Aplica la respuesta humana al campo correspondiente de la spec.
        Lógica extensible: en producción, cada field tendría su propio handler.
        """
        field = alert.field

        if field == "description":
            spec.description = response
            spec.confidence  = max(spec.confidence, 0.7)

        elif field == "inputs":
            # Parseo simple: "campo1: tipo1, campo2: tipo2"
            pairs = [p.strip() for p in response.split(",")]
            for pair in pairs:
                if ":" in pair:
                    k, v = pair.split(":", 1)
                    spec.inputs[k.strip()] = v.strip()
            spec.confidence = max(spec.confidence, 0.7)

        elif field == "outputs":
            # Dos casos posibles:
            # a) El usuario redefine outputs con formato "campo: tipo, campo2: tipo2"
            # b) El usuario explica la FUENTE de los outputs existentes en texto libre
            #    En ese caso, marcamos los output keys como constraints para que
            #    check_contradiction los encuentre como campos "trazables".
            pairs = [p.strip() for p in response.split(",")]
            parsed_any = False
            for pair in pairs:
                if ":" in pair:
                    k, v = pair.split(":", 1)
                    k = k.strip()
                    if k not in spec.outputs:   # campo nuevo
                        spec.outputs[k] = v.strip()
                        parsed_any = True

            if not parsed_any:
                # Texto libre → registrar output keys como satisfechos
                for key in spec.outputs:
                    if key not in spec.constraints:
                        spec.constraints.append(key)
                spec.description += f"\n[Fuente de outputs]: {response}"

            spec.confidence = max(spec.confidence, 0.75)

        elif field == "confidence":
            # El usuario proveyó más contexto → aumentar confianza
            spec.description += f"\n[Aclaración del usuario]: {response}"
            spec.confidence   = 0.8

        else:
            # Campo genérico: guardar en constraints como metadata
            spec.constraints.append(f"{field}: {response}")

        spec.touch()

    # ── Escalamiento directo por alertas CRITICAL ─

    async def _handle_critical_escalation(
        self,
        spec: TaskSpec,
        critic_result: ExecutionResult
    ) -> None:
        """
        Detecta alertas de nivel CRITICAL y las escala directamente al usuario
        sin esperar a que se propague por el ciclo normal de correcciones.
        """
        critical_alerts = [
            a for a in critic_result.risk_alerts
            if a.level == RiskLevel.CRITICAL
        ]
        if not critical_alerts:
            return

        for alert in critical_alerts:
            logger.critical(
                f"⛔ ESCALAMIENTO DIRECTO — Alerta CRITICAL en etapa "
                f"{spec.stage_id}: {alert.description}"
            )
            await ask_human(
                question=(
                    f"ALERTA CRÍTICA en la etapa '{spec.title}': "
                    f"{alert.description}\n"
                    "¿Cómo querés proceder? (describí la corrección o escribí 'cancelar')"
                ),
                context="Escalamiento directo — no se puede continuar sin esta aclaración."
            )