"""Stage 3a: AI transforms diff + call-graph context into concrete tests & benchmarks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pr_sqa.config import TestsConfig
from pr_sqa.llm.provider import LLMProvider
from pr_sqa.models import ContextBundle, GeneratedArtifact

_SYSTEM_PROMPT = """task: synthesize_tests
You convert a git diff and its call-graph context into concrete Python unittest cases and optional micro-benchmarks.
Return strict JSON:
{
  "tests": [
    {
      "filename": "test_feature_x.py",
      "kind": "unit_test" | "integration_test",
      "rationale": "why this test verifies the diff",
      "content": "valid runnable python unittest code"
    }
  ],
  "benchmarks": [
    {
      "filename": "bench_feature_x.py",
      "kind": "benchmark",
      "rationale": "what performance regression this checks",
      "content": "valid runnable python script"
    }
  ]
}
"""


def choose_persistence(ctx: ContextBundle, cfg: TestsConfig) -> Literal["ephemeral", "permanent"]:
    """Decide deterministically whether synthesized tests stay in repo or run ephemerally."""
    if cfg.persistence_mode in {"ephemeral", "permanent"}:
        return cfg.persistence_mode  # type: ignore[return-value]
    if ctx.diff.total_changed_lines >= cfg.complexity_threshold_lines:
        return "permanent"
    return "ephemeral"


def synthesize_tests(
    repo_root: Path,
    ctx: ContextBundle,
    llm: LLMProvider,
    cfg: TestsConfig,
) -> list[GeneratedArtifact]:
    """Generate and materialize targeted test/benchmark files."""
    if not cfg.synthesize_tests or not ctx.diff.files:
        return []

    persistence = choose_persistence(ctx, cfg)
    target_dir = repo_root / (cfg.permanent_dir if persistence == "permanent" else cfg.ephemeral_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    user_payload = {
        "changed_files": [f.path for f in ctx.diff.files],
        "impacted_files": ctx.call_graph.impacted_files,
        "raw_diff": ctx.diff.raw_diff[:12000],
        "synthesize_benchmarks": cfg.synthesize_benchmarks,
    }

    raw = llm.complete_json(_SYSTEM_PROMPT, json.dumps(user_payload))
    artifacts: list[GeneratedArtifact] = []

    for item in raw.get("tests", []) + (raw.get("benchmarks", []) if cfg.synthesize_benchmarks else []):
        filename = Path(item.get("filename", "test_generated.py")).name
        dest = target_dir / filename
        content = str(item.get("content", "")).strip() + "\n"
        dest.write_text(content, encoding="utf-8")
        artifacts.append(
            GeneratedArtifact(
                path=dest.relative_to(repo_root).as_posix(),
                kind=item.get("kind", "unit_test"),
                persistence=persistence,
                content=content,
                rationale=item.get("rationale", ""),
            )
        )

    return artifacts
