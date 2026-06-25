"""
main.py — Entry point del sistema SDD Multi-Agente.

Flujo completo:
    1. Escribís tu idea en texto libre
    2. AG-GENERATOR llama a OpenAI → produce TaskSpecs
    3. Confirmás las specs generadas
    4. Por cada spec: AG-CRITIC → HITL → AG-SPEC-WRITER → AG-QA
    5. Se ensamblan los tres documentos SDD en /output/
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()  # ← carga el .env antes de que os.environ la busque

from generator import GeneratorAgent
from orchestrator import PipelineOrchestrator
from specs import SpecStatus

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
logging.getLogger("asyncio").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)


# ─────────────────────────────────────────────
#  Helpers de terminal
# ─────────────────────────────────────────────

async def get_idea() -> str:
    print("\n" + "═" * 60)
    print("  SDD Multi-Agente — De idea a especificación completa")
    print("═" * 60)
    print(
        "\nDescribí tu proyecto en texto libre."
        "\nCuanto más detalle, mejor serán las specs generadas."
        "\nTerminá con una línea vacía (Enter dos veces).\n"
    )
    loop = asyncio.get_event_loop()

    def read_multiline() -> str:
        lines = []
        print("> ", end="", flush=True)
        while True:
            line = input()
            if line == "":
                break
            lines.append(line)
            print("> ", end="", flush=True)
        return "\n".join(lines)

    return await loop.run_in_executor(None, read_multiline)


async def preview_and_confirm(specs) -> bool:
    print(f"\n{'─' * 60}")
    print(f"  {len(specs)} etapas generadas:")
    print(f"{'─' * 60}")
    for spec in specs:
        print(f"\n  [{spec.stage_id}] {spec.title}")
        print(f"       {spec.description[:90]}{'...' if len(spec.description) > 90 else ''}")
        print(f"       Inputs  → {list(spec.inputs.keys()) or '—'}")
        print(f"       Outputs → {list(spec.outputs.keys()) or '—'}")
        print(f"       Confianza inicial: {spec.confidence:.0%}")
    print(f"\n{'─' * 60}")
    loop = asyncio.get_event_loop()
    resp = await loop.run_in_executor(
        None, lambda: input("\n¿Ejecutar el pipeline con estas specs? [s/n]: ")
    )
    return resp.strip().lower() in ("s", "si", "sí", "y", "yes", "")


# ─────────────────────────────────────────────
#  Ensamblado de documentos SDD
# ─────────────────────────────────────────────

def assemble_sdd_docs(
    idea: str,
    final_state,
    output_dir: Path,
) -> dict[str, Path]:
    """
    Toma los outputs del SpecWriterAgent de cada etapa completada
    y los ensambla en los tres archivos canónicos del SDD.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")

    header = f"""# {idea.split(chr(10))[0][:80]}

> Generado por SDD Multi-Agente · {timestamp}

---

"""

    req_sections     = []
    design_sections  = []
    task_sections    = []

    # Iterar en orden de stage_id
    # Leer de spec_docs (output del writer) en lugar de results (sobreescrito por QA)
    sorted_stages = sorted(final_state.spec_docs.keys())

    for stage_id in sorted_stages:
        out = final_state.spec_docs[stage_id]
        if "markdown_req" in out:
            req_sections.append(out["markdown_req"])
        if "markdown_design" in out:
            design_sections.append(out["markdown_design"])
        if "markdown_task" in out:
            task_sections.append(out["markdown_task"])

    # ── requirements.md ──────────────────────────────────────────────
    req_path = output_dir / "requirements.md"
    req_path.write_text(
        header
        + "# Requisitos (EARS)\n\n"
        + "\n\n".join(req_sections)
        + "\n",
        encoding="utf-8"
    )

    # ── design.md ────────────────────────────────────────────────────
    design_path = output_dir / "design.md"
    design_path.write_text(
        header
        + "# Diseño del Sistema\n\n"
        + "\n\n---\n\n".join(design_sections)
        + "\n",
        encoding="utf-8"
    )

    # ── tasks.md ─────────────────────────────────────────────────────
    tasks_path = output_dir / "tasks.md"
    tasks_path.write_text(
        header
        + "# Tareas de Implementación\n\n"
        + "\n\n---\n\n".join(task_sections)
        + "\n",
        encoding="utf-8"
    )

    return {
        "requirements": req_path,
        "design":       design_path,
        "tasks":        tasks_path,
    }


# ─────────────────────────────────────────────
#  Main
# ─────────────────────────────────────────────

async def main() -> None:
    # ── 1. API key ────────────────────────────────────────────────────
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        print("\n❌  Falta OPENAI_API_KEY.")
        print("    export OPENAI_API_KEY=sk-...\n")
        sys.exit(1)

    # ── 2. Idea ───────────────────────────────────────────────────────
    idea = await get_idea()
    if not idea.strip():
        print("\n❌  Sin idea. Saliendo.")
        sys.exit(0)

    # ── 3. Generar specs ──────────────────────────────────────────────
    print("\n⏳  Generando specs con OpenAI...")
    generator = GeneratorAgent(api_key=api_key)
    specs = await generator.generate(idea)

    if not specs:
        print("\n❌  No se pudieron generar specs válidas. Revisá los logs.")
        sys.exit(1)

    # ── 4. Preview ────────────────────────────────────────────────────
    confirmed = await preview_and_confirm(specs)
    if not confirmed:
        print("\nCancelado.")
        sys.exit(0)

    # ── 5. Pipeline ───────────────────────────────────────────────────
    print(f"\n{'═' * 60}")
    print("  Iniciando pipeline de especificación...")
    print(f"{'═' * 60}\n")

    orchestrator = PipelineOrchestrator({"idea_original": idea})
    final_state  = await orchestrator.run_pipeline(specs)

    # ── 6. Ensamblar documentos ───────────────────────────────────────
    done_count = sum(
        1 for r in final_state.results.values()
        if r.status == SpecStatus.DONE
    )

    if done_count == 0:
        print("\n⚠️  Ninguna etapa completó. No se generaron documentos.")
        sys.exit(1)

    project_slug = idea.split("\n")[0][:40].strip().replace(" ", "_").lower()
    output_dir   = Path("output") / project_slug
    docs         = assemble_sdd_docs(idea, final_state, output_dir)

    # ── 7. Resumen ────────────────────────────────────────────────────
    total = len(specs)
    print(f"\n{'═' * 60}")
    print(f"  RESULTADO: {done_count}/{total} etapas especificadas")
    print(f"{'═' * 60}")

    for stage_id, result in sorted(final_state.results.items()):
        icon = "✅" if result.status == SpecStatus.DONE else "🔴"
        print(f"  {icon}  Etapa {stage_id}")
        if result.error_message:
            print(f"          └─ {result.error_message}")

    if done_count > 0:
        print(f"\n  📄 Documentos generados en {output_dir}/")
        for name, path in docs.items():
            size = path.stat().st_size
            print(f"     {path.name:<25} {size:>5} bytes")

    if final_state.is_blocked:
        print(
            f"\n  ⚠️  El pipeline quedó bloqueado en la etapa "
            f"'{final_state.current_stage}'. "
            "Podés relanzarlo con una descripción más detallada."
        )

    print(f"{'═' * 60}\n")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n\n⚠️  Interrumpido (Ctrl+C).")
        sys.exit(0)