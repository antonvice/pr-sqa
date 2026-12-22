"""Stage 4: Pragmatic PR report, Mermaid call-graph, SARIF 2.1.0, GitHub Checks/Reviews, and GitLab MR publisher."""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Literal

from pr_sqa import __version__
from pr_sqa.config import ReviewConfig
from pr_sqa.models import (
    AnalysisResult,
    ContextBundle,
    DiffBundle,
    Finding,
    GeneratedArtifact,
    PRReport,
    PipelineTelemetry,
    ProposedTestEdit,
    SuggestedTest,
    SuiteRunResult,
    VerificationResult,
)

REPORT_MARKER = "<!-- pr-sqa-report -->"
_MERMAID_ID_RE = re.compile(r"[^A-Za-z0-9_]")


def build_sarif(analysis: AnalysisResult) -> dict:
    """Export findings in SARIF 2.1.0 format for GitHub Code Scanning & IDE integration."""
    rules: dict[str, dict] = {}
    results: list[dict] = []

    for f in analysis.findings:
        rule_id = f.rule_id or f"AI-{f.category.upper()}"
        if rule_id not in rules:
            rules[rule_id] = {
                "id": rule_id,
                "name": f.summary or rule_id,
                "shortDescription": {"text": f.summary or rule_id},
                "defaultConfiguration": {"level": "error" if f.severity == "blocking" else "note"},
            }

        loc: dict = {"physicalLocation": {"artifactLocation": {"uri": f.file_path}}}
        if f.line and f.line > 0:
            loc["physicalLocation"]["region"] = {"startLine": f.line}

        msg = f"{f.explanation} Suggestion: {f.suggestion}" if f.suggestion else f.explanation
        results.append(
            {
                "ruleId": rule_id,
                "level": "error" if f.severity == "blocking" else "note",
                "message": {"text": msg},
                "locations": [loc],
            }
        )

    return {
        "version": "2.1.0",
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "runs": [
            {
                "tool": {"driver": {"name": "pr-sqa", "version": __version__, "rules": list(rules.values())}},
                "results": results,
            }
        ],
    }


def _mermaid_node_id(label: str) -> str:
    return "n_" + _MERMAID_ID_RE.sub("_", label)[:48]


def build_mermaid_call_graph(ctx: ContextBundle, max_edges: int = 16) -> str:
    """Deterministically build a Mermaid flowchart of changed files and impacted callers/tests."""
    edges: list[str] = []
    seen: set[tuple[str, str]] = set()
    changed_files = [f.path for f in ctx.diff.files[:8]]

    for seed_sym, callers in ctx.call_graph.downstream_callers.items():
        seed_file = seed_sym.split("::")[0]
        for caller_sym in callers[:4]:
            caller_file = caller_sym.split("::")[0]
            if caller_file == seed_file or (caller_file, seed_file) in seen:
                continue
            seen.add((caller_file, seed_file))
            edges.append(
                f'  {_mermaid_node_id(caller_file)}["{caller_file}"] --> {_mermaid_node_id(seed_file)}["{seed_file}"]'
            )
            if len(edges) >= max_edges:
                break
        if len(edges) >= max_edges:
            break

    for test_file in ctx.call_graph.affected_test_files[:4]:
        for src in changed_files[:2]:
            if test_file != src and (test_file, src) not in seen and len(edges) < max_edges:
                seen.add((test_file, src))
                edges.append(
                    f'  {_mermaid_node_id(test_file)}["{test_file} (test)"] -.-> {_mermaid_node_id(src)}["{src}"]'
                )

    if not edges:
        return ""
    return "\n".join(["```mermaid", "flowchart LR", *edges, "```"])


def _render_walkthrough_table(ctx: ContextBundle) -> list[str]:
    if not ctx.diff.files:
        return []
    lines = [
        "",
        "### Walkthrough",
        "| File | Status | Lines | Touched Symbols |",
        "| --- | --- | --- | --- |",
    ]
    for f in ctx.diff.files[:20]:
        syms = ", ".join(f"`{s}`" for s in f.changed_symbols[:3]) or "-"
        lines.append(f"| `{f.path}` | `{f.status}` | `+{f.added_lines}/-{f.removed_lines}` | {syms} |")
    return lines


def _render_header_lines(
    ctx: ContextBundle,
    analysis: AnalysisResult,
    verification: VerificationResult,
    verdict: str,
) -> list[str]:
    added_total = sum(f.added_lines for f in ctx.diff.files)
    removed_total = sum(f.removed_lines for f in ctx.diff.files)
    risk_str = f"{ctx.risk.level} ({ctx.risk.score}/100)" if ctx.risk else "LOW"

    lines = [
        REPORT_MARKER,
        f"## pr-sqa (OpenCodeRabbit) — **{verdict}**",
        "",
        f"**Summary:** {analysis.summary}",
        f"**Intent:** `{analysis.pr_intent}` | **Risk profile:** `{risk_str}` | **Diff:** {len(ctx.diff.files)} file(s) (`+{added_total}` / `-{removed_total}` lines) | **Blast radius:** {len(ctx.call_graph.impacted_files)} impacted file(s)",
    ]
    if analysis.call_graph_impact_summary:
        lines.append(f"**Call-graph assessment:** {analysis.call_graph_impact_summary}")
    if analysis.rubric_scores:
        lines.append("**Review rubric:** " + " | ".join(f"`{k}`: {v}" for k, v in analysis.rubric_scores.items()))
    if verification.coverage is not None:
        cov = verification.coverage
        lines.append(
            f"**Diff line coverage:** `{cov.covered_lines}/{cov.total_executable_lines}` executable added lines (`{cov.coverage_pct}%`)"
        )
    if ctx.risk and ctx.risk.reasons:
        lines.append(f"**Risk signals:** {'; '.join(ctx.risk.reasons)}")
    if ctx.co_changed_files:
        companions = ", ".join(
            f"`{path}` ({int(ratio * 100)}%)" for path, ratio in list(ctx.co_changed_files.items())[:5]
        )
        lines.append(f"**Historical companion files (untouched in PR):** {companions}")
    return lines


def _render_suites_and_benchmarks(verification: VerificationResult) -> list[str]:
    lines = [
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
                "| Benchmark | Mode | Status | Duration | Baseline Delta |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for bench in verification.benchmarks:
            badge = "OK" if bench.passed else f"FAIL (exit {bench.exit_code})"
            delta = bench.regression_note or "-"
            lines.append(
                f"| `{bench.name}` | `{verification.mode}` | {badge} | {bench.duration_seconds}s | {delta} |"
            )

    if verification.coverage and verification.coverage.uncovered_by_file:
        lines.extend(["", "### Uncovered Added Lines"])
        for rel_path, missed in verification.coverage.uncovered_by_file.items():
            preview = ", ".join(str(n) for n in missed[:15])
            suffix = "..." if len(missed) > 15 else ""
            lines.append(f"- `{rel_path}`: lines {preview}{suffix}")

    return lines


def _render_findings_sections(
    artifacts: list[GeneratedArtifact],
    blocking_findings: list[Finding],
    advisory_findings: list[Finding],
    suggested_tests: list[SuggestedTest] | None = None,
    proposed_edits: list[ProposedTestEdit] | None = None,
) -> list[str]:
    lines: list[str] = []
    if artifacts:
        lines.extend(["", "### Synthesized Tests & Benchmarks"])
        for art in artifacts:
            lines.append(f"- `{art.path}` (`{art.kind}`, `{art.persistence}`): {art.rationale}")

    if suggested_tests:
        lines.extend(["", "### Suggested Tests (Feature & Call-Graph Coverage)"])
        for st in suggested_tests:
            lines.append(
                f"- **[{st.priority.upper()}]** `{st.target_file}` (`{st.kind}`) — {st.scenario}: {st.rationale}"
            )

    if proposed_edits:
        lines.extend(["", "### Proposed Edits to Existing Tests"])
        for edit in proposed_edits:
            verif_badge = (
                "verified PASS"
                if edit.verified is True
                else ("verified FAIL" if edit.verified is False else "unverified")
            )
            state_badge = "applied" if edit.applied else "preview"
            lines.append(
                f"- `{edit.target_file}` (`{edit.mode}`, {state_badge}, {verif_badge}): {edit.rationale}"
            )
            lines.extend(
                [
                    f"  <details><summary>Patch for <code>{edit.target_file}</code></summary>",
                    "",
                    "```diff",
                    edit.unified_diff,
                    "```",
                    "  </details>",
                ]
            )

    if blocking_findings:
        lines.extend(["", "### Blocking Issues"])
        for f in blocking_findings:
            lines.extend(_format_finding(f, prefix="Fix"))

    if advisory_findings:
        lines.extend(["", "### Non-Blocking Suggestions (Conciseness & Optimization)"])
        for f in advisory_findings:
            lines.extend(_format_finding(f, prefix="Idea"))

    return lines


def build_report(
    ctx: ContextBundle,
    analysis: AnalysisResult,
    artifacts: list[GeneratedArtifact],
    verification: VerificationResult,
    review_cfg: ReviewConfig,
    telemetry: PipelineTelemetry | None = None,
    suggested_tests: list[SuggestedTest] | None = None,
    proposed_test_edits: list[ProposedTestEdit] | None = None,
) -> PRReport:
    """Render a clear, pragmatic PR report. Style/optimizations never fail a working PR."""
    blocking_findings = [f for f in analysis.findings if f.severity == "blocking"]
    advisory_findings = [f for f in analysis.findings if f.severity != "blocking"]
    blocking_suite_failure = any(
        (not s.passed)
        and (review_cfg.block_on_synthesized_test_failure or not s.name.startswith("synthesized-tests"))
        for s in verification.suites
    )
    tests_ok = (not blocking_suite_failure) or not review_cfg.block_on_test_failure
    verdict: Literal["PASS", "CHANGES_REQUESTED"] = (
        "PASS" if (analysis.valid and not blocking_findings and tests_ok) else "CHANGES_REQUESTED"
    )

    lines = _render_header_lines(ctx, analysis, verification, verdict)
    if review_cfg.walkthrough_table:
        lines.extend(_render_walkthrough_table(ctx))
    if review_cfg.mermaid_diagram:
        diagram = build_mermaid_call_graph(ctx)
        if diagram:
            lines.extend(["", "<details><summary>Call-Graph Impact Diagram</summary>", "", diagram, "</details>"])

    lines.extend(_render_suites_and_benchmarks(verification))
    lines.extend(
        _render_findings_sections(
            artifacts,
            blocking_findings,
            advisory_findings,
            suggested_tests=suggested_tests,
            proposed_edits=proposed_test_edits,
        )
    )
    if telemetry is not None:
        tok_total = telemetry.prompt_tokens + telemetry.completion_tokens
        extras = []
        if telemetry.fallback_used:
            extras.append("fallback active")
        if telemetry.cache_hits:
            extras.append(f"{telemetry.cache_hits} cache hit(s)")
        extra_str = f" ({', '.join(extras)})" if extras else ""
        lines.extend(
            [
                "",
                f"<sub>Pipeline telemetry — context: {telemetry.context_ms}ms | AI: {telemetry.ai_ms}ms ({telemetry.llm_calls} call(s), ~{tok_total} tokens, `{telemetry.model_used}`{extra_str}) | verification: {telemetry.verification_ms}ms</sub>",
            ]
        )

    return PRReport(
        verdict=verdict,
        markdown="\n".join(lines),
        analysis=analysis,
        generated_artifacts=artifacts,
        verification=verification,
        risk=ctx.risk,
        sarif=build_sarif(analysis),
        telemetry=telemetry,
        suggested_tests=list(suggested_tests or []),
        proposed_test_edits=list(proposed_test_edits or []),
    )


def _format_finding(f: Finding, prefix: str) -> list[str]:
    loc = f"{f.file_path}:{f.line}" if f.line else f.file_path
    src_badge = f"static:{f.rule_id}" if f.source == "static" and f.rule_id else f.source
    out = [f"- **[{f.category.upper()}] (`{src_badge}`) `{loc}` — {f.summary}**: {f.explanation}"]
    if f.evidence:
        out.append(f"  - *Evidence:* {f.evidence}")
    if f.suggestion:
        out.append(f"  - *{prefix}:* {f.suggestion}")
    return out


def _render_failure_details(suite: SuiteRunResult) -> list[str]:
    tail = "\n".join(
        ((suite.stderr or "") + "\n" + (suite.stdout or "")).strip().splitlines()[-30:]
    ) or "(no output captured)"
    return [
        f"<details><summary><code>{suite.name}</code> output</summary>",
        "",
        "```text",
        tail,
        "```",
        "</details>",
    ]


def write_github_step_summary(markdown: str) -> bool:
    """Append the report to GitHub Actions Job Summary when GITHUB_STEP_SUMMARY is set."""
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "")
    if not summary_path:
        return False
    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(markdown + "\n\n")
        return True
    except OSError:
        return False


def publish_github_comment(markdown: str, upsert: bool = True) -> bool:
    """Post or upsert the PR SQA report comment on GitHub."""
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
    existing_id = (
        _find_existing_comment_id(f"{base_api}/{pr_number}/comments?per_page=100", headers)
        if upsert
        else None
    )

    target_url = f"{base_api}/comments/{existing_id}" if existing_id is not None else f"{base_api}/{pr_number}/comments"
    method = "PATCH" if existing_id is not None else "POST"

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
        exc.close()
        print(f"Warning: failed to publish GitHub PR comment ({exc.code}): {detail}", file=sys.stderr)
        return False


def publish_github_inline_comments(report: PRReport, diff: DiffBundle) -> bool:
    """Post inline review comments (including GitHub suggestion blocks) anchored to added diff lines."""
    token = os.getenv("GITHUB_TOKEN", "")
    repo = os.getenv("GITHUB_REPOSITORY", "")
    pr_number = os.getenv("PR_NUMBER", "")
    if not (token and repo and pr_number):
        return False

    added_by_file = {f.path: set(f.added_line_numbers) for f in diff.files}
    inline_comments: list[dict] = []
    for finding in report.analysis.findings:
        if finding.line is None or finding.line not in added_by_file.get(finding.file_path, set()):
            continue
        body = f"**[{finding.category}] {finding.summary}**\n\n{finding.explanation}"
        if finding.suggestion:
            body += f"\n\n*Suggestion:* {finding.suggestion}"
        if finding.code_suggestion:
            body += f"\n\n```suggestion\n{finding.code_suggestion.rstrip()}\n```"
        inline_comments.append({"path": finding.file_path, "line": finding.line, "side": "RIGHT", "body": body})

    if not inline_comments:
        return True

    url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/reviews"
    payload = {
        "event": "COMMENT",
        "body": "pr-sqa (OpenCodeRabbit) inline annotations.",
        "comments": inline_comments[:20],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        exc.close()
        print(f"Warning: failed to post inline review comments ({exc.code}): {detail}", file=sys.stderr)
        return False


def publish_github_check_run(report: PRReport, head_sha: str) -> bool:
    """Create a GitHub Check Run with diff annotations when running in GitHub Actions."""
    token = os.getenv("GITHUB_TOKEN", "")
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if not (token and repo and head_sha and head_sha not in {"HEAD", "WORKING"}):
        return False

    annotations = [
        {
            "path": f.file_path,
            "start_line": f.line or 1,
            "end_line": f.line or 1,
            "annotation_level": "failure" if f.severity == "blocking" else "notice",
            "title": f.summary[:120],
            "message": f.explanation[:1000],
        }
        for f in report.analysis.findings[:50]
        if f.file_path and not f.file_path.startswith("(")
    ]

    payload = {
        "name": "pr-sqa (OpenCodeRabbit)",
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": "success" if report.verdict == "PASS" else "action_required",
        "output": {
            "title": f"PR SQA — {report.verdict}",
            "summary": report.markdown[:65000],
            "annotations": annotations,
        },
    }
    url = f"https://api.github.com/repos/{repo}/check-runs"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        exc.close()
        print(f"Warning: failed to publish GitHub check run ({exc.code}): {detail}", file=sys.stderr)
        return False


def publish_gitlab_comment(markdown: str, upsert: bool = True) -> bool:
    """Post or upsert the PR SQA report note on a GitLab Merge Request."""
    token = os.getenv("GITLAB_TOKEN") or os.getenv("CI_JOB_TOKEN", "")
    api_base = os.getenv("CI_API_V4_URL", "https://gitlab.com/api/v4").rstrip("/")
    project_id = os.getenv("CI_PROJECT_ID", "")
    mr_iid = os.getenv("CI_MERGE_REQUEST_IID", "")
    if not (token and project_id and mr_iid):
        return False

    headers = {
        "PRIVATE-TOKEN": token,
        "Content-Type": "application/json",
    }
    notes_url = f"{api_base}/projects/{project_id}/merge_requests/{mr_iid}/notes"
    existing_id = _find_existing_comment_id(f"{notes_url}?per_page=100", headers) if upsert else None
    target_url = f"{notes_url}/{existing_id}" if existing_id is not None else notes_url
    method = "PUT" if existing_id is not None else "POST"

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
        exc.close()
        print(f"Warning: failed to publish GitLab MR comment ({exc.code}): {detail}", file=sys.stderr)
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


def _send_comment_request(url: str, payload: dict, headers: dict[str, str], label: str, method: str = "POST") -> bool:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        exc.close()
        print(f"Warning: failed to publish {label} comment ({exc.code}): {detail}", file=sys.stderr)
        return False


def publish_gitea_comment(markdown: str, upsert: bool = True) -> bool:
    """Post or upsert the PR SQA report comment on a Gitea / Forgejo Pull Request."""
    token = os.getenv("GITEA_TOKEN", "")
    api_base = os.getenv("GITEA_API_URL", "https://gitea.com/api/v1").rstrip("/")
    repo = os.getenv("GITEA_REPOSITORY") or os.getenv("GITHUB_REPOSITORY", "")
    pr_number = os.getenv("PR_NUMBER") or os.getenv("GITEA_PR_NUMBER", "")
    if not (token and repo and pr_number):
        return False

    headers = {
        "Authorization": f"token {token}",
        "Content-Type": "application/json",
    }
    base_url = f"{api_base}/repos/{repo}/issues/{pr_number}/comments"
    existing_id = _find_existing_comment_id(base_url, headers) if upsert else None
    target_url = f"{api_base}/repos/{repo}/issues/comments/{existing_id}" if existing_id is not None else base_url
    method = "PATCH" if existing_id is not None else "POST"
    return _send_comment_request(target_url, {"body": markdown}, headers, "Gitea PR", method=method)


def publish_bitbucket_comment(markdown: str) -> bool:
    """Post the PR SQA report comment on a Bitbucket Cloud Pull Request."""
    token = os.getenv("BITBUCKET_TOKEN", "")
    workspace = os.getenv("BITBUCKET_WORKSPACE", "")
    repo_slug = os.getenv("BITBUCKET_REPO_SLUG", "")
    pr_id = os.getenv("BITBUCKET_PR_ID") or os.getenv("PR_NUMBER", "")
    if not (token and workspace and repo_slug and pr_id):
        return False

    url = f"https://api.bitbucket.org/2.0/repositories/{workspace}/{repo_slug}/pullrequests/{pr_id}/comments"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    return _send_comment_request(url, {"content": {"raw": markdown}}, headers, "Bitbucket PR")


def publish_azure_devops_comment(markdown: str) -> bool:
    """Post the PR SQA report comment thread on an Azure DevOps Pull Request."""
    token = os.getenv("AZURE_DEVOPS_TOKEN") or os.getenv("SYSTEM_ACCESSTOKEN", "")
    collection = os.getenv("SYSTEM_COLLECTIONURI", "").rstrip("/")
    project = os.getenv("SYSTEM_TEAMPROJECT", "")
    repo = os.getenv("BUILD_REPOSITORY_NAME", "")
    pr_id = os.getenv("SYSTEM_PULLREQUEST_PULLREQUESTID", "")
    if not (token and collection and project and repo and pr_id):
        return False

    url = f"{collection}/{project}/_apis/git/repositories/{repo}/pullRequests/{pr_id}/threads?api-version=7.1"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "comments": [{"parentCommentId": 0, "content": markdown, "commentType": 1}],
        "status": 1,
    }
    return _send_comment_request(url, payload, headers, "Azure DevOps PR")
