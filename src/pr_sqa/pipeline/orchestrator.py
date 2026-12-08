"""End-to-end 5-stage PR SQA orchestrator."""

from __future__ import annotations

from pathlib import Path

from pr_sqa.config import PRSqaConfig, load_config
from pr_sqa.context.collector import collect_context
from pr_sqa.llm.provider import build_llm_provider
from pr_sqa.models import PRReport
from pr_sqa.pipeline.analyzer import analyze_pr
from pr_sqa.pipeline.reporter import build_report, publish_github_comment
from pr_sqa.pipeline.runner import run_verification
from pr_sqa.pipeline.test_synth import synthesize_tests


def run_pipeline(
    repo_root: Path,
    base_ref: str = "HEAD~1",
    head_ref: str = "HEAD",
    config: PRSqaConfig | None = None,
    post_comment: bool = False,
) -> PRReport:
    """Execute deterministic context -> AI analysis -> test synthesis -> container verification -> report."""
    cfg = config or load_config(repo_root)
    llm = build_llm_provider(cfg.llm)

    ctx = collect_context(repo_root, base_ref=base_ref, head_ref=head_ref, cfg=cfg.context)
    analysis = analyze_pr(ctx, llm=llm, review_cfg=cfg.review)
    artifacts = synthesize_tests(repo_root, ctx=ctx, llm=llm, cfg=cfg.tests)
    verification = run_verification(repo_root, cfg=cfg.runner, artifacts=artifacts)
    report = build_report(
        ctx=ctx,
        analysis=analysis,
        artifacts=artifacts,
        verification=verification,
        review_cfg=cfg.review,
    )

    if post_comment:
        publish_github_comment(report.markdown)

    return report
