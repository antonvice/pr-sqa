"""Stage 3a: AI transforms diff + call-graph context into concrete tests & benchmarks."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Literal

from pr_sqa.config import TestsConfig
from pr_sqa.llm.provider import LLMProvider
from pr_sqa.models import ContextBundle, GeneratedArtifact, SuiteRunResult

_SAFE_STEM_RE = re.compile(r"[^a-zA-Z0-9_]+")
_SYSTEM_PROMPT = """task: synthesize_tests
You convert a git diff and its call-graph context into concrete Python unittest cases and optional micro-benchmarks.
Use the provided `changed_file_excerpts` and `import_root_hint` so imports and signatures match the real code.
Return strict JSON only:
{
  "tests": [
    {
      "filename": "test_feature_x.py",
      "kind": "unit_test" | "integration_test",
      "rationale": "why this test verifies the diff",
      "content": "import unittest\\n\\nclass TestFeatureX(unittest.TestCase):\\n    def test_behavior(self):\\n        self.assertTrue(True)\\n"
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

_REPAIR_PROMPT = """task: repair_test
Fix the import or setup error in this synthesized Python unittest file without weakening assertions.
Return strict JSON:
{
  "content": "valid runnable python unittest code"
}
"""


def choose_persistence(ctx: ContextBundle, cfg: TestsConfig) -> Literal["ephemeral", "permanent"]:
    """Decide deterministically whether synthesized tests stay in repo or run ephemerally."""
    if cfg.persistence_mode in {"ephemeral", "permanent"}:
        return cfg.persistence_mode  # type: ignore[return-value]
    if ctx.diff.total_changed_lines >= cfg.complexity_threshold_lines:
        return "permanent"
    return "ephemeral"


def _sanitize_python_filename(raw_name: str, kind: str) -> str:
    stem = Path(raw_name).stem
    safe_stem = _SAFE_STEM_RE.sub("_", stem).strip("_") or "generated"
    if kind == "benchmark":
        if not safe_stem.startswith("bench_"):
            safe_stem = f"bench_{safe_stem}"
    else:
        if not safe_stem.startswith("test_"):
            safe_stem = f"test_{safe_stem}"
    return f"{safe_stem}.py"


def _contains_test_case(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            return True
    return False


def _unique_filename(raw_name: str, kind: str, used_names: set[str]) -> str:
    base = _sanitize_python_filename(raw_name, kind)
    if base not in used_names:
        used_names.add(base)
        return base
    stem = Path(base).stem
    idx = 2
    while f"{stem}_{idx}.py" in used_names:
        idx += 1
    unique = f"{stem}_{idx}.py"
    used_names.add(unique)
    return unique


def _collect_file_excerpts(repo_root: Path, ctx: ContextBundle, max_files: int = 3) -> dict[str, str]:
    excerpts: dict[str, str] = {}
    for fdiff in ctx.diff.files:
        if fdiff.status == "deleted" or not fdiff.path.endswith(".py"):
            continue
        if Path(fdiff.path).name.startswith("test_"):
            continue
        target = repo_root / fdiff.path
        if target.is_file():
            excerpts[fdiff.path] = target.read_text(encoding="utf-8", errors="ignore")[:2500]
        if len(excerpts) >= max_files:
            break
    return excerpts


def synthesize_tests(
    repo_root: Path,
    ctx: ContextBundle,
    llm: LLMProvider,
    cfg: TestsConfig,
) -> list[GeneratedArtifact]:
    """Generate, AST-validate, and materialize targeted test/benchmark files."""
    if not cfg.synthesize_tests or not ctx.diff.files:
        return []

    persistence = choose_persistence(ctx, cfg)
    target_dir = repo_root / (cfg.permanent_dir if persistence == "permanent" else cfg.ephemeral_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    # Ensure unittest discover traverses nested permanent test subpackages (e.g. tests/generated)
    if persistence == "permanent":
        init_file = target_dir / "__init__.py"
        if not init_file.exists():
            init_file.write_text("", encoding="utf-8")

    import_hint = (
        "Import modules from `src/` directly (e.g. `from pr_sqa... import ...`), PYTHONPATH includes `src`."
        if (repo_root / "src").is_dir()
        else "Import modules relative to repository root."
    )
    user_payload = {
        "import_root_hint": import_hint,
        "changed_files": [f.path for f in ctx.diff.files],
        "changed_file_excerpts": _collect_file_excerpts(repo_root, ctx),
        "impacted_files": ctx.call_graph.impacted_files,
        "impacted_signatures": ctx.call_graph.impacted_signatures,
        "raw_diff": ctx.diff.raw_diff[:10000],
        "synthesize_benchmarks": cfg.synthesize_benchmarks,
        "lead_test_request": ctx.telemetry_summary.get("lead_test_request", ""),
    }

    raw = llm.complete_json(_SYSTEM_PROMPT, json.dumps(user_payload))
    artifacts: list[GeneratedArtifact] = []
    used_names: set[str] = set()

    items = list(raw.get("tests", []))
    if cfg.synthesize_benchmarks:
        items.extend(raw.get("benchmarks", []))

    for item in items:
        kind = str(item.get("kind", "unit_test"))
        if kind not in {"unit_test", "integration_test", "benchmark"}:
            kind = "unit_test"

        content = str(item.get("content", "")).strip()
        if not content:
            continue

        # Deterministic guard: validate Python syntax and verify tests contain actual test functions
        try:
            tree = ast.parse(content)
        except SyntaxError:
            continue
        if kind in {"unit_test", "integration_test"} and not _contains_test_case(tree):
            continue

        filename = _unique_filename(str(item.get("filename", "test_generated.py")), kind, used_names)
        dest = target_dir / filename
        normalized_content = content + "\n"
        dest.write_text(normalized_content, encoding="utf-8")
        artifacts.append(
            GeneratedArtifact(
                path=dest.relative_to(repo_root).as_posix(),
                kind=kind,  # type: ignore[arg-type]
                persistence=persistence,
                content=normalized_content,
                rationale=str(item.get("rationale", "")),
            )
        )

    return artifacts


def repair_synthesized_tests(
    repo_root: Path,
    artifacts: list[GeneratedArtifact],
    failed_suite: SuiteRunResult,
    llm: LLMProvider,
) -> bool:
    """Attempt a 1-shot repair when synthesized tests fail due to import/setup errors."""
    error_text = f"{failed_suite.stderr}\n{failed_suite.stdout}"
    setup_errors = ("ImportError", "ModuleNotFoundError", "NameError", "SyntaxError")
    if not any(err in error_text for err in setup_errors):
        return False

    repaired_any = False
    for art in artifacts:
        if art.kind not in {"unit_test", "integration_test"}:
            continue
        payload = {
            "path": art.path,
            "current_content": art.content,
            "traceback": error_text[-2500:],
        }
        try:
            raw = llm.complete_json(_REPAIR_PROMPT, json.dumps(payload))
        except Exception:
            continue
        candidate = str(raw.get("content", "")).strip()
        if not candidate:
            continue
        try:
            ast.parse(candidate)
        except SyntaxError:
            continue

        dest = repo_root / art.path
        normalized = candidate + "\n"
        dest.write_text(normalized, encoding="utf-8")
        art.content = normalized
        repaired_any = True

    return repaired_any
