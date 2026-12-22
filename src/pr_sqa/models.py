"""Typed data contracts passed between deterministic and AI stages."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass(slots=True)
class FileDiff:
    path: str
    status: Literal["added", "modified", "deleted", "renamed"]
    added_lines: int
    removed_lines: int
    hunks: list[str] = field(default_factory=list)
    changed_symbols: list[str] = field(default_factory=list)
    added_line_numbers: list[int] = field(default_factory=list)


@dataclass(slots=True)
class DiffBundle:
    base_ref: str
    head_ref: str
    files: list[FileDiff] = field(default_factory=list)
    raw_diff: str = ""

    @property
    def total_changed_lines(self) -> int:
        return sum(f.added_lines + f.removed_lines for f in self.files)


@dataclass(slots=True)
class CallGraphImpact:
    seed_symbols: list[str] = field(default_factory=list)
    downstream_callers: dict[str, list[str]] = field(default_factory=dict)
    upstream_callees: dict[str, list[str]] = field(default_factory=dict)
    impacted_files: list[str] = field(default_factory=list)
    impacted_signatures: dict[str, str] = field(default_factory=dict)
    affected_test_files: list[str] = field(default_factory=list)
    caller_excerpts: dict[str, str] = field(default_factory=dict)
    existing_test_excerpts: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class PathRule:
    pattern: str
    instructions: str
    strictness: Literal["default", "strict", "advisory"] = "default"


@dataclass(slots=True)
class PathSuiteRule:
    pattern: str
    command: str
    name: str = ""


@dataclass(slots=True)
class Finding:
    category: Literal["validity", "security", "conciseness", "optimization", "necessity"]
    severity: Literal["blocking", "advisory"]
    file_path: str
    summary: str
    explanation: str
    suggestion: str = ""
    line: int | None = None
    source: Literal["ai", "static"] = "ai"
    rule_id: str = ""
    confidence: Literal["high", "medium", "low"] = "high"
    evidence: str = ""
    code_suggestion: str = ""


@dataclass(slots=True)
class RiskAssessment:
    level: Literal["LOW", "MEDIUM", "HIGH"]
    score: int
    reasons: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ContextBundle:
    diff: DiffBundle
    call_graph: CallGraphImpact
    recent_commits: list[str] = field(default_factory=list)
    file_history: dict[str, list[str]] = field(default_factory=dict)
    co_changed_files: dict[str, float] = field(default_factory=dict)
    dependency_changes: list[str] = field(default_factory=list)
    doc_snippets: dict[str, str] = field(default_factory=dict)
    telemetry_summary: dict[str, str] = field(default_factory=dict)
    static_findings: list[Finding] = field(default_factory=list)
    risk: RiskAssessment | None = None
    pr_intent: str = "mixed"
    learnings: list[str] = field(default_factory=list)
    ticket_summary: str = ""


@dataclass(slots=True)
class AnalysisResult:
    valid: bool
    summary: str
    findings: list[Finding] = field(default_factory=list)
    pr_intent: str = "mixed"
    call_graph_impact_summary: str = ""
    rubric_scores: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class GeneratedArtifact:
    path: str
    kind: Literal["unit_test", "integration_test", "benchmark"]
    persistence: Literal["ephemeral", "permanent"]
    content: str
    rationale: str


@dataclass(slots=True)
class SuggestedTest:
    scenario: str
    target_file: str
    priority: Literal["high", "medium"]
    kind: Literal["unit_test", "integration_test", "regression_test"]
    rationale: str


@dataclass(slots=True)
class ProposedTestEdit:
    target_file: str
    mode: Literal["append_to_file", "replace_snippet"]
    rationale: str
    unified_diff: str
    applied: bool = False
    verified: bool | None = None
    patched_preview_path: str = ""


@dataclass(slots=True)
class DiffCoverage:
    covered_lines: int
    total_executable_lines: int
    coverage_pct: float
    uncovered_by_file: dict[str, list[int]] = field(default_factory=dict)


@dataclass(slots=True)
class SuiteRunResult:
    name: str
    command: str
    passed: bool
    exit_code: int
    duration_seconds: float
    stdout: str = ""
    stderr: str = ""
    regression_note: str = ""


@dataclass(slots=True)
class VerificationResult:
    mode: Literal["docker", "local"]
    suites: list[SuiteRunResult] = field(default_factory=list)
    benchmarks: list[SuiteRunResult] = field(default_factory=list)
    coverage: DiffCoverage | None = None

    @property
    def all_passed(self) -> bool:
        return all(s.passed for s in self.suites)


@dataclass(slots=True)
class PipelineTelemetry:
    context_ms: int = 0
    ai_ms: int = 0
    verification_ms: int = 0
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model_used: str = ""
    fallback_used: bool = False
    cache_hits: int = 0


@dataclass(slots=True)
class PRReport:
    verdict: Literal["PASS", "CHANGES_REQUESTED"]
    markdown: str
    analysis: AnalysisResult
    generated_artifacts: list[GeneratedArtifact]
    verification: VerificationResult
    risk: RiskAssessment | None = None
    sarif: dict = field(default_factory=dict)
    telemetry: PipelineTelemetry | None = None
    suggested_tests: list[SuggestedTest] = field(default_factory=list)
    proposed_test_edits: list[ProposedTestEdit] = field(default_factory=list)
