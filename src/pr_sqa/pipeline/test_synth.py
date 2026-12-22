"""Stage 3a: AI test planner, diff-to-test synthesizer, and existing-test edit engine."""

from __future__ import annotations

import ast
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pr_sqa.config import TestsConfig
from pr_sqa.llm.provider import LLMProvider
from pr_sqa.llm.tools import RepoToolchain, run_json_tool_loop
from pr_sqa.models import (
    ContextBundle,
    GeneratedArtifact,
    ProposedTestEdit,
    SuggestedTest,
    SuiteRunResult,
)

_SAFE_STEM_RE = re.compile(r"[^a-zA-Z0-9_]+")
_SYSTEM_PROMPT = """task: synthesize_tests
You are a senior SQA engineer designing tests for a pull request.
Use `pr_intent`, `changed_file_excerpts`, `caller_excerpts`, `existing_test_excerpts`, and `call_graph`
(plus read-only repo tools if needed) to plan and generate tests:
- For NEW FEATURES (`feature`): create targeted unit/integration tests for new behavior & caller flows,
  and list additional edge-case scenarios in `suggested_tests`.
- For BUGFIXES or BEHAVIOR UPDATES (`bugfix`/`refactor`): inspect `existing_test_excerpts` touching the changed
  symbols; propose surgical `test_edits` to update outdated assertions or append regression test methods to
  the existing test file(s), and verify downstream callers across the call graph.

Return strict JSON only:
{
  "tests": [
    {
      "filename": "test_feature_x.py",
      "kind": "unit_test" | "integration_test",
      "rationale": "why this test verifies the diff or affected caller",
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
  ],
  "suggested_tests": [
    {
      "scenario": "what edge case or caller flow to test",
      "target_file": "tests/test_target.py",
      "priority": "high" | "medium",
      "kind": "unit_test" | "integration_test" | "regression_test",
      "rationale": "why this scenario matters given the diff and call graph"
    }
  ],
  "test_edits": [
    {
      "target_file": "tests/test_existing.py",
      "mode": "append_to_file" | "replace_snippet",
      "search": "exact existing snippet when mode=replace_snippet, else empty",
      "replacement": "valid python test function/method or replacement snippet",
      "rationale": "why this existing test needs updating or a regression test"
    }
  ]
}
"""

_REPAIR_PROMPT = """task: repair_test
Fix the import, discovery (`unittest.TestCase` subclass + `def test_...` methods), attribute, or setup error in this concise (<= 35 lines) Python test file without weakening valid assertions.
Return strict JSON:
{
  "content": "valid runnable python unittest code"
}
"""

_COMPACT_SYSTEM_PROMPT = """task: synthesize_tests
You are a pragmatic SQA engineer writing concise verification tests for a pull request.
Given `target_language`, `pr_intent`, `changed_file_excerpts`, `caller_excerpts`, and `existing_test_excerpts`:
- Generate at most 1 concise test file (`<= 30` lines) verifying the changed behavior or caller contract.
- For Python, ALWAYS import `unittest`, subclass `unittest.TestCase`, and use `self.assert...` inside `def test_...` methods.
- ONLY reference symbols/methods/attributes explicitly seen in `changed_file_excerpts`, `raw_diff`, or tools (never invent helpers).
- Keep `benchmarks` empty unless performance changed significantly; give 1-2 short `suggested_tests`.

Return strict JSON:
{
  "tests": [
    {
      "filename": "test_pr_change.py",
      "kind": "unit_test",
      "rationale": "short why",
      "content": "import unittest\\n\\nclass TestPRChange(unittest.TestCase):\\n    def test_behavior(self):\\n        self.assertTrue(True)\\n"
    }
  ],
  "benchmarks": [],
  "suggested_tests": [{"scenario": "short scenario", "target_file": "tests/test_target.py", "priority": "high", "kind": "unit_test", "rationale": "short why"}],
  "test_edits": []
}
"""


@dataclass(slots=True)
class TestSynthesisOutcome:
    artifacts: list[GeneratedArtifact] = field(default_factory=list)
    suggested_tests: list[SuggestedTest] = field(default_factory=list)
    proposed_edits: list[ProposedTestEdit] = field(default_factory=list)


def choose_persistence(ctx: ContextBundle, cfg: TestsConfig) -> Literal["ephemeral", "permanent"]:
    """Decide deterministically whether synthesized tests stay in repo or run ephemerally."""
    if cfg.persistence_mode in {"ephemeral", "permanent"}:
        return cfg.persistence_mode  # type: ignore[return-value]
    if ctx.diff.total_changed_lines >= cfg.complexity_threshold_lines:
        return "permanent"
    return "ephemeral"


def _detect_target_language(ctx: ContextBundle) -> str:
    exts = [Path(f.path).suffix.lower() for f in ctx.diff.files if f.status != "deleted"]
    if any(e in {".ts", ".tsx"} for e in exts):
        return "typescript"
    if any(e in {".js", ".jsx", ".mjs"} for e in exts):
        return "javascript"
    if ".go" in exts:
        return "go"
    if ".rs" in exts:
        return "rust"
    return "python"


def _sanitize_filename_for_lang(raw_name: str, kind: str, lang: str) -> str:
    stem = Path(raw_name).stem
    for suffix in (".test", "_test"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    safe_stem = _SAFE_STEM_RE.sub("_", stem).strip("_") or "generated"

    if lang == "python":
        if kind == "benchmark":
            return f"{safe_stem if safe_stem.startswith('bench_') else 'bench_' + safe_stem}.py"
        return f"{safe_stem if safe_stem.startswith('test_') else 'test_' + safe_stem}.py"
    if lang in {"javascript", "typescript"}:
        ext = ".test.ts" if lang == "typescript" else ".test.mjs"
        return f"{safe_stem}{ext}"
    if lang == "go":
        return f"{safe_stem}_test.go"
    if lang == "rust":
        return f"{safe_stem}_test.rs"
    return f"{safe_stem}.py"


def _contains_test_case(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            return True
    return False


def _validate_synthesized_code(content: str, kind: str, lang: str) -> bool:
    if lang == "python":
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return False
        if kind in {"unit_test", "integration_test"} and not _contains_test_case(tree):
            return False
        return True

    if content.count("{") != content.count("}") or content.count("(") != content.count(")"):
        return False
    if kind in {"unit_test", "integration_test"}:
        return any(tok in content for tok in ("test(", "it(", "func Test", "#[test]"))
    return True


def _unique_filename(raw_name: str, kind: str, used_names: set[str], lang: str = "python") -> str:
    base = _sanitize_filename_for_lang(raw_name, kind, lang)
    if base not in used_names:
        used_names.add(base)
        return base
    p = Path(base)
    stem, suffix = p.stem, "".join(p.suffixes) or p.suffix
    if base.endswith(".test.mjs"):
        stem, suffix = base[:-9], ".test.mjs"
    elif base.endswith(".test.ts"):
        stem, suffix = base[:-8], ".test.ts"
    idx = 2
    while f"{stem}_{idx}{suffix}" in used_names:
        idx += 1
    unique = f"{stem}_{idx}{suffix}"
    used_names.add(unique)
    return unique


def _excerpt_around_changes(text: str, added_lines: list[int], max_chars: int = 2400) -> str:
    lines = text.splitlines()
    if not lines:
        return ""
    if not added_lines:
        return "\n".join(f"{i} | {line}" for i, line in enumerate(lines[:60], start=1))[:max_chars]

    keep: set[int] = set(range(1, min(len(lines), 30) + 1))
    for ln in added_lines[:30]:
        for offset in range(-12, 16):
            cand = ln + offset
            if 1 <= cand <= len(lines):
                keep.add(cand)
    out: list[str] = []
    prev = 0
    for ln in sorted(keep):
        if prev and ln > prev + 1:
            out.append("...")
        out.append(f"{ln} | {lines[ln - 1]}")
        prev = ln
    return "\n".join(out)[:max_chars]


def _extract_ast_signature_cards(repo_root: Path, ctx: ContextBundle, max_files: int = 5) -> dict[str, list[str]]:
    """Extract compact AST class-field and function signatures so LLMs never hallucinate attributes."""
    cards: dict[str, list[str]] = {}
    for fdiff in ctx.diff.files:
        if fdiff.status == "deleted" or not fdiff.path.endswith(".py"):
            continue
        if Path(fdiff.path).name.startswith("test_"):
            continue
        target = repo_root / fdiff.path
        if not target.is_file():
            continue
        try:
            tree = ast.parse(target.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        entries: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                fields = [
                    stmt.target.id
                    for stmt in node.body
                    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
                ]
                methods = [
                    m.name
                    for m in node.body
                    if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and not m.name.startswith("__")
                ]
                entries.append(f"class {node.name}(fields={fields[:12]}, methods={methods[:8]})")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = [a.arg for a in node.args.args]
                entries.append(f"def {node.name}({', '.join(args[:8])})")
        if entries:
            cards[fdiff.path] = entries[:15]
        if len(cards) >= max_files:
            break
    return cards


def _collect_file_excerpts(repo_root: Path, ctx: ContextBundle, max_files: int = 4) -> dict[str, str]:
    excerpts: dict[str, str] = {}
    code_exts = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".rs")
    for fdiff in ctx.diff.files:
        if fdiff.status == "deleted" or not fdiff.path.endswith(code_exts):
            continue
        if Path(fdiff.path).name.startswith("test_"):
            continue
        target = repo_root / fdiff.path
        if target.is_file():
            raw = target.read_text(encoding="utf-8", errors="ignore")
            excerpts[fdiff.path] = _excerpt_around_changes(raw, fdiff.added_line_numbers)
        if len(excerpts) >= max_files:
            break
    return excerpts


def _is_safe_existing_test(repo_root: Path, rel_path: str) -> Path | None:
    if not rel_path or Path(rel_path).is_absolute():
        return None
    target = (repo_root / rel_path).resolve()
    try:
        target.relative_to(repo_root.resolve())
    except ValueError:
        return None
    if not target.is_file():
        return None
    name = target.name
    if not (name.startswith("test_") or name.endswith("_test.py") or "/tests/" in f"/{rel_path}"):
        return None
    return target


def _verify_edited_test_in_shadow(repo_root: Path, rel_target: str, updated_text: str) -> bool | None:
    """Safely run the edited Python unittest file inside an isolated shadow tree."""
    if not rel_target.endswith(".py"):
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            shadow = Path(tmp)
            top_rel = Path(rel_target).parts[0]
            for entry in repo_root.iterdir():
                if entry.name in {".git", ".pr-sqa", top_rel}:
                    continue
                os.symlink(entry, shadow / entry.name)

            if (repo_root / top_rel).is_dir():
                shutil.copytree(repo_root / top_rel, shadow / top_rel, dirs_exist_ok=True)
            dest = shadow / rel_target
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(updated_text, encoding="utf-8")

            env = os.environ.copy()
            pp_parts = [str(shadow)]
            if (shadow / "src").is_dir():
                pp_parts.insert(0, str(shadow / "src"))
            env["PYTHONPATH"] = os.pathsep.join(pp_parts)

            proc = subprocess.run(
                [sys.executable, "-m", "unittest", rel_target],
                cwd=str(shadow),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            return proc.returncode == 0
    except Exception:
        return None


def _process_test_edits(
    repo_root: Path,
    raw_edits: list,
    cfg: TestsConfig,
) -> list[ProposedTestEdit]:
    proposed: list[ProposedTestEdit] = []
    preview_dir = repo_root / ".pr-sqa" / "proposed_edits"

    for item in raw_edits:
        if not isinstance(item, dict):
            continue
        rel_target = str(item.get("target_file", "")).strip()
        target = _is_safe_existing_test(repo_root, rel_target)
        if target is None:
            continue

        mode = str(item.get("mode", "append_to_file"))
        replacement = str(item.get("replacement", "")).rstrip()
        if not replacement:
            continue

        original = target.read_text(encoding="utf-8", errors="ignore")
        if mode == "replace_snippet":
            search = str(item.get("search", ""))
            if not search or search not in original:
                continue
            updated = original.replace(search, replacement, 1)
        else:
            mode = "append_to_file"
            sep = "\n\n" if original.strip() else ""
            updated = original.rstrip() + sep + replacement + "\n"

        try:
            tree = ast.parse(updated)
        except SyntaxError:
            continue
        if not _contains_test_case(tree):
            continue

        diff_lines = list(
            difflib.unified_diff(
                original.splitlines(),
                updated.splitlines(),
                fromfile=f"a/{rel_target}",
                tofile=f"b/{rel_target}",
                lineterm="",
            )
        )
        if not diff_lines:
            continue

        preview_dir.mkdir(parents=True, exist_ok=True)
        preview_file = preview_dir / Path(rel_target).name
        preview_file.write_text(updated, encoding="utf-8")

        verified = _verify_edited_test_in_shadow(repo_root, rel_target, updated) if cfg.verify_proposed_edits else None
        applied = False
        if cfg.apply_test_edits and verified is not False:
            target.write_text(updated, encoding="utf-8")
            applied = True

        proposed.append(
            ProposedTestEdit(
                target_file=rel_target,
                mode=mode,  # type: ignore[arg-type]
                rationale=str(item.get("rationale", "")),
                unified_diff="\n".join(diff_lines),
                applied=applied,
                verified=verified,
                patched_preview_path=preview_file.relative_to(repo_root).as_posix(),
            )
        )
    return proposed


def _parse_suggestions(raw_suggestions: list) -> list[SuggestedTest]:
    suggestions: list[SuggestedTest] = []
    for item in raw_suggestions:
        if not isinstance(item, dict) or not item.get("scenario"):
            continue
        prio = str(item.get("priority", "medium")).lower()
        kind = str(item.get("kind", "unit_test")).lower()
        suggestions.append(
            SuggestedTest(
                scenario=str(item["scenario"]),
                target_file=str(item.get("target_file", "tests/test_pr.py")),
                priority="high" if prio == "high" else "medium",
                kind=kind if kind in {"unit_test", "integration_test", "regression_test"} else "unit_test",  # type: ignore[arg-type]
                rationale=str(item.get("rationale", "")),
            )
        )
    return suggestions


def _build_synth_payload_dict(
    repo_root: Path,
    ctx: ContextBundle,
    cfg: TestsConfig,
    budget_chars: int = 20000,
) -> dict:
    lang = _detect_target_language(ctx)
    import_hint = (
        "Import modules from `src/` directly (e.g. `from pr_sqa... import ...`), PYTHONPATH includes `src`."
        if (repo_root / "src").is_dir() and lang == "python"
        else f"Target language is `{lang}`; write valid runnable `{lang}` tests."
    )
    payload: dict = {
        "target_language": lang,
        "pr_intent": ctx.pr_intent,
        "import_root_hint": import_hint,
        "changed_files": [f.path for f in ctx.diff.files],
        "ast_signature_cards": _extract_ast_signature_cards(repo_root, ctx),
        "changed_file_excerpts": _collect_file_excerpts(repo_root, ctx),
        "impacted_files": ctx.call_graph.impacted_files,
        "downstream_callers": ctx.call_graph.downstream_callers,
        "impacted_signatures": ctx.call_graph.impacted_signatures,
        "caller_excerpts": ctx.call_graph.caller_excerpts,
        "affected_test_files": ctx.call_graph.affected_test_files,
        "existing_test_excerpts": ctx.call_graph.existing_test_excerpts,
        "raw_diff": ctx.diff.raw_diff[:6000],
        "synthesize_benchmarks": cfg.synthesize_benchmarks,
        "lead_test_request": ctx.telemetry_summary.get("lead_test_request", ""),
    }
    if len(json.dumps(payload)) <= budget_chars:
        return payload
    payload["raw_diff"] = ctx.diff.raw_diff[:2500]
    payload["existing_test_excerpts"] = {}
    payload["caller_excerpts"] = {}
    if len(json.dumps(payload)) <= budget_chars:
        return payload
    payload["changed_file_excerpts"] = {
        k: v[:900] for k, v in list(payload["changed_file_excerpts"].items())[:4]
    }
    if len(json.dumps(payload)) <= budget_chars:
        return payload
    payload["changed_file_excerpts"] = {}
    payload["downstream_callers"] = {}
    payload["impacted_signatures"] = {}
    return payload


def _materialize_generated_artifacts(
    repo_root: Path,
    raw: dict,
    cfg: TestsConfig,
    persistence: Literal["ephemeral", "permanent"],
    target_dir: Path,
    lang: str = "python",
) -> list[GeneratedArtifact]:
    artifacts: list[GeneratedArtifact] = []
    used_names: set[str] = set()
    items = list(raw.get("tests", []))
    if cfg.synthesize_benchmarks:
        items.extend(raw.get("benchmarks", []))

    for item in items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind", "unit_test"))
        if kind not in {"unit_test", "integration_test", "benchmark"}:
            kind = "unit_test"
        content = str(item.get("content", "")).strip()
        if not content or not _validate_synthesized_code(content, kind, lang):
            continue

        filename = _unique_filename(str(item.get("filename", "test_generated.py")), kind, used_names, lang=lang)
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


def _has_modified_tests(ctx: ContextBundle) -> bool:
    for f in ctx.diff.files:
        name = Path(f.path).name.lower()
        if (
            "/tests/" in f"/{f.path}"
            or name.startswith("test_")
            or name.endswith(("_test.py", ".test.ts", ".test.js", ".test.mjs", "_test.go"))
        ):
            return True
    return False


def plan_and_synthesize_tests(
    repo_root: Path,
    ctx: ContextBundle,
    llm: LLMProvider,
    cfg: TestsConfig,
    toolchain: RepoToolchain | None = None,
    max_tool_steps: int = 0,
    compact_prompts: bool = False,
) -> TestSynthesisOutcome:
    """Plan tests, synthesize new tests/benchmarks, and propose/verify edits to existing tests."""
    if not cfg.synthesize_tests or not ctx.diff.files:
        return TestSynthesisOutcome()
    if cfg.skip_synth_if_tested and _has_modified_tests(ctx):
        return TestSynthesisOutcome()

    persistence = choose_persistence(ctx, cfg)
    target_dir = repo_root / (cfg.permanent_dir if persistence == "permanent" else cfg.ephemeral_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    if persistence == "permanent":
        init_file = target_dir / "__init__.py"
        if not init_file.exists():
            init_file.write_text("", encoding="utf-8")

    budget = 10000 if compact_prompts else 20000
    steps = min(max_tool_steps, 1) if compact_prompts else max_tool_steps
    system_prompt = _COMPACT_SYSTEM_PROMPT if compact_prompts else _SYSTEM_PROMPT
    payload_dict = _build_synth_payload_dict(repo_root, ctx, cfg, budget_chars=budget)
    lang = str(payload_dict.get("target_language", "python"))
    raw = run_json_tool_loop(llm, system_prompt, payload_dict, toolchain=toolchain, max_steps=steps)

    return TestSynthesisOutcome(
        artifacts=_materialize_generated_artifacts(repo_root, raw, cfg, persistence, target_dir, lang=lang),
        suggested_tests=_parse_suggestions(list(raw.get("suggested_tests", []))),
        proposed_edits=_process_test_edits(repo_root, list(raw.get("test_edits", [])), cfg),
    )


def synthesize_tests(
    repo_root: Path,
    ctx: ContextBundle,
    llm: LLMProvider,
    cfg: TestsConfig,
) -> list[GeneratedArtifact]:
    """Backwards-compatible helper returning synthesized test/benchmark artifacts."""
    return plan_and_synthesize_tests(repo_root, ctx=ctx, llm=llm, cfg=cfg).artifacts


def repair_synthesized_tests(
    repo_root: Path,
    artifacts: list[GeneratedArtifact],
    failed_suite: SuiteRunResult,
    llm: LLMProvider,
) -> bool:
    """Attempt a 1-shot repair when synthesized tests fail due to import, discovery, or polyglot syntax errors."""
    error_text = f"{failed_suite.stderr}\n{failed_suite.stdout}"
    setup_errors = (
        "ImportError",
        "ModuleNotFoundError",
        "NameError",
        "SyntaxError",
        "NO TESTS RAN",
        "AttributeError",
        "TypeError",
        "ReferenceError",
        "cannot find",
    )
    if not any(err in error_text for err in setup_errors):
        return False

    repaired_any = False
    for art in artifacts:
        if art.kind not in {"unit_test", "integration_test"}:
            continue
        is_py = art.path.endswith(".py")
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
        if is_py:
            try:
                ast.parse(candidate)
            except SyntaxError:
                continue
        elif candidate.count("{") != candidate.count("}") or candidate.count("(") != candidate.count(")"):
            continue

        dest = repo_root / art.path
        normalized = candidate + "\n"
        dest.write_text(normalized, encoding="utf-8")
        art.content = normalized
        repaired_any = True

    return repaired_any
