"""End-to-end 5-stage PR SQA orchestrator with parallel AI tools, caching, and telemetry."""

from __future__ import annotations

import dataclasses
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pr_sqa.config import PRSqaConfig, load_config
from pr_sqa.context.collector import collect_context
from pr_sqa.llm.provider import build_llm_provider
from pr_sqa.llm.tools import RepoToolchain
from pr_sqa.models import ContextBundle, PRReport, PipelineTelemetry
from pr_sqa.pipeline.analyzer import analyze_pr
from pr_sqa.pipeline.reporter import (
    build_report,
    publish_azure_devops_comment,
    publish_bitbucket_comment,
    publish_gitea_comment,
    publish_github_check_run,
    publish_github_comment,
    publish_github_inline_comments,
    publish_gitlab_comment,
    write_github_step_summary,
)
from pr_sqa.pipeline.runner import run_verification
from pr_sqa.pipeline.test_synth import plan_and_synthesize_tests


def _is_local_llm(llm_cfg) -> bool:
    provider = str(llm_cfg.provider).lower()
    if provider == "mock":
        return False
    base = str(llm_cfg.base_url).lower()
    return provider in {"ollama", "lmstudio"} or "localhost" in base or "127.0.0.1" in base


def _run_ai_stage(
    repo_root: Path,
    ctx: ContextBundle,
    llm,
    cfg: PRSqaConfig,
    toolchain: RepoToolchain | None,
) -> tuple:
    workers = 1 if _is_local_llm(cfg.llm) else 2
    with ThreadPoolExecutor(max_workers=workers) as pool:
        analysis_future = pool.submit(
            analyze_pr,
            ctx,
            llm=llm,
            review_cfg=cfg.review,
            token_budget_chars=cfg.context.token_budget_chars,
            toolchain=toolchain,
            max_tool_steps=cfg.llm.max_tool_steps,
            compact_prompts=cfg.llm.compact_prompts,
        )
        synth_future = pool.submit(
            plan_and_synthesize_tests,
            repo_root,
            ctx=ctx,
            llm=llm,
            cfg=cfg.tests,
            toolchain=toolchain,
            max_tool_steps=cfg.llm.max_tool_steps,
            compact_prompts=cfg.llm.compact_prompts,
        )
        return analysis_future.result(), synth_future.result()


def _publish_outputs(
    repo_root: Path,
    report: PRReport,
    ctx: ContextBundle,
    cfg: PRSqaConfig,
    head_ref: str,
    post_comment: bool,
) -> None:
    _persist_last_report(repo_root, report)
    write_github_step_summary(report.markdown)
    if not post_comment:
        return
    publish_github_comment(report.markdown)
    publish_gitlab_comment(report.markdown)
    publish_gitea_comment(report.markdown)
    publish_bitbucket_comment(report.markdown)
    publish_azure_devops_comment(report.markdown)
    if cfg.review.post_inline_comments:
        publish_github_inline_comments(report, ctx.diff)
    if cfg.review.post_check_run:
        publish_github_check_run(report, head_sha=head_ref)


def run_pipeline(
    repo_root: Path,
    base_ref: str = "HEAD~1",
    head_ref: str = "HEAD",
    config: PRSqaConfig | None = None,
    post_comment: bool = False,
) -> PRReport:
    """Execute deterministic context -> parallel AI review & test planning -> verification -> report."""
    cfg = config or load_config(repo_root)
    llm = build_llm_provider(cfg.llm, repo_root=repo_root, allow_offline_fallback=True)

    t0 = time.monotonic()
    ctx = collect_context(repo_root, base_ref=base_ref, head_ref=head_ref, cfg=cfg.context)
    if cfg.context.ticket_text and not ctx.ticket_summary:
        ctx.ticket_summary = cfg.context.ticket_text
    context_ms = int((time.monotonic() - t0) * 1000)

    toolchain = RepoToolchain(repo_root) if cfg.llm.max_tool_steps > 0 else None
    t1 = time.monotonic()
    analysis, synth_outcome = _run_ai_stage(repo_root, ctx, llm, cfg, toolchain)
    ai_ms = int((time.monotonic() - t1) * 1000)

    t2 = time.monotonic()
    verification = run_verification(
        repo_root,
        cfg=cfg.runner,
        artifacts=synth_outcome.artifacts,
        diff=ctx.diff,
        llm=llm,
        repair_broken=cfg.tests.repair_broken_synthesized,
        affected_test_files=ctx.call_graph.affected_test_files,
    )
    verification_ms = int((time.monotonic() - t2) * 1000)

    telemetry = PipelineTelemetry(
        context_ms=context_ms,
        ai_ms=ai_ms,
        verification_ms=verification_ms,
        llm_calls=llm.stats.calls,
        prompt_tokens=llm.stats.prompt_tokens,
        completion_tokens=llm.stats.completion_tokens,
        model_used=llm.stats.model_used,
        fallback_used=llm.stats.fallback_used,
        cache_hits=llm.stats.cache_hits,
    )

    report = build_report(
        ctx=ctx,
        analysis=analysis,
        artifacts=synth_outcome.artifacts,
        verification=verification,
        review_cfg=cfg.review,
        telemetry=telemetry,
        suggested_tests=synth_outcome.suggested_tests,
        proposed_test_edits=synth_outcome.proposed_edits,
    )
    _publish_outputs(repo_root, report, ctx, cfg, head_ref, post_comment)
    return report


def _persist_last_report(repo_root: Path, report: PRReport) -> None:
    try:
        sqa_dir = repo_root / ".pr-sqa"
        sqa_dir.mkdir(parents=True, exist_ok=True)
        (sqa_dir / "last_report.md").write_text(report.markdown + "\n", encoding="utf-8")
        (sqa_dir / "last_report.json").write_text(
            json.dumps(dataclasses.asdict(report), indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass
