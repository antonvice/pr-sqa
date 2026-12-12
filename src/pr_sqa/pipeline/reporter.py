"""Stage 4: Pragmatic PR comment formatter and idempotent GitHub publisher."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Literal

from pr_sqa.config import ReviewConfig
from pr_sqa.models import (
    AnalysisResult,
    ContextBundle,
    GeneratedArtifact,
    PRReport,
    SuiteRunResult,
    VerificationResult,
)

REPORT_MARKER = "<!-- pr-sqa-report -->"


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

    added_total = sum(f.added_lines for f in ctx.diff.files)
    removed_total = sum(f.removed_lines for f in ctx.diff.files)

    lines: list[str] = [
        REPORT_MARKER,
        f"## PR SQA Report — **{verdict}**",
        "",
        f"**Summary:** {analysis.summary}",
        f"**Changed files:** {len(ctx.diff.files)} (`+{added_total}` / `-{removed_total}` lines)",
        f"**Call-graph blast radius:** {len(ctx.call_graph.impacted_files)} impacted file(s)",
        "",
        "### Verification Suites",
        "| Suite | Mode | Status | Duration |",
        "| --- | --- | --- | --- |",
    ]

    for suite in verification.suites:
        badge = "PASS" if suite.passed else f"FAIL (exit {suite.exit_code})"
        lines.append(f"| `{suite.name}` | `{verification.mode}` | {badge} | {suite.duration_seconds}s |")

    failed_runs = [s for s in verification.suites if not s.passed]
    if failed_runs:
        lines.extend(["", "### Failure Details"])
        for suite in failed_runs:
            lines.extend(_render_failure_details(suite))

    if verification.benchmarks:
        lines.extend(
            [
                "",
                "### Benchmarks",
                "| Benchmark | Mode | Status | Duration |",
                "| --- | --- | --- | --- |",
            ]
        )
        for bench in verification.benchmarks:
            badge = "OK" if bench.passed else f"FAIL (exit {bench.exit_code})"
            lines.append(f"| `{bench.name}` | `{verification.mode}` | {badge} | {bench.duration_seconds}s |")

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


def _render_failure_details(suite: SuiteRunResult) -> list[str]:
    tail = "\n".join(
        ((suite.stderr or "") + "\n" + (suite.stdout or "")).strip().splitlines()[-30:]
    )
    if not tail:
        tail = "(no output captured)"
    return [
        f"<details><summary><code>{suite.name}</code> output</summary>",
        "",
        "```text",
        tail,
        "```",
        "</details>",
    ]


def publish_github_comment(markdown: str) -> bool:
    """Upsert the PR SQA report comment on GitHub so re-runs update in place."""
    token = os.getenv("GITHUB_TOKEN", "")
    repo = os.getenv("GITHUB_REPOSITORY", "")
    pr_number = os.getenv("PR_NUMBER", "")
    if not (token and repo and pr_number):
        return False

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    base_api = f"https://api.github.com/repos/{repo}/issues"
    existing_id = _find_existing_comment_id(f"{base_api}/{pr_number}/comments?per_page=100", headers)

    if existing_id is not None:
        target_url = f"{base_api}/comments/{existing_id}"
        method = "PATCH"
    else:
        target_url = f"{base_api}/{pr_number}/comments"
        method = "POST"

    req = urllib.request.Request(
        target_url,
        data=json.dumps({"body": markdown}).encode("utf-8"),
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        print(f"Warning: failed to publish GitHub PR comment ({exc.code}): {detail}", file=sys.stderr)
        return False


def _find_existing_comment_id(list_url: str, headers: dict[str, str]) -> int | None:
    req = urllib.request.Request(list_url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            comments = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, json.JSONDecodeError):
        return None

    if not isinstance(comments, list):
        return None
    for comment in comments:
        if isinstance(comment, dict) and REPORT_MARKER in str(comment.get("body", "")):
            cid = comment.get("id")
            if isinstance(cid, int):
                return cid
    return None
