"""
specs.py — Contratos de datos del sistema SDD Multi-Agente.

Cada modelo captura no solo los datos funcionales, sino el estado de confianza,
las alertas de riesgo detectadas por el Agente Crítico, y los campos que
requieren aclaración humana antes de que el pipeline pueda avanzar.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, model_validator


# ─────────────────────────────────────────────
#  Enums de estado y riesgo
# ─────────────────────────────────────────────

class SpecStatus(str, Enum):
    DRAFT        = "draft"          # Recién creada, no validada
    UNDER_REVIEW = "under_review"   # El Agente Crítico la está evaluando
    BLOCKED      = "blocked"        # Bloqueada: requiere input humano
    APPROVED     = "approved"       # Validada, lista para ejecutar
    REJECTED     = "rejected"       # Rechazada definitivamente
    EXECUTING    = "executing"      # En ejecución
    DONE         = "done"           # Completada con éxito
    FAILED       = "failed"         # Falló tras agotar retries


class RiskLevel(str, Enum):
    NONE     = "none"
    LOW      = "low"
    MEDIUM   = "medium"
    HIGH     = "high"
    CRITICAL = "critical"


class MessageType(str, Enum):
    TASK              = "task"
    RESULT            = "result"
    CORRECTION_REQUEST = "correction_request"
    ESCALATION        = "escalation"
    AD_HOC_REQUEST    = "ad_hoc_request"
    HUMAN_INPUT_REQ   = "human_input_request"
    HUMAN_INPUT_RESP  = "human_input_response"


# ─────────────────────────────────────────────
#  Alerta de riesgo (unidad mínima de crítica)
# ─────────────────────────────────────────────

class RiskAlert(BaseModel):
    """
    Una observación del Agente Crítico sobre un problema detectado.
    Puede ser lógico, de completitud o de contradicción entre campos.
    """
    alert_id:    UUID       = Field(default_factory=uuid4)
    level:       RiskLevel
    field:       str | None = None   # Campo específico afectado, si aplica
    description: str                 # Descripción legible del problema
    requires_human_input: bool = False
    suggested_question: str | None = None  # Pregunta sugerida al usuario


# ─────────────────────────────────────────────
#  Spec base: cualquier especificación de tarea
# ─────────────────────────────────────────────

class TaskSpec(BaseModel):
    """
    Contrato base para cualquier especificación de tarea en el pipeline.
    Todos los agentes reciben y emiten subclases de este modelo.
    """
    spec_id:        UUID        = Field(default_factory=uuid4)
    stage_id:       str                          # e.g. "3", "4a", "4b"
    title:          str
    description:    str
    inputs:         dict[str, Any]  = Field(default_factory=dict)
    outputs:        dict[str, Any]  = Field(default_factory=dict)
    requirements:   list[str]       = Field(default_factory=list)  # IDs EARS
    constraints:    list[str]       = Field(default_factory=list)
    status:         SpecStatus      = SpecStatus.DRAFT
    confidence:     float           = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Confianza del agente en que la spec es ejecutable (0-1)"
    )
    risk_alerts:    list[RiskAlert] = Field(default_factory=list)
    created_at:     datetime        = Field(default_factory=datetime.utcnow)
    updated_at:     datetime        = Field(default_factory=datetime.utcnow)
    iteration:      int             = Field(default=0, ge=0, le=3)

    @model_validator(mode="after")
    def validate_blocked_has_alerts(self) -> "TaskSpec":
        """
        Invariante: si el status es BLOCKED, debe existir al menos
        una alerta con requires_human_input=True.
        """
        if self.status == SpecStatus.BLOCKED:
            has_hitl_alert = any(
                a.requires_human_input for a in self.risk_alerts
            )
            if not has_hitl_alert:
                raise ValueError(
                    "Una spec en estado BLOCKED debe tener al menos una "
                    "RiskAlert con requires_human_input=True."
                )
        return self

    def highest_risk(self) -> RiskLevel:
        """Retorna el nivel de riesgo más alto detectado."""
        if not self.risk_alerts:
            return RiskLevel.NONE
        order = [RiskLevel.NONE, RiskLevel.LOW, RiskLevel.MEDIUM,
                 RiskLevel.HIGH, RiskLevel.CRITICAL]
        return max(self.risk_alerts, key=lambda a: order.index(a.level)).level

    def pending_questions(self) -> list[RiskAlert]:
        """Alertas que requieren respuesta humana."""
        return [a for a in self.risk_alerts if a.requires_human_input]

    def touch(self) -> None:
        """Actualiza el timestamp de modificación."""
        self.updated_at = datetime.utcnow()


# ─────────────────────────────────────────────
#  Spec de resultado (output de un agente ejecutor)
# ─────────────────────────────────────────────

class ExecutionResult(BaseModel):
    """
    Lo que un agente ejecutor devuelve al orquestador tras completar su etapa.
    """
    spec_id:         UUID
    stage_id:        str
    agent_id:        str
    status:          SpecStatus
    output:          dict[str, Any]  = Field(default_factory=dict)
    risk_alerts:     list[RiskAlert] = Field(default_factory=list)
    confidence:      float           = Field(ge=0.0, le=1.0)
    error_message:   str | None      = None
    produced_at:     datetime        = Field(default_factory=datetime.utcnow)


# ─────────────────────────────────────────────
#  Mensaje inter-agente (protocolo de comunicación)
# ─────────────────────────────────────────────

class AgentMessage(BaseModel):
    """
    Sobre que viaja entre agentes. Siempre incluye el ID de etapa
    y los IDs de requisitos EARS que debe satisfacer o que validó.
    """
    message_id:      UUID        = Field(default_factory=uuid4)
    type:            MessageType
    stage_id:        str
    requirements_ids: list[str]  = Field(default_factory=list)
    sender_id:       str
    receiver_id:     str
    payload:         TaskSpec | ExecutionResult | dict[str, Any]
    status:          str         = "ok"   # ok | needs_revision | error | blocked_human_input
    timestamp:       datetime    = Field(default_factory=datetime.utcnow)


# ─────────────────────────────────────────────
#  Estado global del pipeline (State Management)
# ─────────────────────────────────────────────

class PipelineState(BaseModel):
    """
    Estado persistente del pipeline. Es la única fuente de verdad:
    - Qué specs existen y en qué estado están
    - Qué preguntas están pendientes de respuesta humana
    - Historial de mensajes
    El orquestador lo actualiza en cada transición; los agentes lo consultan.
    """
    pipeline_id:     UUID               = Field(default_factory=uuid4)
    project_context: dict[str, Any]     = Field(default_factory=dict)
    specs:           dict[str, TaskSpec] = Field(default_factory=dict)   # stage_id → spec
    results:         dict[str, ExecutionResult] = Field(default_factory=dict)
    spec_docs:       dict[str, dict]            = Field(default_factory=dict)   # stage_id → output del writer
    messages:        list[AgentMessage] = Field(default_factory=list)
    pending_human:   list[RiskAlert]    = Field(default_factory=list)
    current_stage:   str | None         = None
    is_blocked:      bool               = False
    started_at:      datetime           = Field(default_factory=datetime.utcnow)
    updated_at:      datetime           = Field(default_factory=datetime.utcnow)

    def add_spec(self, spec: TaskSpec) -> None:
        self.specs[spec.stage_id] = spec
        self._touch()

    def update_result(self, result: ExecutionResult) -> None:
        self.results[result.stage_id] = result
        self._touch()

    def block(self, alerts: list[RiskAlert]) -> None:
        self.is_blocked = True
        self.pending_human.extend(alerts)
        self._touch()

    def unblock(self) -> None:
        self.is_blocked = False
        self.pending_human.clear()
        self._touch()

    def _touch(self) -> None:
        self.updated_at = datetime.utcnow()

    def summary(self) -> str:
        done  = sum(1 for r in self.results.values() if r.status == SpecStatus.DONE)
        total = len(self.specs)
        blocked = "🔴 BLOQUEADO" if self.is_blocked else "🟢 activo"
        return f"Pipeline {self.pipeline_id} | {done}/{total} etapas | {blocked}"