"""Stage 5: Interactive @pr-sqa reply handler for tech leads and developers."""

from __future__ import annotations

import json
import re
from pathlib import Path

from pr_sqa.config import PRSqaConfig, load_config
from pr_sqa.context.collector import collect_context
from pr_sqa.llm.provider import build_llm_provider
from pr_sqa.pipeline.orchestrator import run_pipeline
from pr_sqa.pipeline.reporter import publish_github_comment
from pr_sqa.pipeline.runner import run_verification
from pr_sqa.pipeline.test_synth import synthesize_tests

_MENTION_RE = re.compile(r"@pr-sqa\b", re.IGNORECASE)

_REPLY_SYSTEM_PROMPT = """task: reply_to_lead
You are PR SQA responding to a tech lead or developer comment on a pull request.
Answer concisely and concretely using the diff, call-graph impact, signatures, and static findings.
Return strict JSON:
{
  "answer": "clear markdown explanation answering the question directly",
  "referenced_files": ["path/to/file.py"]
}
"""


def strip_mention(comment_body: str) -> str:
    """Remove `@pr-sqa` prefix/mention and normalize whitespace."""
    return _MENTION_RE.sub("", comment_body).strip()


def _record_team_learning(repo_root: Path, cfg: PRSqaConfig, instruction: str) -> tuple[str, bool]:
    rule = instruction.split(" ", 1)[1].strip()
    if not rule:
        return "Specify a rule to remember, e.g. `@pr-sqa remember Never log raw auth tokens`.", False
    learnings_file = repo_root / cfg.context.learnings_path
    existing = learnings_file.read_text(encoding="utf-8", errors="ignore") if learnings_file.is_file() else "# PR SQA Team Learnings\n"
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    learnings_file.write_text(f"{existing}{prefix}- {rule}\n", encoding="utf-8")
    return f"### PR SQA — Saved Team Learning\n\nRecorded in `{cfg.context.learnings_path}`:\n- {rule}", True


def _draft_release_notes(repo_root: Path, cfg: PRSqaConfig, base_ref: str, head_ref: str) -> str:
    ctx = collect_context(repo_root, base_ref=base_ref, head_ref=head_ref, cfg=cfg.context)
    files_md = "\n".join(f"- `{f.path}` ({f.status}, `+{f.added_lines}/-{f.removed_lines}`)" for f in ctx.diff.files)
    commits_md = "\n".join(f"- {c}" for c in ctx.recent_commits[:8]) or "- (no commit log)"
    return f"### PR SQA — Release Notes Draft\n\n**Intent:** `{ctx.pr_intent}`\n\n**Changes:**\n{files_md}\n\n**Recent Commits:**\n{commits_md}"


def _handle_add_test(repo_root: Path, cfg: PRSqaConfig, ctx, llm, instruction: str) -> str:
    goal = instruction.split(" ", 1)[1].strip() if " " in instruction else instruction
    # Inject the lead's specific test request into telemetry summary so test_synth sees it
    ctx.telemetry_summary["lead_test_request"] = goal
    artifacts = synthesize_tests(repo_root, ctx=ctx, llm=llm, cfg=cfg.tests)
    verif = run_verification(
        repo_root,
        cfg=cfg.runner,
        artifacts=artifacts,
        diff=ctx.diff,
        llm=llm,
        repair_broken=cfg.tests.repair_broken_synthesized,
    )
    lines = [
        f"### PR SQA — Added Test Verification (`{goal}`)",
        "",
        f"**Status:** {'PASS' if verif.all_passed else 'FAIL'}",
    ]
    for art in artifacts:
        lines.append(f"- Generated `{art.path}` (`{art.persistence}`): {art.rationale}")
    return "\n".join(lines)


def _answer_question(ctx, llm, instruction: str) -> str:
    payload = {
        "question": instruction,
        "changed_files": [
            {"path": f.path, "symbols": f.changed_symbols, "hunks": f.hunks[:3]}
            for f in ctx.diff.files[:8]
        ],
        "impacted_files": ctx.call_graph.impacted_files,
        "impacted_signatures": ctx.call_graph.impacted_signatures,
        "co_changed_files": ctx.co_changed_files,
        "static_findings": [
            {"file": s.file_path, "line": s.line, "summary": s.summary}
            for s in ctx.static_findings
        ],
    }
    raw = llm.complete_json(_REPLY_SYSTEM_PROMPT, json.dumps(payload))
    answer = str(raw.get("answer", "No response generated."))
    refs = raw.get("referenced_files", [])
    lines = ["### PR SQA Reply", "", f"> {instruction}", "", answer]
    if refs:
        lines.extend(["", "**Referenced files:** " + ", ".join(f"`{r}`" for r in refs)])
    return "\n".join(lines)


def handle_pr_reply(
    repo_root: Path,
    comment_body: str,
    base_ref: str = "HEAD~1",
    head_ref: str = "HEAD",
    config: PRSqaConfig | None = None,
    post_comment: bool = False,
) -> str:
    """Dispatch a lead/developer @pr-sqa comment to rerun, add-test, remember, release-notes, or Q&A."""
    cfg = config or load_config(repo_root)
    instruction = strip_mention(comment_body)
    lower = instruction.lower()

    if lower in {"rerun", "retest", "re-run", "re-test", "verify"}:
        report = run_pipeline(
            repo_root=repo_root,
            base_ref=base_ref,
            head_ref=head_ref,
            config=cfg,
            post_comment=post_comment,
        )
        return report.markdown

    publish_reply = True
    if lower.startswith("remember "):
        reply_md, publish_reply = _record_team_learning(repo_root, cfg, instruction)
    elif lower in {"release-notes", "changelog", "release notes"}:
        reply_md = _draft_release_notes(repo_root, cfg, base_ref, head_ref)
    else:
        llm = build_llm_provider(cfg.llm, repo_root=repo_root)
        ctx = collect_context(repo_root, base_ref=base_ref, head_ref=head_ref, cfg=cfg.context)
        if lower.startswith("add-test") or lower.startswith("test "):
            reply_md = _handle_add_test(repo_root, cfg, ctx, llm, instruction)
        else:
            reply_md = _answer_question(ctx, llm, instruction)

    if post_comment and publish_reply:
        publish_github_comment(reply_md, upsert=False)
    return reply_md
