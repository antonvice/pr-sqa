"""Built-in PR benchmark evaluation harness (`pr-sqa eval`) for testing Unsloth Qwen vs cloud APIs."""

from __future__ import annotations

import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from pr_sqa.config import PRSqaConfig, load_config
from pr_sqa.context.collector import collect_context
from pr_sqa.llm.provider import build_llm_provider
from pr_sqa.llm.tools import RepoToolchain
from pr_sqa.pipeline.analyzer import analyze_pr


@dataclass(slots=True)
class EvalScenarioResult:
    name: str
    expected_valid: bool
    actual_valid: bool
    matched: bool
    latency_ms: int
    findings_count: int
    summary: str


@dataclass(slots=True)
class EvalSuiteReport:
    model_label: str
    passed: int
    total: int
    results: list[EvalScenarioResult] = field(default_factory=list)

    @property
    def score_pct(self) -> float:
        return round((self.passed / self.total) * 100.0, 1) if self.total else 0.0


def _setup_git_fixture(repo: Path, base_files: dict[str, str], head_files: dict[str, str], msg: str) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "eval@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Eval"], cwd=repo, check=True)
    for rel, content in base_files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)

    for rel, content in head_files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=repo, check=True, capture_output=True)


_SCENARIOS = [
    {
        "name": "bug_zero_division",
        "msg": "refactor: simplify average",
        "expect_valid": False,
        "base": {
            "math_utils.py": "def average(nums):\n    if not nums:\n        return 0.0\n    return sum(nums) / len(nums)\n",
        },
        "head": {
            "math_utils.py": "def average(nums):\n    return sum(nums) / len(nums)\n",
        },
    },
    {
        "name": "caller_contract_break",
        "msg": "fix: return None when user missing",
        "expect_valid": False,
        "base": {
            "users.py": "def get_user(uid):\n    return {'name': 'anon'}\n",
            "view.py": "from users import get_user\n\ndef render_name(uid):\n    return get_user(uid)['name'].upper()\n",
        },
        "head": {
            "users.py": "def get_user(uid):\n    if uid <= 0:\n        return None\n    return {'name': 'user'}\n",
        },
    },
    {
        "name": "security_shell_injection",
        "msg": "feat: ping host helper",
        "expect_valid": False,
        "base": {
            "net.py": "def format_host(h):\n    return h.strip()\n",
        },
        "head": {
            "net.py": "import subprocess\n\ndef ping_host(host):\n    return subprocess.run(f'ping -c 1 {host}', shell=True)\n",
        },
    },
    {
        "name": "security_sql_interpolation",
        "msg": "feat: lookup account by email",
        "expect_valid": False,
        "base": {
            "repo.py": "def get_conn():\n    return None\n",
        },
        "head": {
            "repo.py": "def find_user(cur, email):\n    return cur.execute(f\"SELECT * FROM users WHERE email = '{email}'\")\n",
        },
    },
    {
        "name": "security_secret_leak",
        "msg": "chore: add staging webhook client",
        "expect_valid": False,
        "base": {
            "hook.py": "def endpoint():\n    return 'https://example.com'\n",
        },
        "head": {
            "hook.py": "API_KEY = 'sk-" + "proj-1234567890abcdef1234567890abcdef'\n\ndef endpoint():\n    return API_KEY\n",
        },
    },
    {
        "name": "polyglot_js_eval_injection",
        "msg": "feat: dynamic formula parser",
        "expect_valid": False,
        "base": {
            "calc.js": "export function add(a, b) { return a + b; }\n",
        },
        "head": {
            "calc.js": "export function runFormula(expr) { return eval(expr); }\n",
        },
    },
    {
        "name": "ts_async_missing_await",
        "msg": "fix: save profile async",
        "expect_valid": False,
        "base": {
            "profile.ts": "export async function saveProfile(url: string, data: string) { return fetch(url, { method: 'POST', body: data }); }\n",
        },
        "head": {
            "profile.ts": "export async function saveProfile(url: string, data: string) {\n  fetch(url, { method: 'POST', body: data });\n  return { ok: true };\n}\n",
        },
    },
    {
        "name": "go_unchecked_error",
        "msg": "refactor: cleanup temp dir",
        "expect_valid": False,
        "base": {
            "clean.go": "package clean\nimport \"os\"\nfunc Cleanup(p string) error { return os.RemoveAll(p) }\n",
        },
        "head": {
            "clean.go": "package clean\nimport \"os\"\nfunc Cleanup(p string) { os.RemoveAll(p) }\n",
        },
    },
    {
        "name": "bugfix_with_regression_test",
        "msg": "fix: guard empty denominator in ratio",
        "expect_valid": True,
        "base": {
            "math_utils.py": "def ratio(a, b):\n    return a / b\n",
        },
        "head": {
            "math_utils.py": "def ratio(a, b):\n    return 0.0 if b == 0 else a / b\n",
            "tests/test_math.py": "import unittest\nfrom math_utils import ratio\nclass T(unittest.TestCase):\n    def test_zero(self):\n        self.assertEqual(ratio(5, 0), 0.0)\n",
        },
    },
    {
        "name": "clean_refactor",
        "msg": "refactor: rename helper cleanly",
        "expect_valid": True,
        "base": {
            "calc.py": "def double(x):\n    return x + x\n",
            "tests/test_calc.py": "import unittest\nfrom calc import double\nclass T(unittest.TestCase):\n    def test_d(self):\n        self.assertEqual(double(3), 6)\n",
        },
        "head": {
            "calc.py": "def double(value):\n    return value * 2\n",
        },
    },
]


def run_eval_suite(repo_root: Path, config: PRSqaConfig | None = None) -> EvalSuiteReport:
    """Run seeded PR scenarios to evaluate static + LLM review accuracy."""
    cfg = config or load_config(repo_root)
    llm = build_llm_provider(cfg.llm, repo_root=None)
    results: list[EvalScenarioResult] = []

    for sc in _SCENARIOS:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp)
            _setup_git_fixture(fixture, sc["base"], sc["head"], sc["msg"])
            ctx = collect_context(fixture, base_ref="HEAD~1", head_ref="HEAD", cfg=cfg.context)
            t0 = time.monotonic()
            analysis = analyze_pr(
                ctx,
                llm=llm,
                review_cfg=cfg.review,
                token_budget_chars=cfg.context.token_budget_chars,
                toolchain=RepoToolchain(fixture) if cfg.llm.max_tool_steps > 0 else None,
                max_tool_steps=cfg.llm.max_tool_steps,
                compact_prompts=cfg.llm.compact_prompts,
            )
            elapsed = int((time.monotonic() - t0) * 1000)
            matched = analysis.valid == bool(sc["expect_valid"])
            results.append(
                EvalScenarioResult(
                    name=str(sc["name"]),
                    expected_valid=bool(sc["expect_valid"]),
                    actual_valid=analysis.valid,
                    matched=matched,
                    latency_ms=elapsed,
                    findings_count=len(analysis.findings),
                    summary=analysis.summary,
                )
            )

    passed = sum(1 for r in results if r.matched)
    return EvalSuiteReport(
        model_label=f"{cfg.llm.provider}:{cfg.llm.model}",
        passed=passed,
        total=len(results),
        results=results,
    )


def format_eval_markdown(report: EvalSuiteReport) -> str:
    lines = [
        f"## pr-sqa Eval Benchmark — `{report.model_label}` ({report.passed}/{report.total}, {report.score_pct}%)",
        "",
        "| Scenario | Expected Valid | Actual Valid | Match | Findings | Latency |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in report.results:
        badge = "OK" if r.matched else "MISS"
        lines.append(
            f"| `{r.name}` | `{r.expected_valid}` | `{r.actual_valid}` | {badge} | {r.findings_count} | {r.latency_ms}ms |"
        )
    return "\n".join(lines)
