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


def handle_pr_reply(
    repo_root: Path,
    comment_body: str,
    base_ref: str = "HEAD~1",
    head_ref: str = "HEAD",
    config: PRSqaConfig | None = None,
    post_comment: bool = False,
) -> str:
    """Dispatch a lead/developer @pr-sqa comment to rerun, add-test, or Q&A."""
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

    llm = build_llm_provider(cfg.llm)
    ctx = collect_context(repo_root, base_ref=base_ref, head_ref=head_ref, cfg=cfg.context)

    if lower.startswith("add-test") or lower.startswith("test "):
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
        reply_md = "\n".join(lines)
        if post_comment:
            publish_github_comment(reply_md, upsert=False)
        return reply_md

    payload = {
        "question": instruction,
        "changed_files": [
            {
                "path": f.path,
                "symbols": f.changed_symbols,
                "hunks": f.hunks[:3],
            }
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

    lines = [
        "### PR SQA Reply",
        "",
        f"> {instruction}",
        "",
        answer,
    ]
    if refs:
        lines.extend(["", "**Referenced files:** " + ", ".join(f"`{r}`" for r in refs)])

    reply_md = "\n".join(lines)
    if post_comment:
        publish_github_comment(reply_md, upsert=False)
    return reply_md
