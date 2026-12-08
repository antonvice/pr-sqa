"""Stage 4: Pragmatic PR comment formatter and optional GitHub publisher."""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Literal

from pr_sqa.config import ReviewConfig
from pr_sqa.models import (
    AnalysisResult,
    ContextBundle,
    GeneratedArtifact,
    PRReport,
    VerificationResult,
)


def build_report(
    ctx: ContextBundle,
    analysis: AnalysisResult,
    artifacts: list[GeneratedArtifact],
    verification: VerificationResult,
    review_cfg: ReviewConfig,
) -> PRReport:
    """Render a clear, pragmatic PR report. Style/optimizations never fail a working PR."""
    blocking_findings = [f for f in analysis.findings if f.severity == "blocking"]
    advisory_findings = [f for f in analysis.findings if f.severity != "blocking"]

    tests_ok = verification.all_passed or not review_cfg.block_on_test_failure
    verdict: Literal["PASS", "CHANGES_REQUESTED"] = (
        "PASS" if (analysis.valid and not blocking_findings and tests_ok) else "CHANGES_REQUESTED"
    )

    lines: list[str] = [
        f"## PR SQA Report — **{verdict}**",
        "",
        f"**Summary:** {analysis.summary}",
        f"**Changed files:** {len(ctx.diff.files)} (`+{sum(f.added_lines for f in ctx.diff.files)}` / `-{sum(f.removed_lines for f in ctx.diff.files)}` lines)",
        f"**Call-graph blast radius:** {len(ctx.call_graph.impacted_files)} impacted file(s)",
        "",
        "### Verification Suites",
        "| Suite | Mode | Status | Duration |",
        "| --- | --- | --- | --- |",
    ]

    for suite in verification.suites:
        badge = "PASS" if suite.passed else f"FAIL (exit {suite.exit_code})"
        lines.append(f"| `{suite.name}` | `{verification.mode}` | {badge} | {suite.duration_seconds}s |")

    if artifacts:
        lines.extend(["", "### Synthesized Tests & Benchmarks"])
        for art in artifacts:
            lines.append(f"- `{art.path}` (`{art.kind}`, `{art.persistence}`): {art.rationale}")

    if blocking_findings:
        lines.extend(["", "### Blocking Issues"])
        for f in blocking_findings:
            loc = f"{f.file_path}:{f.line}" if f.line else f.file_path
            lines.append(f"- **[{f.category.upper()}] `{loc}` — {f.summary}**: {f.explanation}")
            if f.suggestion:
                lines.append(f"  - *Fix:* {f.suggestion}")

    if advisory_findings:
        lines.extend(["", "### Non-Blocking Suggestions (Conciseness & Optimization)"])
        for f in advisory_findings:
            loc = f"{f.file_path}:{f.line}" if f.line else f.file_path
            lines.append(f"- **[{f.category}] `{loc}` — {f.summary}**: {f.explanation}")
            if f.suggestion:
                lines.append(f"  - *Idea:* {f.suggestion}")

    return PRReport(
        verdict=verdict,
        markdown="\n".join(lines),
        analysis=analysis,
        generated_artifacts=artifacts,
        verification=verification,
    )


def publish_github_comment(markdown: str) -> bool:
    """Post report to GitHub PR when running in GitHub Actions with GITHUB_TOKEN."""
    token = os.getenv("GITHUB_TOKEN", "")
    repo = os.getenv("GITHUB_REPOSITORY", "")
    pr_number = os.getenv("PR_NUMBER", "")
    if not (token and repo and pr_number):
        return False

    url = f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments"
    req = urllib.request.Request(
        url,
        data=json.dumps({"body": markdown}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.application+json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return 200 <= resp.status < 300
