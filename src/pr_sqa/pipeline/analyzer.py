"""Stages 1 & 2: Rubric-driven AI review with path rules, learnings, tools, and static merge."""

from __future__ import annotations

import fnmatch
import json

from pr_sqa.config import ReviewConfig
from pr_sqa.llm.provider import LLMProvider
from pr_sqa.llm.tools import RepoToolchain, run_json_tool_loop
from pr_sqa.models import AnalysisResult, ContextBundle, Finding, PathRule

_VALID_CATEGORIES = {"validity", "security", "conciseness", "optimization", "necessity"}

_SYSTEM_PROMPT = """You are PR SQA, a pragmatic staff engineer performing structured pull request verification.

Review Rubric (evaluate all 5 criteria using concrete evidence from the diff, call graph, and tools):
1. correctness        - Logic errors, null/empty/boundary bugs, exception handling, broken invariants.
2. call_graph_safety  - Whether changed signatures, return types, side effects, or exceptions break ANY caller
                        in `downstream_callers` or `caller_excerpts` across the full call graph.
3. security           - Auth/permission bypass, command/SQL injection, path traversal, unsafe deserialization.
4. test_adequacy      - Whether `existing_test_excerpts` / `affected_test_files` verify the new behavior or miss edge cases.
5. conciseness        - Dead code, duplicated logic, or concrete performance optimizations (ALWAYS severity='advisory').

Rules:
- Follow `team_learnings` and `matched_path_rules` when provided.
- If `ticket_acceptance_criteria` is provided, verify the PR satisfies the ticket scope and flag missing acceptance criteria or unrelated changes.
- Do NOT repeat items already listed in `already_detected_static`.
- Never guess what a caller or test file does if unsure: call `get_symbol_definition`, `get_callers_and_tests`, `read_file_lines`, or `search_repo` first.
- Only mark `severity = "blocking"` when you have `confidence = "high"` evidence of a real correctness bug, broken caller contract, or exploitable security issue.
- Style, conciseness, test-gap notes, and optimizations MUST use `severity = "advisory"`.
- If you know an exact drop-in replacement for a flagged line, put it in `code_suggestion`.

Return strict JSON:
{
  "pr_intent": "feature" | "bugfix" | "refactor" | "mixed",
  "call_graph_impact_summary": "1-2 sentences stating which downstream callers/systems are affected and whether contracts stay intact",
  "rubric_scores": {
    "correctness": "pass" | "warn" | "fail",
    "call_graph_safety": "pass" | "warn" | "fail",
    "security": "pass" | "warn" | "fail",
    "test_adequacy": "pass" | "warn" | "fail",
    "conciseness": "pass" | "warn"
  },
  "valid": true | false,
  "summary": "short overall verdict",
  "findings": [
    {
      "category": "validity" | "security" | "conciseness" | "optimization" | "necessity",
      "severity": "blocking" | "advisory",
      "confidence": "high" | "medium",
      "file_path": "path/to/file.py",
      "line": null,
      "summary": "short title",
      "evidence": "exact symbol, line, or caller snippet proving the issue",
      "explanation": "what happens and why",
      "suggestion": "actionable improvement",
      "code_suggestion": ""
    }
  ]
}
"""

_COMPACT_SYSTEM_PROMPT = """You are PR SQA reviewing a PR diff and call-graph impact.
Evaluate correctness, call_graph_safety, security, test_adequacy, and conciseness.
Only mark severity="blocking" for real bugs, broken callers, or critical security issues.
Return strict JSON: {"pr_intent": "...", "call_graph_impact_summary": "...", "rubric_scores": {"correctness":"pass","call_graph_safety":"pass","security":"pass","test_adequacy":"pass","conciseness":"pass"}, "valid": true, "summary": "...", "findings": [{"category":"validity","severity":"advisory","confidence":"high","file_path":"...","line":null,"summary":"...","evidence":"...","explanation":"...","suggestion":"...","code_suggestion":""}]}.
"""


def _match_path_rules(ctx: ContextBundle, rules: list[PathRule]) -> list[dict]:
    matched: list[dict] = []
    paths = [f.path for f in ctx.diff.files]
    for rule in rules:
        hits = [p for p in paths if fnmatch.fnmatch(p, rule.pattern)]
        if hits:
            matched.append(
                {
                    "pattern": rule.pattern,
                    "strictness": rule.strictness,
                    "instructions": rule.instructions,
                    "files": hits,
                }
            )
    return matched


def _build_budgeted_payload_dict(
    ctx: ContextBundle,
    review_cfg: ReviewConfig,
    budget_chars: int = 24000,
) -> dict:
    payload: dict = {
        "pr_intent_hint": ctx.pr_intent,
        "ticket_acceptance_criteria": ctx.ticket_summary[:2000] if ctx.ticket_summary else "",
        "custom_team_rules": review_cfg.custom_instructions,
        "team_learnings": ctx.learnings,
        "matched_path_rules": _match_path_rules(ctx, review_cfg.path_rules),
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
            "affected_test_files": ctx.call_graph.affected_test_files,
            "caller_excerpts": ctx.call_graph.caller_excerpts,
            "existing_test_excerpts": ctx.call_graph.existing_test_excerpts,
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

    if len(json.dumps(payload)) <= budget_chars:
        return payload

    payload["docs"] = {}
    payload["recent_commits"] = payload["recent_commits"][:3]
    payload["file_history"] = {}
    if len(json.dumps(payload)) <= budget_chars:
        return payload

    payload["call_graph_impact"]["existing_test_excerpts"] = {}
    payload["call_graph_impact"]["caller_excerpts"] = {}
    for f_entry in payload["changed_files"]:
        f_entry["hunks"] = [h[:600] for h in f_entry["hunks"][:2]]
    if len(json.dumps(payload)) <= budget_chars:
        return payload

    for f_entry in payload["changed_files"]:
        f_entry["hunks"] = []
    payload["call_graph_impact"]["downstream_callers"] = {}
    payload["call_graph_impact"]["upstream_callees"] = {}
    return payload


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

    for rule in review_cfg.path_rules:
        if fnmatch.fnmatch(finding.file_path, rule.pattern) and rule.strictness == "advisory":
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
        confidence=finding.confidence,
        evidence=finding.evidence,
        code_suggestion=finding.code_suggestion,
    )


def _is_ignored_rule(finding: Finding, ignore_rules: list[str]) -> bool:
    if not ignore_rules:
        return False
    norm = {r.strip().upper() for r in ignore_rules}
    return finding.rule_id.upper() in norm or finding.category.upper() in norm


def _parse_ai_findings(raw: dict, review_cfg: ReviewConfig) -> list[Finding]:
    parsed: list[Finding] = []
    for item in raw.get("findings", []):
        category = str(item.get("category", "validity")).lower()
        if category not in _VALID_CATEGORIES:
            category = "validity"
        severity = "blocking" if item.get("severity") == "blocking" else "advisory"
        conf_raw = str(item.get("confidence", "high")).lower()
        confidence = conf_raw if conf_raw in {"high", "medium", "low"} else "high"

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
                confidence=confidence,  # type: ignore[arg-type]
                evidence=str(item.get("evidence", "")),
                code_suggestion=str(item.get("code_suggestion", "")),
            ),
            review_cfg,
        )
        if not _is_ignored_rule(candidate, review_cfg.ignore_rules):
            parsed.append(candidate)
    return parsed


def analyze_pr(
    ctx: ContextBundle,
    llm: LLMProvider,
    review_cfg: ReviewConfig,
    token_budget_chars: int = 24000,
    toolchain: RepoToolchain | None = None,
    max_tool_steps: int = 0,
    compact_prompts: bool = False,
) -> AnalysisResult:
    """Run rubric-based AI review (with optional repo tools) and merge with static findings."""
    merged_findings: list[Finding] = [
        _apply_review_policy(sf, review_cfg)
        for sf in ctx.static_findings
        if not _is_ignored_rule(sf, review_cfg.ignore_rules)
    ]
    seen_keys = {(f.file_path, f.line, f.summary.lower()) for f in merged_findings}

    if not ctx.diff.files:
        return AnalysisResult(
            valid=True,
            summary="No changed files detected in diff.",
            findings=merged_findings,
            pr_intent=ctx.pr_intent,
            call_graph_impact_summary="No code files modified.",
        )

    effective_budget = min(token_budget_chars, 10000) if compact_prompts else token_budget_chars
    payload_dict = _build_budgeted_payload_dict(ctx, review_cfg=review_cfg, budget_chars=effective_budget)
    prompt = _COMPACT_SYSTEM_PROMPT if compact_prompts else _SYSTEM_PROMPT
    steps = min(max_tool_steps, 1) if compact_prompts else max_tool_steps

    raw = run_json_tool_loop(llm, prompt, payload_dict, toolchain=toolchain, max_steps=steps)

    for candidate in _parse_ai_findings(raw, review_cfg):
        key = (candidate.file_path, candidate.line, candidate.summary.lower())
        if key not in seen_keys:
            seen_keys.add(key)
            merged_findings.append(candidate)

    has_blocking = any(f.severity == "blocking" for f in merged_findings)
    rubric_raw = raw.get("rubric_scores", {})
    rubric_scores = {str(k): str(v) for k, v in rubric_raw.items()} if isinstance(rubric_raw, dict) else {}
    default_cg_summary = f"Analyzed {len(ctx.call_graph.impacted_files)} impacted file(s) across call graph."

    return AnalysisResult(
        valid=bool(raw.get("valid", True)) and not has_blocking,
        summary=str(raw.get("summary", "Analysis complete.")),
        findings=merged_findings,
        pr_intent=str(raw.get("pr_intent", ctx.pr_intent)),
        call_graph_impact_summary=str(raw.get("call_graph_impact_summary", default_cg_summary)),
        rubric_scores=rubric_scores,
    )
