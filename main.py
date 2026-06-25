"""
main.py — Script principal demostrativo del sistema SDD Multi-Agente.

Escenario simulado:
  - Etapa 1: Spec AMBIGUA → el sistema detecta los problemas, se bloquea,
    pregunta al usuario, recibe respuestas y reintenta con éxito.
  - Etapa 2: Spec COMPLETA → flujo limpio sin interrupciones.
  - Etapa 3: Spec con CONTRADICCIÓN LÓGICA → el Agente Crítico detecta
    un error de negocio (campo de output sin fuente), bloquea y pide aclaración.

Ejecutar con:
    python main.py
"""

from __future__ import annotations

import asyncio
import logging
import sys

from orchestrator import PipelineOrchestrator
from specs import SpecStatus, TaskSpec

# ─────────────────────────────────────────────
#  Configuración de logging
# ─────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
# Silenciar logs de bajo nivel de asyncio
logging.getLogger("asyncio").setLevel(logging.WARNING)


# ─────────────────────────────────────────────
#  Specs de demostración
# ─────────────────────────────────────────────

def build_demo_specs() -> list[TaskSpec]:
    """
    Construye tres specs de distintos niveles de completitud
    para demostrar los tres escenarios del sistema.
    """

    # ── Etapa 1: AMBIGUA (falta descripción e inputs) ──────────────────────
    spec_ambigua = TaskSpec(
        stage_id     = "1",
        title        = "Ingesta de datos del usuario",
        description  = "Procesar datos.",   # ← demasiado corta (< 20 chars)
        inputs       = {},                  # ← sin inputs definidos
        outputs      = {
            "user_record": "dict",
            "validation_status": "bool",
        },
        requirements = ["R1.1", "R1.2"],
        constraints  = [],
        confidence   = 0.9,
    )

    # ── Etapa 2: COMPLETA (flujo limpio) ───────────────────────────────────
    spec_completa = TaskSpec(
        stage_id     = "2",
        title        = "Generación de reporte PDF",
        description  = (
            "Tomar el user_record validado de la etapa anterior y generar "
            "un reporte PDF con los campos nombre, email y fecha de registro. "
            "El reporte debe estar firmado digitalmente."
        ),
        inputs       = {
            "user_record":       "dict",
            "template_path":     "str",
            "signing_key_path":  "str",
        },
        outputs      = {
            "pdf_path":   "str",
            "signed":     "bool",
            "created_at": "datetime",
        },
        requirements = ["R2.1", "R2.2", "R2.3"],
        constraints  = ["signed", "created_at"],
        confidence   = 0.95,
    )

    # ── Etapa 3: CONTRADICCIÓN LÓGICA (output sin fuente) ──────────────────
    # El output declara "credit_score" pero ningún input lo provee.
    # Esto es un error de lógica de negocio: ¿de dónde sale ese dato?
    spec_contradiccion = TaskSpec(
        stage_id     = "3",
        title        = "Evaluación crediticia",
        description  = (
            "Evaluar la elegibilidad del usuario para un préstamo basándose "
            "en su historial de pagos y nivel de ingresos declarados. "
            "Producir un score crediticio y una recomendación de aprobación."
        ),
        inputs       = {
            "user_id":   "int",
            "loan_amount": "float",
        },
        outputs      = {
            "credit_score":      "float",   # ← sin fuente en inputs
            "approved":          "bool",
            "rejection_reason":  "str",
        },
        requirements = ["R3.1", "R3.2"],
        constraints  = [],
        confidence   = 0.85,
    )

    return [spec_ambigua, spec_completa, spec_contradiccion]


# ─────────────────────────────────────────────
#  Punto de entrada
# ─────────────────────────────────────────────

async def main() -> None:
    print("\n" + "═" * 60)
    print("  SDD Multi-Agente — Sistema de Spec-Driven con HITL")
    print("═" * 60)
    print(
        "\nEste sistema ejecutará 3 etapas:\n"
        "  1. Spec ambigua      → te pedirá aclaraciones\n"
        "  2. Spec completa     → flujo limpio sin interrupciones\n"
        "  3. Contradicción lógica → detecta error de negocio, te consulta\n"
    )

    # Contexto del proyecto (steering): decisiones que aplican a todo el pipeline
    project_context = {
        "stack":        "Python 3.12 + FastAPI + PostgreSQL",
        "output_lang":  "es",
        "env":          "staging",
        "max_retries":  3,
        "author":       "pipeline-demo",
    }

    orchestrator = PipelineOrchestrator(project_context=project_context)
    specs        = build_demo_specs()

    final_state  = await orchestrator.run_pipeline(specs)

    # ── Resumen final ─────────────────────────────────────────────────────
    print("\n" + "═" * 60)
    print("  RESUMEN FINAL DEL PIPELINE")
    print("═" * 60)

    for stage_id, result in final_state.results.items():
        icon = "✅" if result.status == SpecStatus.DONE else (
               "🔴" if result.status == SpecStatus.FAILED else "⚠️")
        print(
            f"  {icon}  Etapa {stage_id:5s} │ "
            f"status={result.status:<15s} │ "
            f"confianza={result.confidence:.0%}"
        )
        if result.error_message:
            print(f"          └─ ⚠️  {result.error_message}")

    blocked = final_state.is_blocked
    print(f"\n  Estado global: {'🔴 BLOQUEADO' if blocked else '🟢 Completado'}")
    if final_state.pending_human:
        print(f"  Preguntas pendientes sin respuesta: {len(final_state.pending_human)}")
    print("═" * 60 + "\n")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n\n⚠️  Pipeline interrumpido por el usuario (Ctrl+C).")
        sys.exit(0)
