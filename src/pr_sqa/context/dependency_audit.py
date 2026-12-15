"""Deterministic dependency vulnerability audit when manifest files change (zero AI)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from pr_sqa.models import Finding


def parse_pip_audit_json(raw_json: str, target_file: str) -> list[Finding]:
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return []

    deps = data.get("dependencies", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    findings: list[Finding] = []
    for dep in deps:
        if not isinstance(dep, dict):
            continue
        pkg = str(dep.get("name", "package"))
        ver = str(dep.get("version", ""))
        for vuln in dep.get("vulns", []):
            vid = str(vuln.get("id", "CVE"))
            fix = ", ".join(str(v) for v in vuln.get("fix_versions", []))
            findings.append(
                Finding(
                    category="security",
                    severity="blocking",
                    file_path=target_file,
                    summary=f"Vulnerable dependency `{pkg}=={ver}` ({vid})",
                    explanation=str(vuln.get("description", "Known dependency vulnerability."))[:300],
                    suggestion=f"Upgrade `{pkg}` to {fix}." if fix else f"Update or replace `{pkg}`.",
                    source="static",
                    rule_id="DEP-PIP-AUDIT",
                )
            )
    return findings


def parse_npm_audit_json(raw_json: str, target_file: str) -> list[Finding]:
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    vulns = data.get("vulnerabilities", {}) if isinstance(data, dict) else {}
    findings: list[Finding] = []
    for pkg, info in list(vulns.items())[:10]:
        if not isinstance(info, dict):
            continue
        sev = str(info.get("severity", "moderate")).lower()
        if sev not in {"high", "critical"}:
            continue
        findings.append(
            Finding(
                category="security",
                severity="blocking",
                file_path=target_file,
                summary=f"High/critical npm vulnerability in `{pkg}` ({sev})",
                explanation=f"npm audit reported {sev} severity advisory affecting `{pkg}`.",
                suggestion="Run `npm audit fix` or upgrade the affected package.",
                source="static",
                rule_id="DEP-NPM-AUDIT",
            )
        )
    return findings


def run_dependency_audit(repo_root: Path, dependency_changes: list[str]) -> list[Finding]:
    """Run available ecosystem audit CLIs when manifest files are modified."""
    if not dependency_changes:
        return []

    findings: list[Finding] = []
    for rel_path in dependency_changes:
        name = Path(rel_path).name.lower()
        if name.startswith("requirements") and name.endswith(".txt") and shutil.which("pip-audit"):
            proc = subprocess.run(
                ["pip-audit", "-f", "json", "-r", str(repo_root / rel_path)],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.stdout:
                findings.extend(parse_pip_audit_json(proc.stdout, rel_path))
        elif name == "package.json" and shutil.which("npm"):
            proc = subprocess.run(
                ["npm", "audit", "--json"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.stdout:
                findings.extend(parse_npm_audit_json(proc.stdout, rel_path))
    return findings
