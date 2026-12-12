"""End-to-end 5-stage PR SQA orchestrator with parallel AI execution."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pr_sqa.config import PRSqaConfig, load_config
from pr_sqa.context.collector import collect_context
from pr_sqa.llm.provider import build_llm_provider
from pr_sqa.models import PRReport
from pr_sqa.pipeline.analyzer import analyze_pr
from pr_sqa.pipeline.reporter import (
    build_report,
    publish_github_comment,
    publish_github_inline_comments,
)
from pr_sqa.pipeline.runner import run_verification
from pr_sqa.pipeline.test_synth import synthesize_tests


def run_pipeline(
    repo_root: Path,
    base_ref: str = "HEAD~1",
    head_ref: str = "HEAD",
    config: PRSqaConfig | None = None,
    post_comment: bool = False,
) -> PRReport:
    """Execute deterministic context -> parallel AI analysis & test synth -> verification -> report."""
    cfg = config or load_config(repo_root)
    llm = build_llm_provider(cfg.llm)

    ctx = collect_context(repo_root, base_ref=base_ref, head_ref=head_ref, cfg=cfg.context)

    # AI analysis and diff-to-test synthesis both read ctx independently: run in parallel
    with ThreadPoolExecutor(max_workers=2) as pool:
        analysis_future = pool.submit(
            analyze_pr,
            ctx,
            llm=llm,
            review_cfg=cfg.review,
            token_budget_chars=cfg.context.token_budget_chars,
        )
        synth_future = pool.submit(synthesize_tests, repo_root, ctx=ctx, llm=llm, cfg=cfg.tests)

        analysis = analysis_future.result()
        artifacts = synth_future.result()

    verification = run_verification(
        repo_root,
        cfg=cfg.runner,
        artifacts=artifacts,
        diff=ctx.diff,
        llm=llm,
        repair_broken=cfg.tests.repair_broken_synthesized,
        affected_test_files=ctx.call_graph.affected_test_files,
    )
    report = build_report(
        ctx=ctx,
        analysis=analysis,
        artifacts=artifacts,
        verification=verification,
        review_cfg=cfg.review,
    )

    if post_comment:
        publish_github_comment(report.markdown)
        if cfg.review.post_inline_comments:
            publish_github_inline_comments(report, ctx.diff)

    return report
