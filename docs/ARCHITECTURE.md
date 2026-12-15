# pr-sqa (OpenCodeRabbit) Architecture

## Core Design Principle: Deterministic System First, AI Only Where Needed

Most of the pipeline is **pure deterministic code (no AI)**:
- Git diff parsing (merge-base `...`, fallback `..`, `WORKING` tree diffs, added line numbers, ignore patterns) (`pr_sqa.context.diff_parser`)
- Incremental cached multi-language call-graph indexing (Python AST + JS/TS + Go + Rust + optional `tree-sitter` hook), affected-test discovery, & cycle-safe BFS blast-radius traversal (`pr_sqa.context.call_graph`)
- AST & hunk secret/security-sink scanning, complexity/unused-import hygiene, dependency CVE audits (`pr_sqa.context.dependency_audit`), and deterministic PR risk scoring (`pr_sqa.context.static_checks`)
- Parallel collection of per-file git history, historical co-change coupling, keyword-ranked doc snippets, team learnings (`pr-sqa-learnings.md`), and telemetry hooks (`pr_sqa.context.collector`)
- Ephemeral vs. permanent test persistence decision & Python/JS/TS/Go/Rust test validation (`pr_sqa.pipeline.test_synth`)
- Affected-tests-first fast-path, parallel/fail-fast execution, auto-built Docker isolation (`--network=none`) & Docker Compose sidecars (`pr_sqa.pipeline.runner`), polyglot diff-line coverage (`pr_sqa.pipeline.coverage_tracker`), and benchmark baseline comparison
- Non-blocking verdict enforcement, Mermaid call-graph diagram, Walkthrough table, SARIF 2.1.0 export, GitHub Check Runs, inline ```` ```suggestion ```` blocks, GitHub/GitLab comment upserts (`pr_sqa.pipeline.reporter`), interactive `@pr-sqa` replies (`pr_sqa.pipeline.responder`), and built-in model eval benchmark (`pr_sqa.pipeline.evals`)

**AI is isolated behind `pr_sqa.llm.provider.LLMProvider`** with bounded read-only repo tools (`pr_sqa.llm.tools.RepoToolchain`) and runs **in parallel** for exactly two tasks:
1. Rubric-scored diff + whole-call-graph + caller/test reference + static-context analysis (`analyzer.py`).
2. Feature/bugfix test planning (`suggested_tests`), diff-to-test/benchmark synthesis, and shadow-verified existing-test patches (`test_edits`), with optional 1-shot setup/import repair (`test_synth.py`).

## 5-Stage Pipeline

```text
PR opened / updated
   │
   ▼
[Deterministic — Parallel] Context & Static Engine
   ├─ git diff --unified=3 (base...head / WORKING, ignore lockfiles/assets)
   ├─ Incremental cached call-graph traversal (Python, JS/TS, Go + signatures)
   ├─ Deterministic secret, security-sink & AST hygiene checks + Risk Score (0-100)
   └─ Per-file commit history, relevance-ranked docs & telemetry hooks
   │
   ├──────────────────────────────┐
   ▼                              ▼
[AI — Parallel Stage 1/2]      [AI — Parallel Stage 3a]
Diff & Blast-Radius Analyzer   Diff-to-Test & Benchmark Synthesizer
├─ Token-budgeted context      ├─ AST syntax validation + filename sanitization
└─ Merges & deduplicates       └─ Small PR -> ephemeral (.pr-sqa/generated_tests)
   with static findings           Complex PR -> permanent (tests/generated)
   │                              │
   └──────────────┬───────────────┘
                  ▼
[Deterministic — Stage 3b] Verification & Measurement Engine
   ├─ Full unit + integration suites (Docker `--network=none` or local)
   ├─ Synthesized PR tests (with optional 1-shot import/setup repair)
   ├─ Micro-benchmarks + baseline regression detection
   └─ Diff-line execution coverage % via Python stdlib `trace`
   │
   ▼
[Deterministic — Stage 4 & 5] Pragmatic PR Report / SARIF -> Lead Decision
   ├─ PASS if valid & tests pass (conciseness/optimizations stay advisory)
   ├─ Single comment updated in place (`<!-- pr-sqa-report -->`) + optional inline annotations
   └─ Lead merges or directs developer / coding agent
```

## Model Deprecation & Outage Resilience

Because `LLMProvider` speaks a minimal JSON contract (`OpenAICompatLLMProvider`, `AnthropicLLMProvider`, or `MockLLMProvider`) wrapped in `TrackedFallbackLLMProvider`, switching from a deprecated cloud model to another API provider or a self-hosted Ollama / vLLM endpoint only requires changing `[llm]` in `pr-sqa.toml` or environment variables—and setting `fallback_provider` enables automatic failover if a primary endpoint fails. Stage latencies and token usage are reported in `PipelineTelemetry`.
