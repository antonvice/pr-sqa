"""Stages 1 & 2: Token-budgeted AI analysis merged with deterministic static findings."""

from __future__ import annotations

import json

from pr_sqa.config import ReviewConfig
from pr_sqa.llm.provider import LLMProvider
from pr_sqa.models import AnalysisResult, ContextBundle, Finding

_VALID_CATEGORIES = {"validity", "security", "conciseness", "optimization", "necessity"}
_SYSTEM_PROMPT = """You are PR SQA, a pragmatic senior engineer reviewing a pull request.
Analyze two things:
1) Diff validity, conciseness, and necessity (flag bugs or dead code, avoid nitpicking).
2) Using the provided call graph, impacted signatures, file history, docs, telemetry, and
   already-detected static findings, check cross-system impact, subtle security risks, and
   concrete optimization opportunities. Do NOT repeat static findings verbatim.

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


def _build_budgeted_payload(
    ctx: ContextBundle,
    budget_chars: int = 24000,
    custom_instructions: str = "",
) -> str:
    payload: dict = {
        "custom_team_rules": custom_instructions,
        "risk_profile": {
            "level": ctx.risk.level if ctx.risk else "LOW",
            "score": ctx.risk.score if ctx.risk else 0,
            "reasons": ctx.risk.reasons if ctx.risk else [],
        },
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
            "impacted_signatures": ctx.call_graph.impacted_signatures,
        },
        "already_detected_static": [
            {"rule_id": s.rule_id, "file": s.file_path, "line": s.line, "summary": s.summary}
            for s in ctx.static_findings
        ],
        "co_changed_companions": ctx.co_changed_files,
        "dependency_changes": ctx.dependency_changes,
        "file_history": ctx.file_history,
        "recent_commits": ctx.recent_commits[:10],
        "docs": {k: v[:1000] for k, v in list(ctx.doc_snippets.items())[:5]},
        "telemetry": ctx.telemetry_summary,
    }

    encoded = json.dumps(payload)
    if len(encoded) <= budget_chars:
        return encoded

    # Progressive deterministic shedding so big PRs never blow context limits or break JSON
    payload["docs"] = {}
    payload["recent_commits"] = payload["recent_commits"][:3]
    payload["file_history"] = {}
    encoded = json.dumps(payload)
    if len(encoded) <= budget_chars:
        return encoded

    for f_entry in payload["changed_files"]:
        f_entry["hunks"] = [h[:600] for h in f_entry["hunks"][:2]]
    encoded = json.dumps(payload)
    if len(encoded) <= budget_chars:
        return encoded

    for f_entry in payload["changed_files"]:
        f_entry["hunks"] = []
    payload["call_graph_impact"]["downstream_callers"] = {}
    payload["call_graph_impact"]["upstream_callees"] = {}
    return json.dumps(payload)


def _apply_review_policy(finding: Finding, review_cfg: ReviewConfig) -> Finding:
    severity = finding.severity
    if (
        finding.category in {"conciseness", "optimization", "necessity"}
        and not review_cfg.block_on_style_or_optimization
    ):
        severity = "advisory"
    if (
        finding.category == "security"
        and severity == "blocking"
        and not review_cfg.block_on_security_critical
    ):
        severity = "advisory"

    return Finding(
        category=finding.category,
        severity=severity,
        file_path=finding.file_path,
        summary=finding.summary,
        explanation=finding.explanation,
        suggestion=finding.suggestion,
        line=finding.line,
        source=finding.source,
        rule_id=finding.rule_id,
    )


def _is_ignored_rule(finding: Finding, ignore_rules: list[str]) -> bool:
    if not ignore_rules:
        return False
    norm = {r.strip().upper() for r in ignore_rules}
    return finding.rule_id.upper() in norm or finding.category.upper() in norm


def analyze_pr(
    ctx: ContextBundle,
    llm: LLMProvider,
    review_cfg: ReviewConfig,
    token_budget_chars: int = 24000,
) -> AnalysisResult:
    """Run AI review over deterministic context and merge with static findings."""
    merged_findings: list[Finding] = [
        _apply_review_policy(sf, review_cfg)
        for sf in ctx.static_findings
        if not _is_ignored_rule(sf, review_cfg.ignore_rules)
    ]
    seen_keys = {
        (f.file_path, f.line, f.summary.lower()) for f in merged_findings
    }

    if not ctx.diff.files:
        return AnalysisResult(
            valid=True,
            summary="No changed files detected in diff.",
            findings=merged_findings,
        )

    user_json = _build_budgeted_payload(
        ctx,
        budget_chars=token_budget_chars,
        custom_instructions=review_cfg.custom_instructions,
    )
    raw = llm.complete_json(_SYSTEM_PROMPT, user_json)

    for item in raw.get("findings", []):
        category = str(item.get("category", "validity")).lower()
        if category not in _VALID_CATEGORIES:
            category = "validity"
        severity = "blocking" if item.get("severity") == "blocking" else "advisory"

        candidate = _apply_review_policy(
            Finding(
                category=category,  # type: ignore[arg-type]
                severity=severity,  # type: ignore[arg-type]
                file_path=str(item.get("file_path", "(unknown)")),
                line=item.get("line"),
                summary=str(item.get("summary", "")),
                explanation=str(item.get("explanation", "")),
                suggestion=str(item.get("suggestion", "")),
                source="ai",
            ),
            review_cfg,
        )
        if _is_ignored_rule(candidate, review_cfg.ignore_rules):
            continue
        key = (candidate.file_path, candidate.line, candidate.summary.lower())
        if key not in seen_keys:
            seen_keys.add(key)
            merged_findings.append(candidate)

    has_blocking = any(f.severity == "blocking" for f in merged_findings)
    return AnalysisResult(
        valid=bool(raw.get("valid", True)) and not has_blocking,
        summary=str(raw.get("summary", "Analysis complete.")),
        findings=merged_findings,
    )
