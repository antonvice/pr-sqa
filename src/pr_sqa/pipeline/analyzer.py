"""Stages 1 & 2: Diff validity/conciseness check + call-graph blast-radius analysis."""

from __future__ import annotations

import json

from pr_sqa.config import ReviewConfig
from pr_sqa.llm.provider import LLMProvider
from pr_sqa.models import AnalysisResult, ContextBundle, Finding

_VALID_CATEGORIES = {"validity", "security", "conciseness", "optimization", "necessity"}
_SYSTEM_PROMPT = """You are PR SQA, a pragmatic senior engineer reviewing a pull request.
Analyze two things:
1) Diff validity, conciseness, and necessity (flag bugs or dead code, avoid nitpicking).
2) Using the provided call graph, docs, git history, and telemetry context, check cross-system
   impact, security vulnerabilities, and concrete optimization opportunities.

Return strict JSON:
{
  "valid": true | false,
  "summary": "short overall verdict",
  "findings": [
    {
      "category": "validity" | "security" | "conciseness" | "optimization" | "necessity",
      "severity": "blocking" | "advisory",
      "file_path": "path/to/file.py",
      "line": null,
      "summary": "short title",
      "explanation": "what happens and why",
      "suggestion": "actionable improvement"
    }
  ]
}
Policy: Only mark severity='blocking' for real correctness bugs or critical security flaws.
Style, conciseness, and optimizations MUST be severity='advisory'.
"""


def analyze_pr(
    ctx: ContextBundle,
    llm: LLMProvider,
    review_cfg: ReviewConfig,
) -> AnalysisResult:
    """Run AI review over deterministic diff + call-graph context."""
    if not ctx.diff.files:
        return AnalysisResult(valid=True, summary="No changed files detected in diff.", findings=[])

    bounded_docs = {
        k: v[:1000] for k, v in list(ctx.doc_snippets.items())[:5]
    }
    user_payload = {
        "changed_files": [
            {
                "path": f.path,
                "status": f.status,
                "added": f.added_lines,
                "removed": f.removed_lines,
                "symbols": f.changed_symbols,
                "hunks": f.hunks[:5],
            }
            for f in ctx.diff.files
        ],
        "call_graph_impact": {
            "seed_symbols": ctx.call_graph.seed_symbols[:30],
            "downstream_callers": ctx.call_graph.downstream_callers,
            "upstream_callees": ctx.call_graph.upstream_callees,
            "impacted_files": ctx.call_graph.impacted_files,
        },
        "recent_commits": ctx.recent_commits,
        "docs": bounded_docs,
        "telemetry": ctx.telemetry_summary,
    }

    raw = llm.complete_json(_SYSTEM_PROMPT, json.dumps(user_payload))

    findings: list[Finding] = []
    for item in raw.get("findings", []):
        category = str(item.get("category", "validity")).lower()
        if category not in _VALID_CATEGORIES:
            category = "validity"

        severity = "blocking" if item.get("severity") == "blocking" else "advisory"
        if (
            category in {"conciseness", "optimization", "necessity"}
            and not review_cfg.block_on_style_or_optimization
        ):
            severity = "advisory"
        if category == "security" and severity == "blocking" and not review_cfg.block_on_security_critical:
            severity = "advisory"

        findings.append(
            Finding(
                category=category,  # type: ignore[arg-type]
                severity=severity,  # type: ignore[arg-type]
                file_path=str(item.get("file_path", "(unknown)")),
                line=item.get("line"),
                summary=str(item.get("summary", "")),
                explanation=str(item.get("explanation", "")),
                suggestion=str(item.get("suggestion", "")),
            )
        )

    has_blocking = any(f.severity == "blocking" for f in findings)
    return AnalysisResult(
        valid=bool(raw.get("valid", True)) and not has_blocking,
        summary=str(raw.get("summary", "Analysis complete.")),
        findings=findings,
    )
